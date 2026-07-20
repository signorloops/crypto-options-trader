"""理论修复回归测试（2026-07 审查）。

锁定三处修复：
  1. models/margin.py：span 压力乘数对 put/call 对称，分母必须是 |δ|——远 OTM
     short put 在下跌冲击下价格相对爆炸最大，旧实现（1−|δ|）方向算反。
  2. strategy/wheel.py：ITM 周 Call 结算平 perp 时，须为其余未到期 short Call
     保留 perp cover，否则残余 Call 变裸卖。
  3. step3_substrat.py：无同向短腿但持 perp 多头时，P wing 张数按实际 perp BTC
     敞口匹配，不再回退固定 contracts_per_leg。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

import pandas as pd

from models.margin import MarginConfig, _short_option_stress_mm
from models.perp import InversePerpSpec, btc_exposure_from_contracts
from models.symbols import OptionQuote
from step3_substrat import _wing_quantity_for_side
from strategy.lots import OPTION_CONTRACT_SIZE_BTC, open_synthetic_lot
from strategy.wheel import ShortLeg, WheelConfig, WheelState, _settle_expired_legs

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)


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


if __name__ == "__main__":
    unittest.main()
