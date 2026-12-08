"""费用表与双计价绩效回归。"""

from __future__ import annotations

import json
import unittest
from datetime import date

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from backtest.engine import BacktestEngine
from backtest.metrics import attach_usd_nav, build_performance_report
from backtest.research.backtest import run_wheel_backtest
from models.fees import FeeSchedule, FeeTier, is_daily_option_expiry
from models.instruments import PERP_COL
from models.perp import InversePerpSpec


class FeeScheduleTest(unittest.TestCase):
    def test_option_trade_fee_uses_price_cap(self) -> None:
        sched = FeeSchedule(tiers=(FeeTier(
            effective_from=date(2000, 1, 1),
            option_trade_fee_btc=0.0003,
            option_trade_fee_cap_pct=0.125,
        ),))
        # 高价：flat 生效
        self.assertAlmostEqual(sched.option_trade_fee_btc(0.10, 1.0, "2026-01-01"), 0.0003)
        # 低价：cap = 12.5% × price
        self.assertAlmostEqual(sched.option_trade_fee_btc(0.001, 2.0, "2026-01-01"), 0.000125 * 2)

    def test_delivery_fee_zero_for_daily_nonfriday(self) -> None:
        sched = FeeSchedule(tiers=(FeeTier(
            effective_from=date(2000, 1, 1),
            option_delivery_rate=0.00015,
            option_delivery_cap_pct=0.125,
        ),))
        # 2026-01-02 周五 → 非 daily；2026-01-05 周一 → daily 启发式
        self.assertFalse(is_daily_option_expiry("2JAN26"))
        self.assertTrue(is_daily_option_expiry("5JAN26"))
        fee_weekly = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.05, is_daily=False, as_of="2026-01-02",
        )
        self.assertAlmostEqual(fee_weekly, 0.00015)
        fee_daily = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.05, is_daily=True, as_of="2026-01-02",
        )
        self.assertEqual(fee_daily, 0.0)

    def test_perp_funding_matches_legacy_daily_when_rate_8h_is_daily_over_3(self) -> None:
        sched = FeeSchedule.from_config({
            "backtest": {"perp_funding_rate_daily": 0.001},
        })
        # long 1 BTC notional, 1 day → -0.001（与旧日频公式一致）
        self.assertAlmostEqual(
            sched.perp_funding_btc(1.0, elapsed_days=1.0, as_of="2026-01-01"),
            -0.001,
        )


class BacktestFeeIntegrationTest(unittest.TestCase):
    def test_settlement_charges_delivery_fee_for_non_daily(self) -> None:
        """周五到期 Put 结算扣 delivery；cashflow = qty*payoff - fee。"""
        cfg = {
            "account": {"equity_btc": 1.0},
            "perp": {"contract_size_usd": 10.0, "settle_ccy": "BTC"},
            "deribit": {"perp_symbol": "BTC-PERPETUAL"},
            "backtest": {
                "option_fee_btc_per_contract": 0.0,
                "option_slippage_pct": 0.0,
                "option_slippage_ticks": 0.0,
                "perp_funding_rate_daily": 0.0,
                "option_delivery_rate": 0.00015,
                "allow_delivery_price_proxy": True,
                "decision_hour_utc": 9,
            },
        }
        # 2JAN26 = 2026-01-02 周五
        symbol = "BTC-2JAN26-100000-P"
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        positions = pd.DataFrame({symbol: [-1.0, 0.0]}, index=index)
        marks = pd.DataFrame({symbol: [0.05, 0.0]}, index=index)
        spot = pd.Series([95_000.0, 90_000.0], index=index)

        result = run_wheel_backtest(positions, marks, spot, cfg)
        settles = result.events[result.events["event_type"] == "option_settlement"]
        self.assertEqual(len(settles), 1)
        row = settles.iloc[0]
        meta = json.loads(row["metadata"])
        payoff = (100_000 - 90_000) / 90_000  # short pays
        fee = 0.00015
        self.assertAlmostEqual(row["price_btc"], payoff)
        self.assertAlmostEqual(row["cashflow_btc"], -payoff - fee)
        self.assertAlmostEqual(meta["delivery_fee_btc"], fee)
        self.assertFalse(meta["is_daily_expiry"])

    def test_option_trade_fee_cap_applied_in_engine(self) -> None:
        cfg = {
            "account": {"equity_btc": 1.0},
            "perp": {"contract_size_usd": 10.0, "settle_ccy": "BTC"},
            "deribit": {"perp_symbol": "BTC-PERPETUAL"},
            "backtest": {
                "option_trade_fee_btc": 0.0003,
                "option_trade_fee_cap_pct": 0.125,
                "option_slippage_pct": 0.0,
                "option_slippage_ticks": 0.0,
                "perp_funding_rate_daily": 0.0,
            },
        }
        index = pd.to_datetime(["2026-01-01", "2026-01-02"])
        # 极低价：fee = min(0.0003, 0.125*0.001) = 0.000125
        positions = pd.DataFrame({"OPT": [-1.0, -1.0]}, index=index)
        marks = pd.DataFrame({"OPT": [0.001, 0.001]}, index=index)
        spot = pd.Series([100_000.0, 100_000.0], index=index)

        result = run_wheel_backtest(positions, marks, spot, cfg)
        trade = result.events[result.events["event_type"] == "option_trade"].iloc[0]
        meta = json.loads(trade["metadata"])
        self.assertAlmostEqual(trade["cashflow_btc"], 0.001 - 0.000125)
        self.assertAlmostEqual(meta["fee_btc"], 0.000125)


class DualNavMetricsTest(unittest.TestCase):
    def test_smoke_label_and_usd_nav(self) -> None:
        index = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
        pnl = pd.DataFrame({
            "equity_btc": [1.0, 1.1, 1.05],
            "cumulative_return": [0.0, 0.1, 0.05],
            "strategy_return": [0.0, 0.1, -0.045454545],
        }, index=index)
        spot = pd.Series([100_000.0, 110_000.0, 90_000.0], index=index)

        framed = attach_usd_nav(pnl, spot)
        self.assertAlmostEqual(framed.loc[index[1], "equity_usd"], 1.1 * 110_000)
        report = build_performance_report(pnl, spot, data_source="synthetic")
        self.assertEqual(report.mode, "smoke_test")
        self.assertLess(report.max_drawdown_usd, 0.0)
        research = build_performance_report(pnl, spot, data_source="deribit")
        self.assertEqual(research.mode, "research")


class PerpFeeWiringTest(unittest.TestCase):
    def test_short_perp_funding_unchanged_with_fee_schedule(self) -> None:
        engine = BacktestEngine(
            {"backtest": {"perp_funding_rate_daily": 0.001}},
            spec=InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC"),
        )
        ledger = Ledger()
        book = PositionBook({PERP_COL: -1_000.0})
        funding = engine._record_perp_funding(
            ledger, book, "2026-01-04", 100_000.0, elapsed_days=3.0,
        )
        self.assertAlmostEqual(funding, 0.0003)


if __name__ == "__main__":
    unittest.main()


# ---- r13-F1 OTM 交割费=0（审计 #17 拆入）----


class OtmDeliveryFeeTest(unittest.TestCase):
    def test_otm_delivery_fee_is_zero(self) -> None:
        """F1：OTM 到期期权作废、无交割费。旧 option_delivery_fee_btc 在 cap=0 时
        回退 raw，对作废周权收 0.00015 BTC/张，且费用随 payoff 非单调
        （OTM 比 slightly-ITM 收更多），系统性拖低回测 P&L。"""
        sched = FeeSchedule(tiers=(FeeTier(
            effective_from=date(2000, 1, 1),
            option_delivery_rate=0.00015, option_delivery_cap_pct=0.125,
        ),))
        otm = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.0, is_daily=False, as_of="2026-01-02",
        )
        self.assertEqual(otm, 0.0, msg="OTM 到期交割费应为 0")

        # 费用必须随 option value 单调（略 ITM 受 cap 约束，不比 OTM 多）
        slightly_itm = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.0005, is_daily=False, as_of="2026-01-02",
        )
        self.assertLessEqual(slightly_itm, 0.00015)
