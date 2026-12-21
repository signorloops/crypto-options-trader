"""P1 回归：执行路径五项。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.rest import ApiError, AuthError, DeribitError, DeribitRest, TransientError
from execution.orders import reconcile_after_transient
from models.perp import InversePerpSpec

# ---------- P1-6: ApiError break 不再连累减仓腿 ----------

class _MultiLegRest(FakeDeribitRest):
    def __init__(self):
        super().__init__(positions=[
            {"instrument_name": "BTC-260101-90000-P", "size": -0.5},
            {"instrument_name": "BTC-260101-80000-P", "size": -0.3},
        ])
        self.placed = []
        self._fail_first_close = False

    def private_get(self, method, params):
        if method in ("private/buy", "private/sell"):
            self.placed.append((method, params["instrument_name"], params["amount"]))
            # 平空单走 private/buy（审计复核：原钩子拦 sell 永不触发，恒真测试）
            if method == "private/buy" and self._fail_first_close:
                self._fail_first_close = False
                raise ApiError("Deribit API 错误 (code=10001): rejected")
            return {"order": {"order_id": f"o-{len(self.placed)}", "order_state": "filled",
                              "filled_amount": params["amount"], "average_price": 0.05}}
        if method == "private/get_user_trades_by_order":
            return [{"fee": 0.0, "order_id": params.get("order_id")}]
        return super().private_get(method, params)


def _rebalancer(rest) -> OptionsRebalancer:
    return make_rebalancer(
        rest, rebalance_threshold=0.0, fill_timeout_seconds=0.01, fill_poll_interval_seconds=0.001,
    )


class ReduceLegsContinueOnApiErrorTest(unittest.TestCase):
    def test_close_leg_failure_does_not_block_other_closes(self) -> None:
        rest = _MultiLegRest()
        rest._fail_first_close = True  # 第一条平仓腿（private/buy）失败
        # 目标：把两条 short put 都平掉（reduce_only buy）
        _rebalancer(rest).execute_rebalance({
            "BTC-260101-90000-P": 0.0,
            "BTC-260101-80000-P": 0.0,
        })
        # 两条减仓腿都应被尝试；第二条不应因第一条失败被跳过
        instruments_tried = {inst for _, inst, _ in rest.placed}
        self.assertEqual(instruments_tried, {"BTC-260101-90000-P", "BTC-260101-80000-P"})


# ---------- P1-7: Perp 反转第二步失败补偿 ----------

class _ReversalPerpRest:
    def __init__(self):
        self.pos = 10000.0  # 多 10000 张
        self.placed = []
        self._fail_open = True

    def private_get(self, method, params):
        if method == "private/get_position":
            return {"size": self.pos}  # usd size
        if method in ("private/get_open_orders_by_instrument",
                      "private/get_order_history_by_instrument"):
            return []
        if method == "private/get_instrument":
            return {"contract_size": 10, "settlement_currency": "BTC", "tick_size": 0.5}
        if method in ("private/buy", "private/sell"):
            self.placed.append((method, params["contracts"]))
            if method == "private/sell" and self._fail_open and not params.get("reduce_only"):
                # 第二步开新仓（reduce_only=False）失败
                self._fail_open = False
                raise RuntimeError("Deribit HTTP 502")
            if method == "private/sell":
                self.pos -= params["contracts"] * 10
                return {"order": {"order_id": f"p-{len(self.placed)}", "order_state": "filled",
                                  "filled_amount": params["contracts"], "average_price": 100000}}
            # 补偿单成交
            self.pos += params["contracts"] * 10 if method == "private/buy" else -params["contracts"] * 10
            return {"order": {"order_id": f"p-{len(self.placed)}", "order_state": "filled",
                              "filled_amount": params["contracts"], "average_price": 100000}}
        if method == "private/get_order_state":
            return {"order_id": params.get("order_id"), "order_state": "filled",
                    "filled_amount": 1, "average_price": 100000}
        if method == "private/cancel":
            return {"order_id": params.get("order_id")}
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return {"contract_size": 10, "settlement_currency": "BTC", "tick_size": 0.5}
        return {"best_bid_price": 99900, "best_ask_price": 100100, "mark_price": 100000}


class PerpReversalRecoveryTest(unittest.TestCase):
    def test_second_leg_failure_triggers_recovery(self) -> None:
        rest = _ReversalPerpRest()
        spec = InversePerpSpec(symbol="BTC-PERPETUAL", contract_size_usd=10, settle_ccy="BTC")
        executor = PerpExecutor.__new__(PerpExecutor)
        executor.rest = rest
        executor.symbol = "BTC-PERPETUAL"
        executor.spec = spec
        executor.fill_timeout_seconds = 0.01
        executor.fill_poll_interval_seconds = 0.001
        executor.order_label_prefix = "cot"
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": -5000.0,
            "target_btc": -0.05,
            "steps": [
                {"action": "sell", "amount": 10000.0, "reduce_only": True, "reason": "平旧仓"},
                {"action": "sell", "amount": 5000.0, "reduce_only": False, "reason": "开新仓"},
            ],
        }
        with self.assertRaisesRegex(RuntimeError, "补偿"):
            executor.execute_plan(plan, dry_run=False, order_type="market")
        # 补偿单被下过（把平掉的 10000 重建）
        self.assertGreaterEqual(len(rest.placed), 2)


    def test_split_reversal_open_failure_still_triggers_recovery(self) -> None:
        """F3 把反转拆成减仓（hook B）/ 加仓（hook C）两个子计划后，加仓子计划只有
        一步；开新仓失败仍须同轮补偿，不能停在 Perp 归零。"""
        from deribit.perp import PerpExecutionError
        from run_trade.executor import _split_perp_plan

        rest = _ReversalPerpRest()
        rest.pos = 100000.0  # 多 10000 张（10 USD / 张），与计划一致：平完恰为 0
        executor = _make_perp_executor(rest)
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": -5000.0,
            "target_btc": -0.05,
            "steps": [
                {"action": "sell", "amount": 10000.0, "reduce_only": True, "reason": "平旧仓"},
                {"action": "sell", "amount": 5000.0, "reduce_only": False, "reason": "开新仓"},
            ],
        }
        reduce_plan, increase_plan = _split_perp_plan(plan)
        executor.execute_plan(reduce_plan, dry_run=False, order_type="market")
        placed_before = len(rest.placed)
        with self.assertRaisesRegex(PerpExecutionError, "补偿"):
            executor.execute_plan(increase_plan, dry_run=False, order_type="market")
        # 失败的开新仓 + 补偿单
        self.assertEqual(len(rest.placed) - placed_before, 2)


    def test_recovery_fill_is_carried_in_confirmed_orders(self) -> None:
        """补偿单是真实成交：必须随 PerpExecutionError 携带，否则 partial 的 fills
        账本漏记（testnet 模拟交易所故障注入发现）。"""
        from deribit.perp import PerpExecutionError

        rest = _ReversalPerpRest()
        rest.pos = 100000.0
        executor = _make_perp_executor(rest)
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": -5000.0,
            "target_btc": -0.05,
            "steps": [
                {"action": "sell", "amount": 10000.0, "reduce_only": True, "reason": "平旧仓"},
                {"action": "sell", "amount": 5000.0, "reduce_only": False, "reason": "开新仓"},
            ],
        }
        with self.assertRaisesRegex(PerpExecutionError, "补偿成交") as ctx:
            executor.execute_plan(plan, dry_run=False, order_type="market")
        ids = [o.get("order_id") for o in ctx.exception.confirmed_orders]
        self.assertEqual(ids, ["p-1", "p-3"], "平旧仓 + 补偿单都要携带")
        self.assertEqual(ctx.exception.confirmed_orders[-1]["direction"], "sell")


# ---------- 缺陷 4: 多步调仓失败携带已成交订单 ----------


class _StagedPerpRest:
    """多步计划桩：按步成交，指定步骤抛错；get_position 可控用于失配路径。"""

    def __init__(self, *, fail_step: int | None = None, final_contracts: float = 0.0):
        self.fail_step = fail_step
        self.final_contracts = final_contracts
        self.placed = 0

    def private_get(self, method, params):
        if method == "private/get_position":
            return {"size": self.final_contracts * 10}
        if method in ("private/get_open_orders_by_instrument",
                      "private/get_order_history_by_instrument"):
            return []
        if method == "private/get_order_state":
            return {"order_id": params.get("order_id"), "order_state": "filled",
                    "filled_amount": 1, "average_price": 100000}
        if method in ("private/buy", "private/sell"):
            self.placed += 1
            if self.fail_step is not None and self.placed == self.fail_step:
                raise RuntimeError("Deribit HTTP 502")
            return {"order": {"order_id": f"p-{self.placed}", "order_state": "filled",
                              "filled_amount": params["contracts"], "average_price": 100000}}
        raise RuntimeError(method)

    def public_get(self, method, params):
        return {"contract_size": 10, "settlement_currency": "BTC", "tick_size": 0.5}


def _make_perp_executor(rest) -> PerpExecutor:
    executor = PerpExecutor.__new__(PerpExecutor)
    executor.rest = rest
    executor.symbol = "BTC-PERPETUAL"
    executor.spec = InversePerpSpec(symbol="BTC-PERPETUAL", contract_size_usd=10, settle_ccy="BTC")
    executor.fill_timeout_seconds = 0.01
    executor.fill_poll_interval_seconds = 0.001
    executor.order_label_prefix = "cot"
    return executor


def test_execute_rejects_failed_perp_position_read_instead_of_planning_from_zero():
    import pandas as pd

    from run_trade.executor import run_strategy

    # 决策快照为空，规划时重读失败。若错误回退 0，快照比对无法发现异常。
    rest = FakeDeribitRest()
    perp = _make_perp_executor(rest)
    reb = _rebalancer(FakeDeribitRest())
    cache = {"underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=pd.to_datetime(["2026-12-15"]))}
    with (
        patch("run_trade.executor._prepare_live_context", return_value=(reb, perp, {"equity": 1.0}, {})),
        patch("run_trade.executor.run_step1", return_value=cache),
        patch("run_trade.executor.decision_time_check", return_value=None),
        patch("run_trade.executor._resolve_strategy_target", return_value=({}, "idle", "normal", None)),
        patch("run_trade.executor._projected_margin_allowed", return_value=True),
        patch.object(rest, "private_get", side_effect=RuntimeError("position unavailable")) as get,
        patch.object(perp, "plan_contracts", return_value=None) as plan,
        patch("run_trade.executor._execute_live_target") as execute,
    ):
        assert run_strategy({"data": {}}, execute=True) == 1
    get.assert_called_once_with("private/get_position", {"instrument_name": "BTC-PERPETUAL"})
    plan.assert_not_called()
    execute.assert_not_called()


class PerpFailureCarriesConfirmedOrdersTest(unittest.TestCase):
    def test_reversal_failure_carries_prior_step_orders(self) -> None:
        """反转补偿路径：第一步已成交、第二步失败时，异常必须携带已成交订单。"""
        from deribit.perp import PerpExecutionError

        rest = _ReversalPerpRest()
        executor = _make_perp_executor(rest)
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": -5000.0,
            "target_btc": -0.05,
            "steps": [
                {"action": "sell", "amount": 10000.0, "reduce_only": True, "reason": "平旧仓"},
                {"action": "sell", "amount": 5000.0, "reduce_only": False, "reason": "开新仓"},
            ],
        }
        with self.assertRaises(PerpExecutionError) as ctx:
            executor.execute_plan(plan, dry_run=False, order_type="market")
        ids = [o.get("order_id") for o in ctx.exception.confirmed_orders]
        self.assertEqual(ids[0], "p-1", "第一步已成交订单必须随异常携带")
        self.assertEqual(len(ids), 2, "补偿单的成交同样携带（test_recovery_fill_is_carried_in_confirmed_orders）")

    def test_non_recovery_failure_carries_prior_step_orders(self) -> None:
        """非补偿路径（reduce_only 步骤失败、无挂单可取消的裸 re-raise）同样携带。"""
        from deribit.perp import PerpExecutionError

        rest = _StagedPerpRest(fail_step=2)
        executor = _make_perp_executor(rest)
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": 0.0,
            "steps": [
                {"action": "sell", "amount": 10.0, "reduce_only": True, "reason": "平旧仓1"},
                {"action": "sell", "amount": 10.0, "reduce_only": True, "reason": "平旧仓2"},
            ],
        }
        with self.assertRaises(PerpExecutionError) as ctx:
            executor.execute_plan(plan, dry_run=False, order_type="market")
        self.assertEqual([o.get("order_id") for o in ctx.exception.confirmed_orders], ["p-1"])

    def test_position_mismatch_carries_all_orders(self) -> None:
        """成交后仓位不一致路径：全部已成交订单随异常携带。"""
        from deribit.perp import PerpExecutionError

        rest = _StagedPerpRest()  # 步骤全成交，但 get_position 恒 0 → 与目标失配
        executor = _make_perp_executor(rest)
        plan = {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": 5.0,
            "steps": [{"action": "buy", "amount": 5.0, "reduce_only": False, "reason": "开新仓"}],
        }
        with self.assertRaises(PerpExecutionError) as ctx:
            executor.execute_plan(plan, dry_run=False, order_type="market")
        self.assertEqual([o.get("order_id") for o in ctx.exception.confirmed_orders], ["p-1"])


# ---------- P1-8: clock_synced fail-closed ----------

class ClockSyncTest(unittest.TestCase):
    def test_unparseable_server_time_fails_closed(self) -> None:
        rest = DeribitRest.__new__(DeribitRest)
        rest.timeout = 5.0
        rest._session = None
        with patch.object(DeribitRest, "server_time_ms", return_value=0.0), self.assertRaisesRegex(RuntimeError, "时钟状态未知"):
            rest.assert_clock_synced()

    def test_normal_drift_passes(self) -> None:
        rest = DeribitRest.__new__(DeribitRest)
        with patch.object(DeribitRest, "server_time_ms", return_value=1787450000000.0), patch("time.time", return_value=1787450000.0):
            rest.assert_clock_synced()  # 不抛


# ---------- P1-10: 鉴权错误按 code 分类 ----------

class _AuthRest(DeribitRest):
    def __init__(self, payload):
        self._payload = payload
        self.api_key = "k"
        self.api_secret = "s"
        self.timeout = 5.0
        self.base_url = "https://test.invalid/api/v2"
        self._session = type("S", (), {"get": None, "post": None, "mount": lambda *a, **k: None})()


class AuthClassificationTest(unittest.TestCase):
    def _call_with_error(self, code, message):
        rest = _AuthRest({})
        payload = {"error": {"code": code, "message": message}}
        with patch.object(rest, "_session") as sess:
            resp = type("R", (), {
                "raise_for_status": lambda self: None,
                "json": lambda self: payload,
            })()
            sess.get.return_value = resp
            sess.mount.return_value = None
            try:
                rest._call("private/buy", {}, auth=True)
            except DeribitError as exc:
                return type(exc).__name__
        return "no-error"


    def test_known_auth_code_classified_as_auth(self) -> None:
        # 真实鉴权码（docs.deribit.com/articles/errors.md + ccxt 一致）：
        # 10000=authorization_required, 13009=unauthorized, 13021=forbidden,
        # 11042=permission_denied, 13004=invalid signature
        self.assertEqual(self._call_with_error(10000, "authorization_required"), "AuthError")
        self.assertEqual(self._call_with_error(13009, "unauthorized"), "AuthError")
        self.assertEqual(self._call_with_error(13021, "forbidden"), "AuthError")
        self.assertEqual(self._call_with_error(11042, "permission_denied"), "AuthError")
        self.assertEqual(self._call_with_error(13004, "bad signature"), "AuthError")

    def test_transient_message_with_auth_word_not_misclassified(self) -> None:
        # 500 级瞬时错误 message 恰好含 "unauthorized" 字样但 code 未知 → ApiError（可重试）
        self.assertEqual(self._call_with_error(11001, "service temporarily unauthorized, retry"), "ApiError")
        self.assertEqual(self._call_with_error(10001, "rejected: unauthorized zone"), "ApiError")
        # 资金不足（10009）与限流（10028）绝不能归为 AuthError——前者是业务错误，
        # 后者需要重试；归为 AuthError 会误导运维并放弃重试。
        self.assertEqual(self._call_with_error(10009, "not enough funds"), "ApiError")
        # 10028 限流需要重试 → TransientError（调用方按瞬时错误对账/跳过，而非致命 ApiError）
        self.assertEqual(self._call_with_error(10028, "too many requests"), "TransientError")
        # 10029=not_owner_of_order（合并自 test_p1_second_pass，取并集）
        self.assertEqual(self._call_with_error(10029, "not owner of order"), "ApiError")


def _call_with_http_400(code, message, *, status=400):
    """真实 Deribit 形态：业务错误走 HTTP 400 + JSON-RPC body（2026-12 实测
    public/get_instrument 非法参数 → 400 code=-32602；未鉴权 private → 400 code=13009）。"""
    import requests

    rest = _AuthRest({})
    body = {"jsonrpc": "2.0", "error": {"code": code, "message": message, "data": {"reason": "x"}}}

    class _Resp:
        status_code = status

        def json(self):
            return body

        def raise_for_status(self):
            raise requests.exceptions.HTTPError(f"{status} Client Error", response=self)

    with patch.object(rest, "_session") as sess:
        sess.get.return_value = _Resp()
        try:
            rest._call("private/buy", {}, auth=True)
        except DeribitError as exc:
            return exc
    return None


class Http400RpcErrorTest(unittest.TestCase):
    """回归（2026-12 硬伤审查 #4）：旧实现先 raise_for_status，HTTP 400 的 JSON-RPC
    body 从未被解析——AuthError 在生产中永不抛出、拒单原因全部丢失；旧测试把
    raise_for_status mock 成空操作（假设 HTTP 200）因此一直绿。"""

    def test_http_400_auth_code_raises_auth_error(self) -> None:
        exc = _call_with_http_400(13009, "unauthorized")
        self.assertIsInstance(exc, AuthError)
        self.assertIn("13009", str(exc))

    def test_http_400_business_error_keeps_code_and_reason(self) -> None:
        exc = _call_with_http_400(10009, "not_enough_funds")
        self.assertIsInstance(exc, ApiError)
        self.assertNotIsInstance(exc, AuthError)
        self.assertIn("10009", str(exc))
        self.assertIn("not_enough_funds", str(exc))

    def test_http_400_rate_limit_is_transient(self) -> None:
        self.assertIsInstance(_call_with_http_400(10028, "too_many_requests"), TransientError)

    def test_http_5xx_stays_transient_even_with_json_body(self) -> None:
        exc = _call_with_http_400(10009, "not_enough_funds", status=502)
        self.assertIsInstance(exc, TransientError)



class _LandedPerpRest:
    """单步 Perp 计划桩：submit 行为可配，记录订单历史以供按 label 清扫。"""

    def __init__(self, *, mode: str):
        self.mode = mode
        self.pos_usd = 0.0
        self.history: list[dict] = []
        self.placed: list[dict] = []

    def private_get(self, method, params):
        import time as _time

        if method == "private/get_position":
            return {"size": self.pos_usd}
        if method in ("private/buy", "private/sell"):
            self.placed.append(params)
            now = int(_time.time() * 1000)
            if self.mode == "lost_response_then_cancel_race":
                # 订单已挂上、响应丢失；稍后撤单时恰好成交
                self.history.append({"order_id": "lost-1", "label": params["label"],
                                     "creation_timestamp": now, "order_state": "open",
                                     "filled_amount": 0.0, "direction": "sell"})
                raise TransientError("read timeout")
            # partial：限价单挂着，部分成交 30 USD 后超时被撤
            self.history.append({"order_id": "part-1", "label": params["label"],
                                 "creation_timestamp": now, "order_state": "open",
                                 "filled_amount": 30.0, "average_price": 100000.0,
                                 "direction": "sell"})
            self.pos_usd = -30.0
            return {"order": {"order_id": "part-1", "order_state": "open"}}
        if method == "private/get_open_orders_by_instrument":
            return [o for o in self.history if o["order_state"] == "open"]
        if method == "private/cancel":
            order = self.history[-1]
            if self.mode == "lost_response_then_cancel_race":
                order.update(order_state="filled", filled_amount=100.0, average_price=100000.0)
                self.pos_usd = -100.0
                raise ApiError("not_open_order")
            order["order_state"] = "cancelled"
            return {}
        if method == "private/get_order_state":
            order = next(o for o in self.history if o["order_id"] == params["order_id"])
            return dict(order)
        if method == "private/get_order_history_by_instrument":
            return [dict(o) for o in reversed(self.history)]
        raise RuntimeError(method)

    def public_get(self, method, params):
        return {"contract_size": 10, "settlement_currency": "BTC", "tick_size": 0.5}


class PerpLandedFillsTest(unittest.TestCase):
    """Perp 步骤失败时，已落地的真实成交必须进 confirmed_orders（否则 partial 的
    fills 账本与交易所不一致）。"""

    @staticmethod
    def _plan() -> dict:
        return {
            "instrument": "BTC-PERPETUAL",
            "target_contracts": -10.0,
            "steps": [{"action": "sell", "amount": 10.0, "reduce_only": False, "reason": "开仓"}],
        }

    def test_recovery_at_target_does_not_submit(self) -> None:
        rest = _ReversalPerpRest()
        rest.pos = -100.0  # -10 张
        note = _make_perp_executor(rest)._recover_reversal(self._plan(), "market", 0, confirmed_orders=[])
        self.assertIn("无需恢复", note)
        self.assertEqual(rest.placed, [])

    def test_recovery_position_read_failure_does_not_submit(self) -> None:
        rest = _ReversalPerpRest()
        with (
            patch.object(rest, "private_get", side_effect=RuntimeError("position unavailable")) as get,
            self.assertRaisesRegex(RuntimeError, "position unavailable"),
        ):
            _make_perp_executor(rest)._recover_reversal(self._plan(), "market", 0, confirmed_orders=[])
        get.assert_called_once_with("private/get_position", {"instrument_name": "BTC-PERPETUAL"})

    def test_recovery_submit_failure_reconciles_with_and_without_fills(self) -> None:
        class Rest(FakeDeribitRest):
            def private_get(self, method, params):
                if method == "private/sell":
                    self.placed.append(params["contracts"])
                    self.submitted_label = params["label"]
                    if self.landed:
                        self.order_history_by_instrument = [{
                            "order_id": "partial", "label": params["label"], "creation_timestamp": 10**14,
                            "order_state": "cancelled", "filled_amount": 30.0, "average_price": 100_000,
                        }]
                    raise TransientError("timeout")
                return super().private_get(method, params)

        for landed in (False, True):
            with self.subTest(landed=landed):
                rest = Rest(perp_position={"size": -40}, placed=[], landed=landed)
                orders = [{"order_id": "prior"}]
                with patch("deribit.perp.reconcile_after_transient", wraps=reconcile_after_transient) as reconcile:
                    note = _make_perp_executor(rest)._recover_reversal(self._plan(), "market", 0, confirmed_orders=orders)
                reconcile.assert_called_once_with(rest, instrument="BTC-PERPETUAL", label=rest.submitted_label)
                self.assertEqual(rest.placed, [6.0])  # 当前 -4 张，目标 -10 张
                self.assertIn("补偿下单也失败", note)
                self.assertNotIn("状态未知", note)
                self.assertEqual("已落地成交 1 笔" in note, landed)
                self.assertEqual([o["order_id"] for o in orders], ["prior", "partial"] if landed else ["prior"])
                if landed:
                    self.assertEqual((orders[-1]["direction"], orders[-1]["filled_amount"]), ("sell", 30.0))

    def test_recovery_direction_conflict_preserves_raw_fill_only(self) -> None:
        fill = {"order_id": "wrong", "order_state": "filled", "direction": "buy", "filled_amount": 100, "average_price": 100_000}
        rest = FakeDeribitRest()
        confirmed, unverified = [], []
        with patch.object(rest, "private_get", side_effect=[{"size": 0}, {"order": fill}]):
            note = _make_perp_executor(rest)._recover_reversal(
                self._plan(), "market", 0, confirmed_orders=confirmed, unverified_orders=unverified,
            )
        self.assertIn("方向矛盾", note)
        self.assertEqual(confirmed, [])
        self.assertEqual(unverified, [fill])

    def test_truncated_history_blocks_reversal_recovery(self) -> None:
        import time

        from deribit.perp import PerpExecutionError

        class Rest(_ReversalPerpRest):
            def private_get(self, method, params):
                if method == "private/get_order_history_by_instrument":
                    return [{"label": "manual", "creation_timestamp": int(time.time() * 1000)} for _ in range(20)]
                return super().private_get(method, params)

        rest = Rest()
        rest.pos = 0.0
        plan = dict(self._plan(), reversal_open=True)
        with self.assertRaisesRegex(PerpExecutionError, "订单状态未知.*截断"):
            _make_perp_executor(rest).execute_plan(plan, dry_run=False, order_type="market")
        self.assertEqual(rest.placed, [("private/sell", 10.0)])

    def test_lost_response_filled_during_cancel_race_counts_as_filled(self) -> None:
        rest = _LandedPerpRest(mode="lost_response_then_cancel_race")
        result = _make_perp_executor(rest).execute_plan(
            self._plan(), dry_run=False, order_type="market",
        )
        self.assertEqual([o["order_id"] for o in result["orders"]], ["lost-1"])
        self.assertEqual(result["orders"][0]["direction"], "sell")
        self.assertEqual(result["confirmed_contracts"], -10.0)

    def test_partial_fill_before_timeout_cancel_is_carried(self) -> None:
        from deribit.perp import PerpExecutionError

        rest = _LandedPerpRest(mode="partial")
        with self.assertRaises(PerpExecutionError) as ctx:
            _make_perp_executor(rest).execute_plan(
                self._plan(), dry_run=False, order_type="market",
            )
        orders = ctx.exception.confirmed_orders
        self.assertEqual([o["order_id"] for o in orders], ["part-1"])
        self.assertEqual(orders[0]["filled_amount"], 30.0)
        self.assertEqual(orders[0]["direction"], "sell")

if __name__ == "__main__":
    unittest.main()
