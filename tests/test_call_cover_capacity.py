"""备兑 Call 容量守恒与释放。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_audit_r13…（L1 rally capacity / L2 reconcile 释放）
- test_audit_residuals…（A1 rally 平仓 / A2 force-reduce 释放）
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd
from conftest import SHARED_NOW as NOW
from conftest import put_quote as _put_quote

from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import MarginConfig
from models.perp import InversePerpSpec, btc_exposure_from_contracts, contracts_for_btc_exposure
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.lots import (
    SyntheticExposureLot,
    allocate_call_cover,
    call_cover_capacity_btc,
    open_synthetic_lot,
)
from strategy.tail_engine.manager import (
    _force_reduce_margin,
)
from strategy.wheel import (
    ShortLeg,
    WheelConfig,
    WheelPhase,
    WheelState,
    run_wheel_day,
)

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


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


TAIL = "BTC-25SEP26-60000-P"


SHORT = "BTC-24JUL26-90000-P"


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
        self.assertEqual(committed.lots[0].status, "open")


class AuditResidualA1Test(unittest.TestCase):
    def test_itm_call_on_rally_closes_all_lots_when_perp_flat(self) -> None:
        """A1: Put@90k → Call ITM@130k 全平 perp 后不得残留幽灵 lot / cover。"""
        spot_open = 90_000.0
        put = OptionQuote(
            "BTC-260102-100000-P", "BTC", "20260102", 100_000, "P",
            mark_price=0.12, delta=-0.8, index_price=spot_open,
            timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        )
        state = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(put, 0.12, "weekly", "P", 1.0)],
        )
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig(), perp_spec=SPEC)
        empty = OptionChainSnapshot(
            "Synthetic", "BTC", datetime(2026, 1, 2, 9, 0, tzinfo=UTC), [],
        )
        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), empty, spot_open, 0.0, cfg,
            return_actions=True,
        )
        self.assertGreater(state.perp_contracts, 0)
        self.assertTrue(any(lot.status != "closed" for lot in state.lots))

        # 分配备兑 Call，再在更高 spot 结算 ITM
        allocate_call_cover(state.lots, 1.0)
        call = OptionQuote(
            "BTC-260109-100000-C", "BTC", "20260109", 100_000, "C",
            mark_price=0.20, delta=0.9, index_price=130_000,
            timestamp=datetime(2026, 1, 8, 9, 0, tzinfo=UTC),
        )
        state.shorts = [ShortLeg(call, 0.02, "weekly", "C", 1.0)]
        state.phase = WheelPhase.SHORT_CALL
        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-09 09:00:00"), empty, 130_000.0, 0.0, cfg,
            return_actions=True,
        )

        self.assertAlmostEqual(state.perp_contracts, 0.0)
        self.assertTrue(all(lot.status == "closed" for lot in state.lots))
        cap = call_cover_capacity_btc(state.lots, state.shorts, state.perp_contracts, 130_000.0, SPEC)
        self.assertAlmostEqual(cap, 0.0)


class AuditResidualA2Test(unittest.TestCase):
    def test_force_reduce_releases_call_cover_allocation(self) -> None:
        """A2: 强平备兑 Call 必须释放 lot.matched，恢复 cover 容量。"""
        spot = 100_000.0
        now = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        call = OptionQuote(
            "BTC-260109-105000-C", "BTC", "20260109", 105_000, "C",
            mark_price=0.05, delta=0.3, index_price=spot, timestamp=now,
        )
        lot = open_synthetic_lot(
            source_put_symbol="BTC-PUT",
            settlement_event_id="e1",
            option_contracts=1.0,
            perp_instrument=SPEC.symbol,
            perp_contracts=contracts_for_btc_exposure(spot, 1.0, SPEC),
            perp_reference_price=spot,
            basis_strike_usd=90_000,
        )
        allocate_call_cover([lot], 1.0)
        state = WheelState(
            phase=WheelPhase.SHORT_CALL,
            shorts=[ShortLeg(call, 0.05, "weekly", "C", 1.0)],
            perp_contracts=lot.perp_contracts_opened,
            lots=[lot],
        )
        snap = OptionChainSnapshot("test", "BTC", now, [call])
        cfg = WheelConfig(
            margin=MarginConfig(
                equity_btc=1.0,
                new_risk_limit_calm=0.01,
                emergency_reduce_limit=0.01,
            ),
            perp_spec=SPEC,
        )

        self.assertAlmostEqual(lot.matched_short_call_btc, 1.0)
        _force_reduce_margin(
            state, snap, spot, pd.Timestamp("2026-01-02"), "2026-01-02",
            None, 0.0, cfg, "normal",
        )
        self.assertEqual(state.shorts, [])
        self.assertAlmostEqual(lot.matched_short_call_btc, 0.0)
        cap = call_cover_capacity_btc(state.lots, state.shorts, state.perp_contracts, spot, SPEC)
        # 1% 紧急线下 perp 也会被缩减（硬伤审查 #2：perp-only 超线止损）；A2 的不变量是
        # 「买回的 Call 不再占 cover」——容量 == 剩余 perp 的全部 BTC 敞口，一点不少。
        remaining_btc = btc_exposure_from_contracts(state.perp_contracts, spot, SPEC)
        self.assertGreater(remaining_btc, 0.0)
        self.assertAlmostEqual(cap, remaining_btc, places=6)


if __name__ == "__main__":
    unittest.main()


# ---- r16-E4/F1 裸 Call 护栏（审计 #17 重组拆入）----


class PreLotNakedCallTest(unittest.TestCase):
    def test_no_naked_call_before_perp_and_capacity_sees_orphans(self) -> None:
        """E4/F1：perp=0 不得卖裸 Call；即便历史孤儿 Call 存在，建 lot 后 capacity 也须看见它。"""
        day0 = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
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


# ---- 拆入类的模块级 helper（审计 #17）----


def _q(symbol, exp, strike, otype, *, mark=0.02, delta=0.25, spot=100_000.0, ts=None):
    return OptionQuote(
        symbol, "BTC", exp, strike, otype,
        mark_price=mark, delta=delta, index_price=spot,
        timestamp=ts or NOW,
    )
