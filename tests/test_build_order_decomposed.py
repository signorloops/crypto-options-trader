"""C 17 拆分测试：_build_order 的四个子函数各自独立验证。

- `_quantize_amount`：数量按步长向下取整的量化边界（容差、零值、消息携带）。
- `_select_tick`：按价格选 tick 分档（跨档边界、多档单调、缺字段回退）。
- `_round_price`：方向感知取整（buy 向上 / sell 向下 / 网格值不动 / 下限保护）。
- `_build_limit_price`：限价偏移方向（ask/bid-or-mid 基准）+ 自洽重选档收敛。

P0-2 的端到端锚点（plan_rebalance 全链路 + get_instrument 缺字段回退）由
BuildOrderOrchestrationTest 承接；原 tests/test_live_execution_amount_step.py
与本文件互为端到端/子函数镜像，已按审计结论收敛到此处。
回归语义另见 tests/test_audit_r14_d1_d2_d3.py（D2）。
"""

from __future__ import annotations

import unittest
from typing import ClassVar

from conftest import make_rebalancer
from conftest import on_grid as _on_grid

from deribit.executor import OptionsRebalancer


def _rebalancer(offset_pct: float = 0.02) -> OptionsRebalancer:
    """不走 __init__（无网络依赖），只喂 _build_limit_price 需要的属性。"""
    return make_rebalancer(None, limit_offset_pct=offset_pct)


class QuantizeAmountTest(unittest.TestCase):
    """_quantize_amount：数量量化边界。"""

    def test_fractional_rounds_down_with_message(self) -> None:
        # 保证金定仓浮点张数 0.37、步长 0.1 → 0.3，且必须携带量化说明
        amount, message = OptionsRebalancer._quantize_amount(
            _rebalancer(), 0.37, 0.1, symbol="BTC-260918-100000-P", label="开仓/加仓",
        )
        self.assertAlmostEqual(amount, 0.3)
        self.assertIsNotNone(message)
        self.assertIn("量化", message)

    def test_float_residue_preserved_by_tolerance(self) -> None:
        # 1.0−0.6=0.39999999999999997：1e-12 容差必须保住 0.4 不被 floor 成 0.3
        amount, message = OptionsRebalancer._quantize_amount(
            _rebalancer(), 0.39999999999999997, 0.1, symbol="X", label="减仓",
        )
        self.assertAlmostEqual(amount, 0.4)
        self.assertIsNone(message)

    def test_exact_multiple_no_message(self) -> None:
        amount, message = OptionsRebalancer._quantize_amount(
            _rebalancer(), 1.0, 0.5, symbol="X", label="开仓/加仓",
        )
        self.assertAlmostEqual(amount, 1.0)
        self.assertIsNone(message)

    def test_zero_or_negative_amount_quantizes_to_zero(self) -> None:
        # 0.07 按步长 0.1 floor 到 0（无负数；负输入也压平到 0）
        amount, _ = OptionsRebalancer._quantize_amount(
            _rebalancer(), 0.07, 0.1, symbol="X", label="开仓/加仓",
        )
        self.assertEqual(amount, 0.0)
        negative, _ = OptionsRebalancer._quantize_amount(
            _rebalancer(), -0.3, 0.1, symbol="X", label="开仓/加仓",
        )
        self.assertEqual(negative, 0.0)

    def test_non_positive_step_is_passthrough(self) -> None:
        # 步长缺失/非法（<=0）视为无网格：原值返回、不产消息
        amount, message = OptionsRebalancer._quantize_amount(
            _rebalancer(), 0.37, 0.0, symbol="X", label="开仓/加仓",
        )
        self.assertAlmostEqual(amount, 0.37)
        self.assertIsNone(message)

    def test_amount_step_field_wins_over_min_trade_amount_semantics(self) -> None:
        # 逐合约 amount_step=0.5：1.3 → 1.0（步长来自 amount_step 而非 min_trade_amount）
        amount, message = OptionsRebalancer._quantize_amount(
            _rebalancer(), 1.3, 0.5, symbol="X", label="开仓/加仓",
        )
        self.assertAlmostEqual(amount, 1.0)
        self.assertIsNotNone(message)


class SelectTickTest(unittest.TestCase):
    """_select_tick：tick 跨档选择。"""

    BASE: ClassVar[dict] = {
        "tick_size": 0.0001,
        "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}],
    }

    def test_below_threshold_keeps_base_tick(self) -> None:
        self.assertAlmostEqual(OptionsRebalancer._select_tick(self.BASE, 0.0049), 0.0001)

    def test_at_threshold_is_inclusive(self) -> None:
        # above_price 语义为 >=：恰好落在边界即用粗档
        self.assertAlmostEqual(OptionsRebalancer._select_tick(self.BASE, 0.005), 0.0005)

    def test_above_threshold_uses_step_tick(self) -> None:
        self.assertAlmostEqual(OptionsRebalancer._select_tick(self.BASE, 0.005049), 0.0005)

    def test_multiple_steps_monotone_by_price(self) -> None:
        # 多档单调：价格越高 tick 越粗，逐档验证边界两侧
        info = {
            "tick_size": 0.0001,
            "tick_size_steps": [
                {"above_price": 0.005, "tick_size": 0.0005},
                {"above_price": 0.02, "tick_size": 0.001},
            ],
        }
        self.assertAlmostEqual(OptionsRebalancer._select_tick(info, 0.004), 0.0001)
        self.assertAlmostEqual(OptionsRebalancer._select_tick(info, 0.019), 0.0005)
        self.assertAlmostEqual(OptionsRebalancer._select_tick(info, 0.02), 0.001)
        self.assertAlmostEqual(OptionsRebalancer._select_tick(info, 0.05), 0.001)

    def test_missing_fields_fall_back_to_default(self) -> None:
        # info 为空 / steps 为空 / above_price 缺失：回退 tick_size（再缺省 0.0005）
        self.assertAlmostEqual(OptionsRebalancer._select_tick({}, 0.05), 0.0005)
        self.assertAlmostEqual(
            OptionsRebalancer._select_tick({"tick_size": 0.0005}, 10.0), 0.0005,
        )
        self.assertAlmostEqual(
            OptionsRebalancer._select_tick(
                {"tick_size": 0.0005, "tick_size_steps": [{"tick_size": 0.001}]}, 0.05,
            ),
            0.0005,  # above_price 缺失 → float("inf") 门槛，永不触发
        )


class RoundPriceTest(unittest.TestCase):
    """_round_price：方向感知取整。"""

    def test_buy_rounds_up_across_tick(self) -> None:
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0123, 0.0005, "buy"), 0.0125)

    def test_sell_rounds_down_across_tick(self) -> None:
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0123, 0.0005, "sell"), 0.0120)

    def test_on_grid_price_is_unchanged(self) -> None:
        # 已在网格上：浮点容差防抖，buy 不得再抬一档、sell 不得再压一档
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0120, 0.0005, "buy"), 0.0120)
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0120, 0.0005, "sell"), 0.0120)

    def test_buy_ceiling_directionality_perp_consistent(self) -> None:
        # 与 PerpExecutor._round_price_to_tick 行为一致（大 tick 场景）
        self.assertAlmostEqual(OptionsRebalancer._round_price(101101.3, 0.5, "buy"), 101101.5)
        self.assertAlmostEqual(OptionsRebalancer._round_price(101101.3, 0.5, "sell"), 101101.0)

    def test_below_one_tick_floors_to_tick(self) -> None:
        # max(rounded*tick, tick) 下限保护：非正/极小价抬到一档，Deribit 拒单保护
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0001, 0.0005, "buy"), 0.0005)
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0001, 0.0005, "sell"), 0.0005)
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0, 0.0005, "sell"), 0.0005)

    def test_non_positive_tick_is_passthrough(self) -> None:
        self.assertAlmostEqual(OptionsRebalancer._round_price(0.0123, 0.0, "buy"), 0.0123)

    def test_output_stays_on_grid(self) -> None:
        # 方向语义之外的硬不变量：输出必须落在 tick 网格上
        for action in ("buy", "sell"):
            price = OptionsRebalancer._round_price(0.00777, 0.0005, action)
            self.assertTrue(_on_grid(price, 0.0005), f"{action}: {price} 非 grid")


class BuildLimitPriceTest(unittest.TestCase):
    """_build_limit_price：偏移方向 + 自洽重选档。"""

    def setUp(self) -> None:
        self.info = {
            "tick_size": 0.0001,
            "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}],
        }

    def test_buy_offset_raises_from_ask(self) -> None:
        # buy：以 ask 为基准上浮 offset，取整后 ≥ 原始偏移价
        limit = _rebalancer()._build_limit_price(
            action="buy", mid=0.004, bid=0.003, ask=0.0049, info={"tick_size": 0.0001},
        )
        self.assertGreaterEqual(limit + 1e-12, 0.0049 * 1.02)
        self.assertTrue(_on_grid(limit, 0.0001))

    def test_buy_prefers_ask_over_mid(self) -> None:
        # 有 ask 时不得用 mid：宽价差腿用 mid 会挂簿内、15s 超时取消
        limit = _rebalancer()._build_limit_price(
            action="buy", mid=0.002, bid=0.001, ask=0.0049, info={"tick_size": 0.0001},
        )
        self.assertGreaterEqual(limit + 1e-12, 0.0049 * 1.02)

    def test_buy_falls_back_to_mid_without_ask(self) -> None:
        # ask 缺失（None/0）回退 mid
        limit = _rebalancer()._build_limit_price(
            action="buy", mid=0.004, bid=0.003, ask=None, info={"tick_size": 0.0001},
        )
        self.assertGreaterEqual(limit + 1e-12, 0.004 * 1.02)
        limit_zero_ask = _rebalancer()._build_limit_price(
            action="buy", mid=0.004, bid=0.003, ask=0.0, info={"tick_size": 0.0001},
        )
        self.assertGreaterEqual(limit_zero_ask + 1e-12, 0.004 * 1.02)

    def test_sell_offset_lowers_from_bid(self) -> None:
        # sell：以 bid 为基准下压 offset，取整后 ≤ 原始偏移价
        limit = _rebalancer()._build_limit_price(
            action="sell", mid=0.006, bid=0.0049, ask=0.007, info={"tick_size": 0.0001},
        )
        self.assertLessEqual(limit - 1e-12, 0.0049 * 0.98)
        self.assertTrue(_on_grid(limit, 0.0001))

    def test_sell_falls_back_to_mid_without_bid(self) -> None:
        limit = _rebalancer()._build_limit_price(
            action="sell", mid=0.006, bid=None, ask=0.007, info={"tick_size": 0.0001},
        )
        self.assertLessEqual(limit - 1e-12, 0.006 * 0.98)
        limit_zero_bid = _rebalancer()._build_limit_price(
            action="sell", mid=0.006, bid=0.0, ask=0.007, info={"tick_size": 0.0001},
        )
        self.assertLessEqual(limit_zero_bid - 1e-12, 0.006 * 0.98)

    def test_buy_crossing_tier_reselects_and_stays_on_coarse_grid(self) -> None:
        """D2 回归（子函数粒度）：mid 档 0.0001、偏移后限价跨入 >=0.005 的粗档 0.0005，
        最终限价必须是 0.0005 的整数倍——否则 Deribit 10043(price_wrong_tick) 拒单。"""
        limit = _rebalancer()._build_limit_price(
            action="buy", mid=0.0049, bid=0.00490, ask=0.00495, info=self.info,
        )
        self.assertGreaterEqual(limit, 0.005)  # 偏移后确实落入粗档
        self.assertTrue(_on_grid(limit, 0.0005), f"buy 限价 {limit} 跨入粗档却非 grid")

    def test_sell_crossing_tier_down_reselects_fine_grid(self) -> None:
        # 对称方向：sell 从粗档下压回落细档，限价回到 0.0001 grid
        limit = _rebalancer()._build_limit_price(
            action="sell", mid=0.00515, bid=0.00515, ask=0.006, info=self.info,
        )
        raw = 0.00515 * 0.98  # ≈ 0.005047，跨入粗档
        self.assertGreaterEqual(raw, 0.005)
        self.assertTrue(_on_grid(limit, 0.0005), f"sell 限价 {limit} 非 grid")

    def test_no_cross_keeps_initial_tick(self) -> None:
        # 未跨档：一次重选即收敛（tick_next == tick），限价 = 常规单次取整
        r = _rebalancer()
        limit = r._build_limit_price(
            action="buy", mid=0.002, bid=0.00195, ask=0.00205, info=self.info,
        )
        self.assertTrue(_on_grid(limit, 0.0001))
        self.assertGreaterEqual(limit, 0.00205)

    def test_stable_when_price_far_above_all_tiers(self) -> None:
        # 高价区（远超全部档界）：自洽循环不换档，纯 offset+取整
        r = _rebalancer()
        limit = r._build_limit_price(
            action="buy", mid=0.05, bid=0.049, ask=0.051, info=self.info,
        )
        self.assertGreaterEqual(limit + 1e-12, 0.051 * 1.02)
        self.assertTrue(_on_grid(limit, 0.0005))

    def test_offset_zero_still_aligned(self) -> None:
        # offset=0（配置极端）：无偏移也不破坏 grid 对齐
        limit = _rebalancer(offset_pct=0.0)._build_limit_price(
            action="buy", mid=0.0049, bid=0.00490, ask=0.00495, info=self.info,
        )
        self.assertGreaterEqual(limit, 0.00495 - 1e-12)
        self.assertTrue(_on_grid(limit, OptionsRebalancer._select_tick(self.info, limit)))


class BuildOrderOrchestrationTest(unittest.TestCase):
    """_build_order 薄编排回归：拆分后组合语义不变（D2 / P0-2 端到端锚点）。"""

    def _order(
        self,
        order_delta: float,
        *,
        amount_step: float,
        min_amount: float = 0.1,
        info: dict | None = None,
        order_type: str = "limit",
        min_order_value: float = 0.0,
        bid: float | None = 0.00490,
        ask: float | None = 0.00495,
    ):
        r = make_rebalancer(None, order_type=order_type, min_order_value=min_order_value)
        return r._build_order(
            symbol="BTC-260918-120000-C",
            current=0.0,
            target=order_delta,
            order_delta=order_delta,
            label="开仓/加仓",
            is_close=False,
            mid=0.00490,
            bid=bid,
            ask=ask,
            min_amount=min_amount,
            amount_step=amount_step,
            info=info if info is not None else {"tick_size": 0.0001},
            threshold=0.0,
        )

    def test_quantized_amount_flows_into_plan_and_message(self) -> None:
        order, message = self._order(0.37, amount_step=0.1)
        self.assertIsNotNone(order)
        self.assertAlmostEqual(order.amount, 0.3)
        self.assertIsNotNone(message)
        self.assertEqual(order.action, "buy")
        self.assertIsNotNone(order.limit_price)

    def test_below_min_after_quantization_skips(self) -> None:
        order, message = self._order(0.07, amount_step=0.1)
        self.assertIsNone(order)
        self.assertIn("最小", message)

    def test_below_notional_threshold_skips(self) -> None:
        # 1 张 × mid 0.0049 = 0.0049 < 0.006：名义门槛拦截
        order, message = self._order(1.0, amount_step=0.1, min_order_value=0.006)
        self.assertIsNone(order)
        self.assertIn("min_order_value", message)

    def test_market_order_has_no_limit_price(self) -> None:
        order, _ = self._order(1.0, amount_step=0.1, order_type="market")
        self.assertIsNotNone(order)
        self.assertIsNone(order.limit_price)

    def test_sell_action_and_tier_crossing_end_to_end(self) -> None:
        # bid 0.00515 下压 2% = 0.005047 仍 ≥0.005：落粗档，限价须在 0.0005 grid
        info = {
            "tick_size": 0.0001,
            "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}],
        }
        order, _ = self._order(
            -1.0, amount_step=0.1, info=info, bid=0.00515, ask=0.006,
        )
        self.assertEqual(order.action, "sell")
        self.assertGreaterEqual(order.limit_price, 0.005)
        self.assertTrue(_on_grid(order.limit_price, 0.0005))


class AmountStepEndToEndTest(unittest.TestCase):
    """P0-2 端到端锚点：plan_rebalance 全链路的数量量化（含消息登记）。

    原 tests/test_live_execution_amount_step.py 与本文件的子函数用例互为镜像，
    量化边界（浮点残差 / amount_step 覆盖 / 低于最小量跳过）已由 QuantizeAmountTest
    按子函数粒度锁定，此处只保留端到端视角独有的接线断言。
    """

    def _rebalancer(self, instrument_info: dict):
        from conftest import FakeDeribitRest

        return make_rebalancer(
            FakeDeribitRest(instrument=instrument_info), dry_run=True, rebalance_threshold=0.0,
        )

    def test_quantization_flows_through_full_plan(self) -> None:
        # 保证金定仓浮点张数 0.37：Deribit 步长 0.1，必须下 0.3 而非被拒
        result = self._rebalancer({"min_trade_amount": 0.1, "tick_size": 0.0005}).plan_rebalance(
            {"BTC-260101-100000-P": -0.37},
        )
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 0.3)
        self.assertAlmostEqual(result.orders[0].amount % 0.1, 0.0, places=9)
        self.assertTrue(any("量化" in m for m in result.messages))

    def test_missing_instrument_info_defaults_to_01_step(self) -> None:
        # get_instrument 缺字段/dry_run 失败回退：默认 0.1 步长仍量化
        result = self._rebalancer({}).plan_rebalance({"BTC-260101-100000-P": -0.25})
        self.assertEqual(len(result.orders), 1)
        self.assertAlmostEqual(result.orders[0].amount, 0.2)


if __name__ == "__main__":
    unittest.main()
