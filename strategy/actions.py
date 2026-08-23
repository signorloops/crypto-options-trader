"""Structured strategy actions emitted by strategy state machines."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from accounting.ledger import EventType, LedgerEvent


class StrategyActionType(StrEnum):
    SELL_TO_OPEN_OPTION = "sell_to_open_option"
    BUY_TO_CLOSE_OPTION = "buy_to_close_option"
    OPTION_SETTLEMENT = "option_settlement"
    PERP_REBALANCE = "perp_rebalance"
    BUY_TAIL = "buy_tail"
    SELL_TAIL = "sell_tail"
    TAIL_SETTLEMENT = "tail_settlement"


@dataclass(frozen=True)
class StrategyAction:
    date: str
    action_type: StrategyActionType | str
    symbol: str
    quantity_delta: float = 0.0
    target_quantity: float = 0.0
    price_btc: float = 0.0
    cashflow_btc: float = 0.0
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_event(self) -> LedgerEvent:
        action_type = self.action_type.value if isinstance(self.action_type, StrategyActionType) else self.action_type
        return LedgerEvent(
            date=self.date,
            event_type=EventType.STRATEGY_ACTION,
            instrument=self.symbol,
            quantity=self.quantity_delta,
            price_btc=self.price_btc,
            cashflow_btc=0.0,
            position_after=self.target_quantity,
            reason=self.reason,
            metadata={"action_type": action_type, "strategy_cashflow_btc": self.cashflow_btc, **self.metadata},
        )

    def intent_reason(self) -> str:
        action_type = self.action_type.value if isinstance(self.action_type, StrategyActionType) else self.action_type
        return self.reason or action_type

    def intent_metadata(self) -> dict[str, Any]:
        action_type = self.action_type.value if isinstance(self.action_type, StrategyActionType) else self.action_type
        return {
            "strategy_action_type": action_type,
            "strategy_cashflow_btc": self.cashflow_btc,
            **self.metadata,
        }
