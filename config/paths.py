"""输出/配置路径常量与目录引导（审计 #33 自 common.py 拆出）。

环境变量：CRYPTO_OPTIONS_CONFIG_DIR / CRYPTO_OPTIONS_OUTPUT_DIR
可重定向（测试隔离用）。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("CRYPTO_OPTIONS_CONFIG_DIR", PROJECT_DIR / "config")).expanduser()
OUTPUT_DIR = Path(os.environ.get("CRYPTO_OPTIONS_OUTPUT_DIR", PROJECT_DIR / "output")).expanduser()

CACHE_PATH = OUTPUT_DIR / "cache" / "option_chain.pkl"
UNDERLYING_PATH = OUTPUT_DIR / "cache" / "underlying_close.csv"
WEIGHTS_PATH = OUTPUT_DIR / "substrat" / "positions.csv"
WHEEL_JOURNAL_PATH = OUTPUT_DIR / "substrat" / "wheel_journal.json"
STRATEGY_LEDGER_PATH = OUTPUT_DIR / "substrat" / "strategy_ledger.csv"
LIVE_STATE_PATH = OUTPUT_DIR / "live" / "execution_state.json"
LIVE_LOCK_PATH = OUTPUT_DIR / "live" / "execution.lock"
LIVE_LOG_PATH = OUTPUT_DIR / "live" / "trade.log"
PNL_PATH = OUTPUT_DIR / "backtest" / "pnl.csv"
LEDGER_PATH = OUTPUT_DIR / "backtest" / "ledger.csv"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "default.yaml"


def ensure_output_dirs() -> None:
    for path in [
        CACHE_PATH,
        UNDERLYING_PATH,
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
