"""执行编排：目标解析（committed strategy / 冷启动重放）与实盘下单编排。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace

import pandas as pd

from config.loader import live_config_hash, live_config_json
from config.paths import cache_path_for
from data.cache import load_cache
from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.fills import normalize_order_id, option_fill_cashflow, validate_fill_record
from execution.intent_journal import (
    append_execution_intent,
    append_execution_result,
    describe_intents,
    unresolved_execution_intents,
)
from execution.live_state import (
    ADOPTED_PHASE,
    LiveExecutionState,
    StateContentError,
    StateReadError,
    emergency_journal_path,
    event_requires_manual_review,
    json_safe_evidence,
    position_residuals,
    positions_match,
    resolve_state_path,
    unacknowledged_emergency_events,
)
from execution.lock import mark_live_lock_history
from execution.orders import fill_average_price
from execution.strategy_state import (
    UnrepresentablePositionsError,
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_from_positions,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import estimate_portfolio_mm, margin_config_from_dict, stress_legs_from_positions
from models.option_math import (
    DEFAULT_DECISION_HOUR_UTC,
    expiry_date,
    is_settled,
    parse_option_symbol,
)
from models.perp import PERP_INSTRUMENT, get_perp_spec, get_perp_symbol
from run_trade.convergence import LazyMarket, converge_live_state, decision_ts_for, describe
from run_trade.emergency import emergency_reduce_on_refusal
from run_trade.margin_gate import (
    _position_drift_details,
    _positions_differ,
    _post_plan_risk_allowed,
    _projected_margin_allowed,
)
from run_trade.session import (
    _actual_positions,
    _persist_live_state,
    _prepare_fill_state,
    _prepare_live_context,
    _require_consistent_cashflow,
    journal_persist_failure,
    persist_converged_strategy,
    strategy_book_matches,
)
from run_trade.state_errors import MarketDataUnavailable, StateConsistencyError
from step1_data import run_step1
from step2_factor import run_step2
from strategy.tail_engine.orchestrator import (
    propose_live_day,
    resolve_decision_snapshot,
    seed_exec_book_from_strategy,
)
from strategy.wheel import WheelState

logger = logging.getLogger(__name__)


def _snapshot_for_decision(cache: dict, decision_date: str, cfg: dict):
    """取决策日快照；缺省时 as-of 回退并 restamp。

    委托 orchestrator.resolve_decision_snapshot(on_missing="raise")——
    实盘必须 fail-closed：无任何「已发生」快照时显式失败而非拿未来快照
    静默出真金目标（与回测 P2-24 防前视同一规则、不同缺省策略）。
    """
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    snap, _decision_ts = resolve_decision_snapshot(
        cache["snapshots"], decision_date, decision_hour_utc, on_missing="raise",
    )
    return snap, pd.Timestamp(decision_date)


def decision_time_check(cfg: dict, decision_date: str, now: pd.Timestamp | None = None) -> str | None:
    """实盘运行时刻守卫（硬伤审查 #6）：返回违规说明，None = 可以决策。

    策略把「决策日 + wheel.decision_hour_utc」当作决策时刻：当日到期腿视为已由
    交易所在 08:00 UTC 交割。若 cron / 手动在交割之前运行，策略会把仍在交易
    的腿当作已结算移出状态、按 spot 估一个结算额，同日再开新腿——状态与交易所
    永久分叉。
    """
    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    decision_ts = pd.Timestamp(decision_date).tz_localize("UTC") + pd.Timedelta(hours=hour)
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    if now < decision_ts:
        return (
            f"当前 {now:%Y-%m-%d %H:%M} UTC 早于决策时刻 {decision_ts:%Y-%m-%d %H:%M} UTC"
            "（须在 08:00 UTC 交割之后运行；cron 建议 wheel.decision_hour_utc 之后几分钟）"
        )
    return None


def _delivery_price_map(cache: dict) -> dict[str, float]:
    """cache["delivery_prices"]（日期 → 交割价）→ {"YYYY-MM-DD": price}。"""
    series = cache.get("delivery_prices")
    if not isinstance(series, pd.Series) or series.empty:
        return {}
    return {
        pd.Timestamp(day).date().isoformat(): float(price)
        for day, price in series.items()
        if pd.notna(price) and float(price) > 0
    }


def _missing_settlement_prices(
    st,
    wings: dict,
    decision_ts: pd.Timestamp,
    delivery: dict[str, float],
) -> list[str]:
    """已过交割时刻、但交割价表里没有其到期日价格的腿/翼。"""
    missing: list[str] = []
    for quote in [leg.quote for leg in st.shorts] + [quote for quote, _qty in wings.values()]:
        if is_settled(quote.expiry_str, decision_ts) and expiry_date(quote.expiry_str).isoformat() not in delivery:
            missing.append(quote.raw_symbol)
    return missing


def _propose_single_day(
    cfg: dict,
    *,
    st,
    wings: dict,
    decision_date: str,
    execute: bool,
    cache: dict | None = None,
) -> tuple[dict[str, float], str, str, dict]:
    """从给定策略状态做单日决策（committed strategy 与冷启动共用）。"""
    cache = cache if cache is not None else load_cache(cache_path_for(cfg))
    factor_df = run_step2(cfg, cache=cache, persist=execute)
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

    # 到期腿按各自到期日的交易所交割价结算（硬伤审查 #6）；缺价时 execute fail-closed
    delivery = _delivery_price_map(cache)
    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    missing = _missing_settlement_prices(st, wings, day.normalize() + pd.Timedelta(hours=hour), delivery)
    if missing:
        message = f"已到期合约缺少 Deribit 交割价: {', '.join(missing)}"
        if execute:
            raise RuntimeError(message + "（拒绝以 spot 近似结算真实仓位）")
        logger.warning(message + "，plan 模式以当日 spot 近似")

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
        delivery_price=delivery or None,
    )
    target = {
        k: float(v) for k, v in day_result.target_positions.items() if abs(v) > 1e-9
    }
    proposed = strategy_to_dict(day_result.state, day_result.wings)
    return target, day_result.phase, day_result.regime, proposed


def _resolve_from_committed_strategy(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    decision_date: str,
    execute: bool = False,
    cache: dict | None = None,
) -> tuple[dict[str, float], str, str, dict]:
    """有 committed strategy 时：单日 propose，禁止全量 mark 重放。"""
    st, wings = strategy_from_dict(live_state.strategy)
    result = _propose_single_day(cfg, st=st, wings=wings, decision_date=decision_date, execute=execute, cache=cache)
    logger.info("使用 committed strategy 单日决策（P0-5），跳过全量 mark 重放")
    return result


def _resolve_cold_start(
    cfg: dict,
    *,
    actual: dict[str, float] | None,
    decision_date: str,
    execute: bool,
    cache: dict | None = None,
) -> tuple[dict[str, float], str, str, dict]:
    """无 committed strategy：以交易所真实仓位为起点做单日决策（硬伤审查 #8）。

    旧实现对整段历史做 mark 重放，取「假想历史的终态」作为目标——一个空账户
    首次 --execute 会直接建出一组历史上某天开的、此刻未必合理的仓位；已有
    仓位的账户（--adopt-state 之后）则会被调成与其真实仓位无关的目标。
    """
    positions = {k: float(v) for k, v in (actual or {}).items() if abs(float(v)) > 1e-9}
    # 无交易所访问的 --plan 以 adopt 记录的仓位为起点，其中可能有此后已交割的期权：
    # 交易所早已没有这些仓位，且它们不在当日快照里（strategy_from_positions 会拒绝）。
    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    decision_ts = pd.Timestamp(decision_date).tz_localize("UTC") + pd.Timedelta(hours=hour)
    settled = sorted(
        symbol for symbol in positions
        if (parsed := parse_option_symbol(symbol)) and is_settled(parsed.expiry_str, decision_ts)
    )
    if settled:
        logger.warning(f"起点仓位中已交割的期权不计入冷启动（交割盈亏不在本次预览里）: {settled}")
        positions = {k: v for k, v in positions.items() if k not in settled}
    cache = cache if cache is not None else load_cache(cache_path_for(cfg))
    if positions:
        snap, _day = _snapshot_for_decision(cache, decision_date, cfg)
        spot = float(cache["underlying_close"].iloc[-1, 0])
        try:
            st, wings = strategy_from_positions(
                positions, snap=snap, spot=spot, decision_date=decision_date,
                daily_max_dte=int(cfg.get("wheel", {}).get("daily_max_dte", 3)),
            )
        except UnrepresentablePositionsError as exc:
            # 与 _converge_partial_basis 同口径（复审 B-1）：仓位无法表示（多头 perp / 同向
            # 多条多头期权 / 快照外合约）是状态类失败，进降风险通道。只包这一种：上面取
            # cache / 快照 / spot 失败与其后的 propose 异常照旧不进通道。
            raise StateConsistencyError(f"冷启动重建失败（交易所仓位无法表示）: {exc}") from exc
        logger.warning(f"无 committed strategy：由交易所实际仓位重建策略状态（{len(positions)} 个仓位），单日决策")
    else:
        st, wings = WheelState(), {}
        logger.warning("无 committed strategy：从空仓开始单日决策（不做历史重放）")
    return _propose_single_day(cfg, st=st, wings=wings, decision_date=decision_date, execute=execute, cache=cache)


def _check_strategy_basis(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    actual: dict[str, float] | None,
    decision_date: str,
    execute: bool,
) -> None:
    """committed strategy 必须就是交易所的仓位才能据以决策（F4 / SoundBasis）。

    例外：同日 partial 重跑——strategy 仍是当日起点账本，同日重新 propose 得到
    同一目标，重跑收敛（设计 C3）。partial 次日不再走到这里报不一致：
    _resolve_strategy_target 先做自动收敛（_converge_partial_basis，审查 P1-1），
    这里对收敛结果再核一遍。其余不一致（崩溃后仓位与记录不符、adopt 保留了旧
    strategy）在 execute 下拒绝（run_strategy 随后按实际仓位跑降风险通道），提示
    --adopt-state；plan 模式只告警。
    """
    if actual is None:
        return
    same_day_redo = live_state.status == "partial" and live_state.decision_date == decision_date
    if same_day_redo:
        return
    consistent, mismatches = strategy_book_matches(
        live_state.strategy,
        actual,
        valuation_date=decision_date,
        option_tolerance=float(cfg["execution"].get("rebalance_threshold", 0.1)),
    )
    if consistent:
        return
    message = (
        f"committed strategy（{live_state.strategy_committed_at or '?'}）与交易所仓位不一致: "
        + "; ".join(mismatches)
        + "。请人工核对后运行 --adopt-state（将由实际仓位重建策略）"
    )
    if execute:
        raise StateConsistencyError(message)
    logger.warning(message)


def _needs_partial_convergence(live_state: LiveExecutionState, decision_date: str) -> bool:
    """上一轮停在 partial、且是更早的决策日：committed strategy 已不是交易所仓位。"""
    return (
        live_state.status == "partial"
        and bool(live_state.decision_date)
        and live_state.decision_date < decision_date
        and bool(live_state.strategy or live_state.pending_strategy)
    )


def _converge_partial_basis(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    actual: dict[str, float] | None,
    decision_date: str,
    execute: bool,
    cache: dict | None = None,
) -> LiveExecutionState:
    """partial 次日自动收敛（审查 P1-1）：按交易所仓位重建 committed strategy，保留策略字段。

    规则见 execution/strategy_state.converge_partial_strategy。收敛结果再过一遍
    strategy_book_matches（不一致即 RuntimeError，交给降风险通道）；execute 下先落盘
    （审计记录进 audit_log）再决策，plan 只在内存里用。无交易所仓位（plan 无凭据）时
    以 partial 记录的仓位为准。

    异常分类（复审 B1）：收敛失败包成 ``StateConsistencyError``（仓位无法表示 /
    收敛结果仍与交易所不一致）——只有这一类进降风险通道；行情取不到
    （``MarketDataUnavailable``）与落盘失败照旧上抛，不进通道。
    """
    current = dict(actual) if actual is not None else dict(live_state.actual_positions)
    try:
        blob, audit = converge_live_state(
            cfg,
            live_state,
            actual=current,
            decision_date=decision_date,
            decision_ts=decision_ts_for(cfg, decision_date),
            market=LazyMarket(cfg, decision_date, cache_loader=lambda: cache if cache is not None else load_cache(cache_path_for(cfg))),
        )
    except MarketDataUnavailable:
        raise  # 行情不可用不是状态不一致：拒绝但不触发真实买回
    except Exception as exc:
        raise StateConsistencyError(
            f"partial 次日自动收敛失败: {type(exc).__name__}: {exc}"
        ) from exc
    logger.warning(
        f"上一轮 {live_state.decision_date} 停在 partial：已按交易所仓位自动收敛 committed strategy"
        f"（{describe(audit)}）"
    )
    if execute:
        return persist_converged_strategy(live_state, blob, audit)
    return replace(live_state, strategy=blob, pending_strategy=None)


def _check_local_state_content(live_state: LiveExecutionState) -> None:
    """本地状态「合法 JSON、字段非法」→ ``StateConsistencyError``（复审 B-2）。

    修复前字段非法的文件照样构造成对象，随后在 ``positions_match`` / ``strategy_from_dict``
    / 保证金闸门 / 落盘处抛 KeyError、AttributeError 等普通异常，不进通道。这里在任何决策
    之前一次核对：逐字段形状（``LiveExecutionState.content_problems``）+ strategy /
    pending_strategy 用真实反序列化器试解析（``strategy_problems``）——与 ``load()`` 抛
    ``StateContentError`` 用的是同一套核对。

    与 P3-5 的边界：文件不可读 / JSON 损坏 / 根本不是状态文件 / 仅剩 .bak 是
    ``StateReadError``（拒绝、不进通道），不经过这里。

    字段核对覆盖顶层仓位合约名和到期日。试解析同时核对 premium.ledger 条目、
    quote 数值等嵌套字段。与交易所实际仓位的一致性由后续 positions_match 核对。
    """
    problems = live_state.content_problems() + live_state.strategy_problems()
    if problems:
        raise StateConsistencyError(
            "本地状态内容非法（合法 JSON、字段损坏）: " + "; ".join(problems)
            + "。请人工修复状态文件（可对照 .bak）后再运行 --adopt-state"
        )


def _position_sign_flips(expected: dict[str, float], actual: dict[str, float]) -> list[str]:
    """方向相反的仓位差（即使绝对差在容差内也不是合法量化残差）。"""
    flips: list[str] = []
    for symbol in sorted(set(expected) | set(actual)):
        exp_qty = float(expected.get(symbol, 0.0))
        act_qty = float(actual.get(symbol, 0.0))
        if abs(exp_qty) > 1e-9 and abs(act_qty) > 1e-9 and (exp_qty > 0) != (act_qty > 0):
            flips.append(f"{symbol}: desired={exp_qty:+g}, confirmed={act_qty:+g}")
    return flips


def _resolve_same_day_confirmed_reuse(
    cfg: dict,
    *,
    live_state: LiveExecutionState,
    actual: dict[str, float] | None,
    decision_date: str,
) -> tuple[dict[str, float], str, str, dict | None]:
    """同日 confirmed 复用校验（审计 A-02）：不得盲信 desired_positions。

    复用前强制核对：
    1. 当前版本（v2）与必填字段完整存在（禁止缺键被默认补空）；
    2. desired_positions 与 confirmed actual_positions（及交易所实际仓位）一致、无方向反转；
    3. strategy 存在时，策略账本同时与 confirmed actual_positions、desired_positions（及交易所仓位）一致；
    4. 合法量化差额（期权 < rebalance_threshold、永续 < 1 张且同向）显式记录并按已确认仓位复用，
       避免残差在同日重跑中触发新增风险或意外下单。
    """
    schema_problems = live_state.reuse_schema_problems()
    if schema_problems:
        raise StateConsistencyError(
            "同日 confirmed 复用校验失败: " + "; ".join(schema_problems)
        )

    opt_tol = float(cfg.get("execution", {}).get("rebalance_threshold", 0.1))

    matched_confirmed, mismatches_confirmed = positions_match(
        live_state.desired_positions,
        live_state.actual_positions,
        valuation_date=decision_date,
        option_tolerance=opt_tol,
    )
    flips_confirmed = _position_sign_flips(live_state.desired_positions, live_state.actual_positions)
    if not matched_confirmed or flips_confirmed:
        details = mismatches_confirmed + [f"方向反转({item})" for item in flips_confirmed]
        raise StateConsistencyError(
            "同日 confirmed 状态 desired_positions 与 actual_positions 不一致: " + "; ".join(details)
        )

    if actual is not None:
        matched_actual, mismatches_actual = positions_match(
            live_state.actual_positions,
            actual,
            valuation_date=decision_date,
            option_tolerance=opt_tol,
        )
        if not matched_actual:
            raise StateConsistencyError(
                "同日 confirmed 状态 actual_positions 与交易所仓位不一致: " + "; ".join(mismatches_actual)
            )
        matched_des_act, mismatches_des_act = positions_match(
            live_state.desired_positions,
            actual,
            valuation_date=decision_date,
            option_tolerance=opt_tol,
        )
        flips_des_act = _position_sign_flips(live_state.desired_positions, actual)
        if not matched_des_act or flips_des_act:
            details = mismatches_des_act + [f"方向反转({item})" for item in flips_des_act]
            raise StateConsistencyError(
                "同日 confirmed 状态 desired_positions 与交易所仓位不一致: " + "; ".join(details)
            )

    if live_state.strategy is not None:
        for label, positions in (
            ("actual_positions", live_state.actual_positions),
            ("desired_positions", live_state.desired_positions),
            *((("交易所仓位", actual),) if actual is not None else ()),
        ):
            consistent, mismatches = strategy_book_matches(
                live_state.strategy,
                positions,
                valuation_date=decision_date,
                option_tolerance=opt_tol,
            )
            if not consistent:
                raise StateConsistencyError(
                    f"同日 confirmed 状态 committed strategy 与 {label} 不一致: "
                    + "; ".join(mismatches)
                )

    residuals = position_residuals(
        live_state.desired_positions,
        live_state.actual_positions,
        option_tolerance=opt_tol,
    )
    if residuals:
        logger.info(
            "复用 %s confirmed 目标：检测到合法量化残差，按已确认仓位复用（不新增风险）: %s",
            decision_date,
            "; ".join(residuals),
        )
    else:
        logger.info(f"复用 {decision_date} 已持久化目标，避免同日重复决策")
    return (
        dict(live_state.actual_positions),
        live_state.phase,
        live_state.regime,
        live_state.strategy,
    )


def _resolve_strategy_target(
    cfg: dict,
    *,
    execute: bool,
    actual: dict[str, float] | None,
    decision_date: str,
    cache: dict | None = None,
) -> tuple[dict[str, float], str, str, dict | None]:
    """解析本轮目标。失败分类见 run_trade/state_errors.py：只有 ``StateConsistencyError``
    （本地状态内容非法 / 与交易所不一致 / 收敛失败 / 冷启动仓位无法表示）进降风险通道。"""
    # load() 的两类失败分开处理：StateReadError（不可读 / JSON 损坏 / 非状态文件 / 仅剩 .bak，
    # P3-5）原样上抛——拒绝执行、不进降风险通道；StateContentError（合法 JSON、字段非法）
    # 取出照原样构造的对象，交给下面的内容核对归为 StateConsistencyError（复审 B-2）。
    try:
        live_state = LiveExecutionState.load()
    except StateContentError as exc:
        live_state = exc.state
    if live_state is not None:
        _check_local_state_content(live_state)
        if execute:
            # 在同日复用、partial 收敛和新决策之前拒绝分叉，避免成交后才发现。
            try:
                _require_consistent_cashflow(live_state.fills, live_state.gross_option_cashflow_btc)
            except StateReadError as exc:
                raise StateConsistencyError(str(exc)) from exc
        if live_state.manual_review_required:
            raise StateConsistencyError(
                "上次降风险通道已触发紧急买回，当前处于待人工核对状态；"
                "请核对账户持仓与成交记录后运行 --adopt-state 明确采纳，方可恢复自动决策"
            )
    # 复审 R1 / R6：无论主状态检查点是否存在，均按生效状态路径核查独立降风险事件日志与检查点缺口。
    source_path = resolve_state_path(live_state=live_state)
    pending_emergency = [
        ev for ev in unacknowledged_emergency_events(source_path)
        if event_requires_manual_review(ev)
    ]
    if pending_emergency:
        raise StateConsistencyError(
            f"存在 {len(pending_emergency)} 条未核对的独立降风险事件记录；"
            "请核对账户持仓与独立事件日志后运行 --adopt-state 明确采纳，方可恢复自动决策"
        )
    if live_state is None and emergency_journal_path(source_path).exists():
        raise StateConsistencyError(
            "未找到主状态文件与 .bak 检查点，但存在独立降风险事件日志（存在历史检查点缺口）；"
            "拒绝直接冷启动，请先恢复检查点或核对后运行 --adopt-state"
        )
    # 审计 B-07：上一轮下单后、主状态保存前中断（只有意图、没有结果行）——本地 fills 可能
    # 漏记交易所真实成交。日志损坏抛 StateReadError（拒绝、不进降风险通道）。
    open_intents = unresolved_execution_intents(source_path)
    if open_intents:
        raise StateConsistencyError(
            f"存在 {len(open_intents)} 条未闭合的执行意图（上一轮可能在下单与状态落盘之间中断，成交可能漏记）: "
            + describe_intents(open_intents)
            + "。请核对交易所成交与挂单后运行 --adopt-state（将按 label 清扫成交缺口）"
        )
    if execute and live_state and live_state.config_hash and live_state.config_hash != live_config_hash(cfg):
        logger.warning("生效配置与上次执行不同，上次 SHA256=%s", live_state.config_hash)
    if execute and actual is not None:
        if live_state is None and actual:
            raise StateConsistencyError("账户已有仓位但无本地实盘状态；请先运行 --adopt-state")
        if live_state is not None:
            matched, mismatches = positions_match(
                live_state.actual_positions,
                actual,
                valuation_date=decision_date,
                option_tolerance=float(cfg["execution"].get("rebalance_threshold", 0.1)),
            )
            if not matched:
                raise StateConsistencyError("本地状态与交易所仓位不一致: " + "; ".join(mismatches))

    reuse_daily_target = (
        live_state is not None
        and live_state.decision_date == decision_date
        and live_state.status == "confirmed"
        and live_state.phase != ADOPTED_PHASE
        and cfg["execution"].get("one_decision_per_day", True)
    )
    if reuse_daily_target:
        return _resolve_same_day_confirmed_reuse(
            cfg,
            live_state=live_state,
            actual=actual,
            decision_date=decision_date,
        )

    if live_state is not None and _needs_partial_convergence(live_state, decision_date):
        live_state = _converge_partial_basis(
            cfg, live_state=live_state, actual=actual, decision_date=decision_date, execute=execute, cache=cache,
        )

    if live_state is not None and live_state.strategy:
        _check_strategy_basis(cfg, live_state=live_state, actual=actual,
                              decision_date=decision_date, execute=execute)
        return _resolve_from_committed_strategy(
            cfg, live_state=live_state, decision_date=decision_date, execute=execute, cache=cache,
        )

    # 起点仓位：交易所实际（execute 已校验与本地一致）→ adopt 记录的仓位 → 空仓
    start_positions = actual if actual is not None else (
        dict(live_state.actual_positions) if live_state is not None else {}
    )
    return _resolve_cold_start(
        cfg, actual=start_positions, decision_date=decision_date, execute=execute, cache=cache,
    )


def _expected_step_actions(sub_plan: dict | None, count: int) -> list[str]:
    if not sub_plan or count <= 0:
        return [""] * max(count, 0)
    steps = list(sub_plan.get("steps") or [])
    if len(steps) == count:
        return [str(step.get("action", "")).strip().lower() for step in steps]
    unique_actions = {
        str(step.get("action", "")).strip().lower()
        for step in steps
        if str(step.get("action", "")).strip().lower() in {"buy", "sell"}
    }
    if len(unique_actions) == 1:
        only = next(iter(unique_actions))
        return [only] * count
    plan_action = str(sub_plan.get("action", "")).strip().lower()
    if plan_action in {"buy", "sell"}:
        return [plan_action] * count
    return [""] * count


def _perp_fill_records(
    result: dict | None,
    symbol: str,
    *,
    sub_plan: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """将永续回包转为持久化成交记录，并与已知下单步骤关联核验方向（复审 R10）。

    返回 (records, contradicted_raw_orders)。若回包省略 direction 且步骤方向唯一明确，
    自动补齐该步骤方向；若回包携带的 direction 与步骤方向矛盾，记入 contradicted_raw_orders
    触发待人工核对 partial，绝不伪造方向落 confirmed。
    """
    orders = list((result or {}).get("orders", []))
    expected_actions = _expected_step_actions(sub_plan, len(orders))
    records: list[dict] = []
    contradicted: list[dict] = []
    for order, expected in zip(orders, expected_actions, strict=False):
        raw_dir = order.get("direction")
        dir_str = str(raw_dir).strip().lower() if isinstance(raw_dir, str) else ""
        if raw_dir is None or (isinstance(raw_dir, str) and not dir_str):
            action = expected
        elif isinstance(raw_dir, str) and (not expected or dir_str == expected):
            action = dir_str
        else:
            contradicted.append({"instrument": symbol, **dict(order)})
            continue
        records.append(
            {
                "instrument": symbol,
                "action": action,
                "order_id": normalize_order_id(order.get("order_id")),
                "order_state": str(order.get("order_state", "filled")),
                "filled_amount": float(order.get("filled_amount", 0.0) or 0.0),
                "average_price": fill_average_price(order),
            }
        )
    return records, contradicted


def _split_perp_plan(plan: dict | None) -> tuple[dict | None, dict | None]:
    """Perp 计划 → (减仓子计划, 加仓子计划)，按 |仓位| 方向切分。

    切分树（orders_common.slices）给出的 reduce_only 步骤（减仓 / 反转先平）
    只降 Perp 风险，非 reduce_only 步骤（开仓 / 反转后开）增加 Perp 风险。
    反转时减仓子计划的目标为 0，加仓子计划从 0 开到最终目标。
    """
    if not plan:
        return None, None
    if not plan.get("steps"):  # 单步旧格式：整体归入一侧
        return (plan, None) if plan.get("reduce_only", False) else (None, plan)
    steps = list(plan["steps"])
    reduce_steps = [step for step in steps if step.get("reduce_only", False)]
    increase_steps = [step for step in steps if not step.get("reduce_only", False)]
    target = float(plan["target_contracts"])

    def sub(part: list[dict], sub_target: float, current: float | None) -> dict | None:
        if not part:
            return None
        out = dict(plan)
        out.update(
            steps=part,
            amount=sum(float(step.get("amount", 0.0)) for step in part),
            action=part[0]["action"] if len(part) == 1 else "rebalance",
            target_contracts=sub_target,
        )
        if current is not None:
            out["current_contracts"] = current
        return out

    reduce_target = 0.0 if increase_steps else target
    reduce_plan = sub(reduce_steps, reduce_target, None)
    increase_plan = sub(increase_steps, target, reduce_target if reduce_steps else None)
    if reduce_plan and increase_plan:
        # 反转的后半段：hook C 只在减仓子计划足额确认后运行（屏障），开新仓失败时
        # 账户停在 Perp 归零。拆分后子计划只剩一步，PerpExecutor 据此标记仍做
        # 同轮补偿（审计 P1-7）。
        increase_plan["reversal_open"] = True
    return reduce_plan, increase_plan


def _fill_cashflow_is_finite(fill: dict) -> bool:
    """单笔期权成交的现金流是否可估且有限（复审 N1：各字段有限而乘积溢出为 inf 的回包）。"""
    try:
        cashflow = option_fill_cashflow(fill)
    except (ValueError, TypeError):
        return False
    return cashflow is None or math.isfinite(cashflow)


def _partition_valid_fills(candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    valid: list[dict] = []
    invalid: list[dict] = []
    for idx, fill in enumerate(candidates):
        if validate_fill_record(fill, idx) or not _fill_cashflow_is_finite(fill):
            invalid.append(fill)
        else:
            valid.append(fill)
    return valid, invalid


def _persist_partial_or_journal(
    *,
    all_fills: list[dict],
    decision_date: str,
    error: Exception,
    **persist_kwargs,
) -> None:
    """成交后 except 分支的 partial 落盘；save 自检/IO 失败时兜底写独立日志再上抛（复审 N1）。

    此前这里直接调用 _persist_live_state：写前自检一旦拒绝（如合计现金流溢出、proposed_strategy
    含反序列化器会拒绝的字段），异常在订单已成交后逃出，本轮 fills 一笔都不落盘。
    """
    try:
        _persist_live_state(decision_date=decision_date, **persist_kwargs)
    except Exception as persist_exc:
        journal_persist_failure(
            decision_date=decision_date,
            kind="execution_persist_failure",
            raw_fills=all_fills,
            error=persist_exc,
            audit={
                "kind": "execution_persist_failure",
                "outcome": "persist_failed",
                "status": str(persist_kwargs.get("status", "")),
                "phase": str(persist_kwargs.get("phase", "")),
                "trigger_error": f"{type(error).__name__}: {error}",
                "config_hash": str(persist_kwargs.get("config_hash", "")),
            },
        )
        raise


def _execution_intent(
    option_target: dict[str, float],
    option_plan,
    perp,
    perp_sub_plans: list[dict | None],
) -> tuple[list[dict], list[str], bool]:
    """本轮可能提交的订单（合约 / 方向 / 数量 / 确定性 label）与涉及合约（审计 B-07）。

    返回 (orders, instruments, may_submit)。option_plan 为 None 时执行器内部重新规划，
    label 事先未知：只列合约，采纳核对按 label 前缀清扫覆盖。永续补偿单同理。
    """
    orders: list[dict] = []
    instruments: set[str] = set(option_target)
    for order in getattr(option_plan, "orders", None) or []:
        instruments.add(order.instrument)
        if order.label:
            orders.append({
                "instrument": order.instrument,
                "action": order.action,
                "amount": float(order.amount),
                "label": order.label,
                "phase": order.phase,
                "reduce_only": bool(order.reduce_only),
            })
    perp_symbol = getattr(perp, "symbol", PERP_INSTRUMENT)
    label_of = getattr(perp, "_order_label", None)
    for sub in perp_sub_plans:
        if not sub:
            continue
        instruments.add(perp_symbol)
        for index, step in enumerate(sub.get("steps") or [sub]):
            try:
                label = label_of(step, sub, index) if callable(label_of) else ""
            except Exception:
                label = ""
            if label and step.get("action") in ("buy", "sell"):
                orders.append({
                    "instrument": perp_symbol,
                    "action": step["action"],
                    "amount": float(step.get("amount", 0.0)),
                    "label": label,
                    "phase": "perp",
                    "reduce_only": bool(step.get("reduce_only", False)),
                })
    may_submit = option_plan is None or bool(getattr(option_plan, "orders", None)) or any(perp_sub_plans)
    return orders, sorted(instruments), may_submit


def _close_execution_intent(intent_id: str | None, *, decision_date: str, status: str, order_ids: list[str]) -> bool:
    """主状态保存成功后追加结果行；失败只告警（意图保持未闭合 → 下一轮拦截、巡检告警）。"""
    if not intent_id:
        return True
    try:
        append_execution_result(intent_id, decision_date=decision_date, status=status, order_ids=order_ids)
    except Exception:
        logger.critical(
            "执行意图 %s 结果行写入失败（主状态已保存为 %s）：下一轮将按未闭合意图拦截，"
            "请核对后运行 --adopt-state", intent_id, status, exc_info=True,
        )
        return False
    return True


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
    option_plan=None,
) -> int:
    config_hash = live_config_hash(cfg)
    order_ids: list[str] = []
    fills: list[dict] = []
    unverified_fills: list[dict] = []
    option_fills_collected = False
    planning_skips = getattr(option_plan, "planning_skips", None)
    exec_cfg = cfg["execution"]
    perp_order_type = exec_cfg.get("perp_order_type", exec_cfg.get("order_type", "market"))
    perp_offset = exec_cfg.get("perp_limit_offset_pct", exec_cfg.get("limit_offset_pct", 0.002))
    perp_symbol = getattr(perp, "symbol", PERP_INSTRUMENT)
    perp_errors: list[Exception] = []

    def perp_hook(sub_plan: dict) -> bool:
        """在期权腿之间执行一段 Perp 子计划；成交落入 fills，异常留待落 partial。"""
        try:
            perp_result = perp.execute_plan(
                sub_plan,
                dry_run=False,
                order_type=perp_order_type,
                limit_offset_pct=perp_offset,
            )
        except Exception as exc:
            prior_orders = getattr(exc, "confirmed_orders", None)
            if prior_orders:
                # PerpExecutionError：已成交步骤并入 fills，否则权利金/仓位账目丢失。
                mapped, bad = _perp_fill_records({"orders": prior_orders}, perp_symbol, sub_plan=sub_plan)
                fills.extend(mapped)
                unverified_fills.extend(bad)
                order_ids.extend(normalize_order_id(order.get("order_id")) for order in prior_orders)
            prior_unverified = getattr(exc, "unverified_orders", None)
            if prior_unverified:
                unverified_fills.extend(
                    {"instrument": perp_symbol, **dict(order)}
                    for order in prior_unverified
                    if isinstance(order, dict)
                )
                order_ids.extend(
                    normalize_order_id(order.get("order_id"))
                    for order in prior_unverified
                    if isinstance(order, dict)
                )
            perp_errors.append(exc)
            return False
        order_ids.extend(
            normalize_order_id(order.get("order_id"))
            for order in (perp_result or {}).get("orders", [])
        )
        mapped, bad = _perp_fill_records(perp_result, perp_symbol, sub_plan=sub_plan)
        fills.extend(mapped)
        if bad:
            unverified_fills.extend(bad)
            perp_errors.append(RuntimeError(f"{perp_symbol} 成交回包方向与下单步骤矛盾"))
            return False
        return True

    # 降风险屏障顺序（specs/tla RebalanceOrdering FIX，F3）：
    #   A 买回短腿 → Perp 减仓 → B 买保护 → Perp 加仓 → C 卖旧保护 → D 开新短腿
    # 旧顺序「期权全部 → executed 才跑 Perp」在 Wheel 接管/行权当日先卖新短腿：
    # 备兑 Call 先于 Perp 多头 / BTC 本位下 Put 先于 USD 覆盖，Perp 失败即裸空到下一轮。
    # 保护腿仍先于 Perp 加仓（审计 B2 的约束保留）。
    reduce_plan, increase_plan = _split_perp_plan(perp_plan)
    # 审计 B-07：成交先落在内存、整轮结束才写主状态。下单前先把本轮意图追加到独立
    # JSONL；进程在两者之间被强杀时意图没有结果行，下一轮据此拦截、--adopt-state
    # 按合约 + label 前缀向交易所清扫成交缺口。意图写不进去 → 不下单。
    intent_orders, intent_instruments, may_submit = _execution_intent(
        option_target, option_plan, perp, [reduce_plan, increase_plan],
    )
    intent_id: str | None = None
    if may_submit:
        try:
            intent_id = append_execution_intent(
                decision_date=decision_date, orders=intent_orders, instruments=intent_instruments,
            )
        except Exception as exc:
            logger.error(f"下单前无法持久化执行意图日志，拒绝下单（审计 B-07）: {type(exc).__name__}: {exc}")
            return 1
    phase_hooks = {}
    if reduce_plan:
        phase_hooks["B"] = lambda: perp_hook(reduce_plan)
    if increase_plan:
        phase_hooks["C"] = lambda: perp_hook(increase_plan)
    try:
        # option_plan（审计 #7）：把 run_strategy 已规划并展示给操作员的 plan
        # 直接传入——execute_rebalance 不再二次规划，审阅的 plan 即执行的 plan。
        option_result = rebalancer.execute_rebalance(
            option_target, valuation_date=decision_date, plan=option_plan,
            phase_hooks=phase_hooks,
        )
        order_ids.extend(option_result.confirmed_order_ids)
        fills.extend(getattr(option_result, "confirmed_orders", []))
        option_fills_collected = True
        planning_skips = getattr(option_result, "planning_skips", planning_skips)
        if perp_errors:
            raise perp_errors[0]
        if not option_result.executed:
            raise RuntimeError("期权实际仓位未达到目标")

        confirmed = _actual_positions(rebalancer, perp)
        matched, mismatches = positions_match(
            target,
            confirmed,
            valuation_date=decision_date,
            option_tolerance=float(exec_cfg.get("rebalance_threshold", 0.1)),
        )
        if not matched:
            raise RuntimeError("; ".join(mismatches))
        _valid_check, invalid_check = _partition_valid_fills(fills)
        if invalid_check or unverified_fills:
            raise RuntimeError("成交记录存在方向或数值异常，需人工核对，禁止保存 confirmed")
    except Exception as exc:
        # 只捕获 Exception：KeyboardInterrupt / SystemExit 是 BaseException，不吞。
        # 下单途中任何异常（不只 RuntimeError）都必须落 partial——否则连已收集
        # 的 fills 都不保存，本轮真实成交全部丢失。
        if not option_fills_collected and option_plan is not None:
            # execute_rebalance 中途抛出（未返回 option_result）：已成交腿由
            # _record_fill 原地写进传入的 option_plan，从这里取回，否则前序
            # 期权成交与权利金现金流丢失。
            order_ids.extend(option_plan.confirmed_order_ids)
            fills.extend(option_plan.confirmed_orders)
        # PerpExecutionError 的前序成交已由 perp_hook 并入 fills（同一异常不重复并入）。
        try:
            confirmed = _actual_positions(rebalancer, perp)
        except Exception:
            confirmed = actual
        valid_fills, invalid_fills = _partition_valid_fills(fills)
        raw_unverified = invalid_fills + unverified_fills
        unverified_audit = (
            {
                "kind": "unverified_fill_evidence",
                "error": f"{type(exc).__name__}: {exc}",
                "raw_fills": json_safe_evidence(raw_unverified),
            }
            if raw_unverified
            else None
        )
        _persist_partial_or_journal(
            all_fills=fills + unverified_fills,
            error=exc,
            config_hash=config_hash,
            decision_date=decision_date,
            status="partial",
            desired=target,
            actual=confirmed,
            order_ids=order_ids,
            fills=valid_fills,
            phase=phase,
            regime=regime,
            commit_strategy=False,
            pending_strategy=proposed_strategy,
            audit=unverified_audit,
            planning_skips=planning_skips,
            manual_review_required=True if raw_unverified else None,
        )
        _close_execution_intent(intent_id, decision_date=decision_date, status="partial", order_ids=order_ids)
        logger.error(f"调仓未完成，已保存 partial 状态: {type(exc).__name__}: {exc}")
        return 1

    # 订单已全部成交（match 通过）。reconcile / commit 阶段异常也必须保住 fills
    # 与 confirmed 仓位（status=partial、不推进 strategy）——否则权利金现金流
    # 丢失，下次运行因本地状态与交易所不一致被拒，只能 --adopt-state。
    # _persist_live_state 内部 _prepare_fill_state 按 order_id 去重，重复传
    # 同一批 fills 安全。
    try:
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
            config_hash=config_hash,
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
            planning_skips=planning_skips,
        )
    except Exception as exc:
        valid_fills, invalid_fills = _partition_valid_fills(fills)
        raw_unverified = invalid_fills + unverified_fills
        _persist_partial_or_journal(
            all_fills=fills + unverified_fills,
            error=exc,
            config_hash=config_hash,
            decision_date=decision_date,
            status="partial",
            desired=target,
            actual=confirmed,
            order_ids=order_ids,
            fills=valid_fills,
            phase=phase,
            regime=regime,
            commit_strategy=False,
            pending_strategy=proposed_strategy,
            planning_skips=planning_skips,
            audit=(
                {
                    "kind": "unverified_fill_evidence",
                    "error": f"{type(exc).__name__}: {exc}",
                    "raw_fills": json_safe_evidence(raw_unverified),
                }
                if raw_unverified
                else None
            ),
            manual_review_required=True if raw_unverified else None,
        )
        _close_execution_intent(intent_id, decision_date=decision_date, status="partial", order_ids=order_ids)
        logger.error(f"成交后状态推进失败，已保存 partial 状态: {type(exc).__name__}: {exc}")
        return 1

    if not _close_execution_intent(intent_id, decision_date=decision_date, status="confirmed", order_ids=order_ids):
        return 1
    logger.info("所有订单已成交并完成最终仓位核对")
    return 0


def _warn_if_unreduced_above_emergency(
    cfg: dict,
    *,
    actual: dict[str, float] | None,
    summary: dict | None,
    spot: float,
    decision_date: str,
    reason: str,
) -> None:
    """当账户当前压力损失已超紧急减仓线、但本轮无满足网格/覆盖/保证金约束的可执行减仓方案时单独告警（复审 R8）。"""
    if not actual or not summary or not math.isfinite(spot) or spot <= 0:
        return
    equity = float(summary.get("equity", 0.0) or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        return
    mc = margin_config_from_dict(cfg)
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    now_ts = decision_ts_for(cfg, decision_date)
    shorts, perp_qty, tail, tail_qty, extra = stress_legs_from_positions(
        actual, spot=spot, now=now_ts, mc=mc,
    )
    stress_btc = estimate_portfolio_mm(
        shorts, spot=spot, perp_contracts=perp_qty, tail=tail, tail_contracts=tail_qty,
        extra_longs=extra, spec=spec, mc=mc,
    )
    stress_pct = stress_btc / equity
    if stress_pct > mc.emergency_reduce_limit + 1e-12:
        logger.error(
            "告警：账户当前压力损失 %.1f%% 已超紧急减仓线 %.0f%%，但本轮未能执行安全减仓（%s），请人工介入处置",
            stress_pct * 100.0,
            mc.emergency_reduce_limit * 100.0,
            reason,
        )


def _rejected_buybacks(actual: dict[str, float] | None, target: dict[str, float]) -> dict[str, float]:
    """目标里相对当前仓位买回（|空头| 减少）的期权短腿：{合约: 买回张数}。"""
    out: dict[str, float] = {}
    for sym, cur in (actual or {}).items():
        if sym == PERP_COL or float(cur) >= -1e-9:
            continue
        tgt = float(target.get(sym, 0.0))
        cut = -float(cur) - max(-tgt, 0.0)
        if cut > 1e-9:
            out[sym] = round(cut, 8)
    return out


def _warn_if_rejected_target_contains_buybacks(
    actual: dict[str, float] | None,
    target: dict[str, float],
    *,
    stage: str,
) -> None:
    """闸门整体拒绝时，目标里可独立执行的旧短腿买回也一并未执行（审计 B-11）。

    这是现行保守设计（不把拒绝分支改成自动买回，也不在闸门失败后拆出子集单独执行），
    这里单列告警，避免与普通「拒绝执行」日志混在一起被忽略。确定性拒绝不会因固定重试消失。
    """
    buybacks = _rejected_buybacks(actual, target)
    if not buybacks:
        return
    logger.error(
        "告警：%s整体拒绝了本轮目标，其中包含可独立执行的旧短腿买回 %s 也未执行"
        "（现行限制：闸门失败不拆出买回子集、也不进紧急通道；同一输入重试结果相同，请人工评估是否手动买回）",
        stage, buybacks,
    )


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

    if execute:
        logger.info("生效配置 SHA256=%s %s", live_config_hash(cfg), live_config_json(cfg))
    # plan 与 execute 共用一次采集的内存快照，只有持锁执行才写缓存与因子文件。
    cache = run_step1(cfg, persist=execute)
    decision_date = str(cache["underlying_close"].index[-1].date())
    too_early = decision_time_check(cfg, decision_date)
    if too_early:
        if execute:
            logger.error(f"{too_early}，拒绝执行")
            return 1
        logger.warning(f"{too_early}；plan 结果中当日到期腿的结算状态不可信")
    if execute:
        # 审计 R-02：已通过环境绑定、账户前置检查与决策时刻检查，目录锁晋升为实盘历史
        mark_live_lock_history()
    try:
        target_dict, phase, regime, proposed_strategy = _resolve_strategy_target(
            cfg,
            cache=cache,
            execute=execute,
            actual=actual,
            decision_date=decision_date,
        )
    except StateConsistencyError as exc:
        # 只有「状态一致性 / 自动收敛」类失败进降风险通道（复审 B1）：本地状态或
        # committed strategy 与交易所仓位对不上、或 partial 次日收敛不出一个与交易所
        # 一致的账本。此时策略内的 force-reduce 也一起停摆（审查 P1-1），按交易所实际
        # 仓位单独评估压力损失，超紧急线只买回短腿（reduce-only），不依赖任何本地状态。
        logger.error(
            f"状态核对失败，拒绝按策略决策: {type(exc).__name__}: {exc}",
            exc_info=exc.__cause__ is not None,
        )
        try:
            emergency_reduce_on_refusal(
                cfg,
                execute=execute,
                rebalancer=rebalancer,
                perp=perp,
                summary=summary,
                actual=actual,
                cache=cache,
                decision_date=decision_date,
                reason=f"{type(exc).__name__}: {exc}",
            )
        except Exception as emergency_exc:
            logger.error(f"降风险通道失败: {type(emergency_exc).__name__}: {emergency_exc}")
        return 1
    except Exception as exc:
        # propose 阶段（行情 / 快照 / 交割价 / 策略内部）与落盘异常：照旧拒绝按策略决策，
        # 但不进降风险通道——一次瞬时 API 或数据故障不得变成真实买回（复审 B1）。
        # 只捕获 Exception（KeyboardInterrupt / SystemExit 照常上抛）。
        logger.error(
            f"策略决策阶段异常，拒绝执行（不进降风险通道）: {type(exc).__name__}: {exc}",
            exc_info=True,
        )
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

    spot = float(cache["underlying_close"].iloc[-1, 0])

    if not _projected_margin_allowed(
        cfg,
        execute=execute,
        rebalancer=rebalancer,
        perp=perp,
        summary=summary,
        target=target_dict,
        current=actual or {},
        regime=regime,
        strategy=proposed_strategy,
        spot=spot,
    ):
        _warn_if_rejected_target_contains_buybacks(actual, target_dict, stage="下单前保证金/压力闸门")
        _warn_if_unreduced_above_emergency(
            cfg, actual=actual, summary=summary, spot=spot, decision_date=decision_date, reason="下单前保证金/压力闸门拒绝",
        )
        return 1

    try:
        result = rebalancer.plan_rebalance(opt_target)
    except RuntimeError as exc:
        logger.error(f"调仓规划阶段查询失败，拒绝执行: {exc}")
        return 1

    for msg in result.messages:
        if msg.startswith(("买回短腿 不可执行:", "mandatory hedge 不可执行:")):
            logger.error(f"  [{msg}]")
        else:
            logger.info(f"  [{msg}]")
    for o in result.orders:
        px = f" @ {o.limit_price:.6f}" if o.limit_price else ""
        logger.info(f"  {o.action} {o.amount:.1f} {o.instrument}{px}")

    # 复审 R4：比对用于决策对账的持仓快照与规划时刻持仓快照；发生迟到成交或外部漂移时停止本轮，
    # 并在复验时统一使用同一轮已核对的期权、永续与权益快照。
    planning_actual: dict[str, float] | None = None
    planning_summary = summary
    if actual is not None:
        if hasattr(perp, "get_position"):
            try:
                planned_perp = float(perp.get_position(allow_fallback=not execute))
            except RuntimeError as exc:
                logger.error(f"规划阶段读取永续持仓失败，拒绝执行: {exc}")
                return 1
        else:
            planned_perp = float(actual.get(PERP_COL, 0.0))
        planning_actual = dict(result.current_positions)
        if abs(planned_perp) >= 1.0:
            planning_actual[PERP_COL] = planned_perp
        else:
            planning_actual.pop(PERP_COL, None)
        if summary is not None and math.isfinite(result.equity_btc) and result.equity_btc > 0:
            planning_summary = {**summary, "equity": float(result.equity_btc)}
        if _positions_differ(actual, planning_actual):
            drifts = "；".join(_position_drift_details(actual, planning_actual))
            if execute:
                logger.error("决策持仓快照与规划持仓快照不一致（%s），检测到迟到成交或外部调仓，停止本轮执行", drifts)
                return 1
            logger.warning("警告：决策持仓快照与规划持仓快照不一致（%s），按规划快照预览", drifts)
        current_perp: float | None = planned_perp
    else:
        current_perp = None

    plan = perp.plan_contracts(
        spot,
        perp_contracts,
        current_contracts=current_perp,
        allow_fallback=not execute,
    )
    if plan:
        logger.info(f"\nPerp 调仓: {plan['action']} {plan['amount']:.0f} 张")
        logger.info(f"         {plan['reason']}")
    if not _post_plan_risk_allowed(
        cfg,
        execute=execute,
        rebalancer=rebalancer,
        perp=perp,
        summary=planning_summary,
        target=target_dict,
        current=planning_actual,
        option_plan=result,
        perp_plan=plan,
        regime=regime,
        strategy=proposed_strategy,
        spot=spot,
        now=decision_ts_for(cfg, decision_date),
    ):
        _warn_if_rejected_target_contains_buybacks(planning_actual or actual, target_dict, stage="规划量化后覆盖/风险复验")
        _warn_if_unreduced_above_emergency(
            cfg, actual=planning_actual or actual, summary=planning_summary, spot=spot,
            decision_date=decision_date, reason="规划量化后覆盖或风险复验拒绝",
        )
        return 1
    if not result.orders and not plan:
        _warn_if_unreduced_above_emergency(
            cfg, actual=planning_actual or actual, summary=planning_summary, spot=spot,
            decision_date=decision_date, reason="无可执行的网格调仓订单",
        )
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
        actual=planning_actual if planning_actual is not None else (actual or {}),
        decision_date=decision_date,
        phase=phase,
        regime=regime,
        proposed_strategy=proposed_strategy,
        option_plan=result,
    )
