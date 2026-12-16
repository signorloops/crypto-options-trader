"""复审 A1 两轮离线回归。故障只在交易所桩成交后注入，次轮恢复正常磁盘。"""

import builtins
import errno
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from test_audit_b01_b04_review import (
    D1,
    D2,
    NOW_D2,
    SHORT_PUT_1,
    _fill,
    _IsolatedStateMixin,
    _review_cfg,
    _SimMmRest,
)

from execution.live_state import (
    LiveExecutionState,
    StateReadError,
    acknowledge_emergency_events,
    append_emergency_event,
    unacknowledged_emergency_events,
)
from run_trade.monitor import ALERT_EXIT_CODE, evaluate_monitor
from run_trade.session import persist_emergency_fills


class _BuybackRest(_SimMmRest):
    def __init__(self, state_path):
        super().__init__(positions=[{"instrument_name": SHORT_PUT_1, "size": -2.0}])
        self.state_path = state_path
        self.orders = []
        self.before_submit = []

    def private_get(self, method, params):
        if method in ("private/buy", "private/sell"):
            self.before_submit = unacknowledged_emergency_events(self.state_path)
            self.orders.append((method, params["amount"], params["reduce_only"]))
            self.positions = []
            return {"order": {"order_id": "z", "order_state": "filled", "filled_amount": 2, "average_price": 0.03}}
        if method == "private/get_user_trades_by_order":
            return [{"fee": 0}]
        return super().private_get(method, params)


class TestEmergencyIntent(_IsolatedStateMixin, unittest.TestCase):
    def _two_rounds(self, fault, *, checkpoint=True):
        if checkpoint:
            LiveExecutionState(decision_date=D1).save()
            before = self.state_path.read_bytes()
            self.bak_path.write_bytes(before + b"\n")
        # 阳性对照：未加锁的同一空仓确实会走到卖开入口。
        rc, calls = self._run_real_strategy_probe(actual={})
        self.assertEqual(rc, 0)
        self.assertTrue(any(o.phase == "D" and o.action == "sell" for o in calls[0]["option_plan"].orders))

        rest = _BuybackRest(self.state_path)
        real_open, real_read = builtins.open, Path.read_text
        injected = []

        def fail_open(path, mode="r", *args, **kwargs):
            if rest.orders and fault in ("tmp", "both") and (
                path == self.state_path.with_suffix(".json.tmp") or (fault == "both" and path == self.journal_path)
            ):
                injected.append(path)
                raise OSError(errno.ENOSPC, "disk full")
            return real_open(path, mode, *args, **kwargs)

        def fail_read(path, *args, **kwargs):
            if rest.orders and path == self.state_path and fault == "read" and not injected:
                injected.append(path)
                raise OSError(errno.EIO, "read error")
            return real_read(path, *args, **kwargs)

        with (
            patch("builtins.open", fail_open),
            patch.object(Path, "read_text", fail_read),
            self.assertLogs(level="ERROR") as logs,
        ):
            self.assertEqual(self._run_real_strategy_probe(actual={SHORT_PUT_1: -2.0}, rest=rest), (1, []))
        self.assertEqual(rest.orders, [("private/buy", 2.0, True)])
        self.assertEqual(rest.positions, [])
        self.assertEqual(len(injected), {"ok": 0, "read": 1, "tmp": 1, "both": 2}[fault])

        # 必须实际重跑，不能仅靠第一轮报错推断没有新增风险。
        self.assertEqual(self._run_real_strategy_probe(actual={}, rest=rest), (1, []))
        self.assertEqual(rest.orders, [("private/buy", 2.0, True)])
        state = LiveExecutionState.load()
        report = evaluate_monitor(
            _review_cfg(), summary={"equity": 1.0, "maintenance_margin": 0.0},
            actual={}, live_state=state, spot=100_000.0, open_orders=0, now=pd.Timestamp(NOW_D2),
        )
        self.assertEqual(report.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("独立降风险" in alert for alert in report.alerts))
        self.assertEqual(len(rest.before_submit), 1)
        intent = rest.before_submit[0]
        self.assertEqual(intent["kind"], "emergency_reduce_intent")
        self.assertTrue(intent["intent_id"])
        self.assertTrue(intent["manual_review_required"])
        events = unacknowledged_emergency_events(self.state_path)
        self.assertEqual(events[0], intent)
        if fault != "ok":
            if checkpoint:
                self.assertEqual(self.state_path.read_bytes(), before)
                self.assertEqual(self.bak_path.read_bytes(), before + b"\n")
            else:
                self.assertIsNone(state)
            with self.assertRaises(StateReadError):
                self._adopt({})
        if fault == "both":
            self.assertEqual(events, [intent])
            self.assertTrue(any(intent["intent_id"] in alert for alert in report.alerts))
            with self.assertRaisesRegex(StateReadError, "缺少结果"):
                acknowledge_emergency_events(state_path=self.state_path)
            self.assertTrue(any("CRITICAL" in line and intent["intent_id"] in line for line in logs.output))
            return intent
        self.assertEqual(len(events), 2)
        result = events[1]
        self.assertEqual(result["intent_id"], intent["intent_id"])
        if fault == "ok":
            self.assertTrue(state.manual_review_required)
            self.assertEqual(result["fills"], state.fills)
            self.assertEqual(self._adopt({}), 0)
            self.assertEqual(unacknowledged_emergency_events(self.state_path), [])
            self.assertAlmostEqual(LiveExecutionState.load().gross_option_cashflow_btc, -0.06)
        else:
            self.assertEqual(result["raw_fills"][0]["order_id"], "z")
            self.assertIn("StateReadError" if fault == "read" else "OSError", result["persist_error"])

    def test_success(self):
        self._two_rounds("ok")

    def test_main_tmp_full(self):
        self._two_rounds("tmp")

    def test_post_fill_read_eio(self):
        self._two_rounds("read")

    def test_both_full(self):
        self._two_rounds("both")

    def test_success_without_checkpoint(self):
        self._two_rounds("ok", checkpoint=False)

    def test_tmp_full_without_checkpoint(self):
        self._two_rounds("tmp", checkpoint=False)

    def test_post_fill_eio_without_checkpoint(self):
        self._two_rounds("read", checkpoint=False)

    def test_both_full_without_checkpoint_then_manual_recovery(self):
        intent = self._two_rounds("both", checkpoint=False)
        with patch.object(LiveExecutionState, "load", return_value=None):
            self.assertEqual(self._run_real_strategy_probe(actual={}), (1, []))
        append_emergency_event({
            **intent, "kind": "emergency_reduce", "audit": {"outcome": "manual: 交易所核实买回 2 张"},
            "fills": [_fill(SHORT_PUT_1, "buy", 2.0, 0.03, "z")], "option_cashflow_btc": -0.06,
        }, state_path=self.state_path)
        self.assertEqual(self._adopt({}), 0)
        self.assertAlmostEqual(LiveExecutionState.load().gross_option_cashflow_btc, -0.06)

    def test_interrupted_after_fill_leaves_unpaired_intent(self):
        rest = _BuybackRest(self.state_path)
        with patch("run_trade.emergency.persist_emergency_fills", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self._run_real_strategy_probe(actual={SHORT_PUT_1: -2.0}, rest=rest)
        self.assertEqual(self._run_real_strategy_probe(actual={}, rest=rest), (1, []))
        self.assertEqual(rest.orders, [("private/buy", 2.0, True)])
        intent, = unacknowledged_emergency_events(self.state_path)
        result = {**intent, "kind": "emergency_reduce", "audit": {"outcome": "manual"}}
        for invalid in (
            [result, intent], [intent, intent, result], [intent, result, result],
            [intent, {**result, "decision_date": D1}], [intent, {**result, "intent_id": "other"}],
            [intent, {**result, "audit": {}}], [intent, {**result, "audit": {"outcome": "manual", "intent_id": "other"}}],
        ):
            with self.subTest(invalid=invalid):
                self.journal_path.write_bytes(b"")
                for event in invalid:
                    append_emergency_event(event, state_path=self.state_path)
                with self.assertRaises(StateReadError):
                    self._adopt({})
                self.assertFalse(self.state_path.exists())

    def test_intent_write_failure_stops_before_order(self):
        rest = _BuybackRest(self.state_path)
        with (
            patch("run_trade.emergency.append_emergency_event", side_effect=OSError(errno.ENOSPC, "disk full")),
            self.assertLogs(level="CRITICAL"),
        ):
            self.assertEqual(self._run_real_strategy_probe(actual={SHORT_PUT_1: -2.0}, rest=rest), (1, []))
        self.assertFalse(rest.orders)

    def test_read_error_journals_before_reraising(self):
        with (
            patch.object(LiveExecutionState, "load", side_effect=StateReadError("EIO")),
            self.assertRaisesRegex(StateReadError, "EIO"),
        ):
            persist_emergency_fills([_fill(SHORT_PUT_1, "buy", 2.0, 0.03, "z")],
                                    decision_date=D2, audit={"outcome": "executed"})
        self.assertEqual(unacknowledged_emergency_events(self.state_path)[0]["raw_fills"][0]["order_id"], "z")
