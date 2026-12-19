"""输出/配置路径常量与目录引导（审计 #33 自 common.py 拆出）。

环境变量：CRYPTO_OPTIONS_CONFIG_DIR / CRYPTO_OPTIONS_OUTPUT_DIR / CRYPTO_OPTIONS_LOCK_DIR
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
# 实盘（data.source=deribit）专用 cache（硬伤审查 #7）：此前实盘 run_step1 与研究
# 流水线共用 CACHE_PATH——一次 --plan 就把研究用的 synthetic/historical 数据换成
# 1 日 Deribit 快照，研究结果静默改变；反之研究重跑也会冲掉实盘的 IV 历史。
LIVE_CACHE_PATH = OUTPUT_DIR / "live" / "option_chain.pkl"
WEIGHTS_PATH = OUTPUT_DIR / "substrat" / "positions.csv"
WHEEL_JOURNAL_PATH = OUTPUT_DIR / "substrat" / "wheel_journal.json"
STRATEGY_LEDGER_PATH = OUTPUT_DIR / "substrat" / "strategy_ledger.csv"
LIVE_STATE_PATH = OUTPUT_DIR / "live" / "execution_state.json"
LIVE_LOCK_PATH = OUTPUT_DIR / "live" / "execution.lock"
LIVE_LOG_PATH = OUTPUT_DIR / "live" / "trade.log"
# 账户级锁目录（审计 B-14）：与输出目录无关的本机固定位置，同一账户的不同输出目录据此互斥
ACCOUNT_LOCK_DIR = Path(
    os.environ.get("CRYPTO_OPTIONS_LOCK_DIR", Path.home() / ".crypto-options-trader" / "locks")
).expanduser()
PNL_PATH = OUTPUT_DIR / "backtest" / "pnl.csv"
LEDGER_PATH = OUTPUT_DIR / "backtest" / "ledger.csv"
DEFAULT_CONFIG_PATH = PROJECT_DIR / "config" / "default.yaml"


def ensure_output_dirs() -> None:
    for path in [
        CACHE_PATH,
        UNDERLYING_PATH,
        LIVE_CACHE_PATH,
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


def cache_path_for(cfg: dict | None) -> Path:
    """按数据源选择 cache：deribit（实盘拉数）→ LIVE_CACHE_PATH，其余 → CACHE_PATH。"""
    source = str(((cfg or {}).get("data") or {}).get("source", "synthetic")).lower()
    return LIVE_CACHE_PATH if source == "deribit" else CACHE_PATH
