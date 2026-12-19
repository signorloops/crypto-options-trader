"""Process lock for mutating live-account commands."""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from config.paths import LIVE_LOCK_PATH


@contextmanager
def live_execution_lock(path: Path = LIVE_LOCK_PATH, *, scope: str = "") -> Iterator[None]:
    """非阻塞排他锁；scope 只用于报错文案（如账户级锁，审计 B-14）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_file.seek(0)
            owner = lock_file.read().strip() or "unknown"
            where = f"（{scope}）" if scope else ""
            raise RuntimeError(f"另一个实盘进程正在运行{where} (pid={owner})") from exc

        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def live_execution_lock_age(path: Path = LIVE_LOCK_PATH) -> float | None:
    """有实盘进程持锁时返回持锁时长（秒），否则 None。只探测、不持有。

    供只读的 --monitor 判断「执行进行中」：执行途中挂单未完成、本地状态尚未
    落盘，属正常过渡态。持锁时长取锁文件 mtime（获取锁时写入 pid）。
    """
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return max(time.time() - path.stat().st_mtime, 0.0)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return None
