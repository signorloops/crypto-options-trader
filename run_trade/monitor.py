"""盘中只读风控巡检（硬伤审查 #10）。

实盘入口原本是「每日一次、跑完即退」的 CLI：两次运行之间账户发生任何事（崩盘、
保证金飙升、部分成交卡住、cron 没跑）都无人知晓。``--monitor`` 不下单，只读账户
与本地状态，发现以下任一情况即以退出码 2 结束（供 cron / 外部告警按退出码报警）：

- 交易所维持保证金 / 权益 > margin.exchange_mm_limit；
- 本地压力损失 / 权益 > margin.emergency_reduce_limit（按当前指数价重算）；
- 本地状态与交易所仓位不一致 / 上次执行停在 partial / 账户有仓位但无本地状态；
- 本地状态文件不可读 / 只剩 .bak / 字段内容非法（不当作「无状态」，也不崩溃）；
- 有挂单残留（每轮执行后订单应已成交或撤销）；
- 全账户存在策略外持仓（与执行入口同一判定，执行与降风险通道都会因此拒绝运行）；
- 未闭合的执行意图（上一轮在下单与落盘之间中断）；
- 已过当日决策时刻但今天还没有成功决策（cron 漏跑）。审计 B-17：仅有 --adopt-state 采纳记录不算
  当日决策；本地无状态时，只要此前跑过实盘（锁文件或执行/降风险日志存在）也照样检测，
  从未运行过实盘的首次部署豁免。

巡检与 --execute 重叠时（执行进程持有 live_execution_lock）：挂单、状态与仓位
不一致是执行途中的正常过渡态，降为提示；持锁超过 EXECUTION_STALE_SECONDS
仍未结束则告警（执行可能卡住）。保证金与压力告警不受影响。

巡检自身采集失败时退出码 1，并发送脱敏的「巡检自身失败」webhook（审计 B-16）；配置加载失败或
进程未启动由外部心跳覆盖。

告警之后的处置（是否减仓）留给人：自动减仓需要与日频决策共享锁与状态推进，
误触发代价高，不在巡检里做。
"""

from __future__ import annotations

import logging
import math
import traceback
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from deribit.portfolio_margin import finite_float
from execution.intent_journal import describe_intents, intent_journal_path, unresolved_execution_intents
from execution.live_state import (
    ADOPTED_PHASE,
    LiveExecutionState,
    StateContentError,
    StateReadError,
    emergency_journal_path,
    event_requires_manual_review,
    positions_match,
    require_emergency_results,
    resolve_state_path,
    unacknowledged_emergency_events,
)
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    margin_config_from_dict,
    stress_legs_from_positions,
)
from models.option_math import (
    DEFAULT_DECISION_HOUR_UTC,
    coerce_utc,
    expiry_timestamp_utc,
    is_settled,
    parse_option_symbol,
)
from models.perp import get_perp_spec, get_perp_symbol
from models.symbols import OptionQuote
from strategy.tail_engine.state import _primary_wing

logger = logging.getLogger(__name__)

ALERT_EXIT_CODE = 2
# 执行进程持锁超过这么久仍未结束 → 告警（日频执行正常几分钟内完成）
EXECUTION_STALE_SECONDS = 30 * 60


@dataclass
class MonitorReport:
    alerts: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return ALERT_EXIT_CODE if self.alerts else 0


def _record_stress_loss(
    report: MonitorReport,
    cfg: dict,
    *,
    mc: MarginConfig,
    equity: float,
    spot: float,
    actual: dict[str, float],
    live_state: LiveExecutionState | None,
    now: pd.Timestamp,
    quotes: Mapping[str, OptionQuote] | None = None,
) -> None:
    if not math.isfinite(spot) or spot <= 0:
        report.alerts.append("无法取得指数价，压力损失未评估")
        return
    if not actual and live_state is None:
        return
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    shorts, contracts, tail, qty, extra = stress_legs_from_positions(
        actual, spot=spot, now=now, mc=mc, quotes=quotes,
    )
    stress = estimate_portfolio_mm(
        shorts, spot=spot, perp_contracts=contracts, tail=tail, tail_contracts=qty,
        extra_longs=extra, spec=spec, mc=mc,
    )
    label = "压力损失（按交易所仓位估算）"
    if live_state is not None and live_state.strategy:
        st, wings = strategy_from_dict(live_state.strategy)
        # 过滤已过交割时刻（08:00 UTC）的旧腿，避免跨日空仓时仍按已交割仓位计压力损失
        active_shorts = [
            ShortLegRef(leg.quote, leg.contracts)
            for leg in st.shorts
            if not is_settled(leg.quote.expiration_utc, now)
        ]
        active_wings = {
            side: (quote, qty)
            for side, (quote, qty) in wings.items()
            if not is_settled(quote.expiration_utc, now)
        }
        tail, tail_qty, extra = _primary_wing(active_wings)
        committed = estimate_portfolio_mm(
            active_shorts, spot=spot, perp_contracts=st.perp_contracts, tail=tail,
            tail_contracts=tail_qty, extra_longs=extra, spec=spec, mc=mc,
        )
        if committed >= stress:
            label = "压力损失"
            stress = committed
    stress_pct = stress / equity
    report.info.append(
        f"{label} {stress:.6f} BTC = {stress_pct:.1%} 权益"
        f"（新开上限 {mc.new_risk_limit_calm:.0%} / 紧急 {mc.emergency_reduce_limit:.0%}）"
    )
    if stress_pct > mc.emergency_reduce_limit:
        report.alerts.append(
            f"{label} {stress_pct:.1%} 超紧急减仓线 {mc.emergency_reduce_limit:.0%}"
        )


def evaluate_monitor(
    cfg: dict,
    *,
    summary: dict,
    actual: dict[str, float],
    live_state: LiveExecutionState | None,
    spot: float,
    open_orders: int,
    now: pd.Timestamp,
    execution_running_seconds: float | None = None,
    quotes: Mapping[str, OptionQuote] | None = None,
    state_error: str = "",
    state_path: Path | None = None,
    strategy_blockers: list[str] | None = None,
    account_error: str = "",
    live_history: bool = False,
    environment_error: str = "",
) -> MonitorReport:
    """纯函数：给定账户/状态快照，产出告警（便于单测，不碰网络）。

    execution_running_seconds：执行进程已持锁的秒数（None = 无执行在跑）。
    live_history：此前是否运行过实盘（--execute / --adopt-state 留下的锁文件或执行/降风险日志）。
    False = 首次部署，本地无状态时豁免漏跑检测（审计 B-17）。
    """
    report = MonitorReport()
    if environment_error:
        report.alerts.append(environment_error)
    if state_error:
        report.alerts.append(state_error)
    if live_state and live_state.recovered_from_backup:
        report.alerts.append("主状态文件不可读或缺失，正在使用 .bak 旧检查点，须人工核对并恢复")
    in_flight = execution_running_seconds is not None
    if in_flight and execution_running_seconds > EXECUTION_STALE_SECONDS:
        report.alerts.append(
            f"实盘执行进程已持锁 {execution_running_seconds / 60:.0f} 分钟未结束（可能卡住）"
        )
        in_flight = False  # 卡住时过渡态不再豁免
    elif in_flight:
        report.info.append(
            f"实盘执行进行中（已 {execution_running_seconds / 60:.0f} 分钟）：挂单与仓位差异视为过渡态"
        )

    def transient(msg: str) -> None:
        (report.info if in_flight else report.alerts).append(msg)

    # 审计 B-13：与执行入口同一份全账户判定。策略外持仓会让 --execute 与降风险通道都在
    # 前置检查处退出，巡检必须单列这一阻断原因，不能因其余指标正常而显示正常。
    if account_error:
        report.alerts.append(account_error)
    if strategy_blockers:
        report.alerts.append(
            "存在策略外持仓（--execute 与降风险通道都会在前置检查处拒绝运行）: " + ", ".join(strategy_blockers)
        )

    mc = margin_config_from_dict(cfg)
    # 审计 B-09：缺失 / 非有限的权益与 MM 不得默认成 0（NaN 与上限比较恒为 False）。
    equity = finite_float(summary.get("equity"))
    exchange_mm = finite_float(summary.get("maintenance_margin"))
    if equity is None or equity <= 0:
        report.alerts.append(f"账户权益异常: {summary.get('equity')!r}")
        return report

    if exchange_mm is None or exchange_mm < 0:
        report.alerts.append(
            f"交易所维持保证金缺失或非法（{summary.get('maintenance_margin')!r}），无法校验 MM 上限"
        )
    else:
        mm_pct = exchange_mm / equity
        report.info.append(f"交易所 MM {exchange_mm:.6f} BTC = {mm_pct:.1%} 权益（上限 {mc.exchange_mm_limit:.0%}）")
        if mm_pct > mc.exchange_mm_limit:
            report.alerts.append(f"交易所维持保证金 {mm_pct:.1%} 超上限 {mc.exchange_mm_limit:.0%}")

    if open_orders:
        transient(f"存在 {open_orders} 笔未完成挂单（执行后应已成交或撤销）")

    _record_stress_loss(
        report, cfg, mc=mc, equity=equity, spot=spot,
        actual=actual, live_state=live_state, now=now, quotes=quotes,
    )
    # 复审 R1 / R6：即使 live_state 为 None（主文件与 .bak 均缺失），也按生效状态路径核查独立降风险日志。
    source_path = resolve_state_path(state_path=state_path, live_state=live_state)
    try:
        pending_emergency = unacknowledged_emergency_events(source_path)
        require_emergency_results(pending_emergency)
    except StateReadError as exc:
        report.alerts.append(f"独立降风险事件日志不可用或未完成: {exc}")
    else:
        review_events = [ev for ev in pending_emergency if event_requires_manual_review(ev)]
        if review_events:
            report.alerts.append(
                f"存在 {len(review_events)} 条未核对的独立降风险事件记录（核对后需运行 --adopt-state）"
            )
        elif live_state is None and not state_error and emergency_journal_path(source_path).exists():
            report.alerts.append(
                "主状态文件与 .bak 检查点均缺失，但存在独立降风险事件日志（需核对历史缺口后运行 --adopt-state）"
            )
    # 审计 B-07：只有意图、没有结果行 = 上一轮在下单与状态落盘之间中断，成交可能漏记。
    try:
        open_intents = unresolved_execution_intents(source_path)
    except StateReadError as exc:
        report.alerts.append(f"执行意图日志不可用: {exc}")
    else:
        if open_intents:
            transient(
                f"存在 {len(open_intents)} 条未闭合的执行意图（上一轮可能在下单与落盘之间中断，"
                f"核对交易所成交后需运行 --adopt-state）: {describe_intents(open_intents)}"
            )

    if live_state is None:
        if actual and not state_error:
            transient("账户有仓位但无本地实盘状态（需 --adopt-state）")
        # 审计 B-17：无状态不等于首次部署——此前跑过实盘却没有任何状态，过了决策时刻同样是漏跑。
        if live_history and not state_error:
            _check_missed_decision(report, cfg, live_state=None, now=now)
        return report

    if live_state.manual_review_required:
        report.alerts.append("降风险通道已触发紧急买回，待人工核对（核对后需运行 --adopt-state 解除）")
    if live_state.status != "confirmed":
        report.alerts.append(f"上次执行状态为 {live_state.status}（{live_state.decision_date}），需人工核对后重跑")
    # 审计 B-17：按巡检时刻调用统一交割谓词（08:00 UTC），不是按日期——到期日 08:00 前
    # 当日到期腿仍在交易所，记录有而交易所没有就是真实仓差。
    matched, mismatches = positions_match(
        live_state.actual_positions, actual,
        valuation_date=str(now.date()),
        option_tolerance=float(cfg.get("execution", {}).get("rebalance_threshold", 0.1)),
        valuation_ts=now,
    )
    if not matched:
        transient("本地状态与交易所仓位不一致: " + "; ".join(mismatches))

    _check_missed_decision(report, cfg, live_state=live_state, now=now)
    return report


# ADOPTED_PHASE 自 execution.live_state 导入（--adopt-state 写入，标记「当日尚无策略决策」，审计 B-17 / N-03）。


def _check_missed_decision(
    report: MonitorReport,
    cfg: dict,
    *,
    live_state: LiveExecutionState | None,
    now: pd.Timestamp,
) -> None:
    """已过当日决策时刻 1 小时仍无当日策略决策 → 告警（cron 漏跑）。

    审计 B-17：--adopt-state 也写当日 confirmed，但采纳不是策略决策；仅有当日采纳记录时
    同样告警，并单独说明，避免把采纳时间当成上次成功决策。
    """
    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    today = now.normalize()
    due = today + pd.Timedelta(hours=hour)
    recorded = live_state.decision_date if live_state is not None else ""
    last = None
    if recorded:
        try:
            last = pd.Timestamp(recorded).tz_localize("UTC")
        except Exception:
            report.alerts.append(f"本地状态 decision_date 日期格式非法: {recorded!r}")
            last = None
    if now < due + pd.Timedelta(hours=1):
        return
    if live_state is None:
        report.alerts.append(
            f"今日（{today.date()}）尚无成功决策：本地无实盘状态，但此前运行过实盘（cron 漏跑或状态丢失？）"
        )
    elif last is None or last < today:
        report.alerts.append(
            f"今日（{today.date()}）尚无成功决策：最近一次 {recorded or '无'}（cron 漏跑？）"
        )
    elif last == today and live_state.phase == ADOPTED_PHASE:
        report.alerts.append(
            f"今日（{today.date()}）仅有 --adopt-state 采纳记录，尚无策略决策"
            "（采纳不等于决策；运行 --execute 将执行今日策略决策）"
        )


def _fetch_position_quotes(
    rest,
    actual: Mapping[str, float],
    *,
    spot: float,
    now: pd.Timestamp,
) -> dict[str, OptionQuote]:
    """尽力拉取交易所已持仓期权的实时 ticker 供压力损失估算。"""
    from deribit.option_chain import _f, _normalize_iv

    now_utc = coerce_utc(now)
    quotes: dict[str, OptionQuote] = {}
    for sym, qty in sorted(actual.items()):
        if sym == PERP_COL or abs(float(qty)) <= 1e-9:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None or is_settled(parsed.expiry_str, now_utc):
            continue
        try:
            ticker = rest.public_get("public/ticker", {"instrument_name": sym}) or {}
        except Exception:
            continue
        if not isinstance(ticker, dict):
            continue
        mark_price = _f(ticker.get("mark_price"))
        mark_iv = _normalize_iv(_f(ticker.get("mark_iv")))
        if mark_price is None and mark_iv is None:
            continue
        greeks = ticker.get("greeks") or {}
        quotes[sym] = OptionQuote(
            raw_symbol=sym,
            underlying=parsed.underlying,
            expiry_str=parsed.expiry_str,
            strike=parsed.strike,
            option_type=parsed.option_type,
            bid_price=_f(ticker.get("best_bid_price")),
            ask_price=_f(ticker.get("best_ask_price")),
            mark_price=mark_price,
            mark_iv=mark_iv,
            delta=_f(greeks.get("delta")),
            index_price=_f(ticker.get("index_price")) or spot,
            timestamp=now_utc,
            expiration_timestamp=expiry_timestamp_utc(parsed.expiry_str),
        )
    return quotes


MONITOR_FAILURE_EXIT_CODE = 1
_SECRET_CFG_KEYS = (
    ("deribit", "api_key"), ("deribit", "api_secret"),
    ("monitor", "webhook_url"), ("monitor", "feishu_secret"), ("monitor", "telegram_chat_id"),
)


def _sanitize_text(cfg: dict, text: str, *, limit: int | None = None) -> str:
    """抹除文本中的配置凭据 / webhook / 通知标识原文（审计 B-16 / N-08），可选截断。"""
    for section, key in _SECRET_CFG_KEYS:
        value = (cfg.get(section) or {}).get(key) if isinstance(cfg.get(section), dict) else None
        if isinstance(value, str) and len(value) >= 4:
            text = text.replace(value, "***")
    if limit is not None and len(text) > limit:
        return text[:limit] + "…"
    return text


def _sanitized_error(cfg: dict, exc: BaseException, *, limit: int = 300) -> str:
    """巡检失败原因（脱敏、截断）：去掉配置里的凭据 / webhook / 通知标识原文。"""
    return _sanitize_text(cfg, f"{type(exc).__name__}: {exc}", limit=limit)


def run_monitor(cfg: dict, *, now: pd.Timestamp | None = None) -> int:
    """读取账户与本地状态，打印巡检结果；有告警返回 2，正常返回 0。

    审计 B-16：账户 / 仓位 / 挂单 / 状态采集本身抛异常时，此前直接逸出由 CLI 返回 1，
    报告与 webhook 都被跳过——只订阅 webhook 的值守会漏掉「巡检失效」。现对已加载配置的
    采集异常发送脱敏的「巡检自身失败」告警并返回 1（与风险告警的 2 区分）；配置都加载
    不了或进程没启动，仍须由外部心跳覆盖。
    """
    from run_trade.alerts import send_monitor_alert

    now = pd.Timestamp.now(tz="UTC") if now is None else now
    try:
        report = _collect_monitor_report(cfg, now=now)
    except Exception as exc:
        reason = _sanitized_error(cfg, exc)
        sanitized_tb = _sanitize_text(cfg, traceback.format_exc(), limit=4000).rstrip()
        logger.error(f"[monitor][ALERT] 巡检自身失败，未完成风险评估: {reason}\n{sanitized_tb}")
        failure = MonitorReport(alerts=[f"巡检自身失败，未完成风险评估（账户风险未知）: {reason}"])
        try:
            send_monitor_alert(cfg, failure, now=now)
        except Exception as send_exc:  # 发送本身已脱敏记录；这里只保证退出码
            logger.error(f"[monitor] 巡检失败告警发送异常: {type(send_exc).__name__}")
        return MONITOR_FAILURE_EXIT_CODE
    for line in report.info:
        logger.info(f"[monitor] {line}")
    for line in report.alerts:
        logger.error(f"[monitor][ALERT] {line}")
    if report.alerts:
        send_monitor_alert(cfg, report, now=now)
    else:
        logger.info("[monitor] 正常")
    return report.exit_code


def _lock_shows_live_history(lock_path: Path) -> bool:
    """目录锁是否代表此前真正运行过实盘（排除仅跑过 --bind-environment 的新目录，审计 N-03）。"""
    from execution.lock import LOCK_TAG_BIND_ONLY

    if not lock_path.exists():
        return False
    try:
        content = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    return not content.endswith(LOCK_TAG_BIND_ONLY)


def live_history_exists(state_path: Path | None = None) -> bool:
    """此前是否运行过实盘（审计 B-17 的首次部署豁免依据）。

    --execute / --adopt-state 持锁运行后锁文件长期保留；执行意图日志与独立降风险日志也只由实盘
    运行产生。三者都不存在（或目录锁仅由 --bind-environment 预绑定产生，审计 N-03）= 从未运行过
    实盘（首次部署），本地无状态时不按漏跑告警。路径在调用时读取，便于测试隔离。
    """
    import config.paths as paths

    return _lock_shows_live_history(paths.LIVE_LOCK_PATH) or any(
        path.exists()
        for path in (intent_journal_path(state_path), emergency_journal_path(state_path))
    )


def _collect_monitor_report(cfg: dict, *, now: pd.Timestamp) -> MonitorReport:
    """采集账户 / 仓位 / 挂单 / 本地状态并评估；任何采集异常原样上抛给 run_monitor。"""
    from data.deribit_history import index_name_for
    from deribit.executor import OptionsRebalancer
    from deribit.perp import PerpExecutor
    from execution.environment import LiveEnvironmentUnbound, check_live_environment
    from execution.lock import live_execution_lock_age
    from run_trade.session import _actual_positions

    # 审计 B-14：目录绑定的环境与当前配置冲突 → 抛出（走 B-16 巡检失败告警）；旧目录未绑定只告警、继续巡检
    environment_error = ""
    try:
        check_live_environment(cfg)
    except LiveEnvironmentUnbound as exc:
        environment_error = f"输出目录未绑定实盘环境，执行与采纳将被拒绝: {exc}"
    running = live_execution_lock_age()  # 先探测：执行进程若在读取途中结束，至多漏一次豁免
    rebalancer = OptionsRebalancer(cfg)
    perp = PerpExecutor(rebalancer.rest, get_perp_symbol(cfg), cfg)
    summary = rebalancer.get_account_summary()
    actual = _actual_positions(rebalancer, perp)
    account_error = ""
    try:
        strategy_blockers = rebalancer.strategy_position_problems()
    except RuntimeError as exc:
        strategy_blockers = []
        account_error = f"全账户仓位核对失败（执行前置检查同样会拒绝运行）: {exc}"
    currency = cfg.get("deribit", {}).get("currency", "BTC")
    try:
        index = rebalancer.rest.public_get("public/get_index_price", {"index_name": index_name_for(currency)})
        spot = float(index.get("index_price")) if isinstance(index, dict) else 0.0
    except Exception:
        spot = 0.0
    perp_orders = rebalancer.rest.private_get(
        "private/get_open_orders_by_instrument", {"instrument_name": perp.symbol},
    )
    if not isinstance(perp_orders, list):
        # null / 错误结构不能证明「无挂单」（审计 B-06）
        raise RuntimeError(f"{perp.symbol} 挂单查询回包无效（{type(perp_orders).__name__}）")
    open_orders = len(rebalancer.get_open_orders()) + len(perp_orders)

    state_error = ""
    try:
        live_state = LiveExecutionState.load(allow_backup=True)
    except (StateReadError, StateContentError) as exc:
        # 不可读（P3-5）与字段非法（复审 B-2）都告警；压力损失退回只按交易所仓位估算，
        # 也不把它报成「账户有仓位但无本地状态」。
        live_state = None
        state_error = f"本地状态不可用: {exc}"
    quotes = (
        _fetch_position_quotes(rebalancer.rest, actual, spot=spot, now=now)
        if actual and math.isfinite(spot) and spot > 0
        else None
    )
    return evaluate_monitor(
        cfg, summary=summary, actual=actual, live_state=live_state,
        spot=spot, open_orders=open_orders, now=now, execution_running_seconds=running,
        quotes=quotes, state_error=state_error,
        strategy_blockers=strategy_blockers, account_error=account_error,
        live_history=live_history_exists(),
        environment_error=environment_error,
    )
