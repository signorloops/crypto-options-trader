"""盘中只读风控巡检（硬伤审查 #10）。

实盘入口原本是「每日一次、跑完即退」的 CLI：两次运行之间账户发生任何事（崩盘、
保证金飙升、部分成交卡住、cron 没跑）都无人知晓。``--monitor`` 不下单，只读账户
与本地状态，发现以下任一情况即以退出码 2 结束（供 cron / 外部告警按退出码报警）：

- 交易所维持保证金 / 权益 > margin.exchange_mm_limit；
- 本地压力损失 / 权益 > margin.emergency_reduce_limit（按当前指数价重算）；
- 本地状态与交易所仓位不一致 / 上次执行停在 partial / 账户有仓位但无本地状态；
- 有挂单残留（每轮执行后订单应已成交或撤销）；
- 已过当日决策时刻但今天还没有成功决策（cron 漏跑）。

告警之后的处置（是否减仓）留给人：自动减仓需要与日频决策共享锁与状态推进，
误触发代价高，不在巡检里做。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import pandas as pd

from execution.live_state import LiveExecutionState, positions_match
from execution.strategy_state import strategy_from_dict
from models.margin import ShortLegRef, estimate_portfolio_mm, margin_config_from_dict
from models.option_math import DEFAULT_DECISION_HOUR_UTC
from models.perp import get_perp_spec, get_perp_symbol
from strategy.tail_engine.state import _primary_wing

logger = logging.getLogger(__name__)

ALERT_EXIT_CODE = 2


@dataclass
class MonitorReport:
    alerts: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return ALERT_EXIT_CODE if self.alerts else 0


def evaluate_monitor(
    cfg: dict,
    *,
    summary: dict,
    actual: dict[str, float],
    live_state: LiveExecutionState | None,
    spot: float,
    open_orders: int,
    now: pd.Timestamp,
) -> MonitorReport:
    """纯函数：给定账户/状态快照，产出告警（便于单测，不碰网络）。"""
    report = MonitorReport()
    mc = margin_config_from_dict(cfg)
    equity = float(summary.get("equity", 0.0) or 0.0)
    exchange_mm = float(summary.get("maintenance_margin", 0.0) or 0.0)
    if equity <= 0:
        report.alerts.append(f"账户权益异常: {equity}")
        return report

    mm_pct = exchange_mm / equity
    report.info.append(f"交易所 MM {exchange_mm:.6f} BTC = {mm_pct:.1%} 权益（上限 {mc.exchange_mm_limit:.0%}）")
    if mm_pct > mc.exchange_mm_limit:
        report.alerts.append(f"交易所维持保证金 {mm_pct:.1%} 超上限 {mc.exchange_mm_limit:.0%}")

    if open_orders:
        report.alerts.append(f"存在 {open_orders} 笔未完成挂单（执行后应已成交或撤销）")

    if live_state is None:
        if actual:
            report.alerts.append("账户有仓位但无本地实盘状态（需 --adopt-state）")
        return report

    if live_state.status != "confirmed":
        report.alerts.append(f"上次执行状态为 {live_state.status}（{live_state.decision_date}），需人工核对后重跑")
    matched, mismatches = positions_match(
        live_state.actual_positions, actual,
        valuation_date=str(now.date()),
        option_tolerance=float(cfg.get("execution", {}).get("rebalance_threshold", 0.1)),
    )
    if not matched:
        report.alerts.append("本地状态与交易所仓位不一致: " + "; ".join(mismatches))

    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    today = now.normalize()
    due = today + pd.Timedelta(hours=hour)
    last = pd.Timestamp(live_state.decision_date).tz_localize("UTC") if live_state.decision_date else None
    if now >= due + pd.Timedelta(hours=1) and (last is None or last < today):
        report.alerts.append(
            f"今日（{today.date()}）尚无成功决策：最近一次 {live_state.decision_date or '无'}（cron 漏跑？）"
        )

    if live_state.strategy and spot > 0:
        st, wings = strategy_from_dict(live_state.strategy)
        tail, tail_qty, extra = _primary_wing(wings)
        stress = estimate_portfolio_mm(
            [ShortLegRef(leg.quote, leg.contracts) for leg in st.shorts],
            spot=spot, perp_contracts=st.perp_contracts,
            tail=tail, tail_contracts=tail_qty, extra_longs=extra,
            spec=get_perp_spec(get_perp_symbol(cfg), cfg), mc=mc,
        )
        stress_pct = stress / equity
        report.info.append(
            f"压力损失 {stress:.6f} BTC = {stress_pct:.1%} 权益"
            f"（新开上限 {mc.new_risk_limit_calm:.0%} / 紧急 {mc.emergency_reduce_limit:.0%}）"
        )
        if stress_pct > mc.emergency_reduce_limit:
            report.alerts.append(
                f"压力损失 {stress_pct:.1%} 超紧急减仓线 {mc.emergency_reduce_limit:.0%}"
            )
    return report


def run_monitor(cfg: dict, *, now: pd.Timestamp | None = None) -> int:
    """读取账户与本地状态，打印巡检结果；有告警返回 2，正常返回 0。"""
    from data.deribit_history import index_name_for
    from deribit.executor import OptionsRebalancer
    from deribit.perp import PerpExecutor
    from run_trade.session import _actual_positions

    now = pd.Timestamp.now(tz="UTC") if now is None else now
    rebalancer = OptionsRebalancer(cfg)
    perp = PerpExecutor(rebalancer.rest, get_perp_symbol(cfg), cfg)
    summary = rebalancer.get_account_summary()
    actual = _actual_positions(rebalancer, perp)
    currency = cfg.get("deribit", {}).get("currency", "BTC")
    index = rebalancer.rest.public_get("public/get_index_price", {"index_name": index_name_for(currency)}) or {}
    spot = float(index.get("index_price", 0.0) or 0.0)
    perp_orders = rebalancer.rest.private_get(
        "private/get_open_orders_by_instrument", {"instrument_name": perp.symbol},
    ) or []
    open_orders = len(rebalancer.get_open_orders() or []) + len(perp_orders)

    report = evaluate_monitor(
        cfg, summary=summary, actual=actual, live_state=LiveExecutionState.load(),
        spot=spot, open_orders=open_orders, now=now,
    )
    for line in report.info:
        logger.info(f"[monitor] {line}")
    for line in report.alerts:
        logger.error(f"[monitor][ALERT] {line}")
    if not report.alerts:
        logger.info("[monitor] 正常")
    return report.exit_code
