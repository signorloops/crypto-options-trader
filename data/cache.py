"""step1 pickle cache 的读写（从 step1_data.py 拆出，供 strategy 包等复用）。"""

from __future__ import annotations

import logging
import pickle
from pathlib import Path

import pandas as pd

from config.paths import CACHE_PATH, UNDERLYING_PATH, ensure_output_dirs
from io_durability import atomic_replace, load_with_bak
from models.symbols import OptionChainSnapshot

logger = logging.getLogger(__name__)


def save_cache(
    underlying_close: pd.DataFrame,
    snapshots: list[OptionChainSnapshot],
    path=CACHE_PATH,
    *,
    funding_8h: pd.Series | None = None,
    delivery_prices: pd.Series | None = None,
    iv_history: pd.Series | None = None,
    data_source: str | None = None,
    environment: dict | None = None,
) -> Path:
    """environment：实盘 cache 的网络标签（审计 B-14，``config.environment.market_environment``）。"""
    ensure_output_dirs()
    cache: dict = {"underlying_close": underlying_close, "snapshots": snapshots}
    if funding_8h is not None and len(funding_8h) > 0:
        cache["funding_8h"] = funding_8h
    if delivery_prices is not None and len(delivery_prices) > 0:
        cache["delivery_prices"] = delivery_prices
    if iv_history is not None and len(iv_history) > 0:
        cache["iv_history"] = iv_history
    if data_source:
        cache["data_source"] = data_source
    if environment:
        cache["environment"] = dict(environment)
    # 原子写协议（tmp + fsync + .bak 轮转 + 目录 fsync）见 io_durability.atomic_replace，
    # 与 execution/live_state.py 共用同一骨架（审计：此前两份手写逐行等价靠人肉比对）。
    atomic_replace(path, lambda fh: pickle.dump(cache, fh))
    # 人工检查用的 close CSV 与 pickle 同目录（研究 cache → UNDERLYING_PATH；实盘 cache 各自一份）
    underlying_close.to_csv(UNDERLYING_PATH if Path(path) == CACHE_PATH else Path(path).with_name("underlying_close.csv"))
    return path


def load_cache(path=CACHE_PATH) -> dict | None:
    """读取缓存；主文件损坏时回退 .bak，双败返回 None（协议见 io_durability.load_with_bak）。

    修复前裸 pickle.load：掉电/截断导致的 EOFError / UnpicklingError 直接炸穿
    step2/step4/run_trade 的所有入口，--plan/--status 通道一并锁死。json 场景的
    (OSError, ValueError) 对 pickle 不完备——损坏数据抛 UnpicklingError
    （PickleError 子类）、截断抛 EOFError，故 reader 捕获其严格超集。
    """
    return load_with_bak(path, _read_payload)


def _read_payload(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        with open(path, "rb") as fh:
            payload = pickle.load(fh)
    except (OSError, ValueError, EOFError, pickle.PickleError) as exc:
        logger.warning("缓存文件 %s 无法解析（可能损坏）: %s", path, exc)
        return None
    return payload if isinstance(payload, dict) else None
