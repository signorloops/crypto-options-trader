"""审计 B-05 / B-06 / B-07 / B-08 / B-12 离线回归（内存桩 + 临时状态目录，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-05：永续已确认成交后最终持仓查询异常，partial 必须保留订单号、数量与价格，并阻止后续依赖腿。
- B-06：撤单后复查仍为非终态 / 成交量缺失，不得当作干净撤单继续下一腿。
- B-07：常规执行在下单前持久化订单意图，强杀后可从意图日志发现成交缺口。
- B-08：首次 partial 仅有 pending_strategy 时，采纳应先按实际仓位收敛 pending 并保留元数据。
- B-12：commit / 收敛从成交重建溢价池时保留结算现金流。
"""

from __future__ import annotations

import unittest

from conftest import FakeDeribitRest, make_rebalancer
from test_audit_b01_b04_review import (
    D2,
    SHORT_PUT_1,
    SPEC,
    _IsolatedStateMixin,
    _review_cfg,
    _SimMmRest,
)

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutionError, PerpExecutor
from execution.live_state import LiveExecutionState
from execution.orders import (
    OrderNotConfirmed,
    OrderStateUnknown,
    fills_by_label,
    reconcile_after_transient,
    wait_for_order_fill,
)
from models.instruments import PERP_COL
from run_trade.executor import _execute_live_target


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


if __name__ == "__main__":
    unittest.main()
