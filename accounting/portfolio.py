"""Position book used by backtests and execution adapters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass
class PositionBook:
    positions: dict[str, float] = field(default_factory=dict)

    def get(self, symbol: str) -> float:
        return float(self.positions.get(symbol, 0.0))

    def set(self, symbol: str, quantity: float) -> None:
        if abs(quantity) < 1e-12:
            self.positions.pop(symbol, None)
        else:
            self.positions[symbol] = float(quantity)

    def apply_delta(self, symbol: str, delta: float) -> float:
        new_quantity = self.get(symbol) + float(delta)
        self.set(symbol, new_quantity)
        return new_quantity

    def to_dict(self) -> dict[str, float]:
        return dict(self.positions)

    def option_value_btc(self, marks: Mapping[str, float], *, exclude: set[str] | None = None) -> float:
        excluded = exclude or set()
        return sum(
            qty * float(marks.get(symbol, 0.0))
            for symbol, qty in self.positions.items()
            if symbol not in excluded
        )

    def gross_option_value_btc(self, marks: Mapping[str, float], *, exclude: set[str] | None = None) -> float:
        excluded = exclude or set()
        return sum(
            abs(qty) * float(marks.get(symbol, 0.0))
            for symbol, qty in self.positions.items()
            if symbol not in excluded
        )
