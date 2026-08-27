"""P0-3 回归：实盘期权成交必须带手续费进权利金账本。"""

from __future__ import annotations

import unittest

from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer


class _FillRest(FakeDeribitRest):
    """下单即刻全量成交；get_user_trades_by_order 返回真实 fee。"""

    def __init__(self, trades_fee=None, trades_raise=False):
        super().__init__()
        self._fee = trades_fee
        self._raise = trades_raise
        self.fee_queries = []

    def private_get(self, method, params):
        if method == "private/sell":
            return {"order": {"order_id": "ord-1", "order_state": "filled",
                              "filled_amount": params["amount"], "average_price": 0.05}}
        if method == "private/get_order_state":
            return {"order_id": params.get("order_id"), "order_state": "filled",
                    "filled_amount": params.get("filled_amount", 1.0) or 1.0,
                    "average_price": 0.05}
        if method == "private/get_user_trades_by_order":
            self.fee_queries.append(params.get("order_id"))
            if self._raise:
                raise RuntimeError("boom")
            return [{"fee": self._fee, "order_id": params.get("order_id")}]
        return super().private_get(method, params)


def _rebalancer(rest) -> OptionsRebalancer:
    return make_rebalancer(
        rest, rebalance_threshold=0.0, fill_timeout_seconds=0.01, fill_poll_interval_seconds=0.001,
    )


class FillFeeRecordingTest(unittest.TestCase):
    def test_confirmed_order_carries_actual_fee(self) -> None:
        rest = _FillRest(trades_fee=0.0003)
        result = _rebalancer(rest).execute_rebalance({"BTC-260101-100000-P": -1.0})
        self.assertEqual(len(result.confirmed_orders), 1)
        rec = result.confirmed_orders[0]
        self.assertEqual(rest.fee_queries, ["ord-1"])
        self.assertAlmostEqual(rec["fee"], 0.0003)
        self.assertEqual(rec["fee_source"], "actual")

    def test_fee_query_failure_falls_back_to_schedule(self) -> None:
        # min(flat 0.0003, 0.125×0.05) × 1.0 = 0.0003
        rest = _FillRest(trades_raise=True)
        result = _rebalancer(rest).execute_rebalance({"BTC-260101-100000-P": -1.0})
        rec = result.confirmed_orders[0]
        self.assertAlmostEqual(rec["fee"], 0.0003)
        self.assertEqual(rec["fee_source"], "estimated")

    def test_missing_fee_fields_still_estimates(self) -> None:
        # order/trade 都没 fee → 估算兜底，绝不回落到 0（静默高估权利金）
        rest = _FillRest(trades_fee=None)
        result = _rebalancer(rest).execute_rebalance({"BTC-260101-100000-P": -1.0})
        rec = result.confirmed_orders[0]
        self.assertGreater(rec["fee"], 0.0)
        self.assertEqual(rec["fee_source"], "estimated")


if __name__ == "__main__":
    unittest.main()
