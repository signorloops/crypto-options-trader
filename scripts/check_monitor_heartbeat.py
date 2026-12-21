#!/usr/bin/env python3
"""``--monitor`` 外部心跳检测与退出码双通道告警脚本（上线清单 §5）。

补齐 ``docs/mainnet-launch-checklist.md`` §5 两项监控缺口：
1. **外部心跳检测（``check`` 子命令）**：独立定时检查 ``monitor_heartbeat.json`` 是否存在、
   格式有效、距上次完整风险评估未超时，以及最近一次巡检退出码是否正常；一旦 ``--monitor``
   自身停摆（主机休眠、launchd 失效、Python 环境损坏、配置无法加载或持续采集失败），
   触发二级告警通道并以退出码 2 退出。
2. **退出码双通道包装（``wrap`` 子命令）**：包装运行 ``--monitor``（或任何巡检入口），
   当被包装命令以非零退出码结束（如风险告警 2、巡检自身失败 1、超时 124、命令缺失 127、
   或信号中断）时，对输出与上下文做 ``sanitize_monitor_text`` 脱敏后，转发到独立二级通道
   （二级 webhook 与/或外部告警命令钩子），并原样保留非零退出码。

另可用 ``test`` 子命令向已配置的二级通道发送测试消息，不读取心跳。

设计约束：
- 严格离线/只读于交易接口：绝不连接 Deribit、绝不修改实盘状态/锁/launchd 配置；
- 即使主配置损坏或缺失也能正常工作（配置读取仅用于最佳努力收集脱敏凭据）；
- 所有日志、心跳摘要、二级 webhook 与外部命令输入均复用 ``run_trade.alerts.sanitize_monitor_text``
  脱敏，并从告警钩子子进程环境中剥离 Deribit 凭据与 webhook 密钥。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import secrets
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import yaml

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if __name__ == "__main__" and (not sys.path or sys.path[0] != _REPO_ROOT):
    sys.path.insert(0, _REPO_ROOT)

from config import paths  # noqa: E402
from models.option_math import coerce_utc  # noqa: E402
from run_trade.alerts import (  # noqa: E402
    _check_channel_response,
    _masked_host,
    _prepare_webhook_url,
    build_webhook_payload,
    detect_webhook_format,
    fallback_sanitization_cfg,
    mask_webhook_url,
    sanitize_monitor_label,
    sanitize_monitor_text,
)
from run_trade.monitor import (  # noqa: E402
    ALERT_EXIT_CODE,
    MAX_HEARTBEAT_ALERT_LEN,
    MAX_HEARTBEAT_ALERTS,
    MONITOR_FAILURE_EXIT_CODE,
    MONITOR_HEARTBEAT_FILENAME,
    MONITOR_HEARTBEAT_VERSION,
    MONITOR_RUN_ID_ENV,
    monitor_heartbeat_path,
)

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG_ERROR = 1
EXIT_TEST_FAILED = 1
EXIT_HEARTBEAT_ALERT = ALERT_EXIT_CODE  # 2
EXIT_COMMAND_TIMEOUT = 124
EXIT_COMMAND_NOT_FOUND = 127

DEFAULT_MAX_AGE_SECONDS = 40 * 60.0  # 默认覆盖每 15 分钟一次的 --monitor（容忍 2 个间隔 + 余量）
DEFAULT_MAX_FUTURE_SKEW_SECONDS = 5 * 60.0
DEFAULT_COMMAND_TIMEOUT_SECONDS = 300.0
DEFAULT_HOOK_TIMEOUT_SECONDS = 30.0
DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_OUTPUT_CHARS = 1200

_VALID_STATUS_BY_EXIT: dict[int, str] = {
    0: "ok",
    ALERT_EXIT_CODE: "alert",
}

_HOOK_STRIPPED_ENV_KEYS = frozenset({
    "COT_ALERT_ENV_LABEL",
    "DERIBIT_API_KEY",
    "DERIBIT_API_SECRET",
    "COT_ALERT_WEBHOOK_URL",
    "COT_FEISHU_WEBHOOK_SECRET",
    "COT_TELEGRAM_CHAT_ID",
    "COT_FALLBACK_WEBHOOK_URL",
    "COT_FALLBACK_FEISHU_WEBHOOK_SECRET",
    "COT_FALLBACK_TELEGRAM_CHAT_ID",
})


@dataclass(frozen=True)
class AlertChannelConfig:
    webhook_url: str = ""
    webhook_format: str = "auto"
    telegram_chat_id: str = ""
    feishu_secret: str = ""
    webhook_timeout_seconds: float = DEFAULT_WEBHOOK_TIMEOUT_SECONDS
    alert_command: str = ""
    hook_timeout_seconds: float = DEFAULT_HOOK_TIMEOUT_SECONDS
    dry_run: bool = False

    def as_sanitization_cfg(self) -> dict[str, Any]:
        return {
            "monitor": {
                "webhook_url": self.webhook_url,
                "feishu_secret": self.feishu_secret,
                "telegram_chat_id": self.telegram_chat_id,
            },
        }


@dataclass
class DispatchResult:
    attempted: bool = False
    webhook_sent: bool | None = None
    command_sent: bool | None = None
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "webhook_sent": self.webhook_sent,
            "command_sent": self.command_sent,
            "dry_run": self.dry_run,
        }


@dataclass
class HeartbeatCheckResult:
    ok: bool
    exit_code: int
    heartbeat_path: Path
    env_label: str
    alerts: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    age_seconds: float | None = None
    heartbeat: dict[str, Any] | None = None

    def as_dict(self, dispatch: DispatchResult | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "heartbeat_path": str(self.heartbeat_path),
            "env": self.env_label,
            "age_seconds": round(self.age_seconds, 3) if self.age_seconds is not None else None,
            "alerts": list(self.alerts),
            "info": list(self.info),
            "heartbeat": self.heartbeat,
        }
        if dispatch is not None:
            data["dispatch"] = dispatch.as_dict()
        return data


@dataclass
class WrapperResult:
    exit_code: int
    command: list[str]
    env_label: str
    alerts: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    output_excerpt: str = ""
    dispatch: DispatchResult = field(default_factory=DispatchResult)

    def as_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code,
            "command": list(self.command),
            "env": self.env_label,
            "alerts": list(self.alerts),
            "info": list(self.info),
            "output_excerpt": self.output_excerpt,
            "dispatch": self.dispatch.as_dict(),
        }


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_positive_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必须是大于 0 的有限数值，实为 {value!r}")
    return float(value)


def _require_nonnegative_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} 必须是非负有限数值，实为 {value!r}")
    return float(value)


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def _coerce_now_utc(now: datetime | pd.Timestamp | str | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, str):
        parsed = _parse_utc_timestamp(now)
        if parsed is None:
            raise ValueError(f"--now 必须是带时区的 ISO-8601 时间戳（如 2026-12-20T03:00:00Z），实为 {now!r}")
        return parsed
    if isinstance(now, pd.Timestamp):
        return coerce_utc(now).astimezone(UTC)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=UTC)
        return now.astimezone(UTC)
    raise ValueError(f"不支持的时间戳类型: {type(now).__name__}")


def resolve_heartbeat_file(
    *,
    heartbeat_file: Path | str | None = None,
    output_dir: Path | str | None = None,
) -> Path:
    """按优先级解析心跳文件路径：显式文件 > --output-dir > 默认实盘目录。"""
    if heartbeat_file:
        return Path(heartbeat_file).expanduser()
    if output_dir:
        return Path(output_dir).expanduser() / "live" / MONITOR_HEARTBEAT_FILENAME
    env_file = os.environ.get("COT_MONITOR_HEARTBEAT_FILE", "").strip()
    if env_file:
        return Path(env_file).expanduser()
    env_output = os.environ.get("CRYPTO_OPTIONS_OUTPUT_DIR", "").strip()
    if env_output:
        return Path(env_output).expanduser() / "live" / MONITOR_HEARTBEAT_FILENAME
    return monitor_heartbeat_path()


def _best_effort_yaml_secrets(config_dir: Path) -> list[dict[str, Any]]:
    """最佳努力从配置目录读取脱敏用凭据；文件缺失或损坏时静默跳过，绝不阻断看门狗。"""
    cfgs: list[dict[str, Any]] = []
    for filename in ("overrides.yaml", "account.yaml"):
        path = config_dir / filename
        if not path.is_file():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            cfgs.append(data)
    return cfgs


def collect_sanitization_cfgs(
    *,
    config_dir: Path | str | None = None,
    channels: AlertChannelConfig | None = None,
    extra_cfgs: Sequence[dict[str, Any]] = (),
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """汇总全部待脱敏凭据（主配置、环境变量、二级通道配置），供 sanitize_monitor_text 统一抹除。"""
    environ = os.environ if env is None else env
    cfgs: list[dict[str, Any]] = [cfg for cfg in extra_cfgs if isinstance(cfg, dict)]

    effective_cfg_dir = config_dir or environ.get("CRYPTO_OPTIONS_CONFIG_DIR", "").strip()
    cfgs.extend(_best_effort_yaml_secrets(Path(effective_cfg_dir or paths.CONFIG_DIR).expanduser()))

    env_cfg = {
        "deribit": {
            "api_key": environ.get("DERIBIT_API_KEY", ""),
            "api_secret": environ.get("DERIBIT_API_SECRET", ""),
        },
        "monitor": {
            "webhook_url": environ.get("COT_ALERT_WEBHOOK_URL", ""),
            "feishu_secret": environ.get("COT_FEISHU_WEBHOOK_SECRET", ""),
            "telegram_chat_id": environ.get("COT_TELEGRAM_CHAT_ID", ""),
        },
    }
    cfgs.append(env_cfg)

    cfgs.append(fallback_sanitization_cfg(environ))

    if channels is not None:
        cfgs.append(channels.as_sanitization_cfg())
    return cfgs


def sanitize_text(
    text: str,
    sanitization_cfgs: Sequence[dict[str, Any]],
    *,
    limit: int | None = None,
) -> str:
    """复用 run_trade.alerts.sanitize_monitor_text 对所有凭据与 webhook 通道统一脱敏。"""
    return sanitize_monitor_text(sanitization_cfgs, text, limit=limit)


def _heartbeat_summary(data: dict[str, Any], cfgs: Sequence[dict]) -> dict[str, Any]:
    """只导出已知类型和字段，避免把污染文件中的额外对象转发到 JSON 或告警。"""
    summary = {key: data[key] for key in ("version", "exit_code", "alert_count", "pid") if _is_strict_int(data.get(key))}
    for key in ("updated_at", "last_completed_at", "last_ok_at", "status", "error"):
        value = data.get(key)
        if isinstance(value, str):
            summary[key] = sanitize_text(value, cfgs, limit=MAX_HEARTBEAT_ALERT_LEN)
        elif value is None:
            summary[key] = None
    sent = data.get("webhook_sent")
    summary["webhook_sent"] = sent if isinstance(sent, bool) else None
    alerts = data.get("alerts")
    if isinstance(alerts, list):
        summary["alerts"] = [sanitize_text(item, cfgs, limit=MAX_HEARTBEAT_ALERT_LEN) for item in alerts[:MAX_HEARTBEAT_ALERTS] if isinstance(item, str)]
    env = data.get("environment")
    if isinstance(env, dict):
        summary["environment"] = {
            key: sanitize_text(env[key], cfgs, limit=100)
            for key in ("network", "currency", "account") if isinstance(env.get(key), str)
        }
    return summary


def _infer_env_label(
    *,
    explicit: str = "",
    expected_network: str | None = None,
    heartbeat: dict[str, Any] | None = None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip().upper()
    if isinstance(heartbeat, dict):
        env_obj = heartbeat.get("environment")
        if isinstance(env_obj, dict):
            net = str(env_obj.get("network") or "").strip().upper()
            if net in {"TESTNET", "MAINNET"}:
                return net
    if expected_network:
        return expected_network.strip().upper()
    return "UNKNOWN"


def _format_duration(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f} 秒"
    return f"{seconds / 60:.1f} 分钟"


def _format_webhook_status(value: Any) -> str:
    if value is True:
        return "成功"
    if value is False:
        return "失败或未配置"
    return "未触发"


def evaluate_heartbeat(
    heartbeat_path: Path,
    *,
    now: datetime | pd.Timestamp | str | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    max_future_skew_seconds: float = DEFAULT_MAX_FUTURE_SKEW_SECONDS,
    freshness_only: bool = False,
    skip_delivered_exit_alerts: bool = False,
    expected_network: str | None = None,
    env_label: str = "",
    sanitization_cfgs: Sequence[dict[str, Any]] = (),
    min_completed_at: datetime | None = None,
    expected_run_id: str | None = None,
) -> HeartbeatCheckResult:
    """纯函数：校验 ``monitor_heartbeat.json`` 的存在性、完整性、时效性与最近巡检状态。"""
    max_age = _require_positive_finite("max_age_seconds", max_age_seconds)
    max_skew = _require_nonnegative_finite("max_future_skew_seconds", max_future_skew_seconds)
    now_utc = _coerce_now_utc(now)
    path = Path(heartbeat_path)

    def _finish(
        alerts: list[str],
        info: list[str],
        *,
        age_seconds: float | None = None,
        heartbeat: dict[str, Any] | None = None,
    ) -> HeartbeatCheckResult:
        clean_alerts = [sanitize_text(line, sanitization_cfgs, limit=600) for line in alerts]
        clean_info = [sanitize_text(line, sanitization_cfgs, limit=600) for line in info]
        label = _infer_env_label(
            explicit=env_label,
            expected_network=expected_network,
            heartbeat=heartbeat,
        )
        ok = not clean_alerts
        return HeartbeatCheckResult(
            ok=ok,
            exit_code=EXIT_OK if ok else EXIT_HEARTBEAT_ALERT,
            heartbeat_path=Path(sanitize_text(str(path), sanitization_cfgs)),
            env_label=sanitize_monitor_label(label, sanitization_cfgs),
            alerts=clean_alerts,
            info=clean_info,
            age_seconds=age_seconds,
            heartbeat=_heartbeat_summary(heartbeat, sanitization_cfgs) if heartbeat is not None else None,
        )

    if not path.exists():
        return _finish(
            [f"监控心跳文件缺失（--monitor 可能从未启动或已停摆）: {path}"],
            [],
        )
    if not path.is_file():
        return _finish(
            [f"监控心跳路径不是普通文件: {path}"],
            [],
        )

    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _finish([f"监控心跳文件损坏（非 UTF-8 编码）: {path}"], [])
    except OSError as exc:
        return _finish(
            [f"监控心跳文件不可读 ({type(exc).__name__}): {path}"],
            [],
        )

    try:
        data = json.loads(raw)
    except ValueError as exc:
        return _finish(
            [f"监控心跳文件 JSON 损坏 ({type(exc).__name__}): {path}"],
            [],
        )

    if not isinstance(data, dict):
        return _finish(
            [f"监控心跳文件顶层结构非法（应为 JSON 对象）: {path}"],
            [],
        )

    alerts: list[str] = []
    info: list[str] = []

    if expected_run_id is not None and data.get("run_id") != expected_run_id:
        alerts.append("--monitor 本次运行未刷新心跳（运行标识缺失或不匹配）")

    version = data.get("version")
    if not _is_strict_int(version) or version != MONITOR_HEARTBEAT_VERSION:
        alerts.append("监控心跳版本不支持或缺失")

    updated_at = _parse_utc_timestamp(data.get("updated_at"))
    if updated_at is None:
        alerts.append("监控心跳 updated_at 缺失或非法")
    else:
        updated_age = (now_utc - updated_at).total_seconds()
        if updated_age < -max_skew:
            alerts.append(
                f"监控心跳 updated_at 晚于当前时间 {_format_duration(-updated_age)}（时钟异常或文件异常）"
            )
        else:
            info.append(
                f"最近心跳写入: {updated_at.isoformat()}（距今 {_format_duration(max(updated_age, 0.0))}）"
            )

    exit_code = data.get("exit_code")
    status = data.get("status")
    if not _is_strict_int(exit_code):
        alerts.append("监控心跳 exit_code 缺失或非法")
    else:
        expected_status = _VALID_STATUS_BY_EXIT.get(exit_code, "error")
        if status != expected_status:
            alerts.append(f"监控心跳 status 与 exit_code ({exit_code}) 不一致")

    env_obj = data.get("environment")
    if env_obj is not None and not isinstance(env_obj, dict):
        alerts.append("监控心跳 environment 字段格式非法")
    if expected_network:
        actual_net = str(env_obj.get("network") or "").strip().lower() if isinstance(env_obj, dict) else ""
        if actual_net != expected_network.strip().lower():
            alerts.append(
                f"监控心跳环境不匹配: 期望 {expected_network}"
            )

    age_seconds: float | None = None
    err_text = data["error"].strip() if isinstance(data.get("error"), str) else ""
    raw_completed = data.get("last_completed_at")
    if raw_completed is None or raw_completed == "":
        suffix = f"（最近错误: {err_text}）" if err_text else ""
        alerts.append(f"--monitor 尚未成功完成过一次完整风险评估{suffix}")
    else:
        completed_at = _parse_utc_timestamp(raw_completed)
        if completed_at is None:
            alerts.append("监控心跳 last_completed_at 非法")
        else:
            if updated_at is not None and (completed_at - updated_at).total_seconds() > max_skew:
                alerts.append("监控心跳时间戳异常：last_completed_at 晚于 updated_at")
            if (
                updated_at is not None
                and _is_strict_int(exit_code)
                and exit_code in (0, ALERT_EXIT_CODE)
                and (updated_at - completed_at).total_seconds() > max_skew
            ):
                alerts.append("监控心跳时间戳异常：已完成评估的记录中 updated_at 远晚于 last_completed_at")
            age_seconds = (now_utc - completed_at).total_seconds()
            if age_seconds < -max_skew:
                alerts.append(
                    f"监控心跳 last_completed_at 晚于当前时间 {_format_duration(-age_seconds)}（时钟异常）"
                )
            elif age_seconds > max_age:
                alerts.append(
                    f"--monitor 心跳超时：距上次完整风险评估已 {_format_duration(age_seconds)}"
                    f"（上限 {_format_duration(max_age)}），巡检可能已停止"
                )
            else:
                info.append(
                    f"上次完整评估: {completed_at.isoformat()}（距今 {_format_duration(max(age_seconds, 0.0))}，"
                    f"上限 {_format_duration(max_age)}）"
                )
            if min_completed_at is not None and completed_at < min_completed_at:
                alerts.append(
                    f"--monitor 本次运行未刷新心跳（last_completed_at={completed_at.isoformat()} "
                    f"早于本次启动 {min_completed_at.isoformat()}）"
                )

    if _is_strict_int(exit_code):
        webhook_desc = _format_webhook_status(data.get("webhook_sent"))
        if exit_code == 0:
            info.append("最近一次 --monitor 状态正常 (exit=0)")
        elif skip_delivered_exit_alerts and data.get("webhook_sent") is True:
            info.append(f"最近一次 --monitor 退出码={exit_code}（主 webhook 已送达，跳过退出码告警）")
        elif not freshness_only:
            raw_alerts = data.get("alerts")
            alert_items = [item for item in raw_alerts if isinstance(item, str) and item] if isinstance(raw_alerts, list) else []
            alert_count = data.get("alert_count")
            count_text = str(alert_count) if _is_strict_int(alert_count) else str(len(alert_items))
            if exit_code == ALERT_EXIT_CODE:
                detail = "; ".join(alert_items[:3])
                suffix = f": {detail}" if detail else ""
                alerts.append(
                    f"最近一次 --monitor 报告风险告警（exit=2，告警 {count_text} 条，"
                    f"主 webhook={webhook_desc}）{suffix}"
                )
            elif exit_code == MONITOR_FAILURE_EXIT_CODE:
                suffix = f": {err_text}" if err_text else ""
                alerts.append(
                    f"最近一次 --monitor 巡检自身失败（exit=1，主 webhook={webhook_desc}）{suffix}"
                )
            else:
                suffix = f": {err_text}" if err_text else ""
                alerts.append(
                    f"最近一次 --monitor 异常退出（exit={exit_code}，主 webhook={webhook_desc}）{suffix}"
                )
        else:
            info.append(
                f"最近一次 --monitor 退出码={exit_code}（--freshness-only 已忽略状态码，主 webhook={webhook_desc}）"
            )

    return _finish(alerts, info, age_seconds=age_seconds, heartbeat=data)


def _format_alert_body(
    *,
    source_title: str,
    env_label: str,
    alerts: Sequence[str],
    info: Sequence[str],
    now: datetime,
) -> tuple[str, str]:
    ts = now.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    title = f"[cot][{env_label}] {source_title} ({len(alerts)})"
    lines = [title, f"Time: {ts}", "", "Alerts:"]
    lines.extend(f"- {item}" for item in alerts)
    if info:
        lines.append("")
        lines.append("Info:")
        lines.extend(f"- {item}" for item in info)
    return title, "\n".join(lines)


def _send_fallback_webhook(
    channels: AlertChannelConfig,
    *,
    title: str,
    text: str,
    env_label: str,
    alerts: list[str],
    info: list[str],
    now: datetime,
    post: Callable[..., Any] | None = None,
) -> bool:
    url = channels.webhook_url.strip()
    if not url:
        return False

    masked = mask_webhook_url(url)
    fmt = "unknown"
    try:
        prepared = _prepare_webhook_url(url)
        masked = _masked_host(prepared)
        fmt = detect_webhook_format(url, channels.webhook_format)
        timeout = _require_positive_finite("webhook_timeout_seconds", channels.webhook_timeout_seconds)
        payload = build_webhook_payload(
            fmt,
            title=title,
            text=text,
            env_label=env_label,
            alerts=alerts,
            info=info,
            now=pd.Timestamp(now),
            telegram_chat_id=channels.telegram_chat_id,
            feishu_secret=channels.feishu_secret,
            url=url,
        )
        sender = post or requests.post
        resp = sender(url, json=payload, timeout=timeout)
        resp.raise_for_status()
        _check_channel_response(fmt, resp)
    except Exception as exc:
        logger.error(
            "[heartbeat] 二级 webhook 告警发送失败 (%s, format=%s): %s",
            masked,
            fmt,
            type(exc).__name__,
        )
        return False

    logger.info("[heartbeat] 告警已转发至二级 webhook (%s, format=%s)", masked, fmt)
    return True


def _run_alert_command_hook(
    channels: AlertChannelConfig,
    *,
    source: str,
    title: str,
    text: str,
    env_label: str,
    exit_code: int,
    alerts: list[str],
    info: list[str],
    now: datetime,
    sanitization_cfgs: Sequence[dict[str, Any]],
) -> bool:
    raw_cmd = channels.alert_command.strip()
    if not raw_cmd:
        return False
    try:
        argv = shlex.split(raw_cmd)
    except ValueError as exc:
        logger.error("[heartbeat] 二级告警命令解析失败: %s", type(exc).__name__)
        return False
    if not argv:
        return False

    timeout = _require_positive_finite("hook_timeout_seconds", channels.hook_timeout_seconds)
    payload = {
        "source": source,
        "env": env_label,
        "exit_code": exit_code,
        "title": title,
        "text": text,
        "alerts": alerts,
        "info": info,
        "timestamp": now.astimezone(UTC).isoformat(),
    }
    child_env = {k: v for k, v in os.environ.items() if k not in _HOOK_STRIPPED_ENV_KEYS}
    hook_vars = {
        "COT_ALERT_SOURCE": source,
        "COT_ALERT_ENV": env_label,
        "COT_ALERT_EXIT_CODE": str(exit_code),
        "COT_ALERT_TITLE": title,
        "COT_ALERT_TEXT": text,
    }
    # execve 环境变量不能含 NUL；stdin JSON 仍保留原始语义。
    child_env.update({key: value.replace("\x00", r"\x00") for key, value in hook_vars.items()})

    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(payload, ensure_ascii=False),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
            env=child_env,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        logger.error("[heartbeat] 二级告警命令超时 (%.1fs): %s", timeout, Path(argv[0]).name)
        return False
    except OSError as exc:
        logger.error("[heartbeat] 二级告警命令启动失败 (%s): %s", type(exc).__name__, Path(argv[0]).name)
        return False

    if proc.returncode != 0:
        excerpt = sanitize_text((proc.stdout or "").strip(), sanitization_cfgs, limit=300)
        logger.error(
            "[heartbeat] 二级告警命令返回非零 (exit=%d, cmd=%s)%s",
            proc.returncode,
            Path(argv[0]).name,
            f": {excerpt}" if excerpt else "",
        )
        return False

    logger.info("[heartbeat] 告警已转发至二级命令钩子 (%s)", Path(argv[0]).name)
    return True


def dispatch_secondary_alerts(
    channels: AlertChannelConfig,
    *,
    source: str,
    source_title: str,
    env_label: str,
    exit_code: int,
    alerts: Sequence[str],
    info: Sequence[str],
    now: datetime,
    sanitization_cfgs: Sequence[dict[str, Any]] = (),
    post: Callable[..., Any] | None = None,
) -> DispatchResult:
    """将已脱敏告警转发至二级通道（二级 webhook 与/或外部告警命令钩子）。"""
    if not alerts:
        return DispatchResult(attempted=False, dry_run=channels.dry_run)

    sanitization_cfgs = [*sanitization_cfgs, channels.as_sanitization_cfg()]
    env_label = sanitize_monitor_label(env_label, sanitization_cfgs)
    clean_alerts = [sanitize_text(str(item), sanitization_cfgs, limit=600) for item in alerts]
    clean_info = [sanitize_text(str(item), sanitization_cfgs, limit=600) for item in info]
    title, text = _format_alert_body(
        source_title=source_title,
        env_label=env_label,
        alerts=clean_alerts,
        info=clean_info,
        now=now,
    )
    title = sanitize_text(title, sanitization_cfgs, limit=200)
    text = sanitize_text(text, sanitization_cfgs, limit=3800)

    has_webhook = bool(channels.webhook_url.strip())
    has_command = bool(channels.alert_command.strip())
    if not has_webhook and not has_command:
        logger.warning("[heartbeat] 未配置二级告警通道（--fallback-webhook-url / --alert-command），仅本地记录")
        return DispatchResult(attempted=False, dry_run=channels.dry_run)

    if channels.dry_run:
        logger.info("[heartbeat][dry-run] 将转发告警: %s", title)
        return DispatchResult(attempted=False, dry_run=True)

    result = DispatchResult(attempted=True, dry_run=False)
    if has_webhook:
        result.webhook_sent = _send_fallback_webhook(
            channels,
            title=title,
            text=text,
            env_label=env_label,
            alerts=clean_alerts,
            info=clean_info,
            now=now,
            post=post,
        )
    if has_command:
        try:
            result.command_sent = _run_alert_command_hook(
                channels,
                source=source,
                title=title,
                text=text,
                env_label=env_label,
                exit_code=exit_code,
                alerts=clean_alerts,
                info=clean_info,
                now=now,
                sanitization_cfgs=sanitization_cfgs,
            )
        except Exception as exc:
            # 钩子配置或子进程启动异常也不能覆盖被包装命令的退出码。
            logger.error("[heartbeat] 二级告警命令执行异常: %s", type(exc).__name__)
            result.command_sent = False
    return result


def _decode_partial_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _tail_sanitized_output(
    sanitized_output: str,
    *,
    max_chars: int,
) -> str:
    if not sanitized_output or max_chars <= 0:
        return ""
    cleaned = sanitized_output.strip()
    if len(cleaned) > max_chars:
        return "…" + cleaned[-max_chars:]
    return cleaned


def _classify_exit_code(exit_code: int) -> str:
    if exit_code == ALERT_EXIT_CODE:
        return "风控告警 (exit=2)"
    if exit_code == MONITOR_FAILURE_EXIT_CODE:
        return "巡检自身失败或配置/环境异常 (exit=1)"
    if exit_code < 0:
        return f"被信号 {-exit_code} 终止 (exit={128 - exit_code})"
    return f"非零退出 (exit={exit_code})"


def _read_heartbeat_context(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def wrap_monitor_command(
    command: Sequence[str],
    *,
    channels: AlertChannelConfig,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    heartbeat_path: Path | None = None,
    verify_heartbeat: bool = False,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    max_future_skew_seconds: float = DEFAULT_MAX_FUTURE_SKEW_SECONDS,
    expected_network: str | None = None,
    env_label: str = "",
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    sanitization_cfgs: Sequence[dict[str, Any]] = (),
    post: Callable[..., Any] | None = None,
    echo_stream: Any | None = None,
) -> WrapperResult:
    """运行被包装巡检命令；非零退出码（或可选心跳核验失败）时转发二级告警并保留退出码。"""
    argv = [str(part) for part in command]
    if not argv:
        raise ValueError("wrap 子命令必须提供待执行命令（例如 -- cot-testnet --monitor）")
    timeout = _require_positive_finite("command_timeout_seconds", command_timeout_seconds)
    _require_positive_finite("max_age_seconds", max_age_seconds)
    _require_nonnegative_finite("max_future_skew_seconds", max_future_skew_seconds)

    sanitization_cfgs = [*sanitization_cfgs, channels.as_sanitization_cfg()]
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("COT_FALLBACK_") and k != "COT_ALERT_ENV_LABEL"}
    if verify_heartbeat:
        if heartbeat_path is None:
            raise ValueError("--verify-heartbeat 需要有效心跳路径")
        child_env[MONITOR_RUN_ID_ENV] = secrets.token_hex(16)
    started_at = datetime.now(UTC)
    raw_output = ""
    extra_reason = ""
    try:
        proc = subprocess.run(
            argv,
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        raw_output = proc.stdout or ""
        classification = _classify_exit_code(proc.returncode)
        rc = 128 + abs(proc.returncode) if proc.returncode < 0 else int(proc.returncode)
    except subprocess.TimeoutExpired as exc:
        raw_output = _decode_partial_output(exc.stdout) + _decode_partial_output(exc.stderr)
        rc = EXIT_COMMAND_TIMEOUT
        classification = f"命令执行超时 (exit={rc})"
        extra_reason = f"超过 {timeout:.0f} 秒未退出，已终止"
    except OSError as exc:
        rc = EXIT_COMMAND_NOT_FOUND
        classification = f"命令不存在或不可执行 (exit={rc})"
        extra_reason = f"无法启动命令 ({type(exc).__name__})"

    finished_at = datetime.now(UTC)
    sanitized_cmd = [sanitize_text(arg, sanitization_cfgs, limit=200) for arg in argv]
    # 先脱敏再截尾，避免密钥被截断后逃脱整串匹配
    sanitized_full = sanitize_text(raw_output, sanitization_cfgs) if raw_output else ""
    if echo_stream is not None and sanitized_full:
        echo_stream.write(sanitized_full if sanitized_full.endswith("\n") else sanitized_full + "\n")
        echo_stream.flush()
    excerpt = _tail_sanitized_output(sanitized_full, max_chars=max_output_chars)

    hb_data = _read_heartbeat_context(heartbeat_path)
    resolved_env = _infer_env_label(
        explicit=env_label,
        expected_network=expected_network,
        heartbeat=hb_data,
    )

    resolved_env = sanitize_monitor_label(resolved_env, sanitization_cfgs)

    if rc == 0:
        if verify_heartbeat:
            check = evaluate_heartbeat(
                heartbeat_path,
                now=finished_at,
                max_age_seconds=max_age_seconds,
                max_future_skew_seconds=max_future_skew_seconds,
                freshness_only=False,
                expected_network=expected_network,
                env_label=resolved_env,
                sanitization_cfgs=sanitization_cfgs,
                min_completed_at=started_at,
                expected_run_id=child_env[MONITOR_RUN_ID_ENV],
            )
            if not check.ok:
                dispatch = dispatch_secondary_alerts(
                    channels,
                    source="monitor_wrapper",
                    source_title="Monitor Heartbeat Verification Failed",
                    env_label=check.env_label,
                    exit_code=check.exit_code,
                    alerts=check.alerts,
                    info=[f"命令: {' '.join(sanitized_cmd)}", *check.info],
                    now=finished_at,
                    sanitization_cfgs=sanitization_cfgs,
                    post=post,
                )
                return WrapperResult(
                    exit_code=check.exit_code,
                    command=sanitized_cmd,
                    env_label=check.env_label,
                    alerts=check.alerts,
                    info=check.info,
                    output_excerpt=excerpt,
                    dispatch=dispatch,
                )
        return WrapperResult(
            exit_code=0,
            command=sanitized_cmd,
            env_label=resolved_env,
            info=[f"命令正常结束 (exit=0): {' '.join(sanitized_cmd)}"],
            output_excerpt=excerpt,
        )

    alerts = [f"--monitor 包装执行异常: {classification}（命令: {Path(sanitized_cmd[0]).name}）"]
    if extra_reason:
        alerts.append(extra_reason)
    info = [f"完整命令: {' '.join(sanitized_cmd)}"]
    if hb_data is not None:
        hb_data = _heartbeat_summary(hb_data, sanitization_cfgs)
        hb_exit = hb_data.get("exit_code")
        hb_updated = hb_data.get("updated_at")
        hb_wh = _format_webhook_status(hb_data.get("webhook_sent"))
        info.append(f"心跳元数据: exit={hb_exit}, updated_at={hb_updated}, 主 webhook={hb_wh}")
    if excerpt:
        info.append(f"输出摘录(已脱敏): {excerpt}")

    dispatch = dispatch_secondary_alerts(
        channels,
        source="monitor_wrapper",
        source_title=f"Monitor Exit {rc}",
        env_label=resolved_env,
        exit_code=rc,
        alerts=alerts,
        info=info,
        now=finished_at,
        sanitization_cfgs=sanitization_cfgs,
        post=post,
    )
    return WrapperResult(
        exit_code=rc,
        command=sanitized_cmd,
        env_label=resolved_env,
        alerts=[sanitize_text(line, sanitization_cfgs, limit=600) for line in alerts],
        info=[sanitize_text(line, sanitization_cfgs, limit=600) for line in info],
        output_excerpt=excerpt,
        dispatch=dispatch,
    )


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name}={raw!r} 不是有效数字") from exc


def _add_heartbeat_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--heartbeat-file",
        default=None,
        help="显式指定 monitor_heartbeat.json 路径（亦可用 COT_MONITOR_HEARTBEAT_FILE）",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="实盘输出目录（解析为 <output-dir>/live/monitor_heartbeat.json）",
    )
    parser.add_argument(
        "--expected-network",
        choices=("testnet", "mainnet"),
        default=None,
        help="期望的环境网络（校验心跳文件归属，防止看错目录）",
    )


def _add_common_channel_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config-dir",
        default=None,
        help="可选配置目录（仅用于最佳努力读取脱敏凭据；配置损坏不影响看门狗运行）",
    )
    parser.add_argument(
        "--env-label",
        default=os.environ.get("COT_ALERT_ENV_LABEL", ""),
        help="告警标题环境标签（check 和 wrap 可从心跳文件或 --expected-network 推断）",
    )
    parser.add_argument(
        "--fallback-webhook-url",
        default=os.environ.get("COT_FALLBACK_WEBHOOK_URL", ""),
        help="二级告警 webhook URL（generic / feishu / telegram；或设 COT_FALLBACK_WEBHOOK_URL）",
    )
    parser.add_argument(
        "--fallback-webhook-format",
        choices=("auto", "generic", "feishu", "telegram"),
        default=os.environ.get("COT_FALLBACK_WEBHOOK_FORMAT", "auto"),
        help="二级 webhook 格式（默认 auto）",
    )
    parser.add_argument(
        "--fallback-telegram-chat-id",
        default=os.environ.get("COT_FALLBACK_TELEGRAM_CHAT_ID", ""),
        help="二级 Telegram webhook 目标 chat_id（或设 COT_FALLBACK_TELEGRAM_CHAT_ID）",
    )
    parser.add_argument(
        "--fallback-feishu-secret",
        default=os.environ.get("COT_FALLBACK_FEISHU_WEBHOOK_SECRET", ""),
        help="二级飞书机器人签名密钥（或设 COT_FALLBACK_FEISHU_WEBHOOK_SECRET）",
    )
    parser.add_argument(
        "--webhook-timeout",
        type=float,
        default=None,
        help=f"二级 webhook HTTP POST 超时秒数（默认 {DEFAULT_WEBHOOK_TIMEOUT_SECONDS:g}）",
    )
    parser.add_argument(
        "--alert-command",
        default=os.environ.get("COT_FALLBACK_ALERT_CMD", ""),
        help="二级外部告警命令钩子（shell=False，通过 stdin JSON 与 COT_ALERT_* 环境变量传参）",
    )
    parser.add_argument(
        "--hook-timeout",
        type=float,
        default=None,
        help=f"外部告警命令钩子超时秒数（默认 {DEFAULT_HOOK_TIMEOUT_SECONDS:g}）",
    )
    parser.add_argument(
        "--dry-run-alerts",
        action="store_true",
        help="演练模式：执行检测/包装并脱敏输出，但不实际发送二级 webhook 或执行告警命令",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="向 stdout 输出结构化 JSON 结果（日志走 stderr）",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="--monitor 外部心跳检测与退出码双通道告警工具（只读/离线，不触碰交易 API）",
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    check_p = sub.add_parser(
        "check",
        help="检查 monitor_heartbeat.json 是否存在、有效、未超时且最近巡检正常",
    )
    _add_heartbeat_args(check_p)
    _add_common_channel_args(check_p)
    check_p.add_argument(
        "--max-age-seconds",
        type=float,
        default=None,
        help=f"允许的最大心跳间隔秒数（默认 {DEFAULT_MAX_AGE_SECONDS:g}，或设 COT_HEARTBEAT_MAX_AGE_SECONDS）",
    )
    check_p.add_argument(
        "--max-future-skew-seconds",
        type=float,
        default=DEFAULT_MAX_FUTURE_SKEW_SECONDS,
        help=f"允许的未来时钟偏差秒数（默认 {DEFAULT_MAX_FUTURE_SKEW_SECONDS:g}）",
    )
    exit_policy = check_p.add_mutually_exclusive_group()
    exit_policy.add_argument(
        "--skip-delivered-exit-alerts",
        action="store_true",
        help="仅在心跳明确记录主 webhook 已送达时跳过非零退出码告警",
    )
    exit_policy.add_argument(
        "--freshness-only",
        action="store_true",
        help="仅检查心跳存活与完整性，不因最近一次退出码非零单独告警",
    )
    check_p.add_argument(
        "--now",
        default=None,
        help="覆盖当前 UTC 时间（带时区 ISO-8601，仅用于回放/测试）",
    )

    wrap_p = sub.add_parser(
        "wrap",
        help="包装运行 --monitor 命令，退出码非零时转发到二级通道并保留原退出码",
    )
    _add_heartbeat_args(wrap_p)
    _add_common_channel_args(wrap_p)
    wrap_p.add_argument(
        "--command-timeout",
        type=float,
        default=DEFAULT_COMMAND_TIMEOUT_SECONDS,
        help=f"被包装命令超时秒数（默认 {DEFAULT_COMMAND_TIMEOUT_SECONDS:g}）",
    )
    wrap_p.add_argument(
        "--verify-heartbeat",
        action="store_true",
        help="命令返回 0 后核验本次心跳（写入器须将环境变量 COT_MONITOR_RUN_ID 原样写入 run_id）",
    )
    wrap_p.add_argument(
        "--max-age-seconds",
        type=float,
        default=None,
        help=f"--verify-heartbeat 允许的最大心跳间隔秒数（默认 {DEFAULT_MAX_AGE_SECONDS:g}）",
    )
    wrap_p.add_argument(
        "--max-future-skew-seconds",
        type=float,
        default=DEFAULT_MAX_FUTURE_SKEW_SECONDS,
        help=f"--verify-heartbeat 允许的未来时钟偏差秒数（默认 {DEFAULT_MAX_FUTURE_SKEW_SECONDS:g}）",
    )
    wrap_p.add_argument(
        "--max-output-chars",
        type=int,
        default=DEFAULT_MAX_OUTPUT_CHARS,
        help=f"告警中附带的脱敏输出尾部最大字符数（默认 {DEFAULT_MAX_OUTPUT_CHARS}）",
    )
    wrap_p.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="待包装执行的命令（请用 -- 分隔，例如 -- cot-testnet --monitor）",
    )
    test_p = sub.add_parser(
        "test",
        help="发送二级通道测试消息，不检查心跳。已配置通道全部送达返回 0，未配置、失败或演练返回 1",
    )
    _add_common_channel_args(test_p)
    return parser


def _build_channels(args: argparse.Namespace) -> AlertChannelConfig:
    webhook_timeout = (
        args.webhook_timeout
        if args.webhook_timeout is not None
        else _env_float("COT_FALLBACK_WEBHOOK_TIMEOUT", DEFAULT_WEBHOOK_TIMEOUT_SECONDS)
    )
    hook_timeout = (
        args.hook_timeout
        if args.hook_timeout is not None
        else _env_float("COT_FALLBACK_HOOK_TIMEOUT", DEFAULT_HOOK_TIMEOUT_SECONDS)
    )
    _require_positive_finite("webhook_timeout", webhook_timeout)
    _require_positive_finite("hook_timeout", hook_timeout)
    return AlertChannelConfig(
        webhook_url=args.fallback_webhook_url or "",
        webhook_format=args.fallback_webhook_format or "auto",
        telegram_chat_id=args.fallback_telegram_chat_id or "",
        feishu_secret=args.fallback_feishu_secret or "",
        webhook_timeout_seconds=webhook_timeout,
        alert_command=args.alert_command or "",
        hook_timeout_seconds=hook_timeout,
        dry_run=bool(args.dry_run_alerts),
    )


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
        force=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    _configure_logging()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        channels = _build_channels(args)
        if args.mode != "test":
            max_age = (
                args.max_age_seconds
                if args.max_age_seconds is not None
                else _env_float("COT_HEARTBEAT_MAX_AGE_SECONDS", DEFAULT_MAX_AGE_SECONDS)
            )
            _require_positive_finite("max_age_seconds", max_age)
            _require_nonnegative_finite("max_future_skew_seconds", args.max_future_skew_seconds)
    except ValueError as exc:
        if args.mode == "test":
            parser.error(str(exc))
        logger.error("[heartbeat] 参数错误: %s", exc)
        return EXIT_CONFIG_ERROR

    sanitization_cfgs = collect_sanitization_cfgs(
        config_dir=args.config_dir,
        channels=channels,
    )

    if args.mode == "test":
        dispatch = dispatch_secondary_alerts(
            channels,
            source="test",
            source_title="[TEST] Secondary Alert",
            env_label=_infer_env_label(explicit=args.env_label),
            exit_code=EXIT_OK,
            alerts=["[TEST] 二级通道测试，未检查心跳"],
            info=[],
            now=datetime.now(UTC),
            sanitization_cfgs=sanitization_cfgs,
        )
        ok = (
            dispatch.attempted
            and not dispatch.dry_run
            and (not channels.webhook_url.strip() or dispatch.webhook_sent is True)
            and (not channels.alert_command.strip() or dispatch.command_sent is True)
        )
        rc = EXIT_OK if ok else EXIT_TEST_FAILED
        if args.json:
            print(json.dumps({"ok": ok, "exit_code": rc, "dispatch": dispatch.as_dict()}, ensure_ascii=False))
        return rc

    if args.mode == "check":
        try:
            now_utc = _coerce_now_utc(args.now)
        except ValueError as exc:
            logger.error("[heartbeat] 参数错误: %s", exc)
            return EXIT_CONFIG_ERROR

        hb_path = resolve_heartbeat_file(
            heartbeat_file=args.heartbeat_file,
            output_dir=args.output_dir,
        )
        result = evaluate_heartbeat(
            hb_path,
            now=now_utc,
            max_age_seconds=max_age,
            max_future_skew_seconds=args.max_future_skew_seconds,
            freshness_only=bool(args.freshness_only),
            skip_delivered_exit_alerts=args.skip_delivered_exit_alerts,
            expected_network=args.expected_network,
            env_label=args.env_label,
            sanitization_cfgs=sanitization_cfgs,
        )
        for line in result.info:
            logger.info("[heartbeat] %s", line)
        for line in result.alerts:
            logger.error("[heartbeat][ALERT] %s", line)

        dispatch = DispatchResult(attempted=False, dry_run=channels.dry_run)
        if result.alerts:
            dispatch = dispatch_secondary_alerts(
                channels,
                source="monitor_heartbeat",
                source_title="Monitor Heartbeat Alert",
                env_label=result.env_label,
                exit_code=result.exit_code,
                alerts=result.alerts,
                info=result.info,
                now=now_utc,
                sanitization_cfgs=sanitization_cfgs,
            )
        else:
            logger.info("[heartbeat] 监控心跳正常")

        if args.json:
            print(json.dumps(result.as_dict(dispatch), ensure_ascii=False))
        return result.exit_code

    # wrap 子命令
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        logger.error("[heartbeat] wrap 子命令缺少待执行命令（请使用 -- 分隔命令）")
        return EXIT_CONFIG_ERROR
    if args.max_output_chars < 0:
        logger.error("[heartbeat] --max-output-chars 不能为负数")
        return EXIT_CONFIG_ERROR

    hb_path: Path | None = None
    if (
        args.heartbeat_file
        or args.output_dir
        or args.verify_heartbeat
        or os.environ.get("COT_MONITOR_HEARTBEAT_FILE", "").strip()
    ):
        hb_path = resolve_heartbeat_file(
            heartbeat_file=args.heartbeat_file,
            output_dir=args.output_dir,
        )

    try:
        wrap_res = wrap_monitor_command(
            command,
            channels=channels,
            command_timeout_seconds=args.command_timeout,
            heartbeat_path=hb_path,
            verify_heartbeat=bool(args.verify_heartbeat),
            max_age_seconds=max_age,
            max_future_skew_seconds=args.max_future_skew_seconds,
            expected_network=args.expected_network,
            env_label=args.env_label,
            max_output_chars=args.max_output_chars,
            sanitization_cfgs=sanitization_cfgs,
            echo_stream=None if args.json else sys.stderr,
        )
    except ValueError as exc:
        logger.error("[heartbeat] 参数错误: %s", exc)
        return EXIT_CONFIG_ERROR

    for line in wrap_res.alerts:
        logger.error("[heartbeat][ALERT] %s", line)
    if args.json:
        print(json.dumps(wrap_res.as_dict(), ensure_ascii=False))
    return wrap_res.exit_code


if __name__ == "__main__":
    sys.exit(main())
