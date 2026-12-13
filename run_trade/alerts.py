"""盘中风控巡检的 webhook 告警发送（通用 / 飞书 / Telegram）。

未配置 webhook_url 时完全静默不发请求；发送失败只记录脱敏错误，不影响
``--monitor`` 的退出码（仍返回 ALERT_EXIT_CODE=2）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pandas as pd
import requests

from config.schema import section_default
from models.option_math import coerce_utc

if TYPE_CHECKING:
    from run_trade.monitor import MonitorReport

logger = logging.getLogger(__name__)


def mask_webhook_url(url: str) -> str:
    """脱敏 webhook URL：只保留 scheme + host，绝不把 token / hook id 打进日志。"""
    parsed = urlparse(url)
    if parsed.scheme and parsed.hostname:
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}/***"
    return "<redacted-webhook-url>"


def detect_webhook_format(url: str, configured: str = "auto") -> str:
    """识别 webhook payload 格式：auto 按 host 判定 telegram / feishu / generic。"""
    fmt = (configured or "auto").strip().lower()
    if fmt != "auto":
        return fmt
    host = (urlparse(url).hostname or "").lower()
    if host == "api.telegram.org" or host.endswith(".telegram.org"):
        return "telegram"
    if host.endswith("feishu.cn") or host.endswith("larksuite.com"):
        return "feishu"
    return "generic"


def format_monitor_alert_text(
    report: MonitorReport,
    *,
    env_label: str,
    now: pd.Timestamp,
) -> tuple[str, str]:
    """将 MonitorReport 格式化为可读标题与正文。"""
    ts = coerce_utc(now).strftime("%Y-%m-%d %H:%M:%S UTC")
    title = f"[cot][{env_label}] Monitor Alert ({len(report.alerts)})"
    lines = [title, f"Time: {ts}", "", "Alerts:"]
    lines.extend(f"- {item}" for item in report.alerts)
    if report.info:
        lines.append("")
        lines.append("Info:")
        lines.extend(f"- {item}" for item in report.info)
    return title, "\n".join(lines)


def _feishu_signature(secret: str, timestamp: int) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_webhook_payload(
    fmt: str,
    *,
    title: str,
    text: str,
    env_label: str,
    alerts: list[str],
    info: list[str],
    now: pd.Timestamp,
    telegram_chat_id: str = "",
    feishu_secret: str = "",
    feishu_timestamp: int | None = None,
    url: str = "",
) -> dict[str, Any]:
    """按目标通道构造 JSON payload。"""
    if fmt == "feishu":
        payload: dict[str, Any] = {
            "msg_type": "text",
            "content": {"text": text},
        }
        if feishu_secret:
            ts = int(time.time()) if feishu_timestamp is None else int(feishu_timestamp)
            payload["timestamp"] = str(ts)
            payload["sign"] = _feishu_signature(feishu_secret, ts)
        return payload

    if fmt == "telegram":
        chat_id = telegram_chat_id.strip()
        query_chat_id = parse_qs(urlparse(url).query).get("chat_id", [])
        if not chat_id and not query_chat_id:
            raise ValueError(
                "Telegram webhook 缺少 chat_id（请配置 monitor.telegram_chat_id 或 COT_TELEGRAM_CHAT_ID）"
            )
        payload = {"text": text}
        if chat_id:
            payload["chat_id"] = chat_id
        return payload

    return {
        "title": title,
        "text": text,
        "env": env_label.lower(),
        "timestamp": coerce_utc(now).isoformat(),
        "alerts": list(alerts),
        "info": list(info),
    }


def _check_channel_response(fmt: str, resp: Any) -> None:
    """部分通道（飞书/Telegram）业务失败时仍可能返回 HTTP 200，需查响应体。"""
    try:
        body = resp.json()
    except Exception:
        return
    if not isinstance(body, dict):
        return
    if fmt == "telegram" and body.get("ok") is False:
        raise RuntimeError(f"Telegram API error: {body.get('description', 'unknown')}")
    if fmt == "feishu":
        code = body.get("code")
        status_code = body.get("StatusCode")
        if (code is not None and code != 0) or (status_code is not None and status_code != 0):
            err_code = code if code is not None else status_code
            err_msg = body.get("msg") or body.get("StatusMessage") or ""
            raise RuntimeError(f"Feishu webhook error: code={err_code} {err_msg}".strip())


def send_monitor_alert(
    cfg: dict,
    report: MonitorReport,
    *,
    now: pd.Timestamp,
    post: Callable[..., Any] | None = None,
) -> bool:
    """在 report.alerts 非空且已配置 webhook_url 时发送告警。

    返回 True 表示发送成功，False 表示未配置、无告警或发送失败。
    """
    if not report.alerts:
        return False

    mcfg = cfg.get("monitor") if isinstance(cfg.get("monitor"), dict) else {}
    url = str(section_default("monitor", "webhook_url", mcfg) or "").strip()
    if not url:
        return False

    configured_fmt = str(section_default("monitor", "webhook_format", mcfg) or "auto")
    timeout = float(section_default("monitor", "webhook_timeout_seconds", mcfg))
    chat_id = str(section_default("monitor", "telegram_chat_id", mcfg) or "")
    feishu_secret = str(section_default("monitor", "feishu_secret", mcfg) or "")

    fmt = detect_webhook_format(url, configured_fmt)
    is_testnet = bool(cfg.get("deribit", {}).get("testnet", False))
    env_label = "TESTNET" if is_testnet else "MAINNET"
    title, text = format_monitor_alert_text(report, env_label=env_label, now=now)
    masked = mask_webhook_url(url)
    sender = post or requests.post

    try:
        payload = build_webhook_payload(
            fmt,
            title=title,
            text=text,
            env_label=env_label,
            alerts=report.alerts,
            info=report.info,
            now=now,
            telegram_chat_id=chat_id,
            feishu_secret=feishu_secret,
            url=url,
        )
        resp = sender(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        _check_channel_response(fmt, resp)
    except Exception as exc:
        safe_err = str(exc).replace(url, masked)
        if feishu_secret:
            safe_err = safe_err.replace(feishu_secret, "***")
        logger.error(f"[monitor] webhook 告警发送失败 ({masked}, format={fmt}): {safe_err}")
        return False

    logger.info(f"[monitor] 告警已发送至 webhook ({masked}, format={fmt})")
    return True
