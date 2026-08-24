"""step1 pickle cache 的读写（从 step1_data.py 拆出，供 strategy 包等复用）。"""

from __future__ import annotations

import logging
import os
import pickle
import shutil
from pathlib import Path

import pandas as pd

from common import CACHE_PATH, UNDERLYING_PATH, ensure_output_dirs
from models.symbols import OptionChainSnapshot

logger = logging.getLogger(__name__)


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
    # 原子写对齐 execution/live_state.py（审计：save 原子性弱于 live_state）：
    # 1) tmp + 数据块 fsync 先于 rename，否则掉电时 rename 元数据可先落盘，
    #    留下空/截断主文件且 .tmp 已被消耗；
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as fh:
        pickle.dump(cache, fh)
        fh.flush()
        os.fsync(fh.fileno())
    # 2) 保留上一版完好缓存为 .bak：主文件损坏时 load_cache() 可回退到上一检查点
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    tmp.replace(path)
    # 3) 目录项 fsync：保证 rename 本身落盘（掉电后目录不回到旧状态）
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        dir_fd = None
    if dir_fd is not None:
        try:
            os.fsync(dir_fd)
        except OSError:
            pass  # 某些文件系统不支持目录 fsync；文件级 fsync 已兜底
        finally:
            os.close(dir_fd)
    underlying_close.to_csv(UNDERLYING_PATH)
    return path


def load_cache(path=CACHE_PATH) -> dict | None:
    """读取缓存；主文件损坏时回退 .bak，双败返回 None（对齐 live_state）。

    修复前裸 pickle.load：掉电/截断导致的 EOFError / UnpicklingError 直接炸穿
    step2/step4/run_trade 的所有入口，--plan/--status 通道一并锁死。json 场景的
    (OSError, ValueError) 对 pickle 不完备——损坏数据抛 UnpicklingError
    （PickleError 子类）、截断抛 EOFError，故此处捕获其严格超集。
    """
    payload = _read_payload(path)
    if payload is None:
        payload = _read_payload(path.with_suffix(path.suffix + ".bak"))
        if payload is not None:
            logger.warning("主缓存文件损坏或读取失败，已从 .bak 备份恢复")
    return payload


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
