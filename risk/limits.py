"""Risk approval objects for strategy intents."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from accounting.ledger import EventType, LedgerEvent
from strategy.intents import TradeIntent


@dataclass(frozen=True)
class RiskDecision:
    intent: TradeIntent
    approved: bool
    reason: str
    mm_btc: float = 0.0
    mm_pct: float = 0.0
    mm_limit_pct: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_event(self) -> LedgerEvent:
        return LedgerEvent(
            date=self.intent.date,
            event_type=EventType.RISK_DECISION,
            instrument=self.intent.symbol,
            quantity=self.intent.quantity_delta,
            price_btc=self.intent.price_btc,
            position_after=self.intent.target_quantity,
            reason=self.reason,
            metadata={
                "approved": self.approved,
                "mm_btc": self.mm_btc,
                "mm_pct": self.mm_pct,
                "mm_limit_pct": self.mm_limit_pct,
                **self.metadata,
            },
        )


class RiskManager:
    def __init__(self, *, strict: bool = False) -> None:
        self.strict = strict

    def approve(
        self,
        intents: list[TradeIntent],
        *,
        mm_btc: float = 0.0,
        mm_pct: float = 0.0,
        mm_limit_pct: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> list[RiskDecision]:
        decisions: list[RiskDecision] = []
        over_limit = mm_pct > mm_limit_pct
        for intent in intents:
            risk_increasing = intent.is_opening_risk
            approved = not (self.strict and over_limit and risk_increasing)
            reason = "approved" if approved else "rejected_mm_limit"
            decisions.append(RiskDecision(
                intent=intent,
                approved=approved,
                reason=reason,
                mm_btc=mm_btc,
                mm_pct=mm_pct,
                mm_limit_pct=mm_limit_pct,
                metadata=metadata or {},
            ))
        return decisions
