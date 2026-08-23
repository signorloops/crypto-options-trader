"""step1 pickle cache 的读写（从 step1_data.py 拆出，供 strategy 包等复用）。"""

from __future__ import annotations

import os
import pickle
from pathlib import Path

import pandas as pd

from common import CACHE_PATH, UNDERLYING_PATH, ensure_output_dirs
from models.symbols import OptionChainSnapshot


def save_cache(
    underlying_close: pd.DataFrame,
    snapshots: list[OptionChainSnapshot],
    path=CACHE_PATH,
    *,
    funding_8h: pd.Series | None = None,
    delivery_prices: pd.Series | None = None,
    data_source: str | None = None,
) -> Path:
    ensure_output_dirs()
    cache: dict = {"underlying_close": underlying_close, "snapshots": snapshots}
    if funding_8h is not None and len(funding_8h) > 0:
        cache["funding_8h"] = funding_8h
    if delivery_prices is not None and len(delivery_prices) > 0:
        cache["delivery_prices"] = delivery_prices
    if data_source:
        cache["data_source"] = data_source
    # 原子写：tmp + replace，避免 --plan/--status 并发读到半截文件（P2-26）
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as fh:
        pickle.dump(cache, fh)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)
    underlying_close.to_csv(UNDERLYING_PATH)
    return path


def load_cache(path=CACHE_PATH) -> dict:
    with open(path, "rb") as fh:
        return pickle.load(fh)
