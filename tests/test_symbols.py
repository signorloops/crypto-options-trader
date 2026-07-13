"""Unit tests for the shared models/symbols quote + chain types."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from models.symbols import OptionChainSnapshot, OptionQuote


def _quote(**overrides) -> OptionQuote:
    base = {
        "raw_symbol": "BTC-260101-100000-P",
        "underlying": "BTC",
        "expiry_str": "20260101",
        "strike": 100_000,
        "option_type": "P",
        "timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    base.update(overrides)
    return OptionQuote(**base)


class SymbolsTest(unittest.TestCase):
    def test_mid_price_from_bid_ask(self) -> None:
        self.assertAlmostEqual(_quote(bid_price=0.04, ask_price=0.06).mid_price, 0.05)

    def test_mid_price_falls_back_to_mark_when_no_book(self) -> None:
        # No usable bid/ask -> mid falls back to mark_price.
        self.assertEqual(_quote(mark_price=0.03).mid_price, 0.03)

    def test_mark_property_truthy_or_semantics(self) -> None:
        # mark_price set -> mark_price
        self.assertAlmostEqual(_quote(mark_price=0.05).mark, 0.05)
        # mark_price missing -> mid_price
        self.assertAlmostEqual(_quote(bid_price=0.04, ask_price=0.06).mark, 0.05)
        # both absent -> 0.0
        self.assertEqual(_quote().mark, 0.0)
        # mark_price == 0.0 is falsy -> falls through to mid (truthy-or semantics)
        self.assertAlmostEqual(_quote(mark_price=0.0, bid_price=0.04, ask_price=0.06).mark, 0.05)

    def test_dte_uses_timestamp(self) -> None:
        q = _quote(expiry_str="20260108", timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(q.dte, 7)
        # Past expiry -> floored at 0
        self.assertEqual(
            _quote(expiry_str="20260101", timestamp=datetime(2026, 1, 5, tzinfo=timezone.utc)).dte,
            0,
        )

    def test_option_chain_filter_by_underlying_expiry_type(self) -> None:
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        btc_put_90 = _quote(raw_symbol="BTC-260101-90000-P", strike=90_000, timestamp=ts)
        btc_put_100 = _quote(raw_symbol="BTC-260101-100000-P", strike=100_000, timestamp=ts)
        btc_call = _quote(raw_symbol="BTC-260101-100000-C", option_type="C", strike=100_000, timestamp=ts)
        eth_put = _quote(
            raw_symbol="ETH-260101-3000-P", underlying="ETH", strike=3000, timestamp=ts
        )
        snap = OptionChainSnapshot("Synthetic", "BTC", ts, [btc_put_90, btc_put_100, btc_call, eth_put])

        self.assertEqual(len(snap.filter(option_type="P")), 3)          # all puts
        self.assertEqual(len(snap.filter(underlying="BTC")), 3)         # all BTC
        self.assertEqual(len(snap.filter(underlying="BTC", option_type="P")), 2)
        self.assertEqual(len(snap.filter(expiry="20260101")), 4)        # all share this expiry
        # filter result is sorted by (expiry, strike, option_type)
        filtered = snap.filter(underlying="BTC", option_type="P")
        self.assertEqual([q.strike for q in filtered], [90_000, 100_000])

    def test_option_chain_filter_malformed_expiry_matches_nothing(self) -> None:
        # A bad expiry filter degrades gracefully to an empty result (no crash).
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        snap = OptionChainSnapshot("Synthetic", "BTC", ts, [_quote(timestamp=ts)])
        self.assertEqual(snap.filter(expiry="not-a-date"), [])


if __name__ == "__main__":
    unittest.main()
