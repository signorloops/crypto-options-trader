"""P0-5（交接文档 §6）：实盘状态必须以交易所确认事件为准。

Phase 3 / P0-5 MVP：风险拒绝不推进 committed state；手续费净入权利金账本；
成交重放幂等；committed strategy 单日决策；partial/plan 不 commit。
"""

from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from execution.live_state import LiveExecutionState
from execution.paper import PaperBroker
from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import MarginConfig
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from run_trade.executor import (
    _execute_live_target,
    _resolve_from_committed_strategy,
    _resolve_strategy_target,
)
from run_trade.live_state import _persist_live_state
from strategy.lots import SyntheticExposureLot
from strategy.tail_engine.manager import _execute_strategy_target
from strategy.wheel import ShortLeg, WheelConfig, WheelPhase, WheelState, run_wheel_day


def _put_quote(symbol: str = "BTC-260731-90000-P", *, mark: float = 0.02) -> OptionQuote:
    return OptionQuote(
        symbol,
        "BTC",
        "20260731",
        90_000,
        "P",
        mark_price=mark,
        mark_iv=0.50,
        delta=-0.25,
        index_price=100_000,
        timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
    )


def _open_lot() -> SyntheticExposureLot:
    return SyntheticExposureLot(
        lot_id="lot-abc",
        source_put_symbol="BTC-260717-90000-P",
        source_settlement_event_id="settle-1",
        option_contracts=1.0,
        option_contract_size_btc=1.0,
        synthetic_btc=1.0,
        perp_instrument="BTC-PERPETUAL",
        perp_contracts_opened=10_000.0,
        perp_reference_price=90_000.0,
        basis_strike_usd=90_000.0,
        opened_at=datetime(2026, 7, 17, 8, 0, tzinfo=UTC),
        remaining_synthetic_btc=1.0,
        matched_short_call_btc=0.0,
        status="open",
    )


class LiveStateReconciliationTest(unittest.TestCase):
    def test_risk_rejection_leaves_strategy_state_untouched(self) -> None:
        date = pd.Timestamp("2026-07-10 09:00:00")
        quote = _put_quote()
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        state = WheelState()
        cfg = WheelConfig(
            iv_rank_min=0.0,
            margin=MarginConfig(max_mm_pct_calm=1.0, new_risk_limit_calm=1.0),
        )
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

    def test_restart_preserves_open_lot_via_committed_strategy(self) -> None:
        """有 committed strategy 时单日决策，lot 不被空状态重放清掉。"""
        st = WheelState(
            phase=WheelPhase.LONG_PERP,
            perp_contracts=10_000.0,
            basis_strike=90_000.0,
            lots=[_open_lot()],
        )
        blob = strategy_to_dict(st, {})
        live = LiveExecutionState(
            decision_date="2026-07-09",
            status="confirmed",
            actual_positions={PERP_COL: 10_000.0},
            strategy=blob,
            phase="long_perp",
        )
        quote = OptionQuote(
            "BTC-260724-110000-C",
            "BTC",
            "20260724",
            110_000,
            "C",
            mark_price=0.01,
            delta=0.20,
            index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
        )
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        day = pd.Timestamp("2026-07-10")
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([day]))
        factor = pd.DataFrame(
            {"iv_rank": [0.5], "atm_iv": [0.5], "regime": ["normal"]},
            index=uc.index,
        )
        cache = {"snapshots": [snap], "underlying_close": uc}

        with (
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
            patch("run_trade.executor.run_step3") as mock_step3,
        ):
            target, phase, regime, proposed = _resolve_from_committed_strategy(
                {"wheel": {"decision_hour_utc": 9}, "risk": {"strict": False}, "tail": {"enabled": False}},
                live_state=live,
                decision_date="2026-07-10",
            )

        mock_step3.assert_not_called()
        proposed_st, _ = strategy_from_dict(proposed)
        self.assertEqual(len(proposed_st.lots), 1)
        self.assertEqual(proposed_st.lots[0].lot_id, "lot-abc")
        self.assertAlmostEqual(proposed_st.lots[0].remaining_synthetic_btc, 1.0)
        self.assertIsInstance(target, dict)
        self.assertTrue(phase)
        self.assertEqual(regime, "normal")

    def test_partial_fill_commits_actual_contracts(self) -> None:
        quote = _put_quote(mark=0.05)
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.05, "weekly", "P", 1.0)],
        )
        proposed = strategy_to_dict(st, {})
        fills = [{
            "instrument": quote.raw_symbol,
            "action": "sell",
            "order_id": "partial-1",
            "filled_amount": 0.4,
            "average_price": 0.11,
            "fee": 0.0,
        }]
        actual = {quote.raw_symbol: -0.4}
        committed_st, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            actual,
            fills,
            decision_date="2026-07-10",
            previous_strategy=None,
        )
        self.assertEqual(len(committed_st.shorts), 1)
        self.assertAlmostEqual(committed_st.shorts[0].contracts, 0.4)
        self.assertAlmostEqual(committed_st.shorts[0].entry_mark, 0.11)

    def test_fill_price_not_mark_enters_premium_pool(self) -> None:
        quote = _put_quote(mark=0.50)  # mark 远高于成交价
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.50, "weekly", "P", 1.0)],
        )
        # propose 阶段可能已用 mark credit；commit 必须以 previous+fills 为准
        st.premium.credit(0.50, "mark ghost", "2026-07-10")
        proposed = strategy_to_dict(st, {})
        fills = [{
            "instrument": quote.raw_symbol,
            "action": "sell",
            "order_id": "px-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
            "fee": 0.0003,
        }]
        committed_st, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            {quote.raw_symbol: -1.0},
            fills,
            decision_date="2026-07-10",
            previous_strategy=None,
            expected_cashflow=0.10 - 0.0003,
        )
        self.assertAlmostEqual(committed_st.premium.balance_btc, 0.10 - 0.0003)
        self.assertAlmostEqual(committed_st.shorts[0].entry_mark, 0.10)

    def test_plan_does_not_commit_strategy(self) -> None:
        old_blob = strategy_to_dict(
            WheelState(phase=WheelPhase.CASH, lots=[_open_lot()]),
            {},
        )
        previous = LiveExecutionState(
            decision_date="2026-07-09",
            strategy=old_blob,
            strategy_committed_at="2026-07-09T00:00:00+00:00",
        )
        captured: list[LiveExecutionState] = []
        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={"BTC-260731-90000-P": -1.0},
                actual={},
                order_ids=[],
                phase="short_put",
                regime="normal",
                strategy={"phase": "should_not_write"},
                commit_strategy=False,
            )
        self.assertEqual(captured[0].strategy, old_blob)
        self.assertEqual(captured[0].strategy_committed_at, "2026-07-09T00:00:00+00:00")

    def test_failed_execution_does_not_commit_strategy(self) -> None:
        old_blob = strategy_to_dict(WheelState(lots=[_open_lot()]), {})
        previous = LiveExecutionState(
            decision_date="2026-07-09",
            strategy=copy.deepcopy(old_blob),
            strategy_committed_at="old",
            fills=[],
        )
        captured: list[LiveExecutionState] = []

        class FakePerp:
            pass

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": [], "confirmed_orders": [], "executed": False},
                )()

        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(copy.deepcopy(state))),
            patch("run_trade.executor._actual_positions", return_value={}),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-60000-P": 1.0},
                perp_plan=None,
                target={"BTC-260731-60000-P": 1.0},
                actual={},
                decision_date="2026-07-10",
                phase="cash",
                regime="normal",
                proposed_strategy={
                    "phase": "new_should_not_commit",
                    "shorts": [],
                    "lots": [],
                    "wings": {},
                    "premium": {},
                    "perp_contracts": 0,
                    "basis_strike": 0,
                },
            )

        self.assertEqual(result, 1)
        self.assertEqual(captured[0].status, "partial")
        self.assertEqual(captured[0].strategy["lots"][0]["lot_id"], "lot-abc")
        self.assertEqual(captured[0].strategy_committed_at, "old")

    def test_resolve_without_strategy_warns_and_mark_replays(self) -> None:
        positions = pd.DataFrame(
            {"BTC-260731-90000-P": [-1.0]},
            index=pd.DatetimeIndex([pd.Timestamp("2026-07-10")]),
        )
        journal = [{"phase": "short_put", "regime": "volatile"}]
        final_st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(_put_quote(), 0.02, "weekly", "P", 1.0)],
        )
        with (
            patch.object(LiveExecutionState, "load", return_value=None),
            patch("run_trade.executor.run_step2"),
            patch(
                "run_trade.executor.run_step3",
                return_value=(positions, journal, final_st, {}),
            ) as mock_step3,
        ):
            target, phase, regime, proposed = _resolve_strategy_target(
                {"execution": {"one_decision_per_day": True}},
                execute=False,
                actual=None,
                decision_date="2026-07-10",
            )
        mock_step3.assert_called_once()
        self.assertEqual(phase, "short_put")
        self.assertEqual(regime, "volatile")
        self.assertAlmostEqual(target["BTC-260731-90000-P"], -1.0)
        self.assertIsNotNone(proposed)
        self.assertEqual(proposed["phase"], "short_put")


if __name__ == "__main__":
    unittest.main()
