"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from common import LIVE_STATE_PATH, ensure_output_dirs
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol

logger = logging.getLogger(__name__)


@dataclass
class LiveExecutionState:
    decision_date: str = ""
    status: str = "confirmed"
    desired_positions: dict[str, float] = field(default_factory=dict)
    actual_positions: dict[str, float] = field(default_factory=dict)
    order_ids: list[str] = field(default_factory=list)
    fills: list[dict] = field(default_factory=list)
    gross_option_cashflow_btc: float = 0.0
    phase: str = ""
    regime: str = "normal"
    updated_at: str = ""
    # P0-5：committed WheelState + wings 快照；缺省 None = 冷启动 mark-replay。
    strategy: dict | None = None
    strategy_committed_at: str = ""
    version: int = 2

    @classmethod
    def load(cls, path: Path = LIVE_STATE_PATH) -> "LiveExecutionState | None":
        """读取持久化状态；主文件损坏时回退 .bak，双败返回 None（fail-closed）。

        修复前 load() 裸 json.loads：掉电/截断导致的 JSONDecodeError(ValueError)
        逃过 run_trade 所有 except RuntimeError，此后 --execute/--status/--adopt-state
        每次运行硬失败，官方恢复通道被一并锁死，只能手工删文件（fills/权利金
        现金流历史永久丢失）。fills 按 order_id 去重，.bak 回退最多丢最后一次
        save 的增量，positions 对账会暴露任何残差。
        """
        payload = cls._read_payload(path)
        if payload is None:
            payload = cls._read_payload(path.with_suffix(path.suffix + ".bak"))
            if payload is not None:
                logger.warning("主状态文件损坏或读取失败，已从 .bak 备份恢复")
        if payload is None:
            return None
        if "actual_option_cashflow_btc" in payload:
            payload["gross_option_cashflow_btc"] = payload.pop("actual_option_cashflow_btc")
        supported = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in supported})

    @staticmethod
    def _read_payload(path: Path) -> dict | None:
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("状态文件 %s 无法解析（可能损坏）", path)
            return None
        return payload if isinstance(payload, dict) else None

    def save(self, path: Path = LIVE_STATE_PATH) -> None:
        ensure_output_dirs()
        self.updated_at = datetime.now(timezone.utc).isoformat()
        tmp = path.with_suffix(path.suffix + ".tmp")
        # fsync 数据块先于 rename：否则掉电时 rename 元数据可先于数据落盘，
        # 留下空/截断主文件且 .tmp 已被消耗（审计 P0-4）。
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(self), indent=2, sort_keys=True))
            fh.flush()
            os.fsync(fh.fileno())
        # 保留上一版完好状态为 .bak：主文件损坏时 load() 可无损回退到上一检查点
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        tmp.replace(path)
        # 目录项 fsync：保证 rename 本身落盘（掉电后目录不回到旧状态）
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


def positions_match(
    expected: dict[str, float],
    actual: dict[str, float],
    *,
    valuation_date: str,
    option_tolerance: float = 0.1,
    perp_tolerance: float = 1.0,
) -> tuple[bool, list[str]]:
    """Compare persisted and exchange positions, ignoring already expired options."""
    mismatches: list[str] = []
    for symbol in sorted(set(expected) | set(actual)):
        exp_qty = float(expected.get(symbol, 0.0))
        act_qty = float(actual.get(symbol, 0.0))
        tolerance = perp_tolerance if symbol == PERP_COL else option_tolerance
        if abs(exp_qty - act_qty) < tolerance:
            continue
        parsed = parse_option_symbol(symbol)
        if parsed and parsed.expiry_str <= valuation_date.replace("-", "") and abs(act_qty) < tolerance:
            continue
        mismatches.append(f"{symbol}: state={exp_qty:+g}, exchange={act_qty:+g}")
    return not mismatches, mismatches


def position_residuals(
    expected: dict[str, float],
    actual: dict[str, float],
    *,
    option_tolerance: float = 0.1,
    perp_tolerance: float = 1.0,
) -> list[str]:
    """Within-tolerance but non-zero residuals — fills accepted as 'matched' that
    aren't exact. Surfacing these prevents an orphan/overshoot fill from being
    silently absorbed as a clean 'confirmed' (e.g. an untracked order that later
    filled a few extra tenths of a contract)."""
    residuals: list[str] = []
    for symbol in sorted(set(expected) | set(actual)):
        exp_qty = float(expected.get(symbol, 0.0))
        act_qty = float(actual.get(symbol, 0.0))
        diff = abs(act_qty - exp_qty)
        if diff <= 0:
            continue
        tolerance = perp_tolerance if symbol == PERP_COL else option_tolerance
        if diff < tolerance:
            residuals.append(f"{symbol}: 残差 {act_qty - exp_qty:+g} (容差 {tolerance:g} 内)")
    return residuals
