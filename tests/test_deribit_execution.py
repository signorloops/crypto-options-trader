from __future__ import annotations

import hashlib
import hmac
import unittest
from unittest.mock import patch

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import (
    portfolio_mm_btc,
    positions_to_deribit,
    simulate_portfolio_mm,
)
from deribit.rest import DeribitRest
from execution.orders import wait_for_order_fill
from models.instruments import PERP_COL
from models.perp import InversePerpSpec


class DeribitExecutionTest(unittest.TestCase):
    def test_options_rebalancer_fails_closed_when_account_query_fails(self) -> None:
        class FailingRest:
            def private_get(self, method, params):
                raise RuntimeError("boom")

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.dry_run = False
        rebalancer.rest = FailingRest()
        rebalancer.currency = "BTC"

        with self.assertRaisesRegex(RuntimeError, "boom"):
            rebalancer.execute_rebalance({"BTC-260101-100000-P": -1.0})

    def test_options_rebalancer_splits_reversal_close_before_open(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1, "balance": 1, "available_funds": 1, "maintenance_margin": 0, "initial_margin": 0}
                if method == "private/get_positions":
                    return [{"instrument_name": "BTC-260101-100000-P", "size": -2.0}]
                raise RuntimeError(method)

            def public_get(self, method, params):
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = True
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.0

        result = rebalancer.plan_rebalance({"BTC-260101-100000-P": 1.0})

        self.assertEqual(len(result.orders), 2)
        self.assertEqual(result.orders[0].action, "buy")
        self.assertEqual(result.orders[0].amount, 2.0)
        self.assertIn("平旧仓", result.orders[0].reason)
        self.assertEqual(result.orders[1].action, "buy")
        self.assertEqual(result.orders[1].amount, 1.0)
        self.assertIn("开新仓", result.orders[1].reason)

    def test_perp_executor_submits_limit_order_from_plan(self) -> None:
        class FakeRest:
            def __init__(self):
                self.calls = []

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {
                        "contract_size": 10,
                        "settlement_currency": "BTC",
                        "tick_size": 0.5,
                    }
                return {"best_bid_price": 99_900, "best_ask_price": 100_100, "mark_price": 100_000}

            def private_get(self, method, params):
                self.calls.append((method, params))
                if method == "private/get_open_orders_by_instrument":
                    return []
                if method == "private/get_position":
                    return {"size": 50}
                return {"order": {"order_id": "abc", "order_state": "filled"}}

        rest = FakeRest()
        executor = PerpExecutor(rest)
        plan = executor.plan_contracts(100_000, 5.0, current_contracts=0.0)

        result = executor.execute_plan(plan, dry_run=False, order_type="limit", limit_offset_pct=0.01)

        self.assertEqual(result["order"]["order_id"], "abc")
        buy_call = next(call for call in rest.calls if call[0] == "private/buy")
        self.assertEqual(buy_call[1]["instrument_name"], "BTC-PERPETUAL")
        self.assertEqual(buy_call[1]["contracts"], 5.0)
        self.assertNotIn("amount", buy_call[1])
        self.assertAlmostEqual(buy_call[1]["price"], 101101.0)
        self.assertAlmostEqual(result["confirmed_contracts"], 5.0)

    def test_portfolio_margin_fallback_imports_estimator(self) -> None:
        self.assertEqual(portfolio_mm_btc([], {}, spot=100_000), (0.0, "scenario_span"))

    def test_deribit_rest_signs_the_exact_get_uri(self) -> None:
        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"result": {"ok": True}}

        class FakeSession:
            def __init__(self):
                self.url = ""
                self.headers = {}

            def get(self, url, *, headers, timeout):
                self.url = url
                self.headers = headers
                return FakeResponse()

        rest = DeribitRest(api_key="client", api_secret="secret")
        session = FakeSession()
        rest._session = session
        uri = "/api/v2/private/get_account_summary?currency=BTC&extended=true"
        with (
            patch("deribit.rest.time.time", return_value=1),
            patch("deribit.rest.uuid.uuid4", return_value="nonce"),
        ):
            result = rest.private_get(
                "private/get_account_summary",
                {"extended": True, "currency": "BTC"},
            )

        expected = hmac.new(
            b"secret",
            f"1000\nnonce\nGET\n{uri}\n\n".encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(result, {"ok": True})
        self.assertTrue(session.url.endswith(uri))
        self.assertIn(f"sig={expected}", session.headers["Authorization"])

    def test_simulate_portfolio_uses_target_contract_and_projected_margin(self) -> None:
        class FakeRest:
            def __init__(self):
                self.params = None

            def private_get(self, method, params):
                self.params = params
                return {
                    "maintenance_margin": 0.03,
                    "projected_maintenance_margin": 0.12,
                }

        rest = FakeRest()
        spec = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
        positions = {PERP_COL: 1_000.0, "BTC-260731-90000-P": -1.0}

        converted = positions_to_deribit(positions, spec=spec)
        mm = simulate_portfolio_mm(rest, "BTC", positions, spec=spec)

        self.assertEqual(converted["BTC-PERPETUAL"], 10_000.0)
        # P1-12：maintenance_margin 是全组合当前 MM（含最近到期合约），
        # projected_maintenance_margin 剔除最近到期合约、会系统性低估日权组合。
        # 必须优先取全组合字段。
        self.assertEqual(mm, 0.03)
        self.assertEqual(rest.params["simulated_positions"], converted)
        # 必须显式 add_positions=False：否则 Deribit 把 simulated_positions 叠加到
        # 当前实际持仓上算 MM，导致实盘保证金系统性高估、误拦合法调仓。
        self.assertIs(rest.params["add_positions"], False)

    def test_options_rebalancer_does_not_treat_open_order_as_filled(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/sell":
                    return {"order": {"order_id": "open-1", "order_state": "open"}}
                if method == "private/cancel":
                    return {"order_id": "open-1"}
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.fill_timeout_seconds = 0.0
        rebalancer.fill_poll_interval_seconds = 0.0
        rebalancer.order_label_prefix = "test"

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertFalse(result.executed)
        self.assertTrue(any("未成交" in message for message in result.messages))

    def test_options_rebalancer_blocks_pending_order_even_when_target_matches(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return [{"order_id": "pending-1", "instrument_name": "BTC-260731-90000-P"}]
                raise RuntimeError(method)

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.rebalance_threshold = 0.1

        result = rebalancer.execute_rebalance({})

        self.assertFalse(result.executed)
        self.assertTrue(any("pending-1" in message for message in result.messages))

    def test_options_rebalancer_records_fill_and_reconciles_final_position(self) -> None:
        class FakeRest:
            def __init__(self):
                self.sold = False

            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return (
                        [{"instrument_name": "BTC-260731-90000-P", "size": -1.0}]
                        if self.sold else []
                    )
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/sell":
                    self.sold = True
                    return {"order": {
                        "order_id": "filled-1",
                        "order_state": "filled",
                        "filled_amount": 1.0,
                        "average_price": 0.049,
                    }}
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = False
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.fill_timeout_seconds = 0.0
        rebalancer.fill_poll_interval_seconds = 0.0
        rebalancer.order_label_prefix = "test"

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertTrue(result.executed)
        self.assertEqual(result.confirmed_positions, {"BTC-260731-90000-P": -1.0})
        self.assertEqual(result.confirmed_orders[0]["order_id"], "filled-1")
        self.assertEqual(result.confirmed_orders[0]["average_price"], 0.049)

    def test_options_rebalancer_orders_risk_reduction_and_hedges_first(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return [
                        {"instrument_name": "OLD-LONG", "size": 1.0},
                        {"instrument_name": "OLD-SHORT", "size": -1.0},
                    ]
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = True
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.1
        rebalancer.order_label_prefix = "test"

        result = rebalancer.plan_rebalance({"NEW-LONG": 1.0, "NEW-SHORT": -1.0})

        self.assertEqual(
            [(order.instrument, order.action) for order in result.orders],
            [
                ("OLD-SHORT", "buy"),
                ("NEW-LONG", "buy"),
                ("OLD-LONG", "sell"),
                ("NEW-SHORT", "sell"),
            ],
        )

    def test_perp_position_converts_usd_size_to_contracts_and_splits_reversal(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                return {"size": -50.0}

        executor = PerpExecutor(FakeRest())
        self.assertEqual(executor.get_position(), -5.0)

        plan = executor.plan_contracts(100_000, 5.0, current_contracts=-5.0)
        self.assertEqual(
            [(step["action"], step["amount"], step["reduce_only"]) for step in plan["steps"]],
            [("buy", 5.0, True), ("buy", 5.0, False)],
        )

    def test_perp_round_price_to_tick_is_side_aware(self) -> None:
        class FakeRest:
            def public_get(self, method, params):
                return {"tick_size": 0.5}

        executor = PerpExecutor(FakeRest())
        # 101101.3 sits between 0.5 ticks; buy must round UP (aggressive), sell DOWN.
        self.assertEqual(executor._round_price_to_tick(101101.3, "buy"), 101101.5)
        self.assertEqual(executor._round_price_to_tick(101101.3, "sell"), 101101.0)

    def test_options_round_price_is_side_aware(self) -> None:
        # 期权限价取整方向钉死：buy 向上取整（积极跨价、确保可成交），
        # sell 向下取整。若 ceil/floor 互换，买单被向下取整到对手价之下 →
        # 被动挂单超时不成交，卖单同理挂到对手价之上 → 整轮调仓 break。
        # 0.0123 在 0.0005 tick 网格上：buy → 0.0125（向上），sell → 0.0120（向下）。
        self.assertEqual(OptionsRebalancer._round_price(0.0123, 0.0005, "buy"), 0.0125)
        self.assertEqual(OptionsRebalancer._round_price(0.0123, 0.0005, "sell"), 0.0120)
        # 恰在网格上的价格不受方向影响（浮点残渣由 1e-12 容差吸收）
        self.assertEqual(OptionsRebalancer._round_price(0.0120, 0.0005, "buy"), 0.0120)
        self.assertEqual(OptionsRebalancer._round_price(0.0120, 0.0005, "sell"), 0.0120)
        # 跨大 tick（perp 0.5）：与 PerpExecutor._round_price_to_tick 行为一致
        self.assertEqual(OptionsRebalancer._round_price(101101.3, 0.5, "buy"), 101101.5)
        self.assertEqual(OptionsRebalancer._round_price(101101.3, 0.5, "sell"), 101101.0)

    def test_perp_spec_query_rejects_missing_contract_size(self) -> None:
        class FakeRest:
            def public_get(self, method, params):
                return {"settlement_currency": "BTC"}

        with self.assertRaisesRegex(RuntimeError, "合约规格缺少有效字段"):
            PerpExecutor(FakeRest()).fetch_spec_from_api()

    def test_order_timeout_reports_failed_cancellation(self) -> None:
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/cancel":
                    raise RuntimeError("cancel unavailable")
                raise RuntimeError(method)

        with self.assertRaisesRegex(RuntimeError, "自动取消失败"):
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "open-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )

    def test_rest_retry_does_not_retry_read_or_other_errors(self) -> None:
        # 读超时/other 错误具歧义（订单可能已被撮合），必须立即抛出由调用方对账，
        # 不得在传输层重试——否则会对非幂等的下单 GET（private/buy|sell）重发导致重复成交。
        from deribit.rest import _RETRY

        self.assertEqual(_RETRY.read, 0)
        self.assertEqual(_RETRY.other, 0)

    def test_options_rebalancer_limit_price_is_marketable_on_wide_spread(self) -> None:
        # 宽价差 OTM 期权（Wheel 核心产品）：限价必须可成交——卖 ≤ best_bid、买 ≥ best_ask。
        # 旧实现用 mid±offset 会让限价静默挂在簿内、15s 超时取消、整轮调仓 break。
        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {"min_trade_amount": 0.1, "tick_size": 0.0005}
                return {"best_bid_price": 0.0040, "best_ask_price": 0.0060, "mark_price": 0.0050}

        rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
        rebalancer.rest = FakeRest()
        rebalancer.currency = "BTC"
        rebalancer.dry_run = True
        rebalancer.order_type = "limit"
        rebalancer.limit_offset_pct = 0.02
        rebalancer.min_order_value = 0.0
        rebalancer.rebalance_threshold = 0.0
        rebalancer.order_label_prefix = "test"

        sell_plan = rebalancer.plan_rebalance({"BTC-260717-80000-P": -1.0})
        buy_plan = rebalancer.plan_rebalance({"BTC-260717-120000-C": 1.0})

        self.assertEqual(len(sell_plan.orders), 1)
        self.assertEqual(sell_plan.orders[0].action, "sell")
        self.assertLessEqual(sell_plan.orders[0].limit_price, 0.0040)  # ≤ best_bid → 可成交

        self.assertEqual(len(buy_plan.orders), 1)
        self.assertEqual(buy_plan.orders[0].action, "buy")
        self.assertGreaterEqual(buy_plan.orders[0].limit_price, 0.0060)  # ≥ best_ask → 可成交

    def test_wait_for_order_fill_clean_timeout_raises_order_not_confirmed(self) -> None:
        # 超时后已成功取消 = 已知干净终态（非 filled）：抛 OrderNotConfirmed 而非 RuntimeError，
        # 让调用方跳过该腿而非中止整轮。「成交或取消」契约已满足（取消了）。
        from execution.orders import OrderNotConfirmed

        class FakeRest:
            def private_get(self, method, params):
                if method == "private/cancel":
                    return {"order_id": "open-1"}
                raise RuntimeError(method)

        with self.assertRaises(OrderNotConfirmed):
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "open-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )

    def test_reconcile_after_transient_cancels_labelled_open_order(self) -> None:
        # 提交侧瞬时错误拿不到 order_id 时，按 label 扫描挂单并取消匹配项，满足契约。
        from execution.orders import reconcile_after_transient

        cancelled: list[str] = []

        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_open_orders_by_instrument":
                    return [
                        {"label": "L1", "order_id": "ord-1"},
                        {"label": "other", "order_id": "ord-2"},
                    ]
                if method == "private/cancel":
                    cancelled.append(params["order_id"])
                    return {"order_id": params["order_id"]}
                raise RuntimeError(method)

        out = reconcile_after_transient(FakeRest(), instrument="BTC-PERPETUAL", label="L1")
        self.assertEqual(out, ["ord-1"])
        self.assertEqual(cancelled, ["ord-1"])  # 只取消 label 匹配的，不误伤 ord-2


if __name__ == "__main__":
    unittest.main()
