"""理论/数学审查修复回归（docs/AI_AGENT_HANDOFF.md §0.23）。

#1 合成生成器零 edge 与鞅性；#3 regime 涨跌按自身波动标准化；#5 tick 感知滑点；
#6 historical 包 spot 时刻对齐（防前视）；#7 ES/最差日/偏度；#8 walk-forward 训练段选参；
以及 legacy 状态（多头 perp 合成 lot）的安全降级。BTC 本位 Wheel 本身的不变量见
test_wheel_settlement_phases / test_call_cover_capacity / test_quantity_conservation /
test_default_operating_point。
"""

from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from backtest.engine import BacktestEngine
from backtest.metrics import attach_usd_nav, build_performance_report
from backtest.walk_forward import (
    apply_param_overrides,
    objective_score,
    param_combinations,
    run_walk_forward,
)
from config.loader import load_config
from config.schema import ConfigError, validate
from data.historical import HistoricalMarketBundle, SpotAlignmentError, validate_spot_alignment
from execution.strategy_state import strategy_from_dict
from models.fees import option_tick_btc
from models.symbols import OptionChainSnapshot, OptionQuote
from step1_data import expected_mean_variance, generate_synthetic_option_chain, simulate_garch_returns
from strategy.regime import detect_regime
from strategy.wheel import WheelPhase

GARCH = dict(daily_vol=0.03, garch_alpha=0.10, garch_beta=0.87, jump_prob=0.01, jump_mean=-0.10, jump_std=0.06)


class SyntheticGeneratorZeroEdgeTest(unittest.TestCase):
    """#1：vrp=0 时 IV 是条件方差的无偏预测、价格是鞅——卖方 edge 只来自显式 vrp。"""

    @classmethod
    def setUpClass(cls) -> None:
        horizon = 7
        gaps, growth = [], []
        for seed in range(300):
            log_ret, sigma2 = simulate_garch_returns(400, np.random.default_rng(seed), tail_df=3.0, **GARCH)
            forecast = np.asarray(expected_mean_variance(sigma2[1:401], horizon, **GARCH))
            realized = pd.Series(log_ret**2).rolling(horizon).sum().shift(-horizon).to_numpy() / horizon
            mask = ~np.isnan(realized)
            gaps.append((forecast[mask] - realized[mask]) * 365)
            growth.append(np.exp(log_ret).mean())
        cls.gap = float(np.concatenate(gaps).mean())
        cls.growth = float(np.mean(growth))

    def test_variance_premium_is_near_zero(self) -> None:
        annual_var = GARCH["daily_vol"] ** 2 * 365
        # 旧生成器（IV=EWMA、常波动）白送 ~13% 方差；重尾估计量噪声下 5% 守门
        self.assertLess(abs(self.gap), 0.05 * annual_var, f"vrp=0 方差溢价 {self.gap:+.4f}")

    def test_price_is_martingale(self) -> None:
        self.assertAlmostEqual(self.growth, 1.0, delta=5e-4)

    def test_volatility_clusters_after_shocks(self) -> None:
        log_ret, sigma2 = simulate_garch_returns(4000, np.random.default_rng(1), tail_df=3.0, **GARCH)
        big = np.abs(log_ret) > 3 * GARCH["daily_vol"]
        self.assertGreater(sigma2[1:][big].mean(), 1.5 * sigma2.mean(), "大波动后条件方差应显著抬升")

    def test_snapshot_is_at_decision_hour_with_fixed_end_date(self) -> None:
        close_a, snaps_a = generate_synthetic_option_chain(trading_days=5, seed=3)
        close_b, _ = generate_synthetic_option_chain(trading_days=5, seed=3)
        pd.testing.assert_frame_equal(close_a, close_b)
        self.assertEqual(str(close_a.index[-1].date()), "2026-01-01", "结束日固定，不随运行日期漂移")
        self.assertEqual(snaps_a[0].timestamp.hour, 9)

    def test_option_tick_tiers(self) -> None:
        self.assertEqual(option_tick_btc(0.004), 0.0001)
        self.assertEqual(option_tick_btc(0.02), 0.0005)


class RegimeSigmaRuleTest(unittest.TestCase):
    """#3：单日涨跌按此前 20 日波动标准化——高波动期的 3% 不再算「急剧」。"""

    def test_move_threshold_scales_with_trailing_vol(self) -> None:
        idx = pd.date_range("2026-01-01", periods=60)
        rng = np.random.default_rng(0)
        calm = 100 * np.exp(np.cumsum(rng.normal(0, 0.005, 60)))
        wild = 100 * np.exp(np.cumsum(rng.normal(0, 0.05, 60)))
        for path in (calm, wild):
            path[-1] = path[-2] * 1.03  # 最后一天 +3%
        iv = pd.Series(0.5, index=idx)
        rank = pd.Series(0.5, index=idx)

        def last(path):
            return detect_regime(pd.Series(path, index=idx), iv, rank, rv_spike_ratio=1e9).iloc[-1]

        self.assertEqual(last(calm), "volatile", "日波动 0.5% 时 +3% 是 6σ")
        self.assertEqual(last(wild), "normal", "日波动 5% 时 +3% 不足 1σ")

    def test_legacy_absolute_threshold_still_honoured(self) -> None:
        idx = pd.date_range("2026-01-01", periods=30)
        close = pd.Series(100.0 * np.exp(np.cumsum(np.full(30, 0.0))), index=idx)
        close.iloc[-1] = close.iloc[-2] * 1.04
        flat = pd.Series(0.5, index=idx)
        regime = detect_regime(close, flat, flat, move_sigmas=1e9, daily_return_pct=0.03, rv_spike_ratio=1e9)
        self.assertEqual(regime.iloc[-1], "volatile")


class TickAwareSlippageTest(unittest.TestCase):
    """#5：便宜期权的成交价至少差 N 个 tick，而不是 mark 的 2%。"""

    def _engine(self, ticks: float) -> BacktestEngine:
        return BacktestEngine({"backtest": {"option_slippage_pct": 0.02, "option_slippage_ticks": ticks}})

    def test_cheap_option_pays_at_least_one_tick(self) -> None:
        engine = self._engine(1.0)
        self.assertAlmostEqual(engine._trade_price(0.002, -1.0), 0.002 - 0.0001)
        self.assertAlmostEqual(engine._trade_price(0.002, +1.0), 0.002 + 0.0001)

    def test_expensive_option_uses_pct_when_larger(self) -> None:
        engine = self._engine(1.0)
        self.assertAlmostEqual(engine._trade_price(0.10, -1.0), 0.10 * 0.98)

    def test_zero_ticks_restores_pct_only(self) -> None:
        self.assertAlmostEqual(self._engine(0.0)._trade_price(0.002, -1.0), 0.002 * 0.98)


def _bundle(close_values: list[float], index_prices: list[float]) -> HistoricalMarketBundle:
    idx = pd.date_range("2026-03-01", periods=len(close_values))
    snaps = []
    for day, index_price in zip(idx, index_prices, strict=True):
        ts = datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC)
        q = OptionQuote("BTC-260401-90000-P", "BTC", "20260401", 90_000, "P",
                        mark_price=0.01, delta=-0.2, index_price=index_price, timestamp=ts)
        snaps.append(OptionChainSnapshot("test", "BTC", ts, [q]))
    return HistoricalMarketBundle(underlying_close=pd.DataFrame({"BTC": close_values}, index=idx), snapshots=snaps)


class SpotAlignmentTest(unittest.TestCase):
    """#6：underlying_close 必须是决策时刻价格；日 K 收盘（+15h）应被拒绝。"""

    def test_aligned_bundle_passes(self) -> None:
        stats = validate_spot_alignment(_bundle([100_000, 101_000, 99_000], [100_100, 100_900, 99_050]))
        self.assertEqual(stats["days"], 3)
        self.assertLess(stats["median"], 0.01)

    def test_end_of_day_close_is_rejected(self) -> None:
        # 收盘价系统性偏离决策时刻指数价 ~2.5%（15 小时漂移量级）
        bundle = _bundle([102_500, 98_000, 103_000], [100_000, 100_500, 100_400])
        with self.assertRaises(SpotAlignmentError):
            validate_spot_alignment(bundle)

    def test_single_outlier_day_is_rejected(self) -> None:
        bundle = _bundle([100_000, 100_000, 110_000], [100_000, 100_000, 100_000])
        with self.assertRaises(SpotAlignmentError):
            validate_spot_alignment(bundle)


class TailMetricsTest(unittest.TestCase):
    """#7：ES / 最差日 / 偏度——卖波动策略不能只看 VaR 与 Sharpe。"""

    def test_es_is_mean_beyond_var(self) -> None:
        idx = pd.date_range("2026-01-01", periods=101)
        rets = [0.0] + [0.001] * 95 + [-0.05, -0.04, -0.03, -0.02, -0.01]
        equity = np.cumprod(1 + np.array(rets))
        spot = pd.Series(100_000.0, index=idx)
        pnl = pd.DataFrame({
            "equity_btc": equity, "strategy_return": rets,
            "cumulative_pnl": equity - 1.0, "cumulative_return": equity - 1.0,
        }, index=idx)
        report = build_performance_report(attach_usd_nav(pnl, spot), spot, data_source="research")
        self.assertLessEqual(report.es_5_btc, report.tail_loss_btc, "ES ≤ VaR（更差）")
        self.assertAlmostEqual(report.worst_day_btc, -0.05, places=9)
        self.assertLess(report.skew_btc, 0.0)
        for key in ("es_5_btc", "es_1_btc", "worst_day_btc", "skew_btc", "calmar_btc"):
            self.assertIn(key, report.as_dict())


class WalkForwardParamGridTest(unittest.TestCase):
    """#8：训练段选参、test 段样本外评估。"""

    def test_grid_combinations_are_deterministic(self) -> None:
        combos = param_combinations({"wheel.put_delta": [0.1, 0.2], "wheel.call_delta": [0.3]})
        self.assertEqual(combos, [
            {"wheel.call_delta": 0.3, "wheel.put_delta": 0.1},
            {"wheel.call_delta": 0.3, "wheel.put_delta": 0.2},
        ])
        self.assertEqual(param_combinations({}), [{}])

    def test_overrides_do_not_mutate_base_config(self) -> None:
        base = {"wheel": {"call_delta": 0.25}}
        out = apply_param_overrides(base, {"wheel.call_delta": 0.15})
        self.assertEqual(out["wheel"]["call_delta"], 0.15)
        self.assertEqual(base["wheel"]["call_delta"], 0.25)

    def test_empty_report_never_selected(self) -> None:
        empty = build_performance_report(pd.DataFrame(), pd.Series(dtype=float))
        self.assertEqual(objective_score(empty, "sharpe_btc"), float("-inf"))

    def test_schema_rejects_non_numeric_grid_keys(self) -> None:
        def check(grid) -> None:
            cfg = copy.deepcopy(load_config())
            cfg["walk_forward"]["param_grid"] = grid
            validate(cfg)

        check({"wheel.call_delta": [0.15, 0.25]})
        for bad in (
            {"wheel.sell_mode": ["premium"]},
            {"wheel.call_delta": []},
            {"nope.key": [1]},
            {"wheel.call_delta": [-1.0]},
            ["wheel.call_delta"],
        ):
            with self.assertRaises(ConfigError, msg=str(bad)):
                check(bad)

    def test_selected_params_recorded_per_fold(self) -> None:
        close, snaps = generate_synthetic_option_chain(trading_days=40, seed=11)
        bundle = HistoricalMarketBundle(
            underlying_close=close, snapshots=snaps, delivery_prices=close.iloc[:, 0], source="synthetic",
        )
        cfg = copy.deepcopy(load_config())
        cfg["backtest"]["allow_delivery_price_proxy"] = True
        cfg["walk_forward"] = {
            "train_days": 20, "test_days": 10, "step_days": 10,
            "param_grid": {"wheel.call_delta": [0.15, 0.25]}, "objective": "total_return_btc",
        }
        result = run_walk_forward(bundle, cfg)
        selected = result.metadata["selected_params"]
        self.assertEqual(len(selected), result.metadata["n_folds"])
        for combo in selected:
            self.assertIn(combo["wheel.call_delta"], (0.15, 0.25))
        self.assertIn("params", result.summary_frame().columns)


class LegacyStateDowngradeTest(unittest.TestCase):
    """旧版（多头 perp 合成 BTC lot、long_perp 相位）状态读入时安全降级。"""

    def test_legacy_lot_dropped_and_phase_resynced(self) -> None:
        blob = {
            "phase": "long_perp",
            "shorts": [],
            "perp_contracts": 0.0,
            "basis_strike": 90_000.0,
            "lots": [{
                "lot_id": "old", "source_put_symbol": "BTC-260717-90000-P",
                "remaining_synthetic_btc": 1.0, "matched_short_call_btc": 0.0,
            }],
        }
        st, _ = strategy_from_dict(blob)
        self.assertEqual(st.lots, [])
        self.assertEqual(st.phase, WheelPhase.CASH)


if __name__ == "__main__":
    unittest.main()
