"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path

from config.paths import LIVE_STATE_PATH, ensure_output_dirs
from io_durability import atomic_replace, load_with_bak
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol

logger = logging.getLogger(__name__)

# 每个持久化字段在 save() 写出时的形状（复审 B-2：「合法 JSON、字段非法」逐字段核对）。
# 新增字段必须在此登记——tests/test_partial_convergence.py::LocalStateContentScopeTest
# 钉住「每个 dataclass 字段都已登记」；漏登记时 content_problems 抛 KeyError（fail-closed）。
_FIELD_SHAPES: dict[str, str] = {
    "decision_date": "str",
    "status": "str",
    "desired_positions": "positions",
    "actual_positions": "positions",
    "order_ids": "list",
    "fills": "dict_list",
    "gross_option_cashflow_btc": "number",
    "phase": "str",
    "regime": "str",
    "updated_at": "str",
    "strategy": "optional_dict",
    "strategy_committed_at": "str",
    "pending_strategy": "optional_dict",
    "audit_log": "dict_list",
    "version": "int",
}


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:  # 超出 float 范围的 JSON 整数
        return False


def _shape_problem(name: str, value: object, shape: str) -> str | None:
    kind = type(value).__name__
    if shape == "positions":
        if not isinstance(value, dict):
            return f"{name} 应为 {{合约: 张数}}，实际 {kind}"
        bad = sorted(str(key) for key, qty in value.items() if not isinstance(key, str) or not _finite_number(qty))
        return f"{name} 含非法张数: {', '.join(bad)}" if bad else None
    if shape == "str":
        ok = isinstance(value, str)
    elif shape == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif shape == "number":
        ok = _finite_number(value)
    elif shape == "list":
        ok = isinstance(value, list)
    elif shape == "dict_list":
        ok = isinstance(value, list) and all(isinstance(item, dict) for item in value)
    elif shape == "optional_dict":
        ok = value is None or isinstance(value, dict)
    else:  # pragma: no cover - _FIELD_SHAPES 拼写错误
        raise ValueError(f"未知字段形状 {shape!r}")
    return None if ok else f"{name} 应为 {shape}，实际 {kind}"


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

    @classmethod
    def load(cls, path: Path = LIVE_STATE_PATH) -> LiveExecutionState | None:
        """读取持久化状态；主文件损坏时回退 .bak，双败返回 None（fail-closed）。

        修复前 load() 裸 json.loads：掉电/截断导致的 JSONDecodeError(ValueError)
        逃过 run_trade 所有 except RuntimeError，此后 --execute/--status/--adopt-state
        每次运行硬失败，官方恢复通道被一并锁死，只能手工删文件（fills/权利金
        现金流历史永久丢失）。fills 按 order_id 去重，.bak 回退最多丢最后一次
        save 的增量，positions 对账会暴露任何残差。
        """
        payload = load_with_bak(path, cls._read_payload)
        if payload is None:
            return None
        cls._migrate_payload(payload)
        supported = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in supported})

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

    def content_problems(self) -> list[str]:
        """逐字段核对形状（复审 B-2）：返回问题列表，空 = 每个字段都是 save() 会写出的类型。

        ``load()`` 只保证文件是 JSON 对象；字段类型不对（``actual_positions`` 是 list、
        张数是字符串 / NaN、``fills`` 里混了非 dict……）时 dataclass 照样构造成功，之后
        在 ``positions_match`` / 落盘等处抛普通异常。调用方（``run_trade/executor.py``
        ``_check_local_state_content``）据此把「本地状态内容非法」归为状态类失败。

        只核对形状：``strategy`` / ``pending_strategy`` 的内部结构由调用方用真实反序列化器
        （``strategy_from_dict``）核对；单条 fill 记录内部的字段不在此列。
        """
        return [
            problem
            for item in fields(self)
            if (problem := _shape_problem(item.name, getattr(self, item.name), _FIELD_SHAPES[item.name]))
        ]

    def save(self, path: Path = LIVE_STATE_PATH) -> None:
        ensure_output_dirs()
        self.updated_at = datetime.now(UTC).isoformat()
        # 原子写协议（tmp + fsync + .bak 轮转 + 目录 fsync）见 io_durability.atomic_replace
        atomic_replace(
            path,
            lambda fh: fh.write(
                json.dumps(asdict(self), indent=2, sort_keys=True).encode("utf-8"),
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
