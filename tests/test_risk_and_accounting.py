from __future__ import annotations

import json
import unittest

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary, premium_events_from_pool_entries
from models.instruments import PERP_COL
from risk.limits import RiskManager
from strategy.actions import StrategyAction, StrategyActionType
from strategy.intents import intents_from_target_positions
from strategy.tail_engine.paper import PaperBroker


class RiskAndAccountingTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
