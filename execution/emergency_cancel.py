"""按本策略 label 清理期权与永续挂单，不提交交易，不修改持仓或策略账本。"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from config.environment import live_environment
from deribit.executor import OptionsRebalancer
from execution.environment import emergency_cancel_journal_path
from execution.fills import normalize_order_id
from execution.live_state import json_safe_evidence
from execution.orders import strict_filled_amount
from io_durability import durable_append_line
from models.option_math import expiry_date, parse_option_symbol

logger = logging.getLogger(__name__)


def effective_cancel_prefix(cfg: dict, *, warn: bool = True) -> str:
    prefix = cfg.get("execution", {}).get("order_label_prefix")
    if not isinstance(prefix, str) or not prefix[:24].strip():
        raise ValueError("execution.order_label_prefix 无效，拒绝撤单")
    if warn and len(prefix) > 24:
        logger.warning("order_label_prefix 超过 24 字符，截断后生效前缀为 %r，请核对是否与其他策略重名", prefix[:24])
    return prefix[:24]


def _matches_instrument(client: OptionsRebalancer, symbol: str, *, is_perp: bool) -> bool:
    if is_perp:
        return symbol == client.perp_symbol
    option = parse_option_symbol(symbol)
    if option is None:
        # 其他期货、永续不在期权撤单范围内。无法识别的合约名交人工核对。
        underlying, _, delivery = symbol.partition("-")
        if not underlying or not delivery:
            raise ValueError("合约名无效")
        if delivery != "PERPETUAL":
            expiry_date(delivery)
        return False
    expiry_date(option.expiry_str)
    return option.underlying == client.currency


def _matching_orders(client: OptionsRebalancer) -> tuple[list[dict], list[dict]]:
    # 与 make_order_label、fills_by_label_prefix 一致，避免 cot 匹配 cot2。
    head = client.order_label_prefix + "-"
    options = client.get_open_orders()
    perps = client.rest.private_get(
        "private/get_open_orders_by_instrument", {"instrument_name": client.perp_symbol},
    )
    if not isinstance(perps, list):
        raise RuntimeError("永续挂单响应无效")
    matches = {}
    unhandled = []
    seen = set()
    for rows, is_perp in ((options, False), (perps, True)):
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("挂单记录无效")
            label = row.get("label")
            if not isinstance(label, str) or not label.startswith(head):
                continue
            oid = normalize_order_id(row.get("order_id"))
            state = row.get("order_state")
            symbol = row.get("instrument_name")
            order = {"order_id": oid, "instrument_name": symbol, "label": label}
            if not oid:
                reason = "无效订单 ID"
            elif oid in seen:
                # 同一个 ID 对应多行时，连首次记录也不能安全撤销。
                matches.pop(oid, None)
                reason = "重复订单 ID"
            else:
                seen.add(oid)
                if state in ("filled", "cancelled", "rejected"):
                    continue
                if state != "open":
                    reason = "未确认 open 状态"
                elif not isinstance(symbol, str) or not symbol.strip():
                    reason = "缺失合约名"
                else:
                    try:
                        if not _matches_instrument(client, symbol, is_perp=is_perp):
                            continue
                    except ValueError:
                        reason = "非法合约名或到期日"
                    else:
                        reason = ""
            if reason:
                issue = dict(order, order_id=oid or row.get("order_id"), order_state=state, reason=reason)
                logger.error("未处理匹配挂单 %r，请人工核对", issue)
                unhandled.append(issue)
            else:
                matches[oid] = order
    return list(matches.values()), unhandled


def _cancel_and_verify(client: OptionsRebalancer, oid: str) -> tuple[bool, dict]:
    """撤单请求异常也要查询最终成交量。仅保留核对字段，避免记录异常中的敏感信息。"""
    details = {}
    cancel_amount: float | None = None
    try:
        receipt = client.rest.private_get("private/cancel", {"order_id": oid})
        if not isinstance(receipt, dict) or normalize_order_id(receipt.get("order_id")) != oid:
            raise ValueError("撤单回包订单 ID 不符")
        details["cancel_state"] = receipt.get("order_state")
        details["cancel_filled_amount"] = receipt.get("filled_amount")
        cancel_amount = strict_filled_amount(receipt, order_id=oid)
        details["cancel_filled_amount"] = cancel_amount
        if details["cancel_state"] != "cancelled":
            raise ValueError("撤单回包未确认")
    except Exception as exc:
        details["error"] = type(exc).__name__

    try:
        result = client.rest.private_get("private/get_order_state", {"order_id": oid})
        if not isinstance(result, dict) or normalize_order_id(result.get("order_id")) != oid:
            raise ValueError("复核回包订单 ID 不符")
        details["order_state"] = result.get("order_state")
        details["filled_amount"] = result.get("filled_amount")
        amount = strict_filled_amount(result, order_id=oid)
    except Exception as exc:
        details["state_error"] = type(exc).__name__
        return False, details

    details["filled_amount"] = amount
    if "error" in details or details["order_state"] != "cancelled":
        return False, details
    if cancel_amount is None or abs(cancel_amount - amount) > 1e-12:
        details["mismatch"] = "filled_amount"
        return False, details
    details["partial_fill"] = amount > 0
    return True, details


def cancel_open_orders(cfg: dict, *, dry_run: bool) -> int:
    """由 CLI 完成环境核对、确认及写命令双锁。只处理首次快照，复查不追撤新单。"""
    prefix = effective_cancel_prefix(cfg, warn=False)
    client = OptionsRebalancer(cfg)
    if client.order_label_prefix != prefix:
        raise ValueError("撤单前缀与交易前缀不匹配")
    if client.perp_symbol != f"{client.currency}-PERPETUAL":
        raise ValueError("永续合约与账户币种不匹配")
    env = live_environment(cfg)
    audit_path = emergency_cancel_journal_path()

    def audit(event: str, **details) -> None:
        record = {"at": datetime.now(UTC).isoformat(), **env.as_dict(), "prefix": prefix, "event": event, **details}
        durable_append_line(audit_path, json.dumps(json_safe_evidence(record), ensure_ascii=False, allow_nan=False))

    orders, unhandled = _matching_orders(client)
    failed = bool(unhandled)
    logger.info("%s匹配策略挂单 %d 笔", "预览：" if dry_run else "", len(orders))
    for order in orders:
        logger.info("匹配挂单 %s", json.dumps(order))
    if dry_run:
        return int(failed)

    audit("snapshot", count=len(orders), unhandled=unhandled)
    if not orders:
        return int(failed)
    for order in orders:
        oid = order["order_id"]
        audit("attempt", **order)
        confirmed, details = _cancel_and_verify(client, oid)
        if not confirmed:
            failed = True
            audit("unconfirmed", **order, **details)
            logger.error("撤单 %r 未确认（%r），请核对成交与持仓", oid, details)
        else:
            audit("cancelled", **order, **details)
            logger.info("已撤 %r，累计成交 %r", oid, details["filled_amount"])

    try:
        remaining, unhandled = _matching_orders(client)
    except Exception as exc:
        audit("recheck_error", error=type(exc).__name__)
        logger.error("撤单后挂单复查失败（%s），请人工核对", type(exc).__name__)
        return 1
    audit("recheck", remaining=remaining, unhandled=unhandled)
    if remaining:
        logger.error("仍有策略挂单，请人工核对 %s", json.dumps(remaining))
    return int(failed or bool(remaining) or bool(unhandled))
