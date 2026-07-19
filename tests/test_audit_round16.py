"""第十六轮对抗深审（§0.14）回归：E4/F1、F2、D3-回归、bundle-cache、E1/E2/E3、DC1。

纪律：现状能过、修完即红。
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from datetime import datetime, timezone

import pandas as pd

from data.historical import HistoricalMarketBundle, bundle_from_cache, cache_from_bundle
from execution.strategy_state import (
    _fill_vwap_by_instrument,
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.margin import MarginConfig, scenario_shock_loss_btc
from models.option_math import option_payoff_btc
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from step3_substrat import _atomic_tail_decisions
from strategy.intents import IntentAction, TradeIntent
from strategy.lots import allocate_call_cover, call_cover_capacity_btc, open_synthetic_lot
from strategy.premium import PremiumPool
from strategy.wheel import (
    ShortLeg,
    WheelConfig,
    WheelPhase,
    WheelState,
    _trim_wind_legs,
    run_wheel_day,
)

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)


def _q(symbol, exp, strike, otype, *, mark=0.02, delta=0.25, spot=100_000.0, ts=None):
    return OptionQuote(
        symbol, "BTC", exp, strike, otype,
        mark_price=mark, delta=delta, index_price=spot,
        timestamp=ts or NOW,
    )


class PreLotNakedCallTest(unittest.TestCase):
    def test_no_naked_call_before_perp_and_capacity_sees_orphans(self) -> None:
        """E4/F1：perp=0 不得卖裸 Call；即便历史孤儿 Call 存在，建 lot 后 capacity 也须看见它。"""
        day0 = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
        put = _q("BTC-260109-90000-P", "20260109", 90_000, "P", mark=0.05, delta=-0.25, ts=day0)
        call = _q("BTC-260116-100000-C", "20260116", 100_000, "C", mark=0.02, delta=0.25, ts=day0)
        margin = MarginConfig(
            max_mm_pct_volatile=100.0, new_risk_limit_volatile=100.0,
            min_contracts=0.1, contracts_per_leg=1.0,
        )
        cfg = WheelConfig(
            iv_rank_min=0.0, margin=margin, perp_spec=SPEC,
            min_sell_premium_btc=0.0, max_entry_spread_pct=None,
        )
        state = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(put, 0.05, "weekly", "P", 1.0)],
        )
        state.premium.credit(2.0, "seed", "2026-01-01")
        snap0 = OptionChainSnapshot("Synthetic", "BTC", day0, [put, call])
        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap0, 100_000.0, 0.8, cfg,
            regime="volatile", atm_iv=0.5, return_actions=True,
        )
        self.assertFalse(
            any(s.option_type == "C" for s in state.shorts),
            msg="perp=0 时不得卖裸 Call",
        )

        # 手工植入孤儿 Call（模拟旧 bug 遗留）后建 lot：capacity 必须为 0
        orphan = ShortLeg(
            _q("BTC-260116-100000-C", "20260116", 100_000, "C"), 0.02, "weekly", "C", 1.0,
        )
        state.shorts.append(orphan)
        lot = open_synthetic_lot(
            source_put_symbol=put.raw_symbol,
            settlement_event_id="e1",
            option_contracts=1.0,
            perp_instrument=SPEC.symbol,
            perp_contracts=10_000.0,
            perp_reference_price=100_000.0,
            basis_strike_usd=90_000.0,
            opened_at=day0,
        )
        state.lots.append(lot)
        state.perp_contracts = 10_000.0
        allocate_call_cover(state.lots, 1.0)
        cap = call_cover_capacity_btc(
            state.lots, state.shorts, state.perp_contracts, 100_000.0, SPEC,
        )
        self.assertAlmostEqual(cap, 0.0, msg="孤儿 Call 必须计入 capacity")


class ScenarioExpiryGuardTest(unittest.TestCase):
    def test_early_wing_not_credited_in_shock(self) -> None:
        """F2：保护翼先于短腿到期时不得扣减 shock loss。"""
        short = type("L", (), {})()
        short.quote = _q("BTC-260731-90000-P", "20260731", 90_000, "P")
        short.contracts = 1.0
        early = _q("BTC-260717-80000-P", "20260717", 80_000, "P")
        loss = scenario_shock_loss_btc(
            [short], spot=100_000, tail=early, tail_contracts=1.0, spot_shocks=(-0.5,),
        )
        true_loss = option_payoff_btc(50_000, 90_000, "P")
        self.assertAlmostEqual(loss, true_loss)


class FillVwapDirectionTest(unittest.TestCase):
    def test_vwap_ignores_opposite_side_fills(self) -> None:
        """D3-回归：先平后重开不得把买平仓价混进 short entry VWAP。"""
        sym = "BTC-260731-90000-P"
        fills = [
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.10},
            {"instrument": sym, "action": "buy", "filled_amount": 1.0, "average_price": 0.02},
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.08},
        ]
        vwap = _fill_vwap_by_instrument(fills)
        self.assertAlmostEqual(vwap[sym], 0.09)  # (0.10+0.08)/2，不含 0.02

    def test_reconcile_entry_mark_uses_sell_vwap(self) -> None:
        sym = "BTC-260731-90000-P"
        fills = [
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.10, "order_id": "a"},
            {"instrument": sym, "action": "buy", "filled_amount": 1.0, "average_price": 0.02, "order_id": "b"},
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.08, "order_id": "c"},
        ]
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(_q(sym, "20260731", 90_000, "P", mark=0.03), 0.03, "weekly", "P", 1.0)],
        )
        committed, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(strategy_to_dict(st, {})),
            {sym: -1.0},
            fills,
            decision_date="2026-07-10",
            all_fills=fills,
        )
        self.assertAlmostEqual(committed.shorts[0].entry_mark, 0.09)


class BundleCacheRoundtripTest(unittest.TestCase):
    def test_bundle_from_cache_reads_funding_and_delivery(self) -> None:
        """bundle-cache：未显式传参时须从 cache 回读 funding/delivery。"""
        idx = pd.date_range("2026-01-01", periods=3, freq="D")
        bundle = HistoricalMarketBundle(
            underlying_close=pd.DataFrame({"BTC": [100000.0, 101000.0, 102000.0]}, index=idx),
            snapshots=[],
            funding_8h=pd.Series([0.001, 0.002, 0.003], index=idx, name="rate_8h"),
            delivery_prices=pd.Series([100000.0, 101000.0, 102000.0], index=idx, name="price"),
            source="synthetic",
        )
        restored = bundle_from_cache(cache_from_bundle(bundle))
        self.assertEqual(len(restored.funding_8h), 3)
        self.assertEqual(len(restored.delivery_prices), 3)
        self.assertAlmostEqual(float(restored.funding_8h.iloc[1]), 0.002)


class AtomicTailSideScopedTest(unittest.TestCase):
    def test_rejected_call_roll_does_not_block_forced_put_wing(self) -> None:
        """E1：Call 侧 sell_tail 拒单不得错杀未配对的强制 P-wing buy_tail。"""

        @dataclass
        class Dec:
            intent: TradeIntent
            approved: bool
            reason: str = ""

        decisions = [
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260724-140000-C", IntentAction.SELL_OPTION,
                    -1.0, 0.0,
                    metadata={"strategy_action_type": "sell_tail", "side": "C"},
                ),
                approved=False,
            ),
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260918-70000-P", IntentAction.BUY_OPTION,
                    1.0, 1.0,
                    metadata={"strategy_action_type": "buy_tail", "side": "P", "forced": True},
                ),
                approved=True,
            ),
            Dec(
                TradeIntent(
                    "2026-07-10", "BTC-260918-150000-C", IntentAction.BUY_OPTION,
                    1.0, 1.0,
                    metadata={"strategy_action_type": "buy_tail", "side": "C"},
                ),
                approved=True,
            ),
        ]
        out = _atomic_tail_decisions(decisions)
        put_buy = next(d for d in out if d.intent.metadata.get("side") == "P")
        call_buy = next(
            d for d in out
            if d.intent.metadata.get("side") == "C"
            and d.intent.metadata.get("strategy_action_type") == "buy_tail"
        )
        self.assertTrue(put_buy.approved, msg="强制 P-wing 不应被 Call 滚仓拒单牵连")
        self.assertFalse(call_buy.approved)
        self.assertEqual(call_buy.reason, "rejected_tail_roll_not_atomic")


class TrimWindFallbackTest(unittest.TestCase):
    def test_trim_uses_leg_mark_when_snap_missing(self) -> None:
        """E2：快照缺腿时用 leg.quote.mark 平仓，不得 continue 跳过。"""
        call = ShortLeg(
            _q("BTC-260724-110000-C", "20260724", 110_000, "C", mark=0.03),
            0.03, "daily", "C", 1.0,
        )
        st = WheelState(phase=WheelPhase.SHORT_CALL, shorts=[call], perp_contracts=0.0)
        st.premium.credit(1.0, "seed", "2026-07-01")
        empty = OptionChainSnapshot("t", "BTC", NOW, [])
        actions: list = []
        logs = _trim_wind_legs(st, "up", "volatile", empty, "2026-07-10", actions)
        self.assertTrue(any("平逆风 Call" in x for x in logs))
        self.assertEqual(st.shorts, [])


class PremiumReverseTest(unittest.TestCase):
    def test_reverse_credit_does_not_inflate_spent_or_overdraft(self) -> None:
        """E3：回滚 credit 不得抬高 total_spent / overdraft。"""
        pool = PremiumPool()
        pool.credit(0.10, "sell", "2026-07-10")
        pool.reverse_credit(0.10, "rollback", "2026-07-10")
        self.assertAlmostEqual(pool.balance_btc, 0.0)
        self.assertAlmostEqual(pool.total_earned_btc, 0.0)
        self.assertAlmostEqual(pool.total_spent_btc, 0.0)
        self.assertAlmostEqual(pool.overdraft_btc, 0.0)


class CalmSentinelRemovedTest(unittest.TestCase):
    def test_explicit_new_risk_calm_not_overwritten(self) -> None:
        """DC1：显式 new_risk_limit_calm=0.10 不得被抬高的 calm ceiling 覆盖。"""
        mc = MarginConfig(max_mm_pct_calm=0.20, new_risk_limit_calm=0.10)
        self.assertAlmostEqual(mc.new_risk_limit_calm, 0.10)


if __name__ == "__main__":
    unittest.main()
