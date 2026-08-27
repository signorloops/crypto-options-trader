"""执行编排：目标解析（committed strategy / 冷启动重放）与实盘下单编排。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pandas as pd

from data.cache import load_cache
from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.live_state import LiveExecutionState, positions_match
from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.perp import PERP_INSTRUMENT
from run_trade.live_state import (
    _actual_positions,
    _persist_live_state,
    _prepare_fill_state,
    _prepare_live_context,
)
from run_trade.margin_gate import _projected_margin_allowed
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


def _snapshot_for_decision(cache: dict, decision_date: str, cfg: dict):
    """取决策日快照；缺省时 as-of 回退并 restamp。

    无任何「已发生」快照时显式失败而非拿 snapshots[0] 静默吞下——
    旧兜底会把晚于决策日的未来快照标成决策时刻，正是回测侧 P2-24
    防前视要拦的场景（回测 continue 跳过；实盘必须 fail-closed）。
    """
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
        if not prior:
            raise RuntimeError(
                f"决策日 {decision_date} 之前没有任何期权链快照，拒绝用未来快照出目标"
            )
        snap = _restamp_snapshot(prior[-1], decision_ts)
    return snap, day


def _resolve_from_committed_strategy(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    decision_date: str,
) -> tuple[dict[str, float], str, str, dict]:
    """有 committed strategy 时：单日 propose，禁止全量 mark 重放。"""
    cache = load_cache()
    # run_step2 内部已 build_factor_frame 并落盘，直接复用返回值，避免重复计算。
    factor_df = run_step2(cfg)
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
    # run_step3 内部自行 load_cache + build_factor_frame，无需先跑 run_step2。
    positions, journal, final_st, final_wings = run_step3(
        cfg, persist=False, return_state=True,
    )
    last = journal[-1] if journal else {}
    phase = str(last.get("phase", ""))
    regime = str(last.get("regime", "normal"))
    proposed = strategy_to_dict(final_st, final_wings)
    return latest_target_positions(positions).to_dict(), phase, regime, proposed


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
        # 状态推进（load→去重→现金流）唯一归 _prepare_fill_state；此前这里是一份
        # 逐行拷贝，与 _persist_live_state 各算一遍（二次磁盘 IO + 重复去重）。
        previous, new_fills, all_fills, expected_cf = _prepare_fill_state(fills)
        # expected_cashflow = 总余额口径：独立 gross 累加器（previous.gross + 本轮增量），
        # 与 reconcile 从 all_fills 重建的 premium 交叉校验（审计 C4/C5）。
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
        logger.info("目标 Perp: 0 张")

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
