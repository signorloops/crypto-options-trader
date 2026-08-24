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
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.margin import (
    DEFAULT_SPOT_SHOCKS,
    MarginConfig,
    ShortLegRef,
    _short_option_stress_mm,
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
    """P0-1：inverse 短 Put 深崩负债不得被 -60% 场景网格截断。"""

    def test_spot_shocks_reach_beyond_minus_60(self) -> None:
        self.assertLessEqual(min(DEFAULT_SPOT_SHOCKS), -0.75)
        self.assertIn(-0.90, DEFAULT_SPOT_SHOCKS)

    def test_covered_short_put_mm_tracks_true_deep_crash_liability(self) -> None:
        # 复现审计 finding：short 90k put + long 50k tail @ spot 100k。
        # -60% 场景截断时估算 1.00 BTC；真实净负债 -75% 为 1.60、-80% 为 2.00。
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        tail = _p0_put("BTC-260925-50000-P", "20260925", 50_000, 0.005, -0.12)

        mm = estimate_portfolio_mm(
            [ShortLegRef(short, 1.0)], spot=100_000,
            tail=tail, tail_contracts=1.0, mc=MarginConfig(),
        )
        true_75 = (90_000 - 50_000) / 25_000  # 1.6 BTC（width/S，long 腿 25k 仍有价）
        self.assertGreaterEqual(
            mm, true_75 * 0.95,
            f"深崩 MM 不得显著低于 -75% 真实净负债 {true_75:.2f}（实际 {mm:.3f}）",
        )
        # delivery floor 闭式上确界 = width / S_min = 40000/10000 = 4.0（S_min=-90% 场景）
        floor = delivery_risk_floor_btc(
            [ShortLegRef(short, 1.0)], spot=100_000, tail=tail, tail_contracts=1.0,
        )
        self.assertAlmostEqual(floor, 4.0, places=6)

    def test_uncovered_short_put_floor_counts_divergent_liability(self) -> None:
        # 无覆盖 short put 按场景最深点 S_min 的发散负债计价：qty×K/S_min
        # （不加 equity 截断——截断会让 force-reduce 的边际差分失效）
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        floor = delivery_risk_floor_btc([ShortLegRef(short, 1.0)], spot=100_000)
        s_min = 100_000 * (1.0 + min(DEFAULT_SPOT_SHOCKS))
        self.assertAlmostEqual(floor, 90_000 / s_min, places=6)

    def test_floor_respects_expiry_guard(self) -> None:
        # long put 先于 short 到期 → 不构成覆盖（与 _tail_covers_short_put 对齐）
        short = _p0_put("BTC-260925-90000-P", "20260925", 90_000, 0.01, -0.25)
        stale_tail = _p0_put("BTC-260731-50000-P", "20260731", 50_000, 0.005, -0.12)
        floor = delivery_risk_floor_btc(
            [ShortLegRef(short, 1.0)], spot=100_000, tail=stale_tail, tail_contracts=1.0,
        )
        s_min = 100_000 * (1.0 + min(DEFAULT_SPOT_SHOCKS))
        self.assertAlmostEqual(floor, 90_000 / s_min, places=6)

    def test_higher_strike_long_does_not_cover(self) -> None:
        short = _p0_put("BTC-260731-50000-P", "20260731", 50_000, 0.01, -0.25)
        bad_tail = _p0_put("BTC-260925-90000-P", "20260925", 90_000, 0.02, -0.30)
        floor = delivery_risk_floor_btc(
            [ShortLegRef(short, 1.0)], spot=100_000, tail=bad_tail, tail_contracts=1.0,
        )
        s_min = 100_000 * (1.0 + min(DEFAULT_SPOT_SHOCKS))
        self.assertAlmostEqual(floor, 50_000 / s_min, places=6)

    def test_scenario_grid_now_prices_minus_80(self) -> None:
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        loss = scenario_shock_loss_btc([ShortLegRef(short, 1.0)], spot=100_000)
        true_80 = option_payoff_btc(20_000, 90_000, "P")  # 3.5 BTC
        self.assertGreaterEqual(loss, true_80 * 0.99)

    def test_sizing_gate_blocks_oversized_short(self) -> None:
        # 10% new-risk 上限下，无 tail 的 90k short put 定仓应显著小于 1 张
        # （floor=equity 时 unit_mm=1.0 → max_by_margin = 0.1/1.0 = 0.1）
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.01, -0.25)
        size = size_short_leg(short, 100_000, [], mc=MarginConfig(), regime="normal")
        self.assertLessEqual(size, 0.35)
        self.assertGreaterEqual(size, 0.0)

    def test_sizing_respects_cover_exhaustion_kink(self) -> None:
        # 对抗复审 P0-1 复现：wing 0.1 张 + short 目标 1.0 张。floor 在
        # cover 耗尽处（0.1 张）有拐点，按 min_contracts 粒度采样会漏掉
        # uncovered 段斜率、放行超仓。修复后定仓必须保证「开仓后总 MM ≤ 上限」。
        wing = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.005, -0.20)
        short = _p0_put("BTC-260731-95000-P", "20260731", 95_000, 0.008, -0.30)
        mc = MarginConfig()  # 默认 10% new-risk 上限
        size = size_short_leg(short, 100_000, [], mc=mc, tail=wing, tail_contracts=0.1)
        resulting_mm = estimate_portfolio_mm(
            [ShortLegRef(short, size)], spot=100_000,
            tail=wing, tail_contracts=0.1, mc=mc,
        )
        self.assertLessEqual(
            resulting_mm,
            mc.equity_btc * mc.max_mm_pct_for("normal") + 1e-9,
            f"开仓后总 MM {resulting_mm:.4f} 不得超 new_risk 上限",
        )
        # 该组合下任何正仓位都超 cap，正确答案是拒开
        self.assertEqual(size, 0.0)

    def test_sizing_does_not_starve_adequately_covered_leg(self) -> None:
        # cover 充足（tail 张数 ≥ 目标）时不应被 floor 饿死
        short = _p0_put("BTC-260731-90000-P", "20260731", 90_000, 0.008, -0.30)
        cover = _p0_put("BTC-260731-89000-P", "20260731", 89_000, 0.004, -0.18)
        size = size_short_leg(
            short, 100_000, [], mc=MarginConfig(), tail=cover, tail_contracts=1.0,
        )
        self.assertGreater(size, 0.5)

    def test_estimate_portfolio_mm_returns_floor_when_floor_dominates(self) -> None:
        # 钉死 estimate_portfolio_mm 对 delivery floor 的接线：构造 floor 唯一
        # 主导的组合。裸 short put：floor = K/S_min，最深场景网格 shock =
        # (K−S_min)/S_min = floor − 1，两者只在 S_min 处差 1 BTC/张——要让
        # floor 压倒 shock，选贴近 S_min（spot 100k × −90% = 10k）的行权价：
        # K=10.5k 时 shock 仅 0.05（浅崩全 OTM），floor=1.05（S→0 发散上确界），
        # mark 取 0.0001 让 span ~0.011。三者中 floor 严格最大且 >10 倍于
        # 其余分量；若接线突变（max 不再含 floor / floor 计算回归），
        # 返回值掉回 span|shock 量级，本测试必红。
        short = _p0_put("BTC-260731-10500-P", "20260731", 10_500, 0.0001, -0.001)
        legs = [ShortLegRef(short, 1.0)]
        mc = MarginConfig()

        span = estimate_span_lite_mm(legs, spot=100_000, mc=mc)
        shock = scenario_shock_loss_btc(legs, spot=100_000)
        floor = delivery_risk_floor_btc(legs, spot=100_000)
        # 前置条件：floor 严格大于 span 与 shock，且差距显著（>10 倍）——
        # 保证「返回值 == floor」确实由 floor 分支主导。
        self.assertGreater(floor, span * 10.0, f"构造失败：floor {floor} 未压倒 span {span}")
        self.assertGreater(floor, shock * 10.0, f"构造失败：floor {floor} 未压倒 shock {shock}")

        mm = estimate_portfolio_mm(legs, spot=100_000, mc=mc)
        self.assertAlmostEqual(
            mm, floor, places=9,
            msg=f"floor 主导时组合 MM 必须等于 delivery floor {floor}（实际 {mm}）",
        )
        # 与弱化实现的区分度：返回值必须显著高于 span/shock 的较大者
        self.assertGreater(mm, max(span, shock) * 1.5)


if __name__ == "__main__":
    unittest.main()
