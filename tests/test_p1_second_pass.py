"""P1 二次回归：对抗复审发现的问题修复。

鉴权错误码分类已合并至 tests/test_p1_execution_path.py 的
AuthClassificationTest（码表取并集），本文件只保留 P1-6 执行路径回归。
"""

from __future__ import annotations

import unittest

from deribit.rest import ApiError


class P1FixRegressionTest(unittest.TestCase):
    def test_p1_6_reduce_legs_continue_on_api_error(self) -> None:
        """P1-6 修正：减仓腿失败不再连累其他减仓腿。"""
        from deribit.executor import OptionsRebalancer

        class FakeRest:
            def __init__(self):
                self.placed = []
                self._fail_first_buy = True

            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1, "balance": 1, "available_funds": 1,
                            "maintenance_margin": 0, "initial_margin": 0}
                if method == "private/get_positions":
                    return [
                        {"instrument_name": "BTC-260101-90000-P", "size": -0.5},
                        {"instrument_name": "BTC-260101-80000-P", "size": -0.3},
                    ]
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/buy":
                    self.placed.append((method, params["instrument_name"]))
                    if self._fail_first_buy:
                        self._fail_first_buy = False
                        raise ApiError("rejected")
                    return {"order": {"order_id": f"o-{len(self.placed)}", "order_state": "filled",
                                      "filled_amount": params["amount"], "average_price": 0.05}}
                if method == "private/get_user_trades_by_order":
                    return [{"fee": 0.0}]
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        r = OptionsRebalancer.__new__(OptionsRebalancer)
        r.rest = FakeRest()
        r.currency = "BTC"
        r.dry_run = False
        r.order_type = "limit"
        r.limit_offset_pct = 0.02
        r.min_order_value = 0.0
        r.rebalance_threshold = 0.0
        r.order_label_prefix = "cot"
        r.fill_timeout_seconds = 0.01
        r.fill_poll_interval_seconds = 0.001
        from models.fees import FeeSchedule
        r._fee_schedule = FeeSchedule.from_config(None)

        r.execute_rebalance({"BTC-260101-90000-P": 0.0, "BTC-260101-80000-P": 0.0})
        instruments_tried = {inst for _, inst in r.rest.placed}
        self.assertEqual(instruments_tried, {"BTC-260101-90000-P", "BTC-260101-80000-P"})


if __name__ == "__main__":
    unittest.main()
