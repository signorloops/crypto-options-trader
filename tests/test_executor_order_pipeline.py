"""_execute_orders 拆分后的订单流水线单测（D28 重构）。

分别覆盖三个子函数：
- _execute_single_order：下单 + 确认成交（正常成交 / Phase B 部分成交 / 参数序列化）
- _handle_order_exception：TransientError / OrderNotConfirmed / RuntimeError 三路径
- _record_fill：confirmed_orders / confirmed_order_ids 记录
以及 _execute_orders 薄编排的 Phase B 屏障（阻止后续 C/D 腿）。
"""

from __future__ import annotations

import unittest

from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer, OrderOutcome, OrderPlan, RebalanceResult
from deribit.rest import TransientError
from execution.orders import OrderNotConfirmed

HEDGE = "BTC-25SEP26-60000-P"
SHORT = "BTC-24JUL26-90000-P"


def _rebalancer(rest) -> OptionsRebalancer:
    # label 前缀 "test"：下方用例 pin 的 label "test-abc" 依赖它
    return make_rebalancer(rest, order_label_prefix="test")


def _order(**overrides) -> OrderPlan:
    params = {
        "instrument": HEDGE,
        "action": "buy",
        "amount": 1.0,
        "order_type": "limit",
        "limit_price": 0.051,
        "reason": "开新仓",
        "reduce_only": False,
        "label": "test-abc",
        "phase": "B",
    }
    params.update(overrides)
    return OrderPlan(**params)


def _plan(orders: list[OrderPlan] | None = None) -> RebalanceResult:
    return RebalanceResult(
        currency="BTC",
        equity_btc=1.0,
        target_positions={},
        current_positions={},
        orders=orders or [],
    )


# 默认按最小可用账户响应；private 下单抛 RuntimeError 兜底（共享桩，见 conftest）
_BaseRest = FakeDeribitRest


class _FilledRest(_BaseRest):
    """private/buy|sell 直接返回 filled；记录调用参数。"""

    def __init__(self, filled_amount: float = 1.0) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.filled_amount = filled_amount

    def private_get(self, method, params):
        self.calls.append((method, params))
        if method in ("private/buy", "private/sell"):
            return {"order": {
                "order_id": "o-1",
                "order_state": "filled",
                "filled_amount": self.filled_amount,
                "average_price": 0.052,
            }}
        return super().private_get(method, params)


class ExecutionGuardTest(unittest.TestCase):
    def test_perp_open_order_blocks_before_any_leg_or_hook(self) -> None:
        rest = _FilledRest()
        rest.open_orders_by_instrument = [{"order_id": "perp-open"}]
        plan = _plan([_order(phase="A", reduce_only=True)])
        _rebalancer(rest).execute_rebalance({}, plan=plan, phase_hooks={"B": lambda: self.fail("hook ran")})
        self.assertFalse(plan.executed)
        self.assertFalse(any(m == "private/buy" for m, _ in rest.calls))
        self.assertTrue(any("perp-open" in m for m in plan.messages))

    def test_malformed_reply_sweeps_and_aborts_even_after_full_fill(self) -> None:
        for response in ({}, {"order": ["bad"]}, {"order": {"order_id": "x", "order_state": "filled", "filled_amount": ["bad"]}}):
            class BadReply(_BaseRest):
                def private_get(self, method, params, reply=response):
                    if method == "private/buy":
                        return reply
                    return super().private_get(method, params)

            rest = BadReply(order_history_by_instrument=[{
                "label": "test-abc", "order_id": "x", "creation_timestamp": 10**14, "filled_amount": 1, "average_price": 0.01,
            }])
            plan = _plan()
            result = _rebalancer(rest)._run_single_leg(plan, _order(phase="A", reduce_only=True))
            self.assertIs(result, OrderOutcome.ABORTED)
            self.assertEqual(plan.confirmed_order_ids, ["x"])

    def test_mark_guard_blocks_opening_and_preserves_buyback(self) -> None:
        class WideRest(_BaseRest):
            def public_get(self, method, params):
                if method == "public/ticker" and params["instrument_name"] == HEDGE:
                    return {"best_bid_price": 0.001, "best_ask_price": 0.1, "mark_price": 0.05}
                return super().public_get(method, params)

        rest = WideRest()
        r = _rebalancer(rest)
        plan = r.plan_rebalance({HEDGE: 1, SHORT: -1})
        self.assertFalse(plan.orders)
        self.assertEqual(plan.blocked_dependents, [SHORT])
        self.assertFalse(r.plan_rebalance({HEDGE: -1}).orders)
        rest.positions = [{"instrument_name": HEDGE, "size": -1}]
        with self.assertLogs("deribit.planner", level="WARNING"):
            plan = r.plan_rebalance({})
        self.assertEqual([o.phase for o in plan.orders], ["A"])

    def test_phase_c_sale_requires_valid_mark_within_tail_band(self) -> None:
        rest = _BaseRest(positions=[{"instrument_name": HEDGE, "size": 1}])
        r = make_rebalancer(rest, wheel_spread=0.05, tail_spread=0.20)
        for mark in (0.05, None):
            with self.subTest(mark=mark):
                rest.book = {"best_bid_price": 0.001, "best_ask_price": 0.051, "mark_price": mark}
                plan = r.plan_rebalance({})
                self.assertEqual(plan.orders, [])
                self.assertTrue(any(f"跳过 {HEDGE} C 限价" in msg and "mark" in msg for msg in plan.messages))

        rest.book = {"best_bid_price": 0.045, "best_ask_price": 0.051, "mark_price": 0.05}
        self.assertEqual([(o.phase, o.reduce_only) for o in r.plan_rebalance({}).orders], [("C", True)])

    def test_missing_mark_does_not_bypass_guard(self) -> None:
        r = _rebalancer(_BaseRest(book={"best_bid_price": 0.049, "best_ask_price": 0.051}))
        self.assertFalse(r.plan_rebalance({HEDGE: 1}).orders)


class ExecuteSingleOrderTest(unittest.TestCase):
    def test_full_fill_returns_filled(self) -> None:
        rest = _FilledRest(filled_amount=1.0)
        outcome, fill = _rebalancer(rest)._execute_single_order(_order())

        self.assertIs(outcome, OrderOutcome.FILLED)
        self.assertEqual(fill["order_id"], "o-1")

    def test_partial_phase_b_returns_partial_hedge(self) -> None:
        """mandatory hedge 部分成交 → 视为未确认（首版策略：阻止全部 dependent shorts）。"""
        rest = _FilledRest(filled_amount=0.4)
        outcome, fill = _rebalancer(rest)._execute_single_order(_order(amount=1.0))

        self.assertIs(outcome, OrderOutcome.PARTIAL_HEDGE)
        self.assertEqual(fill["filled_amount"], 0.4)

    def test_partial_non_b_leg_returns_filled(self) -> None:
        """屏障只看 mandatory hedge：Phase C/D 腿部分成交仍按 FILLED 计（真实成交已落地）。"""
        rest = _FilledRest(filled_amount=0.4)
        outcome, _ = _rebalancer(rest)._execute_single_order(
            _order(phase="D", action="sell", reduce_only=False),
        )

        self.assertIs(outcome, OrderOutcome.FILLED)

    def test_params_are_serialized(self) -> None:
        """数量 8 位、限价 6 位序列化，消除浮点残渣导致的网格校验拒单（P0-2）。"""
        rest = _FilledRest()
        _rebalancer(rest)._execute_single_order(
            _order(amount=1.0000000000001, limit_price=0.0512345678),
        )

        method, params = rest.calls[0]
        self.assertEqual(method, "private/buy")
        self.assertEqual(params["amount"], round(1.0000000000001, 8))
        self.assertEqual(params["price"], round(0.0512345678, 6))
        self.assertEqual(params["label"], "test-abc")
        self.assertFalse(params["reduce_only"])


class HandleOrderExceptionTest(unittest.TestCase):
    def test_transient_error_reconciles_and_skips(self) -> None:
        """提交侧瞬时错误 → 按 label 对账取消可能落地的挂单，再跳过该腿。"""
        cancelled: list[str] = []

        class TransientRest(_BaseRest):
            def private_get(self, method, params):
                if method == "private/buy":
                    raise TransientError("read timeout")
                if method == "private/get_open_orders_by_instrument":
                    return [{"label": "test-abc", "order_id": "stray-1"}]
                if method == "private/cancel":
                    cancelled.append(str(params["order_id"]))
                    return {"order_id": params["order_id"]}
                return super().private_get(method, params)

        plan = _plan()
        outcome = _rebalancer(TransientRest())._handle_order_exception(
            plan, _order(), TransientError("read timeout"),
        )

        self.assertIs(outcome, OrderOutcome.SKIPPED)
        self.assertEqual(cancelled, ["stray-1"])
        self.assertTrue(any("瞬时错误" in msg for msg in plan.messages))
        self.assertTrue(any("已取消可能落地的挂单" in msg for msg in plan.messages))

    def test_transient_error_phase_b_appends_barrier_message(self) -> None:
        class TransientRest(_BaseRest):
            def private_get(self, method, params):
                if method == "private/buy":
                    raise TransientError("rate limited")
                return super().private_get(method, params)

        plan = _plan()
        _rebalancer(TransientRest())._handle_order_exception(
            plan, _order(phase="B"), TransientError("rate limited"),
        )

        self.assertTrue(any("mandatory hedge 失败" in msg for msg in plan.messages))

    def test_not_confirmed_zero_fill_skips_without_record(self) -> None:
        plan = _plan()
        outcome = _rebalancer(_BaseRest())._handle_order_exception(
            plan, _order(), OrderNotConfirmed("订单 o1 在 0s 内未成交"),
        )

        self.assertIs(outcome, OrderOutcome.SKIPPED)
        self.assertEqual(plan.confirmed_orders, [])
        self.assertEqual(plan.confirmed_order_ids, [])
        self.assertTrue(any("未成交/已取消" in msg for msg in plan.messages))

    def test_not_confirmed_partial_fill_is_recorded(self) -> None:
        """超时取消前已部分成交：真实成交已落地，必须记录否则权利金/entry_mark 丢失（审计 D4）。"""
        partial = {
            "order_id": "o1",
            "order_state": "cancelled",
            "filled_amount": 0.6,
            "average_price": 0.052,
        }
        plan = _plan()
        outcome = _rebalancer(_BaseRest())._handle_order_exception(
            plan, _order(amount=1.0), OrderNotConfirmed("超时", partial_fill=partial),
        )

        self.assertIs(outcome, OrderOutcome.SKIPPED)
        self.assertEqual(plan.confirmed_order_ids, ["o1"])
        self.assertEqual(len(plan.confirmed_orders), 1)
        record = plan.confirmed_orders[0]
        self.assertEqual(record["order_id"], "o1")
        self.assertEqual(record["order_state"], "cancelled")
        self.assertEqual(record["filled_amount"], 0.6)
        self.assertTrue(record["partial_cancelled"])
        self.assertTrue(any("部分成交后取消" in msg for msg in plan.messages))

    def test_runtime_error_reduce_only_fails_without_abort(self) -> None:
        """减仓腿硬失败 → FAILED（不中止，账户不能停在更高风险状态，审计 P1-6）。"""
        outcome = _rebalancer(_BaseRest())._handle_order_exception(
            _plan(), _order(action="buy", reduce_only=True, phase="A"), RuntimeError("boom"),
        )

        self.assertIs(outcome, OrderOutcome.FAILED)

    def test_runtime_error_open_leg_aborts(self) -> None:
        """开新仓腿硬失败 → ABORTED（后续新仓可能建立在错误前提上，审计 P1-6）。"""
        plan = _plan()
        outcome = _rebalancer(_BaseRest())._handle_order_exception(
            plan, _order(reduce_only=False), RuntimeError("boom"),
        )

        self.assertIs(outcome, OrderOutcome.ABORTED)
        self.assertTrue(any("下单失败" in msg for msg in plan.messages))


class RecordFillTest(unittest.TestCase):
    def test_records_ids_and_order(self) -> None:
        plan = _plan()
        fill = {"order_id": "f-1", "order_state": "filled",
                "filled_amount": 1.0, "average_price": 0.052}

        _rebalancer(_BaseRest())._record_fill(plan, order=_order(), fill=fill)

        self.assertEqual(plan.confirmed_order_ids, ["f-1"])
        self.assertEqual(len(plan.confirmed_orders), 1)
        record = plan.confirmed_orders[0]
        self.assertEqual(record["instrument"], HEDGE)
        self.assertEqual(record["action"], "buy")
        self.assertEqual(record["requested_amount"], 1.0)
        self.assertEqual(record["order_id"], "f-1")
        self.assertEqual(record["order_state"], "filled")
        self.assertEqual(record["filled_amount"], 1.0)
        self.assertEqual(record["average_price"], 0.052)
        self.assertFalse(record["reduce_only"])

    def test_state_override_and_markers(self) -> None:
        plan = _plan()
        fill = {"order_id": "f-2", "order_state": "filled",
                "filled_amount": 0.4, "average_price": 0.052}

        _rebalancer(_BaseRest())._record_fill(
            plan, order=_order(), fill=fill,
            order_state="cancelled", partial_hedge=True,
        )

        record = plan.confirmed_orders[0]
        self.assertEqual(record["order_state"], "cancelled")
        self.assertTrue(record["partial_hedge"])

    def test_missing_filled_amount_fails_closed_to_zero(self) -> None:
        """filled_amount 缺失 → 记 0，不得默认成请求全量（否则 Phase B 屏障失效）。"""
        plan = _plan()
        _rebalancer(_BaseRest())._record_fill(
            plan, order=_order(amount=1.0), fill={"order_id": "f-3"},
        )

        self.assertEqual(plan.confirmed_orders[0]["filled_amount"], 0.0)


class ExecuteOrdersPhaseBBarrierTest(unittest.TestCase):
    def test_hedge_transient_error_blocks_subsequent_legs(self) -> None:
        """Phase B 瞬时错误 → 后续 C/D 腿被阻止（不下单）且计为 failures。"""
        attempted: list[str] = []

        class BarrierRest(_BaseRest):
            def private_get(self, method, params):
                if method == "private/buy":
                    raise TransientError("rate limited")
                if method == "private/sell":
                    attempted.append(params["instrument_name"])
                    return {"order": {"order_id": "s-1", "order_state": "filled"}}
                return super().private_get(method, params)

        plan = _plan([
            _order(phase="B"),
            _order(instrument=SHORT, action="sell", reduce_only=True, phase="C"),
            _order(instrument=SHORT, action="sell", reduce_only=False, phase="D"),
        ])
        successes, failures = _rebalancer(BarrierRest())._execute_orders(plan)

        self.assertEqual(attempted, [])
        self.assertEqual((successes, failures), (0, 3))
        self.assertEqual(plan.blocked_dependents, [SHORT])
        self.assertTrue(any("阻止 C 腿" in msg for msg in plan.messages))
        self.assertTrue(any("阻止 D 腿" in msg for msg in plan.messages))

    def test_partial_hedge_blocks_dependents_and_records_partial(self) -> None:
        """Phase B 部分成交 → 记录 partial_hedge 条目并阻止后续短腿。"""
        attempted: list[str] = []

        class PartialRest(_BaseRest):
            def private_get(self, method, params):
                self.calls = getattr(self, "calls", [])
                if method == "private/buy":
                    return {"order": {
                        "order_id": "h-1", "order_state": "filled",
                        "filled_amount": 0.4, "average_price": 0.05,
                    }}
                if method == "private/sell":
                    attempted.append(params["instrument_name"])
                    return {"order": {"order_id": "s-1", "order_state": "filled"}}
                return super().private_get(method, params)

        plan = _plan([
            _order(amount=1.0, phase="B"),
            _order(instrument=SHORT, action="sell", reduce_only=True, phase="C"),
        ])
        successes, failures = _rebalancer(PartialRest())._execute_orders(plan)

        self.assertEqual(attempted, [])
        self.assertEqual((successes, failures), (0, 2))
        self.assertEqual(plan.confirmed_order_ids, ["h-1"])
        self.assertEqual(len(plan.confirmed_orders), 1)
        self.assertTrue(plan.confirmed_orders[0]["partial_hedge"])
        self.assertEqual(plan.confirmed_orders[0]["filled_amount"], 0.4)
        self.assertEqual(plan.blocked_dependents, [SHORT])

    def test_filled_legs_count_successes_and_run_in_order(self) -> None:
        class TwoLegRest(_BaseRest):
            def __init__(self) -> None:
                self.submitted: list[str] = []

            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    self.submitted.append(f"{method}:{params['instrument_name']}")
                    return {"order": {
                        "order_id": f"{len(self.submitted)}",
                        "order_state": "filled",
                        "filled_amount": params["amount"],
                        "average_price": 0.05,
                    }}
                return super().private_get(method, params)

        rest = TwoLegRest()
        plan = _plan([
            _order(phase="B"),
            _order(instrument=SHORT, action="sell", reduce_only=True, phase="C"),
        ])
        successes, failures = _rebalancer(rest)._execute_orders(plan)

        self.assertEqual((successes, failures), (2, 0))
        self.assertEqual(rest.submitted, [
            f"private/buy:{HEDGE}", f"private/sell:{SHORT}",
        ])
        self.assertEqual(plan.confirmed_order_ids, ["1", "2"])
        self.assertTrue(any("已成交" in msg for msg in plan.messages))

    def test_open_leg_hard_failure_aborts_remaining(self) -> None:
        """非 B 开新仓腿硬失败 → 中止：后续腿不下单也不计 failures（原 break 语义）。"""
        attempted: list[str] = []

        class AbortRest(_BaseRest):
            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    attempted.append(params["instrument_name"])
                    if len(attempted) == 1:
                        raise RuntimeError("insufficient funds")
                    return {"order": {"order_id": "x", "order_state": "filled"}}
                return super().private_get(method, params)

        tail = "BTC-25SEP26-70000-C"
        plan = _plan([
            _order(instrument=tail, action="buy", reduce_only=False, phase="B"),
            _order(instrument=SHORT, action="sell", reduce_only=True, phase="C"),
        ])
        successes, failures = _rebalancer(AbortRest())._execute_orders(plan)

        self.assertEqual(attempted, [tail])
        self.assertEqual((successes, failures), (0, 1))
        self.assertEqual(plan.blocked_dependents, [])


class _ScriptedRest(_BaseRest):
    """按合约脚本化下单结果：fail 集合内的合约抛 TransientError，partial 内的只成交 40%。"""

    def __init__(self, *, fail=(), partial=()) -> None:
        self.fail = set(fail)
        self.partial = set(partial)
        self.events: list[str] = []

    def private_get(self, method, params):
        if method in ("private/buy", "private/sell"):
            sym = params["instrument_name"]
            self.events.append(f"{method.split('/')[1]}:{sym}")
            if sym in self.fail:
                raise TransientError("timeout")
            amount = params["amount"] * (0.4 if sym in self.partial else 1.0)
            return {"order": {
                "order_id": f"o-{len(self.events)}", "order_state": "filled",
                "filled_amount": amount, "average_price": 0.05,
            }}
        if method == "private/get_open_orders_by_instrument":
            return []
        return super().private_get(method, params)


OLD_SHORT = "BTC-10JUL26-90000-P"
NEW_SHORT = "BTC-17JUL26-88000-P"
OLD_TAIL = "BTC-25SEP26-60000-P"
NEW_TAIL = "BTC-25DEC26-55000-P"


def _abcd_plan() -> RebalanceResult:
    return _plan([
        _order(instrument=OLD_SHORT, action="buy", reduce_only=True, phase="A"),
        _order(instrument=NEW_TAIL, action="buy", reduce_only=False, phase="B"),
        _order(instrument=OLD_TAIL, action="sell", reduce_only=True, phase="C"),
        _order(instrument=NEW_SHORT, action="sell", reduce_only=False, phase="D"),
    ])


class RiskReducingBarrierTest(unittest.TestCase):
    """specs/tla RebalanceOrdering F1/F3：A/B/hook 任一未确认 → 阻止 C/D 与后续 hook。"""

    def _run(self, rest, plan, hooks=None):
        return _rebalancer(rest)._execute_orders(plan, phase_hooks=hooks)

    def test_buyback_failure_blocks_new_short_and_hedge_sale(self) -> None:
        """F1 / TP_RESELL：买回旧短腿失败时，不得再卖新短腿或旧保护（双倍短腿 / 裸奔）。"""
        rest = _ScriptedRest(fail={OLD_SHORT})
        plan = _abcd_plan()
        successes, failures = self._run(rest, plan)

        self.assertEqual(rest.events, [f"buy:{OLD_SHORT}", f"buy:{NEW_TAIL}"],
                         "A 失败后 B（只降风险）继续，C/D 必须阻止")
        self.assertEqual((successes, failures), (1, 3))
        self.assertEqual(plan.blocked_dependents, [OLD_TAIL, NEW_SHORT])

    def test_buyback_partial_fill_blocks_dependents_and_is_recorded(self) -> None:
        rest = _ScriptedRest(partial={OLD_SHORT})
        plan = _abcd_plan()
        self._run(rest, plan)

        self.assertNotIn(f"sell:{NEW_SHORT}", rest.events)
        self.assertNotIn(f"sell:{OLD_TAIL}", rest.events)
        self.assertTrue(plan.confirmed_orders[0]["partial_buyback"])
        self.assertAlmostEqual(plan.confirmed_orders[0]["filled_amount"], 0.4)

    def test_partial_buyback_outcome(self) -> None:
        rest = _FilledRest(filled_amount=0.4)
        outcome, _ = _rebalancer(rest)._execute_single_order(
            _order(instrument=OLD_SHORT, phase="A", reduce_only=True),
        )
        self.assertIs(outcome, OrderOutcome.PARTIAL_BUYBACK)

    def test_hooks_run_between_phases(self) -> None:
        """F3：A → hook B（Perp 减仓）→ B → hook C（Perp 加仓）→ C → D。"""
        rest = _ScriptedRest()

        def hook(name):
            def run():
                rest.events.append(f"hook:{name}")
                return True
            return run

        plan = _abcd_plan()
        successes, failures = self._run(rest, plan, {"C": hook("C"), "B": hook("B")})

        self.assertEqual(rest.events, [
            f"buy:{OLD_SHORT}", "hook:B", f"buy:{NEW_TAIL}", "hook:C",
            f"sell:{OLD_TAIL}", f"sell:{NEW_SHORT}",
        ])
        self.assertEqual((successes, failures), (4, 0))

    def test_failed_perp_increase_blocks_new_shorts(self) -> None:
        """F3 / TAKEOVER_CC：Perp 加仓失败 → 不得卖出备兑 Call（否则裸空 Call）。"""
        rest = _ScriptedRest()
        plan = _abcd_plan()
        successes, failures = self._run(rest, plan, {"C": lambda: False})

        self.assertEqual(rest.events, [f"buy:{OLD_SHORT}", f"buy:{NEW_TAIL}"])
        self.assertEqual((successes, failures), (2, 3))

    def test_buyback_failure_blocks_perp_hooks(self) -> None:
        """备兑 Call 未买回时不得先平 Perp（TLC 在第一版修复里找到的反例）。"""
        rest = _ScriptedRest(fail={OLD_SHORT})
        ran: list[str] = []
        plan = _abcd_plan()
        _s, failures = self._run(rest, plan, {
            "B": lambda: ran.append("B") or True,
            "C": lambda: ran.append("C") or True,
        })

        self.assertEqual(ran, [])
        self.assertEqual(failures, 1 + 2 + 2)  # A + 两个 hook + C/D

    def test_raising_hook_counts_as_failure(self) -> None:
        def boom():
            raise ValueError("perp down")

        rest = _ScriptedRest()
        plan = _abcd_plan()
        _s, failures = self._run(rest, plan, {"B": boom})

        self.assertNotIn(f"sell:{NEW_SHORT}", rest.events)
        self.assertIn(f"buy:{NEW_TAIL}", rest.events)
        self.assertEqual(failures, 3)

    def test_hooks_run_after_options_when_no_later_phase(self) -> None:
        rest = _ScriptedRest()
        plan = _plan([_order(instrument=OLD_SHORT, action="buy", reduce_only=True, phase="A")])
        self._run(rest, plan, {"C": lambda: rest.events.append("hook:C") or True})
        self.assertEqual(rest.events, [f"buy:{OLD_SHORT}", "hook:C"])

    def test_planning_unexecutable_leg_blocks_hooks(self) -> None:
        plan = _plan([_order(instrument=NEW_SHORT, action="sell", phase="D")])
        plan.unexecutable_instruments = [NEW_TAIL]
        ran: list[str] = []
        rest = _ScriptedRest()
        self._run(rest, plan, {"C": lambda: ran.append("C") or True})
        self.assertEqual(ran, [])
        self.assertEqual(rest.events, [])

    def test_execute_rebalance_runs_hooks_without_option_orders(self) -> None:
        ran: list[str] = []
        result = _rebalancer(_ScriptedRest()).execute_rebalance(
            {}, plan=_plan([]), phase_hooks={"C": lambda: ran.append("C") or True},
        )
        self.assertEqual(ran, ["C"])
        self.assertTrue(result.executed)

        result = _rebalancer(_ScriptedRest()).execute_rebalance(
            {}, plan=_plan([]), phase_hooks={"C": lambda: False},
        )
        self.assertFalse(result.executed)
        self.assertNotIn("无需调仓", result.messages)
        self.assertTrue(any("Perp 阶段未完成" in m for m in result.messages))


class OrderStateUnknownTest(unittest.TestCase):
    """specs/tla OrderLifecycle F5/F6：状态未知必须如实上报（中止），成交按 label 清扫入账。"""

    def test_reconcile_lookup_failure_is_unknown_not_empty(self) -> None:
        """F6：查挂单失败 ≠ 无挂单——旧实现返回 []，腿判 SKIPPED，挂单成孤儿。"""
        from execution.orders import OrderStateUnknown, reconcile_after_transient

        class Rest:
            def private_get(self, method, params):
                raise TransientError("502")

        with self.assertRaises(OrderStateUnknown):
            reconcile_after_transient(Rest(), instrument=SHORT, label="L1")

    def test_reconcile_cancel_failure_with_live_order_is_unknown(self) -> None:
        from execution.orders import OrderStateUnknown, reconcile_after_transient

        class Rest:
            def private_get(self, method, params):
                if method == "private/get_open_orders_by_instrument":
                    return [{"order_id": "x1", "label": "L1"}]
                if method == "private/get_order_state":
                    return {"order_id": "x1", "order_state": "open"}
                raise TransientError(method)

        with self.assertRaises(OrderStateUnknown):
            reconcile_after_transient(Rest(), instrument=SHORT, label="L1")

    def test_reconcile_cancel_race_with_filled_order_is_resolved(self) -> None:
        from execution.orders import reconcile_after_transient

        class Rest:
            def private_get(self, method, params):
                if method == "private/get_open_orders_by_instrument":
                    return [{"order_id": "x1", "label": "L1"}]
                if method == "private/get_order_state":
                    return {"order_id": "x1", "order_state": "filled", "filled_amount": 1.0}
                raise RuntimeError("not_open_order")

        self.assertEqual(reconcile_after_transient(Rest(), instrument=SHORT, label="L1"), ["x1"])

    def test_capture_failure_after_cancel_is_unknown(self) -> None:
        """F5：撤单成功但成交量查询失败——旧实现 partial_fill=None 按零成交跳过。"""
        from execution.orders import OrderStateUnknown, wait_for_order_fill

        class Rest:
            def private_get(self, method, params):
                if method == "private/cancel":
                    return {}
                raise TransientError(method)

        with self.assertRaises(OrderStateUnknown):
            wait_for_order_fill(
                Rest(), {"order": {"order_id": "o1", "order_state": "open"}},
                timeout_seconds=0.0, poll_interval_seconds=0.0,
            )

    def test_cancel_and_recheck_failure_is_unknown(self) -> None:
        from execution.orders import OrderStateUnknown, wait_for_order_fill

        class Rest:
            def private_get(self, method, params):
                raise TransientError(method)

        with self.assertRaisesRegex(OrderStateUnknown, "自动取消失败"):
            wait_for_order_fill(
                Rest(), {"order": {"order_id": "o1", "order_state": "open"}},
                timeout_seconds=0.0, poll_interval_seconds=0.0,
            )

    def test_fills_by_label_filters_label_time_and_zero_fills(self) -> None:
        from execution.orders import fills_by_label

        class Rest:
            def private_get(self, method, params):
                return [
                    {"order_id": "a", "label": "L1", "creation_timestamp": 2_000,
                     "filled_amount": 0.5, "average_price": 0.05, "order_state": "cancelled"},
                    {"order_id": "old", "label": "L1", "creation_timestamp": 500,
                     "filled_amount": 1.0, "order_state": "filled"},
                    {"order_id": "b", "label": "L2", "creation_timestamp": 2_000,
                     "filled_amount": 1.0, "order_state": "filled"},
                    {"order_id": "c", "label": "L1", "creation_timestamp": 2_000,
                     "filled_amount": 0.0, "order_state": "cancelled"},
                ]

        fills = fills_by_label(Rest(), instrument=SHORT, label="L1", since_ms=1_000)
        self.assertEqual([f["order_id"] for f in fills], ["a"])
        self.assertEqual(fills[0]["filled_amount"], 0.5)

    def _submit_timeout_rest(self, history, *, lookup_fails=False):
        class Rest(_BaseRest):
            order_history_by_instrument = history

            def __init__(self) -> None:
                self.submitted: list[str] = []

            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    self.submitted.append(params["instrument_name"])
                    if params["instrument_name"] == SHORT:
                        raise TransientError("read timeout")
                    return {"order": {"order_id": "ok", "order_state": "filled",
                                      "filled_amount": params["amount"], "average_price": 0.05}}
                if method == "private/get_open_orders_by_instrument" and lookup_fails:
                    raise TransientError("502")
                return super().private_get(method, params)

        return Rest()

    def _now_ms(self) -> int:
        import time
        return int(time.time() * 1000)

    def test_submit_timeout_but_filled_is_recorded_as_filled(self) -> None:
        """F5：可成交限价提交瞬间成交、响应丢失——旧实现 SKIPPED 且不记成交。"""
        rest = self._submit_timeout_rest([{
            "order_id": "lost-1", "label": "test-abc", "creation_timestamp": self._now_ms(),
            "filled_amount": 1.0, "average_price": 0.06, "order_state": "filled",
        }])
        plan = _plan([_order(instrument=SHORT, action="buy", reduce_only=True, phase="A")])
        successes, failures = _rebalancer(rest)._execute_orders(plan)

        self.assertEqual((successes, failures), (1, 0))
        self.assertEqual(plan.confirmed_order_ids, ["lost-1"])
        self.assertTrue(plan.confirmed_orders[0]["swept_after_transient"])

    def test_submit_timeout_partial_fill_is_recorded_and_trips_barrier(self) -> None:
        rest = self._submit_timeout_rest([{
            "order_id": "lost-1", "label": "test-abc", "creation_timestamp": self._now_ms(),
            "filled_amount": 0.4, "average_price": 0.06, "order_state": "cancelled",
        }])
        plan = _plan([
            _order(instrument=SHORT, action="buy", reduce_only=True, phase="A"),
            _order(instrument=NEW_SHORT, action="sell", reduce_only=False, phase="D",
                   label="test-d"),
        ])
        _successes, failures = _rebalancer(rest)._execute_orders(plan)

        self.assertEqual(plan.confirmed_orders[0]["filled_amount"], 0.4)
        self.assertNotIn(NEW_SHORT, rest.submitted)
        self.assertEqual(failures, 2)

    def test_sweep_ignores_fill_already_recorded_for_same_label(self) -> None:
        """同量反转 -1 → +1：A 买回与 B 买入同 label。B 提交超时且未落地时，
        清扫不得把 A 的成交算成 B 的——否则 B 判 FILLED、屏障不拉下，A 也被记两次。"""
        now = self._now_ms()

        class Rest(_BaseRest):
            def __init__(self) -> None:
                self.order_history_by_instrument = [{
                    "order_id": "a-1", "label": "test-abc", "creation_timestamp": now,
                    "filled_amount": 1.0, "average_price": 0.05, "order_state": "filled",
                }]
                self.submitted: list[tuple[str, str]] = []

            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    self.submitted.append((params["instrument_name"], params["label"]))
                    if len(self.submitted) == 1:
                        return {"order": {"order_id": "a-1", "order_state": "filled",
                                          "filled_amount": 1.0, "average_price": 0.05}}
                    if len(self.submitted) == 2:
                        raise TransientError("read timeout")
                    return {"order": {"order_id": "x", "order_state": "filled",
                                      "filled_amount": params["amount"], "average_price": 0.05}}
                return super().private_get(method, params)

        rest = Rest()
        plan = _plan([
            _order(instrument=SHORT, action="buy", reduce_only=True, phase="A"),
            _order(instrument=SHORT, action="buy", reduce_only=False, phase="B"),
            _order(instrument=NEW_SHORT, action="sell", reduce_only=False, phase="D",
                   label="test-d"),
        ])
        _successes, failures = _rebalancer(rest)._execute_orders(plan)

        self.assertEqual(plan.confirmed_order_ids, ["a-1"])
        self.assertNotIn(NEW_SHORT, [inst for inst, _label in rest.submitted])
        self.assertGreaterEqual(failures, 1)

    def test_truncated_history_aborts_round_instead_of_skipping_buyback(self) -> None:
        history = [{"label": "manual", "creation_timestamp": self._now_ms()} for _ in range(20)]
        rest = self._submit_timeout_rest(history)
        plan = _plan([
            _order(instrument=SHORT, action="buy", reduce_only=True, phase="A"),
            _order(instrument=HEDGE, phase="B", label="test-b"),
        ])
        self.assertEqual(_rebalancer(rest)._execute_orders(plan), (0, 1))
        self.assertEqual(rest.submitted, [SHORT])
        self.assertEqual(plan.confirmed_orders, [])
        self.assertTrue(any("订单状态未知" in m and "截断" in m for m in plan.messages))

    def test_unknown_state_aborts_round_even_for_reduce_only_leg(self) -> None:
        """F6：查挂单失败 → ABORTED（旧实现 SKIPPED 后继续，后续腿与孤儿单并存）。"""
        rest = self._submit_timeout_rest([], lookup_fails=True)
        plan = _plan([
            _order(instrument=SHORT, action="buy", reduce_only=True, phase="A"),
            _order(instrument=HEDGE, action="buy", reduce_only=False, phase="B",
                   label="test-b"),
        ])
        successes, failures = _rebalancer(rest)._execute_orders(plan)

        self.assertEqual(rest.submitted, [SHORT])
        self.assertEqual((successes, failures), (0, 1))
        self.assertTrue(any("订单状态未知" in m for m in plan.messages))


if __name__ == "__main__":
    unittest.main()
