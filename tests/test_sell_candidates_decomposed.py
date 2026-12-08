"""C16 拆分测试：卖出选腿的三个纯过滤器各自独立验证。

- `_filter_by_iv`：IV 档位门控（iv_rank >= iv_rank_min，NaN fail-closed）。
- `_filter_by_trend`：趋势逆风腿过滤（上涨弃 Call、下跌弃 Put；仅 volatile 生效）。
- `_filter_by_premium`：权利金门槛过滤（卖价 bid 优先回退 mark；delta 模式不卡）。

另含 run_wheel_day 端到端接线测试：三个门分别阻断/放行对应开仓路径。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import ClassVar

import pandas as pd

from models.margin import MarginConfig
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.wheel import (
    WheelConfig,
    WheelPhase,
    WheelState,
    _filter_by_iv,
    _filter_by_premium,
    _filter_by_trend,
    _iv_rank_gate,
    _sell_candidates,
    _SellContext,
    run_wheel_day,
)

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
SPOT = 100_000.0


def _quote(
    symbol: str,
    strike: float,
    option_type: str,
    *,
    mark: float = 0.02,
    delta: float | None = 0.25,
    bid: float | None = None,
) -> OptionQuote:
    delta = -abs(delta) if option_type == "P" else abs(delta)
    return OptionQuote(
        symbol, "BTC", "20260109", strike, option_type,
        bid_price=bid, mark_price=mark, delta=delta,
        index_price=SPOT, timestamp=NOW,
    )


def _context(*, iv_rank: float = 0.5, iv_rank_min: float = 0.30) -> _SellContext:
    """最小可用的 IV 门控上下文（其他过滤器不依赖其余字段）。"""
    return _SellContext(
        state=WheelState(),
        snapshot=OptionChainSnapshot("test", "BTC", NOW, []),
        spot=SPOT,
        config=WheelConfig(iv_rank_min=iv_rank_min),
        regime="volatile",
        trend="range",
        tenor_bias="both",
        min_premium=0.01,
        iv_multiplier=1.0,
        sell_mode="premium",
        tail=None,
        tail_contracts=0.0,
        perp_spec=SPEC,
        margin=MarginConfig(),
        date_string="2026-01-02",
        actions=[],
        iv_rank=iv_rank,
    )


class FilterByIvTest(unittest.TestCase):
    """IV 档位门控：边界等值放行（>=），低于/NaN 阻断。"""

    def test_boundary_equal_passes(self) -> None:
        self.assertTrue(_iv_rank_gate(0.30, 0.30))

    def test_just_below_min_blocks(self) -> None:
        self.assertFalse(_iv_rank_gate(0.2999, 0.30))

    def test_above_min_passes(self) -> None:
        self.assertTrue(_iv_rank_gate(0.50, 0.30))

    def test_nan_fails_closed_even_with_zero_min(self) -> None:
        # 回归锚点：nan >= min 为 False，缺失信号必须阻断开仓（iv_rank_min=0 也不例外）
        self.assertFalse(_iv_rank_gate(float("nan"), 0.0))

    def test_context_wiring_boundary(self) -> None:
        self.assertTrue(_filter_by_iv(_context(iv_rank=0.30, iv_rank_min=0.30)))
        self.assertFalse(_filter_by_iv(_context(iv_rank=0.29, iv_rank_min=0.30)))
        self.assertFalse(_filter_by_iv(_context(iv_rank=float("nan"), iv_rank_min=0.30)))


class FilterByTrendTest(unittest.TestCase):
    """趋势逆风腿过滤：up 弃 C、down 弃 P、range 全放行、normal regime 不过滤。"""

    CANDS: ClassVar[list[tuple[str, str]]] = [
        ("P", "weekly"), ("C", "weekly"), ("P", "daily"), ("C", "daily"),
    ]

    def test_up_trend_drops_all_calls(self) -> None:
        self.assertEqual(
            _filter_by_trend(self.CANDS, "up"),
            [("P", "weekly"), ("P", "daily")],
        )

    def test_down_trend_drops_all_puts(self) -> None:
        self.assertEqual(
            _filter_by_trend(self.CANDS, "down"),
            [("C", "weekly"), ("C", "daily")],
        )

    def test_range_keeps_all_in_order(self) -> None:
        self.assertEqual(_filter_by_trend(self.CANDS, "range"), self.CANDS)

    def test_normal_regime_never_filters(self) -> None:
        # 与 _sell_candidates 非 volatile 早返回路径一致：normal 下趋势不过滤
        for trend in ("up", "down", "range"):
            self.assertEqual(_filter_by_trend(self.CANDS, trend, regime="normal"), self.CANDS)

    def test_empty_input_returns_empty(self) -> None:
        self.assertEqual(_filter_by_trend([], "up"), [])

    def test_idempotent_after_sell_candidates(self) -> None:
        # _sell_candidates 在 volatile 内已做同向过滤；再过一道 _filter_by_trend 必须是 no-op
        base = _sell_candidates(WheelPhase.CASH, "volatile", "up")
        self.assertEqual(
            _filter_by_trend(base, "up", regime="volatile"), base,
        )


class FilterByPremiumTest(unittest.TestCase):
    """权利金门槛过滤：卖价 bid 优先、回退 mark；等值放行；delta 模式不卡。"""

    def test_bid_price_takes_priority(self) -> None:
        # bid 0.012 达标即使 mark 更低：卖方实际收到的是 bid
        q = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.005, delta=0.25, bid=0.012)
        self.assertTrue(_filter_by_premium(q, 0.01))

    def test_mark_fallback_below_min_fails(self) -> None:
        q = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.008, delta=0.25, bid=None)
        self.assertFalse(_filter_by_premium(q, 0.01))

    def test_boundary_equal_passes(self) -> None:
        q = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.01, delta=0.25)
        self.assertTrue(_filter_by_premium(q, 0.01))

    def test_none_quote_fails(self) -> None:
        self.assertFalse(_filter_by_premium(None, 0.01))

    def test_zero_or_negative_bid_falls_back_to_mark(self) -> None:
        # calendar._premium 语义：bid <= 0 视为无效盘口，回退 mark
        thin_ok = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.02, bid=0.0)
        thin_low = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.005, bid=0.0)
        self.assertTrue(_filter_by_premium(thin_ok, 0.01))
        self.assertFalse(_filter_by_premium(thin_low, 0.01))

    def test_delta_mode_skips_premium_gate(self) -> None:
        # 与 calendar._pick_from_pool 的 delta 模式保持一致：不在选腿时卡权利金
        q = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.001, delta=0.25)
        self.assertTrue(_filter_by_premium(q, 0.01, mode="delta"))


def _usd_state() -> WheelState:
    """持 90,000 USD（空 perp 9000 张）：BTC 本位下 1 张 90k Put 的覆盖。"""
    return WheelState(phase=WheelPhase.HOLD_USD, perp_contracts=-9_000.0, basis_strike=90_000.0)


class SellWiringTest(unittest.TestCase):
    """run_wheel_day 端到端接线：三个门各自阻断/放行对应开仓。"""

    @staticmethod
    def _cfg(**overrides) -> WheelConfig:
        params = dict(
            iv_rank_min=0.30,
            min_sell_premium_btc=0.01,
            max_entry_spread_pct=None,
            perp_spec=SPEC,
            margin=MarginConfig(
                max_mm_pct_volatile=100.0,
                new_risk_limit_volatile=100.0,
                min_contracts=0.1,
                contracts_per_leg=1.0,
            ),
        )
        params.update(overrides)
        return WheelConfig(**params)

    def test_iv_gate_blocks_below_min_and_passes_at_boundary(self) -> None:
        quote = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.02, delta=0.25)
        snap = OptionChainSnapshot("test", "BTC", NOW, [quote])
        cfg = self._cfg()

        blocked, _, _ = run_wheel_day(
            _usd_state(), pd.Timestamp("2026-01-02 09:00:00"), snap, SPOT, 0.29, cfg,
            regime="volatile", atm_iv=0.5,
        )
        self.assertEqual(blocked.shorts, [], msg="iv_rank 低于档位不得开仓")

        opened, _, _ = run_wheel_day(
            _usd_state(), pd.Timestamp("2026-01-02 09:00:00"), snap, SPOT, 0.30, cfg,
            regime="volatile", atm_iv=0.5,
        )
        self.assertEqual(len(opened.shorts), 1, msg="iv_rank 等于下限应放行")

    def test_nan_iv_rank_blocks_open(self) -> None:
        quote = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.02, delta=0.25)
        snap = OptionChainSnapshot("test", "BTC", NOW, [quote])
        state, _, _ = run_wheel_day(
            WheelState(), pd.Timestamp("2026-01-02 09:00:00"), snap, SPOT, float("nan"),
            self._cfg(iv_rank_min=0.0), regime="volatile", atm_iv=0.5,
        )
        self.assertEqual(state.shorts, [])

    def test_up_trend_blocks_call_leg(self) -> None:
        call = _quote("BTC-260109-100000-C", 100_000, "C", mark=0.02, delta=0.25)
        snap = OptionChainSnapshot("test", "BTC", NOW, [call])
        cfg = self._cfg()

        def run(history: pd.Series | None) -> list[str]:
            state = WheelState()  # 全币账户：Call 由余币覆盖
            state, _, _ = run_wheel_day(
                state, pd.Timestamp("2026-01-02 09:00:00"), snap, SPOT, 0.8, cfg,
                regime="volatile", atm_iv=0.5, price_history=history,
            )
            return [s.option_type for s in state.shorts]

        up = pd.Series([100_000.0] * 9 + [105_000.0])  # +5% ≥ +4% 阈值
        self.assertNotIn("C", run(up), msg="上涨趋势不得追空 Call")
        self.assertIn("C", run(None), msg="无趋势（range）时 Call 可正常开仓")

    def test_premium_floor_blocks_low_premium_at_threshold(self) -> None:
        low = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.005, delta=0.25)
        at_min = _quote("BTC-260109-90000-P", 90_000, "P", mark=0.01, delta=0.25)
        cfg = self._cfg(min_sell_premium_btc=0.01)

        def opened_types(quote: OptionQuote) -> list[str]:
            snap = OptionChainSnapshot("test", "BTC", NOW, [quote])
            state, _, _ = run_wheel_day(
                _usd_state(), pd.Timestamp("2026-01-02 09:00:00"), snap, SPOT, 0.5, cfg,
                regime="volatile", atm_iv=0.5,
            )
            return [s.option_type for s in state.shorts]

        self.assertEqual(opened_types(low), [], msg="权利金 0.005 < 门槛 0.01 不得开仓")
        self.assertEqual(opened_types(at_min), ["P"], msg="权利金等于门槛应放行")


if __name__ == "__main__":
    unittest.main()
