"""Event ledger for cash flows, MTM, and NAV snapshots."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import pandas as pd


class EventType(StrEnum):
    OPTION_TRADE = "option_trade"
    OPTION_MTM = "option_mtm"
    OPTION_SETTLEMENT = "option_settlement"
    PREMIUM_CASHFLOW = "premium_cashflow"
    STRATEGY_ACTION = "strategy_action"
    TRADE_INTENT = "trade_intent"
    RISK_DECISION = "risk_decision"
    PAPER_FILL = "paper_fill"
    PERP_REBALANCE = "perp_rebalance"
    PERP_MTM = "perp_mtm"
    PERP_FUNDING = "perp_funding"
    NAV_SNAPSHOT = "nav_snapshot"


@dataclass
class LedgerEvent:
    date: str
    event_type: EventType | str
    instrument: str = ""
    quantity: float = 0.0
    price_btc: float = 0.0
    cashflow_btc: float = 0.0
    pnl_btc: float = 0.0
    position_after: float = 0.0
    nav_btc: float | None = None
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_record(self) -> dict[str, Any]:
        event_type = self.event_type.value if isinstance(self.event_type, EventType) else self.event_type
        return {
            "date": self.date,
            "event_type": event_type,
            "instrument": self.instrument,
            "quantity": self.quantity,
            "price_btc": self.price_btc,
            "cashflow_btc": self.cashflow_btc,
            "pnl_btc": self.pnl_btc,
            "position_after": self.position_after,
            "nav_btc": self.nav_btc,
            "reason": self.reason,
            "metadata": json.dumps(self.metadata, sort_keys=True),
        }


@dataclass
class Ledger:
    initial_equity_btc: float = 1.0
    cash_btc: float | None = None
    events: list[LedgerEvent] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.cash_btc is None:
            self.cash_btc = float(self.initial_equity_btc)

    def record(self, event: LedgerEvent) -> None:
        self.cash_btc = float(self.cash_btc or 0.0) + event.cashflow_btc
        self.events.append(event)

    def snapshot(
        self,
        date: str,
        *,
        nav_btc: float,
        reason: str = "daily_nav",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.record(LedgerEvent(
            date=date,
            event_type=EventType.NAV_SNAPSHOT,
            nav_btc=nav_btc,
            reason=reason,
            metadata=metadata or {},
        ))

    def to_frame(self) -> pd.DataFrame:
        columns = [
            "date",
            "event_type",
            "instrument",
            "quantity",
            "price_btc",
            "cashflow_btc",
            "pnl_btc",
            "position_after",
            "nav_btc",
            "reason",
            "metadata",
        ]
        if not self.events:
            return pd.DataFrame(columns=columns)
        return pd.DataFrame([event.to_record() for event in self.events], columns=columns)
