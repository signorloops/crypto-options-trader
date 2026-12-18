"""Wheel 权利金收入账本。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class PremiumPool:
    """累计权利金（BTC），用于拨款买尾部期权。

    费用口径（审计 #11）：净额。WheelConfig.fees 接线时开仓 credit /
    买回 debit 均按 FeeSchedule 估算费后的净额入账，与实盘 reconciliation
    （execution/fills.option_fill_cashflow = 毛额 - fee）同口径——研究侧
    高估可用尾部预算的分歧已消除。fees=None（旧配置/测试）保持历史毛额。
    """

    balance_btc: float = 0.0
    total_earned_btc: float = 0.0
    total_spent_btc: float = 0.0
    overdraft_btc: float = 0.0
    ledger: list[dict] = field(default_factory=list)

    def credit(self, amount: float, reason: str, date: str, *, event_id: str | None = None) -> None:
        """event_id：非成交现金流（到期结算）的稳定事件编号，供实盘从成交重建池时保留并去重（审计 B-12）。"""
        if amount <= 0:
            return
        self.balance_btc += amount
        self.total_earned_btc += amount
        entry = {"date": date, "type": "credit", "amount": amount, "reason": reason}
        if event_id:
            entry["event_id"] = event_id
        self.ledger.append(entry)

    def debit(self, amount: float, reason: str, date: str, *, event_id: str | None = None) -> bool:
        if amount <= 0 or amount > self.balance_btc:
            return False
        self.balance_btc -= amount
        self.total_spent_btc += amount
        entry = {"date": date, "type": "debit", "amount": amount, "reason": reason}
        if event_id:
            entry["event_id"] = event_id
        self.ledger.append(entry)
        return True

    def force_debit(self, amount: float, reason: str, date: str, *, event_id: str | None = None) -> None:
        """Debit even when it overdraws the pool.

        到期结算 / 趋势平仓 / 日权止盈必须成交，即使溢价池不足。此时直接透支
        balance_btc（可为负），并把透支额累计到 overdraft_btc、ledger 条目打
        forced=True，让负余额可被审计而非静默。
        """
        if amount <= 0:
            return
        if self.debit(amount, reason, date, event_id=event_id):
            return
        self.balance_btc -= amount
        self.total_spent_btc += amount
        self.overdraft_btc += amount
        entry = {"date": date, "type": "debit", "amount": amount, "reason": reason, "forced": True}
        if event_id:
            entry["event_id"] = event_id
        self.ledger.append(entry)

    def force_debit_capped(
        self, amount: float, reason: str, date: str, *, max_overdraft: float = 0.0,
    ) -> float:
        """force_debit 的封顶版本：透支额不超过 max_overdraft（BTC）。

        返回实际成交的扣款额（可能小于 amount）。溢价池不足时优先用完全部余额，
        差额计入 overdraft 但不超过 max_overdraft；超出部分返回 0（拒绝成交）。
        用于 force_hedge_on_short_put 的套保拨款——「借钱买保护」必须有上限。
        """
        if amount <= 0:
            return 0.0
        if self.debit(amount, reason, date):
            return amount
        available = max(self.balance_btc, 0.0) + max_overdraft
        if available <= 0:
            return 0.0
        actual = min(amount, available)
        self.balance_btc -= actual
        self.total_spent_btc += actual
        self.overdraft_btc += max(actual - max(self.balance_btc + actual, 0.0), 0.0)
        self.ledger.append({
            "date": date, "type": "debit", "amount": actual,
            "reason": reason, "forced": True, "capped": actual < amount,
        })
        return actual

    def reverse_credit(self, amount: float, reason: str, date: str) -> None:
        """撤销一笔 credit（审计 E3）：扣回 balance/total_earned，不抬高 spent/overdraft。"""
        if amount <= 0:
            return
        self.balance_btc -= amount
        self.total_earned_btc = max(0.0, self.total_earned_btc - amount)
        self.ledger.append({
            "date": date, "type": "reverse_credit", "amount": amount, "reason": reason,
        })

    def reverse_debit(self, amount: float, reason: str, date: str) -> None:
        """撤销一笔 debit（审计 E3）：加回 balance、下调 spent，并按需收缩 overdraft。"""
        if amount <= 0:
            return
        self.balance_btc += amount
        self.total_spent_btc = max(0.0, self.total_spent_btc - amount)
        # 透支随余额回补而下降：回补后若 balance≥0 则清零，否则减 amount
        if self.balance_btc >= -1e-12:
            self.overdraft_btc = 0.0
        else:
            self.overdraft_btc = max(0.0, self.overdraft_btc - amount)
        self.ledger.append({
            "date": date, "type": "reverse_debit", "amount": amount, "reason": reason,
        })

    def allocate(self, max_amount: float, pct: float) -> float:
        """返回本次可拨款金额。"""
        cap = self.balance_btc * pct
        return min(max_amount, cap, self.balance_btc)
