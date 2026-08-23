"""Step 3 子模块：尾部套保引擎的纯函数与配置映射"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime

import pandas as pd

from accounting.ledger import Ledger
from accounting.premium import premium_events_from_pool_entries
from models.instruments import PERP_COL
from models.option_math import (
    black_scholes_delta,
    is_after_expiry,
    option_payoff_btc,
    theoretical_mark_btc,
    years_to_expiry,
)
from models.symbols import OptionQuote
from strategy.actions import StrategyAction, StrategyActionType
from strategy.tail import TailConfig

logger = logging.getLogger(__name__)


def _tail_config(cfg: dict) -> TailConfig:
    t = cfg.get("tail", {})
    return TailConfig(
        enabled=t.get("enabled", True),
        put_delta=t.get("put_delta", 0.12),
        call_delta=t.get("call_delta", 0.12),
        far_dte=t.get("far_dte", 60),
        rollover_dte=t.get("rollover_dte", 14),
        min_premium_btc=t.get("min_premium_btc", 0.005),
        premium_pct_to_tail=t.get("premium_pct_to_tail", 0.50),
        force_hedge_on_short_put=t.get("force_hedge_on_short_put", True),
        max_entry_spread_pct=t.get("max_entry_spread_pct", 0.20),
        roll_max_spread_pct=t.get("roll_max_spread_pct", 0.12),
        rollover_expensive_mult=t.get("rollover_expensive_mult", 2.5),
    )


def _expiry_dte(expiry_str: str, date: pd.Timestamp) -> int:
    exp = datetime.strptime(expiry_str, "%Y%m%d").date()
    return max((exp - date.date()).days, 0)


def _quote_from_snap(snap, symbol: str) -> OptionQuote | None:
    for q in snap.quotes:
        if q.raw_symbol == symbol:
            return q
    return None


def _refresh_option_quote(
    quote: OptionQuote,
    snap,
    spot: float,
    date: pd.Timestamp,
) -> OptionQuote:
    current = _quote_from_snap(snap, quote.raw_symbol)
    if current is not None:
        return current
    iv = quote.mark_iv or 0.50
    return replace(
        quote,
        mark_price=theoretical_mark_btc(quote.raw_symbol, spot, date, iv),
        delta=black_scholes_delta(
            spot,
            quote.strike,
            years_to_expiry(quote.expiry_str, date),
            iv,
            quote.option_type,
        ),
        index_price=spot,
        timestamp=snap.timestamp,
    )


def _tail_value_btc(tail: OptionQuote, snap, spot: float, date: pd.Timestamp, contracts: float) -> float:
    cur = _quote_from_snap(snap, tail.raw_symbol)
    if cur:
        return cur.mark * contracts
    if is_after_expiry(tail.expiry_str, date):
        return 0.0
    if _expiry_dte(tail.expiry_str, date) == 0:
        return option_payoff_btc(spot, tail.strike, tail.option_type) * contracts
    iv = tail.mark_iv or 0.50
    return theoretical_mark_btc(tail.raw_symbol, spot, date, iv) * contracts


def _symbol_price_btc(symbol: str, snap, spot: float, date: pd.Timestamp) -> float:
    if symbol == PERP_COL:
        return 0.0
    cur = _quote_from_snap(snap, symbol)
    if cur:
        return cur.mark
    return theoretical_mark_btc(symbol, spot, date, 0.50)


def _price_map_for_positions(pos: dict[str, float], snap, spot: float, date: pd.Timestamp) -> dict[str, float]:
    return {sym: _symbol_price_btc(sym, snap, spot, date) for sym in pos}


def _record_new_premium_events(ledger: Ledger, pool_entries: list[dict], start: int) -> int:
    new_entries = pool_entries[start:]
    for event in premium_events_from_pool_entries(new_entries):
        ledger.record(event)
    return len(pool_entries)


def _unit_price_btc(total_value_btc: float, contracts: float) -> float:
    return abs(total_value_btc) / contracts if contracts > 0 else 0.0


def _action_maps(actions: list[StrategyAction]) -> tuple[dict[str, str], dict[str, dict]]:
    grouped: dict[str, list[StrategyAction]] = {}
    for action in actions:
        grouped.setdefault(action.symbol, []).append(action)

    reason_by_symbol: dict[str, str] = {}
    metadata_by_symbol: dict[str, dict] = {}
    for symbol, symbol_actions in grouped.items():
        last = symbol_actions[-1]
        metadata = last.intent_metadata()
        if len(symbol_actions) > 1:
            metadata["strategy_action_count"] = len(symbol_actions)
            metadata["strategy_action_types"] = [
                action.action_type.value
                if isinstance(action.action_type, StrategyActionType)
                else str(action.action_type)
                for action in symbol_actions
            ]
        reason_by_symbol[symbol] = last.intent_reason()
        metadata_by_symbol[symbol] = metadata
    return reason_by_symbol, metadata_by_symbol


def _tail_side_from_decision(decision) -> str | None:
    """从 intent metadata / symbol 推断 P/C 侧（审计 E1）。"""
    side = decision.intent.metadata.get("side")
    if side in {"P", "C"}:
        return side
    option_type = decision.intent.metadata.get("option_type")
    if option_type in {"P", "C"}:
        return option_type
    symbol = str(decision.intent.symbol or "")
    if symbol.endswith("-P"):
        return "P"
    if symbol.endswith("-C"):
        return "C"
    return None
