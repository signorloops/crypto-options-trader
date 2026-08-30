"""hypothesis 属性测试：三条跨模块不变量。

覆盖面（每条属性 @given 生成 1000 组输入，settings(max_examples=1000)）：

1. premium 池↔账本回放一致性：任意 credit/debit（含 reverse/forced）序列后，
   PremiumSummary.from_events 回放出的 balance_btc 必须等于
   sum(credits) - sum(debits)，sync_pool_from_summary 不改写该等式。
2. tick 网格对齐：OptionsRebalancer._round_price 对任意 price/tick/action，
   输出必须是 tick 的整数倍（Deribit 10043 price_wrong_tick 拒单防线）。
3. 步长量化：OptionsRebalancer._round_amount_down 对任意 amount/step，
   输出必须 ≤ 原值且是 step 的整数倍（不超定仓目标/保证金预算）。
"""

from __future__ import annotations

import unittest

from hypothesis import given, settings
from hypothesis import strategies as st

from accounting.ledger import EventType, Ledger
from accounting.premium import PremiumSummary, premium_events_from_pool_entries, sync_pool_from_summary
from deribit.executor import OptionsRebalancer
from strategy.premium_pool import PremiumPool

# Deribit BTC 期权真实网格：tick ∈ {0.0001..0.05}（tick_size_steps 分档），
# 数量步长 ∈ {0.1, 1, 10}（按合约名义价值分档）。浮点安全上界统一取 1e6。
TICKS = st.sampled_from([0.0001, 0.0005, 0.001, 0.005, 0.01, 0.05])
AMOUNT_STEPS = st.sampled_from([0.1, 0.5, 1.0, 10.0])
NONNEG_PRICE = st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False)
NONNEG_AMOUNT = st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False)
# 权利金金额量级：单笔 0 ~ 0.05 BTC（期权权利金），累计路径长度 0 ~ 40 笔。
PREMIUM_AMOUNT = st.floats(min_value=0.0, max_value=0.05, allow_nan=False, allow_infinity=False)

OPERATIONS = ["credit", "debit", "force_debit", "reverse_credit", "reverse_debit"]


def _apply_operation(pool: PremiumPool, op: str, amount: float, idx: int) -> None:
    """按操作名驱动 PremiumPool。debit 超 balance 会返回 False（被拒绝），
    force_debit / reverse_* 无条件生效——与真实策略路径一致。"""
    date = f"2026-01-{idx % 28 + 1:02d}"
    reason = f"property-{op}-{idx}"
    if op == "credit":
        pool.credit(amount, reason, date)
    elif op == "debit":
        pool.debit(amount, reason, date)
    elif op == "force_debit":
        pool.force_debit(amount, reason, date)
    elif op == "reverse_credit":
        pool.reverse_credit(amount, reason, date)
    else:
        pool.reverse_debit(amount, reason, date)


class PremiumPoolLedgerReplayProperty(unittest.TestCase):
    """属性 1：池余额（显式跟踪）== 账本回放余额 == 显式重算的净现金流。"""

    @settings(max_examples=1000, deadline=None)
    @given(
        operations=st.lists(
            st.tuples(st.sampled_from(OPERATIONS), PREMIUM_AMOUNT),
            min_size=0,
            max_size=40,
        )
    )
    def test_pool_balance_equals_ledger_replay(self, operations: list[tuple[str, float]]) -> None:
        pool = PremiumPool()
        for idx, (op, amount) in enumerate(operations):
            _apply_operation(pool, op, amount, idx)

        # 不变量 A：池自身显式跟踪的余额 == 账本回放余额。
        # premium_events_from_pool_entries 把 ledger 条目映射为 premium_cashflow
        # 事件（reverse_debit 记正向，R18-2），PremiumSummary.from_events 重放。
        events = premium_events_from_pool_entries(pool.ledger)
        summary = PremiumSummary.from_events(events)
        self.assertAlmostEqual(pool.balance_btc, summary.balance_btc, places=9)

        # 不变量 B：账本回放余额 == 显式重算 sum(credits) - sum(debits)。
        # credits = credit + reverse_debit（余额正向），debits = 成功的 debit
        # + force_debit + reverse_credit（余额负向）。
        credits = 0.0
        debits = 0.0
        for entry in pool.ledger:
            entry_type = entry["type"]
            amount = float(entry["amount"])
            if entry_type in ("credit", "reverse_debit"):
                credits += amount
            else:
                debits += amount
        self.assertAlmostEqual(summary.balance_btc, credits - debits, places=9)

        # 不变量 C：sync_pool_from_summary 之后，池↔账本仍一致（同步本身
        # 不得引入漂移——审计 R18-2 曾在此把正确余额覆写成错误值）。
        sync_pool_from_summary(pool, summary)
        self.assertAlmostEqual(pool.balance_btc, PremiumSummary.from_events(
            premium_events_from_pool_entries(pool.ledger)
        ).balance_btc, places=9)

        # 不变量 D：同一事件序列写进事件账本再回放，结论不变（ledger.record
        # 逐条累加 cashflow，与 PremiumSummary 的过滤路径独立）。
        ledger = Ledger()
        for event in events:
            ledger.record(event)
        self.assertAlmostEqual(summary.balance_btc, sum(
            float(event.cashflow_btc) for event in ledger.events
            if (event.event_type.value if isinstance(event.event_type, EventType) else event.event_type)
            == EventType.PREMIUM_CASHFLOW.value
        ), places=9)


class TickGridAlignmentProperty(unittest.TestCase):
    """属性 2：_round_price 输出必须落在 tick 网格上（任意方向取整后仍对齐）。"""

    @settings(max_examples=1000, deadline=None)
    @given(price=NONNEG_PRICE, tick=TICKS, action=st.sampled_from(["buy", "sell"]))
    def test_rounded_price_is_tick_multiple(self, price: float, tick: float, action: str) -> None:
        rounded = OptionsRebalancer._round_price(price, tick, action)
        # 输出必须是 tick 的整数倍（容差吸收 rounded*tick 的浮点表示误差）。
        units = rounded / tick
        self.assertLessEqual(abs(units - round(units)), 1e-6)
        # 输出为正（max(..., tick) 下限保护，非正价会被 Deribit 拒单）。
        self.assertGreaterEqual(rounded, tick)
        # 方向语义：buy 向上取整（积极跨价成交）、sell 向下取整（不低于预期
        # 偏移）。仅对 price ≥ tick 的可成交区间断言——price 低于一个 tick 时
        # 生产代码的 max(..., tick) 下限保护会合法地把价格抬到 tick。
        if price >= tick:
            tolerance = 1e-9
            if action == "buy":
                self.assertGreaterEqual(rounded + tolerance, price)
            else:
                self.assertLessEqual(rounded - tolerance, price)


class AmountStepQuantizationProperty(unittest.TestCase):
    """属性 3：_round_amount_down 输出 ≤ 原值且落在步长网格上。"""

    @settings(max_examples=1000, deadline=None)
    @given(amount=NONNEG_AMOUNT, step=AMOUNT_STEPS)
    def test_quantized_amount_is_step_multiple_and_not_larger(self, amount: float, step: float) -> None:
        quantized = OptionsRebalancer._round_amount_down(amount, step)
        # 向下：不超定仓目标/保证金预算。
        self.assertLessEqual(quantized, amount + 1e-9)
        # 非负（floor 可能产生 -0.0，max(..., 0.0) 已压平）。
        self.assertGreaterEqual(quantized, 0.0)
        # 必须是 step 的整数倍。
        units = quantized / step
        self.assertLessEqual(abs(units - round(units)), 1e-6)
        # 无损路径：amount 本身在网格上时必须原样通过（1e-9 容差吸收
        # target−current 浮点残渣，如 1.0−0.6=0.399…7 不应被 floor 成 0.3）。
        on_grid = amount / step
        if abs(on_grid - round(on_grid)) < 1e-12:
            self.assertAlmostEqual(quantized, amount, places=9)
        # 钳位下界：量化结果若非零则至少一个 step。
        if quantized > 0:
            self.assertGreaterEqual(quantized + 1e-9, step)


if __name__ == "__main__":
    unittest.main()
