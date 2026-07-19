"""§19 残留缺陷回归：A1 / A2 / A3 / A9 / A5（正确行为断言）。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary
from deribit.executor import OptionsRebalancer
from execution.paper import PaperBroker
from models.margin import MarginConfig
from models.perp import InversePerpSpec, contracts_for_btc_exposure
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from step3_substrat import (
    _execute_strategy_target,
    _force_reduce_margin,
    _rollback_rejected_opens,
    _tail_action_rejected,
)
from strategy.actions import StrategyAction, StrategyActionType
from strategy.intents import IntentAction, TradeIntent
from strategy.lots import (
    allocate_call_cover,
    call_cover_capacity_btc,
    open_synthetic_lot,
)
from strategy.wheel import (
    ShortLeg,
    WheelConfig,
    WheelPhase,
    WheelState,
    run_wheel_day,
)

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
TAIL = "BTC-25SEP26-60000-P"
SHORT = "BTC-24JUL26-90000-P"


class AuditResidualA1Test(unittest.TestCase):
    def test_itm_call_on_rally_closes_all_lots_when_perp_flat(self) -> None:
        """A1: Put@90k → Call ITM@130k 全平 perp 后不得残留幽灵 lot / cover。"""
        spot_open = 90_000.0
        put = OptionQuote(
            "BTC-260102-100000-P", "BTC", "20260102", 100_000, "P",
            mark_price=0.12, delta=-0.8, index_price=spot_open,
            timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
        )
        state = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(put, 0.12, "weekly", "P", 1.0)],
        )
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig(), perp_spec=SPEC)
        empty = OptionChainSnapshot(
            "Synthetic", "BTC", datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc), [],
        )
        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), empty, spot_open, 0.0, cfg,
            return_actions=True,
        )
        self.assertGreater(state.perp_contracts, 0)
        self.assertTrue(any(lot.status != "closed" for lot in state.lots))

        # 分配备兑 Call，再在更高 spot 结算 ITM
        allocate_call_cover(state.lots, 1.0)
        call = OptionQuote(
            "BTC-260109-100000-C", "BTC", "20260109", 100_000, "C",
            mark_price=0.20, delta=0.9, index_price=130_000,
            timestamp=datetime(2026, 1, 8, 9, 0, tzinfo=timezone.utc),
        )
        state.shorts = [ShortLeg(call, 0.02, "weekly", "C", 1.0)]
        state.phase = WheelPhase.SHORT_CALL
        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-09 09:00:00"), empty, 130_000.0, 0.0, cfg,
            return_actions=True,
        )

        self.assertAlmostEqual(state.perp_contracts, 0.0)
        self.assertTrue(all(lot.status == "closed" for lot in state.lots))
        cap = call_cover_capacity_btc(state.lots, state.shorts, state.perp_contracts, 130_000.0, SPEC)
        self.assertAlmostEqual(cap, 0.0)


class AuditResidualA2Test(unittest.TestCase):
    def test_force_reduce_releases_call_cover_allocation(self) -> None:
        """A2: 强平备兑 Call 必须释放 lot.matched，恢复 cover 容量。"""
        spot = 100_000.0
        now = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        call = OptionQuote(
            "BTC-260109-105000-C", "BTC", "20260109", 105_000, "C",
            mark_price=0.05, delta=0.3, index_price=spot, timestamp=now,
        )
        lot = open_synthetic_lot(
            source_put_symbol="BTC-PUT",
            settlement_event_id="e1",
            option_contracts=1.0,
            perp_instrument=SPEC.symbol,
            perp_contracts=contracts_for_btc_exposure(spot, 1.0, SPEC),
            perp_reference_price=spot,
            basis_strike_usd=90_000,
        )
        allocate_call_cover([lot], 1.0)
        state = WheelState(
            phase=WheelPhase.SHORT_CALL,
            shorts=[ShortLeg(call, 0.05, "weekly", "C", 1.0)],
            perp_contracts=lot.perp_contracts_opened,
            lots=[lot],
        )
        snap = OptionChainSnapshot("test", "BTC", now, [call])
        cfg = WheelConfig(
            margin=MarginConfig(
                equity_btc=1.0,
                new_risk_limit_calm=0.01,
                emergency_reduce_limit=0.01,
            ),
            perp_spec=SPEC,
        )

        self.assertAlmostEqual(lot.matched_short_call_btc, 1.0)
        _force_reduce_margin(
            state, snap, spot, pd.Timestamp("2026-01-02"), "2026-01-02",
            None, 0.0, cfg, "normal",
        )
        self.assertEqual(state.shorts, [])
        self.assertAlmostEqual(lot.matched_short_call_btc, 0.0)
        cap = call_cover_capacity_btc(state.lots, state.shorts, state.perp_contracts, spot, SPEC)
        self.assertGreater(cap, 0.5)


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
            "BTC-260717-90000-P", "BTC", "20260717", 90_000, "P",
            mark_price=0.02, mark_iv=0.50, delta=-0.25, index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
        )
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


class AuditResidualA5Test(unittest.TestCase):
    def test_missing_filled_amount_blocks_phase_b_dependents(self) -> None:
        """A5: Phase B 成交回报缺 filled_amount → 屏障失败，阻断 short。"""
        attempted: list[str] = []

        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                if method in (
                    "private/get_open_orders_by_currency",
                    "private/get_open_orders_by_instrument",
                ):
                    return []
                if method in ("private/buy", "private/sell"):
                    attempted.append(method)
                    if method == "private/buy":
                        return {
                            "order": {
                                "order_id": "h-1",
                                "order_state": "filled",
                                "average_price": 0.05,
                            },
                        }
                    return {
                        "order": {
                            "order_id": "s-1",
                            "order_state": "filled",
                            "filled_amount": params["amount"],
                            "average_price": 0.05,
                        },
                    }
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {
                    "best_bid_price": 0.049,
                    "best_ask_price": 0.051,
                    "mark_price": 0.05,
                }

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.fills_timeout_seconds = 0.0
        rebalancer.fills_poll_interval_seconds = 0.0
        rebalancer.order_label_prefix = "test"

        with patch(
            "deribit.executor.wait_for_order_fill",
            side_effect=lambda rest, result, **kw: (result or {}).get("order") or {},
        ):
            result = rebalancer.execute_rebalance({TAIL: 1.0, SHORT: -1.0})

        self.assertFalse(result.executed)
        self.assertNotIn("private/sell", attempted)
        self.assertTrue(
            any("mandatory hedge" in msg or "部分成交" in msg for msg in result.messages),
        )


if __name__ == "__main__":
    unittest.main()
