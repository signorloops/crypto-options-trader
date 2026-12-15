"""落盘/回读耐久性协议的唯一实现（审计 duplication 维度 #4 的骨架收口）。

execution/live_state.py（JSON）与 data/cache.py（pickle）曾各自完整维护一份
「tmp + fsync + .bak 轮转 + 目录 fsync」的原子写，以及「主文件损坏 → .bak 回退」
的读回退；两侧逐行等价、仅序列化细节不同，靠注释互相指向（「原子写对齐
execution/live_state.py」）人肉比对，改一侧漏一侧即为静默漂移。

协议骨架（顺序、fsync 语义、异常边界）集中于此，序列化差异由调用方回调承载：
- ``writer`` 只负责把 payload 序列化进已打开的句柄（json.dumps / pickle.dump）；
- cache 的 ``reader`` 自行捕获序列化异常并转 None。实盘状态需要区分缺失与损坏，
  由 LiveExecutionState.load 单独判断备份是否只供核对，禁止自动回滚。

句柄统一以二进制打开（``"wb"``）：文本侧（JSON）写入 ``str.encode("utf-8")``
字节，内容与原文本模式逐字节一致；pickle 本就必须二进制。
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

logger = logging.getLogger(__name__)


def durable_fsync(fd: int) -> None:
    """把 fd 的数据真正写到存储介质。

    macOS 的 fsync(2) 只把数据交给磁盘，盘内缓存仍可能在掉电时丢失或乱序写回；
    要落盘需 fcntl(F_FULLFSYNC)（specs/tla/AtomicSave.tla F7：只用 os.fsync 时，
    save() 返回后掉电，主文件与 .bak 可能同时不可读）。文件系统不支持时回退 os.fsync。
    """
    if sys.platform == "darwin":
        import fcntl

        full = getattr(fcntl, "F_FULLFSYNC", None)
        if full is not None:
            try:
                fcntl.fcntl(fd, full)
                return
            except OSError:
                pass
    os.fsync(fd)


def atomic_replace(
    path: Path,
    writer: Callable[[IO[bytes]], None],
    *,
    rotate_backup: bool = True,
) -> Path:
    """原子替换 ``path``：tmp 写入 + 数据块 fsync + 旧文件轮转 .bak + rename + 目录 fsync。

    1) tmp + 数据块 fsync 先于 rename：否则掉电时 rename 元数据可先于数据落盘，
       留下空/截断主文件且 .tmp 已被消耗（审计 P0-4）；
    2) rename 前保留上一版完好文件为 ``.bak``（``rotate_backup=False`` 时跳过，
       防止损坏主文件覆盖唯一可用备份，审计 B-02）：主文件损坏时读方
       （load_with_bak）可无损回退到上一检查点；
    3) 目录项 fsync：保证 rename 本身落盘（掉电后目录不回到旧状态）；
       某些文件系统不支持目录 fsync，静默忽略——文件级 fsync 已兜底。
    所有 fsync 走 durable_fsync（macOS 用 F_FULLFSYNC）；.bak 也落盘，否则掉电后
    它可能是截断的拷贝，主文件损坏时无从回退。
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as fh:
        writer(fh)
        fh.flush()
        durable_fsync(fh.fileno())
    if rotate_backup and path.exists():
        bak = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, bak)
        with open(bak, "rb") as bak_fh:
            durable_fsync(bak_fh.fileno())
    tmp.replace(path)
    _fsync_parent_dir(path)
    return path


def _fsync_parent_dir(path: Path) -> None:
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        durable_fsync(dir_fd)
    except OSError:
        pass  # 某些文件系统不支持目录 fsync；文件级 fsync 已兜底
    finally:
        os.close(dir_fd)


def durable_append_line(path: Path, line: str) -> Path:
    """持久化追加单行文本（JSONL 等独立事件日志，审计 B-02）：write + flush + fsync + 目录 fsync。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (line.rstrip("\r\n") + "\n").encode("utf-8")
    with open(path, "ab") as fh:
        fh.write(payload)
        fh.flush()
        durable_fsync(fh.fileno())
    _fsync_parent_dir(path)
    return path


def load_with_bak(path: Path, reader: Callable[[Path], Any | None]) -> Any | None:
    """读 ``path``；损坏/缺失时回退 ``.bak``，双败返回 None（fail-closed）。

    ``reader`` 返回 None 表示「该文件不存在/不可解析/内容不合规」，抛出的
    异常应在其内部捕获为 None（两侧异常集因此可以不同）。回退成功时告警；
    双败返回 None，由调用方走各自的冷启动/重建路径。
    """
    payload = reader(path)
    if payload is None:
        payload = reader(path.with_suffix(path.suffix + ".bak"))
        if payload is not None:
            logger.warning("主文件 %s 损坏或读取失败，已从 .bak 备份恢复", path)
    return payload
