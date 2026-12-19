"""Process lock for mutating live-account commands."""

from __future__ import annotations

import fcntl
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from config.paths import LIVE_LOCK_PATH

logger = logging.getLogger(__name__)

LOCK_TAG_BIND_ONLY = "bind-environment"
_HELD_LOCK_FILES: dict[Path, TextIO] = {}


def lock_has_live_history(content: str, path: Path) -> bool:
    """仅明确的预绑定记录豁免漏跑检查。已存在的空文件也可能源于旧写入中断。"""
    if not content.strip():
        logger.warning("%s 锁文件为空，按已有实盘历史处理", path)
    return not content.strip().endswith(LOCK_TAG_BIND_ONLY)


@contextmanager
def live_execution_lock(
    path: Path = LIVE_LOCK_PATH,
    *,
    scope: str = "",
    record_history: bool = True,
) -> Iterator[None]:
    """非阻塞排他锁；scope 只用于报错文案（如账户级锁，审计 B-14）。

    ``record_history=False``（预绑定或尚未通过执行前置检查）：
    若此前锁文件不存在或仅含 bind-only 标记，则在锁文件内容中标注 ``bind-environment``，
    避免 ``--monitor`` 把预绑定当成「此前跑过实盘」而误报漏跑；若此前已有实盘记录则保留。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # 禁用 O_APPEND，晋升时允许从头覆盖标签，避免截断造成计时空窗。
    try:
        handle = path.open("x+", encoding="utf-8")
        created = True
    except FileExistsError:
        handle = path.open("r+", encoding="utf-8")
        created = False
    with handle as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_file.seek(0)
            owner = lock_file.read().strip() or "unknown"
            where = f"（{scope}）" if scope else ""
            raise RuntimeError(f"另一个实盘进程正在运行{where} (pid={owner})") from exc

        lock_file.seek(0)
        previous = lock_file.read().strip()
        had_live_history = (not created or bool(previous)) and lock_has_live_history(previous, path)
        lock_file.seek(0)
        lock_file.truncate()
        if record_history or had_live_history:
            lock_file.write(str(os.getpid()))
        else:
            lock_file.write(f"{os.getpid()} {LOCK_TAG_BIND_ONLY}")
        lock_file.flush()
        resolved = path.resolve()
        _HELD_LOCK_FILES[resolved] = lock_file
        try:
            yield
        finally:
            _HELD_LOCK_FILES.pop(resolved, None)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def mark_live_lock_history(path: Path | None = None) -> bool:
    """将当前进程持有的目录锁晋升为「已运行过实盘」（移除 bind-environment 标签，审计 R-02）。

    通过已持锁句柄原地改写，不 unlink、不重开句柄，保持 flock 与 inode 不变；
    若当前进程未持有该锁则不操作并返回 False。
    """
    import config.paths as _paths

    target = (_paths.LIVE_LOCK_PATH if path is None else Path(path)).resolve()
    lock_file = _HELD_LOCK_FILES.get(target)
    if lock_file is None:
        return False
    lock_file.seek(0)
    if not lock_file.read().strip().endswith(LOCK_TAG_BIND_ONLY):
        return True
    # 用获取锁时的 mtime 替换预绑定标签。新记录比原记录长，一次覆盖，无需截断。
    acquired_ns = os.fstat(lock_file.fileno()).st_mtime_ns
    lock_file.seek(0)
    lock_file.write(f"{os.getpid()} since_ns={acquired_ns:019d}")
    lock_file.flush()
    return True


def live_execution_lock_age(path: Path = LIVE_LOCK_PATH) -> float | None:
    """有实盘进程持锁时返回持锁时长（秒），否则 None。只探测、不持有。

    供只读的 --monitor 判断「执行进行中」：执行途中挂单未完成、本地状态尚未
    落盘，属正常过渡态。晋升后使用保存的获取时间，旧锁和未晋升锁使用 mtime。
    """
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            # 先取 mtime 再读锁内容，跨越晋升时也能得到同一个起点。
            acquired = os.fstat(lock_file.fileno()).st_mtime
            _, sep, since_ns = lock_file.read().strip().partition(" since_ns=")
            if sep and since_ns.isascii() and since_ns.isdigit() and len(since_ns) == 19:
                acquired = int(since_ns) / 1_000_000_000
            return max(time.time() - acquired, 0.0)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return None
