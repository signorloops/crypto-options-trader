"""Event-driven portfolio backtest engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from accounting.ledger import EventType, Ledger, LedgerEvent
from accounting.portfolio import PositionBook
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol
from models.perp import InversePerpSpec, btc_exposure_from_contracts, get_perp_spec, get_perp_symbol, perp_pnl_btc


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
        self.option_fee_btc_per_contract = float(backtest_cfg.get("option_fee_btc_per_contract", 0.0))
        self.option_slippage_pct = float(backtest_cfg.get("option_slippage_pct", 0.0))
        self.perp_funding_rate_daily = float(backtest_cfg.get("perp_funding_rate_daily", 0.0))

    def run(
        self,
        target_positions: pd.DataFrame,
        option_marks: pd.DataFrame,
        spot: pd.Series,
    ) -> BacktestResult:
        positions = target_positions.copy().sort_index().fillna(0.0)
        spot = spot.reindex(positions.index).ffill()
        opt_cols = [c for c in positions.columns if c != self.perp_col]
        marks = (
            option_marks.reindex(columns=opt_cols, fill_value=0.0)
            .reindex(positions.index)
            .ffill()
            .fillna(0.0)
        )

        ledger = Ledger(initial_equity_btc=self.initial_equity_btc)
        book = PositionBook()
        rows: list[dict[str, float]] = []
        prev_marks: pd.Series | None = None
        prev_spot: float | None = None
        prev_date: pd.Timestamp | None = None
        prev_nav = self.initial_equity_btc

        for date, target in positions.iterrows():
            date_str = str(pd.Timestamp(date).date())
            curr_marks = marks.loc[date] if opt_cols else pd.Series(dtype=float)
            curr_spot = float(spot.loc[date]) if pd.notna(spot.loc[date]) else 0.0

            gross = self._gross_exposure(book, prev_marks, prev_spot)
            opt_pnl = self._record_option_mtm(ledger, book, date_str, prev_marks, curr_marks)
            perp_pnl = self._record_perp_mtm(ledger, book, date_str, prev_spot, curr_spot)
            current_date = pd.Timestamp(date)
            elapsed_days = (
                max((current_date - prev_date).total_seconds() / 86400.0, 0.0)
                if prev_date is not None else 0.0
            )
            perp_funding = self._record_perp_funding(
                ledger,
                book,
                date_str,
                curr_spot,
                elapsed_days=elapsed_days,
            )

            nav_before_rebalance = self._nav(ledger, book, curr_marks)
            self._rebalance_options(ledger, book, date_str, target, curr_marks, opt_cols)
            self._rebalance_perp(ledger, book, date_str, target)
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
    ) -> float:
        contracts = book.get(self.perp_col)
        if (
            contracts == 0
            or curr_spot <= 0
            or self.perp_funding_rate_daily == 0
            or elapsed_days <= 0
        ):
            return 0.0
        signed_notional_btc = btc_exposure_from_contracts(contracts, curr_spot, self.spec)
        funding = -signed_notional_btc * self.perp_funding_rate_daily * elapsed_days
        if abs(funding) < 1e-12:
            return 0.0
        ledger.record(LedgerEvent(
            date=date,
            event_type=EventType.PERP_FUNDING,
            instrument=self.spec.symbol,
            quantity=contracts,
            cashflow_btc=funding,
            pnl_btc=funding,
            position_after=contracts,
            reason="daily_perp_funding",
            metadata={
                "spot": curr_spot,
                "funding_rate_daily": self.perp_funding_rate_daily,
                "elapsed_days": elapsed_days,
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
    ) -> None:
        for symbol in opt_cols:
            desired = float(target.get(symbol, 0.0))
            current = book.get(symbol)
            delta = desired - current
            if abs(delta) < 1e-12:
                continue
            mark_price = float(marks.get(symbol, 0.0))
            trade_price = self._trade_price(mark_price, delta)
            # 到期日平仓 = Deribit 现金结算，无 taker 费；只对非到期的开/平收手续费。
            expiry_settle = abs(desired) < 1e-12 and self._is_expiry(symbol, date)
            fee = 0.0 if expiry_settle else abs(delta) * self.option_fee_btc_per_contract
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

    def _rebalance_perp(self, ledger: Ledger, book: PositionBook, date: str, target: pd.Series) -> None:
        desired = float(target.get(self.perp_col, 0.0))
        current = book.get(self.perp_col)
        delta = desired - current
        if abs(delta) < 1e-12:
            return
        position_after = book.apply_delta(self.perp_col, delta)
        ledger.record(LedgerEvent(
            date=date,
            event_type=EventType.PERP_REBALANCE,
            instrument=self.spec.symbol,
            quantity=delta,
            position_after=position_after,
            reason="rebalance_perp_target",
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
