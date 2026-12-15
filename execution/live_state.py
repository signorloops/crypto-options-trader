"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path

from config.paths import LIVE_STATE_PATH, ensure_output_dirs
from io_durability import atomic_replace
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol

logger = logging.getLogger(__name__)


class StateReadError(RuntimeError):
    """存在状态文件但无法安全续跑。不得转入冷启动或紧急交易。"""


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
    # 审查 P1-1：partial 时本轮 propose 出的策略状态（未 commit）。次日自动收敛用它
    # 找回当日新开腿的 tenor / exit policy / 止盈与本轮的 lots 变化；其余状态一律为 None。
    pending_strategy: dict | None = None
    # 只追加的审计记录：自动收敛（auto_converge）、降风险通道（emergency_reduce）。
    audit_log: list[dict] = field(default_factory=list)
    version: int = 2
    config_hash: str = ""
    recovered_from_backup: bool = field(default=False, init=False, repr=False)

    @classmethod
    def load(cls, path: Path = LIVE_STATE_PATH, *, allow_backup: bool = False) -> LiveExecutionState | None:
        """只有两份文件都不存在才允许冷启动。备份只供显式只读检查。"""
        unreadable = False
        for candidate in (path, path.with_suffix(path.suffix + ".bak")):
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(payload, dict) or not cls._valid_payload(payload):
                    raise ValueError("状态结构无效")
            except FileNotFoundError:
                if not candidate.is_symlink():
                    continue
                unreadable = True
                continue
            except (OSError, ValueError) as exc:
                logger.warning("状态文件 %s 不可读: %s", candidate, exc)
                unreadable = True
                continue

            cls._migrate_payload(payload)
            supported = {item.name for item in fields(cls) if item.init}
            state = cls(**{key: value for key, value in payload.items() if key in supported})
            if candidate != path:
                if not allow_backup:
                    raise StateReadError(f"{path} 不可读或缺失，须人工核对 .bak、补齐成交并恢复主文件")
                state.recovered_from_backup = True
                logger.warning("仅供核对，读取旧检查点 %s", candidate)
            return state
        if unreadable:
            raise StateReadError(f"{path} 不可读且无有效备份，拒绝冷启动，请人工恢复")
        return None

    @staticmethod
    def _valid_payload(payload: dict) -> bool:
        # 兼容 v1 现金流记录和只有日期、状态的旧检查点，拒绝无关 JSON。
        if not (
            "actual_option_cashflow_btc" in payload
            or {"decision_date", "status"} <= payload.keys()
            or {"actual_positions", "fills"} <= payload.keys()
        ):
            return False
        if payload.get("status", "confirmed") not in ("confirmed", "partial"):
            return False
        for key in ("desired_positions", "actual_positions"):
            positions = payload.get(key, {})
            if not isinstance(positions, dict) or not all(
                isinstance(qty, (int, float)) and math.isfinite(qty) for qty in positions.values()
            ):
                return False
        cashflow = payload.get("actual_option_cashflow_btc", payload.get("gross_option_cashflow_btc", 0))
        if not isinstance(cashflow, (int, float)) or not math.isfinite(cashflow):
            return False
        for key in ("fills", "audit_log"):
            rows = payload.get(key, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                return False
        return all(payload.get(key) is None or isinstance(payload[key], dict) for key in ("strategy", "pending_strategy"))

    @staticmethod
    def _migrate_payload(payload: dict) -> None:
        """原地把旧 schema 迁到当前版本（版本号驱动 + 键名探测兜底）。

        v1 → v2：actual_option_cashflow_btc 更名 gross_option_cashflow_btc。
        旧版文件没有 version 字段（缺 version 或 <2 都按 v1 处理）；键名探测
        兜底覆盖手工编造的 "version": 2 但仍带旧键的文件——只看版本号会漏迁。
        """
        legacy_key = "actual_option_cashflow_btc" in payload
        version = payload.get("version")
        if legacy_key or version is None or (isinstance(version, int) and version < 2):
            if legacy_key:
                payload["gross_option_cashflow_btc"] = payload.pop("actual_option_cashflow_btc")
            payload["version"] = 2

    def save(self, path: Path = LIVE_STATE_PATH) -> None:
        if self.recovered_from_backup:
            raise StateReadError("禁止把 .bak 只读检查点直接写回")
        ensure_output_dirs()
        self.updated_at = datetime.now(UTC).isoformat()
        # 原子写协议（tmp + fsync + .bak 轮转 + 目录 fsync）见 io_durability.atomic_replace
        payload = asdict(self)
        del payload["recovered_from_backup"]
        atomic_replace(
            path,
            lambda fh: fh.write(
                json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
            ),
        )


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
