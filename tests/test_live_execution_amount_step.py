"""P0-2 回归：期权下单数量必须按合约数量步长量化。"""

from __future__ import annotations

import unittest

from deribit.executor import OptionsRebalancer


class _FakeRest:
    def __init__(self, instrument_info):
        self._info = instrument_info

    def private_get(self, method, params):
        if method == "private/get_account_summary":
            return {"equity": 1, "balance": 1, "available_funds": 1,
                    "maintenance_margin": 0, "initial_margin": 0}
        if method == "private/get_positions":
            return []
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return self._info
        return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}


def _rebalancer(rest) -> OptionsRebalancer:
    r = OptionsRebalancer.__new__(OptionsRebalancer)
    r.rest = rest
    r.currency = "BTC"
    r.dry_run = True
    r.order_type = "limit"
    r.limit_offset_pct = 0.02
    r.min_order_value = 0.0
    r.rebalance_threshold = 0.0
    r.order_label_prefix = "cot"
    return r


class AmountStepQuantizationTest(unittest.TestCase):
    def test_fractional_amount_rounded_down_to_step(self) -> None:
        # 保证金定仓常见浮点张数 0.37：Deribit 步长 0.1，必须下 0.3 而非被拒
        rest = _FakeRest({"min_trade_amount": 0.1, "tick_size": 0.0005})
        result = _rebalancer(rest).plan_rebalance({"BTC-260101-100000-P": -0.37})
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 0.3)
        self.assertAlmostEqual(result.orders[0].amount % 0.1, 0.0, places=9)
        self.assertTrue(any("量化" in m for m in result.messages))

    def test_float_residue_not_over_floored(self) -> None:
        # 1.0 - 0.6 = 0.39999999999999997：容差必须保住 0.4 不被 floor 成 0.3
        rest = _FakeRest({"min_trade_amount": 0.1, "tick_size": 0.0005})
        result = _rebalancer(rest).plan_rebalance({"BTC-260101-100000-P": -0.4})
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 0.4)

    def test_amount_step_field_overrides_min_trade_amount(self) -> None:
        rest = _FakeRest({"min_trade_amount": 0.1, "amount_step": 0.5, "tick_size": 0.0005})
        result = _rebalancer(rest).plan_rebalance({"BTC-260101-100000-P": -1.3})
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 1.0)

    def test_below_min_amount_after_quantization_skips_with_message(self) -> None:
        rest = _FakeRest({"min_trade_amount": 0.1, "tick_size": 0.0005})
        result = _rebalancer(rest).plan_rebalance({"BTC-260101-100000-P": -0.07})
        self.assertEqual(len(result.orders), 0)
        self.assertTrue(any("最小" in m for m in result.messages))

    def test_missing_instrument_info_defaults_to_01_step(self) -> None:
        # get_instrument 缺字段/dry_run 失败回退：默认 0.1 步长仍量化
        rest = _FakeRest({})
        result = _rebalancer(rest).plan_rebalance({"BTC-260101-100000-P": -0.25})
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 0.2)


if __name__ == "__main__":
    unittest.main()
