from __future__ import annotations

import hashlib
import hmac
import unittest
from unittest.mock import patch

from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import (
    portfolio_risk_btc,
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

        rebalancer = make_rebalancer(FailingRest())

        with self.assertRaisesRegex(RuntimeError, "boom"):
            rebalancer.execute_rebalance({"BTC-260101-100000-P": -1.0})

    def test_options_rebalancer_splits_reversal_close_before_open(self) -> None:
        # 目标 -2 → +1 反转：先平旧仓 2 张（reduce_only）再开新仓 1 张
        rebalancer = make_rebalancer(
            FakeDeribitRest(positions=[{"instrument_name": "BTC-260101-100000-P", "size": -2.0}]),
            dry_run=True,
            rebalance_threshold=0.0,
        )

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
        risk = portfolio_risk_btc([], {}, spot=100_000)
        self.assertEqual((risk.stress_btc, risk.exchange_mm_btc), (0.0, None))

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

    def test_simulate_portfolio_retries_transient_errors(self) -> None:
        """opus 深审 P2-2 第 3 点：simulate_portfolio 只读，瞬时错误有限重试后取到 MM。"""
        from deribit.rest import TransientError

        class FlakyRest:
            def __init__(self, failures: int):
                self.failures = failures
                self.calls = 0

            def private_get(self, method, params):
                self.calls += 1
                if self.calls <= self.failures:
                    raise TransientError("Deribit 请求超时")
                return {"maintenance_margin": 0.04}

        positions = {"BTC-260731-90000-P": -1.0}
        sleeps: list[float] = []
        rest = FlakyRest(failures=2)
        self.assertEqual(simulate_portfolio_mm(rest, "BTC", positions, sleep=sleeps.append), 0.04)
        self.assertEqual(rest.calls, 3)
        self.assertEqual(sleeps, [0.5, 1.0])

        # 次数用尽仍失败 → None（闸门按「取不到」处理），不会无限重试
        sleeps.clear()
        rest = FlakyRest(failures=10)
        self.assertIsNone(simulate_portfolio_mm(rest, "BTC", positions, sleep=sleeps.append))
        self.assertEqual(rest.calls, 3)
        self.assertEqual(len(sleeps), 2)

    def test_simulate_portfolio_does_not_retry_api_errors(self) -> None:
        """业务错误（合约不认识 / 鉴权）重试无益：一次即返回 None，不退避。"""
        from deribit.rest import ApiError

        class RejectingRest:
            calls = 0

            def private_get(self, method, params):
                RejectingRest.calls += 1
                raise ApiError("invalid instrument")

        sleeps: list[float] = []
        mm = simulate_portfolio_mm(RejectingRest(), "BTC", {"BTC-260731-90000-P": -1.0}, sleep=sleeps.append)
        self.assertIsNone(mm)
        self.assertEqual(RejectingRest.calls, 1)
        self.assertEqual(sleeps, [])

    def test_options_rebalancer_does_not_treat_open_order_as_filled(self) -> None:
        class FillThenOpenRest(FakeDeribitRest):
            def __init__(self):
                self.sold = False

            def private_get(self, method, params):
                if method == "private/sell":
                    return {"order": {"order_id": "open-1", "order_state": "open"}}
                if method == "private/cancel":
                    return {"order_id": "open-1"}
                if method == "private/get_order_state":  # 撤单后成交量复查：零成交
                    return {"order_id": "open-1", "order_state": "cancelled", "filled_amount": 0.0}
                return super().private_get(method, params)

        rebalancer = make_rebalancer(FillThenOpenRest())

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertFalse(result.executed)
        self.assertTrue(any("未成交" in message for message in result.messages))

    def test_options_rebalancer_blocks_pending_order_even_when_target_matches(self) -> None:
        rebalancer = make_rebalancer(
            FakeDeribitRest(open_orders_by_currency=[{"order_id": "pending-1",
                                                       "instrument_name": "BTC-260731-90000-P"}]),
        )

        result = rebalancer.execute_rebalance({})

        self.assertFalse(result.executed)
        self.assertTrue(any("pending-1" in message for message in result.messages))

    def test_options_rebalancer_records_fill_and_reconciles_final_position(self) -> None:
        class FillRest(FakeDeribitRest):
            def __init__(self):
                super().__init__()
                self.sold = False

            def private_get(self, method, params):
                if method == "private/sell":
                    self.sold = True
                    return {"order": {
                        "order_id": "filled-1",
                        "order_state": "filled",
                        "filled_amount": 1.0,
                        "average_price": 0.049,
                    }}
                # 成交后 get_positions 返回 -1 张（对账以交易所确认为准）
                if method == "private/get_positions" and self.sold:
                    return [{"instrument_name": "BTC-260731-90000-P", "size": -1.0}]
                return super().private_get(method, params)

        rebalancer = make_rebalancer(FillRest())

        result = rebalancer.execute_rebalance({"BTC-260731-90000-P": -1.0})

        self.assertTrue(result.executed)
        self.assertEqual(result.confirmed_positions, {"BTC-260731-90000-P": -1.0})
        self.assertEqual(result.confirmed_orders[0]["order_id"], "filled-1")
        self.assertEqual(result.confirmed_orders[0]["average_price"], 0.049)

    def test_options_rebalancer_orders_risk_reduction_and_hedges_first(self) -> None:
        rebalancer = make_rebalancer(
            FakeDeribitRest(positions=[
                {"instrument_name": "OLD-LONG", "size": 1.0},
                {"instrument_name": "OLD-SHORT", "size": -1.0},
            ]),
            dry_run=True,
        )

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
        rebalancer = make_rebalancer(
            FakeDeribitRest(book={"best_bid_price": 0.0040, "best_ask_price": 0.0060,
                                  "mark_price": 0.0050}),
            dry_run=True,
            rebalance_threshold=0.0,
        )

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
                    self.cancelled = True
                    return {"order_id": "open-1"}
                if method == "private/get_order_state" and self.cancelled:
                    # 撤单后成交量复查：零成交（复查失败会是 OrderStateUnknown）
                    return {"order_id": "open-1", "order_state": "cancelled", "filled_amount": 0.0}
                raise RuntimeError(method)

            cancelled = False

        with self.assertRaises(OrderNotConfirmed):
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "open-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )

    def test_immediate_cancel_with_partial_fill_raises_not_confirmed(self) -> None:
        # 初始响应即终态 cancelled 且 filled_amount>0（市价单部分成交后剩余被撤 /
        # MMP 撤单）：真实成交已落地，必须以 partial_fill 交给调用方记录，
        # 而非裸 RuntimeError（权利金/entry_mark 漏记、开仓腿被误判 ABORTED）。
        from execution.orders import OrderNotConfirmed

        class FakeRest:
            def private_get(self, method, params):
                raise RuntimeError(method)

        with self.assertRaises(OrderNotConfirmed) as ctx:
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "c1", "order_state": "cancelled",
                           "filled_amount": 0.6, "average_price": 0.052}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )
        self.assertEqual(
            ctx.exception.partial_fill,
            {"order_id": "c1", "order_state": "cancelled",
             "filled_amount": 0.6, "average_price": 0.052},
        )

    def test_immediate_cancel_zero_fill_keeps_plain_runtime_error(self) -> None:
        from execution.orders import OrderNotConfirmed

        class FakeRest:
            def private_get(self, method, params):
                raise RuntimeError(method)

        with self.assertRaises(RuntimeError) as ctx:
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "c0", "order_state": "rejected",
                           "filled_amount": 0.0}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )
        self.assertNotIsInstance(ctx.exception, OrderNotConfirmed)

    def test_poll_cancel_with_partial_fill_raises_not_confirmed(self) -> None:
        # 轮询途中转 cancelled 且有成交：与初始响应同样携带 partial_fill
        from execution.orders import OrderNotConfirmed

        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_order_state":
                    return {"order_id": "c2", "order_state": "cancelled",
                            "filled_amount": 0.3, "average_price": 0.04}
                raise RuntimeError(method)

        with self.assertRaises(OrderNotConfirmed) as ctx:
            wait_for_order_fill(
                FakeRest(),
                {"order": {"order_id": "c2", "order_state": "open"}},
                timeout_seconds=0.5,
                poll_interval_seconds=0.0,
            )
        self.assertAlmostEqual(ctx.exception.partial_fill["filled_amount"], 0.3)
        self.assertEqual(ctx.exception.partial_fill["order_state"], "cancelled")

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


class CancelFillRaceTest(unittest.TestCase):
    """回归（2026-12 硬伤审查 #5）：限价单在超时撤单前一刻成交，Deribit 对已成交
    订单 cancel 报错（not_open_order）。旧实现把撤单失败一律当作「订单可能仍挂着」
    的硬失败抛出——该腿记 FAILED/ABORTED，**成交不入 confirmed_orders**，权利金丢失。"""

    class _RaceRest(FakeDeribitRest):
        """下单返回 open；cancel 报 not_open_order；复查 get_order_state 得到 final。"""

        def __init__(self, final: dict) -> None:
            super().__init__()
            self.final = final
            self.cancel_calls = 0

        def private_get(self, method, params):
            if method in ("private/sell", "private/buy"):
                return {"order": {"order_id": "race-1", "order_state": "open", "filled_amount": 0.0}}
            if method == "private/cancel":
                self.cancel_calls += 1
                raise RuntimeError("Deribit API 错误 (HTTP 400, code=11044): not_open_order")
            if method == "private/get_order_state":
                return dict(self.final)
            if method == "private/get_user_trades_by_order":
                return [{"fee": 0.0003}]
            return super().private_get(method, params)

    def test_wait_returns_fill_when_cancel_loses_race_to_fill(self) -> None:
        rest = self._RaceRest({"order_id": "race-1", "order_state": "filled",
                               "filled_amount": 1.0, "average_price": 0.049})
        filled = wait_for_order_fill(
            rest,
            {"order": {"order_id": "race-1", "order_state": "open"}},
            timeout_seconds=0.0,
            poll_interval_seconds=0.0,
        )
        self.assertEqual(filled["order_state"], "filled")
        self.assertEqual(rest.cancel_calls, 1)

    def test_wait_reports_partial_when_race_resolves_cancelled_with_fill(self) -> None:
        from execution.orders import OrderNotConfirmed

        rest = self._RaceRest({"order_id": "race-1", "order_state": "cancelled",
                               "filled_amount": 0.4, "average_price": 0.05})
        with self.assertRaises(OrderNotConfirmed) as ctx:
            wait_for_order_fill(
                rest,
                {"order": {"order_id": "race-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )
        self.assertAlmostEqual(ctx.exception.partial_fill["filled_amount"], 0.4)

    def test_still_open_after_failed_cancel_remains_unrecoverable(self) -> None:
        rest = self._RaceRest({"order_id": "race-1", "order_state": "open", "filled_amount": 0.0})
        with self.assertRaisesRegex(RuntimeError, "自动取消失败"):
            wait_for_order_fill(
                rest,
                {"order": {"order_id": "race-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )

    def test_race_resolving_cancelled_zero_fill_is_clean_skip(self) -> None:
        """撤单失败、复查为 cancelled 且零成交（交易所侧已撤，如 MMP）：契约已满足，
        是 OrderNotConfirmed（跳过该腿），不是让开仓腿中止整轮的硬失败。"""
        from execution.orders import OrderNotConfirmed

        rest = self._RaceRest({"order_id": "race-1", "order_state": "cancelled",
                               "filled_amount": 0.0})
        with self.assertRaises(OrderNotConfirmed) as ctx:
            wait_for_order_fill(
                rest,
                {"order": {"order_id": "race-1", "order_state": "open"}},
                timeout_seconds=0.0,
                poll_interval_seconds=0.0,
            )
        self.assertIsNone(ctx.exception.partial_fill)

    def test_executor_skips_open_leg_cancelled_with_zero_fill(self) -> None:
        from deribit.executor import OrderOutcome

        rest = self._RaceRest({"order_id": "race-1", "order_state": "cancelled",
                               "filled_amount": 0.0})
        rebalancer = make_rebalancer(rest)
        plan = rebalancer.plan_rebalance({"BTC-260717-80000-P": -1.0})
        self.assertEqual(len(plan.orders), 1)
        with self.assertRaises(RuntimeError) as ctx:
            rebalancer._execute_single_order(plan.orders[0])
        outcome = rebalancer._handle_order_exception(plan, plan.orders[0], ctx.exception)
        self.assertEqual(outcome, OrderOutcome.SKIPPED)  # 旧实现：开仓腿 ABORTED
        self.assertEqual(plan.confirmed_order_ids, [])

    def test_executor_records_fill_won_in_cancel_race(self) -> None:
        rest = self._RaceRest({"order_id": "race-1", "order_state": "filled",
                               "filled_amount": 1.0, "average_price": 0.049})
        rebalancer = make_rebalancer(rest)
        plan = rebalancer.plan_rebalance({"BTC-260717-80000-P": -1.0})
        self.assertEqual(len(plan.orders), 1)
        rebalancer._execute_orders(plan)
        self.assertEqual(plan.confirmed_order_ids, ["race-1"])
        self.assertAlmostEqual(plan.confirmed_orders[0]["filled_amount"], 1.0)
        self.assertAlmostEqual(plan.confirmed_orders[0]["average_price"], 0.049)


class DeribitRestSideEffectRetryTest(unittest.TestCase):
    """A-01 回归：分离只读与有副作用请求，后者禁止对 503（无论是否带 Retry-After）
    及 413 等歧义/非安全状态在传输层隐式重发；保留 429 限流安全重试语义。"""

    @staticmethod
    def _make_response(
        status: int,
        payload: dict,
        headers: dict[str, str] | None = None,
    ):
        import io
        import json

        from urllib3.response import HTTPResponse

        body = json.dumps(payload).encode("utf-8")
        hdrs = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        if headers:
            hdrs.update(headers)
        return HTTPResponse(
            body=io.BytesIO(body),
            status=status,
            headers=hdrs,
            preload_content=False,
        )

    def _run_sequence(
        self,
        method: str,
        responses: list,
        *,
        public: bool = False,
    ) -> tuple[object | None, Exception | None, int]:
        from urllib3.connectionpool import HTTPSConnectionPool

        calls: list[tuple[str, str]] = []

        def _fake_make_request(pool_self, conn, http_method, url, *args, **kwargs):
            idx = len(calls)
            calls.append((http_method, url))
            return responses[idx]

        rest = DeribitRest(host="https://deribit.invalid", api_key="fake-key", api_secret="fake-secret")
        with patch.object(HTTPSConnectionPool, "_make_request", _fake_make_request):
            try:
                result = (
                    rest.public_get(method, {})
                    if public
                    else rest.private_get(method, {"instrument_name": "BTC-PERPETUAL", "amount": 10})
                )
                return result, None, len(calls)
            except Exception as exc:
                return None, exc, len(calls)

    def test_side_effect_503_with_and_without_retry_after_calls_transport_once(self) -> None:
        from deribit.rest import TransientError

        for method in ("private/buy", "private/sell", "private/cancel", "private/edit"):
            for headers in ({"Retry-After": "0"}, None):
                with self.subTest(method=method, headers=headers):
                    result, exc, call_count = self._run_sequence(
                        method,
                        [
                            self._make_response(503, {"error": "unavailable"}, headers=headers),
                            self._make_response(200, {"result": {"order": {"order_id": "dup"}}}),
                        ],
                    )
                    self.assertIsNone(result)
                    self.assertIsInstance(exc, TransientError)
                    self.assertEqual(
                        call_count,
                        1,
                        f"{method} 在 503(headers={headers}) 下底层只能调用一次，不得传输层重发",
                    )

    def test_side_effect_413_with_retry_after_does_not_retry(self) -> None:
        from deribit.rest import ApiError

        result, exc, call_count = self._run_sequence(
            "private/buy",
            [
                self._make_response(413, {"message": "too large"}, headers={"Retry-After": "0"}),
                self._make_response(200, {"result": {"order": {"order_id": "dup"}}}),
            ],
        )
        self.assertIsNone(result)
        self.assertIsInstance(exc, ApiError)
        self.assertEqual(call_count, 1)

    def test_side_effect_429_retains_safe_retry(self) -> None:
        result, exc, call_count = self._run_sequence(
            "private/buy",
            [
                self._make_response(429, {"error": "rate limit"}, headers={"Retry-After": "0"}),
                self._make_response(200, {"result": {"order": {"order_id": "ok-429"}}}),
            ],
        )
        self.assertIsNone(exc)
        self.assertEqual(result, {"order": {"order_id": "ok-429"}})
        self.assertEqual(call_count, 2)

    def test_read_only_requests_use_separate_session_and_retry_503_with_retry_after(self) -> None:
        rest = DeribitRest(host="https://deribit.invalid", api_key="fake-key", api_secret="fake-secret")
        self.assertTrue(hasattr(rest, "_side_effect_session"))
        self.assertIsNot(rest._session, rest._side_effect_session)

        for method, is_public in (("public/get_time", True), ("private/get_positions", False)):
            with self.subTest(method=method):
                result, exc, call_count = self._run_sequence(
                    method,
                    [
                        self._make_response(503, {"error": "busy"}, headers={"Retry-After": "0"}),
                        self._make_response(200, {"result": {"ok": method}}),
                    ],
                    public=is_public,
                )
                self.assertIsNone(exc)
                self.assertEqual(result, {"ok": method})
                self.assertEqual(call_count, 2)


if __name__ == "__main__":
    unittest.main()
