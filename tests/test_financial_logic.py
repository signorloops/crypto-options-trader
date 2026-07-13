from __future__ import annotations

import copy
import hashlib
import hmac
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary, premium_events_from_pool_entries
from backtest.engine import BacktestEngine
from common import load_config, validate_config
from deribit.executor import OptionsRebalancer
from deribit.option_chain import _normalize_iv, parse_deribit_instrument
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import (
    portfolio_mm_btc,
    positions_to_deribit,
    simulate_portfolio_mm,
)
from deribit.rest import DeribitRest
from execution.live_state import LiveExecutionState, positions_match
from execution.lock import live_execution_lock
from execution.orders import wait_for_order_fill
from execution.paper import PaperBroker
from models.instruments import PERP_COL
from models.margin import MarginConfig, size_short_leg
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from run_trade import _execute_live_target, _persist_live_state, _prepare_live_context
from step1_data import generate_synthetic_option_chain
from step3_substrat import simulate_wheel_with_tail
from step4_backtest import build_mark_matrix, run_wheel_backtest, wheel_backtest
from strategy.actions import StrategyAction, StrategyActionType
from strategy.calendar import pick_sell_leg
from strategy.intents import intents_from_target_positions
from strategy.wheel import (
    ShortLeg,
    WheelConfig,
    WheelPhase,
    WheelState,
    _sell_candidates,
    portfolio_margin_btc,
    run_wheel_day,
)

ZERO_COST_CFG = {
    "account": {"equity_btc": 1.0},
    "perp": {"contract_size_usd": 10.0, "settle_ccy": "BTC"},
    "deribit": {"perp_symbol": "BTC-PERPETUAL"},
    "backtest": {
        "option_fee_btc_per_contract": 0.0,
        "option_slippage_pct": 0.0,
        "perp_funding_rate_daily": 0.0,
    },
}


class FinancialLogicTest(unittest.TestCase):
    def test_synthetic_contract_keeps_theoretical_mark_when_not_listed(self) -> None:
        underlying, snapshots = generate_synthetic_option_chain(trading_days=12, seed=7)
        spot0 = float(underlying.iloc[0, 0])
        quote = min(
            [q for q in snapshots[0].quotes if q.option_type == "P" and q.dte == 7],
            key=lambda q: abs(q.strike - spot0),
        )

        marks = build_mark_matrix(snapshots, [quote.raw_symbol], underlying.iloc[:, 0])

        self.assertGreater(marks.iloc[1, 0], 0.0)
        self.assertNotEqual(marks.iloc[1, 0], quote.mark_price)

    def test_expiry_mark_is_cash_settlement_then_zero(self) -> None:
        snapshots = [
            OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 1, tzinfo=timezone.utc), []),
            OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 2, tzinfo=timezone.utc), []),
        ]
        spot = pd.Series([90_000.0, 88_000.0], index=pd.to_datetime(["2026-01-01", "2026-01-02"]))

        marks = build_mark_matrix(snapshots, ["BTC-260101-100000-P"], spot)

        self.assertAlmostEqual(marks.iloc[0, 0], (100_000 - 90_000) / 90_000)
        self.assertEqual(marks.iloc[1, 0], 0.0)

    def test_strategy_return_uses_account_equity(self) -> None:
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        positions = pd.DataFrame({"OPT": [-1.0, -1.0]}, index=index)
        marks = pd.DataFrame({"OPT": [0.10, 0.08]}, index=index)
        spot = pd.Series([100_000.0, 100_000.0], index=index)

        pnl = wheel_backtest(positions, marks, spot, ZERO_COST_CFG)

        self.assertAlmostEqual(pnl.loc[index[1], "daily_pnl"], 0.02)
        self.assertAlmostEqual(pnl.loc[index[1], "strategy_return"], 0.02)
        self.assertAlmostEqual(pnl.loc[index[1], "equity_btc"], 1.02)

    def test_backtest_ledger_records_option_trade_and_mtm(self) -> None:
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        positions = pd.DataFrame({"OPT": [-1.0, -1.0]}, index=index)
        marks = pd.DataFrame({"OPT": [0.10, 0.08]}, index=index)
        spot = pd.Series([100_000.0, 100_000.0], index=index)

        result = run_wheel_backtest(positions, marks, spot, ZERO_COST_CFG)
        events = result.events

        option_trade = events[events["event_type"] == "option_trade"].iloc[0]
        option_mtm = events[events["event_type"] == "option_mtm"].iloc[0]
        self.assertAlmostEqual(option_trade["cashflow_btc"], 0.10)
        self.assertAlmostEqual(option_trade["position_after"], -1.0)
        self.assertAlmostEqual(option_mtm["pnl_btc"], 0.02)
        self.assertAlmostEqual(result.ledger.cash_btc, 1.10)
        self.assertAlmostEqual(result.pnl.iloc[-1]["equity_btc"], 1.02)

    def test_backtest_ledger_records_inverse_perp_mtm(self) -> None:
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        positions = pd.DataFrame({PERP_COL: [10_000.0, 10_000.0]}, index=index)
        marks = pd.DataFrame(index=index)
        spot = pd.Series([100_000.0, 90_000.0], index=index)

        result = run_wheel_backtest(positions, marks, spot, ZERO_COST_CFG)
        events = result.events
        perp_mtm = events[events["event_type"] == "perp_mtm"].iloc[0]

        self.assertAlmostEqual(perp_mtm["pnl_btc"], -0.11111111111111108)
        self.assertAlmostEqual(perp_mtm["cashflow_btc"], -0.11111111111111108)
        self.assertAlmostEqual(result.pnl.iloc[-1]["equity_btc"], 0.8888888888888888)

    def test_premium_summary_is_derived_from_ledger_events(self) -> None:
        ledger = Ledger(initial_equity_btc=0.0)
        entries = [
            {"date": "2026-01-01", "type": "credit", "amount": 0.10, "reason": "sell put"},
            {"date": "2026-01-02", "type": "debit", "amount": 0.04, "reason": "buy tail"},
        ]
        for event in premium_events_from_pool_entries(entries):
            ledger.record(event)

        summary = PremiumSummary.from_ledger(ledger)

        self.assertAlmostEqual(summary.balance_btc, 0.06)
        self.assertAlmostEqual(summary.total_earned_btc, 0.10)
        self.assertAlmostEqual(summary.total_spent_btc, 0.04)

    def test_backtest_applies_option_costs_and_perp_funding(self) -> None:
        cfg = {
            **ZERO_COST_CFG,
            "backtest": {
                "option_fee_btc_per_contract": 0.0003,
                "option_slippage_pct": 0.02,
                "perp_funding_rate_daily": 0.001,
            },
        }
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        positions = pd.DataFrame({
            "OPT": [-1.0, -1.0],
            PERP_COL: [10_000.0, 10_000.0],
        }, index=index)
        marks = pd.DataFrame({"OPT": [0.10, 0.10]}, index=index)
        spot = pd.Series([100_000.0, 100_000.0], index=index)

        result = run_wheel_backtest(positions, marks, spot, cfg)
        events = result.events
        option_trade = events[events["event_type"] == "option_trade"].iloc[0]
        perp_funding = events[events["event_type"] == "perp_funding"].iloc[0]

        self.assertAlmostEqual(option_trade["price_btc"], 0.098)
        self.assertAlmostEqual(option_trade["cashflow_btc"], 0.0977)
        self.assertAlmostEqual(perp_funding["cashflow_btc"], -0.001)

    def test_deribit_option_parser_keeps_underlying_clean(self) -> None:
        meta = parse_deribit_instrument({
            "is_active": True,
            "kind": "option",
            "instrument_name": "BTC-28JUN26-100000-C",
            "expiration_timestamp": 1782604800000,
            "strike": 100000,
            "quote_currency": "BTC",
        })

        self.assertIsNotNone(meta)
        self.assertEqual(meta.underlying, "BTC")
        self.assertEqual(meta.option_type, "C")

    def test_options_rebalancer_fails_closed_when_account_query_fails(self) -> None:
        class FailingRest:
            def private_get(self, method, params):
                raise RuntimeError("boom")

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.dry_run = False
        rebalancer.rest = FailingRest()
        rebalancer.currency = "BTC"

        with self.assertRaisesRegex(RuntimeError, "boom"):
            rebalancer.execute_rebalance({"BTC-260101-100000-P": -1.0})

    def test_options_rebalancer_splits_reversal_close_before_open(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1, "balance": 1, "available_funds": 1, "maintenance_margin": 0, "initial_margin": 0}
                if method == "private/get_positions":
                    return [{"instrument_name": "BTC-260101-100000-P", "size": -2.0}]
                raise RuntimeError(method)

            def public_get(self, method, params):
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = True
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.0

        result = rebalancer.plan_rebalance({"BTC-260101-100000-P": 1.0})

        self.assertEqual(len(result.orders), 2)
        self.assertEqual(result.orders[0].action, "buy")
        self.assertEqual(result.orders[0].amount, 2.0)
        self.assertIn("平旧仓", result.orders[0].reason)
        self.assertEqual(result.orders[1].action, "buy")
        self.assertEqual(result.orders[1].amount, 1.0)
        self.assertIn("开新仓", result.orders[1].reason)

    def test_perp_executor_submits_limit_order_from_plan(self) -> None:
        class FakeRest:
            def __init__(self):
                self.calls = []

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {
                        "contract_size": 10,
                        "settlement_currency": "BTC",
                        "tick_size": 0.5,
                    }
                return {"best_bid_price": 99_900, "best_ask_price": 100_100, "mark_price": 100_000}

            def private_get(self, method, params):
                self.calls.append((method, params))
                if method == "private/get_open_orders_by_instrument":
                    return []
                if method == "private/get_position":
                    return {"size": 50}
                return {"order": {"order_id": "abc", "order_state": "filled"}}

        rest = FakeRest()
        executor = PerpExecutor(rest)
        plan = executor.plan_contracts(100_000, 5.0, current_contracts=0.0)

        result = executor.execute_plan(plan, dry_run=False, order_type="limit", limit_offset_pct=0.01)

        self.assertEqual(result["order"]["order_id"], "abc")
        buy_call = next(call for call in rest.calls if call[0] == "private/buy")
        self.assertEqual(buy_call[1]["instrument_name"], "BTC-PERPETUAL")
        self.assertEqual(buy_call[1]["contracts"], 5.0)
        self.assertNotIn("amount", buy_call[1])
        self.assertAlmostEqual(buy_call[1]["price"], 101101.0)
        self.assertAlmostEqual(result["confirmed_contracts"], 5.0)

    def test_intent_risk_and_paper_fill_pipeline(self) -> None:
        option_symbol = "BTC-260101-100000-P"
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={},
            target_positions={option_symbol: -1.0, PERP_COL: 10.0},
            price_map={option_symbol: 0.05, PERP_COL: 0.0},
            reason_by_symbol={option_symbol: "卖周期权 P"},
            metadata_by_symbol={option_symbol: {"strategy_action_type": "sell_to_open_option"}},
        )
        decisions = RiskManager(strict=False).approve(intents, mm_pct=0.2, mm_limit_pct=0.1)
        ledger = Ledger(initial_equity_btc=0.0)
        book = PositionBook()
        for intent in intents:
            ledger.record(intent.to_event())
        for decision in decisions:
            ledger.record(decision.to_event())
        fills = PaperBroker().execute(decisions, book=book, ledger=ledger)

        self.assertEqual(len(fills), 2)
        self.assertAlmostEqual(book.get(option_symbol), -1.0)
        self.assertAlmostEqual(book.get(PERP_COL), 10.0)
        events = ledger.to_frame()
        self.assertEqual((events["event_type"] == "trade_intent").sum(), 2)
        self.assertEqual((events["event_type"] == "risk_decision").sum(), 2)
        self.assertEqual((events["event_type"] == "paper_fill").sum(), 2)
        fill = events[(events["event_type"] == "paper_fill") & (events["instrument"] == option_symbol)].iloc[0]
        self.assertEqual(fill["reason"], "卖周期权 P")
        self.assertEqual(json.loads(fill["metadata"])["strategy_action_type"], "sell_to_open_option")
        self.assertAlmostEqual(fill["cashflow_btc"], 0.05)

    def test_paper_fill_audit_mode_preserves_economics_without_cash_accounting(self) -> None:
        option_symbol = "BTC-260101-100000-P"
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={},
            target_positions={option_symbol: -1.0},
            price_map={option_symbol: 0.05},
        )
        decisions = RiskManager(strict=False).approve(intents)
        ledger = Ledger(initial_equity_btc=0.0)
        book = PositionBook()

        PaperBroker().execute(decisions, book=book, ledger=ledger, cash_accounting=False)
        fill = ledger.to_frame().iloc[0]
        metadata = json.loads(fill["metadata"])

        self.assertAlmostEqual(book.get(option_symbol), -1.0)
        self.assertAlmostEqual(ledger.cash_btc, 0.0)
        self.assertAlmostEqual(fill["cashflow_btc"], 0.0)
        self.assertFalse(metadata["cash_accounting"])
        self.assertAlmostEqual(metadata["economic_cashflow_btc"], 0.05)

    def test_strategy_action_event_does_not_change_ledger_cash(self) -> None:
        ledger = Ledger(initial_equity_btc=0.0)
        action = StrategyAction(
            date="2026-01-01",
            action_type=StrategyActionType.SELL_TO_OPEN_OPTION,
            symbol="BTC-260101-100000-P",
            quantity_delta=-1.0,
            target_quantity=-1.0,
            price_btc=0.05,
            cashflow_btc=0.05,
            reason="sell put",
        )

        ledger.record(action.to_event())
        event = ledger.to_frame().iloc[0]

        self.assertAlmostEqual(ledger.cash_btc, 0.0)
        self.assertAlmostEqual(event["cashflow_btc"], 0.0)
        self.assertAlmostEqual(json.loads(event["metadata"])["strategy_cashflow_btc"], 0.05)

    def test_strict_risk_rejects_opening_when_mm_over_limit(self) -> None:
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={},
            target_positions={"BTC-260101-100000-P": -1.0},
            price_map={"BTC-260101-100000-P": 0.05},
        )
        decisions = RiskManager(strict=True).approve(intents, mm_pct=0.2, mm_limit_pct=0.1)

        self.assertFalse(decisions[0].approved)
        self.assertEqual(decisions[0].reason, "rejected_mm_limit")

    def test_strict_risk_allows_long_option_hedge_when_mm_over_limit(self) -> None:
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={},
            target_positions={"BTC-260101-80000-P": 1.0},
            price_map={"BTC-260101-80000-P": 0.02},
        )
        decisions = RiskManager(strict=True).approve(intents, mm_pct=0.2, mm_limit_pct=0.1)

        self.assertTrue(decisions[0].approved)

    def test_strict_risk_allows_strategy_perp_lifecycle_when_mm_over_limit(self) -> None:
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={},
            target_positions={PERP_COL: 10_000.0},
            price_map={PERP_COL: 0.0},
            metadata_by_symbol={PERP_COL: {"strategy_action_type": "perp_rebalance"}},
        )
        decisions = RiskManager(strict=True).approve(intents, mm_pct=0.2, mm_limit_pct=0.1)

        self.assertTrue(decisions[0].approved)

    def test_portfolio_margin_fallback_imports_estimator(self) -> None:
        self.assertEqual(portfolio_mm_btc([], {}, spot=100_000), (0.0, "span_lite"))

    def test_wheel_put_takeover_happens_only_at_expiry(self) -> None:
        quote = OptionQuote(
            "BTC-260102-100000-P",
            "BTC",
            "20260102",
            100_000,
            "P",
            mark_price=0.12,
            delta=-0.8,
            index_price=90_000,
            timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        state = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.12, "weekly", "P", 1.0)],
        )
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig())

        snap1 = OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 1, tzinfo=timezone.utc), [quote])
        state, positions, _ = run_wheel_day(state, pd.Timestamp("2026-01-01"), snap1, 90_000, 0.0, cfg)
        self.assertEqual(state.perp_contracts, 0.0)
        self.assertEqual(positions[quote.raw_symbol], -1.0)

        snap2 = OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 2, tzinfo=timezone.utc), [])
        state, positions, logs, actions = run_wheel_day(
            state, pd.Timestamp("2026-01-02"), snap2, 90_000, 0.0, cfg,
            return_actions=True,
        )
        self.assertGreater(state.perp_contracts, 0.0)
        self.assertIn(PERP_COL, positions)
        self.assertIn("到期 ITM", logs[0])
        action_types = [action.action_type for action in actions]
        self.assertIn(StrategyActionType.OPTION_SETTLEMENT, action_types)
        self.assertIn(StrategyActionType.PERP_REBALANCE, action_types)

    def test_deribit_rest_signs_the_exact_get_uri(self) -> None:
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"result": {"ok": True}}

        class FakeSession:
            def __init__(self):
                self.url = ""
                self.headers = {}

            def get(self, url, *, headers, timeout):
                self.url = url
                self.headers = headers
                return FakeResponse()

        rest = DeribitRest(api_key="client", api_secret="secret")
        session = FakeSession()
        rest._session = session
        uri = "/api/v2/private/get_account_summary?currency=BTC&extended=true"
        with (
            patch("deribit.rest.time.time", return_value=1),
            patch("deribit.rest.uuid.uuid4", return_value="nonce"),
        ):
            result = rest.private_get(
                "private/get_account_summary",
                {"extended": True, "currency": "BTC"},
            )

        expected = hmac.new(
            b"secret",
            f"1000\nnonce\nGET\n{uri}\n\n".encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(result, {"ok": True})
        self.assertTrue(session.url.endswith(uri))
        self.assertIn(f"sig={expected}", session.headers["Authorization"])

    def test_simulate_portfolio_uses_target_contract_and_projected_margin(self) -> None:
        class FakeRest:
            def __init__(self):
                self.params = None

            def private_get(self, method, params):
                self.params = params
                return {
                    "maintenance_margin": 0.03,
                    "projected_maintenance_margin": 0.12,
                }

        rest = FakeRest()
        spec = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
        positions = {PERP_COL: 1_000.0, "BTC-260731-90000-P": -1.0}

        converted = positions_to_deribit(positions, spec=spec)
        mm = simulate_portfolio_mm(rest, "BTC", positions, spec=spec)

        self.assertEqual(converted["BTC-PERPETUAL"], 10_000.0)
        self.assertEqual(mm, 0.12)
        self.assertEqual(rest.params["simulated_positions"], converted)

    def test_options_rebalancer_does_not_treat_open_order_as_filled(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/sell":
                    return {"order": {"order_id": "open-1", "order_state": "open"}}
                if method == "private/cancel":
                    return {"order_id": "open-1"}
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.fill_timeout_seconds = 0.0
        rebalancer.fill_poll_interval_seconds = 0.0
        rebalancer.order_label_prefix = "test"

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertFalse(result.executed)
        self.assertTrue(any("未成交" in message for message in result.messages))

    def test_options_rebalancer_blocks_pending_order_even_when_target_matches(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return [{"order_id": "pending-1", "instrument_name": "BTC-260731-90000-P"}]
                raise RuntimeError(method)

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.rebalance_threshold = 0.1

        result = rebalancer.execute_rebalance({})

        self.assertFalse(result.executed)
        self.assertTrue(any("pending-1" in message for message in result.messages))

    def test_options_rebalancer_records_fill_and_reconciles_final_position(self) -> None:
        class FakeRest:
            def __init__(self):
                self.sold = False

            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return (
                        [{"instrument_name": "BTC-260731-90000-P", "size": -1.0}]
                        if self.sold else []
                    )
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/sell":
                    self.sold = True
                    return {"order": {
                        "order_id": "filled-1",
                        "order_state": "filled",
                        "filled_amount": 1.0,
                        "average_price": 0.049,
                    }}
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.fill_timeout_seconds = 0.0
        rebalancer.fill_poll_interval_seconds = 0.0
        rebalancer.order_label_prefix = "test"

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertTrue(result.executed)
        self.assertEqual(result.confirmed_positions, {"BTC-260731-90000-P": -1.0})
        self.assertEqual(result.confirmed_orders[0]["order_id"], "filled-1")
        self.assertEqual(result.confirmed_orders[0]["average_price"], 0.049)

    def test_options_rebalancer_orders_risk_reduction_and_hedges_first(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return [
                        {"instrument_name": "OLD-LONG", "size": 1.0},
                        {"instrument_name": "OLD-SHORT", "size": -1.0},
                    ]
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = True
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.order_label_prefix = "test"

        result = rebalancer.plan_rebalance({"NEW-LONG": 1.0, "NEW-SHORT": -1.0})

        self.assertEqual(
            [(order.instrument, order.action) for order in result.orders],
            [
                ("OLD-SHORT", "buy"),
                ("NEW-LONG", "buy"),
                ("OLD-LONG", "sell"),
                ("NEW-SHORT", "sell"),
            ],
        )

    def test_perp_position_converts_usd_size_to_contracts_and_splits_reversal(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                return {"size": -50.0}

        executor = PerpExecutor(FakeRest())
        self.assertEqual(executor.get_position(), -5.0)

        plan = executor.plan_contracts(100_000, 5.0, current_contracts=-5.0)
        self.assertEqual(
            [(step["action"], step["amount"], step["reduce_only"]) for step in plan["steps"]],
            [("buy", 5.0, True), ("buy", 5.0, False)],
        )

    def test_short_perp_receives_positive_funding_over_calendar_gap(self) -> None:
        engine = BacktestEngine(
            {"backtest": {"perp_funding_rate_daily": 0.001}},
            spec=InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC"),
        )
        ledger = Ledger()
        book = PositionBook({PERP_COL: -1_000.0})

        funding = engine._record_perp_funding(
            ledger,
            book,
            "2026-01-04",
            100_000.0,
            elapsed_days=3.0,
        )

        self.assertAlmostEqual(funding, 0.0003)

    def test_max_sell_delta_is_a_hard_limit(self) -> None:
        quote = OptionQuote(
            "BTC-260717-100000-P",
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.02,
            delta=-0.80,
            timestamp=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )

        selected = pick_sell_leg(
            [quote],
            "P",
            mode="premium",
            min_premium_btc=0.01,
            max_delta=0.35,
        )

        self.assertIsNone(selected)

    def test_margin_refreshes_open_leg_with_current_quote(self) -> None:
        entry = OptionQuote(
            "BTC-260717-100000-P",
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 1, tzinfo=timezone.utc),
        )
        current = OptionQuote(
            entry.raw_symbol,
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.10,
            delta=-0.80,
            timestamp=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
        state = WheelState(shorts=[ShortLeg(entry, 0.01, "weekly", "P", 1.0)])
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig(max_mm_pct_calm=1.0))
        before = portfolio_margin_btc(state, 100_000, cfg=cfg)[0]

        run_wheel_day(
            state,
            pd.Timestamp("2026-07-10"),
            OptionChainSnapshot("test", "BTC", current.timestamp, [current]),
            100_000,
            0.0,
            cfg,
        )
        after = portfolio_margin_btc(state, 100_000, cfg=cfg)[0]

        self.assertEqual(state.shorts[0].quote.mark_price, 0.10)
        self.assertGreater(after, before)

    def test_trend_filter_avoids_adverse_short_option_side(self) -> None:
        self.assertEqual(
            _sell_candidates(WheelPhase.CASH, "volatile", "up"),
            [("P", "weekly"), ("P", "daily")],
        )
        self.assertEqual(
            _sell_candidates(WheelPhase.CASH, "volatile", "down"),
            [("C", "weekly"), ("C", "daily")],
        )

    def test_iv_sizing_allows_fractional_contract_target(self) -> None:
        quote = OptionQuote(
            "BTC-260717-90000-P",
            "BTC",
            "20260717",
            90_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
        size = size_short_leg(
            quote,
            100_000,
            [],
            mc=MarginConfig(max_mm_pct_calm=1.0),
            iv_multiplier=0.5,
        )
        self.assertAlmostEqual(size, 0.5)

    def test_nan_first_iv_rank_does_not_open_a_short(self) -> None:
        cfg = copy.deepcopy(load_config())
        cfg["tail"]["enabled"] = False
        cfg["margin"]["max_mm_pct_calm"] = 1.0
        cfg["margin"]["min_contracts"] = 0.1
        date = pd.Timestamp("2026-07-10")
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
            timestamp=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
        snapshot = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        close = pd.DataFrame({"BTC": [100_000.0]}, index=[date])

        positions, journal = simulate_wheel_with_tail(
            [snapshot],
            close,
            pd.Series([float("nan")], index=[date]),
            pd.Series([0.50], index=[date]),
            pd.Series(["normal"], index=[date]),
            cfg,
        )

        self.assertTrue(positions.empty)
        self.assertEqual(journal[0]["phase"], "cash")

    def test_selling_tail_is_risk_increasing_when_over_limit(self) -> None:
        intents = intents_from_target_positions(
            date="2026-01-01",
            current_positions={"BTC-260301-80000-P": 1.0},
            target_positions={},
            metadata_by_symbol={
                "BTC-260301-80000-P": {"strategy_action_type": "sell_tail"},
            },
        )
        decisions = RiskManager(strict=True).approve(intents, mm_pct=0.2, mm_limit_pct=0.1)
        self.assertFalse(decisions[0].approved)

    def test_live_state_comparison_ignores_expired_options_only(self) -> None:
        expired = "BTC-260101-90000-P"
        matched, mismatches = positions_match(
            {expired: -1.0},
            {},
            valuation_date="2026-01-02",
        )
        self.assertTrue(matched)
        self.assertEqual(mismatches, [])

        matched, mismatches = positions_match(
            {"BTC-260201-90000-P": -1.0},
            {},
            valuation_date="2026-01-02",
        )
        self.assertFalse(matched)
        self.assertEqual(len(mismatches), 1)

    def test_live_context_injects_exchange_equity_and_contract_spec(self) -> None:
        class FakeRebalancer:
            def __init__(self, cfg):
                self.rest = object()

            def get_account_summary(self):
                return {"equity": 0.25}

            def get_positions(self):
                return pd.Series(dtype=float)

        class FakePerp:
            def __init__(self, rest, symbol, cfg):
                self.spec = InversePerpSpec(symbol, 9.0, "BTC")

            def fetch_spec_from_api(self):
                return InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")

            def get_position(self):
                return 0.0

        cfg = copy.deepcopy(load_config())
        with (
            patch("run_trade.OptionsRebalancer", FakeRebalancer),
            patch("run_trade.PerpExecutor", FakePerp),
        ):
            _, perp, summary, actual = _prepare_live_context(cfg, execute=True)

        self.assertEqual(summary["equity"], 0.25)
        self.assertEqual(actual, {})
        self.assertEqual(cfg["account"]["equity_btc"], 0.25)
        self.assertEqual(cfg["perp"]["contract_size_usd"], 10.0)
        self.assertEqual(perp.spec.contract_size_usd, 10.0)

    def test_live_execution_opens_perp_before_option_when_exposure_increases(self) -> None:
        calls: list[str] = []

        class FakePerp:
            def execute_plan(self, *args, **kwargs):
                calls.append("perp")
                return {"orders": [{"order_id": "perp-1"}]}

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                calls.append("options")
                return type("Result", (), {"confirmed_order_ids": [], "executed": True})()

        target = {PERP_COL: 100.0, "BTC-260731-100000-C": -1.0}
        with (
            patch("run_trade._actual_positions", return_value=target),
            patch("run_trade._persist_live_state"),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-100000-C": -1.0},
                perp_plan={"target_contracts": 100.0},
                target=target,
                actual={},
                decision_date="2026-07-10",
                phase="short_call",
                regime="normal",
            )

        self.assertEqual(result, 0)
        self.assertEqual(calls, ["perp", "options"])

    def test_config_validation_rejects_non_positive_equity(self) -> None:
        cfg = copy.deepcopy(load_config())
        cfg["account"]["equity_btc"] = 0.0
        with self.assertRaisesRegex(ValueError, "equity_btc"):
            validate_config(cfg)

    def test_config_validation_rejects_unsafe_execution_and_tail_values(self) -> None:
        cfg = copy.deepcopy(load_config())
        cfg["execution"]["limit_offset_pct"] = 1.0
        with self.assertRaisesRegex(ValueError, "limit_offset_pct"):
            validate_config(cfg)

        cfg = copy.deepcopy(load_config())
        cfg["tail"]["rollover_dte"] = cfg["tail"]["far_dte"]
        with self.assertRaisesRegex(ValueError, "rollover_dte"):
            validate_config(cfg)

    def test_config_validation_rejects_unknown_key_as_typo(self) -> None:
        # A misspelled YAML key must be a hard error, not silently swallowed.
        cfg = copy.deepcopy(load_config())
        cfg["wheel"]["min_sell_premium"] = 0.01  # typo of min_sell_premium_btc
        with self.assertRaisesRegex(ValueError, "未知键"):
            validate_config(cfg)

    def test_deribit_iv_is_always_normalized_from_percent(self) -> None:
        self.assertEqual(_normalize_iv(2.5), 0.025)
        self.assertEqual(_normalize_iv(250.0), 2.5)

    def test_perp_spec_query_rejects_missing_contract_size(self) -> None:
        class FakeRest:
            def public_get(self, method, params):
                return {"settlement_currency": "BTC"}

        with self.assertRaisesRegex(RuntimeError, "合约规格缺少有效字段"):
            PerpExecutor(FakeRest()).fetch_spec_from_api()

    def test_order_timeout_reports_failed_cancellation(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/cancel":
                    raise RuntimeError("cancel unavailable")
                raise RuntimeError(method)

        with self.assertRaisesRegex(RuntimeError, "自动取消失败"):
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "open-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )

    def test_live_cashflow_remains_cumulative_when_fill_audit_is_truncated(self) -> None:
        previous = LiveExecutionState(
            gross_option_cashflow_btc=5.0,
            fills=[{"order_id": f"old-{index}"} for index in range(1000)],
        )
        captured: list[LiveExecutionState] = []
        new_fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "new-1",
            "filled_amount": 1.0,
            "average_price": 0.2,
        }
        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["new-1"],
                fills=[new_fill, new_fill],
                phase="cash",
                regime="normal",
            )

        self.assertEqual(len(captured[0].fills), 1000)
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 5.2)

    def test_live_execution_lock_rejects_a_concurrent_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "execution.lock"
            with live_execution_lock(path):
                with self.assertRaisesRegex(RuntimeError, "另一个实盘进程"):
                    with live_execution_lock(path):
                        self.fail("concurrent lock unexpectedly acquired")


if __name__ == "__main__":
    unittest.main()
