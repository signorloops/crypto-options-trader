"""
Step 4 — 回测（期权 mark + Inverse Perp PnL）

synthetic 数据源的结果一律标为 smoke_test，不得当作收益结论。
"""

from __future__ import annotations

import logging

import pandas as pd

from backtest.engine import BacktestEngine, BacktestResult
from backtest.metrics import attach_usd_nav, build_performance_report
from common import CACHE_PATH, LEDGER_PATH, PNL_PATH, WEIGHTS_PATH, ensure_output_dirs, load_config, log_setup
from models.instruments import PERP_COL
from models.option_math import dte_at, parse_option_symbol, theoretical_mark_btc
from models.perp import get_perp_spec, get_perp_symbol
from step1_data import load_cache
from step3_substrat import run_step3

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


def run_step4(positions: pd.DataFrame | None = None, cfg: dict | None = None) -> pd.DataFrame:
    cfg = cfg or load_config()
    cache = load_cache(CACHE_PATH)
    snapshots = cache["snapshots"]
    spot = cache["underlying_close"].iloc[:, 0]
    funding = cache.get("funding_8h")
    delivery = cache.get("delivery_prices")
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    data_source = str(cache.get("data_source") or cfg.get("data", {}).get("source", "synthetic"))
    # 审计 DC2：默认关闭 proxy；synthetic smoke 入口显式开启
    if str(data_source).lower() in {"synthetic", "smoke", "smoke_test"}:
        cfg.setdefault("backtest", {})["allow_delivery_price_proxy"] = True

    if positions is None:
        positions = pd.read_csv(WEIGHTS_PATH, index_col=0, parse_dates=True) if WEIGHTS_PATH.exists() else run_step3(cfg)[0]

    opt_syms = [c for c in positions.columns if c != PERP_COL and positions[c].abs().sum() > 0]
    mark_prices = build_mark_matrix(snapshots, opt_syms, spot) if opt_syms else pd.DataFrame(index=positions.index)

    result = run_wheel_backtest(
        positions,
        mark_prices,
        spot,
        cfg,
        delivery_prices=delivery if isinstance(delivery, (pd.Series, dict)) else None,
        funding_rates_8h=funding if isinstance(funding, pd.Series) else None,
    )
    pnl = result.pnl
    if pnl.empty:
        logger.warning("step4: 空 pnl（无交易日/数据），跳过汇总")
        return pnl

    pnl = attach_usd_nav(pnl, spot)
    report = build_performance_report(
        pnl,
        spot,
        initial_equity_btc=float(cfg.get("account", {}).get("equity_btc", 1.0)),
        data_source=data_source,
    )

    ensure_output_dirs()
    pnl.to_csv(PNL_PATH)
    result.events.to_csv(LEDGER_PATH, index=False)

    mode_tag = "SMOKE TEST（synthetic，非收益结论）" if report.mode == "smoke_test" else "research"
    logger.info(f"回测模式: {mode_tag}")
    logger.info(f"Perp: inverse {spec.symbol} (${spec.contract_size_usd}/张, 结算 {spec.settle_ccy})")
    logger.info(f"回测交易日: {report.trading_days}")
    logger.info(f"期权 PnL 合计: {pnl['opt_pnl'].sum():.6f} BTC")
    logger.info(f"Perp PnL 合计: {pnl['perp_pnl_btc'].sum():.6f} BTC")
    if "perp_funding_btc" in pnl:
        logger.info(f"Perp Funding 合计: {pnl['perp_funding_btc'].sum():.6f} BTC")
    logger.info(f"累计 PnL: {pnl['cumulative_pnl'].iloc[-1]:.6f} BTC")
    logger.info(
        f"累计收益 BTC/USD: {report.total_return_btc:.2%} / {report.total_return_usd:.2%}"
    )
    logger.info(
        f"CAGR BTC/USD: {report.cagr_btc:.2%} / {report.cagr_usd:.2%}"
    )
    logger.info(
        f"最大回撤 BTC/USD: {report.max_drawdown_btc:.2%} / {report.max_drawdown_usd:.2%}"
    )
    logger.info(
        f"尾部损失(5%%) BTC/USD: {report.tail_loss_btc:.4%} / {report.tail_loss_usd:.4%}"
    )
    logger.info(f"Sharpe (BTC, 365d): {report.sharpe_btc:.2f}")
    logger.info(
        f"Buy&Hold CAGR BTC/USD: {report.buy_hold_cagr_btc:.2%} / {report.buy_hold_cagr_usd:.2%}"
    )
    logger.info(f"事件账本: {LEDGER_PATH}")
    if report.mode == "smoke_test":
        logger.warning("synthetic 回测仅为 smoke test，请勿据此宣称策略收益")
    return pnl


if __name__ == "__main__":
    log_setup()
    run_step4()
