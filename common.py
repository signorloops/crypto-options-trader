"""共享配置：路径、品种、配置加载。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import yaml

from config import schema

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("CRYPTO_OPTIONS_CONFIG_DIR", PROJECT_DIR / "config")).expanduser()
OUTPUT_DIR = Path(os.environ.get("CRYPTO_OPTIONS_OUTPUT_DIR", PROJECT_DIR / "output")).expanduser()

CACHE_PATH = OUTPUT_DIR / "cache" / "option_chain.pkl"
UNDERLYING_PATH = OUTPUT_DIR / "cache" / "underlying_close.csv"
FACTOR_PATH = OUTPUT_DIR / "factor" / "signal.csv"
WEIGHTS_PATH = OUTPUT_DIR / "substrat" / "positions.csv"
WHEEL_JOURNAL_PATH = OUTPUT_DIR / "substrat" / "wheel_journal.json"
STRATEGY_LEDGER_PATH = OUTPUT_DIR / "substrat" / "strategy_ledger.csv"
LIVE_STATE_PATH = OUTPUT_DIR / "live" / "execution_state.json"
LIVE_LOCK_PATH = OUTPUT_DIR / "live" / "execution.lock"
LIVE_LOG_PATH = OUTPUT_DIR / "live" / "trade.log"
PNL_PATH = OUTPUT_DIR / "backtest" / "pnl.csv"
LEDGER_PATH = OUTPUT_DIR / "backtest" / "ledger.csv"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "default.yaml"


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
        import contextlib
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


def log_setup(level: str = "INFO", log_file: Path | None = None) -> None:
    """配置根日志器（幂等：已有 handler 且未要求落盘时跳过）。

    各模块用 ``logger = logging.getLogger(__name__)`` 即可继承配置；
    日志格式带时间戳/级别/模块名，取代散落的 ``[Step3]/[Trade]`` print 前缀。
    """
    root = logging.getLogger()
    if root.handlers and not log_file:
        return
    root.setLevel(level.upper())
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    if log_file:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)


def ensure_output_dirs() -> None:
    for path in [
        CACHE_PATH,
        UNDERLYING_PATH,
        FACTOR_PATH,
        WEIGHTS_PATH,
        WHEEL_JOURNAL_PATH,
        STRATEGY_LEDGER_PATH,
        LIVE_STATE_PATH,
        LIVE_LOCK_PATH,
        LIVE_LOG_PATH,
        PNL_PATH,
        LEDGER_PATH,
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
