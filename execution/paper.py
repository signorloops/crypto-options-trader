"""Paper execution adapter for approved strategy intents."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from accounting.ledger import EventType, Ledger, LedgerEvent
from accounting.portfolio import PositionBook
from risk.limits import RiskDecision


@dataclass(frozen=True)
class Fill:
    date: str
    symbol: str
    quantity: float
    price_btc: float = 0.0
    position_after: float = 0.0
    reason: str = "paper_fill"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_event(self, *, cash_accounting: bool = True) -> LedgerEvent:
        economic_cashflow = -self.quantity * self.price_btc
        metadata = dict(self.metadata)
        if cash_accounting:
            cashflow = economic_cashflow
        else:
            cashflow = 0.0
            metadata["cash_accounting"] = False
            metadata["economic_cashflow_btc"] = economic_cashflow
        return LedgerEvent(
            date=self.date,
            event_type=EventType.PAPER_FILL,
            instrument=self.symbol,
            quantity=self.quantity,
            price_btc=self.price_btc,
            cashflow_btc=cashflow,
            position_after=self.position_after,
            reason=self.reason,
            metadata=metadata,
        )


class PaperBroker:
    def execute(
        self,
        decisions: list[RiskDecision],
        *,
        book: PositionBook,
        ledger: Ledger | None = None,
        cash_accounting: bool = True,
    ) -> list[Fill]:
        fills: list[Fill] = []
        for decision in decisions:
            if not decision.approved:
                continue
            intent = decision.intent
            position_after = book.apply_delta(intent.symbol, intent.quantity_delta)
            fill = Fill(
                date=intent.date,
                symbol=intent.symbol,
                quantity=intent.quantity_delta,
                price_btc=intent.price_btc,
                position_after=position_after,
                reason=intent.reason,
                metadata={"action": intent.action.value, **intent.metadata},
            )
            fills.append(fill)
            if ledger is not None:
                ledger.record(fill.to_event(cash_accounting=cash_accounting))
        return fills
