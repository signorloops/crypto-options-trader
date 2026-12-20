"""审查 P1-1（docs/opus-deep-review.md）：partial 次日自动收敛 + 状态不一致时的降风险通道。

原场景（附录 A.3）：滚仓日 A 腿买回旧短腿成交、D 腿卖新短腿只成交一部分 → partial。
次日 committed strategy 仍是前一天的起点账本 → ``_check_strategy_basis`` 拒绝，之后
每天都拒绝；拒绝发生在 propose 之前，strict force-reduce 一起停摆；唯一出路
``--adopt-state`` 会清空 lots / entry_mark / exit policy。

本文件钉死：
- 次日不再拒绝：按交易所仓位自动收敛，保留 tenor / exit policy / 止盈 / entry_mark /
  USD lots，结果先落盘（audit_log）再决策；
- perp 转换没成交 → 重做结算（推迟一天的 C3 重跑）；已成交 → 绝不重做（不重复转换）；
- partial 落盘带 pending_strategy，confirmed / adopt 清空；
- 状态核对拒绝时降风险通道仍按实际仓位运行，只买回短腿，成交记账、状态不放行。
"""

from __future__ import annotations

import copy
import json
import math
import tempfile
import unittest
from dataclasses import asdict, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.orders_common import OrderPlan, RebalanceResult
from deribit.perp import PerpExecutor
from execution.live_state import (
    _FIELD_SHAPES,
    LiveExecutionState,
    StateContentError,
    StateReadError,
    load_emergency_events,
)
from execution.strategy_state import (
    UnrepresentablePositionsError,
    converge_partial_strategy,
    strategy_from_dict,
    strategy_to_dict,
)
from models.instruments import PERP_COL
from models.margin import MarginConfig
from models.option_math import parse_option_symbol
from models.perp import get_perp_spec
from models.symbols import OptionChainSnapshot, OptionQuote
from run_trade.emergency import emergency_reduce_on_refusal, plan_emergency_buybacks
from run_trade.executor import _execute_live_target, _resolve_strategy_target, run_strategy
from run_trade.session import _persist_live_state, persist_emergency_fills
from run_trade.state_errors import MarketDataUnavailable, StateConsistencyError
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import StaticMarket
from strategy.lots import UsdLot
from strategy.tail_engine.orchestrator import propose_live_day
from strategy.wheel import ShortLeg, WheelPhase, WheelState

D, D2 = "2026-07-09", "2026-07-10"          # partial 日 / 次日
TS_D = pd.Timestamp("2026-07-09 09:00", tz="UTC")
TS_D2 = pd.Timestamp("2026-07-10 09:00", tz="UTC")
NOW = datetime(2026, 7, 9, 9, 0, tzinfo=UTC)

A_OLD = "BTC-260717-110000-C"     # 旧周 Call，滚仓日买回
B_NEW = "BTC-260717-115000-C"     # 新周 Call，滚仓日只卖出 0.6 / 1.0
P_K = "BTC-260717-90000-P"        # 持有中的周 Put（partial 日没动）
C_DAILY = "BTC-260711-120000-C"   # 持有中的日权 Call（带止盈策略）
N_DAILY = "BTC-260711-85000-P"    # partial 日新开的日权 Put（部分成交）
E_DAILY = "BTC-260710-88000-P"    # partial 日新开、次日 08:00 到期的日权 Put
C_EXP = "BTC-260709-105000-C"     # S0 的周 Call，partial 日 08:00 到期（ITM）
P_NEW = "BTC-260717-95000-P"      # partial 日计划卖出的新周 Put（D 腿被屏障阻断）
SPEC = get_perp_spec("BTC-PERPETUAL")


def _quote(symbol: str, *, mark: float = 0.02, ts: datetime = NOW) -> OptionQuote:
    _, day, strike, kind = symbol.split("-")  # 本文件只用 YYMMDD 格式的合约名
    expiry = "20" + day
    return OptionQuote(
        symbol, "BTC", expiry, float(strike), kind,
        mark_price=mark, mark_iv=0.6, delta=-0.25 if kind == "P" else 0.25,
        index_price=100_000.0, timestamp=ts,
    )


def _leg(symbol: str, contracts: float, *, tenor: str = "weekly", entry: float = 0.02,
         policy: str = "default", tp: float | None = None) -> ShortLeg:
    q = _quote(symbol, mark=entry)
    return ShortLeg(q, entry, tenor, q.option_type, contracts, exit_policy_id=policy, take_profit_pct=tp)


def _lot(lot_id: str, usd: float, strike: float = 110_000.0) -> UsdLot:
    return UsdLot(
        lot_id=lot_id, source_call_symbol=C_EXP, source_settlement_event_id=f"settle:{lot_id}",
        option_contracts=usd / strike, strike_usd=strike, usd_notional=usd,
        perp_instrument="BTC-PERPETUAL", perp_contracts_opened=-usd / SPEC.contract_size_usd,
        opened_at=NOW, remaining_usd=usd,
    )


def _blob(shorts: list[ShortLeg], *, perp: float = 0.0, lots: list[UsdLot] | None = None,
          wings: dict | None = None) -> dict:
    st = WheelState(shorts=shorts, perp_contracts=perp, lots=list(lots or []))
    return strategy_to_dict(st, wings or {})


def _fill(symbol: str, action: str, qty: float, price: float, oid: str) -> dict:
    return {"instrument": symbol, "action": action, "order_id": oid,
            "filled_amount": qty, "average_price": price, "fee": 0.0}


def _no_quote(_symbol: str):
    return None


def _converge(committed, pending, *, recorded, actual, fills=(), quote_for=_no_quote, spot=100_000.0):
    return converge_partial_strategy(
        committed, pending, recorded=recorded, actual=actual, fills=list(fills),
        partial_decision_ts=TS_D, decision_ts=TS_D2, decision_date=D2,
        quote_for=quote_for, spot=spot, daily_max_dte=3, daily_take_profit_pct=0.8,
    )


def _shorts(st: WheelState) -> dict[str, ShortLeg]:
    return {leg.quote.raw_symbol: leg for leg in st.shorts}


class ConvergePartialStrategyTest(unittest.TestCase):
    """纯函数：按交易所仓位重建，保留能确定的策略字段。"""

    def test_roll_day_partial_keeps_new_leg_policy_and_fill_price(self) -> None:
        s0 = _blob([_leg(A_OLD, 1.0, entry=0.010)])
        s1 = _blob([_leg(B_NEW, 1.0, entry=0.012, policy="weekly_custom", tp=0.55)])
        fills = [_fill(A_OLD, "buy", 1.0, 0.005, "a1"), _fill(B_NEW, "sell", 0.6, 0.013, "d1")]
        st, wings, audit = _converge(s0, s1, recorded={B_NEW: -0.6}, actual={B_NEW: -0.6}, fills=fills)
        legs = _shorts(st)
        self.assertEqual(list(legs), [B_NEW], "已买回的 A_OLD 不得留在账本里（反例 B）")
        leg = legs[B_NEW]
        self.assertAlmostEqual(leg.contracts, 0.6)
        self.assertEqual((leg.tenor, leg.exit_policy_id, leg.take_profit_pct), ("weekly", "weekly_custom", 0.55))
        self.assertAlmostEqual(leg.entry_mark, 0.013, msg="entry_mark 取成交 VWAP，而非 paper mark")
        self.assertEqual(st.phase, WheelPhase.SHORT_CALL)
        self.assertAlmostEqual(st.premium.balance_btc, 0.6 * 0.013 - 0.005)
        self.assertEqual(wings, {})
        self.assertEqual((audit["base"], audit["legs"][B_NEW]), ("pending", "pending"))

    def test_held_legs_keep_daily_take_profit_and_lots_survive(self) -> None:
        lot = _lot("lot-abc", 90_000.0)
        held = [_leg(P_K, 1.0, entry=0.02), _leg(C_DAILY, 1.0, tenor="daily", entry=0.03,
                                                   policy="daily_take_profit", tp=0.5)]
        s0 = _blob(held, perp=-9_000.0, lots=[lot])
        s1 = _blob([*copy.deepcopy(held), _leg(N_DAILY, 1.0, tenor="daily", policy="daily_take_profit", tp=0.8)],
                   perp=-9_000.0, lots=[lot])
        actual = {P_K: -1.0, C_DAILY: -1.0, N_DAILY: -0.3, PERP_COL: -9_000.0}
        st, _wings, audit = _converge(s0, s1, recorded=actual, actual=actual,
                                      fills=[_fill(N_DAILY, "sell", 0.3, 0.011, "n1")])
        legs = _shorts(st)
        self.assertEqual(set(legs), {P_K, C_DAILY, N_DAILY})
        self.assertEqual((legs[C_DAILY].exit_policy_id, legs[C_DAILY].take_profit_pct), ("daily_take_profit", 0.5))
        self.assertAlmostEqual(legs[C_DAILY].entry_mark, 0.03)
        self.assertEqual((legs[N_DAILY].take_profit_pct, legs[N_DAILY].contracts), (0.8, 0.3))
        self.assertEqual([lt.lot_id for lt in st.lots], ["lot-abc"], "perp 没变：USD lot 原样保留")
        self.assertAlmostEqual(st.lots[0].remaining_usd, 90_000.0)
        self.assertAlmostEqual(st.basis_strike, 110_000.0)
        self.assertEqual(st.perp_contracts, -9_000.0)
        self.assertEqual(st.phase, WheelPhase.SHORT_PUT)
        self.assertEqual(audit["lots"], "kept")

    def _itm_call_day(self):
        """S0：持 C_EXP（partial 日 08:00 到期 ITM）；S1：已结算它、卖币换 USD（空 perp）、计划卖新 Put。"""
        s0 = _blob([_leg(C_EXP, 1.0)])
        s1 = _blob([_leg(P_NEW, 1.0)], perp=-11_000.0, lots=[_lot("lot-new", 110_000.0)])
        return s0, s1

    def test_unexecuted_conversion_is_redone_next_day(self) -> None:
        """perp 加仓 hook 失败（D 腿被屏障阻断）：交易所 perp = S0 → 保留 C_EXP，次日重做结算与转换。"""
        s0, s1 = self._itm_call_day()
        st, _wings, audit = _converge(s0, s1, recorded={}, actual={})
        self.assertEqual(audit["base"], "committed")
        self.assertEqual(audit["redo_settlement"], [C_EXP])
        self.assertEqual(list(_shorts(st)), [C_EXP])
        self.assertEqual((st.perp_contracts, st.lots), (0.0, []))

    def test_executed_conversion_is_never_redone(self) -> None:
        """perp 转换已成交（交易所 perp = S1）：不得再结算 C_EXP（否则重复卖币换 USD）。"""
        s0, s1 = self._itm_call_day()
        st, _wings, audit = _converge(s0, s1, recorded={PERP_COL: -11_000.0}, actual={PERP_COL: -11_000.0})
        self.assertEqual((audit["base"], audit["redo_settlement"]), ("pending", []))
        self.assertEqual(st.shorts, [])
        self.assertEqual([lt.lot_id for lt in st.lots], ["lot-new"])
        self.assertEqual(st.phase, WheelPhase.HOLD_USD)

    def test_partially_executed_conversion_shrinks_lots_and_does_not_redo(self) -> None:
        s0, s1 = self._itm_call_day()
        st, _wings, audit = _converge(s0, s1, recorded={PERP_COL: -5_000.0}, actual={PERP_COL: -5_000.0})
        self.assertEqual((audit["base"], audit["redo_settlement"]), ("pending", []))
        self.assertEqual(st.shorts, [])
        self.assertAlmostEqual(st.lots[0].remaining_usd, 50_000.0)
        self.assertEqual(st.lots[0].status, "partially_closed")
        self.assertAlmostEqual(st.basis_strike, 110_000.0)

    def test_perp_beyond_both_books_adds_lot_at_spot(self) -> None:
        s0 = _blob([], perp=-9_000.0, lots=[_lot("lot-abc", 90_000.0)])
        s1 = _blob([], perp=-9_000.0, lots=[_lot("lot-abc", 90_000.0)])
        st, _wings, audit = _converge(s0, s1, recorded={PERP_COL: -12_000.0},
                                      actual={PERP_COL: -12_000.0}, spot=100_000.0)
        self.assertEqual(len(st.lots), 2)
        self.assertAlmostEqual(st.lots[1].remaining_usd, 30_000.0)
        self.assertAlmostEqual(st.lots[1].strike_usd, 100_000.0)
        self.assertIn("added", audit["lots"])

    def test_leg_held_at_partial_end_and_expired_since_is_kept_for_settlement(self) -> None:
        """partial 日新开、次日 08:00 已交割的腿：实时仓位里没有，但策略还没结算它。"""
        s1 = _blob([_leg(E_DAILY, 1.0, tenor="daily", policy="daily_take_profit", tp=0.8)])
        st, _wings, audit = _converge(_blob([]), s1, recorded={E_DAILY: -1.0}, actual={})
        self.assertEqual(list(_shorts(st)), [E_DAILY])
        self.assertEqual(audit["legs"][E_DAILY], "pending")

    def test_unknown_live_leg_is_rebuilt_from_snapshot_with_tenor_policy(self) -> None:
        quotes = {N_DAILY: _quote(N_DAILY, mark=0.007, ts=datetime(2026, 7, 10, 9, tzinfo=UTC))}
        st, _wings, audit = _converge(_blob([]), None, recorded={N_DAILY: -0.5}, actual={N_DAILY: -0.5},
                                      quote_for=quotes.get)
        leg = _shorts(st)[N_DAILY]
        self.assertEqual((leg.tenor, leg.exit_policy_id, leg.take_profit_pct), ("daily", "daily_take_profit", 0.8))
        self.assertAlmostEqual(leg.entry_mark, 0.007)
        self.assertEqual(audit["legs"][N_DAILY], "rebuilt")

    def test_unrepresentable_positions_raise(self) -> None:
        for actual in ({"BTC-261225-50000-P": -1.0}, {PERP_COL: 1_000.0}):
            with self.assertRaises(RuntimeError):
                _converge(_blob([]), None, recorded=actual, actual=actual)
        two_put_wings = {"BTC-260925-60000-P": 1.0, "BTC-260925-55000-P": 1.0}
        quotes = {sym: _quote(sym) for sym in two_put_wings}
        with self.assertRaises(RuntimeError):
            _converge(_blob([]), None, recorded=two_put_wings, actual=two_put_wings, quote_for=quotes.get)

    def test_second_convergence_is_idempotent(self) -> None:
        """收敛结果落盘后本轮若崩溃在下单前，再收敛一次（pending 已清空）得到同一账本。"""
        lot = _lot("lot-abc", 90_000.0)
        s0 = _blob([_leg(C_EXP, 1.0), _leg(P_K, 1.0)], perp=-9_000.0, lots=[lot])
        s1 = _blob([_leg(P_K, 1.0), _leg(E_DAILY, 1.0, tenor="daily", tp=0.8)],
                   perp=-20_000.0, lots=[lot, _lot("lot-new", 110_000.0)])
        recorded = {P_K: -1.0, E_DAILY: -1.0, PERP_COL: -9_000.0}
        actual = {P_K: -1.0, PERP_COL: -9_000.0}
        first, w1, audit1 = _converge(s0, s1, recorded=recorded, actual=actual)
        self.assertEqual(audit1["redo_settlement"], [C_EXP])
        second, _w2, audit2 = _converge(strategy_to_dict(first, w1), None, recorded=recorded, actual=actual)
        self.assertEqual(audit2["book"], audit1["book"])
        self.assertEqual(
            {s: (leg.contracts, leg.tenor, leg.take_profit_pct) for s, leg in _shorts(first).items()},
            {s: (leg.contracts, leg.tenor, leg.take_profit_pct) for s, leg in _shorts(second).items()},
        )
        self.assertEqual([lt.lot_id for lt in second.lots], ["lot-abc"])


class _StateFileMixin:
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = Path(self._dir.name) / "execution_state.json"
        state_path_patch = patch("execution.live_state.LIVE_STATE_PATH", self.path)
        state_path_patch.start()
        self.addCleanup(state_path_patch.stop)


_CFG = {
    "execution": {"one_decision_per_day": True, "rebalance_threshold": 0.1},
    "wheel": {"decision_hour_utc": 9},
    "risk": {"strict": False},
    "tail": {"enabled": False},
}


class ReviewA3RegressionTest(_StateFileMixin, unittest.TestCase):
    """附录 A.3 原场景，经 _resolve_strategy_target（execute=True）完整走一遍。"""

    def _a3_state(self, *, pending: dict | None) -> None:
        prev = _blob([_leg(A_OLD, 1.0, entry=0.01)])
        LiveExecutionState(
            decision_date=D, status="partial",
            desired_positions={B_NEW: -1.0}, actual_positions={B_NEW: -0.6},
            fills=[_fill(A_OLD, "buy", 1.0, 0.005, "a1"), _fill(B_NEW, "sell", 0.6, 0.013, "d1")],
            gross_option_cashflow_btc=0.6 * 0.013 - 0.005,
            strategy=prev, pending_strategy=pending,
        ).save()

    def _resolve_capturing_basis(self, actual: dict, cache: dict | None = None):
        captured = {}

        def fake_propose(cfg, *, st, wings, decision_date, execute, cache=None):
            captured.update(st=copy.deepcopy(st), wings=dict(wings))
            return {}, st.phase.value, "normal", strategy_to_dict(st, wings)

        with (
            patch("run_trade.executor._propose_single_day", side_effect=fake_propose),
            patch("run_trade.executor.load_cache", return_value=cache or {}),
        ):
            _resolve_strategy_target(copy.deepcopy(_CFG), execute=True, actual=actual, decision_date=D2)
        return captured

    def test_next_day_execute_no_longer_refuses(self) -> None:
        """修复前：RuntimeError「committed strategy 与交易所仓位不一致」→ 退出码 1，每天如此。"""
        self._a3_state(pending=_blob([_leg(B_NEW, 1.0, entry=0.012, policy="weekly_custom", tp=0.6)]))
        basis = self._resolve_capturing_basis({B_NEW: -0.6})["st"]
        leg = _shorts(basis)[B_NEW]
        self.assertEqual((leg.contracts, leg.exit_policy_id, leg.take_profit_pct), (0.6, "weekly_custom", 0.6))
        self.assertAlmostEqual(leg.entry_mark, 0.013)
        self.assertNotIn(A_OLD, _shorts(basis))
        saved = LiveExecutionState.load()
        self.assertIsNone(saved.pending_strategy)
        self.assertEqual((saved.status, saved.decision_date), ("partial", D), "收敛只换 strategy，不改运行记录")
        self.assertEqual(saved.actual_positions, {B_NEW: -0.6})
        self.assertEqual(saved.audit_log[-1]["kind"], "auto_converge")
        self.assertEqual(saved.audit_log[-1]["partial_date"], D)

    def test_legacy_partial_without_pending_rebuilds_unknown_leg_from_snapshot(self) -> None:
        """修复前落盘的 partial（无 pending_strategy）：新腿按快照重建，A_OLD 仍被剔除。"""
        self._a3_state(pending=None)
        snap = OptionChainSnapshot("t", "BTC", datetime(2026, 7, 10, 9, tzinfo=UTC), [_quote(B_NEW, mark=0.011)])
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D2)]))
        basis = self._resolve_capturing_basis({B_NEW: -0.6}, cache={"snapshots": [snap], "underlying_close": uc})["st"]
        self.assertEqual(list(_shorts(basis)), [B_NEW])
        self.assertAlmostEqual(_shorts(basis)[B_NEW].entry_mark, 0.013)
        self.assertEqual(LiveExecutionState.load().audit_log[-1]["legs"], {B_NEW: "rebuilt"})

    def test_crash_mismatch_is_still_refused(self) -> None:
        """收敛只处理 partial 记录了的仓位；交易所与记录不符（崩溃 / 手工单）仍拒绝。"""
        self._a3_state(pending=None)
        with self.assertRaises(RuntimeError) as ctx:
            self._resolve_capturing_basis({B_NEW: -1.0})
        self.assertIn("本地状态与交易所仓位不一致", str(ctx.exception))
        self.assertEqual(LiveExecutionState.load().audit_log, [])


class RedoSettlementEndToEndTest(_StateFileMixin, unittest.TestCase):
    """收敛结果喂给真实 propose_live_day：转换没成交 → 次日补做；已成交 → 不重复。"""

    def _env(self, actual: dict):
        s0 = _blob([_leg(C_EXP, 1.0, entry=0.01)])
        s1 = _blob([_leg(P_NEW, 1.0)], perp=-11_000.0, lots=[_lot("lot-new", 110_000.0)])
        LiveExecutionState(
            decision_date=D, status="partial", actual_positions=dict(actual),
            strategy=s0, pending_strategy=s1,
        ).save()
        snap = OptionChainSnapshot("t", "BTC", datetime(2026, 7, 10, 9, tzinfo=UTC), [_quote(P_K)])
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D2)]))
        factor = pd.DataFrame({"iv_rank": [0.1], "atm_iv": [0.5], "regime": ["normal"]}, index=uc.index)
        delivery = pd.Series([120_000.0], index=pd.DatetimeIndex([pd.Timestamp(D)]))
        cache = {"snapshots": [snap], "underlying_close": uc, "delivery_prices": delivery}
        return cache, factor

    def _resolve(self, actual: dict):
        cache, factor = self._env(actual)
        with (
            patch("run_trade.executor.load_cache", return_value=cache),
            patch("run_trade.executor.run_step2", return_value=factor),
            patch("run_trade.executor.propose_live_day", wraps=propose_live_day) as propose,
        ):
            target, _phase, _regime, proposed = _resolve_strategy_target(
                copy.deepcopy(_CFG), execute=True, actual=actual, decision_date=D2,
            )
        return target, proposed, propose

    def _basis_shorts(self) -> list[str]:
        # propose_live_day 原地推进传入的 st（结算后移除到期腿），起点账本看落盘的收敛结果
        return [leg.quote.raw_symbol for leg in strategy_from_dict(LiveExecutionState.load().strategy)[0].shorts]

    def test_conversion_missed_on_partial_day_is_done_next_day(self) -> None:
        target, proposed, propose = self._resolve({})
        propose.assert_called_once()
        self.assertEqual(self._basis_shorts(), [C_EXP])
        # 07-09 交割价 120k > 105k：Call ITM → 以 K 卖币换 USD = 空 perp 10,500 张
        self.assertAlmostEqual(target[PERP_COL], -10_500.0)
        st, _ = strategy_from_dict(proposed)
        self.assertEqual(st.lots[0].source_call_symbol, C_EXP)

    def test_conversion_already_executed_is_not_repeated(self) -> None:
        target, proposed, propose = self._resolve({PERP_COL: -11_000.0})
        propose.assert_called_once()
        self.assertEqual(self._basis_shorts(), [])
        self.assertAlmostEqual(target[PERP_COL], -11_000.0, msg="不得再卖一次币（重复转换）")
        st, _ = strategy_from_dict(proposed)
        self.assertEqual([lt.lot_id for lt in st.lots], ["lot-new"])


class PendingStrategyPersistenceTest(_StateFileMixin, unittest.TestCase):
    """partial 落盘 pending_strategy；confirmed / adopt 清空；audit_log 跨轮保留。"""

    class _Rebalancer:
        def __init__(self, executed: bool) -> None:
            self.executed = executed

        def execute_rebalance(self, target, **kwargs):
            return type("R", (), {"confirmed_order_ids": ["d1"], "executed": self.executed,
                                  "confirmed_orders": [_fill(B_NEW, "sell", 0.6, 0.013, "d1")]})()

    def _run(self, *, executed: bool, actual_after: dict) -> int:
        proposed = _blob([_leg(B_NEW, 1.0, policy="weekly_custom", tp=0.6)])
        with patch("run_trade.executor._actual_positions", return_value=actual_after):
            return _execute_live_target(
                copy.deepcopy(_CFG), rebalancer=self._Rebalancer(executed), perp=object(),
                option_target={B_NEW: -1.0}, perp_plan=None, target={B_NEW: -1.0}, actual={},
                decision_date=D, phase="short_call", regime="normal", proposed_strategy=proposed,
            )

    def test_partial_saves_pending_and_confirmed_clears_it(self) -> None:
        LiveExecutionState(decision_date="2026-07-08", audit_log=[{"kind": "auto_converge"}]).save()
        self.assertEqual(self._run(executed=False, actual_after={B_NEW: -0.6}), 1)
        saved = LiveExecutionState.load()
        self.assertEqual(saved.status, "partial")
        self.assertEqual(len(saved.config_hash), 64)
        self.assertEqual(strategy_from_dict(saved.pending_strategy)[0].shorts[0].exit_policy_id, "weekly_custom")
        self.assertEqual(saved.audit_log, [{"kind": "auto_converge"}])
        self.assertEqual(self._run(executed=True, actual_after={B_NEW: -1.0}), 0)
        saved = LiveExecutionState.load()
        self.assertEqual(saved.status, "confirmed")
        self.assertEqual(len(saved.config_hash), 64)
        self.assertIsNone(saved.pending_strategy)
        self.assertEqual(saved.audit_log, [{"kind": "auto_converge"}])

    def test_legacy_state_file_without_new_fields_loads(self) -> None:
        self.path.write_text('{"decision_date": "2026-07-08", "status": "partial", "version": 2}', encoding="utf-8")
        state = LiveExecutionState.load()
        self.assertIsNone(state.pending_strategy)
        self.assertEqual(state.audit_log, [])


# ---------------------------------------------------------------------------
# 降风险通道
# ---------------------------------------------------------------------------

SHORT_PUT = "BTC-260717-95000-P"


def _stress_positions() -> dict[str, float]:
    return {SHORT_PUT: -1.0}


class PlanEmergencyBuybacksTest(unittest.TestCase):
    def _plan(self, equity: float):
        quotes = {SHORT_PUT: _quote(SHORT_PUT, mark=0.03)}
        return plan_emergency_buybacks(
            _stress_positions(), equity=equity, spot=100_000.0, now=pd.Timestamp(NOW),
            mc=MarginConfig(emergency_reduce_limit=0.75), spec=SPEC, quotes=quotes,
        )

    def test_under_limit_does_nothing(self) -> None:
        plan = self._plan(equity=100.0)
        self.assertFalse(plan.breached)
        self.assertEqual(plan.buybacks, {})

    def test_over_limit_buys_back_short_only(self) -> None:
        plan = self._plan(equity=0.05)
        self.assertTrue(plan.breached)
        self.assertEqual(plan.buybacks, {SHORT_PUT: 1.0})
        self.assertEqual(plan.option_target, {SHORT_PUT: 0.0})
        self.assertLess(plan.after_btc, plan.stress_btc)


class _FakeRebalancer:
    def __init__(self, orders: list[OrderPlan]) -> None:
        self.orders = orders
        self.executed_targets: list[dict] = []

    def plan_rebalance(self, target):
        return RebalanceResult(currency="BTC", equity_btc=0.05, target_positions=dict(target),
                               current_positions=_stress_positions(), orders=list(self.orders))

    def execute_rebalance(self, target, *, valuation_date, plan):
        self.executed_targets.append(dict(target))
        plan.confirmed_orders.append(_fill(SHORT_PUT, "buy", 1.0, 0.03, "em-1"))
        plan.executed = True
        return plan


class EmergencyChannelTest(_StateFileMixin, unittest.TestCase):
    def _cache(self) -> dict:
        snap = OptionChainSnapshot("t", "BTC", NOW, [_quote(SHORT_PUT, mark=0.03)])
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D)]))
        return {"snapshots": [snap], "underlying_close": uc}

    def _run(self, rebalancer, *, equity: float = 0.05):
        cfg = {"margin": {"emergency_reduce_limit": 0.75}, "wheel": {"decision_hour_utc": 9}}
        with patch("run_trade.emergency._actual_positions", return_value={}):
            return emergency_reduce_on_refusal(
                cfg, execute=True, rebalancer=rebalancer, perp=type("P", (), {"spec": SPEC})(),
                summary={"equity": equity}, actual=_stress_positions(), cache=self._cache(),
                decision_date=D, reason="RuntimeError: 本地状态与交易所仓位不一致", now=pd.Timestamp(NOW),
            )

    def _buyback_order(self, **overrides) -> OrderPlan:
        fields = dict(instrument=SHORT_PUT, action="buy", amount=1.0, order_type="limit",
                      limit_price=0.031, reduce_only=True, phase="A")
        fields.update(overrides)
        return OrderPlan(**fields)

    def test_refused_state_still_buys_back_and_records_fills(self) -> None:
        recorded = {SHORT_PUT: -2.0}  # 本地记录与交易所不符 → 正是拒绝的原因
        LiveExecutionState(decision_date=D, status="partial", actual_positions=recorded,
                           strategy=_blob([_leg(SHORT_PUT, 2.0)])).save()
        rebalancer = _FakeRebalancer([self._buyback_order()])
        plan = self._run(rebalancer)
        self.assertEqual(rebalancer.executed_targets, [{SHORT_PUT: 0.0}])
        self.assertEqual(plan.buybacks, {SHORT_PUT: 1.0})
        saved = LiveExecutionState.load()
        self.assertEqual([f["order_id"] for f in saved.fills], ["em-1"])
        self.assertEqual(len(saved.config_hash), 64)
        self.assertAlmostEqual(saved.gross_option_cashflow_btc, -0.03)
        self.assertEqual(saved.actual_positions, recorded, "记录不动：下次运行仍拒绝，直到人工 adopt")
        self.assertEqual(saved.status, "partial")
        self.assertEqual(saved.audit_log[-1]["kind"], "emergency_reduce")

    def test_plan_with_non_buyback_order_is_not_executed(self) -> None:
        LiveExecutionState(decision_date=D, status="confirmed", actual_positions={}).save()
        rebalancer = _FakeRebalancer([self._buyback_order(), self._buyback_order(
            instrument=P_NEW, action="sell", reduce_only=False, phase="D")])
        self._run(rebalancer)
        self.assertEqual(rebalancer.executed_targets, [])
        self.assertIn("aborted", LiveExecutionState.load().audit_log[-1]["outcome"])

    def test_under_limit_places_no_orders(self) -> None:
        rebalancer = _FakeRebalancer([self._buyback_order()])
        self._run(rebalancer, equity=100.0)
        self.assertEqual(rebalancer.executed_targets, [])
        self.assertIsNone(LiveExecutionState.load(), "未超线、无状态：不新建状态文件")

    def test_no_local_state_records_fills_but_keeps_refusing(self) -> None:
        rebalancer = _FakeRebalancer([self._buyback_order()])
        self._run(rebalancer)
        saved = LiveExecutionState.load()
        self.assertEqual([f["order_id"] for f in saved.fills], ["em-1"])
        self.assertEqual(len(saved.config_hash), 64)
        self.assertEqual(saved.actual_positions, {})
        self.assertIsNone(saved.strategy)


class RunStrategyRefusalTest(unittest.TestCase):
    """run_strategy：状态 / 收敛类拒绝 → 仍跑降风险通道，退出码 1；propose 异常与正常路径不跑。"""

    def _run(self, resolve_side_effect):
        cache = {"underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D2)]))}
        cfg = {"data": {}, "execution": {}, "account": {}}
        with (
            patch("run_trade.executor._prepare_live_context",
                  return_value=(object(), type("P", (), {"symbol": "BTC-PERPETUAL"})(),
                                {"equity": 1.0}, {SHORT_PUT: -1.0})),
            patch("run_trade.executor.run_step1", return_value=cache),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor._resolve_strategy_target", side_effect=resolve_side_effect),
            patch("run_trade.executor.emergency_reduce_on_refusal") as emergency,
            patch("run_trade.executor._projected_margin_allowed", return_value=False),
        ):
            rc = run_strategy(cfg, execute=True)
        return rc, emergency

    def test_state_consistency_error_runs_emergency_channel(self) -> None:
        rc, emergency = self._run(StateConsistencyError("本地状态与交易所仓位不一致: x"))
        self.assertEqual(rc, 1)
        emergency.assert_called_once()
        kwargs = emergency.call_args.kwargs
        self.assertEqual((kwargs["execute"], kwargs["actual"]), (True, {SHORT_PUT: -1.0}))
        self.assertIn("StateConsistencyError", kwargs["reason"])

    def test_propose_error_does_not_run_emergency_channel(self) -> None:
        """复审 B1（原 test_unexpected_error_also_runs_emergency_channel 钉的是旧行为）。

        propose 阶段的行情 / 快照 / 交割价 / 策略内部异常不得触发真实买回：
        一次瞬时 API 或数据故障只应让本轮失败。
        """
        for exc in (KeyError("factor"), RuntimeError("已到期合约缺少 Deribit 交割价: x")):
            with self.subTest(exc=type(exc).__name__):
                rc, emergency = self._run(exc)
                self.assertEqual(rc, 1)
                emergency.assert_not_called()

    def test_market_data_unavailable_does_not_run_emergency_channel(self) -> None:
        """收敛所需的行情取不到：照旧拒绝，但不进降风险通道（复审 B1）。"""
        rc, emergency = self._run(MarketDataUnavailable("实盘 cache 不可用（收敛需要快照 / spot）"))
        self.assertEqual(rc, 1)
        emergency.assert_not_called()

    def test_normal_resolution_does_not_run_emergency_channel(self) -> None:
        rc, emergency = self._run(lambda *a, **k: ({}, "cash", "normal", None))
        self.assertEqual(rc, 1)  # 闸门桩返回 False
        emergency.assert_not_called()


class ResolveTargetErrorScopeTest(_StateFileMixin, unittest.TestCase):
    """复审 B1：真实 _resolve_strategy_target 的失败分类——只有状态 / 收敛类进降风险通道。"""

    def _resolve(self, actual: dict, *, cache=None):
        with patch("run_trade.executor.load_cache", return_value=cache):
            return _resolve_strategy_target(
                copy.deepcopy(_CFG), execute=True, actual=actual, decision_date=D2,
            )

    def test_positions_mismatch_is_state_consistency_error(self) -> None:
        LiveExecutionState(decision_date=D, status="confirmed", actual_positions={SHORT_PUT: -1.0}).save()
        with self.assertRaises(StateConsistencyError) as ctx:
            self._resolve({SHORT_PUT: -2.0})
        self.assertIn("本地状态与交易所仓位不一致", str(ctx.exception))

    def test_missing_state_with_positions_is_state_consistency_error(self) -> None:
        with self.assertRaises(StateConsistencyError) as ctx:
            self._resolve({SHORT_PUT: -1.0})
        self.assertIn("--adopt-state", str(ctx.exception))

    def test_convergence_failure_is_state_consistency_error(self) -> None:
        """收敛不出与交易所一致的账本（多头 perp：BTC 本位策略无法表示）→ 状态类失败。"""
        LiveExecutionState(
            decision_date=D, status="partial", actual_positions={PERP_COL: 1_000.0},
            strategy=_blob([_leg(A_OLD, 1.0)]),
        ).save()
        with self.assertRaises(StateConsistencyError) as ctx:
            self._resolve({PERP_COL: 1_000.0})
        self.assertIn("自动收敛失败", str(ctx.exception))

    def test_convergence_market_data_failure_is_not_state_consistency_error(self) -> None:
        """收敛需要行情而实盘 cache 不可用：拒绝，但不进降风险通道（不得变成真实买回）。"""
        LiveExecutionState(
            decision_date=D, status="partial", actual_positions={N_DAILY: -0.5},
            strategy=_blob([_leg(A_OLD, 1.0)]),
        ).save()
        with self.assertRaises(MarketDataUnavailable) as ctx:
            self._resolve({N_DAILY: -0.5}, cache=None)
        self.assertNotIsInstance(ctx.exception, StateConsistencyError)


class EmergencyChannelRealPlannerTest(_StateFileMixin, unittest.TestCase):
    """复审 B4：紧急通道走真实 OptionsRebalancer / planner（scripts/sim_exchange 离线撮合）。

    _FakeRebalancer 只证明通道自己的结构闸门；这里用真实 deribit/planner.py 与
    deribit/executor.py，证明：
    - 目标里含未选中的多头期权时，计划不产出 C/D 订单（多头原样保留，不被卖出）；
    - 平短买回是 reduce_only 的 Phase A 买单，结构闸门放行并真实成交。
    """

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.market = StaticMarket()
        self.exchange = SimExchange(Path(tmp.name) / "ex.json", self.market)
        self.rest = rest_class(self.exchange)()
        names = sorted(self.market.options)
        self.short, self.long = names[0], names[-1]
        state = self.exchange.load()
        state["positions"] = {self.short: -1.0, self.long: 1.0}
        self.exchange.save(state)
        self.cfg = {
            "deribit": {"host": "https://test.invalid", "testnet": True, "currency": "BTC",
                        "perp_symbol": "BTC-PERPETUAL"},
            "execution": {
                "dry_run": False, "order_type": "limit", "limit_offset_pct": 0.02,
                "min_order_value": 0.0, "rebalance_threshold": 0.1,
                "fill_timeout_seconds": 1.0, "fill_poll_interval_seconds": 0.02,
                "order_label_prefix": "emg",
            },
            "backtest": {},
            "margin": {"emergency_reduce_limit": 0.75},
            "wheel": {"decision_hour_utc": 9, "daily_max_dte": 3},
        }
        self.rebalancer = OptionsRebalancer(self.cfg, rest=self.rest)
        self.perp = PerpExecutor(self.rest, "BTC-PERPETUAL", self.cfg)
        self.now = datetime.now(UTC)
        self.decision_date = self.now.date().isoformat()

    def _cache(self) -> dict:
        quotes = []
        for sym in (self.short, self.long):
            parsed = parse_option_symbol(sym)
            quotes.append(OptionQuote(
                sym, "BTC", parsed.expiry_str, parsed.strike, parsed.option_type,
                mark_price=self.market.options[sym], mark_iv=0.6,
                delta=-0.3 if parsed.option_type == "P" else 0.3,
                index_price=self.market.spot, timestamp=self.now,
            ))
        snap = OptionChainSnapshot("sim", "BTC", self.now, quotes)
        uc = pd.DataFrame({"BTC": [self.market.spot]},
                          index=pd.DatetimeIndex([pd.Timestamp(self.decision_date)]))
        return {"snapshots": [snap], "underlying_close": uc}

    def _run_channel(self):
        plans = []
        real_plan = self.rebalancer.plan_rebalance

        def spy(target, **kwargs):
            result = real_plan(target, **kwargs)
            plans.append(result)
            return result

        self.rebalancer.plan_rebalance = spy
        plan = emergency_reduce_on_refusal(
            self.cfg, execute=True, rebalancer=self.rebalancer, perp=self.perp,
            summary={"equity": 0.001}, actual={self.short: -1.0, self.long: 1.0},
            cache=self._cache(), decision_date=self.decision_date,
            reason="StateConsistencyError: 本地状态与交易所仓位不一致",
            now=pd.Timestamp(self.now),
        )
        return plan, plans

    def test_real_planner_would_sell_the_long_if_the_target_dropped_it(self) -> None:
        """反向对照：目标若把多头也清掉，真实 planner 会产出 C 腿——结构闸门不是空转。"""
        control = self.rebalancer.plan_rebalance({self.short: 0.0, self.long: 0.0})
        legs = {(o.instrument, o.phase, o.action, o.reduce_only) for o in control.orders}
        self.assertIn((self.short, "A", "buy", True), legs)
        self.assertIn((self.long, "C", "sell", True), legs)

    def test_channel_plan_is_phase_a_reduce_only_and_keeps_unselected_long(self) -> None:
        plan, plans = self._run_channel()
        self.assertTrue(plan.breached)
        self.assertEqual(plan.buybacks, {self.short: 1.0})
        self.assertEqual(plan.option_target, {self.short: 0.0, self.long: 1.0})
        self.assertEqual(len(plans), 1, "通道必须用真实 planner 的计划下单")
        orders = [(o.instrument, o.phase, o.action, o.reduce_only) for o in plans[0].orders]
        self.assertEqual(orders, [(self.short, "A", "buy", True)], "只允许 Phase A 的 reduce-only 买回")
        self.assertEqual({o.phase for o in plans[0].orders} & {"C", "D"}, set())

    def test_channel_executes_buyback_and_leaves_long_untouched(self) -> None:
        self._run_channel()
        self.assertEqual(self.exchange.positions(), {self.long: 1.0}, "只买回短腿，多头与 perp 都不动")
        saved = LiveExecutionState.load()
        self.assertEqual(saved.audit_log[-1]["kind"], "emergency_reduce")
        self.assertEqual(saved.audit_log[-1]["outcome"], "executed")
        self.assertEqual([(f["instrument"], f["action"]) for f in saved.fills], [(self.short, "buy")])
        self.assertEqual(saved.actual_positions, {}, "本地记录不动：下次仍因仓位不一致拒绝")



# ---------------------------------------------------------------------------
# 复审 B-1 / B-2：冷启动与本地状态内容损坏的失败分类（进 / 不进降风险通道的边界）
# ---------------------------------------------------------------------------

LONG_P1 = "BTC-260717-80000-P"     # 快照内的多头 Put
LONG_P2 = "BTC-260717-70000-P"     # 快照内的第二条同向多头 Put
OFF_CHAIN = "BTC-261225-50000-P"   # 不在当日快照里的合约


def _d2_cache(*, with_snapshot: bool = True) -> dict:
    snap = OptionChainSnapshot(
        "t", "BTC", datetime(2026, 7, 10, 9, tzinfo=UTC),
        [_quote(SHORT_PUT), _quote(LONG_P1, mark=0.005), _quote(LONG_P2, mark=0.003)],
    )
    uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D2)]))
    return {"snapshots": [snap] if with_snapshot else [], "underlying_close": uc}


def _d2_factor() -> pd.DataFrame:
    index = pd.DatetimeIndex([pd.Timestamp(D2)])
    return pd.DataFrame({"iv_rank": [0.1], "atm_iv": [0.5], "regime": ["normal"]}, index=index)


def _adopted_state(positions: dict) -> None:
    """adopt_live_state 收敛不了时写出的形状：actual_positions = 交易所仓位、strategy = None。"""
    LiveExecutionState(decision_date=D, status="confirmed", desired_positions=dict(positions),
                       actual_positions=dict(positions), phase="adopted").save()


_UNREPRESENTABLE = {
    "多头 perp": ({PERP_COL: 1_000.0}, "多头 perp"),
    "快照外合约": ({OFF_CHAIN: -1.0}, "不在当前期权链快照中"),
    "同向两条多头期权": ({LONG_P1: 0.5, LONG_P2: 0.5}, "同向多头期权不止一条"),
}


class ColdStartErrorScopeTest(_StateFileMixin, unittest.TestCase):
    """复审 B-1：冷启动（--adopt-state 清空 strategy 之后）与收敛路径同口径分类。

    修复前 strategy_from_positions 的「仓位无法表示」是裸 RuntimeError，落到 run_strategy
    的 except Exception → 不进降风险通道；收敛路径上同一根因却是 StateConsistencyError。
    """

    def _resolve(self, actual: dict, *, cache: dict | None = None, step2=None):
        with (
            patch("run_trade.executor.load_cache", return_value=cache or _d2_cache()),
            patch("run_trade.executor.run_step2", side_effect=step2 or KeyError("propose 不应被调用")),
        ):
            return _resolve_strategy_target(copy.deepcopy(_CFG), execute=True, actual=actual, decision_date=D2)

    def test_unrepresentable_positions_are_state_consistency_error(self) -> None:
        for name, (positions, detail) in _UNREPRESENTABLE.items():
            with self.subTest(name):
                _adopted_state(positions)
                with self.assertRaises(StateConsistencyError) as ctx:
                    self._resolve(dict(positions))
                self.assertIn("冷启动", str(ctx.exception))
                self.assertIn(detail, str(ctx.exception))
                self.assertIsInstance(ctx.exception.__cause__, UnrepresentablePositionsError)
                saved = LiveExecutionState.load()
                self.assertEqual((saved.strategy, saved.audit_log), (None, []), "分类失败不得改动本地状态")

    def test_representable_positions_still_resolve(self) -> None:
        """对照：可表示的仓位照常冷启动重建并单日决策（包装不误伤正常路径）。"""
        _adopted_state({SHORT_PUT: -1.0})
        target, _phase, _regime, proposed = self._resolve({SHORT_PUT: -1.0}, step2=lambda _cfg, **_kw: _d2_factor())
        self.assertAlmostEqual(target[SHORT_PUT], -1.0)
        self.assertEqual([leg.quote.raw_symbol for leg in strategy_from_dict(proposed)[0].shorts], [SHORT_PUT])

    def test_snapshot_unavailable_is_not_state_consistency_error(self) -> None:
        """冷启动取不到当日快照（行情类）：拒绝，但不进降风险通道。"""
        _adopted_state({SHORT_PUT: -1.0})
        with self.assertRaises(RuntimeError) as ctx:
            self._resolve({SHORT_PUT: -1.0}, cache=_d2_cache(with_snapshot=False))
        self.assertNotIsInstance(ctx.exception, StateConsistencyError)

    def test_propose_failure_after_reconstruction_is_not_state_consistency_error(self) -> None:
        _adopted_state({SHORT_PUT: -1.0})
        with self.assertRaises(KeyError):
            self._resolve({SHORT_PUT: -1.0}, step2=KeyError("iv_rank"))

    def test_only_unrepresentable_error_is_wrapped(self) -> None:
        """重建过程中的其他异常（代码缺陷 / 数据形状）不包装：包装范围不重蹈 C-1 的宽口径。"""
        _adopted_state({SHORT_PUT: -1.0})
        with (
            patch("run_trade.executor.strategy_from_positions", side_effect=TypeError("bug")),
            self.assertRaises(TypeError),
        ):
            self._resolve({SHORT_PUT: -1.0})


def _valid_state_payload(**overrides) -> dict:
    """save() 会写出的合法状态：committed strategy = 交易所仓位 = 一条空头 Put。"""
    payload = asdict(LiveExecutionState(
        decision_date=D, status="confirmed", desired_positions={SHORT_PUT: -1.0},
        actual_positions={SHORT_PUT: -1.0}, order_ids=["o1"], phase="cash",
        fills=[_fill(SHORT_PUT, "sell", 1.0, 0.02, "o1")], gross_option_cashflow_btc=0.02,
        strategy=_blob([_leg(SHORT_PUT, 1.0)]), strategy_committed_at="2026-07-09T09:05:00+00:00",
        audit_log=[{"kind": "auto_converge"}],
    ))
    payload.update(overrides)
    return payload


def _strategy_without_quote() -> dict:
    blob = _blob([_leg(SHORT_PUT, 1.0)])
    del blob["shorts"][0]["quote"]
    return blob


# 合法 JSON、字段非法（复审 B-2）。前两条是复审报告 §2.3 的原例。
_CORRUPT_FIELDS = {
    "strategy 短腿缺 quote": dict(strategy=_strategy_without_quote()),
    "actual_positions 是 list": dict(actual_positions=[[SHORT_PUT, -1.0]]),
    "actual_positions 非法月份": dict(strategy=None, actual_positions={"BTC-25FOO26-85000-P": -1.0}),
    "desired_positions 非法日期": dict(strategy=None, desired_positions={"BTC-20260230-85000-P": -1.0}),
    "actual_positions 非期权": dict(actual_positions={"BTC-PERPETUAL": 0.0}),
    "desired_positions 空键": dict(desired_positions={"": 1.0}),
    "actual_positions 张数非数字": dict(actual_positions={SHORT_PUT: "abc"}),
    "actual_positions 张数是字符串数字": dict(actual_positions={SHORT_PUT: "-1"}),
    "strategy 是 list": dict(strategy=[1, 2]),
    "decision_date 是整数": dict(decision_date=20260709, status="partial"),
    "partial 的 pending_strategy 损坏": dict(status="partial", pending_strategy={"shorts": [{"tenor": "weekly"}]}),
    "fills 混入非 dict": dict(fills=["garbage"]),
    "gross_option_cashflow_btc 是字符串": dict(gross_option_cashflow_btc="0.02"),
    "audit_log 不是 list": dict(audit_log=5),
    # 合并 P3-5 后新增登记的字段与取值约束（原 _valid_payload 的 status 枚举）
    "status 不是 confirmed / partial": dict(status="done"),
    "config_hash 不是字符串": dict(config_hash=123),
}

# 文件本身不可用（P3-5 范围）：不可读 / JSON 损坏 / 不是状态文件 / 仅剩 .bak → StateReadError，
# 拒绝执行、不进降风险通道、不冷启动。值为 (主文件内容或 None=不存在, .bak 内容或 None)。
_UNREADABLE_FILES = {
    "JSON 截断": ('{"decision_date": "2026-07-09", "sta', None),
    "不是状态文件": ('{"phase": "cash"}', None),
    "不是 JSON 对象": ("[1, 2]", None),
    "仅剩 .bak": (None, "valid"),
    "主文件损坏、.bak 合法": ("not json", "valid"),
}


def _write_state_files(path: Path, main: str | None, bak: str | None) -> dict[Path, str]:
    """按 _UNREADABLE_FILES 的取值写主文件与 .bak（"valid" = 合法状态），返回写后的文件内容。"""
    written = {}
    for target, content in ((path, main), (Path(str(path) + ".bak"), bak)):
        if content is None:
            target.unlink(missing_ok=True)
            continue
        target.write_text(json.dumps(_valid_state_payload()) if content == "valid" else content, encoding="utf-8")
        written[target] = target.read_text(encoding="utf-8")
    return written


class LocalStateContentScopeTest(_StateFileMixin, unittest.TestCase):
    """复审 B-2：本地状态「合法 JSON、字段非法」归状态类（进降风险通道）。

    修复前：字段非法 → load() 照样返回对象，随后在 positions_match / strategy_from_dict /
    保证金闸门 / 落盘处抛 KeyError / AttributeError / TypeError → 不进通道（落盘那条还发生
    在下单之后）。

    与 P3-5 合并后的边界：文件本身不可用（不可读 / JSON 损坏 / 不是状态文件 / 仅剩 .bak）
    是 StateReadError——拒绝、不进通道；load() 对字段非法抛 StateContentError，executor
    取出原对象核对后归为 StateConsistencyError。
    """

    def _write(self, payload: dict) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def _resolve(self, *, execute: bool = True, actual: dict | None = None):
        with (
            patch("run_trade.executor.load_cache", return_value=_d2_cache()),
            patch("run_trade.executor.run_step2", side_effect=KeyError("iv_rank")),
        ):
            return _resolve_strategy_target(
                copy.deepcopy(_CFG), execute=execute,
                actual={SHORT_PUT: -1.0} if actual is None else actual, decision_date=D2,
            )

    def test_corrupt_fields_are_state_consistency_error(self) -> None:
        for name, overrides in _CORRUPT_FIELDS.items():
            with self.subTest(name):
                self._write(_valid_state_payload(**copy.deepcopy(overrides)))
                with self.assertRaises(StateConsistencyError) as ctx:
                    self._resolve()
                self.assertIn("本地状态内容非法", str(ctx.exception))

    def test_nested_strategy_errors_precede_proposal_and_never_replace_checkpoint(self) -> None:
        entry = {"date": D, "type": "credit", "amount": 0.01}
        cases = [
            ({"premium": {"ledger": [entry, 1]}}, "premium.ledger[1]"),
            ({"premium": {"ledger": None}}, "premium.ledger"),
            ({"premium": None}, "premium"),
            ({"wings": None}, "wings"),
            ({"shorts": None}, "shorts"),
            ({"lots": None}, "lots"),
            ({"shorts": [False]}, "shorts[0]"),
            ({"lots": [[]]}, "lots[0]"),
            ({"lots": [{"remaining_synthetic_btc": []}]}, "remaining_synthetic_btc"),
        ]
        for key in ("reason", "forced", "capped", "event_id"):
            cases.append(({"premium": {"ledger": [dict(entry, **{key: None})]}}, f"premium.ledger[0].{key}"))
        for field in ("strategy", "pending_strategy"):
            for corrupt, detail in cases:
                with self.subTest(field=field, detail=detail):
                    blob = {**_blob([_leg(SHORT_PUT, 1.0)]), **corrupt}
                    payload = _valid_state_payload(**{field: blob})
                    if field == "pending_strategy":
                        payload["status"] = "partial"
                    before = _write_state_files(self.path, json.dumps(payload), "valid")
                    with self.assertRaises(StateContentError) as err:
                        LiveExecutionState.load(allow_backup=True)
                    self.assertIn(f"{field} 无法反序列化", str(err.exception))
                    self.assertIn(detail, str(err.exception))
                    with self.assertRaises(StateContentError):
                        err.exception.state.save()
                    with self.assertRaises(StateConsistencyError) as resolved:
                        self._resolve()
                    self.assertIn(detail, str(resolved.exception))
                    for path, original in before.items():
                        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_missing_legacy_collections_default_to_empty(self) -> None:
        st, wings = strategy_from_dict({"phase": "cash", "premium": {"balance_btc": 0.1}})
        self.assertEqual((st.shorts, st.lots, st.premium.ledger, wings), ([], [], [], {}))
        self.assertEqual(st.premium.balance_btc, 0.1)

    def test_bad_live_list_identifies_index(self) -> None:
        for name, values in (("audit_log", [{}, None]), ("fills", [{}, 1]), ("order_ids", ["o1", False])):
            with self.subTest(name=name):
                self._write(_valid_state_payload(**{name: values}))
                with self.assertRaises(StateContentError) as ctx:
                    LiveExecutionState.load()
                self.assertIn(f"{name}[1]", str(ctx.exception))

    def test_reported_problem_names_the_field(self) -> None:
        self._write(_valid_state_payload(strategy=_strategy_without_quote()))
        with self.assertRaises(StateConsistencyError) as ctx:
            self._resolve()
        self.assertIn("strategy 无法反序列化: KeyError", str(ctx.exception))
        self._write(_valid_state_payload(actual_positions=[[SHORT_PUT, -1.0]]))
        with self.assertRaises(StateConsistencyError) as ctx:
            self._resolve()
        self.assertIn("actual_positions 应为", str(ctx.exception))

    def test_same_day_reuse_with_corrupt_strategy_is_refused_before_reuse(self) -> None:
        """同日 confirmed 复用：修复前原样返回损坏的 blob，到保证金闸门（try 之外）才 KeyError。"""
        self._write(_valid_state_payload(decision_date=D2, strategy=_strategy_without_quote()))
        with self.assertRaises(StateConsistencyError):
            self._resolve()

    def test_plan_mode_is_classified_the_same(self) -> None:
        self._write(_valid_state_payload(strategy=_strategy_without_quote()))
        with self.assertRaises(StateConsistencyError):
            self._resolve(execute=False, actual={})

    def test_valid_state_with_propose_failure_is_not_state_consistency_error(self) -> None:
        """对照：内容合法、与交易所一致 → 进入 propose；propose 失败照旧不进通道。"""
        self._write(_valid_state_payload())
        with self.assertRaises(KeyError) as ctx:
            self._resolve()
        self.assertNotIsInstance(ctx.exception, StateConsistencyError)

    def test_unusable_file_is_state_read_error_not_state_consistency_error(self) -> None:
        """P3-5 范围：文件不可用不进降风险通道（StateReadError 不是 StateConsistencyError 子类）。"""
        for name, (main, bak) in _UNREADABLE_FILES.items():
            for execute in (True, False):
                with self.subTest(name, execute=execute):
                    _write_state_files(self.path, main, bak)
                    with self.assertRaises(StateReadError) as ctx:
                        self._resolve(execute=execute)
                    self.assertNotIsInstance(ctx.exception, StateConsistencyError)

    def test_load_reports_content_error_with_the_raw_state(self) -> None:
        """load() 本身对字段非法抛 StateContentError（不是 StateReadError），其余调用方 fail-closed。"""
        for name, overrides in _CORRUPT_FIELDS.items():
            with self.subTest(name):
                self._write(_valid_state_payload(**copy.deepcopy(overrides)))
                with self.assertRaises(StateContentError) as ctx:
                    LiveExecutionState.load()
                self.assertNotIsInstance(ctx.exception, StateReadError)
                self.assertTrue(ctx.exception.problems)
                self.assertEqual(ctx.exception.state.decision_date, overrides.get("decision_date", D))

    def test_emergency_fills_are_booked_on_corrupt_state_without_repairing_it(self) -> None:
        """降风险通道因内容非法而运行（审计 B-02）：原主文件与 .bak 原样不动，成交另存独立追加日志且下次仍拒绝。"""
        bak = Path(str(self.path) + ".bak")
        bak.write_text(json.dumps(_valid_state_payload()), encoding="utf-8")
        bak_before = bak.read_text(encoding="utf-8")
        self._write(_valid_state_payload(actual_positions=[[SHORT_PUT, -1.0]]))
        main_before = self.path.read_text(encoding="utf-8")

        persist_emergency_fills([_fill(SHORT_PUT, "buy", 1.0, 0.03, "em-1")], decision_date=D2,
                                audit={"kind": "emergency_reduce"})

        self.assertEqual(self.path.read_text(encoding="utf-8"), main_before, "坏主文件不改不修")
        self.assertEqual(bak.read_text(encoding="utf-8"), bak_before, ".bak 备份不得被坏主文件覆盖")
        events = load_emergency_events(self.path)
        self.assertEqual(len(events), 1)
        self.assertEqual([f["order_id"] for f in events[0]["fills"]], ["em-1"])
        self.assertAlmostEqual(events[0]["option_cashflow_btc"], -0.03)
        self.assertEqual(events[0]["audit"]["kind"], "emergency_reduce")
        self.assertTrue(events[0]["manual_review_required"])
        with self.assertRaises(StateConsistencyError):
            self._resolve()

    def test_normal_persist_refuses_corrupt_state(self) -> None:
        """常规落盘（confirmed / partial / adopt）不吞内容非法：抛 StateContentError，文件不被覆盖。"""
        self._write(_valid_state_payload(fills=["garbage"]))
        before = self.path.read_text(encoding="utf-8")
        with self.assertRaises(StateContentError):
            _persist_live_state(decision_date=D2, status="confirmed", desired={}, actual={},
                                order_ids=[], phase="cash", regime="normal")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_every_state_field_has_a_registered_shape(self) -> None:
        self.assertEqual(set(_FIELD_SHAPES), {item.name for item in fields(LiveExecutionState)})

    def test_states_written_by_real_writers_have_no_content_problems(self) -> None:
        """误报防线：真实落盘路径写出的状态（含旧版 v1 文件）核对为空。"""
        _persist_live_state(
            decision_date=D, status="partial", desired={SHORT_PUT: -1.0}, actual={SHORT_PUT: -0.6},
            order_ids=["o1", ""], fills=[_fill(SHORT_PUT, "sell", 0.6, 0.02, "o1")], phase="cash",
            regime="normal", strategy=_blob([_leg(SHORT_PUT, 1.0)]), commit_strategy=True,
            pending_strategy=_blob([_leg(SHORT_PUT, 0.6)]), audit={"kind": "auto_converge"},
        )
        self.assertEqual(LiveExecutionState.load().content_problems(), [])
        self.path.unlink()
        persist_emergency_fills([_fill(SHORT_PUT, "buy", 1.0, 0.03, "em-1")], decision_date=D,
                                audit={"kind": "emergency_reduce"})
        self.assertEqual(LiveExecutionState.load().content_problems(), [])
        legacy = _valid_state_payload()
        legacy["actual_option_cashflow_btc"] = legacy.pop("gross_option_cashflow_btc")
        del legacy["version"], legacy["pending_strategy"], legacy["audit_log"]
        self._write(legacy)
        self.assertEqual(LiveExecutionState.load().content_problems(), [])

    def test_position_symbols_checked_on_save_before_backup_rotation(self) -> None:
        positions = {PERP_COL: 10, "BTC-29FEB28-85000-P": -1, "BTC-260731-90000-C": 2, "BTC-20261225-50000-P": 1}
        state = LiveExecutionState(actual_positions=positions, desired_positions=positions.copy())
        state.save()
        self.assertEqual(LiveExecutionState.load().actual_positions, positions)
        before = self.path.read_bytes()
        for field in ("actual_positions", "desired_positions"):
            for symbol in ("BTC-25FOO26-85000-P", "BTC-20260230-85000-P", "BTC-260229-85000-C", "bad"):
                with self.subTest(field=field, symbol=symbol):
                    corrupted = replace(state, **{field: {symbol: -1.0}})
                    with self.assertRaises(StateContentError) as err:
                        corrupted.save()
                    self.assertIn(field, str(err.exception))
                    self.assertIn(symbol, str(err.exception))
                    self.assertEqual(self.path.read_bytes(), before)
                    self.assertFalse(Path(str(self.path) + ".bak").exists())

    def test_position_symbol_edge_cases_rejected_without_breaking_parser(self) -> None:
        """C4IND1-C1：仓位符号校验拒绝尾部换行、首尾空白、纯空白标的与非有限/<=0 行权价。"""
        bad_symbols = (
            "BTC-25DEC26-85000-P\n",
            "BTC-25DEC26-85000-P\r\n",
            " BTC-25DEC26-85000-P",
            "BTC-25DEC26-85000-P ",
            "   -25DEC26-85000-P",
            "\t-25DEC26-85000-P",
            "BTC-25DEC26-0-P",
            "BTC-25DEC26-0.0-P",
            f"BTC-25DEC26-{'9' * 400}-P",
        )
        for field in ("actual_positions", "desired_positions"):
            for symbol in bad_symbols:
                with self.subTest(field=field, symbol=symbol):
                    state = LiveExecutionState(**{field: {symbol: -1.0}})
                    problems = state.content_problems()
                    self.assertEqual(len(problems), 1)
                    self.assertIn(field, problems[0])
                    self.assertIn(repr(symbol), problems[0])
                    with self.assertRaises(StateContentError):
                        state.save()
                    self._write(_valid_state_payload(strategy=None, **{field: {symbol: -1.0}}))
                    with self.assertRaises(StateContentError):
                        LiveExecutionState.load()
        # 合法多形态仓位符号仍全部放行
        valid_positions = {
            PERP_COL: 5.0,
            "BTC-1JAN27-60000-C": -1.0,
            "BTC_USDC-25DEC26-85000.5-P": 2.0,
            "ETH-29FEB28-2500-P": -0.5,
        }
        valid = LiveExecutionState(actual_positions=valid_positions, desired_positions=valid_positions.copy())
        self.assertEqual(valid.content_problems(), [])

    def test_non_finite_quantities_are_rejected(self) -> None:
        for bad in (math.nan, math.inf, True):
            with self.subTest(bad=bad):
                state = LiveExecutionState(actual_positions={SHORT_PUT: bad})
                self.assertEqual(len(state.content_problems()), 1)


class RunStrategyRealResolveScopeTest(_StateFileMixin, unittest.TestCase):
    """run_strategy + 真实 _resolve_strategy_target：B-1 / B-2 的失败是否进降风险通道（端到端分类）。"""

    def _run(self, actual: dict, *, step2=None):
        cfg = {**copy.deepcopy(_CFG), "data": {}, "account": {}}
        with (
            patch("run_trade.executor._prepare_live_context",
                  return_value=(object(), type("P", (), {"symbol": "BTC-PERPETUAL"})(),
                                {"equity": 1.0}, dict(actual))),
            # P3-8：run_strategy 用 run_step1 返回的内存快照贯穿 resolve / 冷启动 / 收敛，不再回读缓存文件
            patch("run_trade.executor.run_step1", return_value=_d2_cache()),
            patch("run_trade.executor.load_cache", side_effect=AssertionError("应复用 run_step1 的内存快照")),
            patch("run_trade.executor.run_step2", side_effect=step2 or KeyError("iv_rank")),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor.emergency_reduce_on_refusal") as emergency,
            patch("run_trade.executor._projected_margin_allowed", return_value=False),
        ):
            rc = run_strategy(cfg, execute=True)
        return rc, emergency

    def test_cold_start_unrepresentable_runs_emergency_channel(self) -> None:
        for name, (positions, _detail) in _UNREPRESENTABLE.items():
            with self.subTest(name):
                _adopted_state(positions)
                rc, emergency = self._run(positions)
                self.assertEqual(rc, 1)
                emergency.assert_called_once()
                self.assertEqual(emergency.call_args.kwargs["actual"], positions)
                self.assertIn("冷启动", emergency.call_args.kwargs["reason"])

    def test_corrupt_local_state_runs_emergency_channel(self) -> None:
        for name in ("strategy 短腿缺 quote", "actual_positions 是 list", "actual_positions 非法月份", "desired_positions 非法日期"):
            with self.subTest(name):
                self.path.write_text(json.dumps(_valid_state_payload(**copy.deepcopy(_CORRUPT_FIELDS[name]))),
                                     encoding="utf-8")
                rc, emergency = self._run({SHORT_PUT: -1.0})
                self.assertEqual(rc, 1)
                emergency.assert_called_once()
                self.assertIn("本地状态内容非法", emergency.call_args.kwargs["reason"])

    def test_nested_ledger_failure_reaches_emergency_channel(self) -> None:
        for field, ledger in (("strategy", [1]), ("pending_strategy", None)):
            with self.subTest(field=field):
                blob = {"premium": {"ledger": ledger}}
                payload = _valid_state_payload(status="partial", **{field: blob})
                self.path.write_text(json.dumps(payload), encoding="utf-8")
                rc, emergency = self._run({SHORT_PUT: -1.0})
                self.assertEqual(rc, 1)
                emergency.assert_called_once()
                reason = emergency.call_args.kwargs["reason"]
                self.assertIn("StateConsistencyError", reason)
                self.assertIn("本地状态内容非法", reason)
                self.assertIn(f"{field} 无法反序列化", reason)
                self.assertIn("premium.ledger", reason)

    def test_unusable_state_file_refuses_without_emergency_channel(self) -> None:
        """P3-5 对照：文件不可用 → 拒绝（退出 1），不进通道、不冷启动、不改写任何文件。"""
        for name, (main, bak) in _UNREADABLE_FILES.items():
            with self.subTest(name):
                before = _write_state_files(self.path, main, bak)
                with patch("run_trade.executor._resolve_cold_start") as cold_start:
                    rc, emergency = self._run({SHORT_PUT: -1.0})
                self.assertEqual(rc, 1)
                emergency.assert_not_called()
                cold_start.assert_not_called()
                self.assertEqual({p: p.read_text(encoding="utf-8") for p in before}, before)

    def test_propose_failure_does_not_run_emergency_channel(self) -> None:
        """不进通道的对照：冷启动与 committed strategy 两条路径上 propose 失败（数据 / 因子）。"""
        for name, setup in (
            ("冷启动", lambda: _adopted_state({SHORT_PUT: -1.0})),
            ("committed strategy", lambda: self.path.write_text(json.dumps(_valid_state_payload()), encoding="utf-8")),
        ):
            with self.subTest(name):
                setup()
                rc, emergency = self._run({SHORT_PUT: -1.0})
                self.assertEqual(rc, 1)
                emergency.assert_not_called()


if __name__ == "__main__":
    unittest.main()
