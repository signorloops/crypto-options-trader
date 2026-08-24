"""Event-driven portfolio backtest engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from accounting.ledger import EventType, Ledger, LedgerEvent
from accounting.portfolio import PositionBook
from models.fees import FeeSchedule, is_daily_option_expiry_by_creation
from models.instruments import PERP_COL
from models.option_math import (
    expiry_date,
    expiry_timestamp_utc,
    option_payoff_btc,
    parse_option_symbol,
    settlement_due,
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
        # 保留旧字段供测试/诊断读取；实际计费走 self.fees
        self.option_fee_btc_per_contract = float(backtest_cfg.get("option_fee_btc_per_contract", 0.0))
        self.option_slippage_pct = float(backtest_cfg.get("option_slippage_pct", 0.0))
        self.perp_funding_rate_daily = float(backtest_cfg.get("perp_funding_rate_daily", 0.0))
        # 回测行的决策时刻：与 step3 一致取 Deribit 08:00 UTC 交割之后（默认 09:00）。
        self.decision_hour_utc = int(backtest_cfg.get("decision_hour_utc", 9))
        # 交割价缺失时是否允许用结算行 spot 作显式 proxy（默认禁止：payoff 不得静默记 0）。
        self.allow_delivery_price_proxy = bool(backtest_cfg.get("allow_delivery_price_proxy", False))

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
        self._creation_dates = {}
        for snap in snapshots or []:
            for q in getattr(snap, "quotes", []):
                cd = getattr(q, "creation_date", None)
                if cd:
                    self._creation_dates[q.raw_symbol] = cd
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
        funding_series: pd.Series | None = None
        if funding_rates_8h is not None and len(funding_rates_8h) > 0:
            funding_series = funding_rates_8h.copy()
            funding_series.index = pd.DatetimeIndex(funding_series.index).tz_localize(None).normalize()
            funding_series = funding_series[~funding_series.index.duplicated(keep="last")].sort_index()

        ledger = Ledger(initial_equity_btc=self.initial_equity_btc)
        book = PositionBook()
        # 已结算 event id（symbol|expiry）：防止 target 跨到期日仍非零时
        # 结算→重开→再结算累积 phantom payoff（审计 R2）
        settled_ids: set[str] = set()
        rows: list[dict[str, float]] = []
        prev_marks: pd.Series | None = None
        prev_spot: float | None = None
        prev_date: pd.Timestamp | None = None
        prev_nav = self.initial_equity_btc

        for date, target in positions.iterrows():
            date_str = str(pd.Timestamp(date).date())
            curr_marks = marks.loc[date] if opt_cols else pd.Series(dtype=float)
            curr_spot = float(spot.loc[date]) if pd.notna(spot.loc[date]) else 0.0

            # 独立 settlement 扫描先行：任何仍持有但已过交割时刻的期权先入账
            # settlement ledger（settled_ids 幂等），再做 MTM/调仓。
            row_ts = pd.Timestamp(date)
            decision_ts = (
                row_ts if row_ts != row_ts.normalize()
                else row_ts + pd.Timedelta(hours=self.decision_hour_utc)
            )
            self._settle_expired_options(
                ledger,
                book,
                date_str,
                decision_ts,
                delivery_prices,
                raw_spot,
                curr_spot,
                settled_ids,
            )

            opt_pnl = self._record_option_mtm(ledger, book, date_str, prev_marks, curr_marks)
            perp_pnl = self._record_perp_mtm(ledger, book, date_str, prev_spot, curr_spot)
            current_date = pd.Timestamp(date)
            elapsed_days = (
                max((current_date - prev_date).total_seconds() / 86400.0, 0.0)
                if prev_date is not None else 0.0
            )
            rate_8h = None
            if funding_series is not None:
                day = current_date.normalize()
                if day in funding_series.index and pd.notna(funding_series.loc[day]):
                    rate_8h = float(funding_series.loc[day])
            perp_funding = self._record_perp_funding(
                ledger,
                book,
                date_str,
                curr_spot,
                elapsed_days=elapsed_days,
                rate_8h=rate_8h,
            )

            nav_before_rebalance = self._nav(ledger, book, curr_marks)
            self._rebalance_options(
                ledger,
                book,
                date_str,
                target,
                curr_marks,
                opt_cols,
                decision_ts=decision_ts,
                settled_ids=settled_ids,
            )
            self._rebalance_perp(ledger, book, date_str, target, curr_spot)
            gross = self._gross_exposure(book, curr_marks, curr_spot)
            nav = self._nav(ledger, book, curr_marks)

            daily_pnl = nav - prev_nav
            equity_prev = prev_nav if abs(prev_nav) > 1e-12 else float("nan")
            strategy_return = 0.0 if pd.isna(equity_prev) else daily_pnl / equity_prev
            cumulative_pnl = nav - self.initial_equity_btc
            cumulative_return = (
                cumulative_pnl / self.initial_equity_btc
                if self.initial_equity_btc > 0 else 0.0
            )

            rows.append({
                "opt_pnl": opt_pnl,
                "perp_pnl_btc": perp_pnl,
                "perp_funding_btc": perp_funding,
                "daily_pnl": daily_pnl,
                "gross_exposure_btc": gross,
                "strategy_return": strategy_return,
                "cumulative_pnl": cumulative_pnl,
                "equity_btc": nav,
                "cumulative_return": cumulative_return,
            })
            ledger.snapshot(
                date_str,
                nav_btc=nav,
                metadata={
                    "cash_btc": ledger.cash_btc,
                    "option_value_btc": book.option_value_btc(curr_marks.to_dict(), exclude={self.perp_col}),
                    "nav_before_rebalance": nav_before_rebalance,
                },
            )

            prev_marks = curr_marks
            prev_spot = curr_spot
            prev_date = current_date
            prev_nav = nav

        pnl = pd.DataFrame(rows, index=positions.index)
        return BacktestResult(pnl=pnl, ledger=ledger, positions=positions)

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
        if delivery_prices is not None:
            if isinstance(delivery_prices, pd.Series):
                idx = pd.DatetimeIndex(delivery_prices.index).normalize()
                hit = delivery_prices[idx == expiry_day]
                if len(hit) and pd.notna(hit.iloc[-1]):
                    return float(hit.iloc[-1]), False
            else:
                value = delivery_prices.get(symbol)
                if value is not None:
                    return float(value), False
        if raw_spot is not None and len(raw_spot):
            idx = pd.DatetimeIndex(raw_spot.index).normalize()
            hit = raw_spot[idx == expiry_day]
            if len(hit) and pd.notna(hit.iloc[-1]):
                return float(hit.iloc[-1]), False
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
            expiration = expiry_timestamp_utc(parsed.expiry_str)
            if not settlement_due(expiration, decision_ts):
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
                    "expiration_timestamp": expiration.isoformat(),
                    "delivery_price": price,
                    "delivery_price_proxy": is_proxy,
                    "delivery_fee_btc": delivery_fee,
                    "is_daily_expiry": is_daily,
                    "settlement_event_id": event_id,
                },
            ))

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
    ) -> float:
        contracts = book.get(self.perp_col)
        if contracts == 0 or curr_spot <= 0 or elapsed_days <= 0:
            return 0.0
        signed_notional_btc = btc_exposure_from_contracts(contracts, curr_spot, self.spec)
        funding = self.fees.perp_funding_btc(
            signed_notional_btc,
            elapsed_days=elapsed_days,
            as_of=date,
            rate_8h=rate_8h,
        )
        if abs(funding) < 1e-12:
            return 0.0
        tier = self.fees.tier_for(date)
        effective_rate = tier.perp_funding_rate_8h if rate_8h is None else float(rate_8h)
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
                "elapsed_days": elapsed_days,
                "funding_rate_source": "series" if rate_8h is not None else "config",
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
        return settlement_due(expiry_timestamp_utc(parsed.expiry_str), decision_ts)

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

    def _nav(self, ledger: Ledger, book: PositionBook, marks: pd.Series) -> float:
        return float(ledger.cash_btc or 0.0) + book.option_value_btc(marks.to_dict(), exclude={self.perp_col})

    def _trade_price(self, mark_price: float, delta: float) -> float:
        if mark_price <= 0 or self.option_slippage_pct <= 0:
            return mark_price
        multiplier = 1.0 + self.option_slippage_pct if delta > 0 else 1.0 - self.option_slippage_pct
        return max(mark_price * multiplier, 0.0)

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
