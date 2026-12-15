"""P0-5（交接文档 §6）：实盘状态必须以交易所确认事件为准。

Phase 3 / P0-5 MVP：风险拒绝不推进 committed state；手续费净入权利金账本；
成交重放幂等；committed strategy 单日决策；partial/plan 不 commit。
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from conftest import SHARED_NOW as NOW
from conftest import call_quote
from conftest import put_quote as _put_quote

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from data.historical import HistoricalMarketBundle, bundle_from_cache, cache_from_bundle
from deribit.orders_common import RebalanceResult
from execution.live_state import LiveExecutionState
from execution.strategy_state import (
    _fill_vwap_by_instrument,
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import MarginConfig
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from run_trade.executor import (
    _execute_live_target,
    _resolve_from_committed_strategy,
    _resolve_strategy_target,
)
from run_trade.session import _persist_live_state
from strategy.lots import UsdLot
from strategy.tail_engine.manager import _execute_strategy_target
from strategy.tail_engine.paper import PaperBroker
from strategy.wheel import ShortLeg, WheelConfig, WheelPhase, WheelState, run_wheel_day


def _open_lot() -> UsdLot:
    """周 Call@90k ITM 卖出 1 BTC 换得的 90,000 USD（空 perp 9000 张）。"""
    return UsdLot(
        lot_id="lot-abc",
        source_call_symbol="BTC-260717-90000-C",
        source_settlement_event_id="settle-1",
        option_contracts=1.0,
        strike_usd=90_000.0,
        usd_notional=90_000.0,
        perp_instrument="BTC-PERPETUAL",
        perp_contracts_opened=-9_000.0,
        opened_at=datetime(2026, 7, 17, 8, 0, tzinfo=UTC),
        remaining_usd=90_000.0,
        status="open",
    )


class LiveStateReconciliationTest(unittest.TestCase):
    def test_risk_rejection_leaves_strategy_state_untouched(self) -> None:
        date = pd.Timestamp("2026-07-10 09:00:00")
        quote = call_quote()  # BTC 本位：全币账户首腿是备兑 Call
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        state = WheelState()
        cfg = WheelConfig(
            iv_rank_min=0.0,
            margin=MarginConfig(max_mm_pct_calm=1.0, new_risk_limit_calm=1.0),
        )
        state, pos, _, actions = run_wheel_day(
            state, date, snap, 100_000, 0.5, cfg, return_actions=True,
        )
        self.assertEqual(len(state.shorts), 1)

        result = _execute_strategy_target(
            st=state,
            pos=pos,
            actions=actions,
            snap=snap,
            spot=100_000,
            date=date,
            ds="2026-07-10",
            regime="normal",
            mm_btc=0.99,
            mm_pct=0.99,
            mm_limit=0.10,
            premium_cursor=0,
            ledger=Ledger(initial_equity_btc=0.0),
            exec_book=PositionBook(),
            risk=RiskManager(strict=True),
            paper=PaperBroker(),
        )

        self.assertTrue(any(not d.approved for d in result.decisions))
        # 风险检查拒绝目标 ⇒ committed strategy state 不得前进（state hash 不变）
        self.assertEqual(state.shorts, [])
        self.assertEqual(state.premium.balance_btc, 0.0)

    def test_exchange_fees_net_against_realized_premium(self) -> None:
        captured: list[LiveExecutionState] = []
        fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "f-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
            "fee": 0.0003,
        }

        with (
            patch.object(LiveExecutionState, "load", return_value=None),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["f-1"],
                fills=[fill],
                phase="cash",
                regime="normal",
            )

        # realized premium 必须扣除交易所实际收取的手续费
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 0.10 - 0.0003)

    def test_same_fill_replay_counts_once(self) -> None:
        fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "f-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
        }
        previous = LiveExecutionState(gross_option_cashflow_btc=0.10, fills=[dict(fill)])
        captured: list[LiveExecutionState] = []

        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-11",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["f-1"],
                fills=[dict(fill)],
                phase="cash",
                regime="normal",
            )

        self.assertEqual(len(captured[0].fills), 1)
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 0.10)

    def test_restart_preserves_open_lot_via_committed_strategy(self) -> None:
        """有 committed strategy 时单日决策，lot 不被空状态重放清掉。"""
        st = WheelState(
            phase=WheelPhase.HOLD_USD,
            perp_contracts=-9_000.0,
            basis_strike=90_000.0,
            lots=[_open_lot()],
        )
        blob = strategy_to_dict(st, {})
        live = LiveExecutionState(
            decision_date="2026-07-09",
            status="confirmed",
            actual_positions={PERP_COL: -9_000.0},
            strategy=blob,
            phase="hold_usd",
        )
        quote = OptionQuote(
            "BTC-260724-110000-C",
            "BTC",
            "20260724",
            110_000,
            "C",
            mark_price=0.01,
            delta=0.20,
            index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
        )
        snap = OptionChainSnapshot("test", "BTC", quote.timestamp, [quote])
        day = pd.Timestamp("2026-07-10")
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([day]))
        factor = pd.DataFrame(
            {"iv_rank": [0.5], "atm_iv": [0.5], "regime": ["normal"]},
            index=uc.index,
        )
        cache = {"snapshots": [snap], "underlying_close": uc}

        import run_trade.executor as executor_mod

        with (
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
        ):
            target, phase, regime, proposed = _resolve_from_committed_strategy(
                {"wheel": {"decision_hour_utc": 9}, "risk": {"strict": False}, "tail": {"enabled": False}},
                live_state=live,
                decision_date="2026-07-10",
            )

        # 硬伤审查 #8：执行路径不再有任何全量 mark 重放入口
        self.assertFalse(hasattr(executor_mod, "run_step3"))
        proposed_st, _ = strategy_from_dict(proposed)
        self.assertEqual(len(proposed_st.lots), 1)
        self.assertEqual(proposed_st.lots[0].lot_id, "lot-abc")
        self.assertAlmostEqual(proposed_st.lots[0].remaining_usd, 90_000.0)
        self.assertIsInstance(target, dict)
        self.assertTrue(phase)
        self.assertEqual(regime, "normal")

    def test_partial_fill_commits_actual_contracts(self) -> None:
        quote = _put_quote(mark=0.05)
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.05, "weekly", "P", 1.0)],
        )
        proposed = strategy_to_dict(st, {})
        fills = [{
            "instrument": quote.raw_symbol,
            "action": "sell",
            "order_id": "partial-1",
            "filled_amount": 0.4,
            "average_price": 0.11,
            "fee": 0.0,
        }]
        actual = {quote.raw_symbol: -0.4}
        committed_st, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            actual,
            fills,
            decision_date="2026-07-10",
            previous_strategy=None,
        )
        self.assertEqual(len(committed_st.shorts), 1)
        self.assertAlmostEqual(committed_st.shorts[0].contracts, 0.4)
        self.assertAlmostEqual(committed_st.shorts[0].entry_mark, 0.11)

    def test_fill_price_not_mark_enters_premium_pool(self) -> None:
        quote = _put_quote(mark=0.50)  # mark 远高于成交价
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.50, "weekly", "P", 1.0)],
        )
        # propose 阶段可能已用 mark credit；commit 必须以 previous+fills 为准
        st.premium.credit(0.50, "mark ghost", "2026-07-10")
        proposed = strategy_to_dict(st, {})
        fills = [{
            "instrument": quote.raw_symbol,
            "action": "sell",
            "order_id": "px-1",
            "filled_amount": 1.0,
            "average_price": 0.10,
            "fee": 0.0003,
        }]
        committed_st, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            {quote.raw_symbol: -1.0},
            fills,
            decision_date="2026-07-10",
            previous_strategy=None,
            expected_cashflow=0.10 - 0.0003,
        )
        self.assertAlmostEqual(committed_st.premium.balance_btc, 0.10 - 0.0003)
        self.assertAlmostEqual(committed_st.shorts[0].entry_mark, 0.10)

    def test_plan_does_not_commit_strategy(self) -> None:
        old_blob = strategy_to_dict(
            WheelState(phase=WheelPhase.CASH, lots=[_open_lot()]),
            {},
        )
        previous = LiveExecutionState(
            decision_date="2026-07-09",
            strategy=old_blob,
            strategy_committed_at="2026-07-09T00:00:00+00:00",
        )
        captured: list[LiveExecutionState] = []
        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={"BTC-260731-90000-P": -1.0},
                actual={},
                order_ids=[],
                phase="short_put",
                regime="normal",
                strategy={"phase": "should_not_write"},
                commit_strategy=False,
            )
        self.assertEqual(captured[0].strategy, old_blob)
        self.assertEqual(captured[0].strategy_committed_at, "2026-07-09T00:00:00+00:00")

    def test_failed_execution_does_not_commit_strategy(self) -> None:
        old_blob = strategy_to_dict(WheelState(lots=[_open_lot()]), {})
        previous = LiveExecutionState(
            decision_date="2026-07-09",
            strategy=copy.deepcopy(old_blob),
            strategy_committed_at="old",
            fills=[],
        )
        captured: list[LiveExecutionState] = []

        class FakePerp:
            pass

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": [], "confirmed_orders": [], "executed": False},
                )()

        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(copy.deepcopy(state))),
            patch("run_trade.executor._actual_positions", return_value={}),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-60000-P": 1.0},
                perp_plan=None,
                target={"BTC-260731-60000-P": 1.0},
                actual={},
                decision_date="2026-07-10",
                phase="cash",
                regime="normal",
                proposed_strategy={
                    "phase": "new_should_not_commit",
                    "shorts": [],
                    "lots": [],
                    "wings": {},
                    "premium": {},
                    "perp_contracts": 0,
                    "basis_strike": 0,
                },
            )

        self.assertEqual(result, 1)
        self.assertEqual(captured[0].status, "partial")
        self.assertEqual(captured[0].strategy["lots"][0]["lot_id"], "lot-abc")
        self.assertEqual(captured[0].strategy_committed_at, "old")

    def _cold_start_env(self):
        put = OptionQuote(
            "BTC-260717-90000-P", "BTC", "20260717", 90_000, "P",
            mark_price=0.02, mark_iv=0.6, delta=-0.25, index_price=100_000,
            timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC),
        )
        wing = OptionQuote(
            "BTC-260925-60000-P", "BTC", "20260925", 60_000, "P",
            mark_price=0.004, mark_iv=0.7, delta=-0.05, index_price=100_000,
            timestamp=put.timestamp,
        )
        snap = OptionChainSnapshot("test", "BTC", put.timestamp, [put, wing])
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-07-10")]))
        factor = pd.DataFrame({"iv_rank": [0.1], "atm_iv": [0.5], "regime": ["normal"]}, index=uc.index)
        cache = {"snapshots": [snap], "underlying_close": uc}
        cfg = {
            "execution": {"one_decision_per_day": True},
            "wheel": {"decision_hour_utc": 9},
            "risk": {"strict": False},
            "tail": {"enabled": False},
        }
        return put, wing, cache, factor, cfg

    def test_cold_start_flat_account_is_single_day_from_empty_state(self) -> None:
        """硬伤审查 #8：冷启动不再重放历史终态；空账户从空状态单日决策。"""
        _put, _wing, cache, factor, cfg = self._cold_start_env()
        with (
            patch.object(LiveExecutionState, "load", return_value=None),
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
            patch("run_trade.executor.propose_live_day", wraps=__import__(
                "strategy.tail_engine.orchestrator", fromlist=["propose_live_day"],
            ).propose_live_day) as propose,
        ):
            target, phase, _regime, proposed = _resolve_strategy_target(
                cfg, execute=False, actual=None, decision_date="2026-07-10",
            )
        propose.assert_called_once()
        start_state = propose.call_args.args[0]
        self.assertEqual(start_state.shorts, [])
        self.assertEqual(start_state.perp_contracts, 0.0)
        self.assertEqual(target, {})  # iv_rank 0.1 < 门槛：空仓起步当日不开仓
        self.assertEqual(phase, "cash")
        self.assertIsNotNone(proposed)

    def test_cold_start_after_adopt_reconstructs_actual_positions(self) -> None:
        """--adopt-state 之后（无 strategy）：以交易所实际仓位为起点，目标保留这些仓位。"""
        put, wing, cache, factor, cfg = self._cold_start_env()
        # BTC 本位：0.5 张 90k Put 只有 20,000 USD（空 perp 2000 张）覆盖——剩余部分
        # 是裸 Put（下跌无界），P wing 仍被需要，因此 target 原样保留它
        actual = {put.raw_symbol: -0.5, wing.raw_symbol: 0.5, PERP_COL: -2_000.0}
        adopted = LiveExecutionState(
            decision_date="2026-07-09", status="confirmed",
            desired_positions=actual, actual_positions=actual, phase="adopted",
        )
        with (
            patch.object(LiveExecutionState, "load", return_value=adopted),
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
        ):
            target, _phase, _regime, proposed = _resolve_strategy_target(
                cfg, execute=False, actual=None, decision_date="2026-07-10",
            )
        self.assertAlmostEqual(target[put.raw_symbol], -0.5)
        self.assertAlmostEqual(target[wing.raw_symbol], 0.5)
        self.assertAlmostEqual(target[PERP_COL], -2_000.0)
        st, wings = strategy_from_dict(proposed)
        self.assertEqual([leg.quote.raw_symbol for leg in st.shorts], [put.raw_symbol])
        self.assertIn("P", wings)
        self.assertEqual(len(st.lots), 1, "空 perp 须带一个 USD lot（Put 覆盖来源）")
        self.assertAlmostEqual(st.lots[0].remaining_usd, 20_000.0)

    def test_cold_start_plan_drops_options_settled_since_adopt(self) -> None:
        """无凭据 --plan 以 adopt 记录的仓位为起点：其中此后已交割的期权不在当日
        快照里，旧实现直接抛「不在当前期权链快照中」。"""
        put, _wing, cache, factor, cfg = self._cold_start_env()
        expired = "BTC-260703-95000-P"
        adopted = LiveExecutionState(
            decision_date="2026-07-02", status="confirmed",
            desired_positions={}, actual_positions={expired: -1.0, put.raw_symbol: -0.5,
                                                    PERP_COL: -4_500.0},
            phase="adopted",
        )
        with (
            patch.object(LiveExecutionState, "load", return_value=adopted),
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
        ):
            target, _phase, _regime, _proposed = _resolve_strategy_target(
                cfg, execute=False, actual=None, decision_date="2026-07-10",
            )
        self.assertNotIn(expired, target)
        self.assertAlmostEqual(target[put.raw_symbol], -0.5)

    def test_cold_start_rejects_unrepresentable_positions(self) -> None:
        """策略不认识的仓位不得被 diff 静默平掉：多头 perp（BTC 本位从不持有）/ 快照外合约直接拒绝。"""
        from execution.strategy_state import strategy_from_positions

        _put, _wing, cache, _factor, _cfg = self._cold_start_env()
        snap = cache["snapshots"][0]
        for actual in ({PERP_COL: 1_000.0}, {"BTC-261225-50000-P": 1.0}):
            with self.assertRaises(RuntimeError):
                strategy_from_positions(actual, snap=snap, spot=100_000.0, decision_date="2026-07-10")


class DecisionTimeAndDeliveryTest(unittest.TestCase):
    """硬伤审查 #6：运行时刻守卫 + 到期腿按交易所交割价结算。"""

    def test_run_before_decision_hour_is_flagged(self) -> None:
        from run_trade.executor import decision_time_check

        cfg = {"wheel": {"decision_hour_utc": 9}}
        early = decision_time_check(cfg, "2026-07-10", now=pd.Timestamp("2026-07-10 07:30", tz="UTC"))
        self.assertIsNotNone(early)
        self.assertIn("08:00", early)
        self.assertIsNone(decision_time_check(cfg, "2026-07-10", now=pd.Timestamp("2026-07-10 09:05", tz="UTC")))

    def _committed_with_expired_leg(self):
        leg_quote = OptionQuote(
            "BTC-260709-110000-C", "BTC", "20260709", 110_000, "C",
            mark_price=0.01, delta=0.3, index_price=100_000,
            timestamp=datetime(2026, 7, 6, 9, 0, tzinfo=UTC),
        )
        st = WheelState(phase=WheelPhase.SHORT_CALL, shorts=[ShortLeg(leg_quote, 0.01, "weekly", "C", 1.0)])
        live = LiveExecutionState(
            decision_date="2026-07-08", status="confirmed",
            actual_positions={leg_quote.raw_symbol: -1.0}, strategy=strategy_to_dict(st, {}),
        )
        snap = OptionChainSnapshot("test", "BTC", datetime(2026, 7, 10, 9, 0, tzinfo=UTC), [_put_quote()])
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-07-10")]))
        factor = pd.DataFrame({"iv_rank": [0.1], "atm_iv": [0.5], "regime": ["normal"]}, index=uc.index)
        cfg = {"wheel": {"decision_hour_utc": 9}, "risk": {"strict": False}, "tail": {"enabled": False}}
        return live, snap, uc, factor, cfg

    def test_execute_refuses_when_expired_leg_has_no_delivery_price(self) -> None:
        live, snap, uc, factor, cfg = self._committed_with_expired_leg()
        cache = {"snapshots": [snap], "underlying_close": uc}  # 无 delivery_prices
        with (
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),self.assertRaises(RuntimeError) as ctx
        ):
            _resolve_from_committed_strategy(cfg, live_state=live, decision_date="2026-07-10", execute=True)
        self.assertIn("交割价", str(ctx.exception))

    def test_expired_leg_settles_at_its_own_expiry_delivery_price(self) -> None:
        """漏跑一天：07-09 到期的腿必须用 07-09 交割价，而非 07-10 的价/spot。"""
        live, snap, uc, factor, cfg = self._committed_with_expired_leg()
        delivery = pd.Series(
            [120_000.0, 80_000.0],
            index=pd.DatetimeIndex([pd.Timestamp("2026-07-09"), pd.Timestamp("2026-07-10")]),
        )
        cache = {"snapshots": [snap], "underlying_close": uc, "delivery_prices": delivery}
        with (
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
            patch("run_trade.executor.propose_live_day", wraps=__import__(
                "strategy.tail_engine.orchestrator", fromlist=["propose_live_day"],
            ).propose_live_day) as propose,
        ):
            _target, _phase, _regime, proposed = _resolve_from_committed_strategy(
                cfg, live_state=live, decision_date="2026-07-10", execute=True,
            )
        self.assertEqual(propose.call_args.kwargs["delivery_price"]["2026-07-09"], 120_000.0)
        st, _ = strategy_from_dict(proposed)
        # 120k 交割 → 110k call ITM → 卖币换 USD（空 perp）；若误用 07-10 的 80k 则 OTM、无 perp
        self.assertLess(st.perp_contracts, 0.0)

if __name__ == "__main__":
    unittest.main()


# ---- r13-C3 confirmed 复用（审计 #17 重组拆入）----


class ReuseDailyTargetTest(unittest.TestCase):
    def _live(self, status: str) -> LiveExecutionState:
        # confirmed 状态在实盘中已 reconcile 到成交仓位（含当日短腿）；
        # partial 状态仍保留 S_{N-1} 陈旧账本（不含当日新开腿），供 C3 回归验证。
        shorts = (
            [ShortLeg(quote=_put_quote(), entry_mark=0.02, tenor="weekly", option_type="P", contracts=1.0)]
            if status == "confirmed"
            else []
        )
        strategy = strategy_to_dict(WheelState(shorts=shorts, lots=[_open_lot()]), {})
        return LiveExecutionState(
            decision_date="2026-07-10",
            status=status,
            desired_positions={"BTC-260731-90000-P": -1.0},
            actual_positions={"BTC-260731-90000-P": -1.0},
            strategy=strategy,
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


# ---- r16-D3/bundle VWAP（审计 #17 重组拆入）----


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
        self.assertAlmostEqual(vwap[sym], 0.08)  # 第一批已平仓

    def test_fifo_partial_close_flat_and_reversal(self) -> None:
        def fill(side, qty, px):
            return {"instrument": "S", "action": side, "filled_amount": qty, "average_price": px}

        self.assertEqual(_fill_vwap_by_instrument([{**fill("buy", 1, 0.01), "reduce_only": True}]), {})
        fills = [fill("sell", 1, 0.02), fill("sell", 1, 0.01), fill("buy", 0.5, 0.005)]
        self.assertAlmostEqual(_fill_vwap_by_instrument(fills)["S"], 0.02 / 1.5)
        self.assertEqual(_fill_vwap_by_instrument([*fills, fill("buy", 1.5, 0.03)]), {})
        self.assertAlmostEqual(_fill_vwap_by_instrument([*fills, fill("buy", 2, 0.03)])["S"], 0.03)

    def test_reconcile_entry_mark_uses_sell_vwap(self) -> None:
        sym = "BTC-260731-90000-P"
        fills = [
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.10, "order_id": "a"},
            {"instrument": sym, "action": "buy", "filled_amount": 1.0, "average_price": 0.02, "order_id": "b"},
            {"instrument": sym, "action": "sell", "filled_amount": 1.0, "average_price": 0.08, "order_id": "c"},
        ]
        st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(_q16(sym, "20260731", 90_000, "P", mark=0.03), 0.03, "weekly", "P", 1.0)],
        )
        committed, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(strategy_to_dict(st, {})),
            {sym: -1.0},
            fills,
            decision_date="2026-07-10",
            all_fills=fills,
        )
        self.assertAlmostEqual(committed.shorts[0].entry_mark, 0.08)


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


# ---- 拆入类的模块级 helper（审计 #17）----


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


# ---- r16 拆入类专用 quote 工厂（kwargs 版，与本文件简版 _q 区分；审计 #17）----

def _q16(symbol, exp, strike, otype, *, mark=0.02, delta=0.25, spot=100_000.0, ts=None):
    return OptionQuote(
        symbol, "BTC", exp, strike, otype,
        mark_price=mark, delta=delta, index_price=spot,
        timestamp=ts or NOW,
    )


# ---- 执行各阶段异常的状态落盘（本轮缺陷修复）----


_OPTION_FILL = {
    "instrument": "BTC-260731-90000-P",
    "action": "sell",
    "order_id": "f-1",
    "order_state": "filled",
    "filled_amount": 1.0,
    "average_price": 0.10,
    "fee": 0.0,
}


class ExecutionExceptionDurabilityTest(unittest.TestCase):
    """下单/成交后各阶段异常都必须落 partial 状态（含已收集 fills）。

    旧实现只 ``except RuntimeError``：下单途中 KeyError/TypeError/ValueError
    直接崩出、连 partial 状态都不存；reconcile/commit 在 try 之外，订单全部
    成交后任何异常都让本轮 fills / 权利金现金流全部丢失，下次运行因本地
    状态与交易所不一致被拒，只能 --adopt-state。
    """

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.state_path = Path(self._dir.name) / "execution_state.json"

    def _run(self, rebalancer, perp, **overrides) -> int:
        """把 LiveExecutionState.load/save 重定向到 tmp 目录后跑 _execute_live_target。"""
        kwargs = dict(
            rebalancer=rebalancer,
            perp=perp,
            option_target={"BTC-260731-90000-P": -1.0},
            perp_plan=None,
            target={"BTC-260731-90000-P": -1.0},
            actual={},
            decision_date="2026-07-10",
            phase="short_put",
            regime="normal",
        )
        kwargs.update(overrides)
        real_load, real_save = LiveExecutionState.load, LiveExecutionState.save
        path = self.state_path

        def _load(*_args, **_kwargs):
            return real_load(path)

        def _save(state, *_args, **_kwargs):
            return real_save(state, path)

        with (
            patch.object(LiveExecutionState, "load", _load),
            patch.object(LiveExecutionState, "save", _save),
            patch("run_trade.executor._actual_positions", return_value={"BTC-260731-90000-P": -1.0}),
        ):
            return _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}}, **kwargs,
            )

    def _saved(self) -> LiveExecutionState | None:
        return LiveExecutionState.load(self.state_path)

    def test_order_phase_keyerror_still_persists_partial(self) -> None:
        class FakePerp:
            pass

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                raise KeyError("boom")

        result = self._run(FakeRebalancer(), FakePerp())

        self.assertEqual(result, 1)
        state = self._saved()
        self.assertIsNotNone(state, "下单途中异常也必须落 partial 状态")
        self.assertEqual(state.status, "partial")

    def test_mid_rebalance_exception_recovers_fills_from_plan(self) -> None:
        """execute_rebalance 中途抛出：已成交腿已原地写进传入的 option_plan，须取回落盘。"""

        class FakePerp:
            pass

        class FakeRebalancer:
            def execute_rebalance(self, target, *, plan, **kwargs):
                plan.confirmed_order_ids.append("f-1")
                plan.confirmed_orders.append(dict(_OPTION_FILL))
                raise KeyError("mid-boom")

        plan = RebalanceResult(
            currency="BTC", equity_btc=1.0,
            target_positions={"BTC-260731-90000-P": -1.0}, current_positions={},
        )
        result = self._run(FakeRebalancer(), FakePerp(), option_plan=plan)

        self.assertEqual(result, 1)
        state = self._saved()
        self.assertEqual(state.status, "partial")
        self.assertIn("f-1", state.order_ids)
        self.assertTrue(
            any(f.get("order_id") == "f-1" for f in state.fills),
            "execute_rebalance 中途异常不得丢掉 plan 上已记录的期权成交",
        )

    def test_order_phase_keyerror_keeps_collected_fills(self) -> None:
        class FakePerp:
            def execute_plan(self, *args, **kwargs):
                raise KeyError("perp-boom")

        class FakeRebalancer:
            def execute_rebalance(self, target, *, phase_hooks=None, **kwargs):
                for key in sorted(phase_hooks or {}):
                    phase_hooks[key]()
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": ["f-1"], "confirmed_orders": [dict(_OPTION_FILL)],
                     "executed": True},
                )()

        result = self._run(FakeRebalancer(), FakePerp(), perp_plan={"target_contracts": 5.0})

        self.assertEqual(result, 1)
        state = self._saved()
        self.assertEqual(state.status, "partial")
        self.assertTrue(
            any(f.get("order_id") == "f-1" for f in state.fills),
            "Perp 阶段异常不得丢掉已收集的期权 fills",
        )

    def test_reconcile_failure_after_match_still_persists_fills(self) -> None:
        class FakePerp:
            pass

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": ["f-1"], "confirmed_orders": [dict(_OPTION_FILL)],
                     "executed": True},
                )()

        proposed = {
            "phase": "short_put",
            "shorts": [],
            "lots": [],
            "wings": {},
            "premium": {},
            "perp_contracts": 0,
            "basis_strike": 0,
        }
        with patch(
            "run_trade.executor.reconcile_strategy_to_actual",
            side_effect=ValueError("boom"),
        ):
            result = self._run(FakeRebalancer(), FakePerp(), proposed_strategy=proposed)

        self.assertEqual(result, 1)
        state = self._saved()
        self.assertEqual(state.status, "partial")
        self.assertTrue(
            any(f.get("order_id") == "f-1" for f in state.fills),
            "成交后 reconcile 失败不得丢掉本轮 fills（权利金现金流）",
        )
        self.assertIsNone(state.strategy, "reconcile 失败不得推进 strategy")


# ---- F4（specs/tla/RunProtocol.tla SoundBasis）：陈旧 strategy 不得据以决策 ----


_P_OLD = "BTC-260717-90000-P"   # D1 卖出、仍未到期
_P_EXPIRING = "BTC-260710-90000-P"  # D1 卖出、D2 08:00 到期


def _strategy_with(symbol: str, expiry: str) -> dict:
    leg = ShortLeg(_q(symbol, expiry, 90_000, "P"), 0.02, "weekly", "P", 1.0)
    return strategy_to_dict(WheelState(phase=WheelPhase.SHORT_PUT, shorts=[leg]), {})


_STALE_CFG = {"execution": {"one_decision_per_day": True, "rebalance_threshold": 0.1}}


class StaleStrategyBasisTest(unittest.TestCase):

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "execution_state.json"
        real_load, real_save = LiveExecutionState.load, LiveExecutionState.save
        path = self.path
        for target, fn in (
            ("load", lambda *_a, **_k: real_load(path)),
            ("save", lambda state, *_a, **_k: real_save(state, path)),
        ):
            patcher = patch.object(LiveExecutionState, target, fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _store(self, *, status: str, day: str, actual: dict, strategy: dict | None) -> None:
        LiveExecutionState(
            decision_date=day, status=status,
            desired_positions=dict(actual), actual_positions=dict(actual),
            strategy=strategy, phase="short_put", regime="normal",
        ).save()

    def _resolve(self, *, actual, day, execute=True):
        with patch(
            "run_trade.executor._resolve_from_committed_strategy",
            return_value=({}, "short_put", "normal", {}),
        ) as mock_resolve:
            _resolve_strategy_target(copy.deepcopy(_STALE_CFG), execute=execute, actual=actual, decision_date=day)
        return mock_resolve

    def test_partial_next_day_converges_instead_of_deciding_from_stale_strategy(self) -> None:
        """反例 B：D1 买回 P_OLD 后卖新腿失败 → partial（strategy 仍含 P_OLD）。
        D2 若照旧 strategy 决策，会把已买回的 P_OLD 当作仍在、重新卖出。
        F4 曾在这里整体拒绝（审查 P1-1：次日起永久拒绝、紧急减仓一起停摆）；现在先按
        交易所仓位自动收敛，决策基于收敛后的账本——P_OLD 不在其中。"""
        self._store(status="partial", day="2026-07-09", actual={},
                    strategy=_strategy_with(_P_OLD, "20260717"))
        mock_resolve = self._resolve(actual={}, day="2026-07-10")
        mock_resolve.assert_called_once()
        basis = mock_resolve.call_args.kwargs["live_state"].strategy
        self.assertEqual(strategy_from_dict(basis)[0].shorts, [])
        saved = LiveExecutionState.load()
        self.assertEqual(saved.strategy, basis, "收敛结果须先落盘再决策")
        self.assertEqual(saved.audit_log[-1]["kind"], "auto_converge")

    def test_same_day_partial_redo_is_allowed(self) -> None:
        """同日 partial 重跑：strategy 为当日起点账本，同日重新 propose 收敛（C3）。"""
        self._store(status="partial", day="2026-07-10", actual={},
                    strategy=_strategy_with(_P_OLD, "20260717"))
        self._resolve(actual={}, day="2026-07-10").assert_called_once()

    def test_expired_leg_is_not_a_mismatch(self) -> None:
        """到期腿由交易所交割、由下一次 propose 结算：不算 strategy 陈旧。"""
        self._store(status="confirmed", day="2026-07-09", actual={_P_EXPIRING: -1.0},
                    strategy=_strategy_with(_P_EXPIRING, "20260710"))
        self._resolve(actual={}, day="2026-07-10").assert_called_once()

    def test_plan_mode_only_warns(self) -> None:
        """非 partial 的不一致（confirmed 但 strategy 陈旧）：plan 只告警，不收敛。"""
        self._store(status="confirmed", day="2026-07-09", actual={},
                    strategy=_strategy_with(_P_OLD, "20260717"))
        with self.assertLogs("run_trade.executor", level="WARNING") as logs:
            self._resolve(actual={}, day="2026-07-10", execute=False).assert_called_once()
        self.assertTrue(any("不一致" in line for line in logs.output))

    def test_plan_mode_partial_convergence_is_not_persisted(self) -> None:
        """plan 只在内存里收敛，不写状态文件。"""
        stale = _strategy_with(_P_OLD, "20260717")
        self._store(status="partial", day="2026-07-09", actual={}, strategy=stale)
        mock_resolve = self._resolve(actual={}, day="2026-07-10", execute=False)
        self.assertEqual(strategy_from_dict(mock_resolve.call_args.kwargs["live_state"].strategy)[0].shorts, [])
        saved = LiveExecutionState.load()
        self.assertEqual(saved.strategy, stale)
        self.assertEqual(saved.audit_log, [])

    def _adopt(self, actual: dict, *, index_price: float | None = 100_000.0) -> int:
        from run_trade.session import adopt_live_state

        class Rest:
            def private_get(self, method, params):
                return []

            def public_get(self, method, params):
                if index_price is None:
                    raise RuntimeError(method)
                return {"index_price": index_price}

        class Rebalancer:
            rest = Rest()

            def get_open_orders(self):
                return []

        class Perp:
            symbol = "BTC-PERPETUAL"

        with patch(
            "run_trade.session._prepare_live_context",
            return_value=(Rebalancer(), Perp(), None, dict(actual)),
        ):
            return adopt_live_state(copy.deepcopy(_STALE_CFG))

    def test_adopt_after_crash_does_not_redo_settlement(self) -> None:
        """反例 A：D1 strategy={P_EXPIRING}；D2 进程在建空 perp 后被杀，操作员 adopt。
        旧实现保留 {P_EXPIRING}@D1，D3 会把 D2 的结算再做一遍。F4 改为清空 strategy；
        审查 P1-1 改为按腿收敛：perp 自记录以来变过 → P_EXPIRING 不再结算，lots 按 perp 补齐。"""
        self._store(status="confirmed", day="2026-07-09", actual={_P_EXPIRING: -1.0},
                    strategy=_strategy_with(_P_EXPIRING, "20260710"))
        with patch("run_trade.session.pd.Timestamp.utcnow",
                   return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")):
            self.assertEqual(self._adopt({PERP_COL: -9000.0}), 0)
        state = LiveExecutionState.load()
        st, _wings = strategy_from_dict(state.strategy)
        self.assertEqual(st.shorts, [], "已由崩溃那一轮结算过的 P_EXPIRING 不得再结算")
        self.assertEqual(st.perp_contracts, -9000.0)
        self.assertAlmostEqual(sum(lot.remaining_usd for lot in st.lots), 90_000.0)
        self.assertEqual(state.actual_positions, {PERP_COL: -9000.0})
        self.assertEqual(state.audit_log[-1]["kind"], "adopt_converge")
        self.assertTrue(any(_P_EXPIRING in note for note in state.audit_log[-1]["notes"]))

    def test_adopt_falls_back_to_dropping_when_convergence_impossible(self) -> None:
        """无法收敛（perp 多出的 USD 无从计价：取不到指数价、也没有实盘 cache）→ 照旧清空。"""
        self._store(status="confirmed", day="2026-07-09", actual={_P_EXPIRING: -1.0},
                    strategy=_strategy_with(_P_EXPIRING, "20260710"))
        with patch("run_trade.session.pd.Timestamp.utcnow",
                   return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")), \
                patch("run_trade.convergence.load_cache", return_value=None):
            self.assertEqual(self._adopt({PERP_COL: -9000.0}, index_price=None), 0)
        state = LiveExecutionState.load()
        self.assertIsNone(state.strategy, "收敛不了的不一致 strategy 必须清空，下次由实际仓位重建")
        self.assertEqual(state.audit_log, [])

    def test_adopt_keeps_policy_of_legs_still_held(self) -> None:
        """不一致时仍持有的腿保留 tenor / exit policy / 止盈 / entry_mark（此前随 strategy 一起清空）。"""
        held = ShortLeg(_q(_P_OLD, "20260717", 90_000, "P"), 0.031, "daily", "P", 1.0,
                        exit_policy_id="daily_take_profit", take_profit_pct=0.5)
        gone = ShortLeg(_q("BTC-260717-80000-P", "20260717", 80_000, "P"), 0.02, "weekly", "P", 1.0)
        strategy = strategy_to_dict(WheelState(phase=WheelPhase.SHORT_PUT, shorts=[held, gone]), {})
        self._store(status="confirmed", day="2026-07-09",
                    actual={_P_OLD: -1.0, "BTC-260717-80000-P": -1.0}, strategy=strategy)
        with patch("run_trade.session.pd.Timestamp.utcnow",
                   return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")):
            self.assertEqual(self._adopt({_P_OLD: -1.0}), 0)
        legs = strategy_from_dict(LiveExecutionState.load().strategy)[0].shorts
        self.assertEqual([(leg.quote.raw_symbol, leg.tenor, leg.exit_policy_id, leg.take_profit_pct,
                           leg.entry_mark) for leg in legs],
                         [(_P_OLD, "daily", "daily_take_profit", 0.5, 0.031)])

    def test_adopt_keeps_consistent_strategy(self) -> None:
        """一致时保留 strategy：lots / basis / entry_mark 无法从仓位恢复。"""
        strategy = _strategy_with(_P_OLD, "20260717")
        self._store(status="partial", day="2026-07-09", actual={_P_OLD: -1.0}, strategy=strategy)
        with patch("run_trade.session.pd.Timestamp.utcnow",
                   return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")):
            self.assertEqual(self._adopt({_P_OLD: -1.0}), 0)
        self.assertEqual(LiveExecutionState.load().strategy, strategy)
