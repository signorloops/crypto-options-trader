"""读模型：从事件账本推导溢价池视图（PremiumSummary）。

写模型（credit/force_debit 的 PremiumPool）在 strategy/premium_pool.py
（审计 #16 改名消歧：两个 premium 同名、读写语义不可从名字分辨）。

Premium pool view derived from ledger events."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from accounting.ledger import EventType, Ledger, LedgerEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PremiumSummary:
    balance_btc: float = 0.0
    total_earned_btc: float = 0.0
    total_spent_btc: float = 0.0

    @classmethod
    def from_events(cls, events: Iterable[LedgerEvent]) -> PremiumSummary:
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
    def from_ledger(cls, ledger: Ledger) -> PremiumSummary:
        return cls.from_events(ledger.events)


def sync_pool_from_summary(pool, summary: PremiumSummary) -> None:
    # 对账：内存池余额应与账本回放一致；不一致说明有 premium_cashflow 漏记/重记或符号错。
    if abs((pool.balance_btc or 0.0) - summary.balance_btc) > 1e-9:
        logger.warning(
            "premium 内存池余额 %.6f 与账本回放 %.6f 不一致（可能漏记/重记 premium_cashflow 事件）",
            pool.balance_btc or 0.0, summary.balance_btc,
        )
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
        # 审计 R18-2：reverse_debit 在池里是 balance += amount（正向）。旧「非 credit 一律
        # -amount」会把它记反号 → rejected buy_tail 回滚后账本回放余额低 2×cost，
        # sync_pool_from_summary 再把正确余额覆写成错误值。
        sign = +1.0 if entry_type in {"credit", "reverse_debit"} else -1.0
        cashflow = sign * amount
        events.append(LedgerEvent(
            date=str(entry.get("date", "")),
            event_type=EventType.PREMIUM_CASHFLOW,
            cashflow_btc=cashflow,
            reason=str(entry.get("reason", "")),
            metadata={"source": "premium_pool", "entry_type": entry_type, "forced": bool(entry.get("forced"))},
        ))
    return events
