"""committed strategy 与交易所仓位不一致时按腿收敛（审查 P1-1）。

两个入口共用：
- ``--execute`` 上一轮停在 partial、今天是更早决策日的次日（run_trade/executor.py）；
- ``--adopt-state`` 发现 strategy 与仓位不一致（run_trade/session.py）——此前直接清空，
  lots / entry_mark / exit policy 全部丢失；现在先尝试收敛，收敛不了才清空。

规则在 execution/strategy_state.converge_partial_strategy（纯函数）；这里补上行情
（快照 / spot，只在需要时加载）与收敛后的一致性复核。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import pandas as pd

from config.paths import LIVE_CACHE_PATH
from data.cache import load_cache
from execution.live_state import LiveExecutionState
from execution.strategy_state import converge_partial_strategy, strategy_to_dict
from models.option_math import DEFAULT_DECISION_HOUR_UTC
from models.symbols import OptionQuote
from run_trade.session import strategy_book_matches
from run_trade.state_errors import MarketDataUnavailable
from strategy.tail_engine.orchestrator import resolve_decision_snapshot

logger = logging.getLogger(__name__)


def decision_ts_for(cfg: dict, day: str) -> pd.Timestamp:
    hour = int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
    return pd.Timestamp(day).tz_localize("UTC") + pd.Timedelta(hours=hour)


class LazyMarket:
    """收敛只在遇到两份账本都不认识的腿、或 perp 多出 USD 时才需要快照与 spot。"""

    def __init__(
        self,
        cfg: dict,
        decision_date: str,
        *,
        cache_loader: Callable[[], dict] | None = None,
        spot_hint: Callable[[], float | None] | None = None,
    ) -> None:
        self.cfg, self.decision_date = cfg, decision_date
        self._cache_loader = cache_loader or (lambda: load_cache(LIVE_CACHE_PATH))
        self._spot_hint = spot_hint
        self._cache: dict | None = None
        self._quotes: dict[str, OptionQuote] | None = None

    def _load(self) -> dict:
        if self._cache is None:
            try:
                cache = self._cache_loader()
            except Exception as exc:
                # 行情取不到 ≠ 状态不一致（复审 B1）：调用方据此拒绝，但不进降风险通道。
                raise MarketDataUnavailable(
                    f"实盘 cache 读取失败（收敛需要快照 / spot）: {type(exc).__name__}: {exc}"
                ) from exc
            if not cache:
                raise MarketDataUnavailable("实盘 cache 不可用（收敛需要快照 / spot）")
            self._cache = cache
        return self._cache

    def quote_for(self, symbol: str) -> OptionQuote | None:
        if self._quotes is None:
            hour = int(self.cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC))
            try:
                snap, _ts = resolve_decision_snapshot(
                    self._load()["snapshots"], self.decision_date, hour, on_missing="raise",
                )
            except MarketDataUnavailable:
                raise
            except Exception as exc:
                raise MarketDataUnavailable(
                    f"取不到 {self.decision_date} 的期权链快照（收敛需要）: {type(exc).__name__}: {exc}"
                ) from exc
            self._quotes = {quote.raw_symbol: quote for quote in snap.quotes}
        return self._quotes.get(symbol)

    def spot(self) -> float | None:
        if self._spot_hint is not None:
            try:
                value = self._spot_hint()
            except Exception as exc:  # 退回 cache 的最新 spot
                logger.warning(f"取指数价失败，改用 cache spot: {exc}")
                value = None
            if value and float(value) > 0:
                return float(value)
        try:
            return float(self._load()["underlying_close"].iloc[-1, 0])
        except MarketDataUnavailable:
            raise
        except Exception as exc:
            raise MarketDataUnavailable(
                f"实盘 cache 里没有可用的 spot（收敛需要）: {type(exc).__name__}: {exc}"
            ) from exc


def converge_live_state(
    cfg: dict,
    live_state: LiveExecutionState,
    *,
    actual: dict[str, float],
    decision_date: str,
    decision_ts: Any,
    market: LazyMarket,
) -> tuple[dict, dict]:
    """收敛并复核：返回 (strategy_blob, audit)；无法收敛或复核不一致抛 RuntimeError。"""
    wheel_cfg = cfg.get("wheel", {})
    pending = live_state.pending_strategy if live_state.status == "partial" else None
    st, wings, audit = converge_partial_strategy(
        live_state.strategy,
        pending,
        recorded=dict(live_state.actual_positions),
        actual=dict(actual),
        fills=list(live_state.fills),
        partial_decision_ts=decision_ts_for(cfg, live_state.decision_date),
        decision_ts=decision_ts,
        decision_date=decision_date,
        quote_for=market.quote_for,
        spot=market.spot,
        daily_max_dte=int(wheel_cfg.get("daily_max_dte", 3)),
        daily_take_profit_pct=float(wheel_cfg.get("volatile_daily_take_profit_pct", 0.80)),
    )
    blob = strategy_to_dict(st, wings)
    consistent, mismatches = strategy_book_matches(
        blob,
        actual,
        valuation_date=decision_date,
        option_tolerance=float(cfg.get("execution", {}).get("rebalance_threshold", 0.1)),
    )
    if not consistent:
        raise RuntimeError("收敛后的 strategy 仍与交易所仓位不一致: " + "; ".join(mismatches))
    return blob, audit


def describe(audit: dict) -> str:
    """审计摘要（日志用）。"""
    parts = [f"底账 {audit['base']}", f"lots {audit['lots']}", f"腿来源 {audit['legs'] or '无'}"]
    if audit.get("wings"):
        parts.append(f"翼来源 {audit['wings']}")
    if audit.get("redo_settlement"):
        parts.append(f"重做结算 {audit['redo_settlement']}")
    if audit.get("notes"):
        parts.append(f"备注 {audit['notes']}")
    return "，".join(parts)
