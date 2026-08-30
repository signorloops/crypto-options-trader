from __future__ import annotations

import copy
import unittest

from config.loader import load_config, validate_config
from deribit.option_chain import _normalize_iv, parse_deribit_instrument


class ConfigAndParsingTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
