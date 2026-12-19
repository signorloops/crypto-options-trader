"""回测执行：mark 矩阵构建 + 回测引擎调用（从 step4_backtest.py 拆出，供 walk-forward 复用）。"""

from __future__ import annotations

import logging

import pandas as pd

from backtest.engine import BacktestEngine, BacktestResult
from data.historical import snapshot_day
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


def snapshot_marks(
    snap,
    symbols: list[str],
    *,
    date: pd.Timestamp,
    spot: float | None,
) -> list[float]:
    """单个快照上 symbols 的 mark（BTC）：快照有报价取 mark，否则按邻近 IV 理论价。

    step4 的 build_mark_matrix 与 step3 的 NavTracker 共用此函数——两遍对同一
    合约同一天的估值必须一致（硬伤审查 #9 一致性测试）。
    """
    price_map = {q.raw_symbol: q.mark for q in snap.quotes}
    snap_spot = spot if spot is not None and spot > 0 else _snapshot_spot(snap)
    row: list[float] = []
    for sym in symbols:
        if sym in price_map:
            row.append(price_map[sym])
        elif snap_spot is not None and snap_spot > 0:
            iv = _infer_iv(snap, sym, snap_spot, date)
            row.append(theoretical_mark_btc(sym, snap_spot, date, iv))
        else:
            row.append(0.0)
    return row


def build_mark_matrix(
    snapshots: list,
    symbols: list[str],
    spot: pd.Series | None = None,
) -> pd.DataFrame:
    rows, dates = [], []
    for snap in snapshots:
        date = snapshot_day(snap)
        dates.append(date)
        snap_spot = (
            float(spot.loc[date])
            if spot is not None and date in spot.index and pd.notna(spot.loc[date])
            else None
        )
        rows.append(snapshot_marks(snap, symbols, date=date, spot=snap_spot))
    return pd.DataFrame(rows, index=dates, columns=symbols)


def run_wheel_backtest(
    positions: pd.DataFrame,
    mark_prices: pd.DataFrame,
    spot: pd.Series,
    cfg: dict,
    *,
    delivery_prices: dict[str, float] | pd.Series | None = None,
    funding_rates_8h: pd.Series | None = None,
    snapshots: list | None = None,
) -> BacktestResult:
    return BacktestEngine(cfg).run(
        positions,
        mark_prices,
        spot,
        delivery_prices=delivery_prices,
        funding_rates_8h=funding_rates_8h,
        snapshots=snapshots,
    )


