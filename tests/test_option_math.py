"""Unit tests for the shared models/option_math pricing + symbol-parsing kernel."""

from __future__ import annotations

import unittest
from datetime import date

import pandas as pd

from models.option_math import (
    black_scholes_delta,
    black_scholes_price_btc,
    dte_at,
    expiry_date,
    is_after_expiry,
    is_expiry_date,
    normalize_expiry,
    normalize_expiry_or_none,
    option_payoff_btc,
    parse_option_symbol,
    theoretical_mark_btc,
    years_to_expiry,
)


class OptionMathTest(unittest.TestCase):
    # --- symbol parsing: all three expiry encodings, incl. real Deribit DDMMMYY ---
    def test_parse_option_symbol_yymmdd(self) -> None:
        p = parse_option_symbol("BTC-260101-100000-P")
        self.assertIsNotNone(p)
        self.assertEqual((p.underlying, p.expiry_str, p.strike, p.option_type),
                         ("BTC", "20260101", 100000.0, "P"))

    def test_parse_option_symbol_yyyymmdd(self) -> None:
        p = parse_option_symbol("BTC-20260101-100000-P")
        self.assertIsNotNone(p)
        self.assertEqual(p.expiry_str, "20260101")

    def test_parse_option_symbol_deribit_ddmmmyy(self) -> None:
        # The real Deribit format (BTC-28JUN26-...) must round-trip through
        # parse_option_symbol — previously only the synthetic YYMMDD form was tested.
        p = parse_option_symbol("BTC-28JUN26-100000-C")
        self.assertIsNotNone(p)
        self.assertEqual((p.underlying, p.expiry_str, p.strike, p.option_type),
                         ("BTC", "20260628", 100000.0, "C"))

    def test_parse_option_symbol_rejects_garbage(self) -> None:
        self.assertIsNone(parse_option_symbol("not-a-symbol"))
        self.assertIsNone(parse_option_symbol(""))

    def test_normalize_expiry_all_encodings(self) -> None:
        self.assertEqual(normalize_expiry("20260101"), "20260101")
        self.assertEqual(normalize_expiry("260101"), "20260101")
        self.assertEqual(normalize_expiry("28JUN26"), "20260628")

    def test_normalize_expiry_or_none(self) -> None:
        self.assertEqual(normalize_expiry_or_none("260101"), "20260101")
        self.assertEqual(normalize_expiry_or_none("28JUN26"), "20260628")
        self.assertIsNone(normalize_expiry_or_none("not-a-date"))

    # --- payoff: ITM/OTM for both types, plus the spot<=0 guard ---
    def test_option_payoff_itm_otm_and_zero_spot_guard(self) -> None:
        self.assertAlmostEqual(option_payoff_btc(90_000, 100_000, "P"), 10_000 / 90_000)
        self.assertEqual(option_payoff_btc(110_000, 100_000, "P"), 0.0)
        self.assertAlmostEqual(option_payoff_btc(110_000, 100_000, "C"), 10_000 / 110_000)
        self.assertEqual(option_payoff_btc(90_000, 100_000, "C"), 0.0)
        # The spot<=0 branch is never hit in the backtest; pin it as a safe 0.0.
        self.assertEqual(option_payoff_btc(0, 100_000, "C"), 0.0)
        self.assertEqual(option_payoff_btc(-5, 100_000, "P"), 0.0)

    # --- delta: expiry/iv boundary collapses to intrinsic delta ---
    def test_black_scholes_delta_intrinsic_at_zero_time_or_vol(self) -> None:
        # t_years <= 0 -> intrinsic delta
        self.assertEqual(black_scholes_delta(110_000, 100_000, 0.0, 0.5, "C"), 1.0)
        self.assertEqual(black_scholes_delta(90_000, 100_000, 0.0, 0.5, "C"), 0.0)
        self.assertEqual(black_scholes_delta(90_000, 100_000, 0.0, 0.5, "P"), -1.0)
        self.assertEqual(black_scholes_delta(110_000, 100_000, 0.0, 0.5, "P"), 0.0)
        # iv <= 0 also collapses to intrinsic
        self.assertEqual(black_scholes_delta(110_000, 100_000, 0.5, 0.0, "C"), 1.0)
        # spot<=0 guard
        self.assertEqual(black_scholes_delta(0, 100_000, 0.25, 0.5, "C"), 0.0)

    def test_black_scholes_delta_atm_call_is_near_half(self) -> None:
        delta = black_scholes_delta(100_000, 100_000, 0.25, 0.8, "C")
        self.assertGreater(delta, 0.4)
        self.assertLess(delta, 0.7)

    def test_black_scholes_price_positive_and_expiry_fallback(self) -> None:
        self.assertGreater(black_scholes_price_btc(100_000, 100_000, 0.25, 0.8, "C"), 0.0)
        # t_years<=0 falls back to payoff
        self.assertAlmostEqual(
            black_scholes_price_btc(110_000, 100_000, 0.0, 0.8, "C"),
            option_payoff_btc(110_000, 100_000, "C"),
        )

    # --- date helpers ---
    def test_date_helpers(self) -> None:
        d = pd.Timestamp("2026-01-01")
        self.assertEqual(expiry_date("20260115"), date(2026, 1, 15))
        self.assertEqual(dte_at("20260115", d), 14)
        self.assertAlmostEqual(years_to_expiry("20260115", d), 14 / 365.0)
        self.assertTrue(is_expiry_date("20260115", pd.Timestamp("2026-01-15")))
        self.assertFalse(is_expiry_date("20260115", pd.Timestamp("2026-01-14")))
        self.assertTrue(is_after_expiry("20260115", pd.Timestamp("2026-01-16")))
        self.assertFalse(is_after_expiry("20260115", pd.Timestamp("2026-01-15")))
        # dte floored at 0 once past expiry
        self.assertEqual(dte_at("20260101", pd.Timestamp("2026-01-10")), 0)

    def test_theoretical_mark_after_expiry_is_zero(self) -> None:
        # After expiry -> 0 (the theoretical-mark fallback used by step3/wheel)
        val = pd.Timestamp("2026-02-01")
        self.assertEqual(theoretical_mark_btc("BTC-260101-100000-P", 90_000, val, 0.5), 0.0)
        # On the expiry day -> cash payoff; before -> positive BS price
        self.assertAlmostEqual(
            theoretical_mark_btc("BTC-260115-100000-P", 90_000, pd.Timestamp("2026-01-15"), 0.5),
            option_payoff_btc(90_000, 100_000, "P"),
        )
        self.assertGreater(
            theoretical_mark_btc("BTC-260115-100000-P", 100_000, pd.Timestamp("2026-01-01"), 0.8),
            0.0,
        )


if __name__ == "__main__":
    unittest.main()
