"""第十八轮（§0.16）回归：R18-2 reverse_debit 记号、R18-1 wings 精细回滚。"""
import unittest
from dataclasses import dataclass

import pandas as pd

from accounting.ledger import Ledger
from accounting.premium import (
    PremiumSummary,
    premium_events_from_pool_entries,
    sync_pool_from_summary,
)
from models.symbols import OptionQuote
from strategy.intents import IntentAction, TradeIntent
from strategy.premium_pool import PremiumPool


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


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
        self.assertAlmostEqual(pool.balance_btc, 0.10)  # 修前被覆写为 -0.02


@dataclass
class _Dec:
    intent: TradeIntent
    approved: bool
    reason: str = ""


class WingsSurgicalRollbackTest(unittest.TestCase):
    def test_approved_buy_tail_on_other_side_survives(self):
        """R18-1：X 侧滚仓被拒 → 仅回滚 X；异侧 Y 已批准 buy_tail 保留。"""
        from strategy.tail_engine.lifecycle import _rollback_wings_for_rejected_tail

        old_p = _q("BTC-260918-80000-P", "20260918", 80000, "P")
        new_c = _q("BTC-260918-120000-C", "20260918", 120000, "C")
        decisions = [
            _Dec(TradeIntent("d", "BTC-260724-80000-P", IntentAction.SELL_OPTION, -1, 0,
                             metadata={"strategy_action_type": "sell_tail", "side": "P"}), False),
            _Dec(TradeIntent("d", "BTC-260918-70000-P", IntentAction.BUY_OPTION, 1, 1,
                             metadata={"strategy_action_type": "buy_tail", "side": "P"}), False),
            _Dec(TradeIntent("d", "BTC-260918-120000-C", IntentAction.BUY_OPTION, 1, 1,
                             metadata={"strategy_action_type": "buy_tail", "side": "C"}), True),
        ]
        out = _rollback_wings_for_rejected_tail(
            wings_post={"C": (new_c, 1.0)},        # manage 中 sell_tail 已删 P
            wings_snapshot={"P": (old_p, 1.0)},    # manage 前持有旧 P
            decisions=decisions,
            date=pd.Timestamp("2026-07-10"),
        )
        self.assertIn("C", out)                     # R18-1 核心：异侧已批准 buy_tail 保留
        self.assertIs(out["C"][0], new_c)
        self.assertIn("P", out)                     # 被拒 sell_tail 侧恢复旧 wing
        self.assertIs(out["P"][0], old_p)


if __name__ == "__main__":
    unittest.main()
