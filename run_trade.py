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
from datetime import UTC, datetime

import pandas as pd

from backtest.research.factors import build_factor_frame
from common import LIVE_LOG_PATH, WHEEL_JOURNAL_PATH, ensure_output_dirs, load_config, log_setup
from data.cache import load_cache
from deribit.executor import OptionsRebalancer
from deribit.option_chain import fetch_deribit_option_chain
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import portfolio_mm_btc, simulate_portfolio_mm
from deribit.rest import DeribitRest
from execution.live_state import LiveExecutionState, positions_match
from execution.lock import live_execution_lock
from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import margin_config_from_dict
from models.perp import PERP_INSTRUMENT, btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from step1_data import run_step1
from step2_factor import run_step2
from strategy.tail_engine.cli import run_step3
from strategy.tail_engine.orchestrator import (
    _restamp_snapshot,
    latest_target_positions,
    propose_live_day,
    seed_exec_book_from_strategy,
)

logger = logging.getLogger(__name__)


def show_status(cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    # 实盘部署的主数据源是 execution_state.json（含真实成交/持仓/committed
    # 策略），离线研究 journal 只在无实盘状态时作回退（P2-28）。
    live_state = LiveExecutionState.load()
    if live_state is not None:
        logger.info(f"实盘状态: {live_state.status} ({live_state.updated_at})")
        logger.info(f"阶段: {live_state.phase}")
        logger.info(f"regime: {live_state.regime}")
        actual = live_state.actual_positions
        if actual:
            logger.info("实盘持仓:")
            for sym, qty in actual.items():
                if sym == PERP_COL:
                    logger.info(f"  Perp {abs(qty):.0f} 张 {'多' if qty > 0 else '空'}")
                else:
                    side = "卖" if qty < 0 else "买"
                    logger.info(f"  {side} {abs(qty):.1f} 张 {sym}")
        return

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
        # 离线模型 vs Deribit API 交叉校验（P1-14）：偏差超 pm_divergence_tolerance
        # 时取保守上界并明确标注，不再让 divergence 防线空转。show_account 无
        # 本地 cache，spot 用 perp mark 近似即可（仅作 divergence 相对比较）。
        mc = margin_config_from_dict(cfg)
        try:
            spot_hint = float(perp._limit_price("buy", 0.0) or 0.0)
        except Exception:
            spot_hint = 0.0
        mm_btc, mm_source = portfolio_mm_btc(
            [],
            last_pos,
            spot=spot_hint,
            mc=mc,
            rest=rebalancer.rest,
            currency=rebalancer.currency,
            spec=perp.spec,
        )
        logger.info(f"  portfolio MM ({mm_source}): {mm_btc:.6f} BTC")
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
    strategy: dict | None = None,
    commit_strategy: bool = False,
) -> None:
    previous = LiveExecutionState.load()
    existing_fills = list(previous.fills) if previous else []
    new_fills = _new_unique_fills(existing_fills, fills or [])
    # 不截断 fills（审计 D1/cluster 1，C4 回归根因）：reconcile 从 all_fills 重建
    # premium，gross_option_cashflow_btc 却无界累加；若 previous.fills 被 [-1000:]
    # 截断而 gross 不截，二者永久偏离 → committed premium 系统性低估、尾部预算被压低。
    # premium.ledger 本就随成交无界增长，截断 fills 只造成口径不一致。正式长跑部署应
    # 改为独立的成交事件账本 + 定期压缩，而非此处截断。
    all_fills = existing_fills + new_fills
    previous_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    option_cashflow = previous_cashflow + _option_cashflow(new_fills)

    if commit_strategy:
        committed_strategy = strategy
        committed_at = datetime.now(UTC).isoformat()
    else:
        # plan / partial / adopt：不推进策略账本
        committed_strategy = previous.strategy if previous else None
        committed_at = previous.strategy_committed_at if previous else ""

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
        strategy=committed_strategy,
        strategy_committed_at=committed_at,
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


def _snapshot_for_decision(cache: dict, decision_date: str, cfg: dict):
    """取决策日快照；缺省时 as-of 回退并 restamp。"""
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", 9))
    day = pd.Timestamp(decision_date)
    decision_ts = datetime(
        day.year, day.month, day.day, decision_hour_utc, 0, 0, tzinfo=UTC,
    )
    snapshots = cache["snapshots"]
    snap_by_date = {
        pd.Timestamp(s.timestamp).tz_localize(None).normalize(): s for s in snapshots
    }
    snap = snap_by_date.get(day.normalize())
    if snap is None:
        prior = [
            s for s in snapshots
            if pd.Timestamp(s.timestamp).tz_localize(None).normalize() <= day.normalize()
        ]
        snap = prior[-1] if prior else snapshots[0]
        snap = _restamp_snapshot(snap, decision_ts)
    return snap, day


def _resolve_from_committed_strategy(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    decision_date: str,
) -> tuple[dict[str, float], str, str, dict]:
    """有 committed strategy 时：单日 propose，禁止全量 mark 重放。"""
    cache = load_cache()
    run_step2(cfg)
    factor_df = build_factor_frame(cache, cfg)
    uc = cache["underlying_close"]
    col = uc.columns[0]
    snap, day = _snapshot_for_decision(cache, decision_date, cfg)
    if day.normalize() not in uc.index:
        spot = float(uc.iloc[-1, 0])
        iv_rank = float(factor_df["iv_rank"].iloc[-1])
        atm_raw = factor_df["atm_iv"].iloc[-1]
        regime = str(factor_df["regime"].iloc[-1])
        price_hist = uc[col]
    else:
        spot = float(uc.loc[day.normalize(), col])
        iv_rank = float(factor_df["iv_rank"].loc[day.normalize()])
        atm_raw = factor_df["atm_iv"].loc[day.normalize()]
        regime = str(factor_df["regime"].loc[day.normalize()])
        price_hist = uc[col].loc[: day.normalize()]
    atm_iv = float(atm_raw) if pd.notna(atm_raw) else None

    st, wings = strategy_from_dict(live_state.strategy)
    day_result = propose_live_day(
        st,
        wings,
        snap=snap,
        spot=spot,
        iv_rank=iv_rank,
        atm_iv=atm_iv,
        regime=regime,
        cfg=cfg,
        date=day,
        price_history=price_hist,
        exec_book=seed_exec_book_from_strategy(st, wings),
    )
    target = {
        k: float(v) for k, v in day_result.target_positions.items() if abs(v) > 1e-9
    }
    proposed = strategy_to_dict(day_result.state, day_result.wings)
    logger.info("使用 committed strategy 单日决策（P0-5），跳过全量 mark 重放")
    return target, day_result.phase, day_result.regime, proposed


def _resolve_strategy_target(
    cfg: dict,
    *,
    execute: bool,
    actual: dict[str, float] | None,
    decision_date: str,
) -> tuple[dict[str, float], str, str, dict | None]:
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
        and live_state.status == "confirmed"
        and cfg["execution"].get("one_decision_per_day", True)
    )
    if reuse_daily_target:
        logger.info(f"复用 {decision_date} 已持久化目标，避免同日重复决策")
        return (
            dict(live_state.desired_positions),
            live_state.phase,
            live_state.regime,
            live_state.strategy,
        )

    if live_state is not None and live_state.strategy:
        return _resolve_from_committed_strategy(
            cfg, live_state=live_state, decision_date=decision_date,
        )

    logger.warning(
        "无 committed strategy（冷启动/adopt）；全量 mark 重放生成目标，"
        "lot/premium 仅在首次 confirmed 执行后固化"
    )
    run_step2(cfg)
    positions, journal, final_st, final_wings = run_step3(
        cfg, persist=False, return_state=True,
    )
    last = journal[-1] if journal else {}
    phase = str(last.get("phase", ""))
    regime = str(last.get("regime", "normal"))
    proposed = strategy_to_dict(final_st, final_wings)
    return latest_target_positions(positions).to_dict(), phase, regime, proposed


def _projected_margin_allowed(
    cfg: dict,
    *,
    execute: bool,
    rebalancer: OptionsRebalancer,
    perp: PerpExecutor,
    summary: dict | None,
    target: dict[str, float],
    current: dict[str, float] | None = None,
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

    # 非空组合却返回 <=0：API 异常（rate-limit 截断 / simulated_positions 未识别 / 接口 bug），
    # 不得放行（审计 D5）——否则真实高 MM 组合越过上限被静默执行。
    # 带 divergence 容差的 portfolio_mm_btc（deribit/portfolio_margin.py）是独立防线但
    # 本调用点无 strategy shorts/tail 上下文，此处先做下界合理性 fail-closed。
    target_has_positions = any(abs(float(v)) > 1e-9 for v in target.values())
    if target_has_positions and projected_mm <= 0:
        message = "目标组合非空但 projected MM<=0（疑似 API 异常）"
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

    # 净减仓调仓（每个 symbol |target| ≤ |current| 且至少一个严格减小）降风险，
    # 即使目标组合 MM 仍超 new_risk 上限也应放行——否则账户卡在风险状态（P1-12）。
    if current:
        reduces_risk = all(
            abs(float(target.get(sym, 0.0))) <= abs(float(cur)) + 1e-9
            for sym, cur in current.items()
        ) and any(
            abs(float(target.get(sym, 0.0))) < abs(float(cur)) - 1e-9
            for sym, cur in current.items()
        )
        if reduces_risk:
            logger.info("目标组合为净减仓（降风险），越过 new_risk 上限放行")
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
    proposed_strategy: dict | None = None,
) -> int:
    order_ids: list[str] = []
    fills: list[dict] = []
    exec_cfg = cfg["execution"]
    perp_order_type = exec_cfg.get("perp_order_type", exec_cfg.get("order_type", "market"))
    perp_offset = exec_cfg.get("perp_limit_offset_pct", exec_cfg.get("limit_offset_pct", 0.002))
    try:
        # 先期权后 Perp：保护腿 / 短腿依赖屏障必须先确认，再开方向风险（审计 B2）。
        # 旧逻辑在 perp 风险增加时先开 Perp，保护失败会留下裸方向敞口。
        option_result = rebalancer.execute_rebalance(option_target, valuation_date=decision_date)
        order_ids.extend(option_result.confirmed_order_ids)
        fills.extend(getattr(option_result, "confirmed_orders", []))
        if not option_result.executed:
            raise RuntimeError("期权实际仓位未达到目标")

        if perp_plan:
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
            commit_strategy=False,
        )
        logger.error(f"调仓未完成，已保存 partial 状态: {exc}")
        return 1

    committed_blob: dict | None = None
    if proposed_strategy is not None:
        previous = LiveExecutionState.load()
        existing_fills = list(previous.fills) if previous else []
        new_fills = _new_unique_fills(existing_fills, fills)
        all_fills = existing_fills + new_fills
        # expected_cashflow = 总余额口径：独立 gross 累加器（previous.gross + 本轮增量），
        # 与 reconcile 从 all_fills 重建的 premium 交叉校验（审计 C4/C5）。
        prev_gross = previous.gross_option_cashflow_btc if previous else 0.0
        expected_cf = prev_gross + _option_cashflow(new_fills)
        st, wings = strategy_from_dict(proposed_strategy)
        st, wings = reconcile_strategy_to_actual(
            st,
            wings,
            confirmed,
            new_fills,
            decision_date=decision_date,
            previous_strategy=previous.strategy if previous else None,
            expected_cashflow=expected_cf,
            all_fills=all_fills,
        )
        committed_blob = strategy_to_dict(st, wings)

    _persist_live_state(
        decision_date=decision_date,
        status="confirmed",
        desired=target,
        actual=confirmed,
        order_ids=order_ids,
        fills=fills,
        phase=phase,
        regime=regime,
        strategy=committed_blob,
        commit_strategy=committed_blob is not None,
    )
    logger.info("所有订单已成交并完成最终仓位核对")
    return 0


def run_strategy(cfg: dict, execute: bool) -> int:
    cfg = dict(cfg)
    cfg["data"] = dict(cfg["data"])
    cfg["account"] = dict(cfg.get("account", {}))
    cfg["data"]["source"] = "deribit"

    execution_cfg = dict(cfg.get("execution", {}))
    if execute:
        # --execute 是真金白银路径：不允许被 execution.dry_run: true 静默降级，
        # 也不允许用户以为 dry_run=false 就进了实盘（审计 P1-9）。这里显式钉死。
        execution_cfg["dry_run"] = False
    else:
        execution_cfg["dry_run"] = True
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
        target_dict, phase, regime, proposed_strategy = _resolve_strategy_target(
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
        current=actual or {},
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
        # --plan：不 commit 新 strategy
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
        proposed_strategy=proposed_strategy,
    )


def main() -> int:
    ensure_output_dirs()
    log_setup(log_file=LIVE_LOG_PATH)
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
            dcfg = cfg.get("deribit", {})
            if not dcfg.get("testnet", False):
                logger.warning("=" * 60)
                logger.warning("*** MAINNET — 真实资金 ***")
                logger.warning(f"    host={dcfg.get('host', 'https://www.deribit.com')}")
                logger.warning("    即将按目标组合下单，不可撤销")
                logger.warning("=" * 60)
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
