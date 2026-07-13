"""
Step 4 — 回测（期权 mark + Inverse Perp PnL）
"""

from __future__ import annotations

import pandas as pd

from backtest.engine import BacktestEngine, BacktestResult
from common import CACHE_PATH, LEDGER_PATH, PNL_PATH, WEIGHTS_PATH, ensure_output_dirs, load_config
from deribit.inverse_perp import get_perp_spec
from models.instruments import PERP_COL
from models.option_math import dte_at, parse_option_symbol, theoretical_mark_btc
from step1_data import load_cache
from step3_substrat import run_step3


def _mark(q) -> float:
    if q.mark_price is not None:
        return float(q.mark_price)
    if q.mid_price is not None:
        return float(q.mid_price)
    return 0.0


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
        price_map = {q.raw_symbol: _mark(q) for q in snap.quotes}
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


def wheel_backtest(
    positions: pd.DataFrame,
    mark_prices: pd.DataFrame,
    spot: pd.Series,
    cfg: dict | None = None,
) -> pd.DataFrame:
    return run_wheel_backtest(positions, mark_prices, spot, cfg).pnl


def run_wheel_backtest(
    positions: pd.DataFrame,
    mark_prices: pd.DataFrame,
    spot: pd.Series,
    cfg: dict | None = None,
) -> BacktestResult:
    cfg = cfg or load_config()
    return BacktestEngine(cfg).run(positions, mark_prices, spot)


def run_step4(positions: pd.DataFrame | None = None, cfg: dict | None = None) -> pd.DataFrame:
    cfg = cfg or load_config()
    cache = load_cache(CACHE_PATH)
    snapshots = cache["snapshots"]
    spot = cache["underlying_close"].iloc[:, 0]
    spec = get_perp_spec(cfg["deribit"].get("perp_symbol", "BTC-PERPETUAL"), cfg)

    if positions is None:
        positions = pd.read_csv(WEIGHTS_PATH, index_col=0, parse_dates=True) if WEIGHTS_PATH.exists() else run_step3(cfg)

    opt_syms = [c for c in positions.columns if c != PERP_COL and positions[c].abs().sum() > 0]
    mark_prices = build_mark_matrix(snapshots, opt_syms, spot) if opt_syms else pd.DataFrame(index=positions.index)

    result = run_wheel_backtest(positions, mark_prices, spot, cfg)
    pnl = result.pnl
    ensure_output_dirs()
    pnl.to_csv(PNL_PATH)
    result.events.to_csv(LEDGER_PATH, index=False)

    total_return = pnl["cumulative_return"].iloc[-1]
    total_pnl = pnl["cumulative_pnl"].iloc[-1]
    max_dd = (pnl["equity_btc"] / pnl["equity_btc"].cummax() - 1.0).min()
    sharpe = (
        pnl["strategy_return"].mean() / pnl["strategy_return"].std() * (252 ** 0.5)
        if pnl["strategy_return"].std() > 0 else 0.0
    )
    print(f"[Step4] Perp: inverse {spec.symbol} (${spec.contract_size_usd}/张, 结算 {spec.settle_ccy})")
    print(f"[Step4] 回测交易日: {len(pnl)}")
    print(f"[Step4] 期权 PnL 合计: {pnl['opt_pnl'].sum():.6f} BTC")
    print(f"[Step4] Perp PnL 合计: {pnl['perp_pnl_btc'].sum():.6f} BTC")
    if "perp_funding_btc" in pnl:
        print(f"[Step4] Perp Funding 合计: {pnl['perp_funding_btc'].sum():.6f} BTC")
    print(f"[Step4] 累计 PnL: {total_pnl:.6f} BTC")
    print(f"[Step4] 累计收益率 (NAV): {total_return:.2%}")
    print(f"[Step4] 最大回撤: {max_dd:.2%}")
    print(f"[Step4] Sharpe (近似): {sharpe:.2f}")
    print(f"[Step4] 事件账本: {LEDGER_PATH}")
    return pnl


if __name__ == "__main__":
    run_step4()
