#!/usr/bin/env python3
"""
实盘入口 — Wheel + Perp + Calendar

用法：
  python run_trade.py --plan       # 生成调仓计划
  python run_trade.py --execute    # 真实下单
  python run_trade.py --account    # 查看账户
  python run_trade.py --chain      # 期权链摘要
  python run_trade.py --status     # Wheel 当前阶段
"""

from __future__ import annotations

import argparse
import json
import logging

import pandas as pd

from common import WHEEL_JOURNAL_PATH, load_config, log_setup
from deribit.executor import OptionsRebalancer
from deribit.option_chain import fetch_deribit_option_chain
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import simulate_portfolio_mm
from deribit.rest import DeribitRest
from execution.live_state import LiveExecutionState, positions_match
from execution.lock import live_execution_lock
from models.instruments import PERP_COL
from models.margin import margin_config_from_dict
from models.perp import PERP_INSTRUMENT, btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from step1_data import load_cache, run_step1
from step2_factor import run_step2
from step3_substrat import latest_target_positions, run_step3

logger = logging.getLogger(__name__)


def show_status(cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    if not WHEEL_JOURNAL_PATH.exists():
        logger.info("尚无 Wheel 日志，请先运行 run_all.py 或 run_trade.py --plan")
        return
    journal = json.loads(WHEEL_JOURNAL_PATH.read_text(encoding="utf-8"))
    if not journal:
        logger.info("Wheel 日志为空")
        return
    last = journal[-1]
    logger.info(f"日期: {last['date']}")
    logger.info(f"阶段: {last['phase']}")
    live_state = LiveExecutionState.load()
    if live_state is not None:
        logger.info(f"实盘状态: {live_state.status} ({live_state.updated_at})")
    logger.info(f"IV rank: {last.get('iv_rank', 0):.1%}")
    logger.info(f"现货: {last.get('spot', 0):,.0f}")
    actions = list(last.get("wheel_actions", [])) + list(last.get("tail_actions", []))
    if actions:
        logger.info("最近动作:")
        for a in actions:
            logger.info(f"  · {a}")
    pos = last.get("positions", {})
    if pos:
        logger.info("持仓:")
        for sym, qty in pos.items():
            if sym == PERP_COL:
                spot = last.get("spot", 0)
                btc_eq = btc_exposure_from_contracts(qty, spot, spec)
                side = "多" if qty > 0 else "空"
                logger.info(
                    f"  {side} {spec.symbol} {abs(qty):.0f} 张 "
                    f"(≈{abs(btc_eq):.4f} BTC, inverse)"
                )
            else:
                side = "卖" if qty < 0 else "买"
                logger.info(f"  {side} {abs(qty):.1f} 张 {sym}")


def show_account(cfg: dict) -> None:
    rebalancer = OptionsRebalancer(cfg)
    rest = rebalancer.rest
    perp = PerpExecutor(rest, get_perp_symbol(cfg), cfg)
    perp.spec = perp.fetch_spec_from_api()
    summary = rebalancer.get_account_summary()
    positions = rebalancer.get_positions()
    contracts = perp.get_position()
    logger.info(f"账户币种: {rebalancer.currency}")
    equity = summary.get("equity", 0)
    mm = summary.get("maintenance_margin", 0)
    for k, v in summary.items():
        logger.info(f"  {k}: {v:.6f} BTC")
    if equity > 0 and mm > 0:
        logger.info(f"  mm_pct: {mm / equity:.2%} (维持保证金 / 权益)")

    live_state = LiveExecutionState.load()
    if live_state is not None:
        last_pos = live_state.desired_positions
    elif WHEEL_JOURNAL_PATH.exists():
        journal = json.loads(WHEEL_JOURNAL_PATH.read_text(encoding="utf-8"))
        last_pos = journal[-1].get("positions", {}) if journal else {}
    else:
        last_pos = {}
    if last_pos:
        sim_mm = simulate_portfolio_mm(
            rebalancer.rest,
            rebalancer.currency,
            last_pos,
            spec=perp.spec,
        )
        if sim_mm is not None:
            logger.info(f"  simulate_portfolio MM: {sim_mm:.6f} BTC (Deribit API)")
    logger.info("期权持仓:")
    if positions.empty:
        logger.info("  (无)")
    else:
        for sym, qty in positions.items():
            logger.info(f"  {'空' if qty < 0 else '多'} {abs(qty):.1f} 张 {sym}")
    logger.info(f"永续 (inverse): {contracts:.0f} 张 {perp.symbol} (${perp.spec.contract_size_usd}/张)")


def show_chain(cfg: dict) -> None:
    rest = DeribitRest(host=cfg["deribit"]["host"], testnet=cfg["deribit"].get("testnet", False))
    snap = fetch_deribit_option_chain(rest, currency=cfg["deribit"].get("currency", "BTC"))
    logger.info(f"合约数: {len(snap.quotes)}")
    expiries = sorted({q.expiry_str for q in snap.quotes})
    if expiries:
        logger.info(f"到期日: {expiries[0]} ~ {expiries[-1]} ({len(expiries)} 个)")
    else:
        logger.info("到期日: 无有效期权")


def _actual_positions(rebalancer: OptionsRebalancer, perp: PerpExecutor) -> dict[str, float]:
    positions = rebalancer.get_positions().to_dict()
    perp_contracts = perp.get_position()
    if abs(perp_contracts) >= 1.0:
        positions[PERP_COL] = perp_contracts
    return positions


def _new_unique_fills(existing: list[dict], incoming: list[dict]) -> list[dict]:
    def _key(fill: dict):
        # order_id 优先；空 order_id（get_order_state 未返回 id）时用复合键，
        # 否则无 id 的成交每次持久化都被重复 append、重复计入现金流。
        oid = str(fill.get("order_id") or "")
        if oid:
            return ("id", oid)
        return (
            "comp",
            str(fill.get("instrument", "")),
            str(fill.get("action", "")),
            round(float(fill.get("filled_amount", 0.0) or 0.0), 8),
            round(float(fill.get("average_price", 0.0) or 0.0), 8),
        )

    known = {_key(fill) for fill in existing}
    unique: list[dict] = []
    for fill in incoming:
        key = _key(fill)
        if key in known:
            continue
        unique.append(fill)
        known.add(key)
    return unique


def _option_cashflow(fills: list[dict]) -> float:
    """期权成交净现金流：权利金方向 × 数量 × 均价 − 交易所手续费。"""
    total = 0.0
    for fill in fills:
        if str(fill.get("instrument", "")).endswith("-PERPETUAL"):
            continue
        signed = -1.0 if fill.get("action") == "buy" else 1.0
        gross = (
            signed
            * float(fill.get("filled_amount", 0.0) or 0.0)
            * float(fill.get("average_price", 0.0) or 0.0)
        )
        fee = abs(float(fill.get("fee", 0.0) or 0.0))
        total += gross - fee
    return total


def _persist_live_state(
    *,
    decision_date: str,
    status: str,
    desired: dict[str, float],
    actual: dict[str, float],
    order_ids: list[str],
    fills: list[dict] | None = None,
    phase: str,
    regime: str,
) -> None:
    previous = LiveExecutionState.load()
    existing_fills = list(previous.fills) if previous else []
    new_fills = _new_unique_fills(existing_fills, fills or [])
    all_fills = (existing_fills + new_fills)[-1000:]
    previous_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    option_cashflow = previous_cashflow + _option_cashflow(new_fills)
    LiveExecutionState(
        decision_date=decision_date,
        status=status,
        desired_positions={k: float(v) for k, v in desired.items() if abs(v) > 1e-9},
        actual_positions={k: float(v) for k, v in actual.items() if abs(v) > 1e-9},
        order_ids=[order_id for order_id in order_ids if order_id],
        fills=all_fills,
        gross_option_cashflow_btc=option_cashflow,
        phase=phase,
        regime=regime,
    ).save()


def adopt_live_state(cfg: dict) -> int:
    rebalancer, perp, _, actual = _prepare_live_context(cfg, execute=True)
    perp_sym = perp.symbol
    option_orders = rebalancer.get_open_orders()
    perp_orders = rebalancer.rest.private_get(
        "private/get_open_orders_by_instrument",
        {"instrument_name": perp_sym},
    )
    if option_orders or perp_orders:
        logger.warning("拒绝采纳状态：账户仍有未完成订单，请先成交或取消")
        return 1
    if actual is None:
        raise RuntimeError("无法读取交易所实际持仓")
    date = str(pd.Timestamp.utcnow().date())
    _persist_live_state(
        decision_date=date,
        status="confirmed",
        desired=actual,
        actual=actual,
        order_ids=[],
        phase="adopted",
        regime="normal",
    )
    logger.info(f"已采纳交易所实际持仓，共 {len(actual)} 个非零仓位")
    return 0


def _prepare_live_context(
    cfg: dict,
    *,
    execute: bool,
) -> tuple[OptionsRebalancer, PerpExecutor, dict | None, dict[str, float] | None]:
    rebalancer = OptionsRebalancer(cfg)
    perp_sym = get_perp_symbol(cfg)
    perp = PerpExecutor(rebalancer.rest, perp_sym, cfg)
    if execute:
        # 时钟偏差过大会让私有接口签名被拒，提前失败（由 run_strategy 捕获为前置检查失败）。
        rebalancer.rest.assert_clock_synced()
    try:
        api_spec = perp.fetch_spec_from_api()
        cfg["perp"] = dict(cfg.get("perp", {}))
        cfg["perp"]["contract_size_usd"] = api_spec.contract_size_usd
        cfg["perp"]["settle_ccy"] = api_spec.settle_ccy
        perp.spec = api_spec
    except RuntimeError as exc:
        if execute:
            raise RuntimeError(f"无法校验永续合约规格: {exc}") from exc
        logger.warning(f"无法校验永续合约规格，沿用本地配置: {exc}")

    try:
        summary = rebalancer.get_account_summary()
        actual = _actual_positions(rebalancer, perp)
        equity = float(summary.get("equity", 0.0))
        if equity <= 0:
            raise RuntimeError("Deribit 账户权益必须大于 0")
        cfg["account"]["equity_btc"] = equity
        return rebalancer, perp, summary, actual
    except RuntimeError as exc:
        if execute:
            raise RuntimeError(f"无法读取真实账户状态: {exc}") from exc
        logger.warning(f"无法读取真实账户状态，仅生成无持仓基准计划: {exc}")
        return rebalancer, perp, None, None


def _resolve_strategy_target(
    cfg: dict,
    *,
    execute: bool,
    actual: dict[str, float] | None,
    decision_date: str,
) -> tuple[dict[str, float], str, str]:
    live_state = LiveExecutionState.load()
    if execute and actual is not None:
        if live_state is None and actual:
            raise RuntimeError("账户已有仓位但无本地实盘状态；请先运行 --adopt-state")
        if live_state is not None:
            matched, mismatches = positions_match(
                live_state.actual_positions,
                actual,
                valuation_date=decision_date,
                option_tolerance=float(cfg["execution"].get("rebalance_threshold", 0.1)),
            )
            if not matched:
                raise RuntimeError("本地状态与交易所仓位不一致: " + "; ".join(mismatches))

    reuse_daily_target = (
        live_state is not None
        and live_state.decision_date == decision_date
        and cfg["execution"].get("one_decision_per_day", True)
    )
    if reuse_daily_target:
        logger.info(f"复用 {decision_date} 已持久化目标，避免同日重复决策")
        return (
            dict(live_state.desired_positions),
            live_state.phase,
            live_state.regime,
        )

    run_step2(cfg)
    positions, journal = run_step3(cfg, persist=False)
    last = journal[-1] if journal else {}
    phase = str(last.get("phase", ""))
    regime = str(last.get("regime", "normal"))
    return latest_target_positions(positions).to_dict(), phase, regime


def _projected_margin_allowed(
    cfg: dict,
    *,
    execute: bool,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    summary: dict | None,
    target: dict[str, float],
    regime: str,
) -> bool:
    if summary is None:
        return True
    projected_mm = simulate_portfolio_mm(
        rebalancer.rest,
        rebalancer.currency,
        target,
        spec=perp.spec,
    )
    if projected_mm is None:
        message = "无法取得 Deribit 目标组合 projected maintenance margin"
        if execute:
            logger.warning(f"{message}，拒绝执行")
            return False
        logger.warning(f"警告: {message}")
        return True

    equity = float(summary["equity"])
    limit = margin_config_from_dict(cfg).max_mm_pct_for(regime)
    projected_pct = projected_mm / equity if equity > 0 else float("inf")
    logger.info(f"目标组合 MM: {projected_mm:.6f} BTC ({projected_pct:.1%} / 上限 {limit:.0%})")
    if projected_pct <= limit:
        return True
    logger.warning("目标组合超过真实账户 MM 上限，拒绝执行")
    return False


def _perp_fill_records(result: dict | None, symbol: str) -> list[dict]:
    return [
        {
            "instrument": symbol,
            "action": str(order.get("direction", "")),
            "order_id": str(order.get("order_id", "")),
            "order_state": str(order.get("order_state", "filled")),
            "filled_amount": float(order.get("filled_amount", 0.0)),
            "average_price": float(order.get("average_price", order.get("price", 0.0)) or 0.0),
        }
        for order in (result or {}).get("orders", [])
    ]


def _execute_live_target(
    cfg: dict,
    *,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    option_target: dict[str, float],
    perp_plan: dict | None,
    target: dict[str, float],
    actual: dict[str, float],
    decision_date: str,
    phase: str,
    regime: str,
) -> int:
    order_ids: list[str] = []
    fills: list[dict] = []
    exec_cfg = cfg["execution"]
    perp_order_type = exec_cfg.get("perp_order_type", exec_cfg.get("order_type", "market"))
    perp_offset = exec_cfg.get("perp_limit_offset_pct", exec_cfg.get("limit_offset_pct", 0.002))
    current_perp = float(actual.get(PERP_COL, 0.0))
    target_perp = float(target.get(PERP_COL, 0.0))
    perp_risk_increasing = current_perp * target_perp < 0 or abs(target_perp) > abs(current_perp)

    try:
        if perp_plan and perp_risk_increasing:
            perp_result = perp.execute_plan(
                perp_plan,
                dry_run=False,
                order_type=perp_order_type,
                limit_offset_pct=perp_offset,
            )
            order_ids.extend(
                str(order.get("order_id", ""))
                for order in (perp_result or {}).get("orders", [])
            )
            fills.extend(_perp_fill_records(perp_result, getattr(perp, "symbol", PERP_INSTRUMENT)))

        option_result = rebalancer.execute_rebalance(option_target, valuation_date=decision_date)
        order_ids.extend(option_result.confirmed_order_ids)
        fills.extend(getattr(option_result, "confirmed_orders", []))
        if not option_result.executed:
            raise RuntimeError("期权实际仓位未达到目标")

        if perp_plan and not perp_risk_increasing:
            perp_result = perp.execute_plan(
                perp_plan,
                dry_run=False,
                order_type=perp_order_type,
                limit_offset_pct=perp_offset,
            )
            order_ids.extend(
                str(order.get("order_id", ""))
                for order in (perp_result or {}).get("orders", [])
            )
            fills.extend(_perp_fill_records(perp_result, getattr(perp, "symbol", PERP_INSTRUMENT)))

        confirmed = _actual_positions(rebalancer, perp)
        matched, mismatches = positions_match(
            target,
            confirmed,
            valuation_date=decision_date,
            option_tolerance=float(exec_cfg.get("rebalance_threshold", 0.1)),
        )
        if not matched:
            raise RuntimeError("; ".join(mismatches))
    except RuntimeError as exc:
        try:
            confirmed = _actual_positions(rebalancer, perp)
        except RuntimeError:
            confirmed = actual
        _persist_live_state(
            decision_date=decision_date,
            status="partial",
            desired=target,
            actual=confirmed,
            order_ids=order_ids,
            fills=fills,
            phase=phase,
            regime=regime,
        )
        logger.error(f"调仓未完成，已保存 partial 状态: {exc}")
        return 1

    _persist_live_state(
        decision_date=decision_date,
        status="confirmed",
        desired=target,
        actual=confirmed,
        order_ids=order_ids,
        fills=fills,
        phase=phase,
        regime=regime,
    )
    logger.info("所有订单已成交并完成最终仓位核对")
    return 0


def run_strategy(cfg: dict, execute: bool) -> int:
    cfg = dict(cfg)
    cfg["data"] = dict(cfg["data"])
    cfg["account"] = dict(cfg.get("account", {}))
    cfg["data"]["source"] = "deribit"

    execution_cfg = dict(cfg.get("execution", {}))
    execution_cfg["dry_run"] = not execute
    cfg["execution"] = execution_cfg
    try:
        rebalancer, perp, summary, actual = _prepare_live_context(cfg, execute=execute)
    except RuntimeError as exc:
        logger.error(f"实盘前置检查失败，拒绝执行: {exc}")
        return 1

    run_step1(cfg)
    cache = load_cache()
    decision_date = str(cache["underlying_close"].index[-1].date())
    try:
        target_dict, phase, regime = _resolve_strategy_target(
            cfg,
            execute=execute,
            actual=actual,
            decision_date=decision_date,
        )
    except RuntimeError as exc:
        logger.error(f"状态核对失败，拒绝执行: {exc}")
        return 1

    opt_target = {k: float(v) for k, v in target_dict.items() if k != PERP_COL}
    perp_contracts = float(target_dict.get(PERP_COL, 0))
    perp_sym = perp.symbol

    logger.info("\n目标期权持仓:")
    if not opt_target:
        logger.info("  (无)")
    else:
        for sym, qty in opt_target.items():
            logger.info(f"  {'卖' if qty < 0 else '买'} {abs(qty):.1f} 张 {sym}")

    if perp_contracts:
        logger.info(f"目标 Perp: {perp_contracts:.0f} 张 {perp_sym} (inverse)")
    else:
        target_btc = cfg.get("wheel", {}).get("perp_size_btc", 0)
        logger.info(f"目标 Perp: 0 张 (若接管目标 ≈{target_btc} BTC)")

    if not _projected_margin_allowed(
        cfg,
        execute=execute,
        rebalancer=rebalancer,
        perp=perp,
        summary=summary,
        target=target_dict,
        regime=regime,
    ):
        return 1

    result = rebalancer.plan_rebalance(opt_target)

    for msg in result.messages:
        logger.info(f"  [{msg}]")
    for o in result.orders:
        px = f" @ {o.limit_price:.6f}" if o.limit_price else ""
        logger.info(f"  {o.action} {o.amount:.1f} {o.instrument}{px}")

    spot = float(cache["underlying_close"].iloc[-1, 0])
    current_perp = float(actual.get(PERP_COL, 0.0)) if actual is not None else None
    plan = perp.plan_contracts(
        spot,
        perp_contracts,
        current_contracts=current_perp,
        allow_fallback=not execute,
    )
    if plan:
        logger.info(f"\nPerp 调仓: {plan['action']} {plan['amount']:.0f} 张")
        logger.info(f"         {plan['reason']}")
    if not execute:
        return 0
    return _execute_live_target(
        cfg,
        rebalancer=rebalancer,
        perp=perp,
        option_target=opt_target,
        perp_plan=plan,
        target=target_dict,
        actual=actual or {},
        decision_date=decision_date,
        phase=phase,
        regime=regime,
    )


def main() -> int:
    log_setup()
    parser = argparse.ArgumentParser(description="Wheel + Perp + Calendar")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true")
    g.add_argument("--execute", action="store_true")
    g.add_argument("--account", action="store_true")
    g.add_argument("--chain", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--adopt-state", action="store_true")
    args = parser.parse_args()
    cfg = load_config()
    try:
        if args.status:
            show_status(cfg)
        elif args.account:
            show_account(cfg)
        elif args.chain:
            show_chain(cfg)
        elif args.adopt_state:
            with live_execution_lock():
                return adopt_live_state(cfg)
        elif args.execute:
            with live_execution_lock():
                return run_strategy(cfg, execute=True)
        else:
            return run_strategy(cfg, execute=False)
    except Exception as exc:
        logger.error(f"错误: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
