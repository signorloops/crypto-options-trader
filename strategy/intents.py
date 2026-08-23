"""Trade intent objects and target-position diff helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from accounting.ledger import EventType, LedgerEvent
from models.instruments import PERP_COL


class IntentAction(StrEnum):
    BUY_OPTION = "buy_option"
    SELL_OPTION = "sell_option"
    REBALANCE_PERP = "rebalance_perp"


@dataclass(frozen=True)
class TradeIntent:
    date: str
    symbol: str
    action: IntentAction
    quantity_delta: float
    target_quantity: float
    price_btc: float = 0.0
    reason: str = "target_rebalance"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_opening_risk(self) -> bool:
        action_type = self.metadata.get("strategy_action_type")
        if action_type in {"buy_tail", "option_settlement", "perp_rebalance", "buy_to_close_option"}:
            return False
        if action_type == "sell_tail":
            return True
        if action_type == "sell_to_open_option":
            return True
        current_quantity = self.target_quantity - self.quantity_delta
        if self.symbol == PERP_COL:
            return False
        if self.quantity_delta > 0 and self.target_quantity > 0:
            return False
        return abs(self.target_quantity) > abs(current_quantity)

    def to_event(self) -> LedgerEvent:
        return LedgerEvent(
            date=self.date,
            event_type=EventType.TRADE_INTENT,
            instrument=self.symbol,
            quantity=self.quantity_delta,
            price_btc=self.price_btc,
            position_after=self.target_quantity,
            reason=self.reason,
            metadata={"action": self.action.value, **self.metadata},
        )


def intents_from_target_positions(
    *,
    date: str,
    current_positions: dict[str, float],
    target_positions: dict[str, float],
    price_map: dict[str, float] | None = None,
    reason: str = "target_position_diff",
    reason_by_symbol: dict[str, str] | None = None,
    metadata_by_symbol: dict[str, dict[str, Any]] | None = None,
) -> list[TradeIntent]:
    prices = price_map or {}
    reasons = reason_by_symbol or {}
    metadata = metadata_by_symbol or {}
    symbols = sorted(set(current_positions) | set(target_positions))
    intents: list[TradeIntent] = []
    for symbol in symbols:
        current = float(current_positions.get(symbol, 0.0))
        target = float(target_positions.get(symbol, 0.0))
        delta = target - current
        if abs(delta) < 1e-12:
            continue
        if symbol == PERP_COL:
            action = IntentAction.REBALANCE_PERP
        elif delta > 0:
            action = IntentAction.BUY_OPTION
        else:
            action = IntentAction.SELL_OPTION
        intents.append(TradeIntent(
            date=date,
            symbol=symbol,
            action=action,
            quantity_delta=delta,
            target_quantity=target,
            price_btc=float(prices.get(symbol, 0.0)),
            reason=reasons.get(symbol, reason),
            metadata=dict(metadata.get(symbol, {})),
        ))
    return intents
