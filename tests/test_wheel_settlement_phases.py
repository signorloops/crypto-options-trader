"""到期结算两阶段拆分的单元回归（P3 复审：_settle_expired_legs E 级复杂度）。

Phase 1（_cash_settle_expired_legs）：逐腿现金结算 + 收集 perp 转移意图，
  不直接触碰 perp_contracts / lots 增减。
Phase 2（_apply_perp_transfers）：按意图执行 call 平仓（cover 守恒）或
  put takeover（建 lot + 孤儿 Call 配平）。
A1/E4/F1/L1 的历史 bug 全部落在 Phase 2，必须各自可独立复现。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.perp import InversePerpSpec, btc_exposure_from_contracts
from models.symbols import OptionQuote
from strategy.actions import StrategyActionType
from strategy.lots import open_synthetic_lot
from strategy.wheel import ShortLeg, WheelConfig, WheelState
from strategy.wheel_lifecycle import (
    SettlementIntents,
    _apply_perp_transfers,
    _cash_settle_expired_legs,
    _settle_expired_legs,
)

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
DATE = pd.Timestamp("2026-07-10 09:00:00")
DS = "2026-07-10"


def _put(symbol: str, expiry: str, strike: float, *, mark: float = 0.05, delta: float = -0.25) -> OptionQuote:
    return OptionQuote(
        symbol, "BTC", expiry, strike, "P",
        mark_price=mark, delta=delta, index_price=90_000, timestamp=NOW,
    )


def _call(symbol: str, expiry: str, strike: float, *, mark: float = 0.03, delta: float = 0.25,
          spot: float = 90_000) -> OptionQuote:
    return OptionQuote(
        symbol, "BTC", expiry, strike, "C",
        mark_price=mark, delta=delta, index_price=spot, timestamp=NOW,
    )


def _lot(matched: float = 0.0, perp_contracts: float = 9_000.0, ref_price: float = 90_000.0):
    lot = open_synthetic_lot(
        source_put_symbol="BTC-260703-90000-P",
        settlement_event_id="settle:seed",
        option_contracts=1.0,
        perp_instrument=SPEC.symbol,
        perp_contracts=perp_contracts,
        perp_reference_price=ref_price,
        basis_strike_usd=90_000.0,
        opened_at=NOW,
    )
    lot.matched_short_call_btc = matched
    return lot


class CashSettlePhaseTest(unittest.TestCase):
    """Phase 1：纯逐腿现金结算 + 意图收集，不改 perp。"""

    def test_itm_weekly_put_records_takeover_intent(self) -> None:
        put = ShortLeg(_put("BTC-260710-105000-P", "20260710", 105_000), 0.05, "weekly", "P", 0.3)
        st = WheelState(shorts=[put])
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 100_000.0, DS, actions)

        self.assertEqual(st.shorts, [], "到期腿必须移除")
        self.assertEqual(st.perp_contracts, 0.0, "Phase 1 不得动 perp")
        self.assertEqual(st.lots, [], "Phase 1 不得建 lot")
        self.assertEqual(len(intents.put_takeovers), 1)
        leg, settlement, event_id = intents.put_takeovers[0]
        self.assertIs(leg, put)
        self.assertAlmostEqual(settlement, 0.3 * 5_000 / 100_000)
        self.assertEqual(event_id, f"settle:{DS}:BTC-260710-105000-P:0.3")
        self.assertEqual(intents.call_close_btc, 0.0)
        self.assertEqual(intents.pre_perp, 0.0)
        # 现金结算动作与 premium 扣减
        settle_actions = [a for a in actions if a.action_type == StrategyActionType.OPTION_SETTLEMENT]
        self.assertEqual(len(settle_actions), 1)
        self.assertAlmostEqual(st.premium.total_spent_btc, 0.3 * 5_000 / 100_000)
        self.assertEqual(logs, [], "ITM 周 Put 走 takeover 路径，Phase 1 不产生普通日志")

    def test_itm_weekly_call_records_close_intent_and_releases_cover(self) -> None:
        weekly = ShortLeg(_call("BTC-260710-120000-C", "20260710", 120_000, spot=150_000),
                          0.05, "weekly", "C", 0.7)
        daily = ShortLeg(_call("BTC-260713-140000-C", "20260713", 140_000, spot=150_000),
                         0.01, "daily", "C", 0.3)
        st = WheelState(shorts=[weekly, daily], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot(matched=1.0))
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 150_000.0, DS, actions)

        self.assertEqual([s.raw_symbol if hasattr(s, "raw_symbol") else s.quote.raw_symbol for s in st.shorts],
                         ["BTC-260713-140000-C"], "只有日 Call 留存")
        self.assertEqual(intents.pre_perp, 9_000.0, "pre_perp 必须是结算前快照")
        self.assertAlmostEqual(intents.call_close_btc, 0.7)
        self.assertAlmostEqual(intents.call_close_settle, 0.7 * 30_000 / 150_000)
        self.assertEqual(intents.put_takeovers, [])
        self.assertEqual(st.perp_contracts, 9_000.0, "Phase 1 不得动 perp")
        # 腿移除时 LIFO 释放 cover：1.0 - 0.7 = 0.3
        self.assertAlmostEqual(st.lots[0].matched_short_call_btc, 0.3)
        self.assertEqual(logs, [], "ITM 周 Call 的日志归 Phase 2 输出")

    def test_otm_and_daily_legs_settle_cash_without_intents(self) -> None:
        otm_put = ShortLeg(_put("BTC-260710-80000-P", "20260710", 80_000), 0.02, "weekly", "P", 0.5)
        itm_daily_put = ShortLeg(_put("BTC-260710-95000-P", "20260710", 95_000), 0.03, "daily", "P", 1.0)
        st = WheelState(shorts=[otm_put, itm_daily_put], perp_contracts=0.0)
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 90_000.0, DS, actions)

        self.assertEqual(st.shorts, [])
        self.assertEqual(intents.put_takeovers, [], "OTM 周 Put 不接管")
        self.assertEqual(intents.call_close_btc, 0.0, "日权 ITM 不触发 perp 平仓意图")
        self.assertTrue(any("OTM" in x and otm_put.quote.raw_symbol in x for x in logs))
        self.assertTrue(any("日权 P" in x and "ITM" in x for x in logs))
        # 只有日 Put ITM 结算扣款；OTM payoff=0
        self.assertAlmostEqual(st.premium.total_spent_btc, 5_000 / 90_000)
        self.assertEqual(len(actions), 2)

    def test_not_due_leg_is_untouched(self) -> None:
        put = ShortLeg(_put("BTC-260717-95000-P", "20260717", 95_000), 0.05, "weekly", "P", 1.0)
        st = WheelState(shorts=[put], perp_contracts=9_000.0)
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 90_000.0, DS, actions)

        self.assertEqual(logs, [])
        self.assertEqual(actions, [])
        self.assertEqual(len(st.shorts), 1)
        self.assertEqual(intents.pre_perp, 9_000.0)
        self.assertEqual(intents.put_takeovers, [])
        self.assertEqual(intents.call_close_btc, 0.0)
        self.assertAlmostEqual(st.premium.total_spent_btc, 0.0)


class PerpTransferPhaseTest(unittest.TestCase):
    """Phase 2：按意图执行 perp 转移。"""

    def test_put_takeover_opens_lots_and_allocates_orphan_call_cover(self) -> None:
        # 两笔 ITM 周 Put（Phase 1 已移除腿，仅意图携带 leg 引用）+ 孤儿 short Call
        put1 = ShortLeg(_put("BTC-260710-105000-P", "20260710", 105_000), 0.05, "weekly", "P", 0.3)
        put2 = ShortLeg(_put("BTC-260710-102000-P", "20260710", 102_000), 0.04, "weekly", "P", 0.7)
        orphan = ShortLeg(_call("BTC-260717-100000-C", "20260717", 100_000), 0.02, "weekly", "C", 0.2)
        st = WheelState(shorts=[orphan])
        intents = SettlementIntents(
            pre_perp=0.0,
            put_takeovers=[(put1, 0.015, "e1"), (put2, 0.014, "e2")],
        )
        actions: list = []

        logs = _apply_perp_transfers(st, 100_000.0, SPEC, DS, intents, actions)

        # 合计 synth 1.0 BTC → 10000 张；basis 取最后一笔 strike
        self.assertAlmostEqual(st.perp_contracts, 10_000.0)
        self.assertAlmostEqual(st.basis_strike, 102_000.0)
        self.assertEqual(len(st.lots), 2)
        self.assertAlmostEqual(st.lots[0].perp_contracts_opened, 3_000.0)
        self.assertAlmostEqual(st.lots[1].perp_contracts_opened, 7_000.0)
        # 审计 E4/F1：孤儿 Call 立即 FIFO 配平到新 lot
        self.assertAlmostEqual(st.lots[0].matched_short_call_btc, 0.2)
        self.assertAlmostEqual(st.lots[1].matched_short_call_btc, 0.0)
        rebalance = [a for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(len(rebalance), 1)
        self.assertEqual(rebalance[0].reason, "weekly_put_itm_takeover")
        self.assertAlmostEqual(rebalance[0].quantity_delta, 10_000.0)
        self.assertAlmostEqual(rebalance[0].metadata["synthetic_btc"], 1.0)
        self.assertAlmostEqual(rebalance[0].metadata["source_put_contracts"], 1.0)
        self.assertEqual(len(rebalance[0].metadata["lot_ids"]), 2)
        self.assertTrue(any("周期 Put 到期 ITM" in x for x in logs))

    def test_call_close_conserves_cover_for_remaining_calls(self) -> None:
        # 90k 接管 1 BTC → 9000 张；rally 到 150k 后敞口 0.6 < 到期 0.7 + 残余 0.3：
        # 只能平 0.6-0.3=0.3，否则残余 0.3 BTC 日 Call 变裸卖（A1/L1 历史病灶）。
        daily = ShortLeg(_call("BTC-260713-140000-C", "20260713", 140_000, spot=150_000),
                         0.01, "daily", "C", 0.3)
        st = WheelState(shorts=[daily], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot(matched=0.3))  # 周 Call 0.7 已在 Phase 1 释放
        intents = SettlementIntents(pre_perp=9_000.0, call_close_btc=0.7, call_close_settle=0.14)
        actions: list = []

        logs = _apply_perp_transfers(st, 150_000.0, SPEC, DS, intents, actions)

        self.assertAlmostEqual(st.perp_contracts, 4_500.0)
        perp_btc = btc_exposure_from_contracts(st.perp_contracts, 150_000.0, SPEC)
        self.assertGreaterEqual(perp_btc, 0.3 - 1e-12, "剩余 perp 敞口必须覆盖残余 short Call")
        lot = st.lots[0]
        self.assertEqual(lot.status, "partially_closed")
        self.assertAlmostEqual(lot.remaining_synthetic_btc, 0.7)
        rebalance = [a for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(len(rebalance), 1)
        self.assertEqual(rebalance[0].reason, "weekly_call_itm_close_perp")
        self.assertAlmostEqual(rebalance[0].quantity_delta, -4_500.0)
        self.assertAlmostEqual(rebalance[0].metadata["closed_synthetic_btc"], 0.3)
        self.assertTrue(any("保留 perp cover" in x for x in logs))
        self.assertTrue(any("周期 Call 到期 ITM" in x for x in logs))

    def test_call_close_fully_flattens_perp_and_lots(self) -> None:
        st = WheelState(shorts=[], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot(matched=0.0))
        intents = SettlementIntents(pre_perp=9_000.0, call_close_btc=0.7, call_close_settle=0.14)
        actions: list = []

        _apply_perp_transfers(st, 150_000.0, SPEC, DS, intents, actions)

        self.assertEqual(st.perp_contracts, 0.0)
        self.assertAlmostEqual(st.basis_strike, 0.0)
        self.assertEqual(st.lots[0].status, "closed", "perp 全平后幽灵 lot 必须强制关闭")
        self.assertAlmostEqual(st.lots[0].remaining_synthetic_btc, 0.0)

    def test_call_intent_takes_precedence_over_put_intent(self) -> None:
        # Phase 1 的意图互斥（pre_perp 门控），但路由器必须显式 call 优先：
        # 若未来意图来源放开，put 开仓也不得叠加在 call 平仓之上。
        daily = ShortLeg(_call("BTC-260713-140000-C", "20260713", 140_000, spot=150_000),
                         0.01, "daily", "C", 0.3)
        put = ShortLeg(_put("BTC-260710-105000-P", "20260710", 105_000), 0.05, "weekly", "P", 0.3)
        st = WheelState(shorts=[daily], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot(matched=0.3))
        intents = SettlementIntents(
            pre_perp=9_000.0,
            put_takeovers=[(put, 0.015, "e1")],
            call_close_btc=0.7,
            call_close_settle=0.14,
        )
        actions: list = []

        logs = _apply_perp_transfers(st, 150_000.0, SPEC, DS, intents, actions)

        self.assertEqual(len(st.lots), 1, "call 优先时不得再建 takeover lot")
        self.assertAlmostEqual(st.perp_contracts, 4_500.0)
        self.assertTrue(any("周期 Call 到期 ITM" in x for x in logs))
        self.assertFalse(any("周期 Put 到期 ITM" in x for x in logs))

    def test_no_intents_is_noop(self) -> None:
        st = WheelState(shorts=[], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot())
        intents = SettlementIntents(pre_perp=9_000.0)
        actions: list = []

        logs = _apply_perp_transfers(st, 100_000.0, SPEC, DS, intents, actions)

        self.assertEqual(logs, [])
        self.assertEqual(actions, [])
        self.assertAlmostEqual(st.perp_contracts, 9_000.0)
        self.assertEqual(st.lots[0].status, "open")


class SettlementPhasesIntegrationTest(unittest.TestCase):
    """混合场景 + 薄包装等价性。"""

    def test_same_day_itm_put_and_call_call_branch_wins(self) -> None:
        # 同日周 Put ITM + 周 Call ITM、结算前有 perp：Put 只现金结算不接管，
        # Call 按残余 cover 守恒缩减 perp——结果不得随 st.shorts 插入顺序变化。
        put = ShortLeg(_put("BTC-260710-95000-P", "20260710", 95_000), 0.05, "weekly", "P", 1.0)
        weekly_call = ShortLeg(_call("BTC-260710-85000-C", "20260710", 85_000), 0.04, "weekly", "C", 1.0)
        daily = ShortLeg(_call("BTC-260713-120000-C", "20260713", 120_000), 0.01, "daily", "C", 0.5)
        st = WheelState(shorts=[put, weekly_call, daily], perp_contracts=9_000.0, basis_strike=90_000.0)
        st.lots.append(_lot(matched=1.0))
        actions: list = []

        logs = _settle_expired_legs(st, DATE, 90_000.0, WheelConfig(), SPEC, DS, actions)

        self.assertEqual(len(st.shorts), 1)
        self.assertEqual(st.shorts[0].quote.raw_symbol, "BTC-260713-120000-C")
        # open 1.0 BTC，残余日 Call 0.5 → 只平 0.5，perp 剩 4500 张（0.5 BTC）
        self.assertAlmostEqual(st.perp_contracts, 4_500.0)
        perp_btc = btc_exposure_from_contracts(st.perp_contracts, 90_000.0, SPEC)
        self.assertGreaterEqual(perp_btc, 0.5 - 1e-12)
        self.assertEqual(len(st.lots), 1, "有 perp 时周 Put ITM 不得建 takeover lot")
        self.assertAlmostEqual(st.lots[0].remaining_synthetic_btc, 0.5)
        # Put 走现金结算日志，Call 走 perp 平仓日志
        self.assertTrue(any("周期权 P" in x and "ITM" in x for x in logs))
        self.assertTrue(any("周期 Call 到期 ITM" in x for x in logs))
        settle = [a for a in actions if a.action_type == StrategyActionType.OPTION_SETTLEMENT]
        rebalance = [a for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(len(settle), 2)
        self.assertEqual(len(rebalance), 1)
        self.assertAlmostEqual(st.premium.total_spent_btc, 2 * 5_000 / 90_000)

    def test_wrapper_matches_explicit_two_phase_pipeline(self) -> None:
        def make_state() -> WheelState:
            put1 = ShortLeg(_put("BTC-260710-105000-P", "20260710", 105_000), 0.05, "weekly", "P", 0.3)
            put2 = ShortLeg(_put("BTC-260710-102000-P", "20260710", 102_000), 0.04, "weekly", "P", 0.7)
            orphan = ShortLeg(_call("BTC-260717-100000-C", "20260717", 100_000), 0.02, "weekly", "C", 0.2)
            return WheelState(shorts=[put1, put2, orphan])

        via_wrapper = make_state()
        via_phases = make_state()
        actions_a: list = []
        actions_b: list = []

        logs_a = _settle_expired_legs(via_wrapper, DATE, 100_000.0, WheelConfig(), SPEC, DS, actions_a)
        logs_b1, intents = _cash_settle_expired_legs(via_phases, DATE, 100_000.0, DS, actions_b)
        logs_b = logs_b1 + _apply_perp_transfers(via_phases, 100_000.0, SPEC, DS, intents, actions_b)

        self.assertEqual(logs_a, logs_b)
        self.assertAlmostEqual(via_wrapper.perp_contracts, via_phases.perp_contracts)
        self.assertAlmostEqual(via_wrapper.perp_contracts, 10_000.0)
        self.assertAlmostEqual(via_wrapper.basis_strike, via_phases.basis_strike)
        self.assertEqual(len(via_wrapper.lots), len(via_phases.lots))
        self.assertAlmostEqual(
            sum(lot.remaining_synthetic_btc for lot in via_wrapper.lots),
            sum(lot.remaining_synthetic_btc for lot in via_phases.lots),
        )
        self.assertAlmostEqual(
            sum(lot.matched_short_call_btc for lot in via_wrapper.lots),
            sum(lot.matched_short_call_btc for lot in via_phases.lots),
        )
        sig = lambda acts: [(a.action_type, a.symbol, round(a.quantity_delta, 9)) for a in acts]  # noqa: E731
        self.assertEqual(sig(actions_a), sig(actions_b))
        self.assertEqual(len(actions_a), 3, "两笔结算 + 一笔 takeover rebalance")
        self.assertAlmostEqual(via_wrapper.premium.total_spent_btc, via_phases.premium.total_spent_btc)


if __name__ == "__main__":
    unittest.main()
