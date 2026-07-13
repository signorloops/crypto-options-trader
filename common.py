"""共享配置：路径、品种、配置加载。"""

from __future__ import annotations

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
PNL_PATH = OUTPUT_DIR / "backtest" / "pnl.csv"
LEDGER_PATH = OUTPUT_DIR / "backtest" / "ledger.csv"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "default.yaml"


def load_config(path: Path | None = None) -> dict[str, Any]:
    """加载 YAML 配置，account.yaml 存在时合并覆盖。"""
    path = path or DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise TypeError(f"配置文件 {path} 顶层必须是 mapping")

    account_path = CONFIG_DIR / "account.yaml"
    if account_path.exists():
        with open(account_path, encoding="utf-8") as fh:
            account_cfg = yaml.safe_load(fh) or {}
        if not isinstance(account_cfg, dict):
            raise TypeError(f"配置文件 {account_path} 顶层必须是 mapping")
        cfg = _deep_merge(cfg, account_cfg)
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
        PNL_PATH,
        LEDGER_PATH,
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
