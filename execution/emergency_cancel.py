"""按本策略 label 清理期权与永续挂单，不提交交易，不修改持仓或策略账本。"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from config.environment import live_environment
from deribit.executor import OptionsRebalancer
from execution.live_state import default_state_path
from execution.lock import mark_live_lock_history
from io_durability import durable_append_line
from models.option_math import parse_option_symbol

logger = logging.getLogger(__name__)


def _matching_orders(client: OptionsRebalancer) -> list[dict]:
    # 与 make_order_label、fills_by_label_prefix 一致，避免 cot 匹配 cot2。
    head = client.order_label_prefix + "-"
    options = client.get_open_orders()
    perps = client.rest.private_get(
        "private/get_open_orders_by_instrument", {"instrument_name": client.perp_symbol},
    )
    if not isinstance(perps, list):
        raise RuntimeError("永续挂单响应无效")
    matches = []
    seen = set()
    for rows, is_perp in ((options, False), (perps, True)):
        for row in rows:
            if not isinstance(row, dict):
                raise RuntimeError("挂单记录无效")
            oid = row.get("order_id")
            if not isinstance(oid, str) or not oid.strip() or oid in seen:
                raise RuntimeError("挂单 ID 无效或重复，无法安全确认订单归属")
            seen.add(oid)
            label = row.get("label")
            if not isinstance(label, str) or not label.startswith(head):
                continue
            if row.get("order_state") in ("filled", "cancelled", "rejected"):
                continue
            if row.get("order_state") != "open":
                raise RuntimeError(f"匹配挂单 {oid!r} 状态未知，请人工核对")
            symbol = row.get("instrument_name")
            if not isinstance(symbol, str) or not symbol:
                raise RuntimeError("匹配挂单缺失合约名")
            if is_perp:
                if symbol != client.perp_symbol:
                    continue
            else:
                option = parse_option_symbol(symbol)
                if not option or option.underlying != client.currency:
                    continue
            matches.append({"order_id": oid, "instrument_name": symbol, "label": label})
    return matches


def cancel_open_orders(cfg: dict, *, dry_run: bool) -> int:
    """由 CLI 完成环境核对、确认及写命令双锁。只处理首次快照，复查不追撤新单。"""
    prefix = cfg["execution"].get("order_label_prefix")
    if not isinstance(prefix, str) or not prefix[:24].strip():
        raise ValueError("execution.order_label_prefix 无效，拒绝撤单")
    client = OptionsRebalancer(cfg)
    if client.perp_symbol != f"{client.currency}-PERPETUAL":
        raise ValueError("永续合约与账户币种不匹配")
    env = live_environment(cfg)
    audit_path = default_state_path().with_name("emergency_cancel.jsonl")

    def audit(event: str, **details) -> None:
        record = {"at": datetime.now(UTC).isoformat(), **env.as_dict(), "prefix": client.order_label_prefix, "event": event, **details}
        durable_append_line(audit_path, json.dumps(record))

    orders = _matching_orders(client)
    logger.info("%s匹配策略挂单 %d 笔", "预览：" if dry_run else "", len(orders))
    for order in orders:
        logger.info("匹配挂单 %s", json.dumps(order))
    if dry_run:
        return 0

    audit("snapshot", count=len(orders))
    if not orders:
        return 0
    mark_live_lock_history()
    failed = False
    for order in orders:
        oid = order["order_id"]
        audit("attempt", **order)
        try:
            result = client.rest.private_get("private/cancel", {"order_id": oid})
            if not isinstance(result, dict) or result.get("order_id") != oid or result.get("order_state") != "cancelled":
                raise RuntimeError("撤单回包未确认")
        except Exception as exc:
            # 可能在撤单前已成交，不能把复查挂单消失视为撤单成功，也不自动反向交易。
            failed = True
            audit("unconfirmed", **order, error=type(exc).__name__)
            logger.error("撤单 %r 未确认（%s），请核对成交与持仓", oid, type(exc).__name__)
        else:
            audit("cancelled", **order, filled_amount=result.get("filled_amount"))
            logger.info("已撤 %r，累计成交 %r", oid, result.get("filled_amount"))

    remaining = _matching_orders(client)
    audit("recheck", remaining=remaining)
    if remaining:
        logger.error("仍有策略挂单，请人工核对 %s", json.dumps(remaining))
    return int(failed or bool(remaining))
