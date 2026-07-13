"""共享配置：路径、品种、配置加载。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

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


def _config_number(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是数值")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是数值") from exc


def _validate_sections(cfg: dict[str, Any], required_sections: set[str]) -> None:
    missing = sorted(required_sections - set(cfg))
    if missing:
        raise ValueError(f"配置缺少 section: {', '.join(missing)}")
    for section in required_sections:
        if not isinstance(cfg[section], dict):
            raise TypeError(f"配置 {section} 必须是 mapping")


def _validate_bounded(values: dict[str, Any]) -> None:
    for name, value in values.items():
        if value is None or not 0.0 <= _config_number(name, value) <= 1.0:
            raise ValueError(f"{name} 必须在 [0, 1] 范围")


def _validate_positive(values: dict[str, Any], integer_names: set[str]) -> None:
    for name, value in values.items():
        number = _config_number(name, value) if value is not None else 0.0
        if number <= 0:
            raise ValueError(f"{name} 必须大于 0")
        if name in integer_names and not number.is_integer():
            raise ValueError(f"{name} 必须是整数")


def _validate_nonnegative(values: dict[str, Any]) -> None:
    for name, value in values.items():
        if value is None or _config_number(name, value) < 0:
            raise ValueError(f"{name} 不能为负数")


def _validate_config_relationships(cfg: dict[str, Any]) -> None:
    if _config_number("tail.rollover_dte", cfg["tail"]["rollover_dte"]) >= _config_number(
        "tail.far_dte",
        cfg["tail"]["far_dte"],
    ):
        raise ValueError("tail.rollover_dte 必须小于 tail.far_dte")
    strict_percentages = {
        "backtest.option_slippage_pct": cfg["backtest"].get("option_slippage_pct"),
        "execution.limit_offset_pct": cfg["execution"].get("limit_offset_pct"),
        "execution.perp_limit_offset_pct": cfg["execution"].get("perp_limit_offset_pct"),
    }
    for name, value in strict_percentages.items():
        if _config_number(name, value) >= 1.0:
            raise ValueError(f"{name} 必须小于 1")


def _validate_execution_config(execution: dict[str, Any]) -> None:
    for key in ("order_type", "perp_order_type"):
        if execution.get(key) not in {"limit", "market"}:
            raise ValueError(f"execution.{key} 必须是 limit 或 market")
    for key in ("fill_timeout_seconds", "fill_poll_interval_seconds"):
        if _config_number(f"execution.{key}", execution.get(key, 0.0)) < 0:
            raise ValueError(f"execution.{key} 不能为负数")
    if not str(execution.get("order_label_prefix", "")).strip():
        raise ValueError("execution.order_label_prefix 不能为空")


def validate_config(cfg: dict[str, Any]) -> None:
    required_sections = {
        "deribit",
        "perp",
        "factor",
        "account",
        "margin",
        "risk",
        "wheel",
        "tail",
        "execution",
        "backtest",
        "data",
    }
    _validate_sections(cfg, required_sections)

    if (
        not cfg.get("universe")
        or not isinstance(cfg["universe"], list)
        or not all(isinstance(item, str) and item.strip() for item in cfg["universe"])
    ):
        raise ValueError("配置 universe 必须是非空列表")
    if _config_number("account.equity_btc", cfg["account"].get("equity_btc")) <= 0:
        raise ValueError("account.equity_btc 必须大于 0")
    if cfg["data"].get("source") not in {"synthetic", "deribit"}:
        raise ValueError("data.source 必须是 synthetic 或 deribit")

    bounded = {
        "factor.iv_rank_min": cfg["factor"].get("iv_rank_min"),
        "factor.volatile_iv_rank": cfg["factor"].get("volatile_iv_rank"),
        "margin.max_mm_pct_calm": cfg["margin"].get("max_mm_pct_calm"),
        "margin.max_mm_pct_volatile": cfg["margin"].get("max_mm_pct_volatile"),
        "margin.tail_mm_offset": cfg["margin"].get("tail_mm_offset"),
        "margin.itm_put_mm_factor": cfg["margin"].get("itm_put_mm_factor"),
        "margin.covered_put_spread_factor": cfg["margin"].get("covered_put_spread_factor"),
        "wheel.put_delta": cfg["wheel"].get("put_delta"),
        "wheel.call_delta": cfg["wheel"].get("call_delta"),
        "wheel.max_sell_delta": cfg["wheel"].get("max_sell_delta"),
        "wheel.volatile_daily_take_profit_pct": cfg["wheel"].get("volatile_daily_take_profit_pct"),
        "tail.put_delta": cfg["tail"].get("put_delta"),
        "tail.call_delta": cfg["tail"].get("call_delta", cfg["tail"].get("put_delta")),
        "tail.premium_pct_to_tail": cfg["tail"].get("premium_pct_to_tail"),
        "backtest.option_slippage_pct": cfg["backtest"].get("option_slippage_pct"),
        "execution.limit_offset_pct": cfg["execution"].get("limit_offset_pct"),
        "execution.perp_limit_offset_pct": cfg["execution"].get("perp_limit_offset_pct"),
    }
    _validate_bounded(bounded)

    positive = {
        "perp.contract_size_usd": cfg["perp"].get("contract_size_usd"),
        "margin.contracts_per_leg": cfg["margin"].get("contracts_per_leg"),
        "margin.min_contracts": cfg["margin"].get("min_contracts"),
        "factor.iv_rank_window": cfg["factor"].get("iv_rank_window"),
        "wheel.weekly_dte": cfg["wheel"].get("weekly_dte"),
        "wheel.daily_max_dte": cfg["wheel"].get("daily_max_dte"),
        "wheel.trend_lookback": cfg["wheel"].get("trend_lookback"),
        "tail.far_dte": cfg["tail"].get("far_dte"),
        "tail.rollover_dte": cfg["tail"].get("rollover_dte"),
        "data.trading_days": cfg["data"].get("trading_days"),
        "data.max_history_days": cfg["data"].get("max_history_days"),
    }
    integer_names = {
        "factor.iv_rank_window",
        "wheel.weekly_dte",
        "wheel.daily_max_dte",
        "wheel.trend_lookback",
        "tail.far_dte",
        "tail.rollover_dte",
        "data.trading_days",
        "data.max_history_days",
    }
    _validate_positive(positive, integer_names)

    nonnegative = {
        "factor.volatile_iv_jump": cfg["factor"].get("volatile_iv_jump"),
        "factor.volatile_daily_move": cfg["factor"].get("volatile_daily_move"),
        "margin.contingency_btc": cfg["margin"].get("contingency_btc"),
        "wheel.min_sell_premium_btc": cfg["wheel"].get("min_sell_premium_btc"),
        "wheel.perp_size_btc": cfg["wheel"].get("perp_size_btc"),
        "tail.min_premium_btc": cfg["tail"].get("min_premium_btc"),
        "tail.roll_max_spread_pct": cfg["tail"].get("roll_max_spread_pct"),
        "execution.min_order_value": cfg["execution"].get("min_order_value"),
        "execution.rebalance_threshold": cfg["execution"].get("rebalance_threshold"),
        "backtest.option_fee_btc_per_contract": cfg["backtest"].get("option_fee_btc_per_contract"),
    }
    _validate_nonnegative(nonnegative)
    _validate_config_relationships(cfg)
    _validate_execution_config(cfg["execution"])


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


def get_universe(cfg: dict | None = None) -> list[str]:
    cfg = cfg or load_config()
    return list(cfg["universe"])
