"""live state 持久化与实盘上下文采集。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.fills import normalize_order_id, option_fill_cashflow, validate_fill_record
from execution.intent_journal import (
    acknowledge_execution_intents,
    describe_intents,
    intent_fill_gaps,
    unresolved_execution_intents,
)
from execution.live_state import (
    EMERGENCY_JOURNAL_VERSION,
    LiveExecutionState,
    StateContentError,
    StateReadError,
    acknowledge_emergency_events,
    append_emergency_event,
    emergency_journal_path,
    json_safe_evidence,
    positions_match,
    require_reviewed_emergency_events,
    resolve_state_path,
    unacknowledged_emergency_events,
)
from execution.lock import mark_live_lock_history
from execution.strategy_state import rebuild_premium_pool, strategy_from_dict, strategy_to_dict
from models.instruments import PERP_COL
from models.perp import get_perp_symbol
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
    """保留按订单汇总的去重语义。手工补录无订单号时优先使用成交标识。"""
    def signature(fill: dict) -> tuple:
        return (
            fill["instrument"], fill["action"].lower(), fill["filled_amount"],
            fill["average_price"], abs(fill.get("fee") or 0.0),
        )

    def key(fill: dict) -> str | tuple:
        if order_id := normalize_order_id(fill.get("order_id")):
            return order_id
        for field in ("trade_id", "trade_seq", "timestamp"):
            value = fill.get(field)
            ident = normalize_order_id(value)
            if not ident and isinstance(value, float) and math.isfinite(value) and value > 0:
                ident = str(int(value)) if value.is_integer() else str(value)
            if not ident:
                continue
            if field == "trade_id":
                return field, ident
            if field == "trade_seq":
                return field, fill["instrument"], ident
            # 同一毫秒可能有不同成交，时间戳只补充原签名。
            return field, ident, signature(fill)
        return signature(fill)

    known = {key(fill): fill for fill in existing}
    unique: list[dict] = []
    for fill in incoming:
        identity = key(fill)
        if identity in known:
            if signature(known[identity]) != signature(fill):
                ref = f"order_id={identity}" if isinstance(identity, str) else f"{identity[0]}={identity[-1]}"
                raise StateReadError(f"{ref} 的合约、方向、数量、均价或费用冲突，请逐笔核对")
            continue
        known[identity] = fill
        unique.append(fill)
    return unique


def _option_cashflow(fills: list[dict]) -> float:
    """期权成交净现金流（唯一实现见 execution/fills.py）。"""
    return sum(
        cf
        for cf in (option_fill_cashflow(fill) for fill in fills)
        if cf is not None
    )


def _require_consistent_cashflow(fills: list[dict], gross: float) -> None:
    """只对账期权成交净额，不含永续与到期结算。容差沿用策略池的 C5 口径。"""
    net = _option_cashflow(fills)
    if not math.isfinite(net) or not math.isclose(gross, net, rel_tol=0, abs_tol=1e-6):
        raise StateReadError(
            f"gross_option_cashflow_btc {gross!r} 与 fills 合计 {net!r} 不一致，差额 {gross - net!r} BTC。"
            "请逐笔核对交易所成交和手续费，修正 fills 并同步 gross_option_cashflow_btc 后再运行 --adopt-state"
        )


def _append_emergency_result(event: dict, target: Path) -> Path:
    """结果与下单前的意图配对。写入失败时保留意图，并在严重告警中输出恢复线索。"""
    intent_id = event["audit"].get("intent_id")
    if intent_id:
        event["intent_id"] = intent_id
    try:
        return append_emergency_event(event, state_path=target)
    except Exception:
        logger.critical(
            "独立日志追加结果失败！意图 %s，主状态异常 %s。请暂停调度、人工核对交易所并补录结果。成交证据 %r",
            intent_id or "无", event.get("persist_error") or event.get("state_problems") or "见检查点",
            event.get("raw_fills") or event["fills"], exc_info=True,
        )
        raise


def journal_persist_failure(
    *,
    decision_date: str,
    kind: str,
    raw_fills: list[dict] | None,
    error: BaseException | str,
    audit: dict | None = None,
    live_state: LiveExecutionState | None = None,
) -> Path:
    """成交后主状态重读、合并或保存失败时的独立兜底。

    ``save()`` 的写前自检（复审 R6 / R10）拒绝会写出坏检查点的对象；若此时订单已经成交，
    直接把异常抛出会让本轮成交证据与待核对锁一并丢失（同日重跑落入冷启动）。这里把
    **全部** 原始成交写入独立降风险日志（``*.emergency.jsonl``，与坏主文件分支同构）：

    - 有成交：``fills=[]`` + ``raw_fills`` + ``valuation_error``——执行入口按待核对事件拦截，
      ``--adopt-state`` 与 R3 同口径拒绝，须人工修正成交后再采纳；
    - 零成交：只记一条待核对事件（``option_cashflow_btc=0.0``）。

    调用方写完后必须把原异常继续上抛。日志本身写失败时异常上抛（fail-closed）。
    """
    target = resolve_state_path(live_state=live_state)
    safe_raw = json_safe_evidence(list(raw_fills or []))
    error_text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    event: dict = {
        "version": EMERGENCY_JOURNAL_VERSION,
        "kind": kind,
        "at": datetime.now(UTC).isoformat(),
        "decision_date": decision_date,
        "state_path": str(target),
        "persist_error": error_text,
        "fills": [],
        "audit": dict(audit or {}),
        "manual_review_required": True,
    }
    if safe_raw:
        event.update(
            raw_fills=safe_raw,
            valuation_error=f"主状态读写失败，本轮成交待核对: {error_text}",
            option_cashflow_btc=None,
        )
    else:
        event["option_cashflow_btc"] = 0.0
    journal = _append_emergency_result(event, target)
    logger.critical(
        "主状态读写失败（%s）：已将 %d 笔原始成交与待核对锁写入独立日志 %s，须人工核对后 --adopt-state",
        error_text,
        len(safe_raw),
        journal,
    )
    return journal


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
    planning_skips: list[dict[str, str]] | None = None,
    config_hash: str = "",
    manual_review_required: bool | None = None,
    adopted_ledger: LiveExecutionState | None = None,
) -> None:
    """落盘一轮结果。pending_strategy 只随 partial 保存（次日自动收敛用，审查 P1-1）；
    confirmed / adopt 一律清空。audit_log 只追加、跨轮保留（audit 非空时追加一条）。
    manual_review_required 默认沿用旧值，仅在明确采纳（--adopt-state）时显式解除（审计 B-01）。"""
    if adopted_ledger is None:
        previous, _new_fills, all_fills, option_cashflow = _prepare_fill_state(fills)
    else:
        # 采纳只保存已核对的同一份账本，避免二次读盘再按旧 gross 加增量。
        previous = adopted_ledger
        all_fills = previous.fills
        option_cashflow = previous.gross_option_cashflow_btc
    audit_log = list(previous.audit_log) if previous else []
    if audit:
        audit_log.append({**audit, "at": datetime.now(UTC).isoformat()})

    try:
        _require_consistent_cashflow(all_fills, option_cashflow)
    except StateReadError as exc:
        if status != "partial" or commit_strategy:
            raise
        # 成交后才发现分叉：保留两侧原始证据，不自动改账或推进策略。
        manual_review_required = True
        audit_log.append({"kind": "cashflow_mismatch", "error": str(exc), "at": datetime.now(UTC).isoformat()})
        logger.error("%s", exc)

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

    state = LiveExecutionState(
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
    )
    if not planning_skips:
        state.save()
        return

    # 只有 C/D 跳过且没有其他方向的仓差才归为 benign，分类不参与状态或退出码计算。
    skipped = {leg["instrument"] for leg in planning_skips}
    benign = (
        not review_flag
        and all(leg["phase"] in {"C", "D"} for leg in planning_skips)
        and all(
            desired.get(sym, 0) == actual.get(sym, 0)
            or (sym in skipped and desired.get(sym, 0) < actual.get(sym, 0))
            for sym in desired.keys() | actual.keys()
        )
    )
    state.save(audit_entry={
        "kind": "planning_skip", "decision_date": decision_date,
        "risk_class": "benign" if benign else "risk", "legs": planning_skips,
    })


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
        else:
            # 复审 N1：各字段有限不代表乘积/合计有限（如 1e200 × 1e200 = inf）。非有限现金流
            # 走估值失败分支（原始证据 + 待核对锁），否则 save() 写前自检会拒绝、什么也不写。
            if not math.isfinite(incoming_cashflow):
                valuation_error = f"成交现金流估值结果非有限: {incoming_cashflow!r}"
                incoming_cashflow = None

    def record_failure(error: Exception) -> None:
        journal_persist_failure(
            decision_date=decision_date, kind=str(audit.get("kind") or "emergency_reduce"),
            raw_fills=incoming, error=error, audit=audit, live_state=previous,
        )

    previous = None
    bad_state = None
    try:
        previous = LiveExecutionState.load()
    except StateContentError as exc:
        bad_state = exc
    except StateReadError as exc:
        # 即使仅一次 EIO 也不能轮转 .bak 或按空仓新建主状态。
        record_failure(exc)
        raise

    target_path = bad_state.path if bad_state else resolve_state_path(live_state=previous)
    event = {
        "version": EMERGENCY_JOURNAL_VERSION,
        "kind": str(audit.get("kind") or "emergency_reduce"),
        "at": now_iso,
        "decision_date": decision_date,
        "state_path": str(target_path),
        "fills": incoming if valuation_error is None else [],
        "option_cashflow_btc": incoming_cashflow,
        "audit": dict(audit),
        "manual_review_required": require_review,
    }
    if valuation_error is not None:
        safe_raw = json_safe_evidence(incoming)
        event.update(raw_fills=safe_raw, valuation_error=valuation_error)
    state_problems = list(bad_state.problems) if bad_state else []
    if previous is not None:
        try:
            _require_consistent_cashflow(previous.fills, previous.gross_option_cashflow_btc)
        except StateReadError as exc:
            state_problems.append(str(exc))
            event["manual_review_required"] = True
    if state_problems:
        event["state_problems"] = state_problems
        journal = _append_emergency_result(event, target_path)
        logger.warning("本地状态内容非法，降风险事件已另存至 %s；原状态文件与 .bak 保持不变", journal)
        return

    if valuation_error is not None:
        journal = _append_emergency_result(event, target_path)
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
        try:
            state.save()
        except Exception:
            # 原始证据与待核对锁已先写入独立日志 journal，主文件写失败不丢锁；照常上抛。
            logger.critical("估值失败分支主状态写入失败；待核对锁与原始成交已在独立日志 %s", journal)
            raise
        logger.error(
            "降风险通道成交估值失败（%s）：已持久化待人工核对锁，并将 %d 笔原始成交证据写入 %s",
            valuation_error,
            len(incoming),
            journal,
        )
        return

    existing_fills = list(previous.fills) if previous else []
    try:
        new_fills = _new_unique_fills(existing_fills, incoming)
    except StateReadError as exc:
        record_failure(exc)
        raise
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
    try:
        state.save()
    except Exception as exc:
        # 复审 N1：写前自检拒绝（如合计现金流溢出）或 IO 失败时，成交已在交易所落地，
        # 必须把原始成交与待核对锁写入独立日志后再上抛，不能「什么也不写」。
        record_failure(exc)
        raise
    if audit.get("intent_id"):
        # 主文件已落锁，再追加完整结果。日志仍待人工采纳，合并时按成交去重。
        _append_emergency_result(event, target_path)
    if new_fills:
        logger.warning(f"降风险通道成交已记账：新增 {len(new_fills)} 笔 fills")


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


_ADOPT_AUDIT_KINDS = frozenset({"adopt_converge", "adopt_manual_review_cleared"})
FILL_EVIDENCE_RESOLVED_KIND = "unverified_fill_evidence_resolved"


def _matches_evidence(item: dict, fill: dict) -> bool:
    """编号之外核对合约、正成交量和下单方向。永续原始回包的 direction 本身可能正待纠错。"""
    qty = item.get("filled_amount")
    return (
        not validate_fill_record(fill)
        and item.get("instrument") == fill["instrument"]
        and isinstance(qty, int | float) and not isinstance(qty, bool)
        and qty > 0 and qty == fill["filled_amount"]
        and ("action" not in item or str(item["action"]).lower() == fill["action"].lower())
    )


def unresolved_fill_evidence(audit_log: list, fills: list[dict]) -> list[str]:
    """最近一次采纳之后的成交证据须一对一匹配，或按 audit_log / raw_fills 下标逐笔核销。"""
    entries = list(audit_log or [])
    start = 0
    for idx, entry in enumerate(entries):
        if isinstance(entry, dict) and entry.get("kind") in _ADOPT_AUDIT_KINDS:
            start = idx + 1

    by_id: dict[str, list[dict]] = {}
    for fill in fills:
        if isinstance(fill, dict) and (oid := normalize_order_id(fill.get("order_id"))):
            by_id.setdefault(oid, []).append(fill)
    matched: set[str] = set()
    unresolved: dict[tuple[int, int], str] = {}
    evidence_count = 0
    has_conflict = False
    for idx, entry in enumerate(entries[start:], start):
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") == FILL_EVIDENCE_RESOLVED_KIND:
            note = entry.get("note")
            if not isinstance(note, str) or not note.strip():
                continue
            if "audit_index" in entry or "fill_index" in entry:
                a, f = entry.get("audit_index"), entry.get("fill_index")
                if type(a) is int and type(f) is int:
                    unresolved.pop((a, f), None)
            elif evidence_count == 1 and not has_conflict:
                # 兼容旧版单笔核销，不能让一句说明覆盖一批证据。
                unresolved.clear()
            continue
        raw = entry.get("raw_fills")
        is_evidence = entry.get("kind") == "unverified_fill_evidence" or bool(entry.get("valuation_error"))
        if not raw and not is_evidence:
            continue
        if not isinstance(raw, list) or not raw:
            raw = [None]
        for pos, item in enumerate(raw):
            evidence_count += 1
            prefix = f"audit_log[{idx}].raw_fills[{pos}]"
            if not isinstance(item, dict):
                unresolved[idx, pos] = f"{prefix}: 原始成交证据缺失或格式非法"
                continue
            oid = normalize_order_id(item.get("order_id"))
            candidates = by_id.get(oid, [])
            if oid not in matched and len(candidates) == 1 and _matches_evidence(item, candidates[0]):
                matched.add(oid)
                continue
            has_conflict |= bool(candidates)
            unresolved[idx, pos] = (
                f"{prefix}: {item.get('instrument', '?')} {item.get('action', item.get('direction', '?'))} "
                f"amount={item.get('filled_amount')!r} price={item.get('average_price')!r} "
                f"order_id={oid or '<缺失>'}"
            )
    return list(unresolved.values())


def adopt_live_state(cfg: dict) -> int:
    rebalancer, perp, _, actual = _prepare_live_context(cfg, execute=True)
    perp_sym = perp.symbol
    option_orders = rebalancer.get_open_orders()
    perp_orders = rebalancer.rest.private_get(
        "private/get_open_orders_by_instrument",
        {"instrument_name": perp_sym},
    )
    if not isinstance(perp_orders, list):
        # null / 错误结构不能证明「无挂单」（审计 B-06）
        logger.warning("拒绝采纳状态：永续挂单查询回包无效（%s），无法证明无未完成订单", type(perp_orders).__name__)
        return 1
    if option_orders or perp_orders:
        logger.warning("拒绝采纳状态：账户仍有未完成订单，请先成交或取消")
        return 1
    if actual is None:
        raise RuntimeError("无法读取交易所实际持仓")
    now = pd.Timestamp.now(tz="UTC")
    date = str(now.date())
    # strategy 与采纳的仓位一致时原样保留——lots / basis / entry_mark 无法从仓位恢复。
    # 不一致（F4）：先按腿收敛（审查 P1-1，规则见 converge_partial_strategy：仍持有的腿
    # 保留策略字段、lots 按 perp 差额调整、perp 自记录以来变过则不重做结算——崩溃后
    # adopt 不会把未落盘运行做过的币/USD 转换再做一遍）；收敛不了才清空，下一次运行
    # 由 strategy_from_positions 冷启动重建。premium 池在 commit 时从全量 fills + 账本里的结算现金流重建（审计 B-12）。
    previous = LiveExecutionState.load()
    # 复审 R1：即使主文件与 .bak 均缺失（previous is None），也直接按生效状态路径查找独立降风险日志。
    state_path = resolve_state_path(live_state=previous)
    journal_exists = emergency_journal_path(state_path).exists()
    pending_emergency = unacknowledged_emergency_events(state_path)
    require_reviewed_emergency_events(pending_emergency)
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
    # 只规范化已校验的账本，审计中的原始回包保持原样。
    merged_fills = [
        {**fill, "order_id": normalize_order_id(fill["order_id"])} if "order_id" in fill else fill
        for fill in existing_fills + new_recovered_fills
    ]
    prev_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    recorded_cashflow = prev_cashflow + _option_cashflow(new_recovered_fills)
    merged_cashflow = _option_cashflow(merged_fills)
    if not math.isfinite(merged_cashflow) or not math.isclose(recorded_cashflow, merged_cashflow, rel_tol=0, abs_tol=1e-9):
        raise StateReadError(
            f"gross_option_cashflow_btc 加日志增量 {recorded_cashflow!r} 与合并 fills 合计 {merged_cashflow!r} "
            f"不一致，差额 {recorded_cashflow - merged_cashflow!r} BTC，请核对后再采纳"
        )

    # 复审 N2：与 R3 同口径——主状态 audit_log 中尚未并入 fills 的原始成交证据（R10 的
    # unverified_fill_evidence、估值失败记录）不得随采纳被静默丢弃。拒绝采纳，须先修正并入。
    evidence_problems = unresolved_fill_evidence(previous.audit_log if previous else [], merged_fills)
    if evidence_problems:
        shown = "; ".join(evidence_problems[:5])
        more = f"（另有 {len(evidence_problems) - 5} 笔）" if len(evidence_problems) > 5 else ""
        raise StateReadError(
            f"主状态存在 {len(evidence_problems)} 笔未并入 fills 的原始成交证据（{shown}{more}）；"
            "请按交易所成交记录把修正后的成交（同 order_id）并入 fills 并同步 gross_option_cashflow_btc，"
            f"或在 audit_log 追加 kind={FILL_EVIDENCE_RESOLVED_KIND}、非空 note、"
            "audit_index 和 fill_index 指定下标逐笔核销后，再运行 --adopt-state"
        )
    # 审计 B-07：上一轮下单后、主状态保存前中断留下的未闭合意图——按合约 + label 前缀
    # 向交易所清扫意图时刻之后的成交，本地 fills（含已合并的独立日志）未记录或数量不符即拒绝
    # 采纳并逐笔列出；清扫失败同样拒绝（无法证明没有缺口）。清扫干净才在落盘后追加确认行。
    pending_intents = unresolved_execution_intents(state_path)
    if pending_intents:
        label_prefix = str(cfg.get("execution", {}).get("order_label_prefix", "cot"))[:24]
        try:
            gaps = intent_fill_gaps(rebalancer.rest, pending_intents, merged_fills, label_prefix=label_prefix)
        except Exception as exc:
            raise StateReadError(
                f"存在 {len(pending_intents)} 条未闭合的执行意图，但交易所成交清扫失败（{type(exc).__name__}: {exc}），"
                f"无法证明本地 fills 完整，拒绝采纳: {describe_intents(pending_intents)}"
            ) from exc
        if gaps:
            extra_skeleton = ""
            if previous is None:
                extra_skeleton = (
                    f"（当前尚无主状态文件 {state_path}，可先新建最小合法 v2 partial 文件再运行 --adopt-state，"
                    "切勿在未补入 fills 前直接追加 execution_intent_acknowledged 以免丢失首轮权利金；"
                    '模板: {"version": 2, "decision_date": "'
                    + date
                    + '", "status": "partial", "desired_positions": {}, "actual_positions": {}, '
                    '"fills": [<按交易所成交补齐>], "gross_option_cashflow_btc": <期权成交净额>, '
                    '"phase": "adopted", "regime": "normal", "strategy": null, "manual_review_required": false}）'
                )
            raise StateReadError(
                f"未闭合的执行意图（{describe_intents(pending_intents)}）对应 {len(gaps)} 笔交易所成交未入账: "
                + "; ".join(gaps)
                + "。请按交易所成交记录把这些成交（同 order_id、action、filled_amount、average_price、fee）"
                "补入主状态 fills 并同步 gross_option_cashflow_btc 后，再运行 --adopt-state"
                + extra_skeleton
            )
        logger.warning(
            "未闭合的执行意图 %d 条：交易所成交清扫无缺口，采纳后关闭: %s",
            len(pending_intents), describe_intents(pending_intents),
        )

    effective_previous = replace(previous or LiveExecutionState(), fills=merged_fills, gross_option_cashflow_btc=merged_cashflow)

    commit = False
    strategy: dict | None = None
    audit: dict | None = None
    # 审计 B-08：首次运行 partial 时 committed strategy 为 None、只有 pending_strategy（本轮
    # propose 的新腿 tenor / 止盈 / 开仓价）。自动收敛本就支持单独的 pending，采纳也先按实际
    # 仓位收敛，成功才清 pending；收敛不了才退回冷启动重建。
    pending_only = (
        not effective_previous.strategy
        and effective_previous.status == "partial"
        and bool(effective_previous.pending_strategy)
    )
    if pending_only:
        commit = True
        try:
            strategy, audit = _converge_for_adopt(cfg, effective_previous, actual, rebalancer, date, now)
        except Exception as exc:
            strategy = None
            logger.warning(
                f"首次 partial 仅有 pending_strategy，按交易所仓位收敛失败（{exc}），已清空，下次运行由实际仓位重建"
            )
        else:
            from run_trade.convergence import describe

            logger.warning(f"首次 partial 仅有 pending_strategy：已按交易所仓位收敛并保留策略字段（{describe(audit)}）")
    elif effective_previous.strategy:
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
            # 审计 B-12：与 commit 同口径——成交 + 账本里的结算现金流，否则采纳会把结算借记丢掉
            rebuilt_pool, _fills_net = rebuild_premium_pool(merged_fills, date=date, carry_from=st_cur.premium)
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

    had_review_flag = (
        bool(previous and previous.manual_review_required) or bool(pending_emergency) or checkpoint_gap
        or bool(pending_intents)
    )
    if audit:
        adopt_audit: dict | None = {
            **audit,
            "kind": "adopt_converge",
            **({"checkpoint_gap": True} if checkpoint_gap else {}),
            **({"closed_execution_intents": [i["intent_id"] for i in pending_intents]} if pending_intents else {}),
        }
    elif had_review_flag:
        adopt_audit = {
            "kind": "adopt_manual_review_cleared",
            "recovered_emergency_events": len(pending_emergency),
            "recovered_fills": len(new_recovered_fills),
            **({"closed_execution_intents": [i["intent_id"] for i in pending_intents]} if pending_intents else {}),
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
        adopted_ledger=effective_previous,
        phase="adopted",
        regime="normal",
        strategy=strategy,
        commit_strategy=commit,
        audit=adopt_audit,
        manual_review_required=False,
    )
    mark_live_lock_history()
    if pending_emergency:
        # 复审 R6：写后回读核对成功才向独立降风险日志追加确认记录。
        verified = LiveExecutionState.load()
        if (
            verified is None or verified.manual_review_required or verified.fills != merged_fills
            or not math.isclose(verified.gross_option_cashflow_btc, merged_cashflow, rel_tol=0, abs_tol=1e-9)
        ):
            raise StateReadError("采纳写入后回读校验失败，拒绝确认独立降风险日志")
        acknowledge_emergency_events(
            state_path=state_path, decision_date=date, note="adopt_live_state", expected_events=pending_emergency,
        )
    if pending_intents:
        acknowledge_execution_intents(
            pending_intents, note="adopt_live_state: label 前缀清扫无成交缺口", state_path=state_path,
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
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"Deribit 账户权益必须为大于 0 的有限数值（实际 {equity!r}）")
        cfg["account"]["equity_btc"] = equity
        return rebalancer, perp, summary, actual
    except RuntimeError as exc:
        if execute:
            raise RuntimeError(f"无法读取真实账户状态: {exc}") from exc
        logger.warning(f"无法读取真实账户状态，仅生成无持仓基准计划: {exc}")
        return rebalancer, perp, None, None
