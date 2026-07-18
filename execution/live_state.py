"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from common import LIVE_STATE_PATH, ensure_output_dirs
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol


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
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if "actual_option_cashflow_btc" in payload:
            payload["gross_option_cashflow_btc"] = payload.pop("actual_option_cashflow_btc")
        supported = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in supported})

    def save(self, path: Path = LIVE_STATE_PATH) -> None:
        ensure_output_dirs()
        self.updated_at = datetime.now(timezone.utc).isoformat()
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)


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
