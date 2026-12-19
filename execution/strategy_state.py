"""Committed live WheelState / wings 序列化与成交对账。

P0-5 MVP：快照式 canonical strategy state，嵌在 LiveExecutionState.strategy。
"""

from __future__ import annotations

import copy
import logging
import math
import re
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from execution.fills import option_fill_cashflow
from models.instruments import PERP_COL
from models.option_math import (
    coerce_utc,
    dte_at,
    expiry_date,
    is_settled,
    normalize_expiry,
    parse_option_symbol,
)
from models.symbols import OptionQuote
from strategy.lots import (
    UsdLot,
    close_lots_when_perp_flat,
    open_usd_lot,
    reduce_lots_usd,
    short_perp_usd,
    weighted_basis_usd,
)
from strategy.premium_pool import PremiumPool
from strategy.wheel import ShortLeg, WheelPhase, WheelState, sync_phase

logger = logging.getLogger(__name__)


class UnrepresentablePositionsError(RuntimeError):
    """交易所仓位无法由策略状态表示（``strategy_from_positions`` 拒绝重建）。

    多头 perp、同向多条多头期权、当前期权链快照里找不到的合约。单列一个类型，
    让调用方只把「仓位无法表示」归为状态类失败（复审 B-1），而不是捕获整个
    ``RuntimeError``——后者还会吞掉 ``NotImplementedError`` 等与状态无关的异常。
    仍是 ``RuntimeError`` 子类，旧的 ``except RuntimeError`` 调用方行为不变。
    """


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_LEDGER_TYPES = frozenset({"credit", "debit", "reverse_credit", "reverse_debit"})
_VALID_LOT_STATUSES = frozenset({"open", "partially_closed", "closed"})
_VALID_OPTION_TYPES = frozenset({"C", "P"})


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} 应为 dict，实际 {type(value).__name__}")
    return value


def _require_str(value: Any, label: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} 应为 str，实际 {type(value).__name__}")
    if non_empty and not value.strip():
        raise ValueError(f"{label} 不能为空字符串")
    return value


def _require_finite_float(
    value: Any,
    label: str,
    *,
    min_value: float | None = None,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{label} 应为有限数值，实际 {value!r}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} 超出浮点范围: {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{label} 非有限数值: {value!r}")
    if positive and out <= 0.0:
        raise ValueError(f"{label} 必须大于 0，实际 {out!r}")
    if min_value is not None and out < min_value:
        raise ValueError(f"{label} 不能小于 {min_value}，实际 {out!r}")
    return out


def _optional_finite_float(
    value: Any,
    label: str,
    *,
    min_value: float | None = None,
) -> float | None:
    if value is None:
        return None
    return _require_finite_float(value, label, min_value=min_value)


def _require_iso_date(value: Any, label: str) -> str:
    text = _require_str(value, label, non_empty=True)
    if not _ISO_DATE_RE.match(text):
        raise ValueError(f"{label} 必须为 YYYY-MM-DD 日期，实际 {value!r}")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} 不是合法日期: {value!r}") from exc
    return text


def _dt_to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return coerce_utc(value).isoformat()


def _dt_from_iso(value: Any, label: str = "timestamp") -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str | datetime):
        raise TypeError(f"{label} 应为 ISO 时间字符串，实际 {type(value).__name__}")
    return coerce_utc(value)


def quote_to_dict(quote: OptionQuote) -> dict[str, Any]:
    return {
        "raw_symbol": quote.raw_symbol,
        "underlying": quote.underlying,
        "expiry_str": quote.expiry_str,
        "strike": float(quote.strike),
        "option_type": quote.option_type,
        "bid_price": quote.bid_price,
        "ask_price": quote.ask_price,
        "bid_size": quote.bid_size,
        "ask_size": quote.ask_size,
        "last_price": quote.last_price,
        "mark_price": quote.mark_price,
        "mark_iv": quote.mark_iv,
        "bid_iv": quote.bid_iv,
        "ask_iv": quote.ask_iv,
        "delta": quote.delta,
        "gamma": quote.gamma,
        "vega": quote.vega,
        "theta": quote.theta,
        "index_price": quote.index_price,
        "volume": quote.volume,
        "open_interest": quote.open_interest,
        "timestamp": _dt_to_iso(quote.timestamp),
        "expiration_timestamp": _dt_to_iso(quote.expiration_timestamp),
    }


def quote_from_dict(payload: dict[str, Any]) -> OptionQuote:
    payload = _require_dict(payload, "quote")
    raw_symbol = _require_str(payload["raw_symbol"], "quote.raw_symbol", non_empty=True)
    underlying = _require_str(payload["underlying"], "quote.underlying", non_empty=True)
    expiry_str = _require_str(payload["expiry_str"], "quote.expiry_str", non_empty=True)
    try:
        norm_expiry = normalize_expiry(expiry_str)
        exp_date = expiry_date(norm_expiry)
    except ValueError as exc:
        raise ValueError(f"quote.expiry_str 日期非法: {expiry_str!r}") from exc
    strike = _require_finite_float(payload["strike"], "quote.strike", positive=True)
    option_type = _require_str(payload["option_type"], "quote.option_type", non_empty=True)
    if option_type not in _VALID_OPTION_TYPES:
        raise ValueError(f"quote.option_type 必须为 C / P，实际 {option_type!r}")
    expiration_timestamp = _dt_from_iso(payload.get("expiration_timestamp"), "quote.expiration_timestamp")
    if expiration_timestamp is not None and coerce_utc(expiration_timestamp).date() != exp_date:
        raise ValueError(
            f"quote.expiration_timestamp ({expiration_timestamp.isoformat()}) 与 quote.expiry_str ({expiry_str}) 日期矛盾"
        )
    # 复审 R5：对可解析合约名，强制核对标的、规范化到期日、行权价与期权类型，短腿与保护翼共用校验
    parsed = parse_option_symbol(raw_symbol.strip())
    if parsed is not None:
        parsed_norm_expiry = normalize_expiry(parsed.expiry_str)
        expiry_date(parsed_norm_expiry)
        if parsed.underlying.upper() != underlying.strip().upper():
            raise ValueError(
                f"quote.underlying ({underlying!r}) 与合约名 {raw_symbol!r} 标的 ({parsed.underlying!r}) 不一致"
            )
        if parsed_norm_expiry != norm_expiry:
            raise ValueError(
                f"quote.expiry_str ({norm_expiry!r}) 与合约名 {raw_symbol!r} 到期日 ({parsed_norm_expiry!r}) 不一致"
            )
        if not math.isclose(parsed.strike, strike, rel_tol=0.0, abs_tol=1e-6):
            raise ValueError(
                f"quote.strike ({strike!r}) 与合约名 {raw_symbol!r} 行权价 ({parsed.strike!r}) 不一致"
            )
        if parsed.option_type != option_type:
            raise ValueError(
                f"quote.option_type ({option_type!r}) 与合约名 {raw_symbol!r} 类型 ({parsed.option_type!r}) 不一致"
            )
    return OptionQuote(
        raw_symbol=raw_symbol,
        underlying=underlying,
        expiry_str=expiry_str,
        strike=strike,
        option_type=option_type,
        bid_price=_optional_finite_float(payload.get("bid_price"), "quote.bid_price", min_value=0.0),
        ask_price=_optional_finite_float(payload.get("ask_price"), "quote.ask_price", min_value=0.0),
        bid_size=_optional_finite_float(payload.get("bid_size"), "quote.bid_size", min_value=0.0),
        ask_size=_optional_finite_float(payload.get("ask_size"), "quote.ask_size", min_value=0.0),
        last_price=_optional_finite_float(payload.get("last_price"), "quote.last_price", min_value=0.0),
        mark_price=_optional_finite_float(payload.get("mark_price"), "quote.mark_price", min_value=0.0),
        mark_iv=_optional_finite_float(payload.get("mark_iv"), "quote.mark_iv", min_value=0.0),
        bid_iv=_optional_finite_float(payload.get("bid_iv"), "quote.bid_iv", min_value=0.0),
        ask_iv=_optional_finite_float(payload.get("ask_iv"), "quote.ask_iv", min_value=0.0),
        delta=_optional_finite_float(payload.get("delta"), "quote.delta"),
        gamma=_optional_finite_float(payload.get("gamma"), "quote.gamma"),
        vega=_optional_finite_float(payload.get("vega"), "quote.vega"),
        theta=_optional_finite_float(payload.get("theta"), "quote.theta"),
        index_price=_optional_finite_float(payload.get("index_price"), "quote.index_price", min_value=0.0),
        volume=_optional_finite_float(payload.get("volume"), "quote.volume", min_value=0.0),
        open_interest=_optional_finite_float(payload.get("open_interest"), "quote.open_interest", min_value=0.0),
        timestamp=_dt_from_iso(payload.get("timestamp"), "quote.timestamp"),
        expiration_timestamp=expiration_timestamp,
    )


def premium_to_dict(pool: PremiumPool) -> dict[str, Any]:
    return {
        "balance_btc": float(pool.balance_btc),
        "total_earned_btc": float(pool.total_earned_btc),
        "total_spent_btc": float(pool.total_spent_btc),
        "overdraft_btc": float(pool.overdraft_btc),
        "ledger": list(pool.ledger),
    }


def premium_from_dict(payload: dict[str, Any] | None) -> PremiumPool:
    if payload is None:
        return PremiumPool()
    payload = _require_dict(payload, "premium")
    raw_ledger = payload.get("ledger")
    if raw_ledger is None:
        ledger: list[dict[str, Any]] = []
    else:
        if not isinstance(raw_ledger, list):
            raise TypeError(f"premium.ledger 应为 list，实际 {type(raw_ledger).__name__}")
        ledger = []
        for idx, item in enumerate(raw_ledger):
            entry = _require_dict(item, f"premium.ledger[{idx}]")
            entry_type = _require_str(entry.get("type"), f"premium.ledger[{idx}].type", non_empty=True)
            if entry_type not in _VALID_LEDGER_TYPES:
                raise ValueError(
                    f"premium.ledger[{idx}].type 必须为 {sorted(_VALID_LEDGER_TYPES)} 之一，实际 {entry_type!r}"
                )
            amount = _require_finite_float(entry.get("amount"), f"premium.ledger[{idx}].amount", min_value=0.0)
            entry_date = _require_iso_date(entry.get("date"), f"premium.ledger[{idx}].date")
            reason = entry.get("reason", "")
            if reason is not None:
                _require_str(reason, f"premium.ledger[{idx}].reason")
            for flag_key in ("forced", "capped"):
                if flag_key in entry and entry[flag_key] is not None and not isinstance(entry[flag_key], bool):
                    raise TypeError(f"premium.ledger[{idx}].{flag_key} 应为 bool")
            if entry.get("event_id") is not None:
                _require_str(entry["event_id"], f"premium.ledger[{idx}].event_id", non_empty=True)
            validated = dict(entry)
            validated["date"] = entry_date
            validated["type"] = entry_type
            validated["amount"] = amount
            ledger.append(validated)
    return PremiumPool(
        balance_btc=_require_finite_float(payload.get("balance_btc", 0.0), "premium.balance_btc"),
        total_earned_btc=_require_finite_float(
            payload.get("total_earned_btc", 0.0), "premium.total_earned_btc", min_value=0.0,
        ),
        total_spent_btc=_require_finite_float(
            payload.get("total_spent_btc", 0.0), "premium.total_spent_btc", min_value=0.0,
        ),
        overdraft_btc=_require_finite_float(
            payload.get("overdraft_btc", 0.0), "premium.overdraft_btc", min_value=0.0,
        ),
        ledger=ledger,
    )


def lot_to_dict(lot: UsdLot) -> dict[str, Any]:
    return {
        "lot_id": lot.lot_id,
        "source_call_symbol": lot.source_call_symbol,
        "source_settlement_event_id": lot.source_settlement_event_id,
        "option_contracts": float(lot.option_contracts),
        "strike_usd": float(lot.strike_usd),
        "usd_notional": float(lot.usd_notional),
        "perp_instrument": lot.perp_instrument,
        "perp_contracts_opened": float(lot.perp_contracts_opened),
        "opened_at": _dt_to_iso(lot.opened_at),
        "remaining_usd": float(lot.remaining_usd),
        "status": lot.status,
    }


def lot_from_dict(payload: dict[str, Any]) -> UsdLot | None:
    """反序列化 USD lot；旧版（多头 perp 合成 BTC lot）记录显式识别并降级返回 None。"""
    payload = _require_dict(payload, "lot")
    if "remaining_usd" not in payload:
        if "remaining_synthetic_btc" in payload:
            logger.warning("忽略旧版合成 BTC lot %s（BTC 本位改造前的状态格式）", payload.get("lot_id"))
            return None
        raise KeyError("lot 缺少 remaining_usd（且非旧版合成 BTC lot）")
    status = _require_str(payload.get("status", "open"), "lot.status", non_empty=True)
    if status not in _VALID_LOT_STATUSES:
        raise ValueError(f"lot.status 非法: {status!r}")
    return UsdLot(
        lot_id=_require_str(payload["lot_id"], "lot.lot_id", non_empty=True),
        source_call_symbol=_require_str(payload["source_call_symbol"], "lot.source_call_symbol"),
        source_settlement_event_id=_require_str(
            payload["source_settlement_event_id"], "lot.source_settlement_event_id",
        ),
        option_contracts=_require_finite_float(
            payload["option_contracts"], "lot.option_contracts", min_value=0.0,
        ),
        strike_usd=_require_finite_float(payload["strike_usd"], "lot.strike_usd", positive=True),
        usd_notional=_require_finite_float(payload["usd_notional"], "lot.usd_notional", min_value=0.0),
        perp_instrument=_require_str(payload["perp_instrument"], "lot.perp_instrument", non_empty=True),
        perp_contracts_opened=_require_finite_float(
            payload["perp_contracts_opened"], "lot.perp_contracts_opened",
        ),
        opened_at=_dt_from_iso(payload.get("opened_at"), "lot.opened_at"),
        remaining_usd=_require_finite_float(payload["remaining_usd"], "lot.remaining_usd", min_value=0.0),
        status=status,
    )


def short_leg_to_dict(leg: ShortLeg) -> dict[str, Any]:
    return {
        "quote": quote_to_dict(leg.quote),
        "entry_mark": float(leg.entry_mark),
        "tenor": leg.tenor,
        "option_type": leg.option_type,
        "contracts": float(leg.contracts),
        "exit_policy_id": leg.exit_policy_id,
        "take_profit_pct": leg.take_profit_pct,
    }


def short_leg_from_dict(payload: dict[str, Any]) -> ShortLeg:
    payload = _require_dict(payload, "short_leg")
    quote = quote_from_dict(payload["quote"])
    entry_mark = _require_finite_float(payload["entry_mark"], "short_leg.entry_mark", min_value=0.0)
    tenor = _require_str(payload["tenor"], "short_leg.tenor", non_empty=True)
    option_type = _require_str(payload["option_type"], "short_leg.option_type", non_empty=True)
    if option_type not in _VALID_OPTION_TYPES:
        raise ValueError(f"short_leg.option_type 必须为 C / P，实际 {option_type!r}")
    if option_type != quote.option_type:
        raise ValueError(f"short_leg.option_type ({option_type}) 与 quote.option_type ({quote.option_type}) 不一致")
    contracts = _require_finite_float(payload.get("contracts", 1.0), "short_leg.contracts", positive=True)
    exit_policy_id = _require_str(payload.get("exit_policy_id", "default"), "short_leg.exit_policy_id")
    take_profit_pct = _optional_finite_float(
        payload.get("take_profit_pct"), "short_leg.take_profit_pct", min_value=0.0,
    )
    return ShortLeg(
        quote=quote,
        entry_mark=entry_mark,
        tenor=tenor,
        option_type=option_type,
        contracts=contracts,
        exit_policy_id=exit_policy_id,
        take_profit_pct=take_profit_pct,
    )


def wings_to_dict(wings: dict[str, tuple[OptionQuote, float]]) -> dict[str, Any]:
    return {
        side: {"quote": quote_to_dict(quote), "contracts": float(qty)}
        for side, (quote, qty) in wings.items()
    }


def wings_from_dict(payload: dict[str, Any] | None) -> dict[str, tuple[OptionQuote, float]]:
    if payload is None:
        return {}
    payload = _require_dict(payload, "wings")
    result: dict[str, tuple[OptionQuote, float]] = {}
    for side, body in payload.items():
        side_str = _require_str(side, "wings key", non_empty=True)
        if side_str not in _VALID_OPTION_TYPES:
            raise ValueError(f"wings 方向键必须为 C / P，实际 {side!r}")
        entry = _require_dict(body, f"wings[{side_str}]")
        quote = quote_from_dict(entry["quote"])
        if quote.option_type != side_str:
            raise ValueError(f"wings[{side_str}] 与 quote.option_type ({quote.option_type}) 不一致")
        contracts = _require_finite_float(entry["contracts"], f"wings[{side_str}].contracts", min_value=0.0)
        result[side_str] = (quote, contracts)
    return result


def strategy_to_dict(st: WheelState, wings: dict[str, tuple[OptionQuote, float]]) -> dict[str, Any]:
    return {
        "phase": st.phase.value if isinstance(st.phase, WheelPhase) else str(st.phase),
        "shorts": [short_leg_to_dict(leg) for leg in st.shorts],
        "perp_contracts": float(st.perp_contracts),
        "basis_strike": float(st.basis_strike),
        "premium": premium_to_dict(st.premium),
        "lots": [lot_to_dict(lot) for lot in st.lots],
        "wings": wings_to_dict(wings),
    }


def strategy_from_dict(payload: dict[str, Any] | None) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    if payload is None:
        return WheelState(), {}
    payload = _require_dict(payload, "strategy")
    if not payload:
        return WheelState(), {}
    phase_raw = payload.get("phase", "cash")
    if not isinstance(phase_raw, str):
        raise TypeError(f"strategy.phase 应为 str，实际 {type(phase_raw).__name__}")
    # 显式兼容旧版 BTC 本位改造前相位，由 sync_phase 重新推导
    phase = WheelPhase.CASH if phase_raw == "long_perp" else WheelPhase(phase_raw)
    raw_lots = payload.get("lots")
    if raw_lots is None:
        raw_lots = []
    elif not isinstance(raw_lots, list):
        raise TypeError(f"strategy.lots 应为 list，实际 {type(raw_lots).__name__}")
    raw_shorts = payload.get("shorts")
    if raw_shorts is None:
        raw_shorts = []
    elif not isinstance(raw_shorts, list):
        raise TypeError(f"strategy.shorts 应为 list，实际 {type(raw_shorts).__name__}")
    lots = [lot_from_dict(item) for item in raw_lots]
    st = WheelState(
        phase=phase,
        shorts=[short_leg_from_dict(item) for item in raw_shorts],
        perp_contracts=_require_finite_float(payload.get("perp_contracts", 0.0), "strategy.perp_contracts"),
        basis_strike=_require_finite_float(payload.get("basis_strike", 0.0), "strategy.basis_strike", min_value=0.0),
        premium=premium_from_dict(payload.get("premium")),
        lots=[lot for lot in lots if lot is not None],
    )
    # 相位由持仓推导（旧版状态可能含已废弃的 long_perp 相位）
    sync_phase(st)
    return st, wings_from_dict(payload.get("wings"))


def _fill_vwap_by_instrument(fills: list[dict]) -> dict[str, float]:
    """按账本追加顺序 FIFO 核销反向成交，只给剩余批次计算开仓均价。"""
    lots: dict[str, deque[tuple[float, float]]] = defaultdict(deque)
    for fill in fills:
        sym = str(fill.get("instrument", ""))
        if not sym or sym.endswith("-PERPETUAL") or sym == PERP_COL:
            continue
        qty = abs(float(fill.get("filled_amount") or 0.0))
        px = float(fill.get("average_price") or 0.0)
        if qty <= 0 or px <= 0:
            continue
        if str(fill.get("action", "sell")).lower() != "buy":
            qty = -qty
        queue = lots[sym]
        while queue and qty * queue[0][0] < 0:
            old, price = queue.popleft()
            remaining = old + qty
            if abs(remaining) <= 1e-12:
                qty = 0.0
                break
            if old * remaining > 0:
                queue.appendleft((remaining, price))
                qty = 0.0
                break
            qty = remaining
        # 接管前的开仓成交可能不在本地账本。只减仓订单不能生成反向批次。
        if abs(qty) > 1e-12 and not fill.get("reduce_only"):
            queue.append((qty, px))

    return {
        sym: sum(q * p for q, p in queue) / sum(q for q, _ in queue)
        for sym, queue in lots.items() if queue
    }


def apply_fills_to_premium(pool: PremiumPool, fills: list[dict], *, date: str) -> float:
    """用真实成交净现金流推进 PremiumPool；返回本批净额。"""
    net = 0.0
    for fill in fills:
        cashflow = option_fill_cashflow(fill)
        if cashflow is None:
            continue
        net += cashflow
        reason = f"live fill {fill.get('action', '')} {fill.get('instrument', '')}"
        if cashflow > 0:
            pool.credit(cashflow, reason, date)
        elif cashflow < 0:
            pool.force_debit(-cashflow, reason, date)
    return net


# 溢价池里不是成交的现金流（到期结算）。实盘 commit / 收敛 / 采纳都从全量成交重建池，
# 这类条目必须单独带过去，否则结算借记 / 尾部结算贷记永久消失（审计 B-12）。
_SETTLEMENT_EVENT_PREFIXES = ("settle:", "tail_settle:")
# 旧版条目没有 event_id，按原因前缀识别（与 wheel_lifecycle / tail_engine.lifecycle 文案一致）
_SETTLEMENT_REASON_PREFIXES = ("到期结算 ", "尾部到期结算 ")


def settlement_ledger_entries(pool: PremiumPool | None) -> list[dict]:
    """池里的结算现金流条目（按事件编号去重，旧版无编号按 日期 / 方向 / 原因 / 金额 去重），保持原顺序。"""
    if pool is None:
        return []
    out: list[dict] = []
    seen: set = set()
    for entry in pool.ledger:
        if not isinstance(entry, dict) or entry.get("type") not in ("credit", "debit"):
            continue
        event_id = entry.get("event_id")
        reason = str(entry.get("reason") or "")
        if isinstance(event_id, str) and event_id.startswith(_SETTLEMENT_EVENT_PREFIXES):
            key: object = event_id
        elif event_id is None and reason.startswith(_SETTLEMENT_REASON_PREFIXES):
            key = ("legacy", entry.get("date"), entry["type"], reason, float(entry.get("amount", 0.0)))
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(entry))
    return out


def _tail_settlement_entries(pool: PremiumPool | None) -> list[dict]:
    """仅筛选保护翼到期现金结算条目（不涉及永续转换，审计 N-06）。"""
    out: list[dict] = []
    for entry in settlement_ledger_entries(pool):
        event_id = entry.get("event_id")
        reason = str(entry.get("reason") or "")
        if (isinstance(event_id, str) and event_id.startswith("tail_settle:")) or (
            event_id is None and reason.startswith("尾部到期结算 ")
        ):
            out.append(entry)
    return out


def rebuild_premium_pool(
    fills: list[dict],
    *,
    date: str,
    carry_from: PremiumPool | None,
) -> tuple[PremiumPool, float]:
    """从全量成交重建溢价池，并带上 ``carry_from`` 里的结算现金流（各计一次）。

    返回 (pool, fills_net)：fills_net 只含成交净额，供与独立 gross 累加器交叉校验。
    """
    pool = PremiumPool()
    fills_net = apply_fills_to_premium(pool, fills, date=date)
    for entry in settlement_ledger_entries(carry_from):
        amount = float(entry["amount"])
        event_id = entry.get("event_id")
        if entry["type"] == "debit":
            pool.force_debit(amount, str(entry.get("reason") or ""), str(entry["date"]), event_id=event_id)
        else:
            pool.credit(amount, str(entry.get("reason") or ""), str(entry["date"]), event_id=event_id)
    return pool, fills_net


def reconcile_strategy_to_actual(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    actual: dict[str, float],
    new_fills: list[dict],
    *,
    decision_date: str,
    previous_strategy: dict | None = None,
    expected_cashflow: float | None = None,
    cashflow_tolerance: float = 1e-6,
    all_fills: list[dict] | None = None,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    """将对账后的交易所仓位与新 fills 写入策略状态（commit 用）。

    premium 从全量成交重建（all_fills；缺省退化为 new_fills）：partial 会把成交
    写入 previous.fills 但不写入 previous.strategy.premium，若以 previous.strategy.premium
    为底叠加 new_fills，partial 期间成交会被 _new_unique_fills 去重后永久丢失（审计 C4）。
    expected_cashflow 为总余额口径，与独立 gross 累加器交叉校验（审计 C5）。
    """
    st = copy.deepcopy(st)
    wings = {side: (quote, qty) for side, (quote, qty) in wings.items()}
    # entry_mark 与 premium 同源：都用全量 fills（审计 D3/cluster 3，C3/C4 兄弟回归）。
    # C3 让 partial→confirmed retry 保留当日腿，但该腿成交在 partial 期间已落入 all_fills
    # （本轮 new_fills 为空）；若 vwaps 只看 new_fills，entry_mark 会残留 paper snap mark。
    effective_fills = all_fills if all_fills is not None else new_fills
    vwaps = _fill_vwap_by_instrument(effective_fills)

    prev_entry: dict[str, float] = {}
    if previous_strategy:
        prev_st, _ = strategy_from_dict(previous_strategy)
        prev_entry = {
            leg.quote.raw_symbol: float(leg.entry_mark) for leg in prev_st.shorts
        }
    carried_pool = st.premium

    kept_shorts: list[ShortLeg] = []
    for leg in st.shorts:
        sym = leg.quote.raw_symbol
        actual_qty = float(actual.get(sym, 0.0))
        # short → 交易所负数；若已平则丢弃（覆盖容量由 perp 与短腿现场推导，自动释放）
        if actual_qty >= -1e-9:
            continue
        contracts = abs(actual_qty)
        if sym in vwaps:
            leg.entry_mark = vwaps[sym]
        elif sym in prev_entry:
            leg.entry_mark = prev_entry[sym]
        leg.contracts = contracts
        kept_shorts.append(leg)
    st.shorts = kept_shorts

    refreshed_wings: dict[str, tuple[OptionQuote, float]] = {}
    for side, (quote, _qty) in wings.items():
        actual_qty = float(actual.get(quote.raw_symbol, 0.0))
        if actual_qty <= 1e-9:
            continue
        refreshed_wings[side] = (quote, actual_qty)
    wings = refreshed_wings

    st.perp_contracts = float(actual.get(PERP_COL, 0.0))
    if abs(st.perp_contracts) < 1e-9:
        close_lots_when_perp_flat(st.lots)
    st.basis_strike = weighted_basis_usd(st.lots)

    # 审计 B-12：池 = 全量成交 + 本轮 propose 账本里的结算现金流（按事件编号各计一次）。
    st.premium, fills_net = rebuild_premium_pool(effective_fills, date=decision_date, carry_from=carried_pool)
    # expected_cashflow 为成交总额口径：与从 all_fills 重建的成交部分交叉校验（结算现金流不在 gross 累加器里）。
    # 旧实现 net 与 expected_cf 同公式同输入恒等 → 永不告警（虚假安全感，审计 C5）。
    if (
        expected_cashflow is not None
        and abs(fills_net - expected_cashflow) > cashflow_tolerance
    ):
        logger.warning(
            "策略溢价池成交部分 %.6f 与 fills 现金流 %.6f 不一致",
            fills_net,
            expected_cashflow,
        )

    sync_phase(st)
    return st, wings


def strategy_from_positions(
    actual: dict[str, float],
    *,
    snap,
    spot: float,
    decision_date: str,
    daily_max_dte: int = 3,
    perp_spec=None,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    """由交易所实际仓位重建策略状态（冷启动 / --adopt-state 之后首跑，硬伤审查 #8）。

    旧冷启动对全部历史做 mark 重放、取「假想历史的终态」作目标——与账户真实
    仓位毫无关系，diff 之后会把真实仓位调成一段从未发生过的历史的终点。现以
    真实仓位为起点、只做单日决策。

    重建口径（历史不可知的部分取中性值）：
    - 空头期权 → ShortLeg，entry_mark = 当前 mark（止盈阈值从今天起算），
      tenor 按剩余期限（≤ daily_max_dte 天为 daily，否则 weekly）；
    - 多头期权 → 同向 wing（每个方向至多一条，策略只跟踪一条）；
    - 空头 perp → perp_contracts（= 持有的 USD）+ 一个以当前 spot 为卖出价的 USD lot；
    - premium 池从零开始。
    无法表示的仓位（同向多条多头期权、多头 perp——BTC 本位策略从不持有——、快照里
    找不到的合约）直接拒绝（``UnrepresentablePositionsError``），否则策略不认识的
    仓位会在 diff 里被静默平掉。
    """
    from models.option_math import dte_at
    from models.perp import PERP_INSTRUMENT, get_perp_spec

    quotes = {q.raw_symbol: q for q in getattr(snap, "quotes", [])}
    st = WheelState()
    wings: dict[str, tuple[OptionQuote, float]] = {}
    problems: list[str] = []
    for symbol, qty in sorted(actual.items()):
        qty = float(qty)
        if abs(qty) < 1e-9:
            continue
        if symbol == PERP_COL:
            if qty > 0:
                problems.append(f"多头 perp {qty:g} 张（BTC 本位策略只持有空 perp = USD）")
                continue
            spec = perp_spec or get_perp_spec(PERP_INSTRUMENT)
            st.perp_contracts = qty
            usd = -qty * spec.contract_size_usd
            st.lots.append(open_usd_lot(
                source_call_symbol="adopted",
                settlement_event_id=f"adopt:{decision_date}",
                option_contracts=usd / spot if spot > 0 else 0.0,
                strike_usd=spot,
                perp_instrument=spec.symbol,
                perp_contracts=qty,
            ))
            st.basis_strike = spot
            continue
        quote = quotes.get(symbol)
        if quote is None:
            problems.append(f"{symbol} 不在当前期权链快照中")
            continue
        if qty < 0:
            tenor = "daily" if dte_at(quote.expiry_str, decision_date) <= daily_max_dte else "weekly"
            st.shorts.append(ShortLeg(quote, float(quote.mark), tenor, quote.option_type, abs(qty)))
            continue
        side = quote.option_type
        if side in wings:
            problems.append(f"同向多头期权不止一条（{wings[side][0].raw_symbol} 与 {symbol}）")
            continue
        wings[side] = (quote, qty)
    if problems:
        raise UnrepresentablePositionsError("无法由实际仓位重建策略状态: " + "; ".join(problems))
    sync_phase(st)
    return st, wings


def converge_partial_strategy(
    committed: dict | None,
    pending: dict | None,
    *,
    recorded: dict[str, float],
    actual: dict[str, float],
    fills: list[dict],
    partial_decision_ts: Any,
    decision_ts: Any,
    decision_date: str,
    quote_for: Callable[[str], OptionQuote | None],
    spot: Callable[[], float | None] | float | None = None,
    daily_max_dte: int = 3,
    daily_take_profit_pct: float | None = None,
    perp_spec=None,
    perp_tolerance: float = 1.0,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]], dict[str, Any]]:
    """partial 次日自动收敛（审查 P1-1）：由交易所仓位与两份账本重建「就是交易所仓位」的策略状态。

    partial 不推进 committed strategy（S0 = 当日起点账本），本轮 propose 的结果
    （S1 = pending）随 partial 一起落盘。次日 S0 已不是交易所仓位（F4 / SoundBasis），
    旧实现在这里整体拒绝、直到人工 --adopt-state 清空 strategy。本函数改为按腿重建：

    - 仓位一律以交易所为准：实时仓位 ``actual`` 给出未到期的腿与 perp；partial 结束时
      记录的 ``recorded`` 给出「partial 之后才到期、仍待策略结算」的腿（交易所已交割，
      实时仓位里看不到）——仅当 perp 自记录以来没变（记录之后没有未落盘的运行动过
      它，否则这些腿的转换可能已做过）。自动收敛前 positions_match 已保证这一点；
      --adopt-state（崩溃之后）则可能不满足，此时这些腿不再结算。
    - 每条腿的策略字段按 S1 → S0 查找：tenor、exit_policy_id、take_profit_pct、quote
      原样保留；entry_mark 与 reconcile_strategy_to_actual 同源（全量 fills 的开仓 VWAP，
      无成交时沿用账本值）。两份账本都不认识的实时腿按快照重建（与冷启动同口径），
      exit policy 按 tenor 取开仓时的规则。
    - perp 张数取交易所。USD lots：交易所 perp 与 S1 一致 → 用 S1 的 lots（本轮的
      币/USD 转换已成交）；与 S0 一致 → 用 S0 的 lots，并**保留 S0 中在 partial 之前
      已到期的腿**，由本次 propose 重做结算与 perp 转换（转换没有成交，等于把 C3 的
      同日重跑推迟一天）；两者都不一致（perp 部分成交）→ 以 S1（无 S1 时 S0）为底、
      按差额 FIFO 缩减 lots 或补一笔按当前 spot 计价的 lot，不重做结算，绝不重复转换。
    - 权利金池与 commit 同口径：从全量 fills 重建。

    无法表示的仓位（多头 perp、同向两条多头期权、快照里找不到的未知实时合约）抛
    RuntimeError——调用方据此拒绝按策略决策（降风险通道仍按实际仓位运行）。

    返回 (state, wings, audit)；audit 记录每条腿 / lots 的来源，供落盘审计。
    """
    from models.perp import PERP_INSTRUMENT, get_perp_spec
    from strategy.tail_engine.state import _merge_wings
    from strategy.wheel import wheel_positions

    spec = perp_spec or get_perp_spec(PERP_INSTRUMENT)
    s0, w0 = strategy_from_dict(committed)
    s1, w1 = strategy_from_dict(pending) if pending else (None, None)
    problems: list[str] = []
    notes: list[str] = []

    p_perp = float(actual.get(PERP_COL, 0.0))
    if p_perp > perp_tolerance - 1e-9:
        problems.append(f"多头 perp {p_perp:g} 张（BTC 本位策略只持有空 perp = USD）")

    if s1 is not None and abs(p_perp - s1.perp_contracts) < perp_tolerance:
        base, base_name, redo = s1, "pending", False
    elif abs(p_perp - s0.perp_contracts) < perp_tolerance:
        base, base_name, redo = s0, "committed", True
    else:
        base, base_name, redo = (s1, "pending", False) if s1 is not None else (s0, "committed", False)

    known_shorts: dict[str, tuple[ShortLeg, str]] = {}
    known_wings: dict[str, tuple[str, OptionQuote, str]] = {}
    for label, st_src, wings_src in (("committed", s0, w0), ("pending", s1, w1)):
        if st_src is None:
            continue
        for leg in st_src.shorts:  # 后写覆盖先写：S1 优先
            known_shorts[leg.quote.raw_symbol] = (leg, label)
        for side, (quote, _qty) in (wings_src or {}).items():
            known_wings[quote.raw_symbol] = (side, quote, label)

    vwaps = _fill_vwap_by_instrument(fills)
    leg_sources: dict[str, str] = {}
    wing_sources: dict[str, str] = {}
    shorts: list[ShortLeg] = []
    wings: dict[str, tuple[OptionQuote, float]] = {}

    def _short(sym: str, contracts: float, *, allow_rebuild: bool) -> ShortLeg | None:
        known = known_shorts.get(sym)
        if known is not None:
            leg, source = copy.deepcopy(known[0]), known[1]
        elif allow_rebuild:
            quote = quote_for(sym)
            if quote is None:
                problems.append(f"{sym} 不在两份账本中，也不在当前期权链快照中")
                return None
            daily = dte_at(quote.expiry_str, decision_date) <= daily_max_dte
            leg = ShortLeg(
                quote, float(quote.mark), "daily" if daily else "weekly", quote.option_type, contracts,
                exit_policy_id="daily_take_profit" if daily else "default",
                take_profit_pct=daily_take_profit_pct if daily else None,
            )
            source = "rebuilt"
        else:
            notes.append(f"已交割的 {sym}（{contracts:g} 张）两份账本都不认识，交易所已结算，跳过")
            return None
        leg.contracts = contracts
        if sym in vwaps:
            leg.entry_mark = vwaps[sym]
        leg_sources[sym] = source
        return leg

    def _wing(sym: str, qty: float, *, live: bool) -> None:
        known = known_wings.get(sym)
        if known is not None:
            side, quote, source = known
        elif live:
            quote = quote_for(sym)
            if quote is None:
                problems.append(f"{sym} 不在两份账本中，也不在当前期权链快照中")
                return
            side, source = quote.option_type, "rebuilt"
        else:
            notes.append(f"已交割的多头 {sym} 两份账本都不认识，跳过")
            return
        if side in wings:
            message = f"同向多头期权不止一条（{wings[side][0].raw_symbol} 与 {sym}）"
            if live:
                problems.append(message)
            else:
                notes.append(message + "，已交割的一条不计入")
            return
        wings[side] = (quote, qty)
        wing_sources[sym] = source

    # 1) 未到期的实时仓位（交易所为准）
    for sym, raw_qty in sorted(actual.items()):
        qty = float(raw_qty)
        if sym == PERP_COL or abs(qty) < 1e-9:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None:
            problems.append(f"无法识别的合约 {sym}")
            continue
        if is_settled(parsed.expiry_str, decision_ts):
            continue
        if qty < 0:
            leg = _short(sym, -qty, allow_rebuild=True)
            if leg is not None:
                shorts.append(leg)
        else:
            _wing(sym, qty, live=True)

    # 2) partial 结束时仍持有、此后才到期的腿：交易所已交割，策略尚未结算。
    #    记录之后若有未落盘的运行（崩溃后 --adopt-state）动过 perp，这些腿的币/USD 转换
    #    可能已经做过——不再结算（宁可少转一次，绝不重复转换，F4 反例 A）。自动收敛前
    #    positions_match 已核对记录 = 交易所，这一条件恒成立。
    recorded_perp = float(recorded.get(PERP_COL, 0.0))
    settle_held = abs(p_perp - recorded_perp) < perp_tolerance
    for sym, raw_qty in sorted(recorded.items()):
        qty = float(raw_qty)
        if sym == PERP_COL or abs(qty) < 1e-9:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None or not is_settled(parsed.expiry_str, decision_ts):
            continue
        if is_settled(parsed.expiry_str, partial_decision_ts):
            continue  # partial 之前已交割：交给下面的 redo 判定
        if not settle_held:
            notes.append(
                f"{sym} 记录后已交割，但 perp 自记录以来已变（{recorded_perp:g} → {p_perp:g}），"
                "可能已被未落盘的运行结算，不再结算"
            )
            continue
        if qty < 0:
            leg = _short(sym, -qty, allow_rebuild=False)
            if leg is not None:
                shorts.append(leg)
        else:
            _wing(sym, qty, live=False)

    # 3) perp 转换没有成交（交易所 perp = S0）：S0 中 partial 之前已到期的腿留给本次 propose 重做结算
    redo_legs: list[str] = []
    if redo:
        held = {leg.quote.raw_symbol for leg in shorts}
        for leg in s0.shorts:
            sym = leg.quote.raw_symbol
            if sym in held or not is_settled(leg.quote.expiration_utc, partial_decision_ts):
                continue
            shorts.append(copy.deepcopy(leg))
            leg_sources[sym] = "committed:redo_settlement"
            redo_legs.append(sym)

    if problems:
        raise RuntimeError("partial 次日自动收敛失败: " + "; ".join(problems))

    st = WheelState(shorts=shorts, perp_contracts=p_perp, lots=copy.deepcopy(base.lots))
    lots_note = "kept"
    if abs(p_perp - base.perp_contracts) >= perp_tolerance:
        if abs(p_perp) < perp_tolerance:
            close_lots_when_perp_flat(st.lots)
            lots_note = "closed (perp flat)"
        else:
            diff_usd = short_perp_usd(p_perp, spec) - short_perp_usd(base.perp_contracts, spec)
            if diff_usd < 0:
                reduce_lots_usd(st.lots, -diff_usd)
                lots_note = f"reduced {-diff_usd:,.0f} USD (FIFO)"
            else:
                spot_value = spot() if callable(spot) else spot
                strike = float(spot_value) if spot_value and float(spot_value) > 0 else float(base.basis_strike)
                if strike <= 0:
                    raise RuntimeError("partial 次日自动收敛失败: perp 多出的 USD 无法计价（无 spot / basis）")
                st.lots.append(open_usd_lot(
                    source_call_symbol="converged",
                    settlement_event_id=f"converge:{decision_date}",
                    option_contracts=diff_usd / strike,
                    strike_usd=strike,
                    perp_instrument=spec.symbol,
                    perp_contracts=-diff_usd / spec.contract_size_usd,
                ))
                lots_note = f"added {diff_usd:,.0f} USD @ {strike:,.0f}"
    st.basis_strike = weighted_basis_usd(st.lots)
    # 审计 B-12：结算现金流取自收敛底账（base）——base=pending 时 partial 当日的结算已做；
    # base=committed（redo）时短腿结算交给本次 propose 重做，但同日已到期实值保护翼的
    # tail_settle 不涉及永续转换且未放回 wings，须从 s1.premium 一并带入（审计 N-06，按 event_id 去重）。
    carry_pool = base.premium
    if redo and s1 is not None:
        extra_tail = _tail_settlement_entries(s1.premium)
        if extra_tail:
            carry_pool = PremiumPool(ledger=[*base.premium.ledger, *extra_tail])
    st.premium, _fills_net = rebuild_premium_pool(fills, date=decision_date, carry_from=carry_pool)
    sync_phase(st)

    book = wheel_positions(st)
    _merge_wings(book, wings)
    audit = {
        "kind": "auto_converge",
        "decision_date": decision_date,
        "base": base_name,
        "perp": {
            "exchange": p_perp,
            "pending": s1.perp_contracts if s1 is not None else None,
            "committed": s0.perp_contracts,
        },
        "lots": lots_note,
        "legs": leg_sources,
        "wings": wing_sources,
        "redo_settlement": redo_legs,
        "notes": notes,
        "book": book,
    }
    return st, wings, audit
