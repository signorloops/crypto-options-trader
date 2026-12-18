"""Event-driven portfolio backtest engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from accounting.ledger import EventType, Ledger, LedgerEvent
from accounting.portfolio import PositionBook
from config.schema import DEFAULTS
from models.fees import FeeSchedule, is_daily_option_expiry_by_creation, option_tick_btc
from models.instruments import PERP_COL
from models.option_math import (
    DEFAULT_DECISION_HOUR_UTC,
    expiry_date,
    expiry_timestamp_utc,
    is_settled,
    option_payoff_btc,
    parse_option_symbol,
)
from models.perp import InversePerpSpec, btc_exposure_from_contracts, get_perp_spec, get_perp_symbol, perp_pnl_btc


class DeliveryPriceMissingError(RuntimeError):
    """到期头寸缺少交割价（delivery price）。

    交割 payoff 绝不允许静默记 0：必须用历史交割价，或显式开启
    backtest.allow_delivery_price_proxy 接受带 proxy 标记的近似价。
    """


@dataclass
class BacktestResult:
    pnl: pd.DataFrame
    ledger: Ledger
    positions: pd.DataFrame

    @property
    def events(self) -> pd.DataFrame:
        return self.ledger.to_frame()


@dataclass(frozen=True)
class _DayContext:
    """单日回测上下文：行时间戳、决策时刻、当日 marks 与 spot。"""

    date: pd.Timestamp
    date_str: str
    marks: pd.Series
    spot: float
    decision_ts: pd.Timestamp


@dataclass
class _RunState:
    """逐日循环的跨日状态（上一行的 marks/spot/日期/NAV）。"""

    prev_nav: float = 0.0
    prev_marks: pd.Series | None = None
    prev_spot: float | None = None
    prev_date: pd.Timestamp | None = None


@dataclass(frozen=True)
class _MTMResult:
    """单日 MTM + funding 汇总（供快照行使用）。"""

    opt_pnl: float = 0.0
    perp_pnl: float = 0.0
    perp_funding: float = 0.0


class BacktestEngine:
    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        *,
        spec: InversePerpSpec | None = None,
        perp_col: str = PERP_COL,
    ) -> None:
        self.cfg = cfg or {}
        self.perp_col = perp_col
        perp_symbol = get_perp_symbol(self.cfg)
        self.spec = spec or get_perp_spec(perp_symbol, self.cfg)
        self.initial_equity_btc = float(self.cfg.get("account", {}).get("equity_btc", 1.0))
        backtest_cfg = self.cfg.get("backtest", {})
        self.fees = FeeSchedule.from_config(self.cfg)
        # 审计 #22：回退值此前是 0.0 而 default.yaml 是 0.02——手搓 dict 的
        # 调用方会静默拿到零滑点。改读 DEFAULTS（与 yaml 逐值一致，有 parity 测试）。
        self.option_slippage_pct = float(
            backtest_cfg.get("option_slippage_pct", DEFAULTS["backtest"]["option_slippage_pct"])
        )
        # 理论审查 #5：按 mark 百分比的滑点对便宜价外期权偏乐观——Deribit 一档 tick
        # （<0.005 BTC 为 0.0001）就可能是 mark 的 5–20%。成交价至少差 N 个 tick。
        self.option_slippage_ticks = float(
            backtest_cfg.get("option_slippage_ticks", DEFAULTS["backtest"]["option_slippage_ticks"])
        )
        # 回测行的决策时刻：与 step3 一致取 Deribit 08:00 UTC 交割之后（默认 09:00）。
        # 唯一事实源是 wheel.decision_hour_utc；backtest 段同名键仅为旧配置
        # 兼容（schema 校验两段一致），缺省时回退 wheel 段。
        self.decision_hour_utc = int(
            backtest_cfg.get(
                "decision_hour_utc",
                self.cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC),
            )
        )
        # 交割价缺失时是否允许用结算行 spot 作显式 proxy（默认禁止：payoff 不得静默记 0）。
        self.allow_delivery_price_proxy = bool(backtest_cfg.get("allow_delivery_price_proxy", False))

    # ------------------------------------------------------------------
    # 主循环：薄编排。每日顺序 _settle_expired → _record_mtm →
    # _rebalance → _snapshot，四个阶段各自独立可测。
    # ------------------------------------------------------------------

    def run(
        self,
        target_positions: pd.DataFrame,
        option_marks: pd.DataFrame,
        spot: pd.Series,
        *,
        delivery_prices: dict[str, float] | pd.Series | None = None,
        funding_rates_8h: pd.Series | None = None,
        snapshots: list | None = None,
    ) -> BacktestResult:
        # 期权合约的创建日期映射（symbol → YYYY-MM-DD），用于区分「周五到期的
        # daily」与周权（P2 修复接线：is_daily_option_expiry_by_creation）。
        self._creation_dates = self._collect_creation_dates(snapshots)
        raw_spot = spot
        positions = target_positions.copy().sort_index().fillna(0.0)
        spot = spot.reindex(positions.index).ffill()
        opt_cols = [c for c in positions.columns if c != self.perp_col]
        marks = (
            option_marks.reindex(columns=opt_cols, fill_value=0.0)
            .reindex(positions.index)
            .ffill()
            .fillna(0.0)
        )
        funding_series = self._normalize_funding_series(funding_rates_8h)

        ledger = Ledger(initial_equity_btc=self.initial_equity_btc)
        book = PositionBook()
        # 已结算 event id（symbol|expiry）：防止 target 跨到期日仍非零时
        # 结算→重开→再结算累积 phantom payoff（审计 R2）
        settled_ids: set[str] = set()
        state = _RunState(prev_nav=self.initial_equity_btc)
        rows: list[dict[str, float]] = []

        for date, target in positions.iterrows():
            day = self._day_context(date, marks, spot, has_options=bool(opt_cols))
            self._settle_expired(ledger, book, day, delivery_prices, raw_spot, settled_ids)
            mtm = self._record_mtm(ledger, book, day, state, funding_series)
            nav_before_rebalance = self._rebalance(ledger, book, day, target, opt_cols, settled_ids)
            self._snapshot(ledger, book, day, mtm, state, rows, nav_before_rebalance=nav_before_rebalance)

        pnl = pd.DataFrame(rows, index=positions.index)
        return BacktestResult(pnl=pnl, ledger=ledger, positions=positions)

    # ------------------------------------------------------------------
    # 四个管线阶段
    # ------------------------------------------------------------------

    def _settle_expired(
        self,
        ledger: Ledger,
        book: PositionBook,
        day: _DayContext,
        delivery_prices: dict[str, float] | pd.Series | None,
        raw_spot: pd.Series | None,
        settled_ids: set[str],
    ) -> None:
        """阶段 1 · 结算扫描：任何仍持有但已过交割时刻的期权先入账 settlement。

        到期是显式账本事件，不能靠「目标仓位不再出现该 symbol」隐式处理；
        必须先于 MTM/调仓执行，当日后续阶段看到的是已扣除 payoff 的账。
        """
        self._settle_expired_options(
            ledger,
            book,
            day.date_str,
            day.decision_ts,
            delivery_prices,
            raw_spot,
            day.spot,
            settled_ids,
        )

    def _record_mtm(
        self,
        ledger: Ledger,
        book: PositionBook,
        day: _DayContext,
        state: _RunState,
        funding_series: pd.Series | None,
    ) -> _MTMResult:
        """阶段 2 · MTM：期权 MTM、perp MTM 与 perp funding（按当日 funding 序列）。"""
        opt_pnl = self._record_option_mtm(ledger, book, day.date_str, state.prev_marks, day.marks)
        perp_pnl = self._record_perp_mtm(ledger, book, day.date_str, state.prev_spot, day.spot)
        perp_funding = self._record_perp_funding(
            ledger,
            book,
            day.date_str,
            day.spot,
            elapsed_days=self._elapsed_days(day.date, state.prev_date),
            rate_8h=self._funding_rate_for(funding_series, day.date),
            segments=self._funding_segments(funding_series, day.date, state.prev_date),
        )
        return _MTMResult(opt_pnl=opt_pnl, perp_pnl=perp_pnl, perp_funding=perp_funding)

    def _rebalance(
        self,
        ledger: Ledger,
        book: PositionBook,
        day: _DayContext,
        target: pd.Series,
        opt_cols: list[str],
        settled_ids: set[str],
    ) -> float:
        """阶段 3 · 调仓：期权与 perp 调到当日目标。

        返回调仓前 NAV（供快照 metadata 记录 nav_before_rebalance）。
        """
        nav_before_rebalance = self._nav(ledger, book, day.marks)
        self._rebalance_options(
            ledger,
            book,
            day.date_str,
            target,
            day.marks,
            opt_cols,
            decision_ts=day.decision_ts,
            settled_ids=settled_ids,
        )
        self._rebalance_perp(ledger, book, day.date_str, target, day.spot)
        return nav_before_rebalance

    def _snapshot(
        self,
        ledger: Ledger,
        book: PositionBook,
        day: _DayContext,
        mtm: _MTMResult,
        state: _RunState,
        rows: list[dict[str, float]],
        *,
        nav_before_rebalance: float,
    ) -> float:
        """阶段 4 · 快照：NAV 快照 + 日收益行入 rows，并滚动 state 到下一日。

        返回当日 NAV。
        """
        gross = self._gross_exposure(book, day.marks, day.spot)
        nav = self._nav(ledger, book, day.marks)
        rows.append({
            "opt_pnl": mtm.opt_pnl,
            "perp_pnl_btc": mtm.perp_pnl,
            "perp_funding_btc": mtm.perp_funding,
            "daily_pnl": nav - state.prev_nav,
            "gross_exposure_btc": gross,
            "strategy_return": self._strategy_return(nav, state.prev_nav),
            "cumulative_pnl": nav - self.initial_equity_btc,
            "equity_btc": nav,
            "cumulative_return": self._cumulative_return(nav),
        })
        ledger.snapshot(
            day.date_str,
            nav_btc=nav,
            metadata={
                "cash_btc": ledger.cash_btc,
                "option_value_btc": book.option_value_btc(day.marks.to_dict(), exclude={self.perp_col}),
                "nav_before_rebalance": nav_before_rebalance,
            },
        )
        self._advance_state(state, day, nav)
        return nav

    # ------------------------------------------------------------------
    # 管线辅助
    # ------------------------------------------------------------------

    def _day_context(
        self,
        date: Any,
        marks: pd.DataFrame,
        spot: pd.Series,
        *,
        has_options: bool,
    ) -> _DayContext:
        row_ts = pd.Timestamp(date)
        decision_ts = (
            row_ts if row_ts != row_ts.normalize()
            else row_ts + pd.Timedelta(hours=self.decision_hour_utc)
        )
        return _DayContext(
            date=row_ts,
            date_str=str(row_ts.date()),
            marks=marks.loc[date] if has_options else pd.Series(dtype=float),
            spot=float(spot.loc[date]) if pd.notna(spot.loc[date]) else 0.0,
            decision_ts=decision_ts,
        )

    @staticmethod
    def _collect_creation_dates(snapshots: list | None) -> dict[str, str]:
        """收集每个合约最早出现的 creation_date（避免后日快照覆盖导致周权误判为日权）。"""
        creation_dates: dict[str, str] = {}
        for snap in snapshots or []:
            for q in getattr(snap, "quotes", []):
                cd = getattr(q, "creation_date", None)
                if cd and (q.raw_symbol not in creation_dates or cd < creation_dates[q.raw_symbol]):
                    creation_dates[q.raw_symbol] = cd
        return creation_dates

    @staticmethod
    def _normalize_funding_series(funding_rates_8h: pd.Series | None) -> pd.Series | None:
        if funding_rates_8h is None or len(funding_rates_8h) == 0:
            return None
        series = funding_rates_8h.copy()
        series.index = pd.DatetimeIndex(series.index).tz_localize(None).normalize()
        return series[~series.index.duplicated(keep="last")].sort_index()

    @staticmethod
    def _elapsed_days(current: pd.Timestamp, prev_date: pd.Timestamp | None) -> float:
        if prev_date is None:
            return 0.0
        return max((current - prev_date).total_seconds() / 86400.0, 0.0)

    @staticmethod
    def _funding_rate_for(funding_series: pd.Series | None, current: pd.Timestamp) -> float | None:
        if funding_series is None:
            return None
        day = current.normalize()
        if day in funding_series.index and pd.notna(funding_series.loc[day]):
            return float(funding_series.loc[day])
        return None

    @classmethod
    def _funding_segments(
        cls,
        funding_series: pd.Series | None,
        current: pd.Timestamp,
        prev_date: pd.Timestamp | None,
    ) -> list[tuple[pd.Timestamp, float, float | None, str]]:
        """把 (prev_date, current] 拆成逐日 funding 计提段（审计 B-18）。

        快照缺口日（如只有 12/1、12/3 两行）的 funding 不能被删、也不能由区间末日的单一费率
        覆盖整个间隔：每个日历日 d 覆盖 (d-1, d]，用当日费率计提。返回
        ``[(日期, 天数, rate_8h 或 None, 来源)]``，来源：
        - ``series``：该日自己的费率；
        - ``series_interval_end``：该日费率确实缺失，回退到区间末日费率（旧口径，显式标出）；
        - ``config``：区间末日也无费率，回退到费率档位配置。
        """
        elapsed = cls._elapsed_days(current, prev_date)
        if elapsed <= 0 or prev_date is None:
            return []
        end_rate = cls._funding_rate_for(funding_series, current)
        if funding_series is None:
            return [(current.normalize(), elapsed, None, "config")]
        days = pd.date_range(prev_date.normalize() + pd.Timedelta(days=1), current.normalize(), freq="D")
        if len(days) == 0:  # 同日内两行（带时刻的行索引）
            return [(current.normalize(), elapsed, end_rate, "series" if end_rate is not None else "config")]
        # 日历日 d 覆盖 (d-1, d]；带时刻的行索引时首尾不足一日的部分并入最后一段（elapsed > n-1 恒成立）。
        weights = [1.0] * (len(days) - 1) + [elapsed - (len(days) - 1)]
        segments: list[tuple[pd.Timestamp, float, float | None, str]] = []
        for day, weight in zip(days, weights, strict=True):
            own = cls._funding_rate_for(funding_series, day)
            if own is not None:
                segments.append((day, weight, own, "series"))
            elif end_rate is not None:
                segments.append((day, weight, end_rate, "series_interval_end"))
            else:
                segments.append((day, weight, None, "config"))
        return segments

    @staticmethod
    def _advance_state(state: _RunState, day: _DayContext, nav: float) -> None:
        state.prev_marks = day.marks
        state.prev_spot = day.spot
        state.prev_date = day.date
        state.prev_nav = nav

    def _strategy_return(self, nav: float, prev_nav: float) -> float:
        equity_prev = prev_nav if abs(prev_nav) > 1e-12 else float("nan")
        if pd.isna(equity_prev):
            return 0.0
        return (nav - prev_nav) / equity_prev

    def _cumulative_return(self, nav: float) -> float:
        if self.initial_equity_btc <= 0:
            return 0.0
        return (nav - self.initial_equity_btc) / self.initial_equity_btc

    # ------------------------------------------------------------------
    # 结算
    # ------------------------------------------------------------------

    def _resolve_delivery_price(
        self,
        symbol: str,
        expiry_str: str,
        delivery_prices: dict[str, float] | pd.Series | None,
        raw_spot: pd.Series | None,
        fallback_spot: float,
    ) -> tuple[float, bool]:
        """交割价解析顺序：显式 delivery_prices → 到期日原始 spot → 显式 proxy。

        返回 (price, is_proxy)。全部不可用时抛 DeliveryPriceMissingError——
        payoff 绝不静默记 0。
        """
        expiry_day = pd.Timestamp(expiry_date(expiry_str))
        price = self._delivery_price_from_source(delivery_prices, expiry_day, symbol)
        if price is None and raw_spot is not None:
            price = self._last_value_on_day(raw_spot, expiry_day)
        if price is not None:
            return price, False
        return self._proxy_delivery_price_or_raise(symbol, expiry_str, fallback_spot)

    def _delivery_price_from_source(
        self,
        delivery_prices: dict[str, float] | pd.Series | None,
        expiry_day: pd.Timestamp,
        symbol: str,
    ) -> float | None:
        if delivery_prices is None:
            return None
        if isinstance(delivery_prices, pd.Series):
            return self._last_value_on_day(delivery_prices, expiry_day)
        value = delivery_prices.get(symbol)
        return None if value is None else float(value)

    @staticmethod
    def _last_value_on_day(series: pd.Series, day: pd.Timestamp) -> float | None:
        idx = pd.DatetimeIndex(series.index).normalize()
        hit = series[idx == day]
        if len(hit) and pd.notna(hit.iloc[-1]):
            return float(hit.iloc[-1])
        return None

    def _proxy_delivery_price_or_raise(
        self,
        symbol: str,
        expiry_str: str,
        fallback_spot: float,
    ) -> tuple[float, bool]:
        if self.allow_delivery_price_proxy and fallback_spot > 0:
            return float(fallback_spot), True
        raise DeliveryPriceMissingError(
            f"缺少 {symbol}（到期 {expiry_str}）的交割价 delivery_price："
            "请提供 delivery_prices、补齐到期日 spot，或显式开启 "
            "backtest.allow_delivery_price_proxy 使用带标记的 proxy"
        )

    def _settle_expired_options(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        decision_ts: pd.Timestamp,
        delivery_prices: dict[str, float] | pd.Series | None,
        raw_spot: pd.Series | None,
        curr_spot: float,
        settled_ids: set[str],
    ) -> None:
        """扫描所有仍持有但已过交割时刻的期权，入账 settlement ledger event。

        到期是显式账本事件，不能靠「目标仓位不再出现该 symbol」隐式处理；
        ``settled_ids`` 保证同一 ``settlement_event_id`` 只结算一次（审计 R2）。
        """
        for symbol, qty in list(book.to_dict().items()):
            if symbol == self.perp_col or qty == 0:
                continue
            parsed = parse_option_symbol(symbol)
            if parsed is None:
                continue
            event_id = f"{symbol}|{parsed.expiry_str}"
            if event_id in settled_ids:
                continue
            if not is_settled(parsed.expiry_str, decision_ts):
                continue
            price, is_proxy = self._resolve_delivery_price(
                symbol, parsed.expiry_str, delivery_prices, raw_spot, curr_spot,
            )
            payoff = option_payoff_btc(price, parsed.strike, parsed.option_type)
            # 优先用创建-到期期间差判 daily（creation_date 来自 Deribit instrument
            # metadata，经 snapshots 透传）；缺失时回落周五启发式（P2 修复接线）。
            creation = getattr(self, "_creation_dates", {}).get(symbol)
            is_daily = is_daily_option_expiry_by_creation(parsed.expiry_str, creation)
            delivery_fee = self.fees.option_delivery_fee_btc(
                amount=qty,
                option_price_btc=payoff,
                is_daily=is_daily,
                as_of=date,
            )
            cashflow = qty * payoff - delivery_fee  # long 收、short 付；交割费恒为成本
            position_after = book.apply_delta(symbol, -qty)
            settled_ids.add(event_id)
            ledger.record(LedgerEvent(
                date=date,
                event_type=EventType.OPTION_SETTLEMENT,
                instrument=symbol,
                quantity=-qty,
                price_btc=payoff,
                cashflow_btc=cashflow,
                pnl_btc=cashflow,
                position_after=position_after,
                reason=f"到期交割 {symbol}",
                metadata={
                    "strike": parsed.strike,
                    "option_type": parsed.option_type,
                    "expiration_timestamp": expiry_timestamp_utc(parsed.expiry_str).isoformat(),
                    "delivery_price": price,
                    "delivery_price_proxy": is_proxy,
                    "delivery_fee_btc": delivery_fee,
                    "is_daily_expiry": is_daily,
                    "settlement_event_id": event_id,
                },
            ))

    # ------------------------------------------------------------------
    # MTM / funding
    # ------------------------------------------------------------------

    def _record_option_mtm(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        prev_marks: pd.Series | None,
        curr_marks: pd.Series,
    ) -> float:
        if prev_marks is None:
            return 0.0

        total = 0.0
        for symbol, prev_mark in prev_marks.items():
            quantity = book.get(symbol)
            if quantity == 0:
                continue
            pnl = quantity * (float(curr_marks.get(symbol, 0.0)) - float(prev_mark))
            if abs(pnl) < 1e-12:
                continue
            total += pnl
            ledger.record(LedgerEvent(
                date=date,
                event_type=EventType.OPTION_MTM,
                instrument=symbol,
                quantity=quantity,
                price_btc=float(curr_marks.get(symbol, 0.0)),
                pnl_btc=pnl,
                position_after=quantity,
                reason="daily_option_mtm",
            ))
        return total

    def _record_perp_funding(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        curr_spot: float,
        *,
        elapsed_days: float = 1.0,
        rate_8h: float | None = None,
        segments: list[tuple[pd.Timestamp, float, float | None, str]] | None = None,
    ) -> float:
        """按 segments 逐日计提（审计 B-18）；未给 segments 时整段按 rate_8h 一次计提（旧接口）。

        名义按当日 spot 计（缺口日没有价格，沿用区间末日名义）。
        """
        contracts = book.get(self.perp_col)
        if contracts == 0 or curr_spot <= 0 or elapsed_days <= 0:
            return 0.0
        if segments is None:
            segments = [(pd.Timestamp(date), elapsed_days, rate_8h, "series" if rate_8h is not None else "config")]
        if not segments:
            return 0.0
        signed_notional_btc = btc_exposure_from_contracts(contracts, curr_spot, self.spec)
        funding = 0.0
        effective: list[tuple[str, float, float, str]] = []
        for day, days, seg_rate, source in segments:
            as_of = str(pd.Timestamp(day).date())
            funding += self.fees.perp_funding_btc(
                signed_notional_btc, elapsed_days=days, as_of=as_of, rate_8h=seg_rate,
            )
            rate = self.fees.tier_for(as_of).perp_funding_rate_8h if seg_rate is None else float(seg_rate)
            effective.append((as_of, float(days), rate, source))
        if abs(funding) < 1e-12:
            return 0.0
        total_days = sum(item[1] for item in effective)
        effective_rate = sum(item[1] * item[2] for item in effective) / total_days
        sources = {item[3] for item in effective}
        overall_source = sources.pop() if len(sources) == 1 else "mixed"
        extra_metadata: dict[str, Any] = {}
        if len(effective) > 1:
            extra_metadata["funding_daily"] = [list(item) for item in effective]
        fallback_days = [item[0] for item in effective if item[3] != "series"]
        if fallback_days and overall_source != "config":
            extra_metadata["funding_fallback_days"] = fallback_days
        ledger.record(LedgerEvent(
            date=date,
            event_type=EventType.PERP_FUNDING,
            instrument=self.spec.symbol,
            quantity=contracts,
            cashflow_btc=funding,
            pnl_btc=funding,
            position_after=contracts,
            reason="continuous_perp_funding",
            metadata={
                "spot": curr_spot,
                "funding_rate_8h": effective_rate,
                "elapsed_days": total_days,
                "funding_rate_source": overall_source,
                **extra_metadata,
            },
        ))
        return funding

    def _record_perp_mtm(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        prev_spot: float | None,
        curr_spot: float,
    ) -> float:
        contracts = book.get(self.perp_col)
        if contracts == 0 or prev_spot is None or prev_spot <= 0 or curr_spot <= 0:
            return 0.0

        pnl = perp_pnl_btc(contracts, prev_spot, curr_spot, self.spec)
        if abs(pnl) < 1e-12:
            return 0.0
        ledger.record(LedgerEvent(
            date=date,
            event_type=EventType.PERP_MTM,
            instrument=self.spec.symbol,
            quantity=contracts,
            cashflow_btc=pnl,
            pnl_btc=pnl,
            position_after=contracts,
            reason="daily_inverse_perp_mtm",
            metadata={"prev_spot": prev_spot, "curr_spot": curr_spot},
        ))
        return pnl

    # ------------------------------------------------------------------
    # 调仓
    # ------------------------------------------------------------------

    def _rebalance_options(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        target: pd.Series,
        marks: pd.Series,
        opt_cols: list[str],
        *,
        decision_ts: pd.Timestamp,
        settled_ids: set[str],
    ) -> None:
        for symbol in opt_cols:
            desired = float(target.get(symbol, 0.0))
            # 已到期或已结算的合约禁止 reopen（审计 R2）：只允许归零/保持零
            if self._option_past_settlement(symbol, decision_ts, settled_ids):
                desired = 0.0
            current = book.get(symbol)
            delta = desired - current
            if abs(delta) < 1e-12:
                continue
            mark_price = float(marks.get(symbol, 0.0))
            trade_price = self._trade_price(mark_price, delta)
            # 到期日平仓 = Deribit 现金结算，走 settlement 路径；此处仅非到期开/平收交易费。
            expiry_settle = abs(desired) < 1e-12 and self._is_expiry(symbol, date)
            fee = (
                0.0 if expiry_settle
                else self.fees.option_trade_fee_btc(trade_price, delta, date)
            )
            cashflow = -delta * trade_price - fee
            position_after = book.apply_delta(symbol, delta)
            ledger.record(LedgerEvent(
                date=date,
                event_type=EventType.OPTION_TRADE,
                instrument=symbol,
                quantity=delta,
                price_btc=trade_price,
                cashflow_btc=cashflow,
                position_after=position_after,
                reason="rebalance_option_target",
                metadata={
                    "mark_price_btc": mark_price,
                    "fee_btc": fee,
                    "slippage_pct": self.option_slippage_pct,
                },
            ))

    def _option_past_settlement(
        self,
        symbol: str,
        decision_ts: pd.Timestamp,
        settled_ids: set[str],
    ) -> bool:
        parsed = parse_option_symbol(symbol)
        if parsed is None:
            return False
        event_id = f"{symbol}|{parsed.expiry_str}"
        if event_id in settled_ids:
            return True
        return is_settled(parsed.expiry_str, decision_ts)

    def _rebalance_perp(
        self,
        ledger: Ledger,
        book: PositionBook,
        date: str,
        target: pd.Series,
        spot: float,
    ) -> None:
        desired = float(target.get(self.perp_col, 0.0))
        current = book.get(self.perp_col)
        delta = desired - current
        if abs(delta) < 1e-12:
            return
        notional = abs(btc_exposure_from_contracts(delta, spot, self.spec)) if spot > 0 else 0.0
        fee = self.fees.perp_trade_fee_btc(notional, date)
        position_after = book.apply_delta(self.perp_col, delta)
        if abs(fee) > 1e-12:
            ledger.record(LedgerEvent(
                date=date,
                event_type=EventType.PERP_REBALANCE,
                instrument=self.spec.symbol,
                quantity=0.0,
                cashflow_btc=-fee,
                pnl_btc=-fee,
                position_after=position_after,
                reason="perp_trade_fee",
                metadata={"fee_btc": fee, "notional_btc": notional, "spot": spot},
            ))
        ledger.record(LedgerEvent(
            date=date,
            event_type=EventType.PERP_REBALANCE,
            instrument=self.spec.symbol,
            quantity=delta,
            position_after=position_after,
            reason="rebalance_perp_target",
            metadata={"fee_btc": fee, "spot": spot},
        ))

    # ------------------------------------------------------------------
    # 计价
    # ------------------------------------------------------------------

    def _nav(self, ledger: Ledger, book: PositionBook, marks: pd.Series) -> float:
        return float(ledger.cash_btc or 0.0) + book.option_value_btc(marks.to_dict(), exclude={self.perp_col})

    def _trade_price(self, mark_price: float, delta: float) -> float:
        """买入 mark + 冲击、卖出 mark − 冲击；冲击 = max(百分比 × mark, N × tick)。"""
        if mark_price <= 0:
            return mark_price
        impact = max(
            self.option_slippage_pct * mark_price,
            self.option_slippage_ticks * option_tick_btc(mark_price),
        )
        if impact <= 0:
            return mark_price
        return mark_price + impact if delta > 0 else max(mark_price - impact, 0.0)

    def _is_expiry(self, symbol: str, date: str) -> bool:
        """date (YYYY-MM-DD) 是否为该期权合约的到期日（到期现金结算无手续费）。"""
        parsed = parse_option_symbol(symbol)
        return parsed is not None and parsed.expiry_str == date.replace("-", "")

    def _gross_exposure(
        self,
        book: PositionBook,
        prev_marks: pd.Series | None,
        prev_spot: float | None,
    ) -> float:
        gross = 0.0
        if prev_marks is not None:
            gross += book.gross_option_value_btc(prev_marks.to_dict(), exclude={self.perp_col})
        contracts = abs(book.get(self.perp_col))
        if contracts and prev_spot and prev_spot > 0:
            gross += btc_exposure_from_contracts(contracts, prev_spot, self.spec)
        return gross


class NavTracker:
    """与策略模拟逐日同步推进的 NAV（硬伤审查 #9）。

    研究路径是两遍式：step3 先产出目标仓位，step4 再回放记账。旧实现 step3 定仓
    只看静态 ``account.equity_btc``——亏损路径上仍按「满血权益」开仓，而实盘每轮
    读 API 实时 equity，两者行为分叉（P1-13 留下的 ``dynamic_equity_btc`` 从未被
    写入）。本类复用 BacktestEngine 的四个阶段（结算 → MTM → 调仓 → 快照），
    每日在决策前给出 NAV、决策后按目标调仓，使 step3 的定仓权益与 step4 回放的
    NAV 是同一套记账。

    用法（每个决策日）::

        nav = tracker.mark_to_market(date, snap, spot)   # 结算 + MTM，返回决策前 NAV
        ...策略按 nav 定仓，得到 target...
        tracker.apply_target(target)                      # 调仓 + 快照

    这是定仓用的估计：交割价缺失时允许回落当日 spot（step4 默认禁止，
    synthetic 入口另行开启），不作为收益结论。
    """

    def __init__(
        self,
        cfg: dict[str, Any] | None = None,
        *,
        raw_spot: pd.Series | None = None,
        delivery_prices: dict[str, float] | pd.Series | None = None,
        funding_rates_8h: pd.Series | None = None,
        snapshots: list | None = None,
    ) -> None:
        self.engine = BacktestEngine(cfg)
        self.engine.allow_delivery_price_proxy = True
        self.engine._creation_dates = self.engine._collect_creation_dates(snapshots)
        self.ledger = Ledger(initial_equity_btc=self.engine.initial_equity_btc)
        self.book = PositionBook()
        self.settled_ids: set[str] = set()
        self.state = _RunState(prev_nav=self.engine.initial_equity_btc)
        self.raw_spot = raw_spot
        self.delivery_prices = delivery_prices
        self.funding = self.engine._normalize_funding_series(funding_rates_8h)
        self._pending: tuple[_DayContext, _MTMResult, Any] | None = None
        self.nav_history: list[tuple[pd.Timestamp, float]] = []

    @property
    def initial_equity_btc(self) -> float:
        return self.engine.initial_equity_btc

    def _held_options(self) -> list[str]:
        return [s for s, q in self.book.to_dict().items() if s != self.engine.perp_col and q != 0]

    def _day(self, date: pd.Timestamp, snap: Any, spot: float, symbols: list[str]) -> _DayContext:
        from backtest.research.backtest import snapshot_marks

        row_ts = pd.Timestamp(date)
        if row_ts.tzinfo is not None:
            row_ts = row_ts.tz_localize(None)
        decision_ts = (
            row_ts if row_ts != row_ts.normalize()
            else row_ts + pd.Timedelta(hours=self.engine.decision_hour_utc)
        )
        values = snapshot_marks(snap, symbols, date=row_ts.normalize(), spot=spot) if symbols else []
        return _DayContext(
            date=row_ts,
            date_str=str(row_ts.date()),
            marks=pd.Series(values, index=symbols, dtype=float),
            spot=float(spot),
            decision_ts=decision_ts,
        )

    def mark_to_market(self, date: pd.Timestamp, snap: Any, spot: float) -> float:
        """结算已到期期权 + 记 MTM/funding，返回决策前 NAV。"""
        if self._pending is not None:
            raise RuntimeError("NavTracker: 上一日 mark_to_market 之后未调用 apply_target")
        held = sorted(set(self._held_options()) | set(self.state.prev_marks.index if self.state.prev_marks is not None else []))
        day = self._day(date, snap, spot, held)
        self.engine._settle_expired(
            self.ledger, self.book, day, self.delivery_prices, self.raw_spot, self.settled_ids,
        )
        mtm = self.engine._record_mtm(self.ledger, self.book, day, self.state, self.funding)
        self._pending = (day, mtm, snap)
        return self.engine._nav(self.ledger, self.book, day.marks)

    def apply_target(self, target: dict[str, float]) -> float:
        """按当日目标调仓并快照，返回调仓后 NAV。"""
        if self._pending is None:
            raise RuntimeError("NavTracker: apply_target 前必须先 mark_to_market")
        day, mtm, snap = self._pending
        self._pending = None
        opt_cols = sorted(
            set(self._held_options()) | {s for s in target if s != self.engine.perp_col}
        )
        missing = [s for s in opt_cols if s not in day.marks.index]
        if missing:
            extra = self._day(day.date, snap, day.spot, missing).marks
            day = _DayContext(
                date=day.date, date_str=day.date_str,
                marks=pd.concat([day.marks, extra]),
                spot=day.spot, decision_ts=day.decision_ts,
            )
        target_series = pd.Series(target, dtype=float)
        nav_before = self.engine._rebalance(
            self.ledger, self.book, day, target_series, opt_cols, self.settled_ids,
        )
        rows: list[dict[str, float]] = []
        nav = self.engine._snapshot(
            self.ledger, self.book, day, mtm, self.state, rows, nav_before_rebalance=nav_before,
        )
        self.nav_history.append((day.date, nav))
        return nav
