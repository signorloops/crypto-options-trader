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

    def test_slice_preserves_gap_day_delivery_prices_for_strict_walk_forward(self) -> None:
        """快照缺口日恰好是期权到期日时，slice 必须保留该日交割价，严格 walk-forward 不报错。"""
        from config.loader import load_config
        from data.factors import build_factor_frame
        from models.option_math import expiry_date, parse_option_symbol
        from strategy.tail_engine.orchestrator import simulate_wheel_with_tail

        bundle = _tiny_bundle(80, seed=7)
        cfg = {
            **load_config(),
            "backtest": {**load_config()["backtest"], "allow_delivery_price_proxy": False},
            "walk_forward": {"train_days": 40, "test_days": 20, "step_days": 20},
        }
        fold = next(iter_walk_forward_folds(bundle.underlying_close.index, train_days=40, test_days=20))
        w = bundle.slice(fold.test_start, fold.test_end)
        h = bundle.slice(fold.train_start, fold.test_end)
        ff = build_factor_frame({"underlying_close": h.underlying_close, "snapshots": h.snapshots}, cfg).reindex(
            w.underlying_close.index
        )
        pos, _ = simulate_wheel_with_tail(
            w.snapshots, w.underlying_close, ff["iv_rank"], ff["atm_iv"], ff["regime"], cfg,
            delivery_prices=w.delivery_prices, funding_rates_8h=w.funding_8h,
            price_history=h.underlying_close.iloc[:, 0],
        )
        opt_cols = [c for c in pos.columns if c != PERP_COL and pos[c].abs().sum() > 0]
        exp_days = sorted({
            pd.Timestamp(expiry_date(parse_option_symbol(c).expiry_str))
            for c in opt_cols
            if parse_option_symbol(c) is not None
        })
        in_window = [d for d in exp_days if fold.test_start < d < fold.test_end]
        self.assertTrue(in_window, "预期测试窗内至少有一个期权到期日")
        gap_day = in_window[0]

        b_gap = HistoricalMarketBundle(
            underlying_close=bundle.underlying_close.drop(index=[gap_day]),
            snapshots=[s for s in bundle.snapshots if pd.Timestamp(s.timestamp).tz_localize(None).normalize() != gap_day],
            funding_8h=bundle.funding_8h,
            delivery_prices=bundle.delivery_prices,
            source="historical",
        )
        sliced = b_gap.slice(fold.test_start, fold.test_end)
        self.assertIn(gap_day, sliced.delivery_prices.index)
        result = run_walk_forward(b_gap, cfg)
        self.assertFalse(result.oos_pnl.empty)

    def test_simulate_wheel_uses_per_expiry_delivery_price_on_gap_day(self) -> None:
        """缺口日后补结算时，simulate_wheel_with_tail 必须按腿到期日取交割价（非当日价）。"""
        from datetime import UTC, datetime

        from config.loader import load_config
        from models.symbols import OptionChainSnapshot, OptionQuote
        from strategy.tail_engine.orchestrator import simulate_wheel_with_tail

        # Day 0 (2026-01-01): 卖出 1 天期 Call (strike=100k, 到期 2026-01-02)
        # Day 1 (2026-01-02): 快照缺失（缺口日），真实交割价 110,000（ITM！）
        # Day 2 (2026-01-03): 现货跌回 90,000，当日交割价 90,000（若错用当日价会误判 OTM）
        d0 = pd.Timestamp("2026-01-01")
        d1 = pd.Timestamp("2026-01-02")
        d2 = pd.Timestamp("2026-01-03")
        q_call = OptionQuote(
            raw_symbol="BTC-2JAN26-100000-C",
            underlying="BTC",
            expiry_str="20260102",
            strike=100_000.0,
            option_type="C",
            bid_price=0.025,
            ask_price=0.027,
            mark_price=0.026,
            mark_iv=0.90,
            delta=0.25,
            index_price=95_000.0,
            timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
            expiration_timestamp=datetime(2026, 1, 2, 8, 0, tzinfo=UTC),
        )
        snap0 = OptionChainSnapshot("Deribit", "BTC", datetime(2026, 1, 1, 9, 0, tzinfo=UTC), [q_call])
        snap2 = OptionChainSnapshot("Deribit", "BTC", datetime(2026, 1, 3, 9, 0, tzinfo=UTC), [])
        close = pd.DataFrame({"BTC": [95_000.0, 90_000.0]}, index=pd.DatetimeIndex([d0, d2]))
        iv_rank = pd.Series([0.80, 0.0], index=close.index)
        atm_iv = pd.Series([0.90, 0.90], index=close.index)
        regime = pd.Series(["volatile", "normal"], index=close.index)
        delivery = pd.Series({d0: 95_000.0, d1: 110_000.0, d2: 90_000.0})

        cfg = load_config()
        cfg["tail"]["enabled"] = False
        cfg["wheel"]["sell_mode"] = "delta"
        cfg["wheel"]["min_sell_premium_btc"] = 0.001
        positions, _journal, _st, _wings = simulate_wheel_with_tail(
            [snap0, snap2], close, iv_rank, atm_iv, regime, cfg,
            delivery_prices=delivery, return_state=True,
        )
        # Day 0 卖出 Call；Day 2 补结算时按 Day 1 交割价 110k 判 ITM -> 转为持 USD（空 perp < 0）
        self.assertLess(float(positions.loc[d0, "BTC-2JAN26-100000-C"]), 0.0)
        self.assertIn(PERP_COL, positions.columns)
        self.assertLess(float(positions.loc[d2, PERP_COL]), 0.0)

    def test_collect_creation_dates_keeps_earliest_date(self) -> None:
        """多日快照同一合约的 creation_date 应保留最早值，避免周权被后日快照覆写误判为日权。"""
        from datetime import UTC, datetime

        from models.fees import is_daily_option_expiry_by_creation
        from models.symbols import OptionChainSnapshot, OptionQuote

        q_early = OptionQuote(
            raw_symbol="BTC-251210-90000-C", underlying="BTC", expiry_str="20251210",
            strike=90_000.0, option_type="C", mark_price=0.02,
            timestamp=datetime(2025, 12, 3, 9, 0, tzinfo=UTC), creation_date="2025-12-03",
        )
        q_late = OptionQuote(
            raw_symbol="BTC-251210-90000-C", underlying="BTC", expiry_str="20251210",
            strike=90_000.0, option_type="C", mark_price=0.01,
            timestamp=datetime(2025, 12, 9, 9, 0, tzinfo=UTC), creation_date="2025-12-09",
        )
        snaps = [
            OptionChainSnapshot("Synthetic", "BTC", datetime(2025, 12, 3, 9, 0, tzinfo=UTC), [q_early]),
            OptionChainSnapshot("Synthetic", "BTC", datetime(2025, 12, 9, 9, 0, tzinfo=UTC), [q_late]),
        ]
        collected = BacktestEngine._collect_creation_dates(snaps)
        self.assertEqual(collected["BTC-251210-90000-C"], "2025-12-03")
        self.assertFalse(is_daily_option_expiry_by_creation("20251210", collected["BTC-251210-90000-C"]))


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
