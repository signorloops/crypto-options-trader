"""
Step 1 — 数据准备

加密货币期权版：
  - synthetic：合成标的价 + 期权链 IV/Greeks（离线研究）
  - deribit：REST 拉取 book_summary_by_currency 全链快照
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from config.environment import market_environment
from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import cache_path_for
from config.schema import DEFAULTS
from data.cache import load_cache, save_cache
from data.deribit_history import fetch_delivery_prices, fetch_dvol_history, index_name_for
from deribit.option_chain import fetch_deribit_option_chain
from deribit.rest import DeribitRest
from models.fees import OPTION_TICK_SMALL_BTC, option_tick_btc
from models.option_math import DERIBIT_SETTLEMENT_HOUR_UTC, black_scholes_delta, black_scholes_price_btc
from models.symbols import OptionChainSnapshot, OptionQuote

logger = logging.getLogger(__name__)


# 合成数据的日期锚点：固定终点保证同一 seed 在任意运行日结果一致（理论审查 #9：
# 旧 end=today 让星期分布随运行日漂移，3 天期权的日权/周权判定与交割费随之改变）。
SYNTHETIC_END_DATE = "2026-01-01"
# t 新息的截尾（标准化单位）：t 分布无矩母函数，E[e^{σz}] = ∞，未截尾时「鞅补偿」
# 只是二阶近似；截尾后 MGF 有限，补偿项可数值精确计算（|z|>10 的概率 ~1e-4）。
_T_CLIP = 10.0
@lru_cache(maxsize=8)
def _t_innovation_law(tail_df: float) -> tuple[float, float, np.ndarray, np.ndarray]:
    """截尾 t 新息的标准化常数与对数矩母函数表。

    返回 (mean, std, σ 网格, log E[exp(σ·z)])：路径新息 z = (clip(t·scale) − mean)/std，
    保证 E[z]=0、Var[z]=1——t(3) 截在 ±10 会丢掉约 13% 的方差，不重新标准化则实现
    方差系统性低于 GARCH 条件方差，IV 凭空多出 ~10% 的方差溢价。MGF 用固定种子的
    大样本（与路径 RNG 独立）估计，σ 之间线性插值，用于逐日鞅补偿。
    """
    rng = np.random.default_rng(20260101)
    scale = np.sqrt((tail_df - 2.0) / tail_df) if tail_df > 2 else 1.0
    raw = np.clip(rng.standard_t(tail_df, 2_000_000) * scale, -_T_CLIP, _T_CLIP)
    mean, std = float(raw.mean()), float(raw.std())
    z = (raw - mean) / std
    sigmas = np.geomspace(1e-4, 0.5, 300)
    log_mgf = np.array([np.log(np.mean(np.exp(sig * z))) for sig in sigmas])
    return mean, std, sigmas, log_mgf


def simulate_garch_returns(
    n: int,
    rng: np.random.Generator,
    *,
    daily_vol: float = 0.03,
    garch_alpha: float = 0.10,
    garch_beta: float = 0.87,
    tail_df: float = 3.0,
    jump_prob: float = 0.01,
    jump_mean: float = -0.10,
    jump_std: float = 0.06,
) -> tuple[np.ndarray, np.ndarray]:
    """GARCH(1,1) + 截尾 t + Poisson 跳跃的日对数收益（鞅补偿后）。

    返回 (log_ret[n], sigma2[n+1])：log_ret[0]=0（起点），sigma2[i] 是第 i 日收益的
    条件方差（第 i−1 日收盘后已知），sigma2[i+1] 即第 i 日收盘后对下一日的预测。
    ARCH 项用含跳跃的 rₜ²，崩盘后波动持续偏高；ω 使长期日方差恰为 daily_vol²。
    """
    if garch_alpha < 0 or garch_beta < 0 or garch_alpha + garch_beta >= 1:
        raise ValueError("GARCH 需 α, β ≥ 0 且 α + β < 1（平稳）")
    phi = garch_alpha + garch_beta
    jump_var = jump_prob * (jump_mean**2 + jump_std**2)
    long_var = daily_vol**2
    omega = long_var * (1.0 - phi) - garch_alpha * jump_var
    if omega <= 0:
        raise ValueError("跳跃方差过大：daily_vol² × (1−α−β) 须大于 α × 跳跃方差")
    t_scale = np.sqrt((tail_df - 2.0) / tail_df) if tail_df > 2 else 1.0
    z_mean, z_std, sig_grid, log_mgf = _t_innovation_law(float(tail_df))
    z = (np.clip(rng.standard_t(tail_df, n) * t_scale, -_T_CLIP, _T_CLIP) - z_mean) / z_std
    jump_hit = rng.random(n) < jump_prob
    jump_size = rng.normal(jump_mean, jump_std, n)
    jump_comp = np.log1p(jump_prob * (np.exp(jump_mean + 0.5 * jump_std**2) - 1.0))

    log_ret = np.zeros(n)
    sigma2 = np.empty(n + 1)
    sigma2[0] = long_var
    for i in range(n):
        if i > 0:
            sig = np.sqrt(sigma2[i])
            jump = jump_size[i] if jump_hit[i] else 0.0
            comp = float(np.interp(sig, sig_grid, log_mgf)) + jump_comp
            log_ret[i] = sig * z[i] + jump - comp
        r = log_ret[i]
        sigma2[i + 1] = omega + garch_alpha * r * r + garch_beta * sigma2[i]
    return log_ret, sigma2


def expected_mean_variance(
    next_var: float,
    horizon_days: float,
    *,
    daily_vol: float,
    garch_alpha: float,
    garch_beta: float,
    jump_prob: float,
    jump_mean: float,
    jump_std: float,
) -> float:
    """未来 horizon_days 内的期望日方差（GARCH 扩散预测 + 跳跃方差）。"""
    phi = garch_alpha + garch_beta
    long_var = daily_vol**2
    jump_var = jump_prob * (jump_mean**2 + jump_std**2)
    h = max(horizon_days, 1e-9)
    diffusive = long_var + (next_var - long_var) * (1.0 - phi**h) / (h * (1.0 - phi))
    return diffusive + jump_var


def generate_synthetic_option_chain(
    underlying: str = "BTC",
    spot: float | None = None,
    trading_days: int = 60,
    seed: int = 42,
    *,
    daily_vol: float = 0.03,
    garch_alpha: float = 0.10,
    garch_beta: float = 0.87,
    tail_df: float = 3.0,
    jump_prob: float = 0.01,
    jump_mean: float = -0.10,
    jump_std: float = 0.06,
    vrp: float = 0.10,
    skew: float = 0.06,
    smile: float = 0.04,
    end: str | pd.Timestamp | None = None,
    snapshot_hour_utc: int = 9,
) -> tuple[pd.DataFrame, list[OptionChainSnapshot]]:
    """生成合成标的日线 + 每日期权链快照（smoke test 用，非收益结论）。

    理论审查 #1：上一版收益是常波动 i.i.d.，IV 却设成过去实现波动的 EWMA——IV 对
    未来波动零预测力（实测 corr=0.007），高 IV 必然回落，「IV rank 高才卖 / 高 IV
    加仓」在合成世界里白捡卖方优势，vrp=0 也不是零优势；同时没有波动聚集，崩盘后
    实现波动不会持续偏高，卖方最危险的时段被抹掉。现改为：

    - 收益：GARCH(1,1) 条件方差 σ²ₜ₊₁ = ω + α·rₜ² + β·σ²ₜ（rₜ 含跳跃 → 崩盘后波动
      持续偏高），新息为截尾标准化 Student-t（df=tail_df）+ Poisson 跳跃
      N(jump_mean, jump_std)；ω 使长期日方差 = daily_vol²。漂移逐日精确补偿
      （截尾 t 的数值 MGF + 跳跃解析 MGF），价格是鞅。
    - IV：期限 T 的 ATM IV = √(365 × 未来 T 内期望日方差) × (1 + vrp)，期望方差由
      GARCH 预测公式 V + (σ²ₜ₊₁ − V)(1−φⁿ)/(n(1−φ)) 加跳跃方差给出——IV 是模型的
      **条件预测**，vrp=0 时 ATM 方差对未来实现方差无偏（大样本各 IV 分位档的方差
      溢价都在误差内 ≈ 0；t(3)+跳跃下池化残差 ≈ 方差的 3%，是重尾估计量的噪声
      量级，旧版人为 edge ≈ 13%；tests/test_theory_review_fixes.py 以 5% 守门），
      vrp 是唯一显式的卖方 edge（默认 0.10 = smoke 世界里有意给卖方的溢价）。
    - 微笑：iv = atm × (1 + smile·x² − skew·x)，x = ln(K/S)/(atm·√T)。注意：微笑参数
      **未**按生成过程校准，价外翼的定价偏差（edge 正负）未知——只有 ATM 方差无偏。
    - 时间：快照在 snapshot_hour_utc（默认 09:00 = 决策时刻），到期 08:00 UTC，
      定价期限按精确小时数（1 天期权 = 23 小时，旧版按整天多给 ~2% 时间价值）。
    - 盘口：全价差 = max(4% × mark, 2 tick)（Deribit tick：<0.005 BTC 为 0.0001，
      否则 0.0005）——便宜的价外期权一档 tick 就占 mark 的百分之几到 10%+。
    - 行权价：按到期分档步长（≤3 天 1000、≤30 天 2500、更远 5000），覆盖 ±3σ√T
      （至少 ±15%、至多 −70%/+100%），与 Deribit 上市行权价的结构相近。
    """
    rng = np.random.default_rng(seed)
    # BTC/Deribit 7×24 交易：用自然日而非 business days，否则周末到期无法建模。
    end_ts = pd.Timestamp(end if end is not None else SYNTHETIC_END_DATE).normalize()
    dates = pd.date_range(end=end_ts, periods=trading_days)

    if spot is None:
        spot = 95000.0 if underlying == "BTC" else 3500.0

    n = len(dates)
    log_ret, sigma2 = simulate_garch_returns(
        n, rng,
        daily_vol=daily_vol, garch_alpha=garch_alpha, garch_beta=garch_beta, tail_df=tail_df,
        jump_prob=jump_prob, jump_mean=jump_mean, jump_std=jump_std,
    )
    spot_series = spot * np.exp(np.cumsum(log_ret))
    underlying_close = pd.Series(spot_series, index=dates, name=underlying)

    snapshots: list[OptionChainSnapshot] = []
    expiries = [1, 2, 3, 7, 10, 14, 21, 30, 45, 60, 90]

    for i, date in enumerate(dates):
        s = float(spot_series[i])
        ts = datetime.combine(date.date(), datetime.min.time(), tzinfo=UTC) + timedelta(hours=snapshot_hour_utc)
        next_var = sigma2[i + 1]   # 已观测到第 i 日收益后对下一日的方差预测

        quotes: list[OptionQuote] = []
        for dte in expiries:
            hours = dte * 24.0 + DERIBIT_SETTLEMENT_HOUR_UTC - snapshot_hour_utc
            if hours <= 0:
                continue
            years = hours / (365.0 * 24.0)
            horizon = hours / 24.0
            mean_var = expected_mean_variance(
                next_var, horizon, daily_vol=daily_vol, garch_alpha=garch_alpha,
                garch_beta=garch_beta, jump_prob=jump_prob, jump_mean=jump_mean, jump_std=jump_std,
            )
            atm = float(np.sqrt(365.0 * mean_var) * (1.0 + vrp))
            exp_date = (date + timedelta(days=dte)).strftime("%Y%m%d")
            for strike in _strike_grid(s, dte, atm):
                x = float(np.clip(np.log(strike / s) / (atm * np.sqrt(years)), -4.0, 4.0))
                iv = float(max(atm * (1.0 + smile * x * x - skew * x), 0.10))
                for opt_type in ("C", "P"):
                    mark = max(black_scholes_price_btc(s, strike, years, iv, opt_type), OPTION_TICK_SMALL_BTC)
                    spread = max(mark * 0.04, 2.0 * option_tick_btc(mark))
                    delta = black_scholes_delta(s, strike, years, iv, opt_type)

                    sym = f"{underlying}-{exp_date[2:]}-{int(strike)}-{opt_type}"
                    quotes.append(OptionQuote(
                        raw_symbol=sym,
                        underlying=underlying,
                        expiry_str=exp_date,
                        strike=strike,
                        option_type=opt_type,
                        bid_price=max(mark - spread / 2, OPTION_TICK_SMALL_BTC),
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
    if str(cfg["data"].get("source", "")).lower() == "deribit":
        # 审计 B-14：testnet / mainnet 快照都标 exchange="Deribit"，只能靠 cache 的网络标签区分；
        # 无标签（升级前、未经 --bind-environment 迁移）或标签不同一律不合并，避免跨网络混入 IV / 指数历史。
        want = market_environment(cfg)
        if old.get("environment") != want:
            logger.warning(
                "实盘 cache %s 的网络标签 %s 与当前 %s 不同，不合并历史（从本次快照重新累计）",
                cache_path, old.get("environment"), want,
            )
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
    window = delivery
    if not delivery.empty:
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
    from data.historical import load_bundle, prepare_research_bundle_from_cfg

    path = cfg["data"].get("historical_path")
    if not path:
        raise ValueError("data.source=historical 时必须设置 data.historical_path")
    # 审计 B-19 + 理论审查 #6：校验采集时刻（晚抓不得进入名义更早的决策）、同日多快照收口为一份、spot 对齐
    bundle, _stats = prepare_research_bundle_from_cfg(load_bundle(path), cfg)
    return (
        bundle.underlying_close,
        bundle.snapshots,
        bundle.funding_8h,
        bundle.delivery_prices,
        bundle.source,
    )


def run_step1(cfg: dict | None = None, *, persist: bool = True) -> dict:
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

    logger.info(f"标的范围: {underlying_close.index[0].date()} ~ {underlying_close.index[-1].date()}")
    if persist:
        cache_path = cache_path_for(cfg)
        save_cache(
            underlying_close,
            snapshots,
            cache_path,
            funding_8h=funding_8h,
            delivery_prices=delivery_prices,
            iv_history=iv_history,
            data_source=data_source,
            environment=market_environment(cfg) if source == "deribit" else None,
        )
        logger.info(f"已保存: {cache_path}")
    return {
        "underlying_close": underlying_close,
        "snapshots": snapshots,
        "funding_8h": funding_8h,
        "delivery_prices": delivery_prices,
        "iv_history": iv_history,
        "data_source": data_source,
    }


if __name__ == "__main__":
    log_setup()
    run_step1()
