"""独立复审 N1 / N2 / C3 离线回归测试（全离线/内存桩，不触碰主网或私有接口、不改风控参数）。

依据 /tmp/opus_options_b_fix_review_report.txt：
- N1 [B, R3 残留]: 紧急买回成交各字段有限但现金流乘积溢出（1e200 × 1e200 = inf），或主状态 save()
  写前自检失败时，此前「既不落锁也不写日志」；现在走估值失败分支或独立日志兜底，同日重跑被拦截。
  执行器两个成交后 except 分支同理（proposed_strategy 无法反序列化 → partial 落盘自检失败）。
- N2 [B, R10 衍生]: --adopt-state 不得静默丢弃主状态 audit_log 中尚未并入 fills 的原始成交证据
  （unverified_fill_evidence / valuation_error），与 R3 同口径拒绝；修正成交（同 order_id）并入后或人工
  明确核销后才可采纳。
- C3 [C]: execution/orders.py 不再把交易所显式返回的 null 均价归零。
"""

from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from test_audit_b01_b04_review import (
    D1,
    D2,
    SHORT_PUT_1,
    SHORT_PUT_2,
    SPEC,
    _fill,
    _IsolatedStateMixin,
    _review_cfg,
    _SimMmRest,
    _valid_payload,
)

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.rest import TransientError
from execution.live_state import (
    LiveExecutionState,
    StateContentError,
    StateReadError,
    acknowledge_emergency_events,
    append_emergency_event,
    event_requires_manual_review,
    load_emergency_events,
    unacknowledged_emergency_events,
)
from execution.orders import OrderStateUnknown, _capture_partial_fill, _terminal_failure, fills_by_label, reconcile_after_transient
from execution.strategy_state import strategy_to_dict
from models.instruments import PERP_COL
from run_trade.executor import _execute_live_target, _partition_valid_fills, _resolve_strategy_target
from run_trade.session import persist_emergency_fills, unresolved_fill_evidence
from run_trade.state_errors import StateConsistencyError
from strategy.wheel import WheelState

_EMERGENCY_AUDIT = {"kind": "emergency_reduce", "outcome": "executed"}


def _overflow_buyback(oid: str = "em-overflow") -> dict:
    # 两个字段各自有限，validate_fill_record 放行；乘积 1e400 溢出为 inf
    return _fill(SHORT_PUT_1, "buy", 1e200, 1e200, oid)


class TestN1NonFiniteValuationStillLocks(_IsolatedStateMixin, unittest.TestCase):
    """N1 (1): 估值结果非有限时走估值失败分支，而不是让 save() 自检拒绝后什么也不写。"""

    def _assert_locked_with_raw_evidence(self, oid: str) -> None:
        events = unacknowledged_emergency_events(self.state_path)
        self.assertEqual(len(events), 1, events)
        ev = events[0]
        self.assertIn("非有限", ev["valuation_error"])
        self.assertEqual(ev["fills"], [])
        self.assertIsNone(ev["option_cashflow_btc"])
        self.assertEqual([f["order_id"] for f in ev["raw_fills"]], [oid])
        self.assertTrue(event_requires_manual_review(ev))
        # 同日重跑：执行入口必须拦截（主文件锁或独立日志任一即可）
        with self.assertRaises(StateConsistencyError):
            _resolve_strategy_target(_review_cfg(), execute=True, actual={}, decision_date=D2)
        # 采纳与 R3 同口径拒绝
        with self.assertRaises(StateReadError):
            self._adopt({})

    def test_overflow_product_without_local_state_writes_lock_and_journal(self) -> None:
        self.assertFalse(self.state_path.exists())
        persist_emergency_fills([_overflow_buyback()], decision_date=D2, audit=dict(_EMERGENCY_AUDIT))
        main = LiveExecutionState.load()
        self.assertIsNotNone(main, "估值溢出时主文件必须写出待核对锁")
        self.assertTrue(main.manual_review_required)
        self.assertEqual(main.fills, [])
        self.assertEqual(main.gross_option_cashflow_btc, 0.0)
        self.assertIn("非有限", main.audit_log[-1]["valuation_error"])
        self._assert_locked_with_raw_evidence("em-overflow")

    def test_overflow_product_with_valid_previous_state_keeps_ledger_and_locks(self) -> None:
        self.state_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        persist_emergency_fills([_overflow_buyback("em-ovf-2")], decision_date=D2, audit=dict(_EMERGENCY_AUDIT))
        main = LiveExecutionState.load()
        self.assertTrue(main.manual_review_required)
        self.assertEqual([f["order_id"] for f in main.fills], ["o1"], "非有限成交不得并入 fills")
        self.assertAlmostEqual(main.gross_option_cashflow_btc, 0.02)
        self._assert_locked_with_raw_evidence("em-ovf-2")

    def test_overflow_product_with_corrupt_main_goes_to_valuation_error_journal(self) -> None:
        # 坏主文件分支：此前 option_cashflow_btc=inf 被写成字符串 'inf'，日志整体不可读
        self.bak_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        self.state_path.write_text(json.dumps(_valid_payload(status="BROKEN"), indent=2), encoding="utf-8")
        main_before = self.state_path.read_text(encoding="utf-8")
        persist_emergency_fills([_overflow_buyback("em-ovf-3")], decision_date=D2, audit=dict(_EMERGENCY_AUDIT))
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
        events = load_emergency_events(self.state_path)  # 必须可读（不抛 StateReadError）
        self.assertEqual(len(events), 1)
        self.assertIn("非有限", events[0]["valuation_error"])
        self.assertTrue(events[0]["manual_review_required"])


class TestN1SaveFailureFallsBackToJournal(_IsolatedStateMixin, unittest.TestCase):
    """N1 (2): 常规分支 save() 失败时把原始成交与锁写入独立日志后再上抛。"""

    def test_emergency_regular_branch_save_failure_journals_raw_fills_and_reraises(self) -> None:
        self.state_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        main_before = self.state_path.read_text(encoding="utf-8")

        def _failing_save(state, *_a, **_k):
            raise StateContentError(self.state_path, ["模拟写前自检拒绝"], state)

        with patch.object(LiveExecutionState, "save", _failing_save), self.assertRaises(StateContentError):
            persist_emergency_fills(
                [_fill(SHORT_PUT_1, "buy", 1.0, 0.03, "em-save-fail")],
                decision_date=D2,
                audit=dict(_EMERGENCY_AUDIT),
            )
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
        events = unacknowledged_emergency_events(self.state_path)
        self.assertEqual(len(events), 1)
        self.assertEqual([f["order_id"] for f in events[0]["raw_fills"]], ["em-save-fail"])
        self.assertIn("模拟写前自检拒绝", events[0]["persist_error"])
        self.assertTrue(events[0]["manual_review_required"])
        with self.assertRaises(StateConsistencyError):
            _resolve_strategy_target(_review_cfg(), execute=True, actual={SHORT_PUT_1: -1.0}, decision_date=D2)
        with self.assertRaises(StateReadError):
            self._adopt({})

    def test_executor_post_fill_partial_save_failure_journals_fills(self) -> None:
        class _PerpSellRest(_SimMmRest):
            def private_get(self, method, params):
                if method == "private/sell":
                    self._perp_size_usd = -10.0
                    return {
                        "order": {
                            "order_id": "perp-n1-1",
                            "order_state": "filled",
                            "filled_amount": 10.0,
                            "average_price": 100_000.0,
                            "direction": "sell",
                        }
                    }
                if method in ("private/get_positions", "private/get_open_orders_by_currency"):
                    return []
                return super().private_get(method, params)

        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _PerpSellRest()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        perp_plan = perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0)
        bad_strategy = strategy_to_dict(WheelState(perp_contracts=-1.0), {})
        bad_strategy["shorts"] = "corrupt"  # 反序列化器会拒绝 → reconcile 失败 → partial 落盘自检也失败

        with self.assertRaises(StateContentError):
            _execute_live_target(
                cfg,
                rebalancer=reb,
                perp=perp,
                option_target={},
                perp_plan=perp_plan,
                target={PERP_COL: -1.0},
                actual={},
                decision_date=D2,
                phase="hold_usd",
                regime="normal",
                proposed_strategy=bad_strategy,
                option_plan=reb.plan_rebalance({}),
            )
        self.assertFalse(self.state_path.exists(), "坏检查点不得写出")
        events = unacknowledged_emergency_events(self.state_path)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["kind"], "execution_persist_failure")
        self.assertEqual([f["order_id"] for f in ev["raw_fills"]], ["perp-n1-1"])
        self.assertEqual(ev["audit"]["status"], "partial")
        # 同日重跑：无主文件但有待核对日志 → 拦截，不冷启动
        with self.assertRaises(StateConsistencyError):
            _resolve_strategy_target(_review_cfg(), execute=True, actual={PERP_COL: -1.0}, decision_date=D2)

    def test_partition_treats_overflowing_option_cashflow_as_unverified(self) -> None:
        ok = _fill(SHORT_PUT_1, "sell", 1.0, 0.02, "ok")
        perp_big = {**_fill("BTC-PERPETUAL", "sell", 1e200, 1e200, "perp-big")}
        valid, invalid = _partition_valid_fills([ok, _overflow_buyback(), perp_big])
        self.assertEqual([f["order_id"] for f in valid], ["ok", "perp-big"], "永续不计期权现金流，不受影响")
        self.assertEqual([f["order_id"] for f in invalid], ["em-overflow"])


def _evidence_entry(raw: list[dict], *, kind: str = "unverified_fill_evidence") -> dict:
    return {
        "kind": kind,
        "error": "RuntimeError: 成交记录存在方向或数值异常",
        "raw_fills": raw,
        "at": "2027-01-10T09:10:00+00:00",
    }


class TestN2AdoptRefusesUnmergedFillEvidence(_IsolatedStateMixin, unittest.TestCase):
    """N2: --adopt-state 不得静默丢弃主状态中尚未并入 fills 的原始成交证据。"""

    def _seed(self, audit_log: list[dict], **overrides) -> str:
        payload = _valid_payload(
            status="partial",
            manual_review_required=True,
            audit_log=audit_log,
            **overrides,
        )
        text = json.dumps(payload, indent=2)
        self.state_path.write_text(text, encoding="utf-8")
        return text

    def test_unverified_evidence_blocks_adopt_until_corrected_fill_merged(self) -> None:
        bad = _fill(SHORT_PUT_2, "sell", 1.0, -0.01, "x9")
        before = self._seed([_evidence_entry([bad])])
        with self.assertRaises(StateReadError) as ctx:
            self._adopt({SHORT_PUT_1: -1.0})
        self.assertIn("x9", str(ctx.exception))
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), before, "拒绝采纳时不得改写主文件")
        self.assertTrue(LiveExecutionState.load().manual_review_required)

        # 人工按交易所记录把修正成交（同 order_id，均价 0.01）并入 fills 并同步 gross 后可采纳
        corrected = _fill(SHORT_PUT_2, "sell", 1.0, 0.01, "x9")
        payload = json.loads(before)
        payload["fills"].append(corrected)
        payload["gross_option_cashflow_btc"] = 0.03
        self.state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)
        adopted = LiveExecutionState.load()
        self.assertFalse(adopted.manual_review_required)
        self.assertEqual([f["order_id"] for f in adopted.fills], ["o1", "x9"])
        self.assertAlmostEqual(adopted.gross_option_cashflow_btc, 0.03)

        # 采纳之后的历史证据不再阻塞下一次采纳
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)

    def test_valuation_error_record_and_missing_order_id_need_explicit_resolution(self) -> None:
        no_id = {**_fill(SHORT_PUT_2, "buy", 1.0, None, ""), "order_id": ""}
        valuation_rec = {
            "kind": "emergency_reduce",
            "outcome": "executed",
            "valuation_error": "fills[0].average_price 必须为非负有限数值",
            "raw_fills": [no_id],
            "at": "2027-01-10T09:10:00+00:00",
        }
        self._seed([valuation_rec])
        with self.assertRaises(StateReadError):
            self._adopt({SHORT_PUT_1: -1.0})
        # 空 note 的核销记录无效
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        payload["audit_log"].append({"kind": "unverified_fill_evidence_resolved", "note": "  "})
        self.state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        with self.assertRaises(StateReadError):
            self._adopt({SHORT_PUT_1: -1.0})
        # 明确核销（带说明）后才可采纳
        payload["audit_log"][-1]["note"] = "交易所核实该单零成交"
        self.state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)
        self.assertFalse(LiveExecutionState.load().manual_review_required)

    def test_unresolved_fill_evidence_scope(self) -> None:
        bad = _fill(SHORT_PUT_2, "sell", 1.0, -0.01, "x9")
        # 最近一次采纳之前的证据不再计入；之后的证据计入；畸形证据 fail-closed
        log = [
            _evidence_entry([bad]),
            {"kind": "adopt_manual_review_cleared"},
            {"kind": "auto_converge"},
        ]
        self.assertEqual(unresolved_fill_evidence(log, []), [])
        self.assertEqual(len(unresolved_fill_evidence([*log, _evidence_entry([bad])], [])), 1)
        self.assertEqual(len(unresolved_fill_evidence([_evidence_entry("corrupt")], [])), 1)  # type: ignore[arg-type]
        self.assertEqual(len(unresolved_fill_evidence([_evidence_entry([1])], [])), 1)  # type: ignore[list-item]
        self.assertTrue(unresolved_fill_evidence([_evidence_entry([bad])], [{"order_id": "x9"}]))
        # 核销记录只覆盖其之前的证据
        later = [_evidence_entry([bad]), {"kind": "unverified_fill_evidence_resolved", "note": "ok"}, _evidence_entry([bad])]
        self.assertEqual(len(unresolved_fill_evidence(later, [])), 1)

    def test_incomplete_journal_repair_blocks_adopt_even_without_valuation_error(self):
        a = _fill(SHORT_PUT_1, "buy", 1.0, 0.04, "a")
        b = _fill(SHORT_PUT_2, "buy", 1.0, 0.01, "b")
        append_emergency_event({
            "kind": "emergency_reduce", "version": 1, "decision_date": D2, "at": "2027-01-11T09:00:00Z",
            "audit": _EMERGENCY_AUDIT, "manual_review_required": True, "fills": [a], "raw_fills": [b],
            "option_cashflow_btc": -0.04,
        }, state_path=self.state_path)
        before = self.journal_path.read_bytes()
        with self.assertRaisesRegex(StateReadError, "raw_fills"):
            self._adopt({})
        with self.assertRaisesRegex(StateReadError, "raw_fills"):
            acknowledge_emergency_events(state_path=self.state_path)
        self.assertFalse(self.state_path.exists())
        self.assertEqual(self.journal_path.read_bytes(), before)
        repaired = json.loads(before)
        repaired["fills"].extend(repaired.pop("raw_fills"))
        repaired["option_cashflow_btc"] = -0.05
        self.journal_path.write_text(json.dumps(repaired) + "\n")
        self.assertEqual(self._adopt({}), 0)
        self.assertEqual(LiveExecutionState.load().fills, [a, b])
        self.assertAlmostEqual(LiveExecutionState.load().gross_option_cashflow_btc, -0.05)
        self.assertFalse(unacknowledged_emergency_events(self.state_path))

    def test_ack_refuses_events_appended_during_adoption(self):
        event = {
            "kind": "emergency_reduce", "version": 1, "decision_date": D2, "at": "2027-01-11T09:00:00Z",
            "audit": _EMERGENCY_AUDIT, "manual_review_required": True, "fills": [], "option_cashflow_btc": 0.0,
        }
        append_emergency_event(event, state_path=self.state_path)
        save = LiveExecutionState.save

        def save_then_append(state):
            save(state)
            append_emergency_event({
                **event, "fills": [_fill(SHORT_PUT_1, "buy", 1.0, 0.04, "late")], "option_cashflow_btc": -0.04,
            }, state_path=self.state_path)

        with patch.object(LiveExecutionState, "save", save_then_append), self.assertRaises(StateReadError):
            self._adopt({})
        self.assertEqual(len(unacknowledged_emergency_events(self.state_path)), 2)
        self.assertEqual(self._run_real_strategy_probe(actual={}), (1, []))
        self.assertEqual(self._adopt({}), 0)
        self.assertAlmostEqual(LiveExecutionState.load().gross_option_cashflow_btc, -0.04)

    def test_conflicts_and_legacy_null_need_individual_resolution(self):
        raw = _fill(SHORT_PUT_2, "sell", 1.0, None, "x9")
        for oid, symbol, amount in (
            ("None", SHORT_PUT_2, 1), ("null", SHORT_PUT_2, 1), ("x9", "BTC-PERPETUAL", 1),
            ("x9", SHORT_PUT_2, 0), ("x9", SHORT_PUT_2, 2),
        ):
            with self.subTest(oid=oid, symbol=symbol, amount=amount):
                other = _fill(symbol, "sell", amount, 0.01, oid)
                gross = 0 if symbol.endswith("PERPETUAL") else amount * 0.01
                before = self._seed([_evidence_entry([{**raw, "order_id": oid}])], fills=[other],
                                    gross_option_cashflow_btc=gross)
                with self.assertRaises(StateReadError):
                    self._adopt({SHORT_PUT_1: -1.0})
                self.assertEqual(self.state_path.read_text(), before)

        raw_pair = _evidence_entry([raw, {**raw, "order_id": None}])
        note = {"kind": "unverified_fill_evidence_resolved", "note": "核实无成交"}
        log = [raw_pair, note]
        self.assertEqual(len(unresolved_fill_evidence(log, [])), 2)
        log.append({**note, "audit_index": 0, "fill_index": 1})
        self.assertEqual(len(unresolved_fill_evidence(log, [])), 1)
        log.append({**note, "audit_index": 0, "fill_index": 0})
        self._seed(log)
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)

    def test_two_label_sweeps_with_null_ids_do_not_resolve_missing_price(self):
        class _SweepRest(_SimMmRest):
            def private_get(self, method, params):
                if method == "private/buy":
                    self.positions = []
                    self.order_history_by_instrument = [{
                        "order_id": None, "label": params["label"], "filled_amount": params["amount"],
                        "order_state": "filled", "creation_timestamp": time.time_ns() // 1_000_000,
                        **({"average_price": 0.03} if params["instrument_name"] == SHORT_PUT_1 else {}),
                    }]
                    raise TransientError("response lost")
                return super().private_get(method, params)

        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        for symbol, expected_rc in ((SHORT_PUT_1, 0), (SHORT_PUT_2, 1)):
            rest = _SweepRest(positions=[{"instrument_name": symbol, "size": -0.3}])
            reb = OptionsRebalancer(cfg, rest=rest)
            perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
            perp.spec = SPEC
            rc = _execute_live_target(
                cfg, rebalancer=reb, perp=perp, option_target={}, target={}, actual={symbol: -0.3},
                perp_plan=None, decision_date=D2, phase="hold_usd", regime="normal", option_plan=reb.plan_rebalance({}),
            )
            self.assertEqual(rc, expected_rc)
        state = LiveExecutionState.load()
        self.assertEqual(state.status, "partial")
        self.assertTrue(state.manual_review_required)
        self.assertEqual([(f["instrument"], f["order_id"]) for f in state.fills], [(SHORT_PUT_1, "")])
        raw, = state.audit_log[-1]["raw_fills"]
        self.assertEqual((raw["instrument"], raw["order_id"], raw["average_price"]), (SHORT_PUT_2, "", None))
        with self.assertRaisesRegex(StateReadError, "缺失"):
            self._adopt({})
        self.assertEqual(self._run_real_strategy_probe(actual={}), (1, []))

    def test_conflicting_id_requires_index_even_for_single_evidence(self):
        raw = _fill(SHORT_PUT_2, "buy", 1.0, None, "o1")
        note = {"kind": "unverified_fill_evidence_resolved", "note": "交易所确认此回包异常，无新成交"}
        log = [_evidence_entry([raw]), note]
        self._seed(log)
        with self.assertRaisesRegex(StateReadError, r"audit_log\[0\].raw_fills\[0\]"):
            self._adopt({SHORT_PUT_1: -1.0})
        self._seed([*log, {**note, "audit_index": 0, "fill_index": 0}])
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)

    def test_integer_id_matches_once_and_gross_is_rebuilt_within_tolerance(self):
        raw = {**_fill(SHORT_PUT_1, "sell", 1, None), "order_id": 100}
        fixed = {**raw, "average_price": 0.02}
        self.assertTrue(unresolved_fill_evidence([_evidence_entry([raw, raw])], [fixed]))
        self._seed([_evidence_entry([raw])], fills=[fixed], gross_option_cashflow_btc=0.0200000001)
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}), 0)
        state = LiveExecutionState.load()
        self.assertEqual(state.fills[0]["order_id"], "100")
        self.assertEqual(state.gross_option_cashflow_btc, 0.02)

    def test_gross_must_match_repaired_fills_before_adopt(self):
        bad = _fill(SHORT_PUT_2, "sell", 1.0, -0.01, "x9")
        before = self._seed([_evidence_entry([bad])], fills=[*_valid_payload()["fills"], {**bad, "average_price": 0.01}])
        with self.assertRaisesRegex(StateReadError, "gross_option_cashflow_btc.*差额"):
            self._adopt({SHORT_PUT_1: -1.0})
        self.assertEqual(self.state_path.read_text(), before)
        self.assertTrue(LiveExecutionState.load().manual_review_required)

    def test_integer_perp_id_and_null_price(self):
        class _NullPerpRest(_SimMmRest):
            def private_get(self, method, params):
                if method == "private/sell":
                    self._perp_size_usd = -10.0
                    return {"order": {"order_id": 100, "order_state": "filled", "direction": "sell",
                                      "filled_amount": 10.0, "average_price": None, "price": 99500}}
                return super().private_get(method, params)

        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _NullPerpRest()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        rc = _execute_live_target(
            cfg, rebalancer=reb, perp=perp, option_target={}, target={PERP_COL: -1.0}, actual={},
            perp_plan=perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0),
            decision_date=D2, phase="hold_usd", regime="normal", option_plan=reb.plan_rebalance({}),
        )
        self.assertEqual(rc, 1)
        state = LiveExecutionState.load()
        self.assertTrue(state.manual_review_required)
        self.assertIsNone(state.audit_log[-1]["raw_fills"][0]["average_price"])
        with self.assertRaises(StateReadError):
            self._adopt({PERP_COL: -1})
        state.fills = [_fill("BTC-PERPETUAL", "sell", 10.0, 100000.0, "100")]
        state.save()
        self.assertEqual(self._adopt({PERP_COL: -1}), 0)
        self.assertFalse(LiveExecutionState.load().manual_review_required)

    def test_r3_journal_fix_then_adopt_resolves_main_audit_evidence(self) -> None:
        # R3 估值失败（无本地状态）：主文件 audit_log 与独立日志都带 raw_fills
        persist_emergency_fills(
            [_fill(SHORT_PUT_1, "buy", 1.0, -0.01, "em-r3")],
            decision_date=D1,
            audit=dict(_EMERGENCY_AUDIT),
        )
        with self.assertRaises(StateReadError):
            self._adopt({})
        # 运维按 R3/C4 手册修复独立日志：raw_fills → fills（修正价 0.01），删 valuation_error，补现金流
        lines = self.journal_path.read_text(encoding="utf-8").splitlines()
        ev = json.loads(lines[0])
        ev["fills"] = [_fill(SHORT_PUT_1, "buy", 1.0, 0.01, "em-r3")]
        ev.pop("raw_fills")
        ev.pop("valuation_error")
        ev["option_cashflow_btc"] = -0.01
        self.journal_path.write_text(json.dumps(ev) + "\n", encoding="utf-8")
        self.assertEqual(self._adopt({}), 0)
        adopted = LiveExecutionState.load()
        self.assertFalse(adopted.manual_review_required)
        self.assertEqual([f["order_id"] for f in adopted.fills], ["em-r3"])
        self.assertAlmostEqual(adopted.gross_option_cashflow_btc, -0.01)
        self.assertEqual(unacknowledged_emergency_events(self.state_path), [])


class _StaticRest:
    def __init__(self, payload: dict | list):
        self.payload = payload

    def private_get(self, method, params):
        return self.payload


class TestC3NullAveragePricePreserved(unittest.TestCase):
    """C3: 部分成交 / 终态撤单 / label 清扫不再把 null 均价归零（与 deribit/executor 同口径）。"""

    def test_null_average_price_with_fill_is_kept_as_none(self) -> None:
        partial = _capture_partial_fill(
            _StaticRest({"order_state": "cancelled", "filled_amount": 0.3, "average_price": None}), "o-c3",
        )
        self.assertIsNone(partial["average_price"])
        term = _terminal_failure("o-c3", "cancelled", {"filled_amount": 0.3, "average_price": None})
        self.assertIsNone(term.partial_fill["average_price"])
        swept = fills_by_label(
            _StaticRest([
                {"label": "L", "creation_timestamp": 10, "order_id": "o-c3", "order_state": "filled",
                 "filled_amount": 0.3, "average_price": None},
            ]),
            instrument="BTC-270129-90000-P",
            label="L",
            since_ms=0,
        )
        self.assertIsNone(swept[0]["average_price"])

    def test_label_sweep_null_and_integer_ids(self):
        rows = [{"label": "L", "filled_amount": 0.3, "order_id": oid, "creation_timestamp": 1} for oid in (100, None)]
        swept = fills_by_label(_StaticRest(rows), instrument=SHORT_PUT_1, label="L", since_ms=0)
        self.assertEqual([o["order_id"] for o in swept], ["", "100"])
        self.assertTrue(all(o["average_price"] is None for o in swept))

    def test_missing_id_on_matching_open_order_cannot_confirm_cancellation(self):
        with self.assertRaises(OrderStateUnknown):
            reconcile_after_transient(_StaticRest([{"label": "L", "order_id": None}]), instrument=SHORT_PUT_1, label="L")

    def test_zero_fill_and_missing_price_are_distinct(self) -> None:
        zero = _capture_partial_fill(
            _StaticRest({"order_state": "cancelled", "filled_amount": 0.0, "average_price": None}), "o-z",
        )
        self.assertEqual(zero["average_price"], 0.0)
        missing = _capture_partial_fill(_StaticRest({"order_state": "cancelled", "filled_amount": 0.3}), "o-m")
        self.assertIsNone(missing["average_price"])
        priced = _capture_partial_fill(
            _StaticRest({"order_state": "cancelled", "filled_amount": 0.3, "average_price": 0.025}), "o-p",
        )
        self.assertEqual(priced["average_price"], 0.025)


if __name__ == "__main__":
    unittest.main()
