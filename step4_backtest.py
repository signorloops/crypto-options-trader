"""
Step 4 — 回测（期权 mark + Inverse Perp PnL）

synthetic 数据源的结果一律标为 smoke_test，不得当作收益结论。
"""

from __future__ import annotations

import logging

import pandas as pd

from backtest.metrics import attach_usd_nav, build_performance_report
from backtest.research.backtest import build_mark_matrix, run_wheel_backtest
from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import LEDGER_PATH, PNL_PATH, WEIGHTS_PATH, cache_path_for, ensure_output_dirs
from data.cache import load_cache
from models.instruments import PERP_COL
from models.perp import get_perp_spec, get_perp_symbol
from strategy.tail_engine.cli import run_step3

logger = logging.getLogger(__name__)


def run_step4(positions: pd.DataFrame | None = None, cfg: dict | None = None) -> pd.DataFrame:
    cfg = cfg or load_config()
    cache = load_cache(cache_path_for(cfg))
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
        snapshots=snapshots,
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
        f"日收益 VaR(5%) BTC/USD: {report.tail_loss_btc:.4%} / {report.tail_loss_usd:.4%}"
    )
    logger.info(
        f"日收益 ES(5%) / ES(1%) / 最差日 BTC: {report.es_5_btc:.4%} / {report.es_1_btc:.4%} / "
        f"{report.worst_day_btc:.4%}  偏度 {report.skew_btc:.2f}"
    )
    logger.info(f"Sharpe (BTC, 365d): {report.sharpe_btc:.2f}（负偏策略的 Sharpe 会高估，先看 ES/回撤）")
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
