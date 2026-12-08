"""尾部 wing 的结算、防复活与结算价对齐。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_p1_settlement_alignment.py（P1-11 结算价对齐）
- test_audit_a4_a7_a8_wings_fillable.py（A8 双翼/可执行过滤）
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.calendar import pick_sell_leg
from strategy.tail import PortfolioExposure, TailConfig, choose_tail_side
from strategy.tail_engine.lifecycle import _settle_expired_wings
from strategy.tail_engine.manager import _manage_tail
from strategy.tail_engine.state import _TailContext, _TailTransition
from strategy.wheel import ShortLeg, WheelPhase, WheelState, _trim_wind_legs


def _put(symbol: str, expiry: str, strike: float) -> OptionQuote:
    return OptionQuote(symbol, "BTC", expiry, strike, "P",
                       mark_price=0.01, timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC))


class SettlementPriceAlignmentTest(unittest.TestCase):
    def test_settle_expired_wings_uses_delivery_price_over_spot(self) -> None:
        # spot=100k（决策价）vs delivery=80k（交割价）：ITM 判定翻转
        # put 90k：spot 100k → OTM（payoff 0）；delivery 80k → ITM（payoff (90-80)/80=0.125）
        wing = _put("BTC-260710-90000-P", "20260710", 90_000)
        st = WheelState()
        st.premium.credit(1.0, "seed", "2026-07-09")
        ctx = _TailContext(
            state=st,
            snapshot=OptionChainSnapshot("test", "BTC", datetime(2026, 7, 10, 9, 0, tzinfo=UTC), [wing]),
            spot=100_000.0,
            date=pd.Timestamp("2026-07-10"),
            date_string="2026-07-10",
            contracts=1.0,
            config=TailConfig(),
            raw_config={},
        )
        transition = _TailTransition(wings={"P": (wing, 1.0)})

        _settle_expired_wings(ctx, transition, delivery_price=80_000.0)

        # 按交割价 80k 结算：payoff = (90000-80000)/80000 = 0.125 BTC
        self.assertAlmostEqual(transition.wings.get("P", (None, None))[1] or 0.0, 0.0)
        action = transition.actions[0]
        self.assertAlmostEqual(action.cashflow_btc, 0.125)
        self.assertAlmostEqual(action.metadata["spot"], 80_000.0)

    def test_settle_expired_wings_falls_back_to_spot_without_delivery(self) -> None:
        wing = _put("BTC-260710-90000-P", "20260710", 90_000)
        st = WheelState()
        ctx = _TailContext(
            state=st,
            snapshot=OptionChainSnapshot("test", "BTC", datetime(2026, 7, 10, 9, 0, tzinfo=UTC), [wing]),
            spot=100_000.0,
            date=pd.Timestamp("2026-07-10"),
            date_string="2026-07-10",
            contracts=1.0,
            config=TailConfig(),
            raw_config={},
        )
        transition = _TailTransition(wings={"P": (wing, 1.0)})

        _settle_expired_wings(ctx, transition, delivery_price=None)

        # spot=100k，put 90k OTM → payoff 0
        action = transition.actions[0]
        self.assertAlmostEqual(action.cashflow_btc, 0.0)


class DualWingTest(unittest.TestCase):
    def test_manage_tail_can_hold_put_and_call(self) -> None:
        now = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        weekly_put = OptionQuote(
            "BTC-260109-90000-P", "BTC", "20260109", 90_000, "P",
            mark_price=0.05, delta=-0.25, ask_price=0.051, bid_price=0.049,
            index_price=100_000, timestamp=now,
        )
        weekly_call = OptionQuote(
            "BTC-260109-110000-C", "BTC", "20260109", 110_000, "C",
            mark_price=0.04, delta=0.25, ask_price=0.041, bid_price=0.039,
            index_price=100_000, timestamp=now,
        )
        far_put = OptionQuote(
            "BTC-260306-60000-P", "BTC", "20260306", 60_000, "P",
            mark_price=0.01, delta=-0.12, ask_price=0.011, bid_price=0.009,
            index_price=100_000, timestamp=now,
        )
        far_call = OptionQuote(
            "BTC-260306-140000-C", "BTC", "20260306", 140_000, "C",
            mark_price=0.01, delta=0.12, ask_price=0.011, bid_price=0.009,
            index_price=100_000, timestamp=now,
        )
        state = WheelState(shorts=[
            ShortLeg(weekly_put, 0.05, "weekly", "P", 1.0),
            ShortLeg(weekly_call, 0.04, "weekly", "C", 1.0),
        ])
        state.premium.credit(1.0, "seed", "2026-01-01")
        snap = OptionChainSnapshot("test", "BTC", now, [far_put, far_call])
        # BTC 本位：无 USD 的 Put 是裸 Put（下跌无界）+ 卖 Call（上涨）→ 双边 wing
        sides = choose_tail_side(PortfolioExposure(has_short_put=True, has_naked_put=True, has_short_call=True))
        self.assertEqual(set(sides), {"P", "C"})

        result = _manage_tail(
            state, {}, snap, 100_000.0, __import__("pandas").Timestamp("2026-01-02 09:00:00"),
            "2026-01-02", 1.0,
            TailConfig(premium_pct_to_tail=1.0, force_hedge_on_short_put=True, max_entry_spread_pct=None),
            {},
        )
        self.assertIn("P", result.wings)
        self.assertIn("C", result.wings)


class ExecutableFilterTest(unittest.TestCase):
    def test_wide_spread_sell_leg_rejected(self) -> None:
        now = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        wide = OptionQuote(
            "BTC-260109-90000-P", "BTC", "20260109", 90_000, "P",
            mark_price=0.05, delta=-0.25, bid_price=0.01, ask_price=0.09,
            timestamp=now, expiration_timestamp=datetime(2026, 1, 9, 8, 0, tzinfo=UTC),
        )
        tight = OptionQuote(
            "BTC-260109-95000-P", "BTC", "20260109", 95_000, "P",
            mark_price=0.04, delta=-0.22, bid_price=0.039, ask_price=0.041,
            timestamp=now, expiration_timestamp=datetime(2026, 1, 9, 8, 0, tzinfo=UTC),
        )
        hit = pick_sell_leg(
            [wide, tight], "P", tenor="weekly", weekly_dte=7,
            min_premium_btc=0.01, max_spread_pct=0.15,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.raw_symbol, tight.raw_symbol)

        none_hit = pick_sell_leg(
            [wide], "P", tenor="weekly", weekly_dte=7,
            min_premium_btc=0.01, max_spread_pct=0.15,
        )
        self.assertIsNone(none_hit)


if __name__ == "__main__":
    unittest.main()


# ---- r13-C2 wing 防复活（审计 #17 重组拆入）----


class WingsSettlementIdempotencyTest(unittest.TestCase):
    def test_wings_excluding_settled_drops_expired(self) -> None:
        """C2：tail 拒单整盘回滚 wings 快照时，不得复活当日已到期（已被
        _settle_expired_wings 结算并删除）的 wing —— 否则次日 _expiry_dte 恒 0
        会把同一笔交割重复结算。结算是不应被交易拒单回滚的真实经济事件。"""
        from strategy.tail_engine.lifecycle import _wings_excluding_settled

        expired_put_wing = OptionQuote(
            "BTC-260724-80000-P", "BTC", "20260724", 80_000, "P",
            mark_price=0.01, index_price=70_000, timestamp=NOW,
        )
        live_call_wing = OptionQuote(
            "BTC-260918-140000-C", "BTC", "20260918", 140_000, "C",
            mark_price=0.01, index_price=70_000, timestamp=NOW,
        )
        snapshot = {"P": (expired_put_wing, 1.0), "C": (live_call_wing, 1.0)}
        decision_day = pd.Timestamp("2026-07-24")  # put wing 到期日

        restored = _wings_excluding_settled(snapshot, decision_day)
        self.assertNotIn("P", restored, msg="到期 wing 不应被回滚复活")
        self.assertIn("C", restored, msg="未到期 wing 应回滚到交易前状态")


# ---- r16-E2 trim 回退（审计 #17 重组拆入）----


class TrimWindFallbackTest(unittest.TestCase):
    def test_trim_uses_leg_mark_when_snap_missing(self) -> None:
        """E2：快照缺腿时用 leg.quote.mark 平仓，不得 continue 跳过。"""
        call = ShortLeg(
            _q16("BTC-260724-110000-C", "20260724", 110_000, "C", mark=0.03),
            0.03, "daily", "C", 1.0,
        )
        st = WheelState(phase=WheelPhase.SHORT_CALL, shorts=[call], perp_contracts=0.0)
        st.premium.credit(1.0, "seed", "2026-07-01")
        empty = OptionChainSnapshot("t", "BTC", NOW, [])
        actions: list = []
        logs = _trim_wind_legs(st, "up", "volatile", empty, "2026-07-10", actions)
        self.assertTrue(any("平逆风 Call" in x for x in logs))
        self.assertEqual(st.shorts, [])


# ---- 拆入类的模块级 helper（审计 #17）----


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)


def _q16(symbol, exp, strike, otype, *, mark=0.02, delta=0.25, spot=100_000.0, ts=None):
    return OptionQuote(
        symbol, "BTC", exp, strike, otype,
        mark_price=mark, delta=delta, index_price=spot,
        timestamp=ts or NOW,
    )
