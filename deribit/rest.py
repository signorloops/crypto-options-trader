"""Deribit REST API 客户端。"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any
from urllib.parse import urlencode

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# 429 = 网关/限流层在撮合前拒收，对所有方法（含下单）按封顶 Retry-After 重试安全；
# 5xx/超时具有歧义（订单可能已生效），对有副作用请求绝不在传输层自动重试，交由调用方
# 按 TransientError + label 核对流程处理（审计 A-01）。
class _CappedRetry(Retry):
    """Retry that caps the honored Retry-After header (5s), so a 429 with a large
    Retry-After can't stall the process — and the execute/adopt-state lock — for
    minutes while holding the lock."""

    MAX_RETRY_AFTER_SECONDS = 5.0

    def get_retry_after(self, response):  # type: ignore[override]
        value = super().get_retry_after(response)
        if value is None:
            return None
        return min(float(value), self.MAX_RETRY_AFTER_SECONDS)


class _SideEffectRetry(_CappedRetry):
    """有副作用请求（下单/撤单/未知 private 接口）的传输层重试策略（审计 A-01）。

    urllib3 默认把 {413, 429, 503} 都放进 RETRY_AFTER_STATUS_CODES：即便 status_forcelist
    只含 429，respect_retry_after_header=True 仍会在 503 带 Retry-After 时隐式重发
    private/buy|sell。本类同时收窄 RETRY_AFTER_STATUS_CODES 与覆写 is_retry，仅允许
    HTTP 429（网关限流拒收、未到达撮合引擎，且遵循 5s 封顶的 Retry-After）重试；
    503（无论是否带 Retry-After）、413、其他 5xx 及 read/other/redirect 一律不重试，
    确保底层仅发送一次并抛给上层按 label 对账。
    """

    RETRY_AFTER_STATUS_CODES = frozenset({429})

    def is_retry(  # type: ignore[override]
        self,
        method: str,
        status_code: int,
        has_retry_after: bool = False,
    ) -> bool:
        if status_code != 429:
            return False
        return super().is_retry(method, status_code, has_retry_after=has_retry_after)


_READ_ONLY_RETRY = _CappedRetry(
    total=3,
    connect=3,
    read=2,
    other=0,
    backoff_factor=0.3,
    status_forcelist=frozenset({429, 502, 503, 504}),
    allowed_methods=frozenset({"GET", "HEAD"}),
    respect_retry_after_header=True,
)

_SIDE_EFFECT_RETRY = _SideEffectRetry(
    total=3,
    connect=3,
    # 读超时/other/redirect 具歧义（订单可能已被撮合），绝不在传输层自动重试——
    # 仅 429（网关限流未入撮合引擎）与 TCP 连接超时（尚未发出请求字节）安全可重试。
    read=0,
    redirect=0,
    other=0,
    backoff_factor=0.3,
    status_forcelist=frozenset({429}),
    allowed_methods=None,
    respect_retry_after_header=True,
)

# 兼容别名：指向最严格的有副作用重试策略（现有测试断言 _RETRY.read == 0, _RETRY.other == 0）。
_RETRY = _SIDE_EFFECT_RETRY

# 只读私有接口白名单（fail-closed：未列入白名单的 private/* 一律按有副作用处理，
# 覆盖 private/buy、private/sell、private/cancel、private/edit 及未来新增写接口）。
_READ_ONLY_PRIVATE_METHODS = frozenset({
    "private/get_account_summary",
    "private/get_open_orders_by_currency",
    "private/get_open_orders_by_instrument",
    "private/get_order_history_by_instrument",
    "private/get_order_state",
    "private/get_position",
    "private/get_positions",
    "private/get_user_trades_by_order",
    "private/simulate_portfolio",
})


def _is_read_only_method(method: str) -> bool:
    """判断 Deribit RPC 方法是否严格只读（公开查询或只读私有白名单）。"""
    return method.startswith("public/") or method in _READ_ONLY_PRIVATE_METHODS


class DeribitError(RuntimeError):
    """所有 Deribit 客户端错误的基类。

    子类 RuntimeError，保持既有 ``except RuntimeError`` 调用方兼容。
    """


class TransientError(DeribitError):
    """瞬时错误（5xx / 超时 / 网络 / 非 JSON 响应），重试或可成功。"""


class ApiError(DeribitError):
    """Deribit JSON-RPC 业务错误（HTTP 400/200 + error 对象）或意外的 4xx。"""


class AuthError(ApiError):
    """鉴权 / 权限错误（api_key / 签名 / 权限不足）。"""


# Deribit JSON-RPC 鉴权/权限错误码（以 docs.deribit.com/articles/errors.md 与
# ccxt deribit.py/deribit.ts 为准，两个来源逐字一致）：
#   10000=authorization_required, 13009=unauthorized, 13021=forbidden,
#   11042=permission_denied, 13004=invalid signature（签名错）, 13006=token 过期。
# 绝不混入 10009(not_enough_funds)/10028(too_many_requests)/10029(not_owner_of_order)
# ——前者是资金不足、后两者是限流与订单归属，归为 AuthError 会误导运维并放弃重试。
# message 匹配仅在 code 缺失时兜底（code 存在但未命中集合 → 视为可重试 ApiError）。
_AUTH_ERROR_CODES = frozenset({10000, 11042, 13004, 13006, 13009, 13021})

_AUTH_MARKERS = (
    "auth", "signature", "credential", "api key", "login",
    "permission", "authorized", "unauthorized",
)

# 可重试的 JSON-RPC 业务码：10028=too_many_requests（限流）、10040=retry、
# 10041=settlement_in_progress、10047=matching_engine_queue_full。这些请求未被
# 撮合引擎受理，按 TransientError 交给调用方对账/重试；下单路径会按 label 撤掉
# 可能落地的挂单（reconcile_after_transient），重试安全。
_TRANSIENT_ERROR_CODES = frozenset({10028, 10040, 10041, 10047})


def _rpc_error_from_response(response: Any) -> Any:
    """从 HTTP 错误响应体里取 JSON-RPC ``error`` 对象；取不到返回 None。

    Deribit HTTP 传输对**所有** JSON-RPC 业务错误（含鉴权 13009、参数 -32602、
    资金不足 10009）返回 HTTP 400 + JSON body，而不是 HTTP 200——实测
    （2026-12）。只看状态码会把错误码与原因全部丢成 "HTTP 400 Bad Request"。
    """
    if response is None:
        return None
    try:
        body = response.json()
    except (ValueError, AttributeError):
        return None
    if isinstance(body, dict) and "error" in body:
        return body["error"]
    return None


def _rpc_exception(err: Any, *, http_status: int | None = None) -> DeribitError:
    """JSON-RPC error 对象 → 分类后的异常（不抛出，由调用方 raise ... from）。

    优先按稳定错误码分类（审计 P1-10）；message 子串匹配仅在 code 缺失时
    兜底——瞬时错误的 message 恰好含 "unauthorized" 等词不应被误判为
    AuthError（那会放弃重试、中断整轮调仓）。
    """
    message = err.get("message", err) if isinstance(err, dict) else err
    code = err.get("code") if isinstance(err, dict) else None
    data = err.get("data") if isinstance(err, dict) else None
    detail = f"{message}" + (f" {data}" if data else "")
    where = f"HTTP {http_status}, " if http_status is not None else ""
    if code in _AUTH_ERROR_CODES:
        return AuthError(f"Deribit 鉴权错误 ({where}code={code}): {detail}")
    if code is None and any(marker in str(message).lower() for marker in _AUTH_MARKERS):
        return AuthError(f"Deribit 鉴权错误 ({where}code={code}): {detail}")
    if code in _TRANSIENT_ERROR_CODES:
        return TransientError(f"Deribit 瞬时错误 ({where}code={code}): {detail}")
    return ApiError(f"Deribit API 错误 ({where}code={code}): {detail}")


class DeribitRest:
    """Deribit JSON-RPC over HTTP。"""

    def __init__(
        self,
        host: str = "https://www.deribit.com",
        testnet: bool = False,
        api_key: str = "",
        api_secret: str = "",
        timeout: float = 30.0,
    ):
        from config.environment import effective_deribit_host

        self.base_url = effective_deribit_host(host, testnet=bool(testnet)) + "/api/v2"
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout = timeout
        self._session = requests.Session()
        readonly_adapter = HTTPAdapter(max_retries=_READ_ONLY_RETRY)
        self._session.mount("https://", readonly_adapter)
        self._session.mount("http://", readonly_adapter)

        self._side_effect_session = requests.Session()
        side_effect_adapter = HTTPAdapter(max_retries=_SIDE_EFFECT_RETRY)
        self._side_effect_session.mount("https://", side_effect_adapter)
        self._side_effect_session.mount("http://", side_effect_adapter)

    def public_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=False, read_only=_is_read_only_method(method))

    def private_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=True, read_only=_is_read_only_method(method))

    def private_mutate(self, method: str, params: dict | None = None) -> Any:
        """显式有副作用私有请求入口，始终走禁止歧义状态重试的传输通道。"""
        return self._call(method, params or {}, auth=True, read_only=False)

    def server_time_ms(self) -> float:
        """Deribit public/get_time 返回的服务器毫秒时间戳。"""
        result = self.public_get("public/get_time", {})
        try:
            return float(result)
        except (TypeError, ValueError):
            return 0.0

    def assert_clock_synced(self, *, max_drift_seconds: float = 30.0) -> None:
        """本地时钟与 Deribit 服务器对齐校验；偏差过大会让私有接口签名被拒，提前失败。

        默认 30s（小于 Deribit 常见 ~60s 签名窗口），为 RTT 留余量。
        服务器时间不可解析时 fail-closed：此前 server_time_ms 返回 0.0 会静默
        跳过校验，让时钟漂移的客户端带着会被拒的签名继续下单（审计 P1-8）。
        """
        try:
            server_ms = self.server_time_ms()
        except RuntimeError as exc:
            raise RuntimeError(f"无法获取 Deribit 服务器时间以校准时钟: {exc}") from exc
        if server_ms <= 0:
            raise RuntimeError(
                "Deribit 服务器时间不可解析（public/get_time 返回非正数），"
                "无法校准时钟——拒绝在时钟状态未知的情况下执行实盘操作"
            )
        drift_seconds = abs(time.time() * 1000.0 - server_ms) / 1000.0
        if drift_seconds > max_drift_seconds:
            raise RuntimeError(
                f"本地时钟与 Deribit 服务器相差 {drift_seconds:.1f}s（>{max_drift_seconds:g}s），"
                "私有接口签名会被拒；请校准系统时钟（NTP）后重试"
            )

    @staticmethod
    def _normalize_params(params: dict) -> dict:
        """Normalize values for a deterministic GET query string."""
        out = {}
        for k, v in params.items():
            if isinstance(v, bool):
                out[k] = str(v).lower()
            elif isinstance(v, (dict, list)):
                out[k] = json.dumps(v, separators=(",", ":"), sort_keys=True)
            else:
                out[k] = v
        return out

    def _call(
        self,
        method: str,
        params: dict,
        auth: bool,
        http_method: str = "GET",
        *,
        read_only: bool | None = None,
    ) -> Any:
        path = f"/api/v2/{method}"
        url = f"{self.base_url}/{method}"
        headers: dict[str, str] = {}
        body = ""
        if http_method == "GET":
            query_params = self._normalize_params(params)
            query = urlencode(sorted(query_params.items()))
            request_uri = f"{path}?{query}" if query else path
            request_url = f"{url}?{query}" if query else url
        else:
            request_uri = path
            request_url = url
            body = json.dumps(params, separators=(",", ":"), sort_keys=True)
            headers["Content-Type"] = "application/json"

        if auth:
            if not self.api_key or not self.api_secret:
                raise AuthError("Deribit 私有接口需要 api_key / api_secret")
            headers.update(self._auth_headers(http_method, request_uri, body))

        effective_read_only = (
            http_method.upper() == "GET"
            and (_is_read_only_method(method) if read_only is None else read_only)
        )
        session = (
            self._session
            if effective_read_only
            else (getattr(self, "_side_effect_session", None) or self._session)
        )

        try:
            if http_method == "GET":
                resp = session.get(request_url, headers=headers, timeout=self.timeout)
            else:
                resp = session.post(request_url, data=body, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
        except requests.exceptions.Timeout as exc:
            raise TransientError(f"Deribit 请求超时: {exc}") from exc
        except requests.exceptions.ConnectionError as exc:
            raise TransientError(f"Deribit 连接错误: {exc}") from exc
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            server_side = status is not None and 500 <= status < 600
            # Deribit 业务错误走 HTTP 400 + JSON-RPC body：先按 body 里的错误码分类，
            # 否则 AuthError / 限流码 / 拒单原因全部丢失（2026-12 实测，见 _rpc_error_from_response）。
            rpc_error = None if server_side else _rpc_error_from_response(exc.response)
            if rpc_error is not None:
                raise _rpc_exception(rpc_error, http_status=status) from exc
            # 5xx + 可重试的瞬时 4xx（408 请求超时 / 425 Too Early / 429 限流）视为瞬时；
            # 其余 4xx 是客户端请求错误，归为 ApiError（致命）。
            transient_statuses = {408, 425, 429}
            if status is not None and (server_side or status in transient_statuses):
                raise TransientError(f"Deribit HTTP {status}: {exc}") from exc
            raise ApiError(f"Deribit HTTP {status}: {exc}") from exc
        except (requests.RequestException, ValueError) as exc:
            raise TransientError(f"Deribit 传输错误: {exc}") from exc

        if not isinstance(payload, dict):
            raise TransientError("Deribit 响应不是 JSON object")

        if "error" in payload:
            # HTTP 200 + JSON-RPC error（代理/WebSocket 网关等路径）：与 HTTP 400 同一分类器。
            raise _rpc_exception(payload["error"])
        # 成功响应必须含 result 键；代理/captive portal 的 {"status":"ok"} 会变成 None，
        # 调用方迭代/点取时抛 TypeError，逃过所有 except RuntimeError 的 fail-closed。
        if "result" not in payload:
            raise TransientError("Deribit 响应缺少 result 字段")
        return payload["result"]

    def _auth_headers(self, method: str, uri: str, body: str = "") -> dict[str, str]:
        timestamp = int(time.time() * 1000)
        nonce = str(uuid.uuid4())
        sign_str = f"{timestamp}\n{nonce}\n{method.upper()}\n{uri}\n{body}\n"

        signature = hmac.new(
            self.api_secret.encode(),
            sign_str.encode(),
            hashlib.sha256,
        ).hexdigest()

        return {
            "Authorization": (
                f"deri-hmac-sha256 id={self.api_key},"
                f"ts={timestamp},nonce={nonce},sig={signature}"
            ),
        }
