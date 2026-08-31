"""tail 引擎：拒单外科回滚与滚动判断。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_audit_r18…（R18-1 异侧保留）
"""

import unittest
from dataclasses import dataclass

import pandas as pd

from models.symbols import OptionQuote
from strategy.intents import IntentAction, TradeIntent
from strategy.tail_engine.manager import _atomic_tail_decisions


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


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


# ---- r16-E1 side-scope 原子性（审计 #17 重组拆入）----


class AtomicTailSideScopedTest(unittest.TestCase):
    def test_rejected_call_roll_does_not_block_forced_put_wing(self) -> None:
        """E1：Call 侧 sell_tail 拒单不得错杀未配对的强制 P-wing buy_tail。"""

        @dataclass
        class Dec:
            intent: TradeIntent
            approved: bool
            reason: str = ""

        decisions = [
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260724-140000-C", IntentAction.SELL_OPTION,
                    -1.0, 0.0,
                    metadata={"strategy_action_type": "sell_tail", "side": "C"},
                ),
                approved=False,
            ),
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260918-70000-P", IntentAction.BUY_OPTION,
                    1.0, 1.0,
                    metadata={"strategy_action_type": "buy_tail", "side": "P", "forced": True},
                ),
                approved=True,
            ),
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260918-150000-C", IntentAction.BUY_OPTION,
                    1.0, 1.0,
                    metadata={"strategy_action_type": "buy_tail", "side": "C"},
                ),
                approved=True,
            ),
        ]
        out = _atomic_tail_decisions(decisions)
        put_buy = next(d for d in out if d.intent.metadata.get("side") == "P")
        call_buy = next(
            d for d in out
            if d.intent.metadata.get("side") == "C"
            and d.intent.metadata.get("strategy_action_type") == "buy_tail"
        )
        self.assertTrue(put_buy.approved, msg="强制 P-wing 不应被 Call 滚仓拒单牵连")
        self.assertFalse(call_buy.approved)
        self.assertEqual(call_buy.reason, "rejected_tail_roll_not_atomic")
