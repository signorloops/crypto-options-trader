from __future__ import annotations

import unittest
from datetime import datetime, timezone

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from backtest.engine import BacktestEngine
from models.instruments import PERP_COL
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot
from step1_data import generate_synthetic_option_chain
from step4_backtest import build_mark_matrix, run_wheel_backtest, wheel_backtest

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


class BacktestEngineTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
