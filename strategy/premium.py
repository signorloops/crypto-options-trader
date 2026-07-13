"""Wheel 权利金收入账本。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class PremiumPool:
    """累计权利金（BTC），用于拨款买尾部期权。"""

    balance_btc: float = 0.0
    total_earned_btc: float = 0.0
    total_spent_btc: float = 0.0
    overdraft_btc: float = 0.0
    ledger: list[dict] = field(default_factory=list)

    def credit(self, amount: float, reason: str, date: str) -> None:
        if amount <= 0:
            return
        self.balance_btc += amount
        self.total_earned_btc += amount
        self.ledger.append({"date": date, "type": "credit", "amount": amount, "reason": reason})

    def debit(self, amount: float, reason: str, date: str) -> bool:
        if amount <= 0 or amount > self.balance_btc:
            return False
        self.balance_btc -= amount
        self.total_spent_btc += amount
        self.ledger.append({"date": date, "type": "debit", "amount": amount, "reason": reason})
        return True

    def force_debit(self, amount: float, reason: str, date: str) -> None:
        """Debit even when it overdraws the pool.

        到期结算 / 趋势平仓 / 日权止盈必须成交，即使溢价池不足。此时直接透支
        balance_btc（可为负），并把透支额累计到 overdraft_btc、ledger 条目打
        forced=True，让负余额可被审计而非静默。
        """
        if amount <= 0:
            return
        if self.debit(amount, reason, date):
            return
        self.balance_btc -= amount
        self.total_spent_btc += amount
        self.overdraft_btc += amount
        self.ledger.append({
            "date": date, "type": "debit", "amount": amount,
            "reason": reason, "forced": True,
        })

    def allocate(self, max_amount: float, pct: float) -> float:
        """返回本次可拨款金额。"""
        cap = self.balance_btc * pct
        return min(max_amount, cap, self.balance_btc)
