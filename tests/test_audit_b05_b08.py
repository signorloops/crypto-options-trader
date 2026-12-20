"""审计 B-05 / B-06 / B-07 / B-08 离线回归（内存桩 + 临时状态目录，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-05：永续已确认成交后最终持仓查询异常，partial 必须保留订单号、数量与价格，并阻止后续依赖腿。
- B-06：撤单后复查仍为非终态 / 成交量缺失，不得当作干净撤单继续下一腿。
- B-07：常规执行在下单前持久化订单意图，强杀后可从意图日志发现成交缺口。
- B-08：首次 partial 仅有 pending_strategy 时，采纳应先按实际仓位收敛 pending 并保留元数据。
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

import pandas as pd
from conftest import FakeDeribitRest, make_rebalancer
from test_audit_b01_b04_review import (
    D1,
    D2,
    NOW_D2,
    SHORT_PUT_1,
    SPEC,
    _fill,
    _IsolatedStateMixin,
    _leg,
    _review_cfg,
    _SimMmRest,
    _strategy_blob,
)

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutionError, PerpExecutor
from execution.intent_journal import (
    intent_journal_path,
    load_intent_events,
    unresolved_execution_intents,
)
from execution.live_state import LiveExecutionState, StateReadError
from execution.orders import (
    OrderNotConfirmed,
    OrderStateUnknown,
    fills_by_label,
    fills_by_label_prefix,
    reconcile_after_transient,
    wait_for_order_fill,
)
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from run_trade.executor import _execute_live_target, _resolve_strategy_target
from run_trade.monitor import evaluate_monitor
from run_trade.session import adopt_live_state
from run_trade.state_errors import StateConsistencyError


class _PositionQueryFailsAfterFillRest(_SimMmRest):
    """永续 sell 确认成交（订单号 / 数量 / 均价齐全），随后 get_position 抛 RuntimeError。"""

    def __init__(self) -> None:
        super().__init__(perp_size_usd=0.0)
        self.option_orders: list[tuple[str, str]] = []
        self.perp_orders: list[str] = []

    def private_get(self, method, params):
        instrument = (params or {}).get("instrument_name")
        if method in ("private/buy", "private/sell") and instrument == "BTC-PERPETUAL":
            self.perp_orders.append(method)
            return {
                "order": {
                    "order_id": "perp-b05-1",
                    "order_state": "filled",
                    "direction": "sell",
                    "filled_amount": 10.0,
                    "average_price": 100_250.0,
                }
            }
        if method in ("private/buy", "private/sell"):
            self.option_orders.append((method, instrument))
            raise AssertionError(f"依赖腿不应提交: {method} {instrument}")
        if method == "private/get_position" and self.perp_orders:
            raise RuntimeError("Deribit HTTP 502 (get_position)")
        if method == "private/get_positions":
            return []
        return super().private_get(method, params)


class B05PerpFinalPositionQueryTest(_IsolatedStateMixin, unittest.TestCase):
    def _perp(self, rest, cfg) -> PerpExecutor:
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        perp.fill_timeout_seconds = 0.0
        perp.fill_poll_interval_seconds = 0.0
        return perp

    def test_executor_raises_perp_error_carrying_confirmed_fill(self) -> None:
        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _PositionQueryFailsAfterFillRest()
        perp = self._perp(rest, cfg)
        plan = perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0)
        with self.assertRaises(PerpExecutionError) as ctx:
            perp.execute_plan(plan, dry_run=False, order_type="market")
        orders = ctx.exception.confirmed_orders
        self.assertEqual([o["order_id"] for o in orders], ["perp-b05-1"])
        self.assertEqual(orders[0]["filled_amount"], 10.0)
        self.assertEqual(orders[0]["average_price"], 100_250.0)
        self.assertIn("成交后持仓查询失败", str(ctx.exception))

    def test_partial_keeps_order_id_qty_price_and_blocks_dependent_leg(self) -> None:
        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _PositionQueryFailsAfterFillRest()
        reb = OptionsRebalancer(cfg, rest=rest)
        reb.fill_timeout_seconds = 0.0
        reb.fill_poll_interval_seconds = 0.0
        perp = self._perp(rest, cfg)
        option_target = {SHORT_PUT_1: -1.0}
        option_plan = reb.plan_rebalance(option_target)
        self.assertTrue(
            any(o.instrument == SHORT_PUT_1 and o.phase == "D" for o in option_plan.orders),
            "前置：计划须含依赖永续覆盖的 D 腿新短 Put",
        )
        rc = _execute_live_target(
            cfg,
            rebalancer=reb,
            perp=perp,
            option_target=option_target,
            perp_plan=perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0),
            target={SHORT_PUT_1: -1.0, PERP_COL: -1.0},
            actual={},
            decision_date=D2,
            phase="hold_usd",
            regime="normal",
            option_plan=option_plan,
        )
        self.assertEqual(rc, 1)
        self.assertEqual(rest.option_orders, [], "永续钩子失败后不得继续 D 腿")
        state = LiveExecutionState.load()
        self.assertEqual(state.status, "partial")
        perp_fills = [f for f in state.fills if f.get("instrument") == "BTC-PERPETUAL"]
        self.assertEqual(len(perp_fills), 1)
        self.assertEqual(perp_fills[0]["order_id"], "perp-b05-1")
        self.assertEqual(perp_fills[0]["action"], "sell")
        self.assertAlmostEqual(perp_fills[0]["average_price"], 100_250.0)
        self.assertGreater(float(perp_fills[0]["filled_amount"]), 0.0)
        self.assertIn("perp-b05-1", state.order_ids)



# ---------- B-06：撤单后复查非终态 / 空值不得当作干净撤单 ----------


class _CancelThenRecheckRest:
    """下单返回 open；撤单成功；撤单后 get_order_state 返回可配置的复查结果。"""

    def __init__(self, post_cancel, *, open_orders=None, history=None) -> None:
        self.post_cancel = post_cancel
        self.cancelled = False
        self.open_orders = open_orders
        self.history = history

    def private_get(self, method, params):
        if method == "private/cancel":
            self.cancelled = True
            return {"order_id": params["order_id"], "order_state": "cancelled"}
        if method == "private/get_order_state":
            if self.cancelled:
                return self.post_cancel
            return {"order_id": params["order_id"], "order_state": "open", "filled_amount": 0.0}
        if method == "private/get_open_orders_by_instrument":
            return self.open_orders
        if method == "private/get_order_history_by_instrument":
            return self.history
        raise RuntimeError(method)


_OPEN_RESULT = {"order": {"order_id": "o-1", "order_state": "open", "filled_amount": 0.0}}


class B06PostCancelRecheckTest(unittest.TestCase):
    def _wait(self, post_cancel):
        rest = _CancelThenRecheckRest(post_cancel)
        return wait_for_order_fill(rest, _OPEN_RESULT, timeout_seconds=0.0, poll_interval_seconds=0.0)

    def test_open_after_cancel_without_amount_is_unknown(self) -> None:
        with self.assertRaisesRegex(OrderStateUnknown, "open"):
            self._wait({"order_id": "o-1", "order_state": "open"})

    def test_open_after_cancel_with_amount_is_unknown(self) -> None:
        with self.assertRaises(OrderStateUnknown):
            self._wait({"order_id": "o-1", "order_state": "open", "filled_amount": 0.0})

    def test_empty_or_malformed_recheck_is_unknown(self) -> None:
        for bad in (None, {}, [], "cancelled", {"order_state": None, "filled_amount": 0.0}):
            with self.subTest(bad=bad), self.assertRaises(OrderStateUnknown):
                self._wait(bad)

    def test_cancelled_with_missing_or_invalid_amount_is_unknown(self) -> None:
        for amount in (None, "oops", float("nan"), float("inf"), -0.1, True):
            with self.subTest(amount=amount), self.assertRaises(OrderStateUnknown):
                self._wait({"order_id": "o-1", "order_state": "cancelled", "filled_amount": amount})
        with self.assertRaises(OrderStateUnknown):
            self._wait({"order_id": "o-1", "order_state": "cancelled"})

    def test_clean_cancel_still_skips_and_partial_is_carried(self) -> None:
        with self.assertRaises(OrderNotConfirmed) as ctx:
            self._wait({"order_id": "o-1", "order_state": "cancelled", "filled_amount": 0.0})
        self.assertEqual(ctx.exception.partial_fill["filled_amount"], 0.0)
        with self.assertRaises(OrderNotConfirmed) as ctx:
            self._wait({"order_id": "o-1", "order_state": "cancelled", "filled_amount": 0.4, "average_price": 0.05})
        self.assertEqual(ctx.exception.partial_fill["filled_amount"], 0.4)
        self.assertEqual(ctx.exception.partial_fill["order_state"], "cancelled")

    def test_terminal_response_missing_amount_is_unknown(self) -> None:
        rest = _CancelThenRecheckRest(None)
        for result in (
            {"order": {"order_id": "o-2", "order_state": "cancelled"}},
            {"order": {"order_id": "o-2", "order_state": "cancelled", "filled_amount": None}},
            {"order": {"order_id": "o-2", "order_state": "rejected", "filled_amount": "x"}},
        ):
            with self.subTest(result=result), self.assertRaises(OrderStateUnknown):
                wait_for_order_fill(rest, result, timeout_seconds=0.0, poll_interval_seconds=0.0)

    def test_no_cancel_on_timeout_is_unknown_not_clean(self) -> None:
        rest = _CancelThenRecheckRest(None)
        with self.assertRaises(OrderStateUnknown):
            wait_for_order_fill(
                rest, _OPEN_RESULT, timeout_seconds=0.0, poll_interval_seconds=0.0, cancel_on_timeout=False,
            )
        self.assertFalse(rest.cancelled)

    def test_null_open_orders_and_history_are_unknown(self) -> None:
        for bad in (None, {}, "[]"):
            with self.subTest(open_orders=bad), self.assertRaises(OrderStateUnknown):
                reconcile_after_transient(
                    _CancelThenRecheckRest(None, open_orders=bad), instrument=SHORT_PUT_1, label="L",
                )
            with self.subTest(history=bad), self.assertRaises(OrderStateUnknown):
                fills_by_label(
                    _CancelThenRecheckRest(None, history=bad), instrument=SHORT_PUT_1, label="L", since_ms=0,
                )
        self.assertEqual(
            reconcile_after_transient(_CancelThenRecheckRest(None, open_orders=[]), instrument=SHORT_PUT_1, label="L"),
            [],
        )
        self.assertEqual(
            fills_by_label(_CancelThenRecheckRest(None, history=[]), instrument=SHORT_PUT_1, label="L", since_ms=0),
            [],
        )

    def test_history_row_with_bad_amount_or_timestamp_is_unknown(self) -> None:
        rows = (
            [{"label": "L", "order_id": "h1", "creation_timestamp": 5}],
            [{"label": "L", "order_id": "h1", "creation_timestamp": 5, "filled_amount": None}],
            [{"label": "L", "order_id": "h1", "filled_amount": 0.2}],
            ["garbage"],
        )
        for history in rows:
            with self.subTest(history=history), self.assertRaises(OrderStateUnknown):
                fills_by_label(
                    _CancelThenRecheckRest(None, history=history), instrument=SHORT_PUT_1, label="L", since_ms=0,
                )
        # 其他 label 的条目与本腿无关，不因字段缺失拒绝
        other = [{"label": "other", "order_id": "x"}]
        self.assertEqual(
            fills_by_label(_CancelThenRecheckRest(None, history=other), instrument=SHORT_PUT_1, label="L", since_ms=0),
            [],
        )


class _PerpNullPendingRest(_SimMmRest):
    def __init__(self) -> None:
        super().__init__()
        self.orders = 0

    def private_get(self, method, params):
        if method == "private/get_open_orders_by_instrument":
            return None
        if method in ("private/buy", "private/sell"):
            self.orders += 1
        return super().private_get(method, params)


class B06PerpNullPendingTest(unittest.TestCase):
    def test_null_pending_blocks_perp_orders(self) -> None:
        cfg = _review_cfg()
        rest = _PerpNullPendingRest()
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        plan = perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0)
        with self.assertRaisesRegex(RuntimeError, "挂单查询回包无效"):
            perp.execute_plan(plan, dry_run=False, order_type="market")
        self.assertEqual(rest.orders, 0)


class _TwoLegOpenAfterCancelRest(FakeDeribitRest):
    """两条新短腿：第一条超时、撤单成功但复查仍 open 且缺成交量。"""

    def __init__(self) -> None:
        super().__init__()
        self.submitted: list[str] = []
        self.cancelled: set[str] = set()

    def private_get(self, method, params):
        if method in ("private/buy", "private/sell"):
            self.submitted.append(params["instrument_name"])
            oid = f"o-{len(self.submitted)}"
            return {"order": {"order_id": oid, "order_state": "open", "filled_amount": 0.0}}
        if method == "private/get_order_state":
            if params["order_id"] in self.cancelled:
                return {"order_id": params["order_id"], "order_state": "open"}
            return {"order_id": params["order_id"], "order_state": "open", "filled_amount": 0.0}
        if method == "private/cancel":
            self.cancelled.add(params["order_id"])
            return {"order_id": params["order_id"]}
        if method == "private/get_user_trades_by_order":
            return []
        return super().private_get(method, params)


class B06RebalancerStopsAfterUnprovenCancelTest(unittest.TestCase):
    def test_second_leg_not_submitted(self) -> None:
        rest = _TwoLegOpenAfterCancelRest()
        reb = make_rebalancer(rest, rebalance_threshold=0.0)
        target = {SHORT_PUT_1: -0.5, "BTC-270129-80000-P": -0.5}
        result = reb.execute_rebalance(target)
        self.assertEqual(len(rest.submitted), 1, f"撤单未证实后不得继续下一腿: {rest.submitted}")
        self.assertFalse(result.executed)
        self.assertTrue(any("订单状态未知" in m for m in result.messages), result.messages)


# ---------- B-06 补充：巡检 / 采纳的永续挂单查询回包为 null 不得当作无挂单 ----------


class _NullPerpOrdersRest(_SimMmRest):
    def private_get(self, method, params):
        if method == "private/get_open_orders_by_instrument":
            return None
        return super().private_get(method, params)


class B06NullPendingInMonitorAndAdoptTest(_IsolatedStateMixin, unittest.TestCase):
    def test_adopt_refuses_null_perp_orders(self) -> None:
        rest = _NullPerpOrdersRest()
        reb = OptionsRebalancer(_review_cfg(), rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", _review_cfg())
        perp.spec = SPEC
        with patch("run_trade.session._prepare_live_context", return_value=(reb, perp, None, {})):
            self.assertEqual(adopt_live_state(_review_cfg()), 1)
        self.assertFalse(self.state_path.exists(), "无法证明无挂单时不得写入采纳状态")

    def test_monitor_refuses_null_perp_orders(self) -> None:
        from run_trade.monitor import run_monitor

        rest = _NullPerpOrdersRest()

        class _Reb(OptionsRebalancer):
            def __init__(self, cfg):
                super().__init__(cfg, rest=rest)

        with (
            patch("deribit.executor.OptionsRebalancer", _Reb),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.alerts.send_monitor_alert") as send,
        ):
            # 审计 B-16 起：采集失败不再逸出，发送「巡检自身失败」告警并返回非零
            self.assertEqual(run_monitor(_review_cfg(), now=pd.Timestamp(NOW_D2)), 1)
        self.assertTrue(any("挂单查询回包无效" in a for a in send.call_args.args[1].alerts))


# ---------- B-07：下单前持久化意图，强杀后可从意图日志发现成交缺口 ----------


class _FillingRest(_SimMmRest):
    """期权单立即成交；订单写入按合约的历史（带 label / creation_timestamp），持仓随之更新。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.history: dict[str, list[dict]] = {}
        self.submitted: list[tuple[str, str, str]] = []
        self.intents_at_submit: list[list[dict]] = []
        self.pos: dict[str, float] = {}

    def private_get(self, method, params):
        if method in ("private/buy", "private/sell"):
            inst = params["instrument_name"]
            self.intents_at_submit.append(unresolved_execution_intents())
            action = method.split("/")[1]
            amount = float(params.get("amount", params.get("contracts", 0.0)))
            oid = f"ord-{len(self.submitted) + 1}"
            self.submitted.append((action, inst, params["label"]))
            row = {
                "order_id": oid, "order_state": "filled", "direction": action,
                "filled_amount": amount, "average_price": 0.03, "label": params["label"],
                "creation_timestamp": int(time.time() * 1000), "instrument_name": inst,
            }
            self.history.setdefault(inst, []).insert(0, row)
            self.pos[inst] = self.pos.get(inst, 0.0) + (amount if action == "buy" else -amount)
            self.positions = [
                {"instrument_name": k, "size": v, "kind": "option"} for k, v in self.pos.items() if abs(v) > 1e-12
            ]
            return {"order": dict(row)}
        if method == "private/get_order_history_by_instrument":
            return list(self.history.get(params["instrument_name"], []))
        if method == "private/get_user_trades_by_order":
            return [{"fee": 0.0}]
        return super().private_get(method, params)


class B07ExecutionIntentJournalTest(_IsolatedStateMixin, unittest.TestCase):
    def _cfg(self) -> dict:
        cfg = _review_cfg()
        cfg["execution"].update(dry_run=False, fill_timeout_seconds=0.0, fill_poll_interval_seconds=0.0)
        return cfg

    def _execute(self, rest: _FillingRest, *, target=None) -> int:
        cfg = self._cfg()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        option_target = dict(target or {SHORT_PUT_1: -1.0})
        plan = reb.plan_rebalance(option_target)
        return _execute_live_target(
            cfg, rebalancer=reb, perp=perp, option_target=option_target, perp_plan=None,
            target=option_target, actual={}, decision_date=D2, phase="short_put", regime="normal",
            option_plan=plan,
        )

    def _seed_confirmed_d1(self, *, fills=None, cashflow: float = 0.0) -> None:
        LiveExecutionState(
            decision_date=D1, status="confirmed", desired_positions={}, actual_positions={},
            fills=list(fills or []), gross_option_cashflow_btc=cashflow, phase="cash", regime="normal",
        ).save()

    def _adopt(self, rest: _FillingRest) -> int:
        cfg = _review_cfg()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        with (
            patch("run_trade.session._prepare_live_context", return_value=(reb, perp, None, dict(rest.pos))),
            patch("run_trade.session.pd.Timestamp.now", return_value=pd.Timestamp(NOW_D2)),
        ):
            return adopt_live_state(cfg)

    def test_intent_persisted_before_first_order_and_closed_on_confirmed(self) -> None:
        self._seed_confirmed_d1()
        rest = _FillingRest()
        self.assertEqual(self._execute(rest), 0)
        self.assertEqual(len(rest.submitted), 1)
        seen = rest.intents_at_submit[0]
        self.assertEqual(len(seen), 1, "提交订单时意图必须已落盘")
        self.assertEqual([o["label"] for o in seen[0]["orders"]], [rest.submitted[0][2]])
        self.assertIn(SHORT_PUT_1, seen[0]["instruments"])
        self.assertEqual(unresolved_execution_intents(), [])
        kinds = [e["kind"] for e in load_intent_events()]
        self.assertEqual(kinds, ["execution_intent", "execution_result"])
        self.assertEqual(load_intent_events()[1]["status"], "confirmed")
        self.assertEqual(LiveExecutionState.load().status, "confirmed")

    def test_intent_write_failure_blocks_all_orders(self) -> None:
        self._seed_confirmed_d1()
        rest = _FillingRest()
        with patch("run_trade.executor.append_execution_intent", side_effect=OSError("disk full")):
            self.assertEqual(self._execute(rest), 1)
        self.assertEqual(rest.submitted, [])
        self.assertEqual(LiveExecutionState.load().decision_date, D1, "未下单时不得改写主状态")

    def test_partial_run_closes_intent(self) -> None:
        self._seed_confirmed_d1()
        rest = _FillingRest()
        with patch("run_trade.executor._actual_positions", side_effect=RuntimeError("positions 502")):
            self.assertEqual(self._execute(rest), 1)
        self.assertEqual(LiveExecutionState.load().status, "partial")
        self.assertEqual(unresolved_execution_intents(), [])
        self.assertEqual(load_intent_events()[-1]["status"], "partial")

    def test_kill_between_fill_and_persist_blocks_and_adopt_requires_gap_fill(self) -> None:
        self._seed_confirmed_d1()
        rest = _FillingRest()
        with (
            patch("run_trade.executor._persist_live_state", side_effect=SystemExit("killed")),
            self.assertRaises(SystemExit),
        ):
            self._execute(rest)
        # 主状态仍是旧 confirmed，交易所已有成交：只有意图、没有结果行
        stale = LiveExecutionState.load()
        self.assertEqual((stale.decision_date, stale.fills), (D1, []))
        open_intents = unresolved_execution_intents()
        self.assertEqual(len(open_intents), 1)

        # 自动决策被拦截（即使仓位核对在别处也会失败，也要给出意图缺口这一根因）
        with self.assertRaisesRegex(StateConsistencyError, "未闭合的执行意图"):
            _resolve_strategy_target(self._cfg(), execute=True, actual={}, decision_date=D2)
        report = evaluate_monitor(
            _review_cfg(), summary={"equity": 1.0, "maintenance_margin": 0.0}, actual=dict(rest.pos),
            live_state=stale, spot=100_000.0, open_orders=0, now=pd.Timestamp(NOW_D2),
        )
        self.assertTrue(any("未闭合的执行意图" in a for a in report.alerts), report.alerts)

        # 采纳按 label 前缀清扫：本地 fills 漏记 → 拒绝并列出订单号
        with self.assertRaisesRegex(StateReadError, "ord-1"):
            self._adopt(rest)
        self.assertEqual(len(unresolved_execution_intents()), 1, "拒绝采纳时不得关闭意图")
        self.assertEqual(LiveExecutionState.load().decision_date, D1)

        # 人工按交易所记录补录成交后，采纳通过并关闭意图
        recovered = _fill(SHORT_PUT_1, "sell", 1.0, 0.03, "ord-1")
        self._seed_confirmed_d1(fills=[recovered], cashflow=0.03)
        self.assertEqual(self._adopt(rest), 0)
        self.assertEqual(unresolved_execution_intents(), [])
        adopted = LiveExecutionState.load()
        self.assertEqual(adopted.status, "confirmed")
        self.assertEqual([f["order_id"] for f in adopted.fills], ["ord-1"])
        self.assertEqual(load_intent_events()[-1]["kind"], "execution_intent_acknowledged")

    def test_adopt_refuses_when_sweep_cannot_prove_completeness(self) -> None:
        self._seed_confirmed_d1()
        rest = _FillingRest()
        with (
            patch("run_trade.executor._persist_live_state", side_effect=SystemExit("killed")),
            self.assertRaises(SystemExit),
        ):
            self._execute(rest)

        class _NullHistory(_FillingRest):
            def private_get(self, method, params):
                if method == "private/get_order_history_by_instrument":
                    return None
                return super().private_get(method, params)

        broken = _NullHistory()
        broken.pos = dict(rest.pos)
        broken.positions = list(rest.positions)
        with self.assertRaisesRegex(StateReadError, "清扫失败"):
            self._adopt(broken)
        self.assertEqual(len(unresolved_execution_intents()), 1)

    def test_unhashable_intent_kind_preserves_monitor_risk_alerts(self) -> None:
        path = intent_journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        for kind in ("[]", "{}"):
            with self.subTest(kind=kind):
                path.write_text(f'{{"version":1,"kind":{kind}}}\n', encoding="utf-8")
                with self.assertRaisesRegex(StateReadError, "kind 非法"):
                    load_intent_events()
                report = evaluate_monitor(
                    _review_cfg(), summary={"equity": 1.0, "maintenance_margin": 0.9}, actual={},
                    live_state=None, spot=100_000.0, open_orders=0, now=pd.Timestamp(NOW_D2),
                )
                self.assertEqual(report.exit_code, 2)
                self.assertTrue(any("执行意图日志不可用" in a and "kind 非法" in a for a in report.alerts))
                self.assertTrue(any("维持保证金" in a and "超上限" in a for a in report.alerts))

    def test_corrupt_intent_journal_refuses_without_emergency_channel(self) -> None:
        self._seed_confirmed_d1()
        path = intent_journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json\n", encoding="utf-8")
        with self.assertRaises(StateReadError):
            _resolve_strategy_target(self._cfg(), execute=True, actual={}, decision_date=D2)


class B07LabelPrefixSweepTest(unittest.TestCase):
    class _Rest:
        def __init__(self, rows):
            self.rows = rows

        def private_get(self, method, params):
            assert method == "private/get_order_history_by_instrument"
            return list(self.rows)

    def _row(self, oid, label, ts, amount=0.5):
        return {"order_id": oid, "label": label, "creation_timestamp": ts, "filled_amount": amount,
                "average_price": 0.02, "order_state": "filled", "direction": "sell"}

    def test_prefix_filters_label_and_time(self) -> None:
        rows = [
            self._row("a", "cot-1111", 200),
            self._row("b", "manual-x", 200),
            self._row("c", "cot-2222", 50),
            self._row("d", "cotx-3333", 200),
        ]
        swept = fills_by_label_prefix(self._Rest(rows), instrument=SHORT_PUT_1, label_prefix="cot", since_ms=100)
        self.assertEqual([f["order_id"] for f in swept], ["a"])
        self.assertEqual(swept[0]["direction"], "sell")

    def test_full_page_not_reaching_since_is_unknown(self) -> None:
        rows = [self._row(f"o{i}", "manual", 1_000 + i) for i in range(5)]
        with self.assertRaisesRegex(OrderStateUnknown, "截断"):
            fills_by_label_prefix(self._Rest(rows), instrument=SHORT_PUT_1, label_prefix="cot", since_ms=100, count=5)
        rows[-1]["creation_timestamp"] = 10  # 最旧一条早于 since：窗口已覆盖
        self.assertEqual(
            fills_by_label_prefix(self._Rest(rows), instrument=SHORT_PUT_1, label_prefix="cot", since_ms=100, count=5),
            [],
        )

    def test_single_leg_full_page_requires_history_before_since(self) -> None:
        for oldest in (100, 101, None):
            with self.subTest(oldest=oldest):
                rows = [self._row(f"o{i}", "manual", oldest) for i in range(20)]
                with self.assertRaisesRegex(OrderStateUnknown, "截断"):
                    fills_by_label(self._Rest(rows), instrument=SHORT_PUT_1, label="cot-1", since_ms=100)

    def test_single_leg_covered_page_preserves_fill_fields(self) -> None:
        rows = [self._row("a", "cot-1", 200)] + [self._row(f"o{i}", "manual", 150) for i in range(18)]
        expected = [{"order_id": "a", "order_state": "filled", "filled_amount": 0.5, "average_price": 0.02}]
        self.assertEqual(fills_by_label(self._Rest(rows), instrument=SHORT_PUT_1, label="cot-1", since_ms=100), expected)
        rows.append(self._row("old", "manual", 100))
        with self.assertRaisesRegex(OrderStateUnknown, "截断"):
            fills_by_label(self._Rest(rows), instrument=SHORT_PUT_1, label="cot-1", since_ms=100)
        rows[-1]["creation_timestamp"] = 99
        self.assertEqual(fills_by_label(self._Rest(rows), instrument=SHORT_PUT_1, label="cot-1", since_ms=100), expected)


# ---------- B-08：首次 partial 只有 pending 时，采纳先按实际仓位收敛 pending ----------


class B08AdoptPendingOnlyPartialTest(_IsolatedStateMixin, unittest.TestCase):
    def _seed_first_partial(self) -> None:
        leg = _leg(SHORT_PUT_1, 1.0, entry=0.03, tenor="weekly")
        leg.exit_policy_id = "weekly_tp"
        leg.take_profit_pct = 0.55
        state = LiveExecutionState(
            decision_date=D1, status="partial",
            desired_positions={SHORT_PUT_1: -1.0}, actual_positions={SHORT_PUT_1: -0.6},
            order_ids=["o-first"], fills=[_fill(SHORT_PUT_1, "sell", 0.6, 0.025, "o-first")],
            gross_option_cashflow_btc=0.6 * 0.025, phase="short_put", regime="normal",
            strategy=None, pending_strategy=_strategy_blob([leg]),
        )
        state.save()

    def test_adopt_converges_pending_and_keeps_strategy_fields(self) -> None:
        self._seed_first_partial()
        self.assertEqual(self._adopt({SHORT_PUT_1: -0.6}), 0)
        adopted = LiveExecutionState.load()
        self.assertEqual(adopted.status, "confirmed")
        self.assertIsNone(adopted.pending_strategy)
        self.assertIsNotNone(adopted.strategy, "pending 可收敛时不得清空为冷启动")
        st, _wings = strategy_from_dict(adopted.strategy)
        self.assertEqual(len(st.shorts), 1)
        leg = st.shorts[0]
        self.assertEqual(leg.quote.raw_symbol, SHORT_PUT_1)
        self.assertAlmostEqual(leg.contracts, 0.6)
        self.assertAlmostEqual(leg.entry_mark, 0.025, msg="开仓均价取实际成交 VWAP")
        self.assertEqual(leg.tenor, "weekly")
        self.assertEqual(leg.exit_policy_id, "weekly_tp")
        self.assertAlmostEqual(leg.take_profit_pct, 0.55)
        self.assertAlmostEqual(st.premium.balance_btc, 0.015)
        self.assertEqual(adopted.audit_log[-1]["kind"], "adopt_converge")

    def test_adopt_falls_back_to_cold_start_when_pending_cannot_converge(self) -> None:
        self._seed_first_partial()
        # 交易所出现两份账本都不认识、快照也取不到的合约：收敛失败 → 清空（旧行为）
        with patch("run_trade.session._converge_for_adopt", side_effect=RuntimeError("unknown leg")):
            self.assertEqual(self._adopt({SHORT_PUT_1: -0.6}), 0)
        adopted = LiveExecutionState.load()
        self.assertIsNone(adopted.strategy)
        self.assertIsNone(adopted.pending_strategy)


if __name__ == "__main__":
    unittest.main()
