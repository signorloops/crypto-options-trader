"""P1 风险不变量（交接文档 §7）：尾部风险、双边 wing、预算与退出纪律。

Phase 4 修复 P1-2；Phase 5 修复 P1-3/P1-4/P1-5。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from config.schema import DEFAULTS
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    size_short_leg,
)
from models.option_math import option_payoff_btc
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyActionType
from strategy.tail import PortfolioExposure, TailConfig, choose_tail_side
from strategy.tail_engine.lifecycle import _buy_required_tail
from strategy.tail_engine.state import _TailContext, _TailTransition
from strategy.wheel import ShortLeg, WheelConfig, WheelState
from strategy.wheel_lifecycle import _check_daily_take_profit


class ShortVolRiskInvariantTest(unittest.TestCase):
    def test_volatile_new_risk_gate_survives_ceiling_change(self) -> None:
        """B1：改 max_mm_pct_volatile 后 new_risk_limit_volatile 不得被静默抬到 ceiling。"""
        put = OptionQuote(
            "BTC-260731-90000-P",
            "BTC",
            "20260731",
            90_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 18, 9, 0, tzinfo=UTC),
        )
        base = {"account": {"equity_btc": 1.0}, "wheel": {}}
        default_volatile = DEFAULTS["margin"]["new_risk_limit_volatile"]

        default_mc = margin_config_from_dict({**base, "margin": {}})
        self.assertAlmostEqual(default_mc.new_risk_limit_volatile, default_volatile)

        for ceiling in (0.25, 0.40):  # 均高于出厂 volatile 预算
            with_explicit = margin_config_from_dict({
                **base,
                "margin": {
                    "max_mm_pct_volatile": ceiling,
                    "new_risk_limit_volatile": 0.05,
                },
            })
            omitted = margin_config_from_dict({
                **base,
                "margin": {"max_mm_pct_volatile": ceiling},
            })
            direct = MarginConfig(
                max_mm_pct_volatile=ceiling,
                new_risk_limit_volatile=0.05,
            )
            for mc, expected in ((with_explicit, 0.05), (omitted, default_volatile), (direct, 0.05)):
                self.assertAlmostEqual(
                    mc.new_risk_limit_volatile,
                    expected,
                    msg=f"ceiling={ceiling}: gate 不得被抬到 ceiling，实际 {mc.new_risk_limit_volatile}",
                )
                size = size_short_leg(put, 100_000, [], mc=mc, regime="volatile")
                stress = estimate_portfolio_mm([ShortLegRef(put, size)], spot=100_000, mc=mc) if size else 0.0
                self.assertLessEqual(
                    stress, mc.equity_btc * mc.new_risk_limit_volatile + 1e-9,
                    msg=f"ceiling={ceiling}: volatile 定仓后压力损失须 ≤ volatile gate",
                )
            # 5% gate 下该 13 天 90k put（崩盘负债 ≈0.9 BTC/张）一张也开不出
            self.assertEqual(size_short_leg(put, 100_000, [], mc=direct, regime="volatile"), 0.0)

    def test_short_put_crash_payoff_enters_shock_loss(self) -> None:
        quote = OptionQuote(
            "BTC-260731-90000-P",
            "BTC",
            "20260731",
            90_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
        )

        mm = estimate_portfolio_mm([ShortLegRef(quote, 1.0)], spot=100_000, mc=MarginConfig())

        crash_payoff = option_payoff_btc(50_000, 90_000, "P")  # -50% → 0.8 BTC
        self.assertGreaterEqual(
            mm,
            crash_payoff * 0.9,
            "尾部风险度量不得比真实崩盘赔付小一个数量级（span_lite ≈ 0.046 vs payoff 0.8）",
        )

    def test_two_sided_shorts_require_two_sided_wings(self) -> None:
        """BTC 本位：裸 Put（下跌无界）+ 卖 Call（上涨）→ 两侧 wing 都要。"""
        exposure = PortfolioExposure(has_short_put=True, has_naked_put=True, has_short_call=True)

        side = choose_tail_side(exposure)
        sides = set(side) if isinstance(side, (list, tuple, set)) else {side}

        self.assertEqual(sides, {"P", "C"}, "双边无界/上涨风险必须同时持有 Put/Call wings")

    def test_usd_covered_put_needs_only_call_wing(self) -> None:
        """有 USD 覆盖的 Put：崩盘时空 perp 盈利抵消 → 只剩持 USD 的上涨风险。"""
        exposure = PortfolioExposure(has_short_put=True, has_short_perp=True)
        self.assertEqual(choose_tail_side(exposure), "C")
        self.assertIsNone(choose_tail_side(PortfolioExposure()), "全币空仓不买尾部")

    def test_tail_budget_strictly_limits_normal_buys(self) -> None:
        now = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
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
        transition = _TailTransition()

        _buy_required_tail(
            context, transition, "P", PortfolioExposure(has_long_perp=True),
        )

        # 分配预算 0.5 < 成本 0.8：正常拨款不得被 balance 分支放行
        tail_buys = [
            a for a in transition.actions if a.action_type == StrategyActionType.BUY_TAIL
        ]
        self.assertEqual(tail_buys, [])
        self.assertEqual(transition.wings, {})

    def test_exit_policy_survives_regime_change(self) -> None:
        entry = OptionQuote(
            "BTC-260711-100000-P",
            "BTC",
            "20260711",
            100_000,
            "P",
            mark_price=0.10,
            delta=-0.25,
            timestamp=datetime(2026, 7, 9, 9, 0, tzinfo=UTC),
        )
        current = OptionQuote(
            entry.raw_symbol,
            "BTC",
            "20260711",
            100_000,
            "P",
            mark_price=0.01,
            delta=-0.05,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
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


# ---- 硬伤审查 #2：perp-only 组合超紧急线时缩减 perp（BTC 本位：空 perp = 持 USD）----


SPEC_SV = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


class ForceReducePerpTest(unittest.TestCase):
    def _state(self, contracts: float):
        from strategy.lots import open_usd_lot

        usd = -contracts * 10.0
        lot = open_usd_lot(
            source_call_symbol="BTC-260927-47000-C", settlement_event_id="s1",
            option_contracts=usd / 47_000.0, strike_usd=47_000.0,
            perp_instrument="BTC-PERPETUAL", perp_contracts=contracts,
        )
        return WheelState(perp_contracts=contracts, basis_strike=47_000.0, lots=[lot])

    def test_short_perp_over_emergency_is_cut_to_the_line(self) -> None:
        from strategy.tail_engine.manager import _force_reduce_margin
        from strategy.wheel import portfolio_margin_btc, sync_phase

        cfg = WheelConfig(margin=MarginConfig(equity_btc=0.5, emergency_reduce_limit=0.75))
        st = self._state(-4_700.0)  # 持 47,000 USD @47k：暴涨情景压力 ≈ 85% 权益
        sync_phase(st)
        _, before, limit = portfolio_margin_btc(st, 47_000.0, cfg=cfg, limit_kind="reduce")
        self.assertGreater(before, limit)

        actions, logs, *_ = _force_reduce_margin(st, None, 47_000.0, pd.Timestamp("2026-12-01"), "2026-12-01", None, 0.0, cfg, "normal")

        _, after, _ = portfolio_margin_btc(st, 47_000.0, cfg=cfg, limit_kind="reduce")
        self.assertLessEqual(after, limit + 1e-9)
        self.assertGreater(after, limit - 0.01, "只平超出部分，不应一刀清仓")
        self.assertTrue(-4_700.0 < st.perp_contracts < 0)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].metadata["risk_control"], "force_reduce_margin")
        self.assertAlmostEqual(actions[0].quantity_delta, st.perp_contracts + 4_700.0)
        self.assertAlmostEqual(st.lots[0].remaining_usd, -st.perp_contracts * 10.0, msg="lot USD 须同步缩减")
        self.assertTrue(logs)

    def test_perp_within_limit_is_untouched(self) -> None:
        from strategy.tail_engine.manager import _force_reduce_margin

        cfg = WheelConfig(margin=MarginConfig(equity_btc=5.0, emergency_reduce_limit=0.75))
        st = self._state(-4_700.0)
        actions, *_ = _force_reduce_margin(st, None, 47_000.0, pd.Timestamp("2026-12-01"), "2026-12-01", None, 0.0, cfg, "normal")
        self.assertEqual(actions, [])
        self.assertEqual(st.perp_contracts, -4_700.0)

    def test_perp_cut_buys_back_puts_that_lose_usd_cover(self) -> None:
        """缩减空 perp = 花掉 USD：依赖这部分 USD 的 Put 必须同步买回，不得变裸 Put。"""
        from strategy.lots import uncovered_put_contracts
        from strategy.tail_engine.manager import _force_reduce_margin
        from strategy.wheel import sync_phase

        put = OptionQuote(
            "BTC-261204-40000-P", "BTC", "20261204", 40_000, "P",
            mark_price=0.002, delta=-0.05, index_price=47_000,
            timestamp=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        )
        cfg = WheelConfig(margin=MarginConfig(equity_btc=0.5, emergency_reduce_limit=0.75))
        st = self._state(-4_700.0)
        st.shorts.append(ShortLeg(put, 0.002, "weekly", "P", 1.1))  # 44,000 USD ≤ 47,000 覆盖
        sync_phase(st)
        self.assertEqual(uncovered_put_contracts(st.shorts, st.perp_contracts, SPEC_SV), 0.0)

        snap = OptionChainSnapshot("test", "BTC", put.timestamp, [put])
        actions, *_ = _force_reduce_margin(st, snap, 47_000.0, pd.Timestamp("2026-12-01"), "2026-12-01", None, 0.0, cfg, "normal")

        self.assertGreater(st.perp_contracts, -4_700.0, "空 perp 应被缩减")
        self.assertLessEqual(uncovered_put_contracts(st.shorts, st.perp_contracts, SPEC_SV), 1e-9)
        buybacks = [a for a in actions if a.action_type == StrategyActionType.BUY_TO_CLOSE_OPTION]
        self.assertTrue(buybacks, "失覆盖的 Put 必须买回")

