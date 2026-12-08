"""Step 3 子模块：WheelState / wings / lots 的不可变快照与合并"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from accounting.premium import PremiumSummary
from models.perp import PERP_INSTRUMENT, InversePerpSpec, get_perp_spec
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyAction
from strategy.lots import uncovered_put_contracts
from strategy.tail import PortfolioExposure, TailConfig
from strategy.wheel import WheelState


def _exposure(st: WheelState, spec: InversePerpSpec | None = None) -> PortfolioExposure:
    spec = spec or get_perp_spec(PERP_INSTRUMENT)
    return PortfolioExposure(
        has_short_put=any(s.option_type == "P" for s in st.shorts),
        has_short_call=any(s.option_type == "C" for s in st.shorts),
        has_long_perp=st.perp_contracts > 0,
        has_short_perp=st.perp_contracts < 0,
        has_naked_put=uncovered_put_contracts(st.shorts, st.perp_contracts, spec) > 1e-9,
    )


def _merge_wings(pos: dict[str, float], wings: dict[str, tuple[OptionQuote, float]]) -> None:
    for quote, size in wings.values():
        if quote is not None and size > 0:
            pos[quote.raw_symbol] = pos.get(quote.raw_symbol, 0) + size


def _primary_wing(
    wings: dict[str, tuple[OptionQuote, float]],
) -> tuple[OptionQuote | None, float, list[tuple[OptionQuote, float]]]:
    """Put wing 作主尾部（delivery floor 的配对对象）；Call wing 进 extra_longs。"""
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


@dataclass
class TargetExecutionResult:
    premium_cursor: int
    premium_summary: PremiumSummary
    intents: list
    decisions: list
    executed_positions: dict[str, float]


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
