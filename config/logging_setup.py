"""根日志器配置（审计 #33 自 common.py 拆出）。"""

from __future__ import annotations

import logging
from pathlib import Path


def log_setup(level: str = "INFO", log_file: Path | None = None) -> None:
    """配置根日志器（幂等：已有 handler 且未要求落盘时跳过）。

    各模块用 ``logger = logging.getLogger(__name__)`` 即可继承配置；
    日志格式带时间戳/级别/模块名，取代散落的 ``[Step3]/[Trade]`` print 前缀。
    """
    root = logging.getLogger()
    if root.handlers and not log_file:
        return
    root.setLevel(level.upper())
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)
    if log_file:
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
