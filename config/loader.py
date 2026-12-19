"""配置加载：default.yaml + overrides.yaml + account.yaml 合并 + 环境变量覆盖（审计 #33 自 common.py 拆出）。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from config import schema
from config.paths import CONFIG_DIR, DEFAULT_CONFIG_PATH

logger = logging.getLogger(__name__)


def live_config_json(cfg: dict) -> str:
    """只审计决策及执行参数。排除凭据、通知渠道、动态账户权益等。"""
    public = {key: cfg[key] for key in (
        "universe", "perp", "factor", "margin", "risk", "wheel", "tail", "execution", "backtest", "data",
    ) if key in cfg}
    # 审计 B-14：host 进摘要（换主机即视为配置变化）；账户身份由输出目录的环境绑定强制核对，不进摘要
    public["deribit"] = {k: v for k, v in cfg.get("deribit", {}).items() if k in {"currency", "perp_symbol", "testnet", "host"}}
    return json.dumps(public, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def live_config_hash(cfg: dict) -> str:
    return hashlib.sha256(live_config_json(cfg).encode()).hexdigest()


def _read_mapping(path: Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise TypeError(f"配置文件 {path} 顶层必须是 mapping")
    return data


_SENSITIVE_KEY_PARTS = ("key", "secret", "token", "webhook", "password", "chat_id")


def _flatten(mapping: dict, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    leaves: list[tuple[tuple[str, ...], Any]] = []
    for key, value in mapping.items():
        path = (*prefix, str(key))
        if isinstance(value, dict) and value:
            leaves.extend(_flatten(value, path))
        else:
            leaves.append((path, value))
    return leaves


def legacy_config_drift(cfg: dict, *, config_dir: Path | None = None) -> list[str]:
    """环境目录旧版 default.yaml 中、未被当前生效配置承接的有效差异（审计 B-15），已脱敏。

    旧部署把整份 default.yaml 放在环境目录里覆盖网络 / 风险参数；现加载顺序只认包内默认 +
    overrides.yaml + account.yaml，旧文件被忽略、合并结果静默改用包内默认值。逐叶子键比对
    旧文件与生效配置：值不同或生效配置已无此键即为差异。凭据 / 通知类键不输出取值。
    无旧文件、或旧文件与生效配置一致（含已迁移到 overrides.yaml）时返回空列表。
    """
    legacy = (config_dir if config_dir is not None else CONFIG_DIR) / "default.yaml"
    if legacy == DEFAULT_CONFIG_PATH or not legacy.is_file():
        return []
    try:
        old = _read_mapping(legacy)
    except Exception as exc:  # 旧文件本身读不了：同样不能证明已迁移
        return [f"{legacy} 无法解析（{type(exc).__name__}）"]
    drift: list[str] = []
    for path, old_value in _flatten(old):
        node: Any = cfg
        present = True
        for part in path:
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                present = False
                break
        if present and node == old_value:
            continue
        dotted = ".".join(path)
        if any(part in dotted.lower() for part in _SENSITIVE_KEY_PARTS):
            drift.append(f"{dotted}: 旧值与生效值不同（已脱敏）" if present else f"{dotted}: 生效配置无此键（已脱敏）")
        elif present:
            drift.append(f"{dotted}: 旧文件 {old_value!r} ≠ 生效 {node!r}")
        else:
            drift.append(f"{dotted}: 旧文件 {old_value!r}，生效配置无此键")
    return drift


def load_strategy_config(path: Path | None = None) -> dict[str, Any]:
    """读取版本化默认值和环境差异，模拟账户不加载凭据和 webhook 环境变量。"""
    cfg = _read_mapping(path or DEFAULT_CONFIG_PATH)
    legacy = CONFIG_DIR / "default.yaml"
    if path is None and legacy != DEFAULT_CONFIG_PATH and legacy.is_file():
        logger.warning("忽略环境目录的 %s，请将有意覆盖的键移至 overrides.yaml", legacy)
    overrides = CONFIG_DIR / "overrides.yaml"
    if overrides.is_file():
        cfg = _deep_merge(cfg, _read_mapping(overrides))
    return cfg


def load_config(path: Path | None = None, *, require_testnet_account: bool = False) -> dict[str, Any]:
    """加载 YAML 配置，account.yaml 存在时合并覆盖。

    环境变量回退（P2-27）：DERIBIT_API_KEY / DERIBIT_API_SECRET 优先于
    account.yaml 明文；account.yaml 存在时自动收紧权限为 0600。
    """
    cfg = load_strategy_config(path)
    account_path = CONFIG_DIR / "account.yaml"
    account_cfg = {}
    if account_path.is_file():
        account_cfg = _read_mapping(account_path)
    account_deribit = account_cfg.get("deribit")
    if require_testnet_account and (not isinstance(account_deribit, dict) or account_deribit.get("testnet") is not True):
        raise ValueError("拒绝演练：account.yaml 必须显式设置 deribit.testnet: true")
    if account_cfg:
        with contextlib.suppress(OSError):
            account_path.chmod(0o600)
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
