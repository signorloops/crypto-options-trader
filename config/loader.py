"""配置加载：default.yaml + account.yaml 合并 + 环境变量覆盖（审计 #33 自 common.py 拆出）。"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

import yaml

from config import schema
from config.paths import CONFIG_DIR, DEFAULT_CONFIG_PATH


def load_config(path: Path | None = None) -> dict[str, Any]:
    """加载 YAML 配置，account.yaml 存在时合并覆盖。

    环境变量回退（P2-27）：DERIBIT_API_KEY / DERIBIT_API_SECRET 优先于
    account.yaml 明文；account.yaml 存在时自动收紧权限为 0600。
    """
    path = path or DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise TypeError(f"配置文件 {path} 顶层必须是 mapping")

    account_path = CONFIG_DIR / "account.yaml"
    if account_path.exists():
        # 凭证文件权限收紧：默认 umask 0644 会让 api_secret 对同机其他用户可读
        with contextlib.suppress(OSError):
            account_path.chmod(0o600)
        with open(account_path, encoding="utf-8") as fh:
            account_cfg = yaml.safe_load(fh) or {}
        if not isinstance(account_cfg, dict):
            raise TypeError(f"配置文件 {account_path} 顶层必须是 mapping")
        cfg = _deep_merge(cfg, account_cfg)

    # 环境变量优先于文件（不落地、可注入容器/CI）
    deribit = cfg.setdefault("deribit", {})
    env_key = os.environ.get("DERIBIT_API_KEY")
    env_secret = os.environ.get("DERIBIT_API_SECRET")
    if env_key:
        deribit["api_key"] = env_key
    if env_secret:
        deribit["api_secret"] = env_secret

    monitor = cfg.setdefault("monitor", {})
    for env_name, key in (
        ("COT_ALERT_WEBHOOK_URL", "webhook_url"),
        ("COT_ALERT_WEBHOOK_FORMAT", "webhook_format"),
        ("COT_TELEGRAM_CHAT_ID", "telegram_chat_id"),
        ("COT_FEISHU_WEBHOOK_SECRET", "feishu_secret"),
    ):
        env_val = os.environ.get(env_name)
        if env_val:
            monitor[key] = env_val

    validate_config(cfg)
    return cfg


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def validate_config(cfg: dict[str, Any]) -> None:
    """严格校验配置：schema 驱动，拒绝未知键以防 yaml 拼写错误被静默吞掉。"""
    schema.validate(cfg)
