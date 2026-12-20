"""常规执行的下单意图日志（审计 B-07）。

成交先落在内存，整轮结束才写主状态：进程在两者之间被强杀时，主文件只剩旧
confirmed（甚至没有文件），``--adopt-state`` 读持仓并沿用旧 fills，这段成交的
权利金与现金流永久丢失，且下一轮看不出缺口。

本模块在**提交任何订单前**把本轮意图（决策日、每条订单的合约 / 方向 / 数量 /
确定性 label）持久化追加到独立 JSONL（``<state>.intents.jsonl``），主状态（confirmed
或 partial）保存成功后再追加同编号的结果行。只有意图没有结果，即说明上一轮在
下单与落盘之间中断：

- 自动决策被拦截（``run_trade.executor._resolve_strategy_target`` →
  ``StateConsistencyError``），巡检告警；
- ``--adopt-state`` 按意图中的 label 向交易所清扫成交，发现本地 fills 未记录的
  成交即拒绝采纳并列出订单号 / 数量 / 均价，须先人工补录；清扫为空才追加确认行。

与紧急买回的 ``.emergency.jsonl`` 分开：后者每行携带成交与现金流，校验规则不同。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from execution.fills import normalize_order_id
from execution.live_state import StateReadError, default_state_path, json_safe_evidence
from execution.orders import LABEL_SWEEP_SKEW_MS, fills_by_label_prefix
from io_durability import durable_append_line

INTENT_JOURNAL_VERSION = 1
INTENT_KIND = "execution_intent"
RESULT_KIND = "execution_result"
ACK_KIND = "execution_intent_acknowledged"
_KINDS = {INTENT_KIND, RESULT_KIND, ACK_KIND}


def intent_journal_path(state_path: Path | None = None) -> Path:
    base = default_state_path() if state_path is None else Path(state_path)
    return base.with_suffix(".intents.jsonl")


def _append(record: dict, state_path: Path | None) -> Path:
    line = json.dumps(json_safe_evidence(record), sort_keys=True, ensure_ascii=False, allow_nan=False)
    return durable_append_line(intent_journal_path(state_path), line)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def append_execution_intent(
    *,
    decision_date: str,
    orders: list[dict],
    instruments: list[str] | None = None,
    state_path: Path | None = None,
) -> str:
    """下单前持久化本轮意图，返回意图编号。写失败直接上抛，调用方不得下单。

    instruments：本轮可能下单的全部合约（含未逐条列出 label 的腿，如执行器内部重新
    规划的期权腿、永续反转补偿单）。采纳核对按合约 + label 前缀清扫，不依赖逐条 label。
    """
    for idx, order in enumerate(orders):
        if not isinstance(order, dict):
            raise ValueError(f"意图订单 {idx} 不是对象")
        for key in ("instrument", "action", "label"):
            if not isinstance(order.get(key), str) or not order[key].strip():
                raise ValueError(f"意图订单 {idx} 缺少 {key}")
    names = sorted({*(instruments or []), *(order["instrument"] for order in orders)})
    if not all(isinstance(name, str) and name.strip() for name in names):
        raise ValueError(f"意图合约列表非法: {names!r}")
    intent_id = uuid.uuid4().hex
    _append(
        {
            "version": INTENT_JOURNAL_VERSION,
            "kind": INTENT_KIND,
            "intent_id": intent_id,
            "decision_date": decision_date,
            "at": _now(),
            "submitted_after_ms": int(datetime.now(UTC).timestamp() * 1000),
            "orders": orders,
            "instruments": names,
        },
        state_path,
    )
    return intent_id


def append_execution_result(
    intent_id: str,
    *,
    decision_date: str,
    status: str,
    order_ids: list[str] | None = None,
    state_path: Path | None = None,
) -> Path:
    """主状态保存成功后追加结果行。"""
    return _append(
        {
            "version": INTENT_JOURNAL_VERSION,
            "kind": RESULT_KIND,
            "intent_id": intent_id,
            "decision_date": decision_date,
            "at": _now(),
            "status": status,
            "order_ids": [str(oid) for oid in (order_ids or []) if str(oid)],
        },
        state_path,
    )


def _validate(item: object, *, lineno: int, journal: Path) -> dict:
    prefix = f"执行意图日志 {journal}:{lineno}"
    if not isinstance(item, dict):
        raise StateReadError(f"{prefix} 不是 JSON 对象")
    if item.get("version") != INTENT_JOURNAL_VERSION or isinstance(item.get("version"), bool):
        raise StateReadError(f"{prefix} version 非法: {item.get('version')!r}")
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise StateReadError(f"{prefix} kind 非法: {kind!r}")
    if not isinstance(item.get("at"), str) or not item["at"].strip():
        raise StateReadError(f"{prefix} at 必须为非空字符串")
    if kind == ACK_KIND:
        ids = item.get("intent_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            raise StateReadError(f"{prefix} intent_ids 必须为非空字符串列表")
        if not isinstance(item.get("note", ""), str):
            raise StateReadError(f"{prefix} note 必须为字符串")
        return item
    intent_id = item.get("intent_id")
    if not isinstance(intent_id, str) or not intent_id.strip():
        raise StateReadError(f"{prefix} intent_id 缺失或非法")
    if not isinstance(item.get("decision_date"), str) or not item["decision_date"]:
        raise StateReadError(f"{prefix} decision_date 缺失")
    if kind == INTENT_KIND:
        orders = item.get("orders")
        if not isinstance(orders, list):
            raise StateReadError(f"{prefix} orders 必须为 list")
        for idx, order in enumerate(orders):
            if not isinstance(order, dict) or not all(
                isinstance(order.get(k), str) and order[k].strip() for k in ("instrument", "action", "label")
            ):
                raise StateReadError(f"{prefix} orders[{idx}] 缺少 instrument / action / label")
        ms = item.get("submitted_after_ms")
        if not isinstance(ms, int) or isinstance(ms, bool) or ms <= 0:
            raise StateReadError(f"{prefix} submitted_after_ms 非法: {ms!r}")
        names = item.get("instruments", [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
            raise StateReadError(f"{prefix} instruments 必须为非空字符串列表")
    elif not isinstance(item.get("status"), str) or not item["status"].strip():
        raise StateReadError(f"{prefix} 结果行缺少 status")
    return item


def load_intent_events(state_path: Path | None = None) -> list[dict]:
    """严格读取意图日志；不存在返回空列表，损坏抛 StateReadError（fail-closed）。"""
    journal = intent_journal_path(state_path)
    try:
        raw_lines = journal.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        if not journal.is_symlink():
            return []
        raise StateReadError(f"执行意图日志链接失效: {journal}") from exc
    except (OSError, UnicodeError) as exc:
        raise StateReadError(f"无法读取执行意图日志 {journal}: {exc}") from exc
    events: list[dict] = []
    intents: dict[str, dict] = {}
    closed: set[str] = set()
    for lineno, raw in enumerate(raw_lines, start=1):
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except ValueError as exc:
            raise StateReadError(f"执行意图日志 {journal}:{lineno} JSON 损坏: {exc}") from exc
        item = _validate(item, lineno=lineno, journal=journal)
        kind = item["kind"]
        if kind == INTENT_KIND:
            if item["intent_id"] in intents:
                raise StateReadError(f"执行意图日志 {journal}:{lineno} 意图编号重复: {item['intent_id']}")
            intents[item["intent_id"]] = item
        else:
            ids = item["intent_ids"] if kind == ACK_KIND else [item["intent_id"]]
            for intent_id in ids:
                intent = intents.get(intent_id)
                if intent is None or intent_id in closed:
                    raise StateReadError(
                        f"执行意图日志 {journal}:{lineno} 无法匹配唯一未关闭的意图: {intent_id}"
                    )
                if kind == RESULT_KIND and intent["decision_date"] != item["decision_date"]:
                    raise StateReadError(f"执行意图日志 {journal}:{lineno} 结果决策日与意图不符: {intent_id}")
                closed.add(intent_id)
        events.append(item)
    return events


def unresolved_execution_intents(state_path: Path | None = None) -> list[dict]:
    """返回既无结果行也未被人工确认的意图（即上一轮在下单与落盘之间中断）。"""
    events = load_intent_events(state_path)
    closed: set[str] = set()
    for event in events:
        if event["kind"] == RESULT_KIND:
            closed.add(event["intent_id"])
        elif event["kind"] == ACK_KIND:
            closed.update(event["intent_ids"])
    return [e for e in events if e["kind"] == INTENT_KIND and e["intent_id"] not in closed]


def acknowledge_execution_intents(
    intents: list[dict],
    *,
    note: str,
    state_path: Path | None = None,
) -> Path | None:
    """采纳核对通过后追加确认行，关闭这些意图（不删除历史）。"""
    ids = [intent["intent_id"] for intent in intents]
    if not ids:
        return None
    current = {e["intent_id"] for e in unresolved_execution_intents(state_path)}
    if set(ids) != current:
        raise StateReadError("采纳期间执行意图日志已变化，拒绝确认，请重新核对")
    return _append(
        {"version": INTENT_JOURNAL_VERSION, "kind": ACK_KIND, "at": _now(), "intent_ids": ids, "note": note},
        state_path,
    )


def intent_instruments(intent: dict) -> list[str]:
    """意图涉及的全部合约（显式列表 ∪ 逐条订单）。"""
    return sorted({*intent.get("instruments", []), *(o["instrument"] for o in intent["orders"])})


def intent_fill_gaps(rest, intents: list[dict], fills: list[dict], *, label_prefix: str) -> list[str]:
    """按 label 前缀清扫未闭合意图涉及合约的交易所成交，列出本地 fills 未记录或数量不符的订单。

    返回缺口描述（空列表 = 交易所成交已全部入账）。清扫失败（OrderStateUnknown 等）直接上抛，
    调用方须拒绝采纳——无法证明没有缺口。
    """
    local: dict[str, float] = {}
    for fill in fills:
        if isinstance(fill, dict) and (oid := normalize_order_id(fill.get("order_id"))):
            try:
                local[oid] = local.get(oid, 0.0) + float(fill.get("filled_amount") or 0.0)
            except (TypeError, ValueError, OverflowError):
                local[oid] = float("nan")
    since_by_instrument: dict[str, int] = {}
    for intent in intents:
        since = int(intent["submitted_after_ms"]) - LABEL_SWEEP_SKEW_MS
        for name in intent_instruments(intent):
            since_by_instrument[name] = min(since, since_by_instrument.get(name, since))
    gaps: list[str] = []
    seen: set[str] = set()
    for name in sorted(since_by_instrument):
        swept = fills_by_label_prefix(rest, instrument=name, label_prefix=label_prefix, since_ms=since_by_instrument[name])
        for fill in swept:
            oid = fill["order_id"]
            if oid and oid in seen:
                continue
            seen.add(oid)
            recorded = local.get(oid) if oid else None
            if recorded is not None and abs(recorded - fill["filled_amount"]) <= 1e-9:
                continue
            reason = "本地无记录" if recorded is None else f"本地记录 {recorded!r}"
            gaps.append(
                f"{name} {fill.get('direction') or '?'} amount={fill['filled_amount']!r} "
                f"price={fill.get('average_price')!r} order_id={oid or '<缺失>'} "
                f"label={fill.get('label') or '?'}（{reason}）"
            )
    return gaps


def describe_intents(intents: list[dict]) -> str:
    parts = []
    for intent in intents:
        orders = ", ".join(
            f"{o['instrument']} {o['action']} {o.get('amount', '?')} label={o['label']}" for o in intent["orders"]
        )
        parts.append(f"{intent['intent_id']}@{intent['decision_date']}[{orders or '无订单'}]")
    return "; ".join(parts)
