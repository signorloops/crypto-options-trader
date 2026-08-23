"""Step 3 子模块：WheelState / wings / lots 的不可变快照与合并"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from accounting.premium import PremiumSummary
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyAction, StrategyActionType
from strategy.tail import PortfolioExposure, TailConfig
from strategy.tail_engine.helpers import _tail_value_btc, _unit_price_btc
from strategy.wheel import WheelState


def _exposure(st: WheelState) -> PortfolioExposure:
    return PortfolioExposure(
        has_short_put=any(s.option_type == "P" for s in st.shorts),
        has_short_call=any(s.option_type == "C" for s in st.shorts),
        has_long_perp=st.perp_contracts > 0,
        perp_contracts=st.perp_contracts,
    )


def _merge_tail(pos: dict[str, float], tail: OptionQuote | None, size: float) -> None:
    if tail:
        pos[tail.raw_symbol] = pos.get(tail.raw_symbol, 0) + size


def _merge_wings(pos: dict[str, float], wings: dict[str, tuple[OptionQuote, float]]) -> None:
    for quote, size in wings.values():
        if quote is not None and size > 0:
            pos[quote.raw_symbol] = pos.get(quote.raw_symbol, 0) + size


def _primary_wing(
    wings: dict[str, tuple[OptionQuote, float]],
) -> tuple[OptionQuote | None, float, list[tuple[OptionQuote, float]]]:
    """Put wing 作主尾部（压卖 Put MM）；Call wing 进 extra_longs。"""
    put = wings.get("P")
    call = wings.get("C")
    extra: list[tuple[OptionQuote, float]] = []
    if call is not None:
        extra.append(call)
    if put is not None:
        return put[0], put[1], extra
    if call is not None:
        return call[0], call[1], []
    return None, 0.0, []


@dataclass
class TailDayResult:
    wings: dict[str, tuple[OptionQuote, float]]
    side: str | None
    actions: list[StrategyAction]
    logs: list[str]

    @property
    def tail(self) -> OptionQuote | None:
        primary, _, _ = _primary_wing(self.wings)
        return primary

    @property
    def contracts(self) -> float:
        _, qty, _ = _primary_wing(self.wings)
        return qty


@dataclass
class TargetExecutionResult:
    premium_cursor: int
    premium_summary: PremiumSummary
    intents: list
    decisions: list
    executed_positions: dict[str, float]


def _sell_tail(
    st: WheelState,
    tail: OptionQuote,
    snap,
    spot: float,
    date: pd.Timestamp,
    ds: str,
    opt_size: float,
    reason: str,
    metadata: dict,
) -> StrategyAction:
    old_value = _tail_value_btc(tail, snap, spot, date, opt_size)
    if old_value > 0:
        st.premium.credit(old_value, reason, ds)
    return StrategyAction(
        date=ds,
        action_type=StrategyActionType.SELL_TAIL,
        symbol=tail.raw_symbol,
        quantity_delta=-opt_size,
        target_quantity=0.0,
        price_btc=_unit_price_btc(old_value, opt_size),
        cashflow_btc=old_value,
        reason=reason,
        metadata=metadata,
    )


@dataclass
class _TailContext:
    state: WheelState
    snapshot: OptionChainSnapshot
    spot: float
    date: pd.Timestamp
    date_string: str
    contracts: float
    config: TailConfig
    raw_config: dict


@dataclass
class _TailTransition:
    wings: dict[str, tuple[OptionQuote, float]] = field(default_factory=dict)
    actions: list[StrategyAction] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)

    @property
    def held_sides(self) -> tuple[str, ...]:
        return tuple(self.wings.keys())
