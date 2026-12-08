"""BTC 本位 Wheel 到期结算两阶段拆分的单元回归（ADR btc-base-wheel）。

Phase 1（_cash_settle_expired_legs）：逐腿现金结算 + 收集币/USD 转换意图，
  不直接触碰 perp_contracts / lots。
Phase 2（_apply_perp_transfers）：
  - 周 Put ITM → 用结算前持有的 USD 以 K_p 买回币（平 c×K_p USD 空 perp）；
  - 周 Call ITM → 以 K 卖币换 USD（开 c×K USD 空 perp + UsdLot）。
现金结算 + perp 转换 ≡ 实物交割：两条路径的 BTC 权益在任意终值 spot 下一致。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.perp import InversePerpSpec, perp_pnl_btc
from models.symbols import OptionQuote
from strategy.actions import StrategyActionType
from strategy.lots import open_usd_lot, short_perp_usd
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


def _usd_lot(usd: float = 90_000.0, strike: float = 90_000.0):
    return open_usd_lot(
        source_call_symbol="BTC-260703-90000-C",
        settlement_event_id="settle:seed",
        option_contracts=usd / strike,
        strike_usd=strike,
        perp_instrument=SPEC.symbol,
        perp_contracts=-usd / SPEC.contract_size_usd,
        opened_at=NOW,
    )


class CashSettlePhaseTest(unittest.TestCase):
    """Phase 1：纯逐腿现金结算 + 意图收集，不改 perp。"""

    def test_itm_weekly_call_records_sell_btc_intent(self) -> None:
        call = ShortLeg(_call("BTC-260710-100000-C", "20260710", 100_000), 0.03, "weekly", "C", 0.4)
        st = WheelState(shorts=[call])
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 125_000.0, DS, actions)

        self.assertEqual(st.shorts, [])
        self.assertEqual(st.perp_contracts, 0.0, "Phase 1 不得动 perp")
        self.assertEqual(st.lots, [])
        self.assertEqual(len(intents.call_assignments), 1)
        leg, settlement, event_id = intents.call_assignments[0]
        self.assertIs(leg, call)
        self.assertAlmostEqual(settlement, 0.4 * 25_000 / 125_000)
        self.assertEqual(event_id, f"settle:{DS}:BTC-260710-100000-C:0.4")
        self.assertEqual(intents.put_assignments, [])
        self.assertAlmostEqual(st.premium.total_spent_btc, settlement)
        self.assertEqual(logs, [], "ITM 周 Call 的日志归 Phase 2")

    def test_itm_weekly_put_records_buy_btc_intent(self) -> None:
        put = ShortLeg(_put("BTC-260710-90000-P", "20260710", 90_000), 0.05, "weekly", "P", 1.0)
        st = WheelState(shorts=[put], perp_contracts=-9_000.0)
        st.lots.append(_usd_lot())
        actions: list = []

        _logs, intents = _cash_settle_expired_legs(st, DATE, 80_000.0, DS, actions)

        self.assertEqual(intents.pre_perp, -9_000.0, "pre_perp 必须是结算前快照")
        self.assertEqual(len(intents.put_assignments), 1)
        self.assertAlmostEqual(intents.put_assignments[0][1], 10_000 / 80_000)
        self.assertEqual(st.perp_contracts, -9_000.0)
        self.assertEqual(intents.call_assignments, [])

    def test_otm_and_daily_legs_settle_cash_without_intents(self) -> None:
        otm_put = ShortLeg(_put("BTC-260710-80000-P", "20260710", 80_000), 0.02, "weekly", "P", 0.5)
        itm_daily_put = ShortLeg(_put("BTC-260710-95000-P", "20260710", 95_000), 0.03, "daily", "P", 1.0)
        st = WheelState(shorts=[otm_put, itm_daily_put], perp_contracts=-20_000.0)
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 90_000.0, DS, actions)

        self.assertEqual(st.shorts, [])
        self.assertEqual(intents.put_assignments, [], "OTM 周 Put / 日权不触发转换")
        self.assertEqual(intents.call_assignments, [])
        self.assertTrue(any("OTM" in x and otm_put.quote.raw_symbol in x for x in logs))
        self.assertTrue(any("日权 P" in x and "ITM" in x for x in logs))
        self.assertAlmostEqual(st.premium.total_spent_btc, 5_000 / 90_000)
        self.assertEqual(len(actions), 2)

    def test_not_due_leg_is_untouched(self) -> None:
        put = ShortLeg(_put("BTC-260717-95000-P", "20260717", 95_000), 0.05, "weekly", "P", 1.0)
        st = WheelState(shorts=[put], perp_contracts=-9_500.0)
        actions: list = []

        logs, intents = _cash_settle_expired_legs(st, DATE, 90_000.0, DS, actions)

        self.assertEqual((logs, actions), ([], []))
        self.assertEqual(len(st.shorts), 1)
        self.assertEqual(intents.put_assignments, [])
        self.assertEqual(intents.call_assignments, [])


class PerpTransferPhaseTest(unittest.TestCase):
    """Phase 2：按意图执行币 ⇄ USD 转换。"""

    def test_call_assignment_opens_short_perp_and_usd_lots(self) -> None:
        c1 = ShortLeg(_call("BTC-260710-100000-C", "20260710", 100_000), 0.03, "weekly", "C", 0.3)
        c2 = ShortLeg(_call("BTC-260710-110000-C", "20260710", 110_000), 0.02, "weekly", "C", 0.5)
        st = WheelState()
        intents = SettlementIntents(pre_perp=0.0, call_assignments=[(c1, 0.05, "e1"), (c2, 0.04, "e2")])
        actions: list = []

        logs = _apply_perp_transfers(st, 120_000.0, SPEC, DS, intents, actions)

        usd = 0.3 * 100_000 + 0.5 * 110_000
        self.assertAlmostEqual(st.perp_contracts, -usd / 10.0)
        self.assertEqual(len(st.lots), 2)
        self.assertAlmostEqual(st.lots[0].remaining_usd, 30_000.0)
        self.assertAlmostEqual(st.lots[1].perp_contracts_opened, -5_500.0)
        # basis = ΣUSD / ΣBTC = 85000 / 0.8
        self.assertAlmostEqual(st.basis_strike, usd / 0.8)
        rebalance = [a for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(len(rebalance), 1)
        self.assertEqual(rebalance[0].reason, "weekly_call_itm_sell_btc")
        self.assertAlmostEqual(rebalance[0].quantity_delta, -usd / 10.0)
        self.assertAlmostEqual(rebalance[0].metadata["usd_received"], usd)
        self.assertAlmostEqual(rebalance[0].metadata["btc_sold"], 0.8)
        self.assertTrue(any("卖币换" in x for x in logs))

    def test_put_assignment_buys_btc_back_with_usd(self) -> None:
        put = ShortLeg(_put("BTC-260710-85000-P", "20260710", 85_000), 0.05, "weekly", "P", 0.5)
        st = WheelState(perp_contracts=-9_000.0)
        st.lots.append(_usd_lot())
        intents = SettlementIntents(pre_perp=-9_000.0, put_assignments=[(put, 0.03, "e1")])
        actions: list = []

        logs = _apply_perp_transfers(st, 80_000.0, SPEC, DS, intents, actions)

        # 0.5 × 85000 = 42500 USD → 平 4250 张
        self.assertAlmostEqual(st.perp_contracts, -4_750.0)
        self.assertAlmostEqual(st.lots[0].remaining_usd, 47_500.0)
        self.assertEqual(st.lots[0].status, "partially_closed")
        rebalance = [a for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(rebalance[0].reason, "weekly_put_itm_buy_btc")
        self.assertAlmostEqual(rebalance[0].metadata["usd_spent"], 42_500.0)
        self.assertAlmostEqual(rebalance[0].metadata["btc_bought"], 0.5)
        self.assertTrue(any("买回币" in x for x in logs))

    def test_put_assignment_spending_all_usd_flattens_perp_and_lots(self) -> None:
        put = ShortLeg(_put("BTC-260710-90000-P", "20260710", 90_000), 0.05, "weekly", "P", 1.0)
        st = WheelState(perp_contracts=-9_000.0, basis_strike=90_000.0)
        st.lots.append(_usd_lot())
        intents = SettlementIntents(pre_perp=-9_000.0, put_assignments=[(put, 0.1, "e1")])

        _apply_perp_transfers(st, 80_000.0, SPEC, DS, intents, [])

        self.assertEqual(st.perp_contracts, 0.0)
        self.assertEqual(st.basis_strike, 0.0)
        self.assertEqual(st.lots[0].status, "closed")

    def test_naked_put_assignment_never_opens_long_perp(self) -> None:
        # 无 USD 覆盖（allow_naked_puts 才可能出现）：只现金结算，绝不开多头 perp
        put = ShortLeg(_put("BTC-260710-90000-P", "20260710", 90_000), 0.05, "weekly", "P", 1.0)
        st = WheelState()
        intents = SettlementIntents(pre_perp=0.0, put_assignments=[(put, 0.1, "e1")])
        actions: list = []

        logs = _apply_perp_transfers(st, 80_000.0, SPEC, DS, intents, actions)

        self.assertEqual(st.perp_contracts, 0.0)
        self.assertEqual(actions, [])
        self.assertTrue(any("无 USD 覆盖" in x for x in logs))

    def test_partially_covered_put_uses_only_held_usd(self) -> None:
        put = ShortLeg(_put("BTC-260710-90000-P", "20260710", 90_000), 0.05, "weekly", "P", 2.0)
        st = WheelState(perp_contracts=-9_000.0)
        st.lots.append(_usd_lot())
        intents = SettlementIntents(pre_perp=-9_000.0, put_assignments=[(put, 0.2, "e1")])
        actions: list = []

        logs = _apply_perp_transfers(st, 80_000.0, SPEC, DS, intents, actions)

        self.assertEqual(st.perp_contracts, 0.0, "只能花掉持有的 USD，不得翻成多头")
        self.assertAlmostEqual(actions[0].metadata["btc_bought"], 1.0)
        self.assertTrue(any("无覆盖" in x for x in logs))

    def test_no_intents_is_noop(self) -> None:
        st = WheelState(perp_contracts=-9_000.0, basis_strike=90_000.0)
        st.lots.append(_usd_lot())
        actions: list = []

        logs = _apply_perp_transfers(st, 100_000.0, SPEC, DS, SettlementIntents(pre_perp=-9_000.0), actions)

        self.assertEqual((logs, actions), ([], []))
        self.assertAlmostEqual(st.perp_contracts, -9_000.0)
        self.assertEqual(st.lots[0].status, "open")


class PhysicalDeliveryEquivalenceTest(unittest.TestCase):
    """现金结算 + perp 转换 ≡ 实物交割（BTC 权益在任意后续价格下一致）。"""

    def test_call_assignment_replicates_selling_btc_at_strike(self) -> None:
        k, c, s_t = 100_000.0, 0.6, 125_000.0
        call = ShortLeg(_call("BTC-260710-100000-C", "20260710", k), 0.03, "weekly", "C", c)
        st = WheelState(shorts=[call])
        _settle_expired_legs(st, DATE, s_t, WheelConfig(), SPEC, DS, [])
        settlement = c * (s_t - k) / s_t
        for s_later in (40_000.0, 100_000.0, 250_000.0):
            # 现金路径：1 BTC − 结算 + 空 perp 盈亏
            cash_path = 1.0 - settlement + perp_pnl_btc(st.perp_contracts, s_t, s_later, SPEC)
            # 实物路径：交出 c BTC，收 c·K USD（按 s_later 折 BTC）
            physical = 1.0 - c + c * k / s_later
            self.assertAlmostEqual(cash_path, physical, places=9, msg=f"s_later={s_later}")

    def test_put_assignment_replicates_buying_btc_at_strike(self) -> None:
        k, c, s_t = 90_000.0, 1.0, 70_000.0
        put = ShortLeg(_put("BTC-260710-90000-P", "20260710", k), 0.05, "weekly", "P", c)
        st = WheelState(shorts=[put], perp_contracts=-c * k / 10.0)
        st.lots.append(_usd_lot(usd=c * k, strike=k))
        _settle_expired_legs(st, DATE, s_t, WheelConfig(), SPEC, DS, [])
        self.assertEqual(st.perp_contracts, 0.0)
        self.assertEqual(short_perp_usd(st.perp_contracts, SPEC), 0.0)
        # 现金结算 (K−S)/S BTC 已付出，空 perp 在 S_t 平仓赚 c·K·(1/S_t − 1/S_0)，
        # 合计 = 用 c·K USD 买到 c BTC：权益增量 = c − c·K/S_t（在 S_t 计价 USD 后）
        settlement = c * (k - s_t) / s_t
        self.assertAlmostEqual(st.premium.total_spent_btc, settlement)


class SettlementPhasesIntegrationTest(unittest.TestCase):
    """混合场景 + 薄包装等价性。"""

    def test_same_day_itm_put_and_call_buys_back_then_sells(self) -> None:
        # 同日：旧 USD 覆盖的周 Put ITM + 用剩余币卖的周 Call ITM（价格先跌后回升的
        # 合成场景，仅检验顺序无关）：Put 先用旧 USD 买回币，Call 再卖币换新 USD。
        put = ShortLeg(_put("BTC-260710-95000-P", "20260710", 95_000), 0.05, "weekly", "P", 0.5)
        call = ShortLeg(_call("BTC-260710-85000-C", "20260710", 85_000), 0.04, "weekly", "C", 0.5)
        st = WheelState(shorts=[call, put], perp_contracts=-9_000.0)
        st.lots.append(_usd_lot())
        actions: list = []

        logs = _settle_expired_legs(st, DATE, 90_000.0, WheelConfig(), SPEC, DS, actions)

        # −9000 + 4750（买回）− 4250（卖出）= −8500
        self.assertAlmostEqual(st.perp_contracts, -8_500.0)
        reasons = [a.reason for a in actions if a.action_type == StrategyActionType.PERP_REBALANCE]
        self.assertEqual(reasons, ["weekly_put_itm_buy_btc", "weekly_call_itm_sell_btc"])
        self.assertTrue(any("买回币" in x for x in logs))
        self.assertTrue(any("卖币换" in x for x in logs))

        swapped = WheelState(shorts=[put, call], perp_contracts=-9_000.0)
        swapped.lots.append(_usd_lot())
        _settle_expired_legs(swapped, DATE, 90_000.0, WheelConfig(), SPEC, DS, [])
        self.assertAlmostEqual(swapped.perp_contracts, st.perp_contracts, msg="结果不随腿顺序变化")

    def test_wrapper_matches_explicit_two_phase_pipeline(self) -> None:
        def make_state() -> WheelState:
            c1 = ShortLeg(_call("BTC-260710-100000-C", "20260710", 100_000), 0.03, "weekly", "C", 0.3)
            c2 = ShortLeg(_call("BTC-260710-102000-C", "20260710", 102_000), 0.03, "weekly", "C", 0.7)
            other = ShortLeg(_call("BTC-260717-120000-C", "20260717", 120_000), 0.02, "weekly", "C", 0.2)
            return WheelState(shorts=[c1, c2, other])

        via_wrapper, via_phases = make_state(), make_state()
        actions_a: list = []
        actions_b: list = []
        logs_a = _settle_expired_legs(via_wrapper, DATE, 110_000.0, WheelConfig(), SPEC, DS, actions_a)
        logs_b1, intents = _cash_settle_expired_legs(via_phases, DATE, 110_000.0, DS, actions_b)
        logs_b = logs_b1 + _apply_perp_transfers(via_phases, 110_000.0, SPEC, DS, intents, actions_b)

        self.assertEqual(logs_a, logs_b)
        self.assertAlmostEqual(via_wrapper.perp_contracts, via_phases.perp_contracts)
        self.assertAlmostEqual(via_wrapper.perp_contracts, -(30_000 + 71_400) / 10.0)
        self.assertEqual(len(via_wrapper.lots), len(via_phases.lots))
        sig = lambda acts: [(a.action_type, a.symbol, round(a.quantity_delta, 9)) for a in acts]  # noqa: E731
        self.assertEqual(sig(actions_a), sig(actions_b))
        self.assertEqual(len(actions_a), 3, "两笔结算 + 一笔卖币 rebalance")


if __name__ == "__main__":
    unittest.main()
