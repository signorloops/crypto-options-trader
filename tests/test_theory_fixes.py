"""理论修复回归测试（2026-07 审查）。

锁定三处修复：
  1. models/margin.py：span 压力乘数对 put/call 对称，分母必须是 |δ|——远 OTM
     short put 在下跌冲击下价格相对爆炸最大，旧实现（1−|δ|）方向算反。
  2. strategy/wheel.py：ITM 周 Call 结算平 perp 时，须为其余未到期 short Call
     保留 perp cover，否则残余 Call 变裸卖。
  3. strategy/tail_engine/lifecycle.py：无同向短腿但持 perp 多头时，P wing 张数按实际
     perp BTC 敞口匹配，不再回退固定 contracts_per_leg。

P0-1（2026-08 审查）：场景网格最深只到 -60% 会截断 inverse 短 Put 的
(1/S) 发散负债（short 90k + long 50k @100k：网格 1.0 BTC vs -80% 真实 2.0）。
delivery_risk_floor_btc 以闭式上确界兜底，并接入 estimate_portfolio_mm。

D-6（2026-12 硬伤审查 #1）：固定 −90% 到期情景对 7 天周权也适用、且 floor 用
K/S_min 恒多计 1 BTC/张，使 1 BTC 账户在默认 10% 预算下永远开不出仓（90 天 0 笔）。
深度改为持有期 k-sigma 缩放、floor 改为真实负债 (K−S_min)/S_min；旧口径可用
crash_min_shock = crash_max_shock = 0.9 复现（LEGACY_DEPTH_MC）。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.margin import (
    MarginConfig,
    ShortLegRef,
    _short_option_stress_mm,
    crash_floor_spot,
    crash_shock_pct,
    delivery_risk_floor_btc,
    estimate_portfolio_mm,
    estimate_span_lite_mm,
    scenario_shock_loss_btc,
    size_short_leg,
)
from models.option_math import option_payoff_btc
from models.perp import InversePerpSpec, btc_exposure_from_contracts
from models.symbols import OptionQuote
from strategy.lots import OPTION_CONTRACT_SIZE_BTC, open_synthetic_lot
from strategy.tail_engine.lifecycle import _wing_quantity_for_side
from strategy.wheel import ShortLeg, WheelConfig, WheelState
from strategy.wheel_lifecycle import _settle_expired_legs

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
LEGACY_DEPTH_MC = MarginConfig(crash_min_shock=0.9, crash_max_shock=0.9)


def _quote(symbol: str, strike: float, opt_type: str, mark: float, delta: float,
           expiry: str = "20260809") -> OptionQuote:
    return OptionQuote(
        symbol, "BTC", expiry, strike, opt_type,
        mark_price=mark, delta=delta, index_price=100_000, timestamp=NOW,
    )


class StressMultiplierSymmetryTest(unittest.TestCase):
    """修复 1：压力乘数分母为 |δ|，put/call 对称。"""

    def test_otm_put_matches_same_delta_call(self) -> None:
        put = _quote("BTC-260809-80000-P", 80_000, "P", 0.001, -0.10)
        call = _quote("BTC-260809-120000-C", 120_000, "C", 0.001, 0.10)
        mc = MarginConfig()

        mm_put = _short_option_stress_mm(put, 100_000, 1.0, mc)
        mm_call = _short_option_stress_mm(call, 100_000, 1.0, mc)

        self.assertAlmostEqual(
            mm_put, mm_call,
            msg="相同 |δ| 的 OTM put 与 call 压力乘数必须对称（危险方向互为镜像）",
        )

    def test_far_otm_put_gets_larger_multiplier_than_near_atm_put(self) -> None:
        far_otm = _quote("BTC-260809-70000-P", 70_000, "P", 0.001, -0.05)
        near_atm = _quote("BTC-260809-98000-P", 98_000, "P", 0.001, -0.50)
        mc = MarginConfig()

        mm_far = _short_option_stress_mm(far_otm, 100_000, 1.0, mc)
        mm_near = _short_option_stress_mm(near_atm, 100_000, 1.0, mc)

        self.assertGreater(
            mm_far, mm_near,
            "远 OTM put 在下跌冲击下价格相对爆炸更大，span 必须更高"
            "（旧实现方向相反，低估 4–40 倍）",
        )
        # 精确锁定乘数形式：1 + price_shock / |δ|
        expected_mult = 1.0 + mc.price_shock / 0.05
        vega_mult = min(1.0 + mc.vol_shock_up * (30.0 / 30.0), 3.0)
        expected = max(0.001 * expected_mult * vega_mult, 0.001 * 1.5) + mc.contingency_btc
        self.assertAlmostEqual(mm_far, expected)


class ItmCallCloseReservesCoverTest(unittest.TestCase):
    """修复 2：ITM 周 Call 结算不得把其余 short Call 的 perp cover 平掉。"""

    def test_close_leaves_cover_for_remaining_calls(self) -> None:
        # 90k 接管 1 张 Put → lot 1.0 BTC，perp 9000 张；rally 到 150k 后
        # perp BTC 敞口 = 0.6 < 到期周 Call 名义 0.7。旧逻辑全平 → 0.3 日 Call 变裸卖。
        weekly_call = _quote("BTC-260710-120000-C", 120_000, "C", 0.05, 0.9, expiry="20260710")
        daily_call = _quote("BTC-260713-140000-C", 140_000, "C", 0.01, 0.5, expiry="20260713")
        state = WheelState(
            shorts=[
                ShortLeg(weekly_call, 0.05, "weekly", "C", 0.7),
                ShortLeg(daily_call, 0.01, "daily", "C", 0.3),
            ],
            perp_contracts=9_000.0,
            basis_strike=90_000.0,
        )
        state.lots.append(open_synthetic_lot(
            source_put_symbol="BTC-260703-90000-P",
            settlement_event_id="settle:test",
            option_contracts=1.0,
            perp_instrument=SPEC.symbol,
            perp_contracts=9_000.0,
            perp_reference_price=90_000.0,
            basis_strike_usd=90_000.0,
        ))
        actions: list = []

        _settle_expired_legs(
            state,
            pd.Timestamp("2026-07-10 09:00:00"),
            150_000.0,
            WheelConfig(),
            SPEC,
            "2026-07-10",
            actions,
        )

        remaining_call_btc = 0.3 * OPTION_CONTRACT_SIZE_BTC
        self.assertGreater(state.perp_contracts, 0.0, "仍有未对冲 short Call 时 perp 不得全平")
        perp_btc = btc_exposure_from_contracts(state.perp_contracts, 150_000.0, SPEC)
        self.assertGreaterEqual(
            perp_btc, remaining_call_btc - 1e-12,
            f"剩余 perp 敞口 {perp_btc:.4f} BTC 必须覆盖残余 short Call {remaining_call_btc} BTC",
        )
        self.assertEqual(len(state.shorts), 1)
        self.assertEqual(state.shorts[0].option_type, "C")

    def test_full_close_when_no_remaining_calls(self) -> None:
        # 无其他 short Call：维持旧行为，ITM 结算后 perp 全平。
        weekly_call = _quote("BTC-260710-120000-C", 120_000, "C", 0.05, 0.9, expiry="20260710")
        state = WheelState(
            shorts=[ShortLeg(weekly_call, 0.05, "weekly", "C", 0.7)],
            perp_contracts=9_000.0,
            basis_strike=90_000.0,
        )
        actions: list = []

        _settle_expired_legs(
            state,
            pd.Timestamp("2026-07-10 09:00:00"),
            150_000.0,
            WheelConfig(),
            SPEC,
            "2026-07-10",
            actions,
        )

        self.assertEqual(state.perp_contracts, 0.0)


class WingQuantityMatchesPerpExposureTest(unittest.TestCase):
    """修复 3：仅持 perp 多头时 P wing 按实际敞口匹配。"""

    def test_perp_only_state_sizes_wing_by_exposure(self) -> None:
        state = WheelState(perp_contracts=30_000.0)  # 100k 时 = 3 BTC 敞口

        qty = _wing_quantity_for_side(state, "P", fallback=1.0, spot=100_000.0, spec=SPEC)

        self.assertAlmostEqual(qty, 3.0, "P wing 张数须等于 perp BTC 敞口，而非固定回退 1 张")

    def test_aggregate_short_leg_still_wins(self) -> None:
        put = _quote("BTC-260717-90000-P", 90_000, "P", 0.01, -0.25, expiry="20260717")
        state = WheelState(
            shorts=[ShortLeg(put, 0.01, "weekly", "P", 2.0)],
            perp_contracts=30_000.0,
        )

        qty = _wing_quantity_for_side(state, "P", fallback=1.0, spot=100_000.0, spec=SPEC)

        self.assertAlmostEqual(qty, 2.0, "有同向短腿时 wing 仍按聚合短腿匹配")

    def test_call_side_unaffected_by_perp(self) -> None:
        state = WheelState(perp_contracts=30_000.0)

        qty = _wing_quantity_for_side(state, "C", fallback=1.0, spot=100_000.0, spec=SPEC)

        self.assertAlmostEqual(qty, 1.0, "C 侧无短腿时仍回退配置张数")


_TS_P0 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)


def _p0_put(symbol: str, expiry: str, strike: float, mark: float, delta: float) -> OptionQuote:
    return OptionQuote(symbol, "BTC", expiry, strike, "P",
                       mark_price=mark, delta=delta, timestamp=_TS_P0)


class DeepCrashMarginFloorTest(unittest.TestCase):
    """P0-1 + D-6：inverse 短 Put 的崩盘负债按持有期崩盘点计价，且不得被低估。"""

    def test_crash_depth_scales_with_horizon_and_vol(self) -> None:
        mc = MarginConfig()

        def depth(expiry: str, iv: float | None = None) -> float:
            q = OptionQuote("X", "BTC", expiry, 90_000, "P", mark_price=0.01, mark_iv=iv, timestamp=_TS_P0)
            return crash_shock_pct([ShortLegRef(q, 1.0)], mc)

        d7, d21, d77 = depth("20260717"), depth("20260731"), depth("20260925")
        self.assertLess(d7, d21)
        self.assertLess(d21, d77)
        # 7 天 @ σ=80%、k=5：1 − exp(−5·0.8·√(7/365)) ≈ 0.425（≈ 2020-03 / 2021-05 周度最大跌幅）
        import math

        self.assertAlmostEqual(d7, 1.0 - math.exp(-5 * 0.8 * math.sqrt(7 / 365)), places=12)
        self.assertAlmostEqual(d7, 0.425, places=2)
        # 高 IV 的腿压力更深（σ = max(地板, mark_iv)）
        self.assertGreater(depth("20260717", iv=1.5), d7)
        # 1 天日权落在跳空下限；超长期限封顶在 crash_max_shock
        self.assertAlmostEqual(depth("20260711"), mc.crash_min_shock)
        self.assertAlmostEqual(depth("20271231"), mc.crash_max_shock)

    def test_legacy_fixed_depth_is_reproducible(self) -> None:
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        self.assertAlmostEqual(crash_shock_pct([ShortLegRef(short, 1.0)], LEGACY_DEPTH_MC), 0.9)

    def test_covered_short_put_mm_tracks_true_crash_liability(self) -> None:
        # 复现审计 finding：short 90k put + long 50k tail @ spot 100k。
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        tail = _p0_put("BTC-260925-50000-P", "20260925", 50_000, 0.005, -0.12)
        legs = [ShortLegRef(short, 1.0)]

        mc = MarginConfig()
        s_min = crash_floor_spot(legs, 100_000, mc)
        true_net = option_payoff_btc(s_min, 90_000, "P") - option_payoff_btc(s_min, 50_000, "P")
        mm = estimate_portfolio_mm(legs, spot=100_000, tail=tail, tail_contracts=1.0, mc=mc)
        self.assertGreaterEqual(mm, true_net - 1e-9, "MM 不得低于持有期崩盘点的真实净负债")

        # 旧固定 −90% 口径：floor = width/S_min = 40000/10000 = 4.0
        floor = delivery_risk_floor_btc(
            legs, spot=100_000, tail=tail, tail_contracts=1.0, mc=LEGACY_DEPTH_MC,
        )
        self.assertAlmostEqual(floor, 4.0, places=6)

    def test_uncovered_short_put_floor_counts_true_liability(self) -> None:
        # 无覆盖 short put 按崩盘点 S_min 的真实负债计价：qty×(K−S_min)/S_min
        # （不加 equity 截断——截断会让 force-reduce 的边际差分失效）
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        legs = [ShortLegRef(short, 1.0)]
        floor = delivery_risk_floor_btc(legs, spot=100_000)
        s_min = crash_floor_spot(legs, 100_000)
        self.assertAlmostEqual(floor, (90_000 - s_min) / s_min, places=6)

    def test_floor_respects_expiry_guard(self) -> None:
        # long put 先于 short 到期 → 不构成覆盖（与 _tail_covers_short_put 对齐）
        short = _p0_put("BTC-260925-90000-P", "20260925", 90_000, 0.01, -0.25)
        stale_tail = _p0_put("BTC-260731-50000-P", "20260731", 50_000, 0.005, -0.12)
        legs = [ShortLegRef(short, 1.0)]
        floor = delivery_risk_floor_btc(legs, spot=100_000, tail=stale_tail, tail_contracts=1.0)
        s_min = crash_floor_spot(legs, 100_000)
        self.assertAlmostEqual(floor, (90_000 - s_min) / s_min, places=6)

    def test_higher_strike_long_does_not_cover(self) -> None:
        short = _p0_put("BTC-260731-50000-P", "20260731", 50_000, 0.01, -0.25)
        bad_tail = _p0_put("BTC-260925-90000-P", "20260925", 90_000, 0.02, -0.30)
        legs = [ShortLegRef(short, 1.0)]
        floor = delivery_risk_floor_btc(legs, spot=100_000, tail=bad_tail, tail_contracts=1.0)
        s_min = crash_floor_spot(legs, 100_000)
        self.assertAlmostEqual(floor, max(50_000 - s_min, 0.0) / s_min, places=6)

    def test_scenario_grid_prices_the_horizon_crash_point(self) -> None:
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        legs = [ShortLegRef(short, 1.0)]
        loss = scenario_shock_loss_btc(legs, spot=100_000)
        s_min = crash_floor_spot(legs, 100_000)
        self.assertAlmostEqual(loss, option_payoff_btc(s_min, 90_000, "P"), places=9)
        # 旧口径网格最深 −90%：仍覆盖 −80% 真实负债
        legacy = scenario_shock_loss_btc(legs, spot=100_000, mc=LEGACY_DEPTH_MC)
        self.assertGreaterEqual(legacy, option_payoff_btc(20_000, 90_000, "P"))

    def test_sizing_gate_blocks_oversized_short(self) -> None:
        # 35% 压力预算下，无 tail 的 21 天 90k short put（崩盘点 ≈ −62%，负债 ≈1.35 BTC/张）
        # 定仓 ≈ 0.26 张，显著小于 1 张目标
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        size = size_short_leg(short, 100_000, [], mc=MarginConfig(), regime="normal")
        self.assertLessEqual(size, 0.35)
        self.assertGreater(size, 0.0)

    def test_sizing_respects_cover_exhaustion_kink(self) -> None:
        # 对抗复审 P0-1 复现：wing 0.1 张 + short 目标 1.0 张。floor 在
        # cover 耗尽处（0.1 张）有拐点，按 min_contracts 粒度采样会漏掉
        # uncovered 段斜率、放行超仓。修复后定仓必须保证「开仓后总 MM ≤ 上限」，
        # 且是可行的最大张数（再加一档 min_contracts 即越界）。
        wing = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.005, -0.20)
        short = _p0_put("BTC-260731-95000-P", "20260731", 95_000, 0.008, -0.30)
        mc = MarginConfig()
        size = size_short_leg(short, 100_000, [], mc=mc, tail=wing, tail_contracts=0.1)
        cap = mc.equity_btc * mc.max_mm_pct_for("normal")

        def mm_at(qty: float) -> float:
            return estimate_portfolio_mm(
                [ShortLegRef(short, qty)], spot=100_000, tail=wing, tail_contracts=0.1, mc=mc,
            )

        self.assertGreater(size, 0.1, "定仓应越过 cover 拐点（0.1 张）进入 uncovered 段")
        self.assertLessEqual(mm_at(size), cap + 1e-9, f"开仓后总 MM {mm_at(size):.4f} 不得超上限")
        self.assertGreater(mm_at(size + mc.min_contracts), cap, "应是可行的最大张数")

    def test_sizing_does_not_starve_adequately_covered_leg(self) -> None:
        # cover 充足（tail 张数 ≥ 目标）时不应被 floor 饿死
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.008, -0.30)
        cover = _p0_put("BTC-260731-89000-P", "20260731", 89_000, 0.004, -0.18)
        size = size_short_leg(
            short, 100_000, [], mc=MarginConfig(), tail=cover, tail_contracts=1.0,
        )
        self.assertGreater(size, 0.5)

    def test_estimate_portfolio_mm_wires_delivery_floor(self) -> None:
        # 钉死 estimate_portfolio_mm 对 delivery floor 的接线：floor 被替换为远大于
        # span/shock 的值时，返回值必须等于它（max 不再含 floor 即红）。
        from unittest.mock import patch

        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        legs = [ShortLegRef(short, 1.0)]
        with patch("models.margin.delivery_risk_floor_btc", return_value=123.0):
            mm = estimate_portfolio_mm(legs, spot=100_000, mc=MarginConfig())
        self.assertEqual(mm, 123.0)

    def test_floor_dominates_when_long_put_cannot_pair(self) -> None:
        # 更高行权价的 long put：场景网格按净 payoff 给满额对冲（净多头 → 0 损失），
        # floor 只认 1:1 低行权价配对 → 视作裸腿。组合 MM 取 floor（结构性保守）。
        short = _p0_put("BTC-260731-50000-P", "20260731", 50_000, 0.0001, -0.001)
        high = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.02, -0.30)
        legs = [ShortLegRef(short, 1.0)]
        mc = MarginConfig()
        shock = scenario_shock_loss_btc(legs, spot=100_000, tail=high, tail_contracts=1.0, mc=mc)
        floor = delivery_risk_floor_btc(legs, spot=100_000, tail=high, tail_contracts=1.0, mc=mc)
        self.assertEqual(shock, 0.0)
        self.assertGreater(floor, 0.0)
        mm = estimate_portfolio_mm(legs, spot=100_000, tail=high, tail_contracts=1.0, mc=mc)
        self.assertAlmostEqual(mm, max(floor, estimate_span_lite_mm(
            legs, spot=100_000, tail=high, tail_contracts=1.0, mc=mc,
        )))

if __name__ == "__main__":
    unittest.main()
