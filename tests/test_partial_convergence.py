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
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.orders_common import OrderPlan, RebalanceResult
from deribit.perp import PerpExecutor
from execution.live_state import LiveExecutionState
from execution.strategy_state import (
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
        real_load, real_save = LiveExecutionState.load, LiveExecutionState.save
        path = self.path
        for target, fn in (
            ("load", lambda *_a, **_k: real_load(path)),
            ("save", lambda state, *_a, **_k: real_save(state, path)),
        ):
            patcher = patch.object(LiveExecutionState, target, fn)
            patcher.start()
            self.addCleanup(patcher.stop)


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


if __name__ == "__main__":
    unittest.main()
