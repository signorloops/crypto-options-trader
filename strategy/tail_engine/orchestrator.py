"""Step 3 子模块：单日决策编排：wheel + tail + margin + 执行"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pandas as pd

from accounting.ledger import Ledger
from accounting.portfolio import PositionBook
from accounting.premium import PremiumSummary
from backtest.engine import NavTracker
from models.option_math import DEFAULT_DECISION_HOUR_UTC, SettlementPrices
from models.symbols import OptionChainSnapshot, OptionQuote
from risk.limits import RiskManager
from strategy.actions import StrategyAction
from strategy.tail_engine.helpers import _expiry_dte, _refresh_option_quote, _tail_config
from strategy.tail_engine.lifecycle import _rollback_wings_for_rejected_tail
from strategy.tail_engine.manager import (
    _apply_margin_controls,
    _execute_strategy_target,
    _manage_tail,
    _tail_action_rejected,
)
from strategy.tail_engine.paper import PaperBroker
from strategy.tail_engine.state import _merge_wings, _primary_wing
from strategy.wheel import WheelState, run_wheel_day, wheel_config_from_dict, wheel_positions

logger = logging.getLogger(__name__)


def _series_value(series: pd.Series, date: pd.Timestamp, default):
    if date not in series.index:
        return default
    value = series.loc[date]
    return default if pd.isna(value) else value


def decision_timestamp(date, decision_hour_utc: int = DEFAULT_DECISION_HOUR_UTC) -> datetime:
    """决策时刻时间戳：date（任意日期类）+ 指定 UTC 小时。"""
    d = pd.Timestamp(date).date()
    return datetime(d.year, d.month, d.day, int(decision_hour_utc), 0, 0, tzinfo=UTC)


def resolve_decision_snapshot(
    snapshots: list[OptionChainSnapshot],
    date,
    decision_hour_utc: int = DEFAULT_DECISION_HOUR_UTC,
    *,
    on_missing: str = "skip",
    max_capture_delay: pd.Timedelta | None = None,
):
    """决策日快照的 as-of 解析——回测与实盘共用的唯一实现（审计 #6/#10）。

    规则（防前视，P2-24）：优先当日快照；缺失时取最近的「已发生」快照
    （<= 决策日，绝不用 snapshots[-1] 的未来快照）并 restamp 到决策时刻。

    审计 B-19：同日多份快照按 ``select_decision_capture`` 选取，与列表顺序无关。
    max_capture_delay（研究口径）：当日快照全部晚于决策时刻 + 该延迟采集时视为当日无合格快照，
    按缺失处理回退更早日期；None（实盘口径）取当日采集最晚的一份——实盘采集晚于整点不等于前视。

    on_missing:
    - "skip"（回测）：数据起点前无任何已发生快照 → 返回 None（调用方 continue）；
    - "raise"（实盘）：raise RuntimeError——实盘绝不能用未来快照出真金目标。
    返回 (snap, decision_ts)。
    """
    from data.historical import select_decision_capture, snapshot_capture_ts, snapshot_day

    day = pd.Timestamp(date).normalize()
    decision_ts = decision_timestamp(day, decision_hour_utc)
    same_day = [s for s in snapshots if snapshot_day(s) == day]
    snap, qualified = select_decision_capture(same_day, decision_ts, max_capture_delay)
    if snap is None or not qualified:
        prior = sorted((s for s in snapshots if snapshot_day(s) < day), key=snapshot_capture_ts)
        if not prior:
            if on_missing == "raise":
                raise RuntimeError(
                    f"决策日 {day.date()} 之前没有任何期权链快照，拒绝用未来快照出目标"
                )
            return None, decision_ts
        snap = _restamp_snapshot(prior[-1], decision_ts)
    return snap, decision_ts


def _restamp_snapshot(snap: OptionChainSnapshot, decision_ts: datetime) -> OptionChainSnapshot:
    """缺当日快照回退时，用决策时刻重打 quotes.timestamp，避免 DTE/hours 错算（A4）。"""
    quotes = [replace(q, timestamp=decision_ts) for q in snap.quotes]
    return OptionChainSnapshot(
        exchange=snap.exchange,
        underlying=snap.underlying,
        timestamp=decision_ts,
        quotes=quotes,
        raw=getattr(snap, "raw", None),
    )


def _journal_record(
    *,
    ds: str,
    st: WheelState,
    spot: float,
    iv: float,
    atm_iv: float | None,
    regime: str,
    equity_btc: float,
    mm_btc: float,
    mm_pct: float,
    mm_limit: float,
    premium_summary: PremiumSummary,
    actions: list[StrategyAction],
    intents: list,
    decisions: list,
    side: str | None,
    wings: dict[str, tuple[OptionQuote, float]],
    date: pd.Timestamp,
    wheel_logs: list[str],
    tail_logs: list[str],
    positions: dict[str, float],
) -> dict:
    primary, _, _ = _primary_wing(wings)
    return {
        "date": ds,
        "phase": st.phase.value,
        "spot": spot,
        "iv_rank": iv,
        "atm_iv": atm_iv,
        "regime": regime,
        "equity_btc": equity_btc,
        "maintenance_margin_btc": round(mm_btc, 6),
        "mm_pct": round(mm_pct, 4),
        "mm_limit_pct": mm_limit,
        "premium_pool": round(premium_summary.balance_btc, 6),
        "premium_earned": round(premium_summary.total_earned_btc, 6),
        "premium_spent": round(premium_summary.total_spent_btc, 6),
        "strategy_action_count": len(actions),
        "intent_count": len(intents),
        "fill_count": sum(decision.approved for decision in decisions),
        "rejected_count": sum(not decision.approved for decision in decisions),
        "tail_side": side,
        "tail_symbol": primary.raw_symbol if primary else None,
        "tail_symbols": {
            side_key: quote.raw_symbol for side_key, (quote, _) in wings.items()
        },
        "tail_dte": _expiry_dte(primary.expiry_str, date) if primary else None,
        "wheel_actions": wheel_logs,
        "tail_actions": tail_logs,
        "positions": dict(positions),
    }


@dataclass
class ProposeLiveDayResult:
    state: WheelState
    wings: dict[str, tuple[OptionQuote, float]]
    target_positions: dict[str, float]
    phase: str
    regime: str
    journal_row: dict
    premium_cursor: int


def propose_live_day(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    *,
    snap: OptionChainSnapshot,
    spot: float,
    iv_rank: float,
    atm_iv: float | None,
    regime: str,
    cfg: dict,
    date: pd.Timestamp,
    price_history: pd.Series | None = None,
    exec_book: PositionBook | None = None,
    ledger: Ledger | None = None,
    paper: PaperBroker | None = None,
    risk: RiskManager | None = None,
    premium_cursor: int = 0,
    delivery_price: SettlementPrices = None,
    sizing_equity_btc: float | None = None,
) -> ProposeLiveDayResult:
    """从 committed WheelState 推进单日目标（P0-5 实盘路径）。

    sizing_equity_btc：研究路径由 NavTracker 传入当日决策前 NAV（硬伤审查 #9），
    定仓 / 风险预算 / 每腿目标名义均按它计算；None 时用 account.equity_btc
    （实盘 session 已把它覆盖为 API 实时权益）。
    """
    wcfg = wheel_config_from_dict(cfg)
    if sizing_equity_btc is not None and wcfg.margin is not None:
        wcfg.margin.dynamic_equity_btc = float(sizing_equity_btc)
    tcfg = _tail_config(cfg)
    # 每腿目标名义随（当日）权益缩放（硬伤审查 #1）；leg_notional_pct=0 时回落绝对张数
    opt_size = wcfg.margin.leg_target_contracts() if wcfg.margin else 1.0
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    ds = str(pd.Timestamp(date).date())
    exec_book = exec_book if exec_book is not None else PositionBook()
    ledger = ledger if ledger is not None else Ledger(initial_equity_btc=0.0)
    paper = paper if paper is not None else PaperBroker()
    risk = risk if risk is not None else RiskManager(strict=cfg.get("risk", {}).get("strict", True))

    refreshed: dict[str, tuple[OptionQuote, float]] = {}
    for side_key, (quote, qty) in wings.items():
        refreshed[side_key] = (_refresh_option_quote(quote, snap, spot, date), qty)
    wings = refreshed

    primary, primary_qty, _ = _primary_wing(wings)
    st, pos, wlogs, wactions = run_wheel_day(
        st,
        pd.Timestamp(date).normalize() + pd.Timedelta(hours=decision_hour_utc),
        snap,
        spot,
        iv_rank,
        wcfg,
        regime=regime,
        tail=primary,
        tail_contracts=primary_qty,
        price_history=price_history,
        atm_iv=atm_iv,
        return_actions=True,
        delivery_price=delivery_price,
    )
    structured_actions = list(wactions)
    tlogs: list[str] = []

    wings_snapshot = {k: (q, c) for k, (q, c) in wings.items()}
    tail_result = _manage_tail(
        st, wings, snap, spot, date, ds, opt_size, tcfg, cfg,
        delivery_price=delivery_price,
    )
    wings = tail_result.wings
    side = tail_result.side
    structured_actions.extend(tail_result.actions)
    tlogs.extend(tail_result.logs)

    exec_option_step = max(
        float(wcfg.margin.min_contracts) if wcfg.margin is not None else 0.1,
        float((cfg.get("execution") or {}).get("rebalance_threshold", 0.0) or 0.0),
    )
    pos, reduce_actions, reduce_logs, mm_btc, mm_pct, mm_limit = _apply_margin_controls(
        st,
        wings,
        snap,
        spot,
        date,
        ds,
        opt_size,
        wcfg,
        regime,
        cfg.get("risk", {}).get("strict", True),
        # E1：强平门控用 manage 前已持翼；新开仓门控仍用含计划翼的 projected wings
        reduce_wings=wings_snapshot,
        option_step=exec_option_step,
    )
    structured_actions.extend(reduce_actions)
    tlogs.extend(reduce_logs)

    execution = _execute_strategy_target(
        st=st,
        pos=pos,
        actions=structured_actions,
        snap=snap,
        spot=spot,
        date=date,
        ds=ds,
        regime=regime,
        mm_btc=mm_btc,
        mm_pct=mm_pct,
        mm_limit=mm_limit,
        premium_cursor=premium_cursor,
        ledger=ledger,
        exec_book=exec_book,
        risk=risk,
        paper=paper,
    )
    if _tail_action_rejected(execution.decisions):
        # 按 side 精细回滚：异侧已批准 buy_tail 保留；当日已结算 wing 不复活（R18-1/C2）
        wings = _rollback_wings_for_rejected_tail(
            tail_result.wings, wings_snapshot, execution.decisions, date, cfg,
        )

    equity_btc = wcfg.margin.sizing_equity_btc if wcfg.margin else 1.0
    journal_row = _journal_record(
        ds=ds,
        st=st,
        spot=spot,
        iv=iv_rank,
        atm_iv=atm_iv,
        regime=regime,
        equity_btc=equity_btc,
        mm_btc=mm_btc,
        mm_pct=mm_pct,
        mm_limit=mm_limit,
        premium_summary=execution.premium_summary,
        actions=structured_actions,
        intents=execution.intents,
        decisions=execution.decisions,
        side=side,
        wings=wings,
        date=date,
        wheel_logs=wlogs,
        tail_logs=tlogs,
        positions=execution.executed_positions,
    )
    return ProposeLiveDayResult(
        state=st,
        wings=wings,
        target_positions=dict(execution.executed_positions),
        phase=st.phase.value,
        regime=regime,
        journal_row=journal_row,
        premium_cursor=execution.premium_cursor,
    )


def seed_exec_book_from_strategy(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
) -> PositionBook:
    """用 committed 仓位播种纸面账本，使单日 propose 只对增量意图做风控。"""
    book = PositionBook()
    pos = wheel_positions(st)
    _merge_wings(pos, wings)
    for symbol, qty in pos.items():
        book.set(symbol, qty)
    return book


def simulate_wheel_with_tail(
    snapshots: list,
    underlying_close: pd.DataFrame,
    iv_rank: pd.Series,
    iv_series: pd.Series,
    regime_series: pd.Series,
    cfg: dict,
    *,
    return_ledger: bool = False,
    return_state: bool = False,
    delivery_prices: pd.Series | None = None,
    funding_rates_8h: pd.Series | None = None,
    track_nav: bool = True,
    price_history: pd.Series | None = None,
):
    """逐日推进 Wheel + 尾部套保，产出目标仓位矩阵与 journal。

    track_nav=True（默认）：NavTracker 与模拟同步记账，每日按决策前 NAV 定仓
    （硬伤审查 #9：亏损路径不得按初始权益满额开仓）。False = 旧静态权益口径。
    price_history：比 underlying_close 更长的收盘序列（walk-forward warm-up），
    趋势/波动回看取其中截至当日的部分；缺省用 underlying_close 自身。
    """
    col = underlying_close.columns[0]
    # 日频决策时刻：Deribit 08:00 UTC 交割之后（默认 09:00），到期腿在决策时
    # 已由交易所完成现金交割；早于 08:00 的决策时刻会把当日到期腿误判为未到期。
    decision_hour_utc = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    # 审计 B-19：研究口径只接受决策时刻 + data.snapshot_max_delay_minutes 之内采集的当日快照
    from data.historical import snapshot_max_delay_from_cfg

    max_capture_delay = snapshot_max_delay_from_cfg(cfg)

    st = WheelState()
    wings: dict[str, tuple[OptionQuote, float]] = {}
    all_cols: set[str] = set()
    rows: list[dict] = []
    decision_dates: list[pd.Timestamp] = []
    journal: list[dict] = []
    strategy_ledger = Ledger(initial_equity_btc=0.0)
    exec_book = PositionBook()
    paper = PaperBroker()
    risk = RiskManager(strict=cfg.get("risk", {}).get("strict", True))
    premium_cursor = 0
    tracker = (
        NavTracker(
            cfg,
            raw_spot=underlying_close[col],
            delivery_prices=delivery_prices,
            funding_rates_8h=funding_rates_8h,
            snapshots=snapshots,
        )
        if track_nav else None
    )

    norm_delivery: pd.Series | None = None
    if delivery_prices is not None and len(delivery_prices):
        norm_delivery = delivery_prices.copy()
        norm_delivery.index = pd.DatetimeIndex(norm_delivery.index).tz_localize(None).normalize()
        norm_delivery = norm_delivery[~norm_delivery.index.duplicated(keep="last")].sort_index().dropna()

    for i, date in enumerate(underlying_close.index):
        snap, _ts = resolve_decision_snapshot(
            snapshots, date, decision_hour_utc, on_missing="skip", max_capture_delay=max_capture_delay,
        )
        if snap is None:
            continue
        spot = float(underlying_close.loc[date, col])
        iv = float(_series_value(iv_rank, date, 0.0))
        atm_value = _series_value(iv_series, date, None)
        atm_iv = float(atm_value) if atm_value is not None else None
        regime = str(_series_value(regime_series, date, "normal"))
        price_hist = (
            price_history.loc[:date] if price_history is not None
            else underlying_close[col].iloc[: i + 1]
        )

        day_delivery: dict[str, float] | None = None
        if norm_delivery is not None:
            # 传截至当日的因果交割价映射（<= date，无前视），使缺口日后补结算的腿
            # 按各自到期日取价，与 BacktestEngine / 实盘口径一致。
            causal = norm_delivery.loc[norm_delivery.index <= pd.Timestamp(date).normalize()]
            if len(causal):
                day_delivery = {d.date().isoformat(): float(v) for d, v in causal.items()}

        sizing_equity = tracker.mark_to_market(date, snap, spot) if tracker is not None else None

        day = propose_live_day(
            st,
            wings,
            snap=snap,
            spot=spot,
            iv_rank=iv,
            atm_iv=atm_iv,
            regime=regime,
            cfg=cfg,
            date=date,
            price_history=price_hist,
            exec_book=exec_book,
            ledger=strategy_ledger,
            paper=paper,
            risk=risk,
            premium_cursor=premium_cursor,
            delivery_price=day_delivery,
            sizing_equity_btc=sizing_equity,
        )
        if tracker is not None:
            tracker.apply_target(day.target_positions)
        st = day.state
        wings = day.wings
        premium_cursor = day.premium_cursor
        executed_pos = day.target_positions
        all_cols.update(executed_pos)
        rows.append(executed_pos)
        decision_dates.append(date)
        journal.append(day.journal_row)

    columns = sorted(all_cols)
    data = [[row.get(c, 0.0) for c in columns] for row in rows]
    # 索引必须是实际决策过的日期（P2-24 跳过数据起点前无已发生快照的日子），
    # 不能直接用 underlying_close.index——跳过会让行数与索引长度失配，
    # 一旦后续任意日开仓（列非空）就 ValueError。
    positions = pd.DataFrame(data, index=pd.DatetimeIndex(decision_dates), columns=columns)
    if return_state and return_ledger:
        return positions, journal, strategy_ledger, st, wings
    if return_state:
        return positions, journal, st, wings
    if return_ledger:
        return positions, journal, strategy_ledger
    return positions, journal


def latest_target_positions(positions: pd.DataFrame) -> pd.Series:
    return positions.iloc[-1][positions.iloc[-1] != 0].sort_values()
