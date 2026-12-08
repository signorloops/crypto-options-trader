"""溢价池：净额口径、强制套保与回滚会计。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_audit_r18…（R18-2 回放余额）
- test_audit_residuals…（A3/A9 拒单回滚）
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import (
    PremiumSummary,
    premium_events_from_pool_entries,
    sync_pool_from_summary,
)
from models.margin import MarginConfig
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from strategy.actions import StrategyAction, StrategyActionType
from strategy.intents import IntentAction, TradeIntent
from strategy.premium_pool import PremiumPool
from strategy.tail_engine.manager import (
    _execute_strategy_target,
    _rollback_rejected_opens,
    _tail_action_rejected,
)
from strategy.tail_engine.paper import PaperBroker
from strategy.wheel import (
    WheelConfig,
    WheelState,
    run_wheel_day,
)


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


TAIL = "BTC-25SEP26-60000-P"


SHORT = "BTC-24JUL26-90000-P"


class ReverseDebitSignTest(unittest.TestCase):
    def test_reverse_debit_is_positive_in_replay(self):
        pool = PremiumPool()
        pool.credit(0.10, "sell premium", "2026-07-10")
        pool.force_debit(0.06, "buy tail", "2026-07-10")
        pool.reverse_debit(0.06, "rollback rejected buy_tail", "2026-07-10")
        self.assertAlmostEqual(pool.balance_btc, 0.10)  # 池真实值
        ledger = Ledger(initial_equity_btc=0.0)
        for ev in premium_events_from_pool_entries(list(pool.ledger)):
            ledger.record(ev)
        # 修前 -0.02（reverse_debit 记反号）；修后 0.10
        self.assertAlmostEqual(PremiumSummary.from_ledger(ledger).balance_btc, 0.10)
        sync_pool_from_summary(pool, PremiumSummary.from_ledger(ledger))
        self.assertAlmostEqual(pool.balance_btc, 0.10)


class AuditResidualA3A9Test(unittest.TestCase):
    def test_rejected_tail_roll_rolls_back_premium(self) -> None:
        """A3: 被拒 SELL_TAIL/BUY_TAIL 必须回滚 premium。"""
        state = WheelState()
        state.premium.credit(0.05, "seed", "2026-07-17")
        before = state.premium.balance_btc
        state.premium.credit(0.004, "sell_tail", "2026-07-17")
        state.premium.debit(0.003, "buy_tail", "2026-07-17")
        actions = [
            StrategyAction(
                date="2026-07-17",
                action_type=StrategyActionType.SELL_TAIL,
                symbol="OLD-TAIL",
                quantity_delta=-1.0,
                target_quantity=0.0,
                cashflow_btc=0.004,
            ),
            StrategyAction(
                date="2026-07-17",
                action_type=StrategyActionType.BUY_TAIL,
                symbol="NEW-TAIL",
                quantity_delta=1.0,
                target_quantity=1.0,
                cashflow_btc=-0.003,
            ),
        ]
        decisions = [
            SimpleNamespace(
                approved=False,
                intent=TradeIntent(
                    date="2026-07-17", symbol="OLD-TAIL", action=IntentAction.SELL_OPTION,
                    quantity_delta=-1.0, target_quantity=0.0,
                    metadata={"strategy_action_type": "sell_tail"},
                ),
            ),
            SimpleNamespace(
                approved=False,
                intent=TradeIntent(
                    date="2026-07-17", symbol="NEW-TAIL", action=IntentAction.BUY_OPTION,
                    quantity_delta=1.0, target_quantity=1.0,
                    metadata={"strategy_action_type": "buy_tail"},
                ),
            ),
        ]
        self.assertTrue(_tail_action_rejected(decisions))
        _rollback_rejected_opens(state, actions, decisions, "2026-07-17")
        self.assertAlmostEqual(state.premium.balance_btc, before)

    def test_rejected_sell_to_open_summary_matches_pool_and_ledger(self) -> None:
        """A9: 回滚后 premium_summary / pool / ledger 三者一致。"""
        date = pd.Timestamp("2026-07-10 09:00:00")
        quote = OptionQuote(
            "BTC-260717-110000-C", "BTC", "20260717", 110_000, "C",
            mark_price=0.02, mark_iv=0.50, delta=0.25, index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
        )
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        state = WheelState()  # 全币账户 → 卖备兑 Call
        cfg = WheelConfig(
            iv_rank_min=0.0,
            margin=MarginConfig(max_mm_pct_calm=1.0, new_risk_limit_calm=1.0),
        )
        state, pos, _, actions = run_wheel_day(
            state, date, snap, 100_000, 0.5, cfg, return_actions=True,
        )
        self.assertEqual(len(state.shorts), 1)
        credit = sum(
            float(a.cashflow_btc or 0.0)
            for a in actions
            if a.action_type == StrategyActionType.SELL_TO_OPEN_OPTION
        )
        self.assertGreater(credit, 0)

        ledger = Ledger(initial_equity_btc=0.0)
        result = _execute_strategy_target(
            st=state,
            pos=pos,
            actions=actions,
            snap=snap,
            spot=100_000,
            date=date,
            ds="2026-07-10",
            regime="normal",
            mm_btc=0.99,
            mm_pct=0.99,
            mm_limit=0.10,
            premium_cursor=0,
            ledger=ledger,
            exec_book=PositionBook(),
            risk=RiskManager(strict=True),
            paper=PaperBroker(),
        )

        self.assertTrue(any(not d.approved for d in result.decisions))
        self.assertEqual(state.shorts, [])
        self.assertAlmostEqual(state.premium.balance_btc, 0.0)
        self.assertAlmostEqual(result.premium_summary.balance_btc, state.premium.balance_btc)
        self.assertAlmostEqual(
            PremiumSummary.from_ledger(ledger).balance_btc,
            state.premium.balance_btc,
        )


if __name__ == "__main__":
    unittest.main()


# ---- r16-E3 reverse 借记（审计 #17 重组拆入）----


class PremiumReverseTest(unittest.TestCase):
    def test_reverse_credit_does_not_inflate_spent_or_overdraft(self) -> None:
        """E3：回滚 credit 不得抬高 total_spent / overdraft。"""
        pool = PremiumPool()
        pool.credit(0.10, "sell", "2026-07-10")
        pool.reverse_credit(0.10, "rollback", "2026-07-10")
        self.assertAlmostEqual(pool.balance_btc, 0.0)
        self.assertAlmostEqual(pool.total_earned_btc, 0.0)
        self.assertAlmostEqual(pool.total_spent_btc, 0.0)
        self.assertAlmostEqual(pool.overdraft_btc, 0.0)
