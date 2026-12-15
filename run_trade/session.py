"""live state 持久化与实盘上下文采集。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.fills import option_fill_cashflow, validate_fill_record
from execution.live_state import (
    LiveExecutionState,
    StateContentError,
    StateReadError,
    acknowledge_emergency_events,
    append_emergency_event,
    default_state_path,
    emergency_journal_path,
    json_safe_evidence,
    positions_match,
    resolve_state_path,
    unacknowledged_emergency_events,
)
from execution.strategy_state import apply_fills_to_premium, strategy_from_dict, strategy_to_dict
from models.instruments import PERP_COL
from models.perp import get_perp_symbol
from strategy.premium_pool import PremiumPool
from strategy.tail_engine.state import _merge_wings
from strategy.wheel import wheel_positions

logger = logging.getLogger(__name__)


def _actual_positions(rebalancer: OptionsRebalancer, perp: PerpExecutor) -> dict[str, float]:
    positions = rebalancer.get_positions().to_dict()
    perp_contracts = perp.get_position()
    if abs(perp_contracts) >= 1.0:
        positions[PERP_COL] = perp_contracts
    return positions


def strategy_book_matches(
    strategy: dict | None,
    actual: dict[str, float],
    *,
    valuation_date: str,
    option_tolerance: float,
) -> tuple[bool, list[str]]:
    """committed strategy 账本是否就是交易所此刻的仓位（已到期期权除外）。

    specs/tla/RunProtocol.tla 的 SoundBasis：从 strategy 出发的决策必须推理真实
    仓位。partial（commit_strategy=False）与 --adopt-state 都沿用旧 strategy，
    但交易所仓位已经变了——次日照旧 strategy 决策会重做已发生的结算、平掉
    策略不认识的仓位、重开已不存在的仓位（F4）。已到期期权由下一次 propose
    结算，positions_match 本就忽略它们，因此不算不一致。
    """
    st, wings = strategy_from_dict(strategy)
    book = wheel_positions(st)
    _merge_wings(book, wings)
    return positions_match(
        book,
        actual,
        valuation_date=valuation_date,
        option_tolerance=option_tolerance,
    )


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
    """期权成交净现金流（唯一实现见 execution/fills.py）。"""
    return sum(
        cf
        for cf in (option_fill_cashflow(fill) for fill in fills)
        if cf is not None
    )


def _prepare_fill_state(
    fills: list[dict] | None,
    *,
    tolerate_bad_content: bool = False,
) -> tuple[LiveExecutionState | None, list[dict], list[dict], float]:
    """状态推进的唯一计算入口：读旧状态 → 去重 → 汇总现金流。

    返回 (previous, new_fills, all_fills, option_cashflow)。此前
    run_trade/executor 与本函数各持一份逐行拷贝（二次 load + 重算去重），
    任一侧改动容差/键策略即静默漂移——收口后 executor 只消费返回值。

    tolerate_bad_content：只给降风险通道记账用。通道本来就可能因「本地状态内容非法」
    （复审 B-2）而运行，此时照原样取出旧对象追加成交，其余字段不动——下一次运行仍因
    内容非法拒绝，直到人工修复。StateReadError（不可读 / 仅剩 .bak）一律上抛。
    """
    try:
        previous = LiveExecutionState.load()
    except StateContentError as exc:
        if not tolerate_bad_content:
            raise
        previous = exc.state
    existing_fills = list(previous.fills) if previous else []
    new_fills = _new_unique_fills(existing_fills, fills or [])
    # 不截断 fills（审计 D1/cluster 1，C4 回归根因）：reconcile 从 all_fills 重建
    # premium，gross_option_cashflow_btc 却无界累加；若 previous.fills 被 [-1000:]
    # 截断而 gross 不截，二者永久偏离 → committed premium 系统性低估、尾部预算被压低。
    # premium.ledger 本就随成交无界增长，截断 fills 只造成口径不一致。正式长跑部署应
    # 改为独立的成交事件账本 + 定期压缩，而非此处截断。
    all_fills = existing_fills + new_fills
    previous_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    return previous, new_fills, all_fills, previous_cashflow + _option_cashflow(new_fills)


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
    pending_strategy: dict | None = None,
    audit: dict | None = None,
    config_hash: str = "",
    manual_review_required: bool | None = None,
) -> None:
    """落盘一轮结果。pending_strategy 只随 partial 保存（次日自动收敛用，审查 P1-1）；
    confirmed / adopt 一律清空。audit_log 只追加、跨轮保留（audit 非空时追加一条）。
    manual_review_required 默认沿用旧值，仅在明确采纳（--adopt-state）时显式解除（审计 B-01）。"""
    previous, _new_fills, all_fills, option_cashflow = _prepare_fill_state(fills)
    audit_log = list(previous.audit_log) if previous else []
    if audit:
        audit_log.append({**audit, "at": datetime.now(UTC).isoformat()})

    if commit_strategy:
        committed_strategy = strategy
        committed_at = datetime.now(UTC).isoformat()
    else:
        # plan / partial / adopt：不推进策略账本
        committed_strategy = previous.strategy if previous else None
        committed_at = previous.strategy_committed_at if previous else ""

    review_flag = (
        bool(manual_review_required)
        if manual_review_required is not None
        else (bool(previous.manual_review_required) if previous else False)
    )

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
        pending_strategy=pending_strategy if status == "partial" else None,
        audit_log=audit_log,
        config_hash=config_hash or (previous.config_hash if previous else ""),
        manual_review_required=review_flag,
    ).save()


def persist_converged_strategy(previous: LiveExecutionState, strategy: dict, audit: dict) -> LiveExecutionState:
    """partial 次日自动收敛的结果落盘（审查 P1-1）。

    只换 committed strategy：status / decision_date / actual_positions（partial 结束时的
    记录，含此后才到期的腿）/ fills 原样保留。收敛结果先落盘再决策——本轮若再次
    partial，下一次收敛以它为 S0，不会退回更旧的账本、丢掉中间已交割的腿。
    """
    committed_at = datetime.now(UTC).isoformat()
    state = replace(
        previous,
        strategy=strategy,
        strategy_committed_at=committed_at,
        pending_strategy=None,
        audit_log=[*previous.audit_log, {**audit, "at": committed_at, "partial_date": previous.decision_date}],
    )
    state.save()
    return state


def persist_emergency_fills(
    fills: list[dict],
    *,
    decision_date: str,
    audit: dict,
) -> None:
    """降风险通道的成交落盘（审查 P1-1 ③ + 审计 B-01 / B-02）。

    - 审计 B-01：紧急买回后持久化独立的 ``manual_review_required=True`` 标志，
      即使账户全平或恰好回到旧记录，后续自动执行与调度重试也不得重新开仓，
      须人工明确 ``--adopt-state`` 后才解除。
    - 审计 B-02：若本地主状态文件内容非法（``StateContentError``），绝不对坏主文件调用
      常规 ``save()``（否则会无条件轮转覆盖唯一可用的 ``.bak``，且记账字段损坏时会直接
      崩溃）。改为把本轮审计与成交持久化追加到独立 JSONL 日志（``*.emergency.jsonl``），
      原主文件与 ``.bak`` 原样不动，事件可通过 ``load_emergency_events`` / ``--adopt-state`` 恢复。
    """
    incoming = list(fills or [])
    outcome = str(audit.get("outcome", ""))
    require_review = bool(incoming) or not outcome.startswith("aborted")
    now_iso = datetime.now(UTC).isoformat()
    record = {**audit, "at": now_iso}

    # 复审 R3：先独立校验/估算 incoming 现金流，把「必须人工核对锁的持久化」与「成交现金流估值」彻底解耦；
    # 估值失败时保留原始成交证据与待核对锁，绝不因异常丢失核对标志或写坏状态文件。
    fill_problems: list[str] = []
    for idx, item in enumerate(incoming):
        fill_problems.extend(validate_fill_record(item, idx))
    valuation_error: str | None = "; ".join(fill_problems) if fill_problems else None
    incoming_cashflow: float | None = None
    if valuation_error is None:
        try:
            incoming_cashflow = _option_cashflow(incoming)
        except (ValueError, TypeError) as exc:
            valuation_error = str(exc)

    try:
        previous = LiveExecutionState.load()
    except StateContentError as exc:
        if valuation_error is not None:
            event = {
                "version": 1,
                "kind": str(audit.get("kind") or "emergency_reduce"),
                "at": now_iso,
                "decision_date": decision_date,
                "state_path": str(exc.path),
                "state_problems": list(exc.problems),
                "fills": [],
                "raw_fills": json_safe_evidence(incoming),
                "valuation_error": valuation_error,
                "option_cashflow_btc": None,
                "audit": dict(audit),
                "manual_review_required": True,
            }
        else:
            event = {
                "version": 1,
                "kind": str(audit.get("kind") or "emergency_reduce"),
                "at": now_iso,
                "decision_date": decision_date,
                "state_path": str(exc.path),
                "state_problems": list(exc.problems),
                "fills": incoming,
                "option_cashflow_btc": float(incoming_cashflow or 0.0),
                "audit": dict(audit),
                "manual_review_required": require_review,
            }
        journal = append_emergency_event(event, state_path=exc.path)
        logger.warning(
            "本地状态内容非法，降风险事件已另存至独立追加日志 %s（成交 %d 笔%s）；原状态文件与 .bak 保持不变",
            journal,
            len(incoming),
            f"，估值异常: {valuation_error}" if valuation_error else "",
        )
        return

    if valuation_error is not None:
        target_path = resolve_state_path(live_state=previous) or default_state_path()
        safe_raw = json_safe_evidence(incoming)
        event = {
            "version": 1,
            "kind": str(audit.get("kind") or "emergency_reduce"),
            "at": now_iso,
            "decision_date": decision_date,
            "state_path": str(target_path),
            "fills": [],
            "raw_fills": safe_raw,
            "valuation_error": valuation_error,
            "option_cashflow_btc": None,
            "audit": dict(audit),
            "manual_review_required": True,
        }
        journal = append_emergency_event(event, state_path=target_path)
        err_record = {**record, "valuation_error": valuation_error, "raw_fills": safe_raw}
        if previous is None:
            state = LiveExecutionState(
                decision_date=decision_date,
                status="partial",
                fills=[],
                gross_option_cashflow_btc=0.0,
                phase="emergency_reduce",
                config_hash=audit.get("config_hash", ""),
                audit_log=[err_record],
                manual_review_required=True,
            )
        else:
            state = replace(
                previous,
                audit_log=[*previous.audit_log, err_record],
                config_hash=audit.get("config_hash", previous.config_hash),
                manual_review_required=True,
            )
        state.save()
        logger.error(
            "降风险通道成交估值失败（%s）：已持久化待人工核对锁，并将 %d 笔原始成交证据写入 %s",
            valuation_error,
            len(incoming),
            journal,
        )
        return

    existing_fills = list(previous.fills) if previous else []
    new_fills = _new_unique_fills(existing_fills, incoming)
    all_fills = existing_fills + new_fills
    previous_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    option_cashflow = previous_cashflow + _option_cashflow(new_fills)

    if previous is None:
        if not new_fills and not require_review:
            return  # 无本地状态、计划放弃且零成交：不新建状态文件（保持「无状态」的拒绝语义）
        state = LiveExecutionState(
            decision_date=decision_date,
            status="partial",
            fills=all_fills,
            gross_option_cashflow_btc=option_cashflow,
            phase="emergency_reduce",
            config_hash=audit.get("config_hash", ""),
            audit_log=[record],
            manual_review_required=True,
        )
    else:
        state = replace(
            previous,
            fills=all_fills,
            gross_option_cashflow_btc=option_cashflow,
            audit_log=[*previous.audit_log, record],
            config_hash=audit.get("config_hash", previous.config_hash),
            manual_review_required=bool(previous.manual_review_required) or require_review,
        )
    if new_fills:
        logger.warning(f"降风险通道成交已记账：新增 {len(new_fills)} 笔 fills")
    state.save()


def _converge_for_adopt(
    cfg: dict,
    previous: LiveExecutionState,
    actual: dict[str, float],
    rebalancer: OptionsRebalancer,
    date: str,
    now: pd.Timestamp,
) -> tuple[dict, dict]:
    """--adopt-state 的按腿收敛：spot 取交易所指数价（退回实盘 cache），快照取实盘 cache。"""
    from run_trade.convergence import LazyMarket, converge_live_state  # 避免循环导入

    def index_price() -> float:
        currency = str(getattr(rebalancer, "currency", "BTC") or "BTC").lower()
        payload = rebalancer.rest.public_get("public/get_index_price", {"index_name": f"{currency}_usd"})
        return float(payload["index_price"])

    return converge_live_state(
        cfg,
        previous,
        actual=actual,
        decision_date=date,
        decision_ts=now,
        market=LazyMarket(cfg, date, spot_hint=index_price),
    )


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
    now = pd.Timestamp.utcnow()
    now = now if now.tzinfo is not None else now.tz_localize("UTC")
    date = str(now.date())
    # strategy 与采纳的仓位一致时原样保留——lots / basis / entry_mark 无法从仓位恢复。
    # 不一致（F4）：先按腿收敛（审查 P1-1，规则见 converge_partial_strategy：仍持有的腿
    # 保留策略字段、lots 按 perp 差额调整、perp 自记录以来变过则不重做结算——崩溃后
    # adopt 不会把未落盘运行做过的币/USD 转换再做一遍）；收敛不了才清空，下一次运行
    # 由 strategy_from_positions 冷启动重建。premium 池在 commit 时从全量 fills 重建。
    previous = LiveExecutionState.load()
    # 复审 R1：即使主文件与 .bak 均缺失（previous is None），也直接按生效状态路径查找独立降风险日志。
    state_path = resolve_state_path(live_state=previous)
    journal_exists = state_path is not None and emergency_journal_path(state_path).exists()
    pending_emergency = unacknowledged_emergency_events(state_path) if state_path is not None else []
    for event in pending_emergency:
        if event.get("valuation_error"):
            raise StateReadError(
                f"独立降风险日志存在估值失败的原始成交（{event['valuation_error']}），"
                "请先人工核实修复成交价格后再运行 --adopt-state"
            )
    raw_recovered_fills: list[dict] = []
    for event in pending_emergency:
        raw_recovered_fills.extend(event["fills"])

    checkpoint_gap = previous is None and journal_exists
    if checkpoint_gap:
        logger.warning(
            "未找到主状态文件与 .bak 检查点，正从独立降风险日志恢复 %d 笔待核对成交（请人工核对此前历史缺口）",
            len(raw_recovered_fills),
        )

    # 复审 R7：采纳前先合并并去重独立日志成交，按腿收敛与最终落盘共用同一份全量成交。
    existing_fills = list(previous.fills) if previous else []
    new_recovered_fills = _new_unique_fills(existing_fills, raw_recovered_fills)
    merged_fills = existing_fills + new_recovered_fills
    prev_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    merged_cashflow = prev_cashflow + _option_cashflow(new_recovered_fills)
    effective_previous = (
        replace(previous, fills=merged_fills, gross_option_cashflow_btc=merged_cashflow)
        if previous is not None
        else None
    )

    commit = False
    strategy: dict | None = None
    audit: dict | None = None
    if effective_previous is not None and effective_previous.strategy:
        consistent, mismatches = strategy_book_matches(
            effective_previous.strategy,
            actual,
            valuation_date=date,
            option_tolerance=float(cfg["execution"].get("rebalance_threshold", 0.1)),
        )
        if not consistent:
            commit = True
            try:
                strategy, audit = _converge_for_adopt(cfg, effective_previous, actual, rebalancer, date, now)
            except Exception as exc:
                logger.warning(
                    f"committed strategy 与交易所仓位不一致且无法按腿收敛（{exc}），已清空，"
                    "下次运行由实际仓位重建: " + "; ".join(mismatches)
                )
            else:
                from run_trade.convergence import describe

                logger.warning(
                    "committed strategy 与交易所仓位不一致，已按交易所仓位收敛并保留策略字段"
                    f"（{describe(audit)}）: " + "; ".join(mismatches)
                )
        else:
            # 复审 R7：仓位一致时也要核对策略权利金池与合并后全量成交是否一致（覆盖紧急买回支出）。
            st_cur, wings_cur = strategy_from_dict(effective_previous.strategy)
            rebuilt_pool = PremiumPool()
            apply_fills_to_premium(rebuilt_pool, merged_fills, date=date)
            pool_drifted = (
                abs(st_cur.premium.balance_btc - rebuilt_pool.balance_btc) > 1e-9
                or abs(st_cur.premium.total_earned_btc - rebuilt_pool.total_earned_btc) > 1e-9
                or abs(st_cur.premium.total_spent_btc - rebuilt_pool.total_spent_btc) > 1e-9
                or len(st_cur.premium.ledger) != len(rebuilt_pool.ledger)
            )
            if pool_drifted:
                st_cur.premium = rebuilt_pool
                strategy = strategy_to_dict(st_cur, wings_cur)
                commit = True

    had_review_flag = bool(previous and previous.manual_review_required) or bool(pending_emergency) or checkpoint_gap
    if audit:
        adopt_audit: dict | None = {
            **audit,
            "kind": "adopt_converge",
            **({"checkpoint_gap": True} if checkpoint_gap else {}),
        }
    elif had_review_flag:
        adopt_audit = {
            "kind": "adopt_manual_review_cleared",
            "recovered_emergency_events": len(pending_emergency),
            "recovered_fills": len(new_recovered_fills),
            **({"checkpoint_gap": True} if checkpoint_gap else {}),
        }
    else:
        adopt_audit = None

    _persist_live_state(
        decision_date=date,
        status="confirmed",
        desired=actual,
        actual=actual,
        order_ids=[],
        fills=new_recovered_fills,
        phase="adopted",
        regime="normal",
        strategy=strategy,
        commit_strategy=commit,
        audit=adopt_audit,
        manual_review_required=False,
    )
    if state_path is not None and pending_emergency:
        # 复审 R6：写后回读核对成功才向独立降风险日志追加确认记录。
        verified = LiveExecutionState.load()
        if verified is None or verified.manual_review_required:
            raise StateReadError("采纳写入后回读校验失败，拒绝确认独立降风险日志")
        acknowledge_emergency_events(state_path=state_path, decision_date=date, note="adopt_live_state")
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
        rebalancer.assert_strategy_positions()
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
