"""
Step 1 — 数据准备

加密货币期权版：
  - synthetic：合成标的价 + 期权链 IV/Greeks（离线研究）
  - deribit：REST 拉取 book_summary_by_currency 全链快照
"""

from __future__ import annotations

import logging
import os
import pickle
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from common import CACHE_PATH, UNDERLYING_PATH, ensure_output_dirs, load_config, log_setup
from deribit.option_chain import fetch_deribit_option_chain
from deribit.rest import DeribitRest
from models.option_math import black_scholes_delta, black_scholes_price_btc
from models.symbols import OptionChainSnapshot, OptionQuote

logger = logging.getLogger(__name__)


def generate_synthetic_option_chain(
    underlying: str = "BTC",
    spot: float | None = None,
    trading_days: int = 60,
    seed: int = 42,
) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    """生成合成标的日线 + 每日期权链快照。"""
    rng = np.random.default_rng(seed)
    # BTC/Deribit 7×24 交易：用自然日而非 business days，否则周末到期无法建模。
    dates = pd.date_range(end=pd.Timestamp.today().normalize(), periods=trading_days)

    if spot is None:
        spot = 95000.0 if underlying == "BTC" else 3500.0

    daily_ret = rng.normal(0.0002, 0.025, len(dates))
    spot_series = spot * np.cumprod(1 + daily_ret)
    underlying_close = pd.Series(spot_series, index=dates, name=underlying)

    snapshots: list[OptionChainSnapshot] = []
    expiries = [1, 2, 3, 7, 10, 14, 21, 30, 45, 60, 90]

    for i, date in enumerate(dates):
        s = float(spot_series[i])
        # 波动时 IV 抬升，便于合成数据触发日权路径
        base_iv = 0.45 + 0.15 * np.sin(i / 8) + rng.normal(0, 0.03)
        if i > 0 and abs(daily_ret[i - 1]) > 0.025:
            base_iv += 0.15
        base_iv = max(base_iv, 0.15)

        quotes: list[OptionQuote] = []
        for dte in expiries:
            exp_date = (date + timedelta(days=dte)).strftime("%Y%m%d")
            strikes = _strike_grid(s, rng)
            for strike in strikes:
                for opt_type in ("C", "P"):
                    moneyness = np.log(s / strike)
                    iv = base_iv + 0.05 * abs(moneyness) + (0.03 if opt_type == "P" else 0)
                    mark = max(black_scholes_price_btc(s, strike, dte / 365, iv, opt_type), 0.0001)
                    spread = max(mark * 0.02, 0.0001)
                    delta = black_scholes_delta(s, strike, max(dte / 365, 1 / 365), iv, opt_type)

                    sym = f"{underlying}-{exp_date[2:]}-{int(strike)}-{opt_type}"
                    quotes.append(OptionQuote(
                        raw_symbol=sym,
                        underlying=underlying,
                        expiry_str=exp_date,
                        strike=strike,
                        option_type=opt_type,
                        bid_price=max(mark - spread / 2, 0.0001),
                        ask_price=mark + spread / 2,
                        mark_price=mark,
                        mark_iv=iv,
                        delta=delta,
                        index_price=s,
                        volume=rng.integers(10, 500),
                        open_interest=rng.integers(50, 2000),
                        timestamp=datetime.combine(date.date(), datetime.min.time(), tzinfo=UTC),
                    ))

        snapshots.append(OptionChainSnapshot(
            exchange="Synthetic",
            underlying=underlying,
            timestamp=datetime.combine(date.date(), datetime.min.time(), tzinfo=UTC),
            quotes=quotes,
        ))

    return underlying_close.to_frame(), snapshots


def _strike_grid(spot: float, rng: np.random.Generator) -> list[float]:
    step = 2500 if spot > 20000 else 100
    center = round(spot / step) * step
    return [center + step * k for k in range(-4, 5)]


def fetch_deribit_chain(cfg: dict) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    dcfg = cfg["deribit"]
    rest = DeribitRest(
        host=dcfg["host"],
        testnet=dcfg.get("testnet", False),
        api_key=dcfg.get("api_key", ""),
        api_secret=dcfg.get("api_secret", ""),
    )
    currency = cfg["data"].get("deribit_currency", dcfg.get("currency", "BTC"))
    snap = fetch_deribit_option_chain(rest, currency=currency)

    index_map = {"BTC": "btc_usd", "ETH": "eth_usd", "BTC_USDC": "btc_usdc"}
    index_name = index_map.get(currency, currency.lower())
    try:
        spot = rest.public_get("public/get_index_price", {"index_name": index_name})
        price = float(spot["index_price"])
    except (RuntimeError, KeyError, TypeError, ValueError):
        price = float(snap.quotes[0].index_price or 0.0) if snap.quotes else 0.0
    if price <= 0:
        raise RuntimeError(f"无法取得 {currency} 有效指数价格")

    today = pd.Timestamp(snap.timestamp).tz_localize(None).normalize()
    underlying_close = pd.DataFrame({currency: [price]}, index=[today])
    return underlying_close, [snap]


def save_cache(
    underlying_close: pd.DataFrame,
    snapshots: list[OptionChainSnapshot],
    path=CACHE_PATH,
    *,
    funding_8h: pd.Series | None = None,
    delivery_prices: pd.Series | None = None,
    data_source: str | None = None,
) -> Path:
    ensure_output_dirs()
    cache: dict = {"underlying_close": underlying_close, "snapshots": snapshots}
    if funding_8h is not None and len(funding_8h) > 0:
        cache["funding_8h"] = funding_8h
    if delivery_prices is not None and len(delivery_prices) > 0:
        cache["delivery_prices"] = delivery_prices
    if data_source:
        cache["data_source"] = data_source
    # 原子写：tmp + replace，避免 --plan/--status 并发读到半截文件（P2-26）
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "wb") as fh:
        pickle.dump(cache, fh)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)
    underlying_close.to_csv(UNDERLYING_PATH)
    return path


def load_cache(path=CACHE_PATH) -> dict:
    with open(path, "rb") as fh:
        return pickle.load(fh)


def _append_history_if_compatible(
    underlying_close: pd.DataFrame,
    snapshots: list[OptionChainSnapshot],
    cfg: dict,
) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    if not cfg["data"].get("append_history", True) or not CACHE_PATH.exists():
        return underlying_close, snapshots
    try:
        old = load_cache(CACHE_PATH)
    except Exception:
        return underlying_close, snapshots

    old_close = old.get("underlying_close")
    old_snapshots = old.get("snapshots", [])
    if not isinstance(old_close, pd.DataFrame) or not old_snapshots:
        return underlying_close, snapshots
    if old_close.columns.tolist() != underlying_close.columns.tolist():
        return underlying_close, snapshots
    if old_snapshots[0].exchange != snapshots[0].exchange or old_snapshots[0].underlying != snapshots[0].underlying:
        return underlying_close, snapshots

    max_days = int(cfg["data"].get("max_history_days", 252))
    combined_close = (
        pd.concat([old_close, underlying_close])
        .sort_index()
        .loc[lambda x: ~x.index.duplicated(keep="last")]
        .tail(max_days)
    )

    by_date = {
        pd.Timestamp(s.timestamp).tz_localize(None).normalize(): s
        for s in old_snapshots + snapshots
    }
    keep_dates = set(combined_close.index)
    combined_snapshots = [
        by_date[d] for d in sorted(by_date)
        if d in keep_dates
    ]
    return combined_close, combined_snapshots


def _load_historical_bundle(cfg: dict):
    from data.historical import load_bundle

    path = cfg["data"].get("historical_path")
    if not path:
        raise ValueError("data.source=historical 时必须设置 data.historical_path")
    bundle = load_bundle(path)
    return (
        bundle.underlying_close,
        bundle.snapshots,
        bundle.funding_8h,
        bundle.delivery_prices,
        bundle.source,
    )


def run_step1(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    source = cfg["data"]["source"]
    underlying = cfg["universe"][0]
    funding_8h = pd.Series(dtype=float)
    delivery_prices = pd.Series(dtype=float)

    if source == "historical":
        underlying_close, snapshots, funding_8h, delivery_prices, src_label = _load_historical_bundle(cfg)
        logger.info(
            "历史数据包: %s 日 × %s 合约 (funding=%s, delivery=%s)",
            len(snapshots),
            len(snapshots[0].quotes) if snapshots else 0,
            "yes" if len(funding_8h) else "no",
            "yes" if len(delivery_prices) else "no",
        )
        data_source = src_label or "historical"
    elif source == "deribit":
        underlying_close, snapshots = fetch_deribit_chain(cfg)
        underlying_close, snapshots = _append_history_if_compatible(underlying_close, snapshots, cfg)
        if cfg["data"].get("fetch_funding_history", False):
            from data.deribit_history import fetch_funding_rate_history
            from models.perp import get_perp_symbol

            dcfg = cfg["deribit"]
            rest = DeribitRest(
                host=dcfg["host"],
                testnet=dcfg.get("testnet", False),
                api_key=dcfg.get("api_key", ""),
                api_secret=dcfg.get("api_secret", ""),
            )
            funding_8h = fetch_funding_rate_history(
                rest,
                instrument=get_perp_symbol(cfg),
                start=underlying_close.index.min(),
                end=underlying_close.index.max(),
            )
            logger.info("Deribit funding history: %s 日", len(funding_8h))
        logger.info(f"Deribit 期权链: {len(snapshots[0].quotes)} 合约")
        data_source = "deribit"
    else:
        underlying_close, snapshots = generate_synthetic_option_chain(
            underlying=underlying,
            trading_days=cfg["data"]["trading_days"],
        )
        delivery_prices = underlying_close.iloc[:, 0].copy()
        delivery_prices.name = "price"
        logger.info(f"合成数据: {len(snapshots)} 日 × {len(snapshots[0].quotes)} 合约")
        data_source = "synthetic"

    save_cache(
        underlying_close,
        snapshots,
        funding_8h=funding_8h,
        delivery_prices=delivery_prices,
        data_source=data_source,
    )
    logger.info(f"标的范围: {underlying_close.index[0].date()} ~ {underlying_close.index[-1].date()}")
    logger.info(f"已保存: {CACHE_PATH}")
    return {
        "underlying_close": underlying_close,
        "snapshots": snapshots,
        "funding_8h": funding_8h,
        "delivery_prices": delivery_prices,
        "data_source": data_source,
    }


if __name__ == "__main__":
    log_setup()
    run_step1()
