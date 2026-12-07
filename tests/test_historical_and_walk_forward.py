"""历史数据包 + walk-forward + funding 序列接线。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from backtest.engine import BacktestEngine
from backtest.walk_forward import iter_walk_forward_folds, run_walk_forward
from data.historical import HistoricalMarketBundle, load_bundle, save_bundle
from models.instruments import PERP_COL
from step1_data import generate_synthetic_option_chain


def _tiny_bundle(days: int = 90, seed: int = 1) -> HistoricalMarketBundle:
    close, snaps = generate_synthetic_option_chain("BTC", trading_days=days, seed=seed)
    delivery = close.iloc[:, 0].copy()
    funding = pd.Series(0.0001, index=close.index, name="rate_8h")
    return HistoricalMarketBundle(
        underlying_close=close,
        snapshots=snaps,
        funding_8h=funding,
        delivery_prices=delivery,
        source="synthetic",
    )


class HistoricalBundleTest(unittest.TestCase):
    def test_save_load_roundtrip(self) -> None:
        bundle = _tiny_bundle(30)
        with tempfile.TemporaryDirectory() as tmp:
            root = save_bundle(bundle, Path(tmp) / "bundle")
            loaded = load_bundle(root)
        self.assertEqual(len(loaded.snapshots), len(bundle.snapshots))
        self.assertEqual(len(loaded.funding_8h), len(bundle.funding_8h))
        self.assertAlmostEqual(float(loaded.funding_8h.iloc[0]), 0.0001)
        sliced = loaded.slice(loaded.underlying_close.index[5], loaded.underlying_close.index[14])
        self.assertEqual(len(sliced.underlying_close), 10)


class FundingSeriesBacktestTest(unittest.TestCase):
    def test_engine_uses_funding_series_over_config_zero(self) -> None:
        dates = pd.date_range("2026-01-01", periods=3, freq="D")
        positions = pd.DataFrame({PERP_COL: [0.0, 1000.0, 1000.0]}, index=dates)
        marks = pd.DataFrame(index=dates)
        spot = pd.Series([100_000.0, 100_000.0, 100_000.0], index=dates)
        funding = pd.Series([0.0, 0.001, 0.001], index=dates)
        engine = BacktestEngine({
            "account": {"equity_btc": 1.0},
            "backtest": {"perp_funding_rate_8h": 0.0, "allow_delivery_price_proxy": True},
        })
        result = engine.run(positions, marks, spot, funding_rates_8h=funding)
        funding_events = result.events[result.events["event_type"] == "perp_funding"]
        self.assertFalse(funding_events.empty)
        # 1000 张 × $10 / 100k = 0.1 BTC notional；rate 0.001 / 8 × 24h = 0.0003；多头付费为负
        self.assertLess(float(funding_events.iloc[0]["cashflow_btc"]), 0.0)


class WalkForwardTest(unittest.TestCase):
    def test_fold_factors_are_warmed_up_by_train_window(self) -> None:
        """硬伤审查 #3：每折 test 段首日起 IV rank 即可用（train 段作 warm-up 历史）。"""
        from unittest.mock import patch

        from backtest import walk_forward as wf
        from config.loader import load_config

        bundle = _tiny_bundle(60)
        fold = next(iter_walk_forward_folds(bundle.underlying_close.index, train_days=40, test_days=20))
        cfg = load_config()
        seen: list[pd.Series] = []
        real = wf.simulate_wheel_with_tail

        def spy(snapshots, close, iv_rank, *args, **kwargs):
            seen.append(iv_rank)
            self.assertIsNotNone(kwargs.get("price_history"))
            self.assertLess(kwargs["price_history"].index[0], close.index[0])
            return real(snapshots, close, iv_rank, *args, **kwargs)

        with patch.object(wf, "simulate_wheel_with_tail", side_effect=spy):
            wf._run_fold_backtest(bundle, fold, cfg)
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].isna().any(), "test 段 IV rank 不得因冷启动出现 NaN")

    def test_fold_generator_counts(self) -> None:
        dates = pd.date_range("2026-01-01", periods=100, freq="D")
        folds = list(iter_walk_forward_folds(dates, train_days=60, test_days=20, step_days=20))
        self.assertEqual(len(folds), 2)
        self.assertEqual(folds[0].test_start, dates[60])

    def test_run_walk_forward_smoke(self) -> None:
        from config.loader import load_config

        cfg = load_config()
        # 缩短折以提高速度
        cfg = {
            **cfg,
            "walk_forward": {"train_days": 40, "test_days": 15, "step_days": 15},
            "risk": {"strict": False},
        }
        bundle = _tiny_bundle(80)
        result = run_walk_forward(bundle, cfg)
        self.assertGreaterEqual(result.metadata["n_folds"], 1)
        self.assertEqual(len(result.fold_reports), result.metadata["n_folds"])
        self.assertEqual(result.aggregate.mode, "smoke_test")


if __name__ == "__main__":
    unittest.main()
