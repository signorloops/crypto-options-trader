"""回测绩效：双计价 NAV、benchmark、smoke 标签。

理论审查 #8：卖波动策略收益负偏，日收益 5% 分位（VaR，字段 tail_loss_*）与 Sharpe
都会系统性低估尾部。报告同时给出 ES（期望损失，分位以下的条件均值）、最差单日与
偏度——比较两个卖方策略时应先看 ES / 最差日 / 最大回撤，而不是 Sharpe。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

# 合成 / smoke 数据源标签。报告据此标 smoke_test（不作收益结论），step4 / walk-forward
# 入口据此开启交割价代理，Tardis 导入脚本据此拒绝把合成样本标成真实数据——三处必须同口径。
SMOKE_DATA_SOURCES = frozenset({"synthetic", "smoke", "smoke_test"})


def is_smoke_source(source: object) -> bool:
    """数据源标签是否属于合成 / smoke（大小写、首尾空白不敏感）。"""
    return str(source).strip().lower() in SMOKE_DATA_SOURCES


@dataclass(frozen=True)
class PerformanceReport:
    mode: str  # "smoke_test" | "research"
    trading_days: int
    cagr_btc: float
    cagr_usd: float
    max_drawdown_btc: float
    max_drawdown_usd: float
    tail_loss_btc: float           # 日收益 5% 分位（VaR），负数
    tail_loss_usd: float
    sharpe_btc: float
    total_return_btc: float
    total_return_usd: float
    buy_hold_cagr_btc: float
    buy_hold_cagr_usd: float
    buy_hold_max_drawdown_usd: float
    es_5_btc: float = 0.0          # 日收益最差 5% 的均值（ES / CVaR），负数
    es_1_btc: float = 0.0
    es_5_usd: float = 0.0
    worst_day_btc: float = 0.0
    skew_btc: float = 0.0

    @property
    def calmar_btc(self) -> float:
        """CAGR / |最大回撤|（BTC）；无回撤时为 0（避免除零的无穷大）。"""
        dd = abs(self.max_drawdown_btc)
        return self.cagr_btc / dd if dd > 1e-12 else 0.0

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "trading_days": self.trading_days,
            "cagr_btc": self.cagr_btc,
            "cagr_usd": self.cagr_usd,
            "max_drawdown_btc": self.max_drawdown_btc,
            "max_drawdown_usd": self.max_drawdown_usd,
            "tail_loss_btc": self.tail_loss_btc,
            "tail_loss_usd": self.tail_loss_usd,
            "sharpe_btc": self.sharpe_btc,
            "total_return_btc": self.total_return_btc,
            "total_return_usd": self.total_return_usd,
            "buy_hold_cagr_btc": self.buy_hold_cagr_btc,
            "buy_hold_cagr_usd": self.buy_hold_cagr_usd,
            "buy_hold_max_drawdown_usd": self.buy_hold_max_drawdown_usd,
            "es_5_btc": self.es_5_btc,
            "es_1_btc": self.es_1_btc,
            "es_5_usd": self.es_5_usd,
            "worst_day_btc": self.worst_day_btc,
            "skew_btc": self.skew_btc,
            "calmar_btc": self.calmar_btc,
        }


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    return float((equity / equity.cummax() - 1.0).min())


def _cagr(equity: pd.Series, *, periods_per_year: float = 365.0) -> float:
    if len(equity) < 2:
        return 0.0
    start = float(equity.iloc[0])
    end = float(equity.iloc[-1])
    if start <= 0 or end <= 0:
        return 0.0
    # 时间基准用日历跨度而非行数：walk-forward 带空洞折（step_days > test_days）
    # 时行数 < 日历天数，按行数归一会把空洞期收益也折进年化（审计 P0-5）。
    index = equity.index
    if isinstance(index, pd.DatetimeIndex) and len(index) > 1:
        days = (index[-1] - index[0]).days
        years = max(days, 1) / periods_per_year
    else:
        years = max(len(equity) - 1, 1) / periods_per_year
    if years <= 0:
        return 0.0
    return float((end / start) ** (1.0 / years) - 1.0)


def _tail_loss(returns: pd.Series, quantile: float = 0.05) -> float:
    clean = returns.dropna()
    if clean.empty:
        return 0.0
    return float(clean.quantile(quantile))


def _expected_shortfall(returns: pd.Series, quantile: float = 0.05) -> float:
    """ES：不高于 quantile 分位的日收益的均值（负数表示亏损）。"""
    clean = returns.dropna()
    if clean.empty:
        return 0.0
    cutoff = clean.quantile(quantile)
    tail = clean[clean <= cutoff]
    return float(tail.mean()) if len(tail) else float(cutoff)


def _worst_day(returns: pd.Series) -> float:
    clean = returns.dropna()
    return float(clean.min()) if len(clean) else 0.0


def _skew(returns: pd.Series) -> float:
    clean = returns.dropna()
    if len(clean) < 3 or clean.std() <= 0:
        return 0.0
    return float(clean.skew())


def _sharpe(returns: pd.Series, *, periods_per_year: float = 365.0) -> float:
    clean = returns.dropna()
    if clean.empty or clean.std() <= 0:
        return 0.0
    return float(clean.mean() / clean.std() * np.sqrt(periods_per_year))


def attach_usd_nav(pnl: pd.DataFrame, spot: pd.Series) -> pd.DataFrame:
    """在 BTC NAV 上附加 USD NAV（equity_btc × spot）。"""
    out = pnl.copy()
    out["spot"] = spot.reindex(out.index).ffill()
    return attach_usd_nav_from_columns(out)


def attach_usd_nav_from_columns(pnl: pd.DataFrame) -> pd.DataFrame:
    """从已有 ``spot`` 列重算 USD 口径派生列（equity_usd / cumulative_return_usd /
    strategy_return_usd），不做 reindex。

    单一回测用 attach_usd_nav（需把外部 spot 序列对齐落列）；跨折链接后的
    frame 已自带逐行 ``spot``（walk_forward._link_oos_equity），只欠派生列
    重算——两处手写公式曾逐行重复，仅守卫风格不同（审计 duplication #9）。
    """
    out = pnl.copy()
    if len(out) == 0:
        out["equity_usd"] = pd.Series(dtype=float)
        out["cumulative_return_usd"] = pd.Series(dtype=float)
        out["strategy_return_usd"] = pd.Series(dtype=float)
        return out
    out["equity_usd"] = out["equity_btc"] * out["spot"]
    if out["equity_usd"].iloc[0] > 0:
        out["cumulative_return_usd"] = out["equity_usd"] / out["equity_usd"].iloc[0] - 1.0
        out["strategy_return_usd"] = out["equity_usd"].pct_change().fillna(0.0)
    else:
        out["cumulative_return_usd"] = 0.0
        out["strategy_return_usd"] = 0.0
    return out


def buy_hold_equity(spot: pd.Series, initial_btc: float = 1.0) -> pd.DataFrame:
    """无杠杆 BTC buy-and-hold：持有 initial_btc，USD NAV = BTC × spot。"""
    s = spot.dropna()
    if s.empty:
        return pd.DataFrame(columns=["equity_btc", "equity_usd", "spot"])
    eq_btc = pd.Series(initial_btc, index=s.index, dtype=float)
    return pd.DataFrame({
        "equity_btc": eq_btc,
        "equity_usd": eq_btc * s,
        "spot": s,
    })


def build_performance_report(
    pnl: pd.DataFrame,
    spot: pd.Series,
    *,
    initial_equity_btc: float = 1.0,
    data_source: str = "synthetic",
) -> PerformanceReport:
    mode = "smoke_test" if is_smoke_source(data_source) else "research"
    if pnl is None or pnl.empty or "equity_btc" not in getattr(pnl, "columns", []):
        z = 0.0
        return PerformanceReport(
            mode=mode,
            trading_days=0,
            cagr_btc=z,
            cagr_usd=z,
            max_drawdown_btc=z,
            max_drawdown_usd=z,
            tail_loss_btc=z,
            tail_loss_usd=z,
            sharpe_btc=z,
            total_return_btc=z,
            total_return_usd=z,
            buy_hold_cagr_btc=z,
            buy_hold_cagr_usd=z,
            buy_hold_max_drawdown_usd=z,
        )
    frame = attach_usd_nav(pnl, spot)
    bh = buy_hold_equity(spot.reindex(frame.index).ffill(), initial_btc=initial_equity_btc)

    ret_btc = frame["strategy_return"] if "strategy_return" in frame else frame["equity_btc"].pct_change().fillna(0.0)
    ret_usd = frame["strategy_return_usd"]

    return PerformanceReport(
        mode=mode,
        trading_days=len(frame),
        cagr_btc=_cagr(frame["equity_btc"]),
        cagr_usd=_cagr(frame["equity_usd"]),
        max_drawdown_btc=_max_drawdown(frame["equity_btc"]),
        max_drawdown_usd=_max_drawdown(frame["equity_usd"]),
        tail_loss_btc=_tail_loss(ret_btc),
        tail_loss_usd=_tail_loss(ret_usd),
        sharpe_btc=_sharpe(ret_btc),
        total_return_btc=float(frame["cumulative_return"].iloc[-1]) if len(frame) else 0.0,
        total_return_usd=float(frame["cumulative_return_usd"].iloc[-1]) if len(frame) else 0.0,
        buy_hold_cagr_btc=_cagr(bh["equity_btc"]) if len(bh) else 0.0,
        buy_hold_cagr_usd=_cagr(bh["equity_usd"]) if len(bh) else 0.0,
        buy_hold_max_drawdown_usd=_max_drawdown(bh["equity_usd"]) if len(bh) else 0.0,
        es_5_btc=_expected_shortfall(ret_btc, 0.05),
        es_1_btc=_expected_shortfall(ret_btc, 0.01),
        es_5_usd=_expected_shortfall(ret_usd, 0.05),
        worst_day_btc=_worst_day(ret_btc),
        skew_btc=_skew(ret_btc),
    )
