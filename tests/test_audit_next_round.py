"""A4/A7/A8、双边 wing、可成交过滤回归。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from deribit.rest import DeribitRest, TransientError
from models.margin import MarginConfig
from models.symbols import OptionChainSnapshot, OptionQuote
from step3_substrat import _manage_tail, _restamp_snapshot
from strategy.calendar import pick_sell_leg
from strategy.tail import PortfolioExposure, TailConfig, choose_tail_side
from strategy.wheel import ShortLeg, WheelConfig, WheelState, portfolio_margin_btc


class A4RestampTest(unittest.TestCase):
    def test_restamp_updates_hours_to_expiry(self) -> None:
        exp = datetime(2026, 7, 17, 8, 0, tzinfo=timezone.utc)
        old_ts = datetime(2026, 7, 14, 9, 0, tzinfo=timezone.utc)
        q = OptionQuote(
            "BTC-17JUL26-90000-P", "BTC", "20260717", 90_000, "P",
            mark_price=0.01, timestamp=old_ts, expiration_timestamp=exp,
        )
        snap = OptionChainSnapshot("test", "BTC", old_ts, [q])
        decision = datetime(2026, 7, 17, 9, 0, tzinfo=timezone.utc)
        stamped = _restamp_snapshot(snap, decision)
        self.assertLess(stamped.quotes[0].hours_to_expiry, 0)
        self.assertEqual(stamped.timestamp, decision)


class A7ReduceLimitTest(unittest.TestCase):
    def test_force_reduce_uses_emergency_band_not_new_risk(self) -> None:
        mc = MarginConfig(
            new_risk_limit_calm=0.10,
            emergency_reduce_limit=0.40,
        )
        cfg = WheelConfig(margin=mc)
        st = WheelState()
        _, _, new_limit = portfolio_margin_btc(st, 100_000, cfg=cfg, regime="normal", limit_kind="new_risk")
        _, _, reduce_limit = portfolio_margin_btc(st, 100_000, cfg=cfg, regime="normal", limit_kind="reduce")
        self.assertAlmostEqual(new_limit, 0.10)
        self.assertAlmostEqual(reduce_limit, 0.40)


class A8MissingResultTest(unittest.TestCase):
    def test_missing_result_raises_transient(self) -> None:
        from unittest.mock import MagicMock

        rest = DeribitRest(api_key="k", api_secret="s")
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.return_value = {"status": "ok"}
        rest._session.get = MagicMock(return_value=fake)
        with self.assertRaises(TransientError):
            rest.public_get("public/get_time", {})


class DualWingTest(unittest.TestCase):
    def test_manage_tail_can_hold_put_and_call(self) -> None:
        now = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        weekly_put = OptionQuote(
            "BTC-260109-90000-P", "BTC", "20260109", 90_000, "P",
            mark_price=0.05, delta=-0.25, ask_price=0.051, bid_price=0.049,
            index_price=100_000, timestamp=now,
        )
        weekly_call = OptionQuote(
            "BTC-260109-110000-C", "BTC", "20260109", 110_000, "C",
            mark_price=0.04, delta=0.25, ask_price=0.041, bid_price=0.039,
            index_price=100_000, timestamp=now,
        )
        far_put = OptionQuote(
            "BTC-260306-60000-P", "BTC", "20260306", 60_000, "P",
            mark_price=0.01, delta=-0.12, ask_price=0.011, bid_price=0.009,
            index_price=100_000, timestamp=now,
        )
        far_call = OptionQuote(
            "BTC-260306-140000-C", "BTC", "20260306", 140_000, "C",
            mark_price=0.01, delta=0.12, ask_price=0.011, bid_price=0.009,
            index_price=100_000, timestamp=now,
        )
        state = WheelState(shorts=[
            ShortLeg(weekly_put, 0.05, "weekly", "P", 1.0),
            ShortLeg(weekly_call, 0.04, "weekly", "C", 1.0),
        ])
        state.premium.credit(1.0, "seed", "2026-01-01")
        snap = OptionChainSnapshot("test", "BTC", now, [far_put, far_call])
        sides = choose_tail_side(PortfolioExposure(has_short_put=True, has_short_call=True))
        self.assertEqual(set(sides), {"P", "C"})

        result = _manage_tail(
            state, {}, snap, 100_000.0, __import__("pandas").Timestamp("2026-01-02 09:00:00"),
            "2026-01-02", 1.0,
            TailConfig(premium_pct_to_tail=1.0, force_hedge_on_short_put=True, max_entry_spread_pct=None),
            {},
        )
        self.assertIn("P", result.wings)
        self.assertIn("C", result.wings)


class ExecutableFilterTest(unittest.TestCase):
    def test_wide_spread_sell_leg_rejected(self) -> None:
        now = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        wide = OptionQuote(
            "BTC-260109-90000-P", "BTC", "20260109", 90_000, "P",
            mark_price=0.05, delta=-0.25, bid_price=0.01, ask_price=0.09,
            timestamp=now, expiration_timestamp=datetime(2026, 1, 9, 8, 0, tzinfo=timezone.utc),
        )
        tight = OptionQuote(
            "BTC-260109-95000-P", "BTC", "20260109", 95_000, "P",
            mark_price=0.04, delta=-0.22, bid_price=0.039, ask_price=0.041,
            timestamp=now, expiration_timestamp=datetime(2026, 1, 9, 8, 0, tzinfo=timezone.utc),
        )
        hit = pick_sell_leg(
            [wide, tight], "P", tenor="weekly", weekly_dte=7,
            min_premium_btc=0.01, max_spread_pct=0.15,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.raw_symbol, tight.raw_symbol)

        none_hit = pick_sell_leg(
            [wide], "P", tenor="weekly", weekly_dte=7,
            min_premium_btc=0.01, max_spread_pct=0.15,
        )
        self.assertIsNone(none_hit)


if __name__ == "__main__":
    unittest.main()
