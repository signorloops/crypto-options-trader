"""第十三轮对抗式深审（2026-07-19）回归：C1 / F1 / L1 / C2 / C3 / C4 / C5 / L2。

每条测试对应 docs/AI_AGENT_HANDOFF.md §0.11（第十三轮）中的一条确认 finding。
纪律（§19）：现状能过、修完即红 —— 这些用例在修复前必须失败，修复后通过。
"""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime
from unittest.mock import patch

import pandas as pd

from execution.live_state import LiveExecutionState
from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.fees import FeeSchedule, FeeTier
from models.instruments import PERP_COL
from models.margin import MarginConfig, estimate_span_lite_mm
from models.perp import InversePerpSpec
from models.symbols import OptionQuote
from run_trade.executor import _resolve_strategy_target
from strategy.lots import (
    SyntheticExposureLot,
    allocate_call_cover,
    call_cover_capacity_btc,
)
from strategy.wheel import ShortLeg, WheelPhase, WheelState

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)


def _put_quote(symbol: str = "BTC-260731-90000-P", *, mark: float = 0.02) -> OptionQuote:
    return OptionQuote(
        symbol, "BTC", "20260731", 90_000, "P",
        mark_price=mark, mark_iv=0.50, delta=-0.25, index_price=100_000, timestamp=NOW,
    )


def _open_lot(matched: float = 0.0, remaining: float = 1.0) -> SyntheticExposureLot:
    return SyntheticExposureLot(
        lot_id="lot-abc",
        source_put_symbol="BTC-260717-90000-P",
        source_settlement_event_id="settle-1",
        option_contracts=1.0,
        option_contract_size_btc=1.0,
        synthetic_btc=1.0,
        perp_instrument="BTC-PERPETUAL",
        perp_contracts_opened=10_000.0,
        perp_reference_price=100_000.0,
        basis_strike_usd=100_000.0,
        opened_at=datetime(2026, 7, 17, 8, 0, tzinfo=UTC),
        remaining_synthetic_btc=remaining,
        matched_short_call_btc=matched,
        status="open",
    )


class MarginLongOptionSignTest(unittest.TestCase):
    def test_long_option_mark_not_charged_maintenance_margin(self) -> None:
        """C1：多头 tail / call-wing 是已付清资产，Deribit 对净多头期权收 0 维持保证金。
        旧 estimate_span_lite_mm 把 mark 以正号累加进 MM（资产误计为负债）→
        headroom 缩水、short-put 定仓被系统性砍 5–30%（高 IV 捡尸体档位最严重）。"""
        long_tail = OptionQuote(
            "BTC-260918-70000-P", "BTC", "20260918", 70_000, "P",
            mark_price=0.03, delta=-0.12, index_price=100_000, timestamp=NOW,
        )
        mm_tail = estimate_span_lite_mm(
            [], spot=100_000, tail=long_tail, tail_contracts=1.0, mc=MarginConfig(),
        )
        self.assertAlmostEqual(mm_tail, 0.0, msg="多头 tail 不应计维持保证金")

        long_call_wing = OptionQuote(
            "BTC-260918-140000-C", "BTC", "20260918", 140_000, "C",
            mark_price=0.02, delta=0.12, index_price=100_000, timestamp=NOW,
        )
        mm_extra = estimate_span_lite_mm(
            [], spot=100_000, extra_longs=[(long_call_wing, 1.0)], mc=MarginConfig(),
        )
        self.assertAlmostEqual(mm_extra, 0.0, msg="多头 call-wing 不应计维持保证金")


class OtmDeliveryFeeTest(unittest.TestCase):
    def test_otm_delivery_fee_is_zero(self) -> None:
        """F1：OTM 到期期权作废、无交割费。旧 option_delivery_fee_btc 在 cap=0 时
        回退 raw，对作废周权收 0.00015 BTC/张，且费用随 payoff 非单调
        （OTM 比 slightly-ITM 收更多），系统性拖低回测 P&L。"""
        sched = FeeSchedule(tiers=(FeeTier(
            effective_from=date(2000, 1, 1),
            option_delivery_rate=0.00015, option_delivery_cap_pct=0.125,
        ),))
        otm = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.0, is_daily=False, as_of="2026-01-02",
        )
        self.assertEqual(otm, 0.0, msg="OTM 到期交割费应为 0")

        # 费用必须随 option value 单调（略 ITM 受 cap 约束，不比 OTM 多）
        slightly_itm = sched.option_delivery_fee_btc(
            amount=1.0, option_price_btc=0.0005, is_daily=False, as_of="2026-01-02",
        )
        self.assertLessEqual(slightly_itm, 0.00015)


class CallCoverCapacityRallyTest(unittest.TestCase):
    def test_capacity_subtracts_matched_after_rally(self) -> None:
        """L1：inverse perp BTC 敞口随 spot 上涨而缩小（contracts*10/spot），
        lot.matched 按固定 BTC 记账不缩。with-lots capacity 必须从 perp_btc 扣减
        已 matched 的 Call，否则 rally 后新增卖 Call 越过实际对冲量变裸 Call。"""
        lot = _open_lot(matched=0.0, remaining=1.0)
        # Put@100k ITM 1 张 → perp_contracts=10000（perp_btc@100k = 1.0）；先卖 Call A 0.5
        allocate_call_cover([lot], 0.5)
        self.assertAlmostEqual(lot.matched_short_call_btc, 0.5)
        # spot 反弹到 200k → perp_btc = 10000*10/200000 = 0.5
        cap = call_cover_capacity_btc([lot], [], 10_000.0, 200_000.0, SPEC)
        # 正确：min(unmatched=0.5, perp_btc - matched = 0.5-0.5) = 0
        # 旧实现：min(unmatched=0.5, perp_btc=0.5) = 0.5 → 多卖 0.5 裸 Call
        self.assertAlmostEqual(cap, 0.0, msg="rally 后 capacity 应扣减已 matched 的 Call")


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


class ReuseDailyTargetTest(unittest.TestCase):
    def _live(self, status: str) -> LiveExecutionState:
        stale = strategy_to_dict(WheelState(lots=[_open_lot()]), {})
        return LiveExecutionState(
            decision_date="2026-07-10",
            status=status,
            desired_positions={"BTC-260731-90000-P": -1.0},
            actual_positions={"BTC-260731-90000-P": -1.0},
            strategy=stale,
            phase="short_put",
            regime="normal",
        )

    def test_confirmed_same_day_reuses_target(self) -> None:
        """同日 confirmed 重跑：复用已持久化目标（幂等、不重决策）。"""
        live = self._live("confirmed")
        with (
            patch.object(LiveExecutionState, "load", return_value=live),
            patch("run_trade.executor._resolve_from_committed_strategy") as mock_resolve,
        ):
            target, _phase, _regime, proposed = _resolve_strategy_target(
                {"execution": {"one_decision_per_day": True}},
                execute=False, actual=None, decision_date="2026-07-10",
            )
        mock_resolve.assert_not_called()
        self.assertEqual(proposed, live.strategy)
        self.assertAlmostEqual(target["BTC-260731-90000-P"], -1.0)

    def test_partial_same_day_does_not_reuse_stale_strategy(self) -> None:
        """C3：partial 同日 retry 不得复用陈旧 strategy 当 proposed。
        partial 持久化时 committed_strategy = previous.strategy（=S_{N-1}，不含当日
        新开腿）；若 reuse 命中，reconcile 只遍历 S_{N-1}.shorts → 当日新开腿被静默
        丢弃（含其止盈元数据与权利金）。修复：reuse 仅对 confirmed 生效。"""
        live = self._live("partial")
        fresh = strategy_to_dict(WheelState(), {})
        with (
            patch.object(LiveExecutionState, "load", return_value=live),
            patch(
                "run_trade.executor._resolve_from_committed_strategy",
                return_value=({"BTC-260731-90000-P": -1.0}, "short_put", "normal", fresh),
            ) as mock_resolve,
        ):
            _target, _phase, _regime, proposed = _resolve_strategy_target(
                {"execution": {"one_decision_per_day": True}},
                execute=False, actual=None, decision_date="2026-07-10",
            )
        mock_resolve.assert_called_once()
        self.assertIsNot(proposed, live.strategy)


class ReconcilePremiumAndCoverTest(unittest.TestCase):
    def test_premium_reflects_all_fills_not_just_incremental(self) -> None:
        """C4+C5：committed premium 必须反映全部历史 fill。
        partial 把成交写入 previous.fills 但不写入 strategy.premium；旧 reconcile
        以 previous.strategy.premium 为底再叠加 new_fills，而 new_fills 又相对
        previous.fills 去重 → partial 期间成交被永久丢失。修复：从全量 fills 重建
        premium，并与独立 gross 累加器（expected_cashflow=总余额）交叉校验。"""
        sym = "BTC-260731-90000-P"
        # previous committed：premium 只含 A（B 在 partial 期间成交、未 commit）
        prev_st = WheelState(phase=WheelPhase.SHORT_PUT)
        prev_st.premium.credit(0.10, "fill A", "2026-07-09")
        previous_strategy = strategy_to_dict(prev_st, {})

        all_fills = [
            {"instrument": sym, "action": "sell", "order_id": "A",
             "filled_amount": 1.0, "average_price": 0.10, "fee": 0.0},
            {"instrument": sym, "action": "sell", "order_id": "B",
             "filled_amount": 1.0, "average_price": 0.05, "fee": 0.0},
            {"instrument": sym, "action": "sell", "order_id": "C",
             "filled_amount": 1.0, "average_price": 0.03, "fee": 0.0},
        ]
        new_fills = [all_fills[-1]]
        proposed = strategy_to_dict(
            WheelState(phase=WheelPhase.SHORT_PUT,
                       shorts=[ShortLeg(_put_quote(sym, mark=0.03), 0.03, "weekly", "P", 1.0)]),
            {},
        )
        # expected_cashflow = 总余额（独立 gross 累加器口径）；一致时不得告警
        with self.assertNoLogs("execution.strategy_state", level="WARNING"):
            committed, _ = reconcile_strategy_to_actual(
                *strategy_from_dict(proposed),
                {sym: -1.0},
                new_fills,
                decision_date="2026-07-10",
                previous_strategy=previous_strategy,
                all_fills=all_fills,
                expected_cashflow=0.10 + 0.05 + 0.03,
            )
        # 总余额必须含 A+B+C = 0.18（旧实现只给 0.10+0.03 = 0.13，丢 B 的 0.05）
        self.assertAlmostEqual(committed.premium.balance_btc, 0.18)

    def test_expected_cashflow_check_fires_on_divergence(self) -> None:
        """C5：expected_cashflow 对账不得是恒等式。修复后它对比从 all_fills 重建的
        总余额与独立 expected（总余额口径），二者偏离时必须告警（不再虚假安全）。"""
        sym = "BTC-260731-90000-P"
        fills = [{"instrument": sym, "action": "sell", "order_id": "x",
                  "filled_amount": 1.0, "average_price": 0.10, "fee": 0.0}]
        proposed = strategy_to_dict(
            WheelState(phase=WheelPhase.SHORT_PUT,
                       shorts=[ShortLeg(_put_quote(sym, mark=0.10), 0.10, "weekly", "P", 1.0)]),
            {},
        )
        with self.assertLogs("execution.strategy_state", level="WARNING") as cm:
            reconcile_strategy_to_actual(
                *strategy_from_dict(proposed),
                {sym: -1.0},
                fills,
                decision_date="2026-07-10",
                previous_strategy=None,
                all_fills=fills,
                expected_cashflow=0.999,  # 与真实总余额 0.10 不一致
            )
        self.assertTrue(any("不一致" in m for m in cm.output))

    def test_releases_call_cover_when_call_partial_fills(self) -> None:
        """L2：reconcile 用 actual 缩减 Call contracts 时必须同步释放 lot.matched，
        否则备兑 Call 容量被永久泄漏（保守型泄漏，侵蚀权利金收入能力）。"""
        lot = _open_lot(matched=1.0, remaining=1.0)
        call = OptionQuote(
            "BTC-260724-110000-C", "BTC", "20260724", 110_000, "C",
            mark_price=0.01, delta=0.20, index_price=100_000, timestamp=NOW,
        )
        st = WheelState(
            phase=WheelPhase.SHORT_CALL,
            shorts=[ShortLeg(call, 0.01, "weekly", "C", 1.0)],
            lots=[lot],
        )
        proposed = strategy_to_dict(st, {})
        committed, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            {call.raw_symbol: -0.4, PERP_COL: 10_000.0},  # 容忍内部分成交，perp 仍开仓
            [],
            decision_date="2026-07-10",
            previous_strategy=None,
        )
        self.assertAlmostEqual(committed.shorts[0].contracts, 0.4)
        # 释放 (1.0 - 0.4) = 0.6；旧实现 matched 残留 1.0
        self.assertAlmostEqual(committed.lots[0].matched_short_call_btc, 0.4)

    def test_releases_call_cover_when_call_closed_on_exchange(self) -> None:
        """L2（整腿平仓侧）：actual 已平的 short Call 必须释放其全部 cover。"""
        lot = _open_lot(matched=1.0, remaining=1.0)
        call = OptionQuote(
            "BTC-260724-110000-C", "BTC", "20260724", 110_000, "C",
            mark_price=0.01, delta=0.20, index_price=100_000, timestamp=NOW,
        )
        st = WheelState(
            phase=WheelPhase.SHORT_CALL,
            shorts=[ShortLeg(call, 0.01, "weekly", "C", 1.0)],
            lots=[lot],
        )
        proposed = strategy_to_dict(st, {})
        committed, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            {call.raw_symbol: 0.0, PERP_COL: 10_000.0},  # Call 已平、perp 仍开仓
            [],
            decision_date="2026-07-10",
            previous_strategy=None,
        )
        self.assertEqual(committed.shorts, [])
        # Call 全平 → 释放其全部 cover；旧实现 matched 残留 1.0
        self.assertAlmostEqual(committed.lots[0].matched_short_call_btc, 0.0)
        self.assertEqual(committed.lots[0].status, "open")  # perp 仍开 → lot 不应被强平


if __name__ == "__main__":
    unittest.main()
