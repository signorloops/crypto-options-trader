"""P0-3（交接文档 §6）：执行依赖图 —— mandatory hedge 未确认不得开 dependent short。

Phase 3 验收：hedge TransientError / min_order_value 跳过 / 部分成交均阻止 short。
"""

from __future__ import annotations

import unittest

from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer
from deribit.rest import TransientError

TAIL = "BTC-25SEP26-60000-P"
SHORT = "BTC-24JUL26-90000-P"


def _rebalancer(rest, *, dry_run: bool = False, min_order_value: float = 0.0) -> OptionsRebalancer:
    return make_rebalancer(rest, dry_run=dry_run, min_order_value=min_order_value,
                           order_label_prefix="test")


# 最小可用账户 + 期权合约信息（共享桩，见 conftest）
_BaseRest = FakeDeribitRest


class ExecutionDependencyTest(unittest.TestCase):
    def test_failed_mandatory_hedge_blocks_dependent_short(self) -> None:
        attempted: list[str] = []

        class FakeRest(_BaseRest):
            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    attempted.append(method)
                    if method == "private/buy":
                        raise TransientError("rate limited")
                    return {"order": {
                        "order_id": "s-1",
                        "order_state": "filled",
                        "filled_amount": params["amount"],
                        "average_price": 0.05,
                    }}
                return super().private_get(method, params)

        result = _rebalancer(FakeRest()).execute_rebalance({TAIL: 1.0, SHORT: -1.0})

        self.assertFalse(result.executed)
        self.assertNotIn(
            "private/sell",
            attempted,
            "mandatory hedge 未确认成交时，dependent short 必须被阻止",
        )

    def test_min_value_skipped_hedge_blocks_dependent_short(self) -> None:
        class FakeRest(_BaseRest):
            def public_get(self, method, params):
                if params.get("instrument_name") == TAIL:
                    # 便宜保护腿：1 张名义 0.000025 BTC < min_order_value 0.001
                    return {"best_bid_price": 0.00002, "best_ask_price": 0.00003, "mark_price": 0.000025}
                return super().public_get(method, params)

        plan = _rebalancer(FakeRest(), dry_run=True, min_order_value=0.001).plan_rebalance(
            {TAIL: 1.0, SHORT: -1.0},
        )

        self.assertIn(
            TAIL,
            getattr(plan, "unexecutable_instruments", []),
            "低于最小下单额的保护腿必须登记为 unexecutable",
        )
        self.assertFalse(
            any(order.instrument == SHORT for order in plan.orders),
            "保护腿不可执行时，dependent short 不得出现在计划中",
        )

    def test_partial_hedge_fill_blocks_dependent_short(self) -> None:
        attempted: list[str] = []

        class FakeRest(_BaseRest):
            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    attempted.append(method)
                    if method == "private/buy":
                        # 请求 1.0 张，只成交 40%
                        return {"order": {
                            "order_id": "h-1",
                            "order_state": "filled",
                            "filled_amount": 0.4,
                            "average_price": 0.05,
                        }}
                    return {"order": {
                        "order_id": "s-1",
                        "order_state": "filled",
                        "filled_amount": params["amount"],
                        "average_price": 0.05,
                    }}
                if method == "private/get_positions":
                    return [{"instrument_name": TAIL, "size": 0.4}]
                return super().private_get(method, params)

        result = _rebalancer(FakeRest()).execute_rebalance({TAIL: 1.0, SHORT: -1.0})

        self.assertFalse(result.executed)
        self.assertNotIn(
            "private/sell",
            attempted,
            "保护只成交 40% 时，短腿最多按已确认保护数量执行（首版全部阻止）",
        )


OLD_TAIL = "BTC-26JUN26-65000-P"
OLD_SHORT = "BTC-10JUL26-90000-P"


class PlanningGateTest(unittest.TestCase):
    """specs/tla F1/F2：规划期降风险腿（A/B）被丢弃时，C 与 D 都要移出计划。"""

    def _plan(self, current, target, *, no_quote=(), min_order_value=0.0, cheap=()):
        class FakeRest(_BaseRest):
            def public_get(self, method, params):
                sym = params.get("instrument_name")
                if method == "public/ticker" and sym in no_quote:
                    return {}
                if method == "public/ticker" and sym in cheap:
                    return {"best_bid_price": 0.0001, "best_ask_price": 0.0002, "mark_price": 0.00015}
                return super().public_get(method, params)

        rest = FakeRest(positions=[{"instrument_name": k, "size": v} for k, v in current.items()])
        return _rebalancer(rest, dry_run=True, min_order_value=min_order_value).plan_rebalance(target)

    def test_hedge_roll_without_new_tail_keeps_old_tail(self) -> None:
        """HEDGE_ROLL：新保护无报价 → 旧保护（C）不得卖出，否则短 Put 裸奔。"""
        plan = self._plan(
            {OLD_TAIL: 1.0, SHORT: -1.0}, {TAIL: 1.0, SHORT: -1.0}, no_quote={TAIL},
        )
        self.assertIn(TAIL, plan.unexecutable_instruments)
        self.assertEqual([o.instrument for o in plan.orders], [])
        self.assertIn(OLD_TAIL, plan.blocked_dependents)

    def test_ticker_failure_keeps_other_buyback_and_blocks_both_sales(self) -> None:
        other_short = "BTC-10JUL26-85000-P"

        class TickerFailure(_BaseRest):
            def public_get(self, method, params):
                if method == "public/ticker" and params["instrument_name"] == OLD_SHORT:
                    raise RuntimeError("ticker unavailable")
                return super().public_get(method, params)

        rest = TickerFailure(positions=[
            {"instrument_name": OLD_SHORT, "size": -1},
            {"instrument_name": other_short, "size": -1},
            {"instrument_name": OLD_TAIL, "size": 1},
        ])
        plan = _rebalancer(rest).plan_rebalance({SHORT: -1})
        self.assertIn(f"买回短腿 不可执行: {OLD_SHORT}", plan.planning_errors)
        self.assertEqual(plan.unexecutable_instruments, [OLD_SHORT])
        self.assertEqual([(o.instrument, o.phase) for o in plan.orders], [(other_short, "A")])
        self.assertCountEqual(plan.blocked_dependents, [OLD_TAIL, SHORT])

    def test_dropped_buyback_blocks_new_short(self) -> None:
        """TP_RESELL：旧短腿买回无报价 → 新短腿（D）不得卖出。"""
        plan = self._plan({OLD_SHORT: -1.0}, {SHORT: -1.0}, no_quote={OLD_SHORT})
        self.assertIn(OLD_SHORT, plan.unexecutable_instruments)
        self.assertFalse(any(o.instrument == SHORT for o in plan.orders))
        self.assertTrue(any("买回短腿 不可执行" in m for m in plan.planning_errors))

    def test_cheap_buyback_is_exempt_from_min_order_value(self) -> None:
        """买回只降风险：名义低于 min_order_value 也照常下单，不触发屏障。"""
        plan = self._plan(
            {OLD_SHORT: -1.0}, {SHORT: -1.0}, min_order_value=0.001, cheap={OLD_SHORT},
        )
        self.assertEqual(plan.unexecutable_instruments, [])
        self.assertEqual(
            [(o.instrument, o.phase) for o in plan.orders],
            [(OLD_SHORT, "A"), (SHORT, "D")],
        )

    def test_cheap_hedge_still_subject_to_min_order_value(self) -> None:
        plan = self._plan({}, {TAIL: 1.0}, min_order_value=0.001, cheap={TAIL})
        self.assertIn(TAIL, plan.unexecutable_instruments)


if __name__ == "__main__":
    unittest.main()
