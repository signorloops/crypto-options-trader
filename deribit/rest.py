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

    def public_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=False)

    def private_get(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=True)

    def private_post(self, method: str, params: dict | None = None) -> Any:
        return self._call(method, params or {}, auth=True, http_method="POST")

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
                raise RuntimeError("Deribit 私有接口需要 api_key / api_secret")
            headers.update(self._auth_headers(http_method, request_uri, body))

        try:
            if http_method == "GET":
                resp = self._session.get(request_url, headers=headers, timeout=self.timeout)
            else:
                resp = self._session.post(request_url, data=body, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(f"Deribit HTTP error: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("Deribit HTTP error: 响应不是 JSON object")
        if "error" in payload:
            err = payload["error"]
            message = err.get("message", err) if isinstance(err, dict) else err
            raise RuntimeError(f"Deribit API error: {message}")
        return payload.get("result")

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
