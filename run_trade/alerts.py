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
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

import pandas as pd
import requests

from config.schema import section_default
from models.option_math import coerce_utc

if TYPE_CHECKING:
    from run_trade.monitor import MonitorReport

logger = logging.getLogger(__name__)

_WEBHOOK_RETRY_DELAYS = (1, 2)  # 秒，首次发送不等待


_SECRET_CFG_KEYS = (
    ("deribit", "api_key"),
    ("deribit", "api_secret"),
    ("monitor", "webhook_url"),
    ("monitor", "feishu_secret"),
    ("monitor", "telegram_chat_id"),
)


def _prepare_webhook_url(url: str) -> str:
    """只规范化 URL，不发送请求。"""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("invalid webhook URL")
    prepared = requests.PreparedRequest()
    prepared.prepare_url(url, None)
    return prepared.url


def _masked_host(prepared: str) -> str:
    parsed = urlsplit(prepared)
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{parsed.hostname}{port}/***"


def mask_webhook_url(url: str) -> str:
    """脱敏 webhook URL，解析失败时不回显任何部分。"""
    try:
        return _masked_host(_prepare_webhook_url(url.strip()))
    except Exception:
        return "<redacted-webhook-url>"


def redact_webhook_url(text: str, url: str, *, replacement: str | None = None) -> str:
    """URL 解析或脱敏失败时隐藏整段自由文本，避免打断巡检或泄密。"""
    stripped = url.strip()
    if not stripped:
        return text
    try:
        prepared = _prepare_webhook_url(stripped)
        full_repl = _masked_host(prepared) if replacement is None else replacement
        return _apply_replacements(text, _webhook_targets(stripped, prepared, full_repl))
    except Exception:
        return "webhook URL 异常，详情已隐藏"


def _webhook_targets(stripped: str, prepared: str, full_repl: str) -> dict[str, str]:
    replacements = {}
    for variant in (stripped, prepared):
        replacements[variant] = full_repl
        parts = urlsplit(variant)
        if parts.password:
            replacements[f":{parts.password}@"] = ":***@"
            replacements[parts.password] = "***"
        if parts.query:
            replacements[f"{parts.path or '/'}?{parts.query}"] = "/***"
            replacements[f"?{parts.query}"] = "?***"
            replacements[parts.query] = "***"
        if parts.path and parts.path != "/":
            replacements[parts.path] = "/***"
        # 异常有时仅包含某个 path 段或查询参数值。
        components = parts.path.split("/") + [pair.partition("=")[2] for pair in parts.query.split("&")]
        for component in components:
            for value in (component, unquote(component)):
                if len(value) >= 4:
                    replacements.setdefault(value, "***")
    return replacements


def _apply_replacements(text: str, replacements: dict[str, str]) -> str:
    # 先处理长串，避免原始路径先命中，破坏对完整规范化目标的匹配。
    for value in sorted(replacements, key=len, reverse=True):
        text = text.replace(value, replacements[value])
    return text


def fallback_sanitization_cfg(env: Mapping[str, str]) -> dict:
    """看门狗二级通道凭据只用于脱敏，不参与主通道发送。"""
    return {"monitor": {
        "webhook_url": env.get("COT_FALLBACK_WEBHOOK_URL", ""),
        "feishu_secret": env.get("COT_FALLBACK_FEISHU_WEBHOOK_SECRET", ""),
        "telegram_chat_id": env.get("COT_FALLBACK_TELEGRAM_CHAT_ID", ""),
    }}


def _monitor_targets(cfg: dict | Sequence[dict], webhook_replacement: str) -> dict[str, str] | None:
    targets: dict[str, str] = {}
    for config in ([cfg] if isinstance(cfg, dict) else cfg):
        for section, key in _SECRET_CFG_KEYS:
            section_cfg = config.get(section)
            value = section_cfg.get(key) if isinstance(section_cfg, dict) else None
            if not isinstance(value, str) or not value.strip():
                continue
            stripped = value.strip()
            if key == "webhook_url":
                try:
                    targets.update(_webhook_targets(stripped, _prepare_webhook_url(stripped), webhook_replacement))
                except Exception:
                    return None
            else:
                targets[value] = targets[stripped] = "***"
    return targets


def sanitize_monitor_label(label: str, cfgs: Sequence[dict]) -> str:
    """标题与 generic webhook 会转换大小写，标签忽略大小写匹配后整体隐藏。"""
    targets = _monitor_targets(cfgs, "***")
    folded = label.casefold()
    if targets is None or any(value.casefold() in folded for value in targets):
        return "***"
    return label


def sanitize_monitor_text(
    cfg: dict | Sequence[dict],
    text: str,
    *,
    limit: int | None = None,
    webhook_replacement: str = "***",
) -> str:
    """合并各来源凭据和 webhook 变体后按长度降序一次脱敏，最后截断。"""
    targets = _monitor_targets(cfg, webhook_replacement)
    if targets is None:
        return "webhook URL 异常，详情已隐藏"
    text = _apply_replacements(text, targets)
    if limit is not None and len(text) > limit:
        return text[:limit] + "…"
    return text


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
    title_prefix: str = "",
) -> tuple[str, str]:
    """将 MonitorReport 格式化为可读标题与正文。"""
    ts = coerce_utc(now).strftime("%Y-%m-%d %H:%M:%S UTC")
    title = f"{title_prefix}[cot][{env_label}] Monitor Alert ({len(report.alerts)})"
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


def post_webhook_with_retry(
    url: str,
    *,
    fmt: str,
    payload: dict[str, Any],
    timeout: float,
    sender: Callable[..., Any],
    source: str,
) -> None:
    """仅重试请求和通道响应检查，最终异常交由调用方脱敏记录。"""
    for attempt in range(len(_WEBHOOK_RETRY_DELAYS) + 1):
        try:
            resp = sender(url, json=payload, timeout=timeout)
            resp.raise_for_status()
            _check_channel_response(fmt, resp)
            return
        except Exception as exc:
            if attempt == len(_WEBHOOK_RETRY_DELAYS):
                raise
            delay = _WEBHOOK_RETRY_DELAYS[attempt]
            logger.warning(
                "[%s] webhook 发送失败 (%s, format=%s): %s，%d 秒后重试",
                source, mask_webhook_url(url), fmt, type(exc).__name__, delay,
            )
            time.sleep(delay)


def send_monitor_alert(
    cfg: dict,
    report: MonitorReport,
    *,
    now: pd.Timestamp,
    post: Callable[..., Any] | None = None,
    title_prefix: str = "",
) -> bool:
    """在 report.alerts 非空且已配置 webhook_url 时发送告警。

    仅在请求或通道响应检查失败时退避重试两次，配置和消息构造错误直接失败。
    返回 True 表示发送成功，False 表示未配置、无告警或发送失败。
    """
    if not report.alerts:
        return False

    mcfg = cfg.get("monitor") if isinstance(cfg.get("monitor"), dict) else {}
    url = str(section_default("monitor", "webhook_url", mcfg) or "").strip()
    if not url:
        return False

    masked = "<redacted-webhook-url>"
    fmt = "unknown"
    try:
        masked = _masked_host(_prepare_webhook_url(url))
        configured_fmt = str(section_default("monitor", "webhook_format", mcfg) or "auto")
        timeout = float(section_default("monitor", "webhook_timeout_seconds", mcfg))
        chat_id = str(section_default("monitor", "telegram_chat_id", mcfg) or "")
        feishu_secret = str(section_default("monitor", "feishu_secret", mcfg) or "")

        fmt = detect_webhook_format(url, configured_fmt)
        is_testnet = bool(cfg.get("deribit", {}).get("testnet", False))
        env_label = "TESTNET" if is_testnet else "MAINNET"
        title, text = format_monitor_alert_text(report, env_label=env_label, now=now, title_prefix=title_prefix)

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
        post_webhook_with_retry(
            url, fmt=fmt, payload=payload, timeout=timeout, sender=post or requests.post, source="monitor",
        )
    except Exception as exc:
        # 连接异常、服务端响应均可能带有任意形式的凭据，禁止记录异常正文。
        logger.error("[monitor] webhook 告警发送失败 (%s, format=%s): %s", masked, fmt, type(exc).__name__)
        return False

    logger.info(f"[monitor] 告警已发送至 webhook ({masked}, format={fmt})")
    return True
