"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime
from pathlib import Path

from config.paths import LIVE_STATE_PATH, ensure_output_dirs
from execution.fills import validate_fill_record
from execution.strategy_state import strategy_from_dict
from io_durability import atomic_replace, durable_append_line
from models.instruments import PERP_COL, QTY_EPS, reaches_threshold
from models.option_math import parse_option_symbol

logger = logging.getLogger(__name__)

# 每个持久化字段在 save() 写出时的形状（复审 B-2：「合法 JSON、字段非法」逐字段核对）。
# 新增字段必须在此登记——tests/test_partial_convergence.py::LocalStateContentScopeTest
# 钉住「每个 dataclass 字段都已登记」；漏登记时 content_problems 抛 KeyError（fail-closed）。
_FIELD_SHAPES: dict[str, str] = {
    "decision_date": "iso_date",
    "status": "status",
    "desired_positions": "positions",
    "actual_positions": "positions",
    "order_ids": "str_list",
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
    "config_hash": "str",
    "manual_review_required": "bool",
    # init=False、不落盘：只由 load(allow_backup=True) 置位，登记以满足「每个字段都已登记」
    "recovered_from_backup": "bool",
}

# 写入方只会写出这两种 status（session.py / executor.py）；其余值一律视为内容非法（P3-5 原
# _valid_payload 的约束，合并 B-2 后改由 content_problems 报出）。
_STATUSES = ("confirmed", "partial")

CURRENT_STATE_VERSION = 2

# 当前版本（v2）同日 confirmed 复用前必须显式存在于磁盘 JSON 中的必填字段（审计 A-02）。
# 防止缺键被 dataclass 默认值静默补空（例如缺 desired_positions 变成空仓平仓目标、
# 缺 actual_positions 掩盖持仓核对、缺 strategy 跳过账本一致性核对）。
_REQUIRED_REUSE_FIELDS: frozenset[str] = frozenset({
    "version",
    "decision_date",
    "status",
    "desired_positions",
    "actual_positions",
    "order_ids",
    "fills",
    "gross_option_cashflow_btc",
    "phase",
    "regime",
    "strategy",
})

# strategy_from_dict 是纯反序列化器：这些异常只可能来自输入 blob 的形状（复审 B-2）。
_STRATEGY_BLOB_ERRORS = (LookupError, TypeError, ValueError, AttributeError, ArithmeticError)


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_iso_date(value: str) -> bool:
    if not _ISO_DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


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
    if shape == "status":
        return None if isinstance(value, str) and value in _STATUSES else (
            f"{name} 应为 {' / '.join(_STATUSES)}，实际 {value!r}"
        )
    if shape == "iso_date":
        if not isinstance(value, str):
            return f"{name} 应为 YYYY-MM-DD 日期字符串，实际 {kind}"
        if value != "" and not _valid_iso_date(value):
            return f"{name} 日期格式非法（应为 YYYY-MM-DD）: {value!r}"
        return None
    if shape == "str":
        ok = isinstance(value, str)
    elif shape == "bool":
        ok = isinstance(value, bool)
    elif shape == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif shape == "number":
        ok = _finite_number(value)
    elif shape == "list":
        ok = isinstance(value, list)
    elif shape == "str_list":
        ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
    elif shape == "dict_list":
        ok = isinstance(value, list) and all(isinstance(item, dict) for item in value)
    elif shape == "optional_dict":
        ok = value is None or isinstance(value, dict)
    else:  # pragma: no cover - _FIELD_SHAPES 拼写错误
        raise ValueError(f"未知字段形状 {shape!r}")
    return None if ok else f"{name} 应为 {shape}，实际 {kind}"


class StateReadError(RuntimeError):
    """存在状态文件但无法安全续跑（P3-5）：不可读、JSON 损坏、根本不是状态文件、主文件
    缺失只剩 .bak。不得转入冷启动或紧急交易——run_trade/executor.py 只拒绝，不进降风险通道。"""


class StateContentError(RuntimeError):
    """确是本系统的状态文件、JSON 合法，但字段内容非法（复审 B-2）。

    与 ``StateReadError`` 分类不同：``run_trade/executor.py`` 把它归为
    ``StateConsistencyError``（进降风险通道——通道只依赖交易所仓位，不读本地状态）；
    其余调用方（--status / --account / --adopt-state / --monitor / 落盘）收到它即
    fail-closed，拿不到字段非法的对象，也不会把它当成「无状态 = 空账户」。

    ``state`` 是照原样构造出的对象，只供分类与降风险通道追加成交记账，不得据此决策；
    ``problems`` 与 ``content_problems() + strategy_problems()`` 相同。
    """

    def __init__(self, path: Path, problems: list[str], state: LiveExecutionState) -> None:
        super().__init__(f"{path} 内容非法（合法 JSON、字段损坏）: " + "; ".join(problems))
        self.path = Path(path)
        self.problems = problems
        self.state = state
        state._source_path = self.path


EMERGENCY_ACK_KIND = "emergency_review_acknowledged"


def emergency_journal_path(state_path: Path = LIVE_STATE_PATH) -> Path:
    """独立追加的降风险事件日志路径（审计 B-02），与主文件及 .bak 分离。"""
    return Path(state_path).with_suffix(".emergency.jsonl")


def append_emergency_event(event: dict, *, state_path: Path = LIVE_STATE_PATH) -> Path:
    """将一条降风险审计/成交事件以 JSONL 形式持久化追加到独立日志。"""
    journal = emergency_journal_path(state_path)
    line = json.dumps(event, sort_keys=True, ensure_ascii=False)
    return durable_append_line(journal, line)


def load_emergency_events(state_path: Path = LIVE_STATE_PATH) -> list[dict]:
    """读取独立降风险事件日志；文件不存在返回空列表，内容损坏抛 StateReadError。"""
    journal = emergency_journal_path(state_path)
    if not journal.exists():
        return []
    events: list[dict] = []
    try:
        raw_lines = journal.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise StateReadError(f"无法读取降风险事件日志 {journal}: {exc}") from exc
    for lineno, raw in enumerate(raw_lines, start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError as exc:
            raise StateReadError(f"降风险事件日志 {journal}:{lineno} JSON 损坏: {exc}") from exc
        if not isinstance(item, dict):
            raise StateReadError(f"降风险事件日志 {journal}:{lineno} 不是 JSON 对象")
        events.append(item)
    return events


def unacknowledged_emergency_events(state_path: Path = LIVE_STATE_PATH) -> list[dict]:
    """返回最近一次明确核对/采纳（EMERGENCY_ACK_KIND）之后尚未核对的独立降风险事件。"""
    events = load_emergency_events(state_path)
    last_ack = -1
    for idx, event in enumerate(events):
        if event.get("kind") == EMERGENCY_ACK_KIND:
            last_ack = idx
    return events[last_ack + 1 :]


def acknowledge_emergency_events(
    *,
    state_path: Path = LIVE_STATE_PATH,
    decision_date: str = "",
    note: str = "",
) -> Path | None:
    """追加一条核对确认记录，标记此前的独立降风险事件已被人工采纳/核对（不删历史）。"""
    pending = unacknowledged_emergency_events(state_path)
    if not pending:
        return None
    record = {
        "version": 1,
        "kind": EMERGENCY_ACK_KIND,
        "at": datetime.now(UTC).isoformat(),
        "decision_date": decision_date,
        "acknowledged_count": len(pending),
        "note": note,
    }
    return append_emergency_event(record, state_path=state_path)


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
    # 审计 B-01：降风险通道执行紧急买回后的独立待人工核对标志。
    # 独立于仓位差与 status：全平或买回后回到旧记录时仍锁定自动开仓，
    # 仅在人工明确采纳（--adopt-state）后解除。
    manual_review_required: bool = False
    recovered_from_backup: bool = field(default=False, init=False, repr=False)

    @classmethod
    def load(cls, path: Path = LIVE_STATE_PATH, *, allow_backup: bool = False) -> LiveExecutionState | None:
        """读取持久化状态。只有两份文件都不存在才返回 None（唯一允许冷启动的情形）。

        失败分两类（P3-5 与复审 B-2 的边界）：

        - ``StateReadError``：文件不可读 / JSON 损坏 / 不是状态文件（主文件如此则看 .bak）、
          主文件缺失或不可读而只剩 .bak。.bak 只在 ``allow_backup=True``（只读巡检）时返回，
          标记 ``recovered_from_backup``，禁止写回。
        - ``StateContentError``：确是状态文件，但字段形状 / 取值非法，或 strategy /
          pending_strategy 无法反序列化。不回退 .bak（自动回退会悄悄丢掉最近一次 save
          的增量 fills，复审 C-R4），由人工对照 .bak 修复。
        """
        unreadable = False
        for candidate in (path, path.with_suffix(path.suffix + ".bak")):
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(payload, dict) or not cls._looks_like_state(payload):
                    raise ValueError("不是实盘状态文件")
            except FileNotFoundError:
                if not candidate.is_symlink():
                    continue
                unreadable = True
                continue
            except (OSError, ValueError) as exc:
                logger.warning("状态文件 %s 不可读: %s", candidate, exc)
                unreadable = True
                continue

            raw_keys = frozenset(payload.keys())
            raw_version = payload.get("version")
            migration_problems = cls._migrate_payload(payload)
            supported = {item.name for item in fields(cls) if item.init}
            state = cls(**{key: value for key, value in payload.items() if key in supported})
            state._loaded_keys = raw_keys
            state._raw_version = raw_version
            state._migration_problems = migration_problems
            state._source_path = Path(path)
            if candidate != path:
                if not allow_backup:
                    raise StateReadError(f"{path} 不可读或缺失，须人工核对 .bak、补齐成交并恢复主文件")
                state.recovered_from_backup = True
                logger.warning("仅供核对，读取旧检查点 %s", candidate)
            problems = state.content_problems() + state.strategy_problems()
            if problems:
                raise StateContentError(candidate, problems, state)
            return state
        if unreadable:
            raise StateReadError(f"{path} 不可读且无有效备份，拒绝冷启动，请人工恢复")
        return None

    @staticmethod
    def _looks_like_state(payload: dict) -> bool:
        """是不是本系统的状态文件（兼容 v1 现金流记录和只有日期、状态的旧检查点），拒绝无关 JSON。

        只认文件身份；字段形状 / 取值由 ``content_problems`` 核对（复审 B-2：合法 JSON、字段
        非法是状态类失败，不能与「不是状态文件」混为 StateReadError）。
        """
        return (
            "actual_option_cashflow_btc" in payload
            or {"decision_date", "status"} <= payload.keys()
            or {"actual_positions", "fills"} <= payload.keys()
        )

    @staticmethod
    def _migrate_payload(payload: dict) -> list[str]:
        """原地把受支持的旧 schema 显式迁到当前版本，未知/冲突版本显式报错（审计 B-03）。

        - v1（缺 version 或 version == 1）→ v2：actual_option_cashflow_btc 更名为
          gross_option_cashflow_btc（两者同时存在视为冲突报错），升级 version=2。
        - v2：若仅含旧键 actual_option_cashflow_btc 且无新键，做兼容迁移；两键同存报错。
        - 其他 version（如 <=0、未来版本 >2、非整数）：不做静默迁移，返回错误供 content_problems 拒绝。
        """
        problems: list[str] = []
        legacy_key = "actual_option_cashflow_btc" in payload
        new_key = "gross_option_cashflow_btc" in payload
        version = payload.get("version")
        if version is None or (isinstance(version, int) and not isinstance(version, bool) and version == 1):
            if legacy_key and new_key:
                problems.append("version v1 迁移冲突: 同时存在 actual_option_cashflow_btc 与 gross_option_cashflow_btc")
            elif legacy_key:
                payload["gross_option_cashflow_btc"] = payload.pop("actual_option_cashflow_btc")
            payload["version"] = CURRENT_STATE_VERSION
        elif isinstance(version, int) and not isinstance(version, bool) and version == CURRENT_STATE_VERSION:
            if legacy_key and new_key:
                problems.append("version v2 冲突: 同时存在 actual_option_cashflow_btc 与 gross_option_cashflow_btc")
            elif legacy_key:
                payload["gross_option_cashflow_btc"] = payload.pop("actual_option_cashflow_btc")
        else:
            problems.append(
                f"version 不受支持: {version!r}（仅支持 v1 显式迁移或 v{CURRENT_STATE_VERSION}）"
            )
        return problems

    def content_problems(self) -> list[str]:
        """逐字段及嵌套内容核对（复审 B-2 + 审计 B-03）：返回问题列表。

        核对顶层字段形状、受支持版本、decision_date 合法日期，以及 fills 每条记录的
        合约、方向（buy/sell）、有限非负数量与价格、有限费用等；``strategy`` /
        ``pending_strategy`` 的深层结构见 ``strategy_problems``。
        """
        problems = [
            problem
            for item in fields(self)
            if (problem := _shape_problem(item.name, getattr(self, item.name), _FIELD_SHAPES[item.name]))
        ]
        migration_problems: list[str] = list(getattr(self, "_migration_problems", ()))
        problems.extend(migration_problems)
        if (
            not migration_problems
            and isinstance(self.version, int)
            and not isinstance(self.version, bool)
            and self.version != CURRENT_STATE_VERSION
        ):
            problems.append(
                f"version 不受支持: {self.version!r}（当前仅支持 v{CURRENT_STATE_VERSION}）"
            )
        if isinstance(self.fills, list) and all(isinstance(item, dict) for item in self.fills):
            for idx, fill in enumerate(self.fills):
                problems.extend(validate_fill_record(fill, idx))
        loaded_keys: frozenset[str] | None = getattr(self, "_loaded_keys", None)
        raw_version = getattr(self, "_raw_version", self.version)
        if (
            loaded_keys is not None
            and raw_version == CURRENT_STATE_VERSION
            and "status" in loaded_keys
            and self.status == "confirmed"
        ):
            missing = sorted(_REQUIRED_REUSE_FIELDS - loaded_keys)
            if missing:
                problems.append(f"confirmed v{CURRENT_STATE_VERSION} 缺少必填字段: {', '.join(missing)}")
        return problems

    def reuse_schema_problems(self) -> list[str]:
        """同日 confirmed 复用前的当前版本与必填字段校验（审计 A-02）。

        检查版本必须为当前版本（不允许旧版隐式迁移或未来版本直接复用），且磁盘载荷中
        所有 ``_REQUIRED_REUSE_FIELDS`` 均显式存在，不得依赖 dataclass 默认值。
        """
        problems: list[str] = []
        loaded_keys: frozenset[str] | None = getattr(self, "_loaded_keys", None)
        raw_version = getattr(self, "_raw_version", self.version)
        if self.version != CURRENT_STATE_VERSION:
            problems.append(
                f"状态版本 {self.version!r} 不是当前版本 {CURRENT_STATE_VERSION}，禁止同日复用"
            )
        elif loaded_keys is not None and raw_version != CURRENT_STATE_VERSION:
            problems.append(
                f"原始状态版本 {raw_version!r} 不是当前版本 {CURRENT_STATE_VERSION}，禁止同日复用"
            )
        if loaded_keys is not None:
            missing = sorted(_REQUIRED_REUSE_FIELDS - loaded_keys)
            if missing:
                problems.append(f"缺少当前版本必填字段: {', '.join(missing)}")
        return problems

    def strategy_problems(self) -> list[str]:
        """strategy / pending_strategy 用真实反序列化器试解析（复审 B-2）。

        只证明 ``strategy_from_dict`` 能跑通；它对嵌套字段宽松（复审 B-R1），通过不代表
        下游一定不会因内容抛错。非 dict 的 blob 已由 ``content_problems`` 报出，这里跳过。
        """
        problems: list[str] = []
        for name in ("strategy", "pending_strategy"):
            blob = getattr(self, name)
            if not isinstance(blob, dict):
                continue
            try:
                strategy_from_dict(blob)
            except _STRATEGY_BLOB_ERRORS as exc:
                problems.append(f"{name} 无法反序列化: {type(exc).__name__}: {exc}")
        return problems

    @classmethod
    def _is_valid_state_file(cls, path: Path) -> bool:
        """检查单个磁盘文件是否合法且通过完整内容与策略校验（用于保护 .bak 不被坏主文件覆盖）。"""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not cls._looks_like_state(payload):
                return False
            raw_keys = frozenset(payload.keys())
            raw_version = payload.get("version")
            migration_problems = cls._migrate_payload(payload)
            supported = {item.name for item in fields(cls) if item.init}
            state = cls(**{key: value for key, value in payload.items() if key in supported})
            state._loaded_keys = raw_keys
            state._raw_version = raw_version
            state._migration_problems = migration_problems
            return not (state.content_problems() + state.strategy_problems())
        except Exception:
            return False

    def save(self, path: Path = LIVE_STATE_PATH) -> None:
        if self.recovered_from_backup:
            raise StateReadError("禁止把 .bak 只读检查点直接写回")
        ensure_output_dirs()
        self.updated_at = datetime.now(UTC).isoformat()
        # 审计 B-02：只有通过校验的旧主文件才允许轮转覆盖 .bak，保护最近一次验证通过的备份。
        rotate_backup = path.exists() and self._is_valid_state_file(path)
        # 原子写协议（tmp + fsync + .bak 轮转 + 目录 fsync）见 io_durability.atomic_replace
        payload = asdict(self)
        del payload["recovered_from_backup"]
        atomic_replace(
            path,
            lambda fh: fh.write(
                json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
            ),
            rotate_backup=rotate_backup,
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
        if not reaches_threshold(exp_qty - act_qty, tolerance):
            continue
        parsed = parse_option_symbol(symbol)
        if parsed and parsed.expiry_str <= valuation_date.replace("-", "") and not reaches_threshold(act_qty, tolerance):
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
        if diff <= QTY_EPS:
            continue
        tolerance = perp_tolerance if symbol == PERP_COL else option_tolerance
        if not reaches_threshold(act_qty - exp_qty, tolerance):
            residuals.append(f"{symbol}: 残差 {act_qty - exp_qty:+g} (容差 {tolerance:g} 内)")
    return residuals
