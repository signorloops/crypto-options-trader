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


# 429 = 被限流，请求未到达撮合引擎，对所有方法（含下单）重试都安全；
# 5xx/超时具有歧义（订单可能已生效），不在此自动重试，交由调用方按 TransientError 处理。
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


_RETRY = _CappedRetry(
    total=3,
    backoff_factor=0.3,
    status_forcelist=[429],
    allowed_methods=None,
    respect_retry_after_header=True,
    # 读超时/other 错误具歧义（订单可能已被撮合），绝不在传输层自动重试——
    # 否则会对非幂等的下单 GET（private/buy|sell）重发导致重复成交/孤儿挂单。
    # 仅 429（未到撮合引擎）与连接错误（未到达服务端）在此重试是安全的。
    read=0,
    other=0,
)


class DeribitError(RuntimeError):
    """所有 Deribit 客户端错误的基类。

    子类 RuntimeError，保持既有 ``except RuntimeError`` 调用方兼容。
    """


class TransientError(DeribitError):
    """瞬时错误（5xx / 超时 / 网络 / 非 JSON 响应），重试或可成功。"""


class ApiError(DeribitError):
    """Deribit JSON-RPC 业务错误（HTTP 200 + error 对象）或意外的 4xx。"""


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
        if testnet:
            host = "https://test.deribit.com"
        self.base_url = host.rstrip("/") + "/api/v2"
        self.api_key = api_key
        self.api_secret = api_secret
        self.timeout = timeout
        self._session = requests.Session()
        adapter = HTTPAdapter(max_retries=_RETRY)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def public_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=False)

    def private_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=True)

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

        try:
            if http_method == "GET":
                resp = self._session.get(request_url, headers=headers, timeout=self.timeout)
            else:
                resp = self._session.post(request_url, data=body, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
        except requests.exceptions.Timeout as exc:
            raise TransientError(f"Deribit 请求超时: {exc}") from exc
        except requests.exceptions.ConnectionError as exc:
            raise TransientError(f"Deribit 连接错误: {exc}") from exc
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            # 5xx + 可重试的瞬时 4xx（408 请求超时 / 425 Too Early / 429 限流）视为瞬时；
            # 其余 4xx 是客户端请求错误，归为 ApiError（致命）。
            transient_statuses = {408, 425, 429}
            if status is not None and (500 <= status < 600 or status in transient_statuses):
                raise TransientError(f"Deribit HTTP {status}: {exc}") from exc
            raise ApiError(f"Deribit HTTP {status}: {exc}") from exc
        except (requests.RequestException, ValueError) as exc:
            raise TransientError(f"Deribit 传输错误: {exc}") from exc

        if not isinstance(payload, dict):
            raise TransientError("Deribit 响应不是 JSON object")

        if "error" in payload:
            err = payload["error"]
            message = err.get("message", err) if isinstance(err, dict) else err
            code = err.get("code") if isinstance(err, dict) else None
            # Deribit 鉴权/权限错误以 HTTP 200 + JSON-RPC error 返回，需在此识别。
            # 优先按稳定错误码分类（审计 P1-10）；message 子串匹配仅在 code 缺失时
            # 兜底——瞬时错误的 message 恰好含 "unauthorized" 等词不应被误判为
            # AuthError（那会放弃重试、中断整轮调仓）。
            if code in _AUTH_ERROR_CODES:
                raise AuthError(f"Deribit 鉴权错误 (code={code}): {message}")
            if code is None and any(marker in str(message).lower() for marker in _AUTH_MARKERS):
                raise AuthError(f"Deribit 鉴权错误 (code={code}): {message}")
            raise ApiError(f"Deribit API 错误 (code={code}): {message}")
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
