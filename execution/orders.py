"""Shared live-order confirmation helpers."""

from __future__ import annotations

import math
import time
from typing import Any

from execution.fills import normalize_order_id

TERMINAL_FAILURE_STATES = {"cancelled", "rejected"}

# 提交响应丢失后按 label 清扫成交时，只认提交前这么久之内创建的订单：覆盖本地与
# 交易所的时钟偏差（DeribitRest.assert_clock_synced 默认容忍 30s，这里留一倍余量），
# 同时排除更早运行留下的同名订单。
LABEL_SWEEP_SKEW_MS = 60_000


class OrderNotConfirmed(RuntimeError):
    """Order reached a known-clean terminal state (cancelled on timeout, or after
    persistent transient poll failures) but was not confirmed 'filled'.

    Distinct from a hard failure so callers can SKIP the leg instead of aborting
    the whole multi-leg rebalance — the 'filled or cancelled' contract is already
    satisfied (we cancelled). A RuntimeError subclass for back-compat with
    ``except RuntimeError`` callers that have not been updated.

    partial_fill: 取消前已成交的部分量（dict 或 None）。限价单部分成交后超时取消时，
    真实成交已落地（持仓已变），调用方必须记录以免权利金/entry_mark 丢失（审计 D4）。
    """

    def __init__(self, msg: str, *, partial_fill: dict | None = None) -> None:
        super().__init__(msg)
        self.partial_fill = partial_fill


class OrderStateUnknown(RuntimeError):
    """订单是否仍挂着、或成交了多少，无法确认（查询 / 撤单本身失败）。

    与 OrderNotConfirmed（「已干净撤单」，可安全跳过该腿）不同：这里「成交或
    取消」契约**未**被满足，或成交量未知。调用方必须中止本轮（拉下降风险屏障），
    落 partial，由轮末仓位核对 / 人工核对兜底（specs/tla/OrderLifecycle.tla
    FIX 分支的 UNKNOWN，F5/F6）。旧实现把这些情形当成「无挂单」或「零成交」：
    挂单成孤儿、成交漏记。RuntimeError 子类：未更新的 ``except RuntimeError``
    调用方仍按硬失败处理。
    """


def fill_average_price(order: dict) -> Any:
    """成交均价原样保留（复审 C3，与 deribit/executor.py::_record_fill 同口径）。

    交易所显式返回 ``average_price: null``（或无法解析的值）时保留 None / 原值，交给
    ``validate_fill_record`` 判为非法成交、走待人工核对；此前 ``float(x or 0.0)`` 把它
    归零，0 价成交能通过校验，紧急买回成本被低估。正成交缺少两个价格键也须核对。
    """
    raw = order.get("average_price", order.get("price"))
    if raw is None:
        try:
            filled = float(order.get("filled_amount", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            return None
        # 零成交（撤单前未成交）无均价可言：保持旧行为 0.0，不把干净撤单误判为可疑成交。
        return None if filled > 0.0 else 0.0
    if isinstance(raw, bool):
        return raw
    try:
        return float(raw)
    except (TypeError, ValueError, OverflowError):
        return raw


def strict_filled_amount(order: Any, *, order_id: Any = None) -> float:
    """解析交易所回包中的成交量；缺失、null、非数值、非有限或负数一律 OrderStateUnknown（审计 B-06）。

    旧实现 ``float(x or 0.0)`` 把缺失 / null 当成零成交，撤单后复查的异常回包
    就此被当成「干净撤单」，处理器跳过该腿继续其余腿。
    """
    if not isinstance(order, dict):
        raise OrderStateUnknown(f"订单 {order_id} 状态回包结构无效: {type(order).__name__}")
    raw = order.get("filled_amount")
    if raw is None or isinstance(raw, bool):
        raise OrderStateUnknown(f"订单 {order_id} 回包缺少有效 filled_amount: {raw!r}")
    try:
        amount = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise OrderStateUnknown(f"订单 {order_id} filled_amount 无法解析: {raw!r}") from exc
    if not math.isfinite(amount) or amount < 0.0:
        raise OrderStateUnknown(f"订单 {order_id} filled_amount 非法: {raw!r}")
    return amount


# 撤单成功后复查允许的终态。filled 出现在撤单与成交竞态中（cancel 返回成功但订单已成交），
# 成交量照常记录；open / untriggered / 空值等非终态都说明撤单未被证实（审计 B-06）。
_POST_CANCEL_STATES = {"cancelled", "filled", "rejected"}


def _capture_partial_fill(rest, order_id: Any) -> dict | None:
    """撤单成功后取最终订单状态，提取已成交部分量。

    查询失败抛 OrderStateUnknown：返回 None 会被调用方当成零成交跳过，
    撤单前的部分成交就此漏记（F5）。复查得到非终态（open 等）、结构错误或
    成交量缺失 / 非法同样抛 OrderStateUnknown：撤单未被证实，订单可能仍挂着，
    调用方必须中止本轮而不是跳过该腿（审计 B-06）。
    """
    try:
        st = rest.private_get("private/get_order_state", {"order_id": order_id})
    except RuntimeError as exc:
        raise OrderStateUnknown(f"订单 {order_id} 已撤单，但成交量查询失败: {exc}") from exc
    if not isinstance(st, dict):
        raise OrderStateUnknown(f"订单 {order_id} 撤单后状态回包结构无效: {st!r}")
    state = str(st.get("order_state") or "").strip().lower()
    if state not in _POST_CANCEL_STATES:
        raise OrderStateUnknown(
            f"订单 {order_id} 撤单后复查状态为 {state or '空'}，未证实已撤销，可能仍挂着"
        )
    amount = strict_filled_amount(st, order_id=order_id)
    return {
        "order_id": normalize_order_id(order_id),
        "order_state": state,
        "filled_amount": amount,
        "average_price": fill_average_price(st),
    }


def _terminal_failure(order_id: Any, state: str, order: dict) -> Exception:
    """终态 cancelled/rejected：有部分成交 → OrderNotConfirmed 携带 partial_fill。

    市价单部分成交后剩余被撤 / MMP 撤单都会直接落到终态 cancelled：真实成交
    已落地（持仓已变），必须让调用方记录（审计 D4 同族），否则权利金/entry_mark
    漏记、开仓腿还被判 ABORTED 中止整轮。字段格式与 _capture_partial_fill 一致。

    零成交：cancelled 是干净终态（交易所侧撤单如 MMP、撤单竞态中先被撤），
    「成交或取消」契约已满足，返回不带成交的 OrderNotConfirmed，调用方跳过
    该腿而不是中止整轮；rejected 仍是普通 RuntimeError（下单被拒，按硬失败处理）。
    """
    try:
        amount = strict_filled_amount(order, order_id=order_id)
    except OrderStateUnknown as exc:
        # 终态回包缺成交量：成交多少未知，不能按零成交干净跳过（审计 B-06）
        return exc
    if amount <= 0.0:
        if state == "cancelled":
            return OrderNotConfirmed(f"订单 {order_id} 状态为 {state}（零成交）")
        return RuntimeError(f"订单 {order_id} 状态为 {state}")
    return OrderNotConfirmed(
        f"订单 {order_id} 状态为 {state}（已部分成交 {amount:g}）",
        partial_fill={
            "order_id": normalize_order_id(order_id),
            "order_state": str(order.get("order_state", state)),
            "filled_amount": amount,
            "average_price": fill_average_price(order),
        },
    )


def _try_cancel(rest, order_id: Any) -> dict | None:
    """Cancel an order; resolve the cancel-vs-fill race instead of aborting blindly.

    返回 None = 撤单成功（调用方按「已取消」处理）；返回 dict = 撤单失败但复查
    发现订单已进入终态（filled / cancelled / rejected），调用方据此按成交或终态
    处理。

    竞态（2026-12 硬伤审查 #5）：限价单恰在超时撤单前成交时，Deribit 对已成交
    订单的 cancel 返回错误（not_open_order）。旧实现把它当作「订单可能仍挂着」
    的不可恢复错误抛出 → 该腿记为硬失败、**成交不入账**，权利金永久丢失，次日
    还会因策略状态不认识这条腿而把它买回。现撤单失败后先 get_order_state 复查：
    已终态 → 返回订单；仍 open / 复查也失败 → 才是真正不可恢复，抛
    OrderStateUnknown（「自动取消失败」）——订单可能仍挂着，调用方须中止本轮。
    """
    try:
        rest.private_get("private/cancel", {"order_id": order_id})
        return None
    except RuntimeError as exc:
        try:
            current = rest.private_get("private/get_order_state", {"order_id": order_id}) or {}
        except RuntimeError:
            current = {}
        state = str(current.get("order_state", "")).lower() if isinstance(current, dict) else ""
        if state == "filled" or state in TERMINAL_FAILURE_STATES:
            return current
        raise OrderStateUnknown(f"订单 {order_id} 自动取消失败: {exc}") from exc


def _resolved_after_cancel(order_id: Any, resolved: dict) -> dict:
    """撤单竞态复查得到终态订单：filled → 返回成交；cancelled/rejected → 按终态抛出。"""
    state = str(resolved.get("order_state", "")).lower()
    if state == "filled":
        return resolved
    raise _terminal_failure(order_id, state, resolved)


def reconcile_after_transient(
    rest,
    *,
    instrument: str,
    order_id: Any = None,
    label: str | None = None,
) -> list[str]:
    """Reconcile after an ambiguous TransientError on submit.

    A read timeout / 5xx on submit means the order may have landed without us
    capturing an order_id. Honor the 'limit orders must reach filled or cancelled'
    contract: if order_id is known, cancel it directly; otherwise scan open orders
    for the instrument and cancel any matching our deterministic order label.

    Returns the order_ids it cancelled (or found already terminal). Raises
    OrderStateUnknown when the contract cannot be established: the open-order
    lookup failed (旧实现当成「无挂单」), or a cancel failed and the re-check
    could not show the order is no longer live (旧实现静默吞掉) — F6.
    """
    targets: list[str] = []
    missing_id = False
    if oid := normalize_order_id(order_id):
        targets.append(oid)
    if label:
        try:
            open_orders = rest.private_get(
                "private/get_open_orders_by_instrument",
                {"instrument_name": instrument},
            )
        except RuntimeError as exc:
            raise OrderStateUnknown(
                f"{instrument} 挂单查询失败，无法确认 label={label} 的订单是否仍挂着: {exc}"
            ) from exc
        if not isinstance(open_orders, list):
            # null / 错误结构不能证明「无挂单」（审计 B-06）
            raise OrderStateUnknown(
                f"{instrument} 挂单查询回包无效（{type(open_orders).__name__}），无法确认 label={label} 的订单已清理"
            )
        for order in open_orders:
            if isinstance(order, dict) and order.get("label") == label:
                oid = normalize_order_id(order.get("order_id"))
                if not oid:
                    missing_id = True
                elif oid not in targets:
                    targets.append(oid)
    cancelled: list[str] = []
    for oid in targets:
        _try_cancel(rest, oid)  # 撤单失败且订单仍可能挂着 → OrderStateUnknown
        cancelled.append(oid)
    if missing_id:
        raise OrderStateUnknown(f"{instrument} 存在 label={label} 的挂单缺少有效订单号，无法确认撤单")
    return cancelled


def _history_fills(
    rest,
    *,
    instrument: str,
    matches,
    desc: str,
    since_ms: int,
    check_truncation: bool,
    count: int = 20,
    include_direction_label: bool = False,
) -> list[dict]:
    """订单历史清扫的唯一实现：返回 since_ms 之后、``matches(label)`` 为真且已成交的订单。

    check_truncation：满页时须有记录早于 since_ms，否则无法证明窗口完整，抛 OrderStateUnknown。
    include_direction_label：仅采纳核对需要额外字段，单腿清扫保持原成交格式。
    """
    try:
        history = rest.private_get(
            "private/get_order_history_by_instrument",
            {"instrument_name": instrument, "count": count},
        )
    except RuntimeError as exc:
        raise OrderStateUnknown(f"{instrument} 订单历史查询失败，{desc} 成交未知: {exc}") from exc
    if not isinstance(history, list):
        # null / 错误结构不能证明「无成交」（审计 B-06）
        raise OrderStateUnknown(
            f"{instrument} 订单历史回包无效（{type(history).__name__}），{desc} 成交未知"
        )
    fills: list[dict] = []
    oldest_ms: int | None = None
    full_page = check_truncation and len(history) >= count
    # 交易所历史从新到旧，按成交账本的追加顺序返回，供后续 FIFO 核销。
    for order in reversed(history):
        if not isinstance(order, dict):
            raise OrderStateUnknown(f"{instrument} 订单历史含非对象条目，{desc} 成交未知")
        if full_page:
            try:
                row_ms = int(order.get("creation_timestamp"))
            except (TypeError, ValueError, OverflowError):
                row_ms = None
            if row_ms is not None:
                oldest_ms = row_ms if oldest_ms is None else min(oldest_ms, row_ms)
        if not matches(order.get("label")):
            continue
        raw_ts = order.get("creation_timestamp")
        try:
            created_ms = int(raw_ts)
        except (TypeError, ValueError, OverflowError) as exc:
            # 同名订单缺创建时间：无法区分本轮与更早运行，宁可未知也不当作旧单丢弃
            raise OrderStateUnknown(
                f"{instrument} {desc} 的历史订单缺少有效 creation_timestamp: {raw_ts!r}"
            ) from exc
        if created_ms < since_ms:
            continue
        amount = strict_filled_amount(order, order_id=order.get("order_id"))
        if amount <= 0.0:
            continue
        fill = {
            "order_id": normalize_order_id(order.get("order_id")),
            "order_state": str(order.get("order_state", "")),
            "filled_amount": amount,
            "average_price": fill_average_price(order),
        }
        if include_direction_label:
            # 采纳核对需要原始方向与 label 才能列出缺口；单腿清扫的方向由已知下单步骤给定。
            fill.update(direction=order.get("direction"), label=order.get("label"))
        fills.append(fill)
    if full_page and (oldest_ms is None or oldest_ms >= since_ms):
        raise OrderStateUnknown(
            f"{instrument} 订单历史回包已满 {count} 条且未覆盖到 {since_ms}，{desc} 的成交可能被截断"
        )
    return fills


def fills_by_label(
    rest,
    *,
    instrument: str,
    label: str,
    since_ms: int,
) -> list[dict]:
    """按 label 取本腿在 since_ms 之后已有成交的订单（提交响应丢失后的成交清扫）。

    可成交限价（ask×(1+offset)）常在提交瞬间成交：响应丢失时订单已不在挂单里，
    reconcile_after_transient 找不到它，旧实现记零成交跳过——权利金漏记（F5）。
    label 是确定性的（同合约 / 方向 / 数量 / 目标），since_ms 排除更早运行的同名订单。
    查询失败或历史可能截断时抛 OrderStateUnknown。返回字段与 _capture_partial_fill 一致。
    """
    return _history_fills(
        rest, instrument=instrument, matches=lambda value: value == label,
        desc=f"label={label}", since_ms=since_ms, check_truncation=True,
    )


def fills_by_label_prefix(
    rest,
    *,
    instrument: str,
    label_prefix: str,
    since_ms: int,
    count: int = 20,
) -> list[dict]:
    """本系统（label 以 ``<prefix>-`` 开头）在 since_ms 之后于该合约已成交的全部订单（审计 B-07）。

    供 ``--adopt-state`` 核对未闭合执行意图的成交缺口：覆盖同轮全部步骤（含永续反转补偿单、
    内部重新规划的期权腿），不依赖逐条重算 label。回包装满且未覆盖到 since_ms 时抛
    OrderStateUnknown（无法证明窗口内订单已列全）。count 沿用单腿清扫已在用的 20：日频
    策略每合约每轮至多数笔订单，截断即 fail-closed，由人工核对后手工确认。
    """
    head = f"{str(label_prefix)[:24]}-"
    return _history_fills(
        rest, instrument=instrument,
        matches=lambda value: isinstance(value, str) and value.startswith(head),
        desc=f"label 前缀 {head}", since_ms=since_ms, count=count,
        check_truncation=True, include_direction_label=True,
    )


def wait_for_order_fill(
    rest,
    result: dict[str, Any] | None,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    cancel_on_timeout: bool = True,
    poll_error_retries: int = 3,
) -> dict[str, Any]:
    """Wait until an accepted Deribit order is filled or fail closed.

    Honors the 'filled or cancelled' contract: on timeout the order is cancelled
    then OrderNotConfirmed is raised; transient get_order_state failures are
    retried a bounded number of times and, if persistent, the order is cancelled
    then OrderNotConfirmed is raised. A failed cancel (order may still be live)
    or a failed post-cancel fill lookup raises OrderStateUnknown.
    """
    order = result.get("order") if isinstance(result, dict) else None
    order_id = order.get("order_id") if isinstance(order, dict) else None
    if not normalize_order_id(order_id):
        raise OrderStateUnknown("Deribit 下单响应缺少 order_id 或格式无效")

    state = str(order.get("order_state", "")).lower()
    if state == "filled":
        return order
    if state in TERMINAL_FAILURE_STATES:
        raise _terminal_failure(order_id, state, order)

    deadline = time.monotonic() + max(timeout_seconds, 0.0)
    poll_errors = 0
    while time.monotonic() < deadline:
        if poll_interval_seconds > 0:
            time.sleep(poll_interval_seconds)
        try:
            current = rest.private_get("private/get_order_state", {"order_id": order_id})
        except RuntimeError as exc:
            # 轮询本身瞬时失败：订单状态未知。重试若干次；持续失败则主动取消
            # （我们持有 order_id）以满足「成交或取消」，再以 OrderNotConfirmed 上抛。
            poll_errors += 1
            if poll_errors >= poll_error_retries:
                resolved = _try_cancel(rest, order_id)
                if resolved is not None:
                    return _resolved_after_cancel(order_id, resolved)
                raise OrderNotConfirmed(
                    f"订单 {order_id} 轮询连续 {poll_errors} 次失败，已尝试取消；成交状态未确认",
                    partial_fill=_capture_partial_fill(rest, order_id),
                ) from exc
            continue
        poll_errors = 0
        state = str((current or {}).get("order_state", "")).lower()
        if state == "filled":
            return current
        if state in TERMINAL_FAILURE_STATES:
            raise _terminal_failure(order_id, state, current or {})

    if not cancel_on_timeout:
        # 未撤单：订单仍可能挂着，「成交或取消」契约未满足，不能当作干净未成交（审计 B-06）
        raise OrderStateUnknown(f"订单 {order_id} 在 {timeout_seconds:g}s 内未成交且未撤单，可能仍挂着")
    resolved = _try_cancel(rest, order_id)
    if resolved is not None:
        return _resolved_after_cancel(order_id, resolved)
    raise OrderNotConfirmed(
        f"订单 {order_id} 在 {timeout_seconds:g}s 内未成交",
        partial_fill=_capture_partial_fill(rest, order_id),
    )
