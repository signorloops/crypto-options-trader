"""P1 回归：执行路径五项。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.rest import ApiError, AuthError, DeribitRest
from models.perp import InversePerpSpec

# ---------- P1-6: ApiError break 不再连累减仓腿 ----------

class _MultiLegRest:
    def __init__(self):
        self.placed = []
        self._fail_first_close = False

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
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return {"min_trade_amount": 0.1, "tick_size": 0.0005}
        return {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}


def _rebalancer(rest) -> OptionsRebalancer:
    r = OptionsRebalancer.__new__(OptionsRebalancer)
    r.rest = rest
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
    return r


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
        if method == "private/get_open_orders_by_instrument":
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
            except (AuthError, ApiError) as exc:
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
        self.assertEqual(self._call_with_error(10028, "too many requests"), "ApiError")
        # 10029=not_owner_of_order（合并自 test_p1_second_pass，取并集）
        self.assertEqual(self._call_with_error(10029, "not owner of order"), "ApiError")


if __name__ == "__main__":
    unittest.main()
