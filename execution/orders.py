"""Shared live-order confirmation helpers."""

from __future__ import annotations

import time
from typing import Any

TERMINAL_FAILURE_STATES = {"cancelled", "rejected"}


def wait_for_order_fill(
    rest,
    result: dict[str, Any] | None,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    cancel_on_timeout: bool = True,
) -> dict[str, Any]:
    """Wait until an accepted Deribit order is filled or fail closed."""
    order = (result or {}).get("order") or {}
    order_id = order.get("order_id")
    if not order_id:
        raise RuntimeError("Deribit 下单响应缺少 order_id")

    state = str(order.get("order_state", "")).lower()
    if state == "filled":
        return order
    if state in TERMINAL_FAILURE_STATES:
        raise RuntimeError(f"订单 {order_id} 状态为 {state}")

    deadline = time.monotonic() + max(timeout_seconds, 0.0)
    while time.monotonic() < deadline:
        if poll_interval_seconds > 0:
            time.sleep(poll_interval_seconds)
        current = rest.private_get("private/get_order_state", {"order_id": order_id})
        state = str((current or {}).get("order_state", "")).lower()
        if state == "filled":
            return current
        if state in TERMINAL_FAILURE_STATES:
            raise RuntimeError(f"订单 {order_id} 状态为 {state}")

    if cancel_on_timeout:
        try:
            rest.private_get("private/cancel", {"order_id": order_id})
        except RuntimeError as exc:
            raise RuntimeError(
                f"订单 {order_id} 在 {timeout_seconds:g}s 内未成交，且自动取消失败: {exc}"
            ) from exc
    raise RuntimeError(f"订单 {order_id} 在 {timeout_seconds:g}s 内未成交")
