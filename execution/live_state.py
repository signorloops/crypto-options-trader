"""Persistent reconciliation state for live execution."""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime
from pathlib import Path

import config.paths as _config_paths
from config.paths import LIVE_STATE_PATH, ensure_output_dirs
from execution.fills import option_fill_cashflow, validate_fill_record
from execution.strategy_state import strategy_from_dict
from io_durability import atomic_replace, durable_append_line
from models.instruments import PERP_COL, QTY_EPS, reaches_threshold
from models.option_math import expiry_date, is_settled, parse_option_symbol

logger = logging.getLogger(__name__)

_INITIAL_LIVE_STATE_PATH = LIVE_STATE_PATH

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
ADOPTED_PHASE = "adopted"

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


def _valid_position_symbol(symbol: object) -> bool:
    if not isinstance(symbol, str):
        return False
    if symbol == PERP_COL:
        return True
    # _RAW_RE 为共享解析器，末尾 $ 在 Python 正则中会放行单个尾部换行；
    # 优先在仓位校验层拒绝首尾空白与换行、纯空白标的及非有限/<=0 行权价，避免影响其他路径。
    if symbol != symbol.strip() or "\n" in symbol or "\r" in symbol:
        return False
    try:
        option = parse_option_symbol(symbol)
        if option is None:
            return False
        if not option.underlying.strip() or not math.isfinite(option.strike) or option.strike <= 0:
            return False
        # parse_option_symbol 只归一化到期日，非法日历日须在仓位核对前拦截。
        expiry_date(option.expiry_str)
    except ValueError:
        return False
    return True


def _shape_problem(name: str, value: object, shape: str) -> str | None:
    kind = type(value).__name__
    if shape == "positions":
        if not isinstance(value, dict):
            return f"{name} 应为 {{合约: 张数}}，实际 {kind}"
        invalid_symbols = sorted(repr(key) for key in value if not _valid_position_symbol(key))
        if invalid_symbols:
            return f"{name} 含非法合约名或到期日: {', '.join(invalid_symbols)}"
        bad = sorted(key for key, qty in value.items() if not _finite_number(qty))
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
    elif shape in ("str_list", "dict_list"):
        ok = isinstance(value, list)
        if ok:
            expected = str if shape == "str_list" else dict
            for idx, item in enumerate(value):
                if not isinstance(item, expected):
                    return f"{name}[{idx}] 应为 {expected.__name__}，实际 {type(item).__name__}"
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


EMERGENCY_JOURNAL_VERSION = 1
EMERGENCY_INTENT_KIND = "emergency_reduce_intent"
EMERGENCY_ACK_KIND = "emergency_review_acknowledged"


def default_state_path() -> Path:
    """返回当前生效的默认状态文件路径（支持动态 patch LIVE_STATE_PATH）。"""
    if LIVE_STATE_PATH != _INITIAL_LIVE_STATE_PATH:
        return Path(LIVE_STATE_PATH)
    return Path(_config_paths.LIVE_STATE_PATH)


def resolve_state_path(
    *,
    state_path: Path | None = None,
    live_state: LiveExecutionState | None = None,
) -> Path:
    """显式路径优先，其次是检查点来源。无检查点时仍须核查默认路径的独立日志。"""
    if state_path is not None:
        return Path(state_path)
    source = getattr(live_state, "_source_path", None)
    return Path(source) if source is not None else default_state_path()


def json_safe_evidence(value: object) -> object:
    """将可能含 NaN / Inf 或非标准对象的原始成交证据转为严格 JSON 可序列化结构（复审 R3）。"""
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {str(k): json_safe_evidence(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe_evidence(item) for item in value]
    return repr(value)


def emergency_journal_path(state_path: Path | None = None) -> Path:
    """独立追加的降风险事件日志路径（审计 B-02），与主文件及 .bak 分离。"""
    base = default_state_path() if state_path is None else Path(state_path)
    return base.with_suffix(".emergency.jsonl")


def append_emergency_event(event: dict, *, state_path: Path | None = None) -> Path:
    """将一条降风险审计/成交事件以严格 JSONL 形式持久化追加到独立日志。"""
    journal = emergency_journal_path(state_path)
    safe_event = json_safe_evidence(event)
    line = json.dumps(safe_event, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return durable_append_line(journal, line)


def event_requires_manual_review(event: dict) -> bool:
    """判断一条已通过校验的降风险事件是否要求人工核对（复审 R6）。

    仅明确 aborted 且零成交（无 raw_fills / valuation_error）且 manual_review_required=False 免核对；
    其余任何含成交或结果不确定的事件均要求人工核对。
    """
    if event.get("kind") == EMERGENCY_INTENT_KIND:
        return True
    audit = event.get("audit")
    outcome = audit.get("outcome", "") if isinstance(audit, dict) else ""
    is_clean_aborted = (
        isinstance(outcome, str)
        and outcome.startswith("aborted")
        and event.get("fills") == []
        and not event.get("raw_fills")
        and not event.get("valuation_error")
    )
    return not (is_clean_aborted and event.get("manual_review_required") is False)


def _validate_emergency_journal_item(item: dict, *, lineno: int, journal: Path) -> None:
    """逐行校验独立降风险日志中的事件行与确认行（复审 R6 / R3）。"""
    prefix = f"降风险事件日志 {journal}:{lineno}"
    ver = item.get("version")
    if not isinstance(ver, int) or isinstance(ver, bool) or ver != EMERGENCY_JOURNAL_VERSION:
        raise StateReadError(f"{prefix} version 非法: {ver!r}（期望 {EMERGENCY_JOURNAL_VERSION}）")
    kind = item.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise StateReadError(f"{prefix} kind 必须为非空字符串")
    at = item.get("at")
    if not isinstance(at, str) or not at.strip():
        raise StateReadError(f"{prefix} at 必须为非空时间字符串")
    dd = item.get("decision_date")
    if not isinstance(dd, str) or (dd != "" and not _valid_iso_date(dd)):
        raise StateReadError(f"{prefix} decision_date 非法: {dd!r}")

    if kind == EMERGENCY_ACK_KIND:
        cnt = item.get("acknowledged_count")
        if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 1:
            raise StateReadError(f"{prefix} acknowledged_count 必须为正整数，实际 {cnt!r}")
        note = item.get("note", "")
        if not isinstance(note, str):
            raise StateReadError(f"{prefix} note 必须为字符串")
        return

    if dd == "":
        raise StateReadError(f"{prefix} 事件行 decision_date 不能为空")
    audit = item.get("audit")
    if not isinstance(audit, dict):
        raise StateReadError(f"{prefix} audit 必须为 dict")
    if "outcome" in audit and audit["outcome"] is not None and not isinstance(audit["outcome"], str):
        raise StateReadError(f"{prefix} audit.outcome 必须为字符串")
    if "manual_review_required" not in item or not isinstance(item["manual_review_required"], bool):
        raise StateReadError(f"{prefix} 缺少布尔字段 manual_review_required")
    flag = item["manual_review_required"]

    fills = item.get("fills")
    if not isinstance(fills, list):
        raise StateReadError(f"{prefix} fills 必须为 list，实际 {type(fills).__name__}")

    val_err = item.get("valuation_error")
    if val_err is not None and (not isinstance(val_err, str) or not val_err.strip()):
        raise StateReadError(f"{prefix} valuation_error 必须为非空字符串或省略")
    raw_fills = item.get("raw_fills")
    if raw_fills is not None and not isinstance(raw_fills, list):
        raise StateReadError(f"{prefix} raw_fills 必须为 list")

    if val_err is not None:
        if fills:
            raise StateReadError(f"{prefix} 存在 valuation_error 时已校验 fills 应为空列表")
        if not raw_fills:
            raise StateReadError(f"{prefix} 存在 valuation_error 时必须保留非空 raw_fills 原始成交证据")
        if item.get("option_cashflow_btc") is not None:
            raise StateReadError(f"{prefix} 存在 valuation_error 时 option_cashflow_btc 必须为 null")
        if not flag:
            raise StateReadError(f"{prefix} 存在估值失败成交时 manual_review_required 必须为 True")
    else:
        for idx, fill in enumerate(fills):
            fill_problems = validate_fill_record(fill, idx)
            if fill_problems:
                raise StateReadError(f"{prefix} 成交记录损坏: {'; '.join(fill_problems)}")
        if "option_cashflow_btc" not in item or not _finite_number(item["option_cashflow_btc"]):
            raise StateReadError(
                f"{prefix} option_cashflow_btc 必须为有限数值，实际 {item.get('option_cashflow_btc')!r}"
            )
        expected_cf = sum(
            cf for cf in (option_fill_cashflow(fill) for fill in fills) if cf is not None
        )
        if abs(float(item["option_cashflow_btc"]) - expected_cf) > 1e-9:
            raise StateReadError(
                f"{prefix} option_cashflow_btc ({item['option_cashflow_btc']}) 与 fills 合计 ({expected_cf}) 不一致"
            )

    outcome = audit.get("outcome", "")
    is_clean_aborted = (
        isinstance(outcome, str)
        and outcome.startswith("aborted")
        and not fills
        and not raw_fills
        and val_err is None
    )
    if not is_clean_aborted and not flag:
        raise StateReadError(
            f"{prefix} 含成交或非明确 aborted 的降风险事件 manual_review_required 不得为 False"
        )


def require_emergency_results(events: list[dict]) -> None:
    """每次下单意图须有唯一、同日、后写的结果。未配对时禁止采纳或确认整批日志。"""
    pending: dict[str, str] = {}
    seen: set[str] = set()
    for event in events:
        kind = event["kind"]
        if kind != EMERGENCY_INTENT_KIND and "intent_id" not in event:
            continue  # 旧版和非紧急执行日志没有意图
        intent_id = event.get("intent_id")
        if not isinstance(intent_id, str) or not intent_id.strip():
            raise StateReadError("紧急执行意图编号缺失或非法")
        audit = event["audit"]
        if audit.get("intent_id", intent_id) != intent_id:
            raise StateReadError(f"紧急执行审计与事件编号不符: {intent_id}")
        if kind == EMERGENCY_INTENT_KIND:
            if intent_id in seen:
                raise StateReadError(f"紧急执行意图编号重复: {intent_id}")
            seen.add(intent_id)
            pending[intent_id] = event["decision_date"]
        elif kind != "emergency_reduce" or pending.pop(intent_id, None) != event["decision_date"]:
            raise StateReadError(f"紧急执行结果无法匹配唯一同日意图: {intent_id}")
        elif not (audit.get("outcome") or "").strip():
            raise StateReadError(f"紧急执行结果缺少 audit.outcome: {intent_id}")
    if pending:
        raise StateReadError(f"紧急执行意图缺少结果: {', '.join(pending)}，请先核对交易所订单及成交并补录结果")


def require_reviewed_emergency_events(events: list[dict]) -> None:
    """采纳前与追加确认行前共用同一检查，避免部分修复的原始证据被确认。"""
    require_emergency_results(events)
    for event in events:
        if event.get("valuation_error") or event.get("raw_fills"):
            raise StateReadError(
                f"独立降风险日志存在未核对的原始成交（{event.get('valuation_error') or 'raw_fills 非空'}），"
                "请先逐笔核实、修复成交和现金流后再运行 --adopt-state"
            )


def load_emergency_events(state_path: Path | None = None) -> list[dict]:
    """读取并严格校验独立降风险事件日志；文件不存在返回空列表，内容损坏抛 StateReadError。"""
    journal = emergency_journal_path(state_path)
    events: list[dict] = []
    try:
        raw_lines = journal.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        if not journal.is_symlink():
            return []
        raise StateReadError(f"降风险事件日志链接失效: {journal}") from exc
    except (OSError, UnicodeError) as exc:
        raise StateReadError(f"无法读取降风险事件日志 {journal}: {exc}") from exc
    pending_count = 0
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
        _validate_emergency_journal_item(item, lineno=lineno, journal=journal)
        if item.get("kind") == EMERGENCY_ACK_KIND:
            ack_cnt = int(item["acknowledged_count"])
            if pending_count == 0 or ack_cnt != pending_count:
                raise StateReadError(
                    f"降风险事件日志 {journal}:{lineno} 确认条数 {ack_cnt} 与待确认事件数 {pending_count} 不一致"
                )
            require_emergency_results(events[-pending_count:])
            pending_count = 0
        else:
            pending_count += 1
        events.append(item)
    return events


def unacknowledged_emergency_events(state_path: Path | None = None) -> list[dict]:
    """返回最近一次明确核对/采纳（EMERGENCY_ACK_KIND）之后尚未核对的独立降风险事件。"""
    events = load_emergency_events(state_path)
    last_ack = -1
    for idx, event in enumerate(events):
        if event.get("kind") == EMERGENCY_ACK_KIND:
            last_ack = idx
    return events[last_ack + 1 :]


def acknowledge_emergency_events(
    *,
    state_path: Path | None = None,
    decision_date: str = "",
    note: str = "",
    expected_events: list[dict] | None = None,
) -> Path | None:
    """追加一条核对确认记录，标记此前的独立降风险事件已被人工采纳/核对（不删历史）。"""
    pending = unacknowledged_emergency_events(state_path)
    if expected_events is not None and pending != expected_events:
        raise StateReadError("采纳期间独立降风险日志已变化，拒绝确认，请重新核对")
    if not pending:
        return None
    require_reviewed_emergency_events(pending)
    record = {
        "version": EMERGENCY_JOURNAL_VERSION,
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
    def _parse_and_validate_payload(
        cls,
        payload: dict,
        *,
        source_path: Path | None = None,
    ) -> tuple[LiveExecutionState, list[str]]:
        raw_keys = frozenset(payload.keys())
        had_version_key = "version" in raw_keys
        raw_version = payload.get("version")
        migration_problems = cls._migrate_payload(payload)
        migrated_keys = frozenset(payload.keys())
        supported = {item.name for item in fields(cls) if item.init}
        state = cls(**{key: value for key, value in payload.items() if key in supported})
        state._loaded_keys = raw_keys
        state._migrated_keys = migrated_keys
        state._had_version_key = had_version_key
        state._raw_version = raw_version
        state._migration_problems = migration_problems
        if source_path is not None:
            state._source_path = Path(source_path)
        problems = state.content_problems() + state.strategy_problems()
        return state, problems

    @classmethod
    def load(cls, path: Path | None = None, *, allow_backup: bool = False) -> LiveExecutionState | None:
        """读取持久化状态。只有两份文件都不存在才返回 None（唯一允许冷启动的情形）。

        失败分两类（P3-5 与复审 B-2 的边界）：

        - ``StateReadError``：文件不可读 / JSON 损坏 / 不是状态文件（主文件如此则看 .bak）、
          主文件缺失或不可读而只剩 .bak。.bak 只在 ``allow_backup=True``（只读巡检）时返回，
          标记 ``recovered_from_backup``，禁止写回。
        - ``StateContentError``：确是状态文件，但字段形状 / 取值非法，或 strategy /
          pending_strategy 无法反序列化。不回退 .bak（自动回退会悄悄丢掉最近一次 save
          的增量 fills，复审 C-R4），由人工对照 .bak 修复。
        """
        target = default_state_path() if path is None else Path(path)
        unreadable = False
        for candidate in (target, target.with_suffix(target.suffix + ".bak")):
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

            state, problems = cls._parse_and_validate_payload(payload, source_path=target)
            if candidate != target:
                if not allow_backup:
                    raise StateReadError(f"{target} 不可读或缺失，须人工核对 .bak、补齐成交并恢复主文件")
                state.recovered_from_backup = True
                logger.warning("仅供核对，读取旧检查点 %s", candidate)
            if problems:
                raise StateContentError(candidate, problems, state)
            return state
        if unreadable:
            raise StateReadError(f"{target} 不可读且无有效备份，拒绝冷启动，请人工恢复")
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
    def _legacy_requires_manual_review(payload: dict) -> bool:
        """对缺少 manual_review_required 键的旧版状态判定升级后是否须要求人工核对（复审 R2）。

        若 phase 为 emergency_reduce，或 audit_log 存在非明确 aborted 的 emergency_reduce 记录且
        其后不存在明确的人工采纳审计（adopt_converge / adopt_manual_review_cleared），则要求核对；
        普通旧状态与已证明采纳后的旧状态保持解锁。
        """
        if payload.get("phase") == "emergency_reduce":
            return True
        audit_log = payload.get("audit_log")
        if not isinstance(audit_log, list):
            return False
        last_exec_emergency = -1
        for idx, entry in enumerate(audit_log):
            if not isinstance(entry, dict) or entry.get("kind") != "emergency_reduce":
                continue
            outcome = entry.get("outcome")
            if isinstance(outcome, str) and outcome.startswith("aborted"):
                continue
            last_exec_emergency = idx
        if last_exec_emergency < 0:
            return False
        for later in audit_log[last_exec_emergency + 1 :]:
            if isinstance(later, dict) and later.get("kind") in {
                "adopt_converge",
                "adopt_manual_review_cleared",
            }:
                return False
        return True

    @classmethod
    def _migrate_payload(cls, payload: dict) -> list[str]:
        """原地把受支持的旧 schema 显式迁到当前版本，未知/冲突版本显式报错（审计 B-03 + 复审 R2 / R9）。

        - v1（仅当 **不存在** ``version`` 键，或 ``version == 1``）→ v2：``actual_option_cashflow_btc``
          更名为 ``gross_option_cashflow_btc``（两者同时存在视为冲突报错），升级 ``version=2``；
          显式 ``"version": null`` 拒绝，不当作缺键旧版（复审 R9）。
        - 旧版缺少 ``manual_review_required`` 键时，对含未核销紧急执行记录的历史文件自动置 True（复审 R2）。
        - 其他 version（如 null、<=0、未来版本 >2、非整数）：不做静默迁移，返回错误供 content_problems 拒绝。
        """
        problems: list[str] = []
        legacy_key = "actual_option_cashflow_btc" in payload
        new_key = "gross_option_cashflow_btc" in payload
        has_version = "version" in payload
        version = payload.get("version")
        if (not has_version) or (isinstance(version, int) and not isinstance(version, bool) and version == 1):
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
                f"version 不受支持: {version!r}（仅支持缺键/v1 显式迁移或 v{CURRENT_STATE_VERSION}）"
            )
        if "manual_review_required" not in payload:
            payload["manual_review_required"] = cls._legacy_requires_manual_review(payload)
        return problems

    def content_problems(self) -> list[str]:
        """逐字段及嵌套内容核对（复审 B-2 + 审计 B-03 + 复审 R9）：返回问题列表。"""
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
        if self.phase == "emergency_reduce" and self.manual_review_required is False:
            problems.append("phase=emergency_reduce 状态下 manual_review_required 不得为 False")
        loaded_keys: frozenset[str] | None = getattr(self, "_loaded_keys", None)
        migrated_keys: frozenset[str] | None = getattr(self, "_migrated_keys", loaded_keys)
        if loaded_keys is not None and migrated_keys is not None:
            if "status" in loaded_keys and self.status == "confirmed":
                missing = sorted(_REQUIRED_REUSE_FIELDS - migrated_keys)
                if missing:
                    problems.append(f"confirmed 状态缺少必填字段: {', '.join(missing)}")
            if "fills" in loaded_keys and "gross_option_cashflow_btc" not in migrated_keys:
                problems.append("状态文件含 fills 但缺少关键账本字段: gross_option_cashflow_btc")
        return problems

    def reuse_schema_problems(self) -> list[str]:
        """同日 confirmed 复用前的当前版本与必填字段校验（审计 A-02）。"""
        problems: list[str] = []
        loaded_keys: frozenset[str] | None = getattr(self, "_loaded_keys", None)
        had_version_key: bool = getattr(self, "_had_version_key", True)
        raw_version = getattr(self, "_raw_version", self.version)
        if self.version != CURRENT_STATE_VERSION:
            problems.append(
                f"状态版本 {self.version!r} 不是当前版本 {CURRENT_STATE_VERSION}，禁止同日复用"
            )
        elif loaded_keys is not None and (not had_version_key or raw_version != CURRENT_STATE_VERSION):
            problems.append(
                f"原始状态版本 {raw_version!r} 不是当前版本 {CURRENT_STATE_VERSION}，禁止同日复用"
            )
        if loaded_keys is not None:
            missing = sorted(_REQUIRED_REUSE_FIELDS - loaded_keys)
            if missing:
                problems.append(f"缺少当前版本必填字段: {', '.join(missing)}")
        return problems

    def strategy_problems(self) -> list[str]:
        """strategy / pending_strategy 用真实反序列化器试解析（复审 B-2 + B-03 + R5）。"""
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
        """检查单个磁盘文件是否合法且通过完整内容与策略校验（与 load 迁移共用完整性规则，复审 R9）。"""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not cls._looks_like_state(payload):
                return False
            _state, problems = cls._parse_and_validate_payload(payload, source_path=path)
            return not problems
        except Exception:
            return False

    def save(self, path: Path | None = None, *, audit_entry: dict | None = None) -> None:
        if self.recovered_from_backup:
            raise StateReadError("禁止把 .bak 只读检查点直接写回")
        target = default_state_path() if path is None else Path(path)
        # 让本轮审计与检查点共享时间戳，同日重跑也能区分历史记录。
        updated_at = datetime.now(UTC).isoformat()
        if audit_entry is not None:
            self.audit_log.append({**audit_entry, "at": updated_at})
        # 复审 R6 / R10：生产端按与读端一致的规则做写前自检，绝不写出下一次 load 拒绝的损坏检查点。
        problems = self.content_problems() + self.strategy_problems()
        if problems:
            raise StateContentError(target, problems, self)
        ensure_output_dirs()
        self.updated_at = updated_at
        # 审计 B-02：只有通过校验的旧主文件才允许轮转覆盖 .bak，保护最近一次验证通过的备份。
        rotate_backup = target.exists() and self._is_valid_state_file(target)
        # 原子写协议（tmp + fsync + .bak 轮转 + 目录 fsync）见 io_durability.atomic_replace
        payload = asdict(self)
        del payload["recovered_from_backup"]
        atomic_replace(
            target,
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
    valuation_ts=None,
) -> tuple[bool, list[str]]:
    """Compare persisted and exchange positions, ignoring already expired options.

    valuation_ts（审计 B-17）：给出明确的 UTC 时刻时按统一交割谓词 ``is_settled``（08:00 UTC）
    判断「已到期」，而不是按日期——巡检在到期日 08:00 之前运行时，当日到期腿仍在交易所，
    记录有、交易所没有就是真实仓差。缺省沿用按日期比较（决策时刻恒在交割之后）。
    """
    mismatches: list[str] = []
    for symbol in sorted(set(expected) | set(actual)):
        exp_qty = float(expected.get(symbol, 0.0))
        act_qty = float(actual.get(symbol, 0.0))
        tolerance = perp_tolerance if symbol == PERP_COL else option_tolerance
        if not reaches_threshold(exp_qty - act_qty, tolerance):
            continue
        parsed = parse_option_symbol(symbol)
        if parsed:
            expired = (
                is_settled(parsed.expiry_str, valuation_ts)
                if valuation_ts is not None
                else parsed.expiry_str <= valuation_date.replace("-", "")
            )
            if expired and not reaches_threshold(act_qty, tolerance):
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
