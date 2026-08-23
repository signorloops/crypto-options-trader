"""回测执行：mark 矩阵构建 + 回测引擎调用（从 step4_backtest.py 拆出，供 walk-forward 复用）。"""

from __future__ import annotations

import logging

import pandas as pd

from backtest.engine import BacktestEngine, BacktestResult
from common import load_config
from models.option_math import dte_at, parse_option_symbol, theoretical_mark_btc

logger = logging.getLogger(__name__)


def _snapshot_spot(snap) -> float | None:
    for q in snap.quotes:
        if q.index_price is not None and q.index_price > 0:
            return float(q.index_price)
    return None


def _infer_iv(snap, symbol: str, spot: float, date: pd.Timestamp) -> float:
    parsed = parse_option_symbol(symbol)
    iv_quotes = [q for q in snap.quotes if q.mark_iv is not None and q.mark_iv > 0]
    if not iv_quotes:
        return 0.50

    if parsed:
        same_expiry = [
            q for q in iv_quotes
            if q.option_type == parsed.option_type and q.expiry_str == parsed.expiry_str
        ]
        if same_expiry:
            return float(min(same_expiry, key=lambda q: abs(q.strike - parsed.strike)).mark_iv)

        same_type = [q for q in iv_quotes if q.option_type == parsed.option_type]
        if same_type:
            target_dte = dte_at(parsed.expiry_str, date)
            return float(min(
                same_type,
                key=lambda q: (abs(dte_at(q.expiry_str, date) - target_dte), abs(q.strike - parsed.strike)),
            ).mark_iv)

    return float(min(iv_quotes, key=lambda q: abs(q.strike - spot)).mark_iv)


def build_mark_matrix(
    snapshots: list,
    symbols: list[str],
    spot: pd.Series | None = None,
) -> pd.DataFrame:
    rows, dates = [], []
    for snap in snapshots:
        date = pd.Timestamp(snap.timestamp).tz_localize(None).normalize()
        dates.append(date)
        price_map = {q.raw_symbol: q.mark for q in snap.quotes}
        snap_spot = (
            float(spot.loc[date])
            if spot is not None and date in spot.index and pd.notna(spot.loc[date])
            else _snapshot_spot(snap)
        )

        row = []
        for sym in symbols:
            if sym in price_map:
                row.append(price_map[sym])
            elif snap_spot is not None and snap_spot > 0:
                iv = _infer_iv(snap, sym, snap_spot, date)
                row.append(theoretical_mark_btc(sym, snap_spot, date, iv))
            else:
                row.append(0.0)
        rows.append(row)
    return pd.DataFrame(rows, index=dates, columns=symbols)


def run_wheel_backtest(
    positions: pd.DataFrame,
    mark_prices: pd.DataFrame,
    spot: pd.Series,
    cfg: dict | None = None,
    *,
    delivery_prices: dict[str, float] | pd.Series | None = None,
    funding_rates_8h: pd.Series | None = None,
) -> BacktestResult:
    cfg = cfg or load_config()
    return BacktestEngine(cfg).run(
        positions,
        mark_prices,
        spot,
        delivery_prices=delivery_prices,
        funding_rates_8h=funding_rates_8h,
    )


def wheel_backtest(
    positions: pd.DataFrame,
    mark_prices: pd.DataFrame,
    spot: pd.Series,
    cfg: dict | None = None,
) -> pd.DataFrame:
    return run_wheel_backtest(positions, mark_prices, spot, cfg).pnl


