"""P0-5（交接文档 §6）：实盘状态必须以交易所确认事件为准。

Phase 3 验收：风险拒绝不推进 committed state；手续费净入权利金账本；
成交重放幂等（第三项为既有回归守卫）。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from execution.live_state import LiveExecutionState
from execution.paper import PaperBroker
from models.margin import MarginConfig
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from run_trade import _persist_live_state
from step3_substrat import _execute_strategy_target
from strategy.wheel import WheelConfig, WheelState, run_wheel_day


class LiveStateReconciliationTest(unittest.TestCase):
    def test_risk_rejection_leaves_strategy_state_untouched(self) -> None:
        date = pd.Timestamp("2026-07-10 09:00:00")
        quote = OptionQuote(
            "BTC-260717-90000-P",
            "BTC",
            "20260717",
            90_000,
            "P",
            mark_price=0.02,
            mark_iv=0.50,
            delta=-0.25,
            index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
        )
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        state = WheelState()
        cfg = WheelConfig(iv_rank_min=0.0, margin=MarginConfig(max_mm_pct_calm=1.0))
        state, pos, _, actions = run_wheel_day(
            state, date, snap, 100_000, 0.5, cfg, return_actions=True,
        )
        self.assertEqual(len(state.shorts), 1)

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
            ledger=Ledger(initial_equity_btc=0.0),
            exec_book=PositionBook(),
            risk=RiskManager(strict=True),
            paper=PaperBroker(),
        )

        self.assertTrue(any(not d.approved for d in result.decisions))
        # 风险检查拒绝目标 ⇒ committed strategy state 不得前进（state hash 不变）
        self.assertEqual(state.shorts, [])
        self.assertEqual(state.premium.balance_btc, 0.0)

    def test_exchange_fees_net_against_realized_premium(self) -> None:
        captured: list[LiveExecutionState] = []
        fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "f-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
            "fee": 0.0003,
        }

        with (
            patch.object(LiveExecutionState, "load", return_value=None),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["f-1"],
                fills=[fill],
                phase="cash",
                regime="normal",
            )

        # realized premium 必须扣除交易所实际收取的手续费
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 0.10 - 0.0003)

    def test_same_fill_replay_counts_once(self) -> None:
        fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "f-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
        }
        previous = LiveExecutionState(gross_option_cashflow_btc=0.10, fills=[dict(fill)])
        captured: list[LiveExecutionState] = []

        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-11",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["f-1"],
                fills=[dict(fill)],
                phase="cash",
                regime="normal",
            )

        self.assertEqual(len(captured[0].fills), 1)
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 0.10)


if __name__ == "__main__":
    unittest.main()
