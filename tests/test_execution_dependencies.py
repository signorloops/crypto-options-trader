"""P0-3（交接文档 §6）：执行依赖图 —— mandatory hedge 未确认不得开 dependent short。

Phase 3 验收：hedge TransientError / min_order_value 跳过 / 部分成交均阻止 short。
"""

from __future__ import annotations

import unittest

from deribit.executor import OptionsRebalancer
from deribit.rest import TransientError

TAIL = "BTC-25SEP26-60000-P"
SHORT = "BTC-24JUL26-90000-P"


def _rebalancer(rest, *, dry_run: bool = False, min_order_value: float = 0.0) -> OptionsRebalancer:
    rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
    rebalancer.rest = rest
    rebalancer.currency = "BTC"
    rebalancer.dry_run = dry_run
    rebalancer.order_type = "limit"
    rebalancer.limit_offset_pct = 0.02
    rebalancer.min_order_value = min_order_value
    rebalancer.rebalance_threshold = 0.1
    rebalancer.fills_timeout_seconds = 0.0
    rebalancer.fills_poll_interval_seconds = 0.0
    rebalancer.order_label_prefix = "test"
    return rebalancer


class _BaseRest:
    def private_get(self, method, params):
        if method == "private/get_account_summary":
            return {"equity": 1.0}
        if method == "private/get_positions":
            return []
        if method == "private/get_open_orders_by_currency":
            return []
        if method == "private/get_open_orders_by_instrument":
            return []
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return {"min_trade_amount": 0.1, "tick_size": 0.0005}
        return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}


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
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                if params.get("instrument_name") == TAIL:
                    # 便宜保护腿：1 张名义 0.000025 BTC < min_order_value 0.001
                    return {"best_bid_price": 0.00002, "best_ask_price": 0.00003, "mark_price": 0.000025}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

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


if __name__ == "__main__":
    unittest.main()
