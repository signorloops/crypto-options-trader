"""P1 风险不变量（交接文档 §7）：尾部风险、双边 wing、预算与退出纪律的最小复现。

Phase 4 已修复 P1-2（场景冲击进入 MM）。其余为 Phase 5，仍标记 xfail(strict=True)。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

import pandas as pd
import pytest

from models.margin import MarginConfig, ShortLegRef, estimate_portfolio_mm
from models.option_math import option_payoff_btc
from models.symbols import OptionChainSnapshot, OptionQuote
from step3_substrat import _buy_required_tail, _TailContext, _TailTransition
from strategy.actions import StrategyActionType
from strategy.tail import PortfolioExposure, TailConfig, choose_tail_side
from strategy.wheel import ShortLeg, WheelConfig, WheelState, _check_daily_take_profit


class ShortVolRiskInvariantTest(unittest.TestCase):
    def test_short_put_crash_payoff_enters_shock_loss(self) -> None:
        quote = OptionQuote(
            "BTC-260731-90000-P",
            "BTC",
            "20260731",
            90_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
        )

        mm = estimate_portfolio_mm([ShortLegRef(quote, 1.0)], spot=100_000, mc=MarginConfig())

        crash_payoff = option_payoff_btc(50_000, 90_000, "P")  # -50% → 0.8 BTC
        self.assertGreaterEqual(
            mm,
            crash_payoff * 0.9,
            "尾部风险度量不得比真实崩盘赔付小一个数量级（span_lite ≈ 0.046 vs payoff 0.8）",
        )

    @pytest.mark.xfail(
        strict=True,
        reason="P1-3/Phase 5：双边 short 时 choose_tail_side 只选 Put，Call side 无保护",
    )
    def test_two_sided_shorts_require_two_sided_wings(self) -> None:
        exposure = PortfolioExposure(has_short_put=True, has_short_call=True)

        side = choose_tail_side(exposure)
        sides = set(side) if isinstance(side, (list, tuple, set)) else {side}

        self.assertEqual(sides, {"P", "C"}, "双边 short 必须同时持有 Put/Call wings")

    @pytest.mark.xfail(
        strict=True,
        reason="P1-5/Phase 5：can_afford 的 balance 分支绕过 premium_pct_to_tail 预算上限",
    )
    def test_tail_budget_strictly_limits_normal_buys(self) -> None:
        now = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)
        state = WheelState()
        state.premium.credit(1.0, "seed", "2026-07-09")
        candidate = OptionQuote(
            "BTC-260925-60000-P",
            "BTC",
            "20260925",
            60_000,
            "P",
            mark_price=0.8,
            delta=-0.12,
            index_price=100_000,
            timestamp=now,
        )
        snap = OptionChainSnapshot("test", "BTC", now, [candidate])
        context = _TailContext(
            state, snap, 100_000.0, pd.Timestamp("2026-07-10 09:00:00"), "2026-07-10",
            1.0, TailConfig(premium_pct_to_tail=0.5, force_hedge_on_short_put=False), {},
        )
        transition = _TailTransition(tail=None, dte=None)

        _buy_required_tail(
            context, transition, "P", PortfolioExposure(has_long_perp=True, perp_contracts=10_000),
        )

        # 分配预算 0.5 < 成本 0.8：正常拨款不得被 balance 分支放行
        tail_buys = [
            a for a in transition.actions if a.action_type == StrategyActionType.BUY_TAIL
        ]
        self.assertEqual(tail_buys, [])
        self.assertIsNone(transition.tail)

    @pytest.mark.xfail(
        strict=True,
        reason="P1-4/Phase 5：daily take-profit 被当前 regime 门控，exit policy 应随腿持久",
    )
    def test_exit_policy_survives_regime_change(self) -> None:
        entry = OptionQuote(
            "BTC-260711-100000-P",
            "BTC",
            "20260711",
            100_000,
            "P",
            mark_price=0.10,
            delta=-0.25,
            timestamp=datetime(2026, 7, 9, 9, 0, tzinfo=timezone.utc),
        )
        current = OptionQuote(
            entry.raw_symbol,
            "BTC",
            "20260711",
            100_000,
            "P",
            mark_price=0.01,
            delta=-0.05,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc),
        )
        state = WheelState(shorts=[ShortLeg(entry, 0.10, "daily", "P", 1.0)])
        actions: list = []

        _check_daily_take_profit(
            state,
            OptionChainSnapshot("test", "BTC", current.timestamp, [current]),
            WheelConfig(),
            "normal",  # regime 已从 volatile 切回 normal
            "2026-07-10",
            False,
            actions,
        )

        # 盈利 90% ≥ 80% 阈值：exit policy 必须继续执行，与当前 regime 无关
        self.assertEqual(len(actions), 1)


if __name__ == "__main__":
    unittest.main()
