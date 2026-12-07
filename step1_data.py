"""
Step 1 — 数据准备

加密货币期权版：
  - synthetic：合成标的价 + 期权链 IV/Greeks（离线研究）
  - deribit：REST 拉取 book_summary_by_currency 全链快照
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import cache_path_for
from config.schema import DEFAULTS
from data.cache import load_cache, save_cache
from data.deribit_history import fetch_delivery_prices, fetch_dvol_history, index_name_for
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
    *,
    daily_vol: float = 0.03,
    tail_df: float = 3.0,
    jump_prob: float = 0.01,
    jump_mean: float = -0.10,
    jump_std: float = 0.06,
    vrp: float = 0.10,
    skew: float = 0.06,
    smile: float = 0.04,
) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    """生成合成标的日线 + 每日期权链快照（smoke test 用，非收益结论）。

    硬伤审查 #3：旧生成器是正态日收益 + 正弦 IV + ±4 档行权价——没有肥尾、没有
    跳跃（尾部对冲在合成世界里永远不赔）、IV 与实现波动无显式关系（卖方 edge
    是生成器参数的副产品）、行权价网格窄到 7 天 25Δ Put 之外基本无合约（tail 只
    能买到最远那一档）。现改为：

    - 收益：Student-t（df=tail_df，按 daily_vol 标准化）+ Poisson 跳跃
      （每日概率 jump_prob，幅度 N(jump_mean, jump_std)），漂移补偿使价格为鞅；
    - IV：ATM 短端 = 近 10 日实现波动 EWMA × (1 + vrp)，长端回归长期均值 × (1 + vrp)，
      指数衰减拼接（期限结构）；vrp 是**显式**的波动率风险溢价参数，设 0 即无 edge；
    - 微笑：iv = atm × (1 + smile·x² − skew·x)，x = ln(K/S)/(atm·√T)（Put 侧更贵）；
    - 行权价：按到期分档步长（≤3 天 1000、≤30 天 2500、更远 5000），覆盖 ±3σ√T
      （至少 ±15%、至多 −70%/+100%），与 Deribit 上市行权价的结构相近。
    """
    rng = np.random.default_rng(seed)
    # BTC/Deribit 7×24 交易：用自然日而非 business days，否则周末到期无法建模。
    dates = pd.date_range(end=pd.Timestamp.today().normalize(), periods=trading_days)

    if spot is None:
        spot = 95000.0 if underlying == "BTC" else 3500.0

    t_scale = np.sqrt((tail_df - 2.0) / tail_df) if tail_df > 2 else 1.0
    diffusive = rng.standard_t(tail_df, len(dates)) * t_scale * daily_vol
    jumps = np.where(
        rng.random(len(dates)) < jump_prob,
        rng.normal(jump_mean, jump_std, len(dates)),
        0.0,
    )
    # 漂移补偿：E[S_t] = S_0（鞅），否则单边负跳跃 + Itô 凸性会给合成世界植入
    # 系统性熊市偏差（seed 42 / 90 天曾跌 50%），让 smoke 结果偏向任何做多/做空一方。
    jump_comp = -np.log1p(jump_prob * (np.exp(jump_mean + 0.5 * jump_std**2) - 1.0))
    log_ret = diffusive - 0.5 * daily_vol**2 + jumps + jump_comp
    log_ret[0] = 0.0
    spot_series = spot * np.exp(np.cumsum(log_ret))
    underlying_close = pd.Series(spot_series, index=dates, name=underlying)

    long_run_vol = daily_vol * np.sqrt(365.0)
    ewma_var = long_run_vol**2
    snapshots: list[OptionChainSnapshot] = []
    expiries = [1, 2, 3, 7, 10, 14, 21, 30, 45, 60, 90]

    for i, date in enumerate(dates):
        s = float(spot_series[i])
        # 实现波动 EWMA（λ≈0.9，约 10 日半衰）→ 短端 ATM IV；VRP 显式乘上去
        ewma_var = 0.9 * ewma_var + 0.1 * (log_ret[i] ** 2) * 365.0
        short_atm = max(np.sqrt(ewma_var), 0.15) * (1.0 + vrp)
        long_atm = long_run_vol * (1.0 + vrp)
        ts = datetime.combine(date.date(), datetime.min.time(), tzinfo=UTC)

        quotes: list[OptionQuote] = []
        for dte in expiries:
            years = dte / 365.0
            atm = long_atm + (short_atm - long_atm) * np.exp(-years / 0.1)
            exp_date = (date + timedelta(days=dte)).strftime("%Y%m%d")
            for strike in _strike_grid(s, dte, atm):
                x = float(np.clip(np.log(strike / s) / (atm * np.sqrt(years)), -4.0, 4.0))
                iv = float(max(atm * (1.0 + smile * x * x - skew * x), 0.10))
                for opt_type in ("C", "P"):
                    mark = max(black_scholes_price_btc(s, strike, years, iv, opt_type), 0.0001)
                    spread = max(mark * 0.02, 0.0001)
                    delta = black_scholes_delta(s, strike, max(years, 1 / 365), iv, opt_type)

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
                        timestamp=ts,
                        creation_date=date.date().isoformat(),
                    ))

        snapshots.append(OptionChainSnapshot(
            exchange="Synthetic",
            underlying=underlying,
            timestamp=ts,
            quotes=quotes,
        ))

    return underlying_close.to_frame(), snapshots


def _strike_grid(spot: float, dte: int, atm_iv: float) -> list[float]:
    """按到期分档步长、覆盖 ±3σ√T 的行权价网格（下限 ±15%，上限 −70% / +100%）。"""
    short_step, mid_step, long_step = (1000.0, 2500.0, 5000.0) if spot > 20000 else (25.0, 50.0, 100.0)
    step = short_step if dte <= 3 else mid_step if dte <= 30 else long_step
    width = max(3.0 * atm_iv * np.sqrt(dte / 365.0), 0.15)
    lo = spot * max(1.0 - width, 0.30)
    hi = spot * min(1.0 + width, 2.0)
    first = np.ceil(lo / step) * step
    return [float(k) for k in np.arange(first, hi + step / 2, step) if k > 0]


def fetch_deribit_chain(cfg: dict) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    dcfg = cfg["deribit"]
    rest = DeribitRest(
        host=dcfg["host"],
        testnet=dcfg.get("testnet", False),
        api_key=dcfg.get("api_key", ""),
        api_secret=dcfg.get("api_secret", ""),
    )
    # 币种唯一事实源是 deribit.currency：拉数与实盘下单必须面向同一条合约链。
    currency = dcfg.get("currency", "BTC")
    snap = fetch_deribit_option_chain(rest, currency=currency)

    index_name = index_name_for(currency)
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


def _append_history_if_compatible(
    underlying_close: pd.DataFrame,
    snapshots: list[OptionChainSnapshot],
    cfg: dict,
) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    cache_path = cache_path_for(cfg)
    if not cfg["data"].get("append_history", True) or not cache_path.exists():
        return underlying_close, snapshots
    try:
        old = load_cache(cache_path)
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


def _backfill_deribit_history(
    cfg: dict,
    underlying_close: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.Series, pd.Series]:
    """拉交割价 + DVOL 历史并回填价格历史（硬伤审查 #6/#7）。

    交割价总是拉（至少 30 天）：实盘到期结算按各腿到期日的交易所交割价计价；
    history_backfill_days>0 时再把交割价补进 underlying_close（缺口日，已有值优先）
    并拉 DVOL 作 IV rank 历史。任一拉取失败只告警——结算价缺失由实盘执行路径
    fail-closed，DVOL 缺失则 IV rank 回落快照（历史不足时为 NaN → 不开卖）。
    """
    dcfg = cfg["deribit"]
    rest = DeribitRest(host=dcfg["host"], testnet=dcfg.get("testnet", False))
    currency = dcfg.get("currency", "BTC")
    days = int(cfg["data"].get("history_backfill_days", DEFAULTS["data"]["history_backfill_days"]))
    try:
        delivery = fetch_delivery_prices(rest, index_name=index_name_for(currency), count=max(days, 30))
    except RuntimeError as exc:
        logger.warning("Deribit 交割价拉取失败（到期结算将无交易所价）: %s", exc)
        delivery = pd.Series(dtype=float)
    iv_history = pd.Series(dtype=float)
    if days <= 0:
        return underlying_close, delivery, iv_history

    col = underlying_close.columns[0]
    today = underlying_close.index.max()
    window = delivery[(delivery.index < today) & (delivery.index >= today - pd.Timedelta(days=days))]
    if len(window):
        filled = underlying_close[col].combine_first(window).sort_index()
        max_days = int(cfg["data"].get("max_history_days", DEFAULTS["data"]["max_history_days"]))
        underlying_close = filled.tail(max(max_days, days + 1)).to_frame(col)
    try:
        iv_history = fetch_dvol_history(
            rest, currency=currency, start=today - pd.Timedelta(days=days), end=pd.Timestamp.now(tz="UTC"),
        )
    except RuntimeError as exc:
        logger.warning("Deribit DVOL 历史拉取失败（IV rank 回落快照）: %s", exc)
    logger.info("Deribit 历史回填: 交割价 %s 日，DVOL %s 日", len(delivery), len(iv_history))
    return underlying_close, delivery, iv_history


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
    iv_history = pd.Series(dtype=float)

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
        underlying_close, delivery_prices, iv_history = _backfill_deribit_history(cfg, underlying_close)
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

    cache_path = cache_path_for(cfg)
    save_cache(
        underlying_close,
        snapshots,
        cache_path,
        funding_8h=funding_8h,
        delivery_prices=delivery_prices,
        iv_history=iv_history,
        data_source=data_source,
    )
    logger.info(f"标的范围: {underlying_close.index[0].date()} ~ {underlying_close.index[-1].date()}")
    logger.info(f"已保存: {cache_path}")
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
