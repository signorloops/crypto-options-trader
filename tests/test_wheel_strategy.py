from __future__ import annotations

import copy
import unittest
from datetime import UTC, datetime

import pandas as pd

from config.loader import load_config
from models.instruments import PERP_COL
from models.margin import MarginConfig, size_short_leg
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyActionType
from strategy.calendar import pick_sell_leg
from strategy.tail_engine.orchestrator import simulate_wheel_with_tail
from strategy.wheel import (
    ShortLeg,
    WheelConfig,
    WheelPhase,
    WheelState,
    _sell_candidates,
    portfolio_margin_btc,
    run_wheel_day,
)


class WheelStrategyTest(unittest.TestCase):
    def test_wheel_call_assignment_happens_only_at_expiry(self) -> None:
        """BTC 本位：周 Call 只在交割时刻 ITM 才「以 K 卖币换 USD」（开空 perp）。"""
        quote = OptionQuote(
            "BTC-260102-90000-C",
            "BTC",
            "20260102",
            90_000,
            "C",
            mark_price=0.12,
            delta=0.8,
            index_price=100_000,
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        )
        state = WheelState(
            phase=WheelPhase.SHORT_CALL,
            shorts=[ShortLeg(quote, 0.12, "weekly", "C", 1.0)],
        )
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig())

        snap1 = OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 1, tzinfo=UTC), [quote])
        state, positions, _ = run_wheel_day(state, pd.Timestamp("2026-01-01"), snap1, 100_000, 0.0, cfg)
        self.assertEqual(state.perp_contracts, 0.0)
        self.assertEqual(positions[quote.raw_symbol], -1.0)

        snap2 = OptionChainSnapshot("Synthetic", "BTC", datetime(2026, 1, 2, 9, 0, tzinfo=UTC), [])
        state, positions, logs, actions = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap2, 100_000, 0.0, cfg,
            return_actions=True,
        )
        self.assertLess(state.perp_contracts, 0.0, "Call ITM → 空 perp（持 USD），绝不开多头")
        self.assertIn(PERP_COL, positions)
        self.assertTrue(any("到期 ITM" in x for x in logs))
        action_types = [action.action_type for action in actions]
        self.assertIn(StrategyActionType.OPTION_SETTLEMENT, action_types)
        self.assertIn(StrategyActionType.PERP_REBALANCE, action_types)

    def test_max_sell_delta_is_a_hard_limit(self) -> None:
        quote = OptionQuote(
            "BTC-260717-100000-P",
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.02,
            delta=-0.80,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )

        selected = pick_sell_leg(
            [quote],
            "P",
            mode="premium",
            min_premium_btc=0.01,
            max_delta=0.35,
        )

        self.assertIsNone(selected)

    def test_max_sell_delta_fails_closed_when_no_deltas(self) -> None:
        # 薄盘口近到期合约常缺 delta。旧实现此时丢弃 max_delta 过滤、max(mark) 选到
        # 最深 ITM 腿（高 IV 薄盘口恰是最危险场景）；现在应 fail-closed 返回 None。
        quote = OptionQuote(
            "BTC-260717-100000-P",
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.20,
            delta=None,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )

        for mode in ("premium", "premium_only"):
            selected = pick_sell_leg(
                [quote],
                "P",
                mode=mode,
                min_premium_btc=0.01,
                max_delta=0.35,
            )
            self.assertIsNone(selected, f"mode={mode} 不应在缺 delta 时放宽 max_delta")

    def test_two_short_puts_are_not_mutually_covered_for_margin(self) -> None:
        # 两个 short put 同向(+delta)，不构成价差对冲；已有 ITM short put 不得把新增 OTM
        # short put 当作「备兑」打折（旧实现低估约 18x 保证金）。
        from models.margin import ShortLegRef, estimate_portfolio_mm

        spot = 90_000.0
        itm_put = OptionQuote(
            "BTC-260717-100000-P", "BTC", "20260717", 100_000, "P",
            mark_price=0.10, delta=-0.90, timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        otm_put = OptionQuote(
            "BTC-260717-80000-P", "BTC", "20260717", 80_000, "P",
            mark_price=0.01, delta=-0.20, timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        mc = MarginConfig()
        one = estimate_portfolio_mm([ShortLegRef(itm_put, 1.0)], spot=spot, mc=mc)
        both = estimate_portfolio_mm(
            [ShortLegRef(itm_put, 1.0), ShortLegRef(otm_put, 1.0)], spot=spot, mc=mc,
        )
        # OTM put 的边际 MM 应是全额压力（>= mark*1.5 + contingency ≈ 0.025），
        # 而非旧的 contingency*covered_put_spread_factor = 0.01*0.15 = 0.0015。
        self.assertGreater(both - one, 0.02)

    def test_margin_refreshes_open_leg_with_current_quote(self) -> None:
        entry = OptionQuote(
            "BTC-260717-100000-P",
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.01,
            delta=-0.25,
            timestamp=datetime(2026, 7, 1, tzinfo=UTC),
        )
        current = OptionQuote(
            entry.raw_symbol,
            "BTC",
            "20260717",
            100_000,
            "P",
            mark_price=0.10,
            delta=-0.80,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        state = WheelState(shorts=[ShortLeg(entry, 0.01, "weekly", "P", 1.0)])
        cfg = WheelConfig(
            iv_rank_min=1.0,
            margin=MarginConfig(max_mm_pct_calm=1.0, new_risk_limit_calm=1.0),
        )

        run_wheel_day(
            state,
            pd.Timestamp("2026-07-10"),
            OptionChainSnapshot("test", "BTC", current.timestamp, [current]),
            100_000,
            0.0,
            cfg,
        )
        after = portfolio_margin_btc(state, 100_000, cfg=cfg)[0]

        self.assertEqual(state.shorts[0].quote.mark_price, 0.10)
        # 场景冲击地板可能主导总 MM；span_lite 仍须对刷新后的 mark 敏感。
        from models.margin import ShortLegRef, estimate_span_lite_mm

        span_entry = estimate_span_lite_mm([ShortLegRef(entry, 1.0)], spot=100_000, mc=cfg.margin)
        span_current = estimate_span_lite_mm([ShortLegRef(current, 1.0)], spot=100_000, mc=cfg.margin)
        self.assertGreater(span_current, span_entry)
        self.assertGreater(after, 0.0)

    def test_trend_filter_avoids_adverse_short_option_side(self) -> None:
        self.assertEqual(
            _sell_candidates(WheelPhase.CASH, "volatile", "up"),
            [("P", "weekly"), ("P", "daily")],
        )
        self.assertEqual(
            _sell_candidates(WheelPhase.CASH, "volatile", "down"),
            [("C", "weekly"), ("C", "daily")],
        )

    def test_iv_sizing_allows_fractional_contract_target(self) -> None:
        # P0-1 后 delivery floor 进入定仓：裸 short put 的 unit_shock = qty×K/S_min
        # （99.5k @ spot 100k → ~9.95/equity），任何单腿都被保证金门控截到 min
        # 量级。为继续验证「门控放行时 iv_multiplier 生效」，给 short 配一条同
        # 到期、行权价仅低 500 的 long put：floor 变成 width/S_min，unit_mm 回到
        # span 主导。凸性二分校准会把 size 对齐到可行边界（1/32 粒度），所以
        # 验证「半 multiplier → 更小的 size，且两者都在 cap 内」而非精确一半。
        short = OptionQuote(
            "BTC-260717-99500-P",
            "BTC",
            "20260717",
            99_500,
            "P",
            mark_price=0.01,
            delta=-0.45,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        cover = OptionQuote(
            "BTC-260717-99000-P",
            "BTC",
            "20260717",
            99_000,
            "P",
            mark_price=0.009,
            delta=-0.44,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        mc = MarginConfig(max_mm_pct_calm=1.0, new_risk_limit_calm=1.0)
        size_full = size_short_leg(
            short, 100_000, [], mc=mc, iv_multiplier=1.0, tail=cover, tail_contracts=1.0,
        )
        size_half = size_short_leg(
            short, 100_000, [], mc=mc, iv_multiplier=0.5, tail=cover, tail_contracts=1.0,
        )
        self.assertGreater(size_full, 0.0)
        self.assertGreater(size_half, 0.0)
        # 严格小于：multiplier 减半必须让 size 变小。若取等说明 iv_multiplier
        # 被完全忽略（size 只由保证金门控决定）——该参数对定仓零弹性即接线断裂。
        self.assertLess(size_half, size_full)
        # multiplier 减半不应让 size 跌破一半的 90%（下限收紧：防「完全忽略
        # multiplier」在 target 侧失效后仅靠门控截断的退化突变——二分只向下
        # 对齐到 1/32 粒度，健康实现实测 ratio ≈ 0.4995）
        self.assertGreaterEqual(size_half, size_full * 0.45)

    def test_nan_first_iv_rank_does_not_open_a_short(self) -> None:
        cfg = copy.deepcopy(load_config())
        cfg["tail"]["enabled"] = False
        cfg["margin"]["max_mm_pct_calm"] = 1.0
        cfg["margin"]["min_contracts"] = 0.1
        date = pd.Timestamp("2026-07-10")
        quote = OptionQuote(
            "BTC-260717-90000-P",
            "BTC",
            "20260717",
            90_000,
            "P",
            mark_price=0.02,
            mark_iv=0.50,
            delta=-0.25,
            index_price=100_000,
            timestamp=datetime(2026, 7, 10, tzinfo=UTC),
        )
        snapshot = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        close = pd.DataFrame({"BTC": [100_000.0]}, index=[date])

        positions, journal = simulate_wheel_with_tail(
            [snapshot],
            close,
            pd.Series([float("nan")], index=[date]),
            pd.Series([0.50], index=[date]),
            pd.Series(["normal"], index=[date]),
            cfg,
        )

        self.assertTrue(positions.empty)
        self.assertEqual(journal[0]["phase"], "cash")


if __name__ == "__main__":
    unittest.main()
