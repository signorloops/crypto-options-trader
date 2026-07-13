"""Premium pool view derived from ledger events."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from accounting.ledger import EventType, Ledger, LedgerEvent


@dataclass(frozen=True)
class PremiumSummary:
    balance_btc: float = 0.0
    total_earned_btc: float = 0.0
    total_spent_btc: float = 0.0

    @classmethod
    def from_events(cls, events: Iterable[LedgerEvent]) -> "PremiumSummary":
        earned = 0.0
        spent = 0.0
        balance = 0.0
        for event in events:
            event_type = event.event_type.value if isinstance(event.event_type, EventType) else event.event_type
            if event_type != EventType.PREMIUM_CASHFLOW.value:
                continue
            cashflow = float(event.cashflow_btc)
            balance += cashflow
            if cashflow > 0:
                earned += cashflow
            elif cashflow < 0:
                spent += abs(cashflow)
        return cls(balance_btc=balance, total_earned_btc=earned, total_spent_btc=spent)

    @classmethod
    def from_ledger(cls, ledger: Ledger) -> "PremiumSummary":
        return cls.from_events(ledger.events)


def sync_pool_from_summary(pool, summary: PremiumSummary) -> None:
    pool.balance_btc = summary.balance_btc
    pool.total_earned_btc = summary.total_earned_btc
    pool.total_spent_btc = summary.total_spent_btc


def premium_events_from_pool_entries(entries: list[dict]) -> list[LedgerEvent]:
    events: list[LedgerEvent] = []
    for entry in entries:
        amount = float(entry.get("amount", 0.0))
        if amount <= 0:
            continue
        entry_type = str(entry.get("type", ""))
        cashflow = amount if entry_type == "credit" else -amount
        events.append(LedgerEvent(
            date=str(entry.get("date", "")),
            event_type=EventType.PREMIUM_CASHFLOW,
            cashflow_btc=cashflow,
            reason=str(entry.get("reason", "")),
            metadata={"source": "premium_pool", "entry_type": entry_type},
        ))
    return events
