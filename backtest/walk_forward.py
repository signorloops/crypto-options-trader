"""Walk-forward：滚动样本外评估 + 训练段参数选择。

每一折在 **test 窗口** 上独立跑策略 → 回测，汇总 OOS 绩效，避免「整段历史一把梭」
的错觉。配置 ``walk_forward.param_grid`` 时（理论审查 #8），每折先在 **train 窗口**
上对网格内每个参数组合跑一遍、按 ``walk_forward.objective`` 选出最优组合，再用它
跑 test 窗口——test 段的绩效才是真正的样本外（参数没看过 test 数据）。网格为空时
沿用配置参数原样评估：此时参数是人工给定的，OOS 只防「一把梭」，不防「看过历史
再定参数」。

warm-up（硬伤审查 #3）：因子（IV rank 滚动窗口、regime）与趋势回看用
**train + test** 的历史计算、只取 test 段——旧实现只在 test 切片上算因子，
每折前 iv_rank_window/2 天 rank 为 NaN（不开仓）、趋势无回看，20 天的 test
窗口里有一半时间策略是「冷启动」状态，OOS 绩效系统性失真。只读过去数据，
不引入前视。
"""

from __future__ import annotations

import copy
import itertools
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from backtest.metrics import (
    PerformanceReport,
    attach_usd_nav,
    attach_usd_nav_from_columns,
    build_performance_report,
)
from backtest.research.backtest import build_mark_matrix, run_wheel_backtest
from data.factors import build_factor_frame
from data.historical import HistoricalMarketBundle
from models.instruments import PERP_COL
from strategy.tail_engine.orchestrator import simulate_wheel_with_tail

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WalkForwardFold:
    fold_id: int
    train_start: pd.Timestamp
    train_end: pd.Timestamp
    test_start: pd.Timestamp
    test_end: pd.Timestamp


@dataclass
class WalkForwardResult:
    folds: list[WalkForwardFold]
    fold_reports: list[PerformanceReport]
    oos_pnl: pd.DataFrame
    aggregate: PerformanceReport
    metadata: dict[str, Any] = field(default_factory=dict)

    def summary_frame(self) -> pd.DataFrame:
        rows = []
        for fold, report in zip(self.folds, self.fold_reports, strict=True):
            row = report.as_dict()
            row.update({
                "fold_id": fold.fold_id,
                "test_start": str(fold.test_start.date()),
                "test_end": str(fold.test_end.date()),
            })
            selected = self.metadata.get("selected_params") or []
            if fold.fold_id < len(selected):
                row["params"] = json.dumps(selected[fold.fold_id], sort_keys=True)
            rows.append(row)
        return pd.DataFrame(rows)


def iter_walk_forward_folds(
    dates: pd.DatetimeIndex,
    *,
    train_days: int,
    test_days: int,
    step_days: int | None = None,
) -> Iterator[WalkForwardFold]:
    """生成滚动折：[train) + [test]，窗口每次前进 step_days（默认=test_days）。"""
    idx = pd.DatetimeIndex(dates).tz_localize(None).normalize().unique().sort_values()
    if train_days < 1 or test_days < 1:
        raise ValueError("train_days / test_days 必须 ≥ 1")
    step = int(step_days if step_days is not None else test_days)
    if step < 1:
        raise ValueError("step_days 必须 ≥ 1")

    fold_id = 0
    start = 0
    while start + train_days + test_days <= len(idx):
        train_slice = idx[start: start + train_days]
        test_slice = idx[start + train_days: start + train_days + test_days]
        yield WalkForwardFold(
            fold_id=fold_id,
            train_start=train_slice[0],
            train_end=train_slice[-1],
            test_start=test_slice[0],
            test_end=test_slice[-1],
        )
        fold_id += 1
        start += step


def _run_window(
    bundle: HistoricalMarketBundle,
    *,
    history_start: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp,
    cfg: dict,
) -> tuple[pd.DataFrame, PerformanceReport]:
    """在 [eval_start, eval_end] 上跑策略 → 回测；因子/趋势用 history_start 起的历史。"""
    window = bundle.slice(eval_start, eval_end)
    if window.underlying_close.empty or not window.snapshots:
        empty = pd.DataFrame()
        report = build_performance_report(
            empty, pd.Series(dtype=float), data_source=bundle.source,
        )
        return empty, report

    # warm-up：eval 之前的历史只作为因子/趋势回看（不前视），策略只在 eval 段决策
    history = bundle.slice(history_start, eval_end)
    factor_df = build_factor_frame(
        {"underlying_close": history.underlying_close, "snapshots": history.snapshots},
        cfg,
    ).reindex(window.underlying_close.index)
    positions, _journal = simulate_wheel_with_tail(
        window.snapshots,
        window.underlying_close,
        factor_df["iv_rank"],
        factor_df["atm_iv"],
        factor_df["regime"],
        cfg,
        delivery_prices=window.delivery_prices if len(window.delivery_prices) else None,
        funding_rates_8h=window.funding_8h if len(window.funding_8h) else None,
        price_history=history.underlying_close.iloc[:, 0],
    )
    spot = window.underlying_close.iloc[:, 0]
    opt_syms = [c for c in positions.columns if c != PERP_COL and positions[c].abs().sum() > 0]
    marks = build_mark_matrix(window.snapshots, opt_syms, spot) if opt_syms else pd.DataFrame(index=positions.index)
    result = run_wheel_backtest(
        positions,
        marks,
        spot,
        cfg,
        delivery_prices=window.delivery_prices if len(window.delivery_prices) else None,
        funding_rates_8h=window.funding_8h if len(window.funding_8h) else None,
        snapshots=window.snapshots,
    )
    pnl = attach_usd_nav(result.pnl, spot)
    report = build_performance_report(
        pnl,
        spot,
        initial_equity_btc=float(cfg.get("account", {}).get("equity_btc", 1.0)),
        data_source=bundle.source,
    )
    return pnl, report


def _run_fold_backtest(
    bundle: HistoricalMarketBundle,
    fold: WalkForwardFold,
    cfg: dict,
) -> tuple[pd.DataFrame, PerformanceReport]:
    """test 窗口评估，train 段作 warm-up 历史。"""
    return _run_window(
        bundle,
        history_start=fold.train_start,
        eval_start=fold.test_start,
        eval_end=fold.test_end,
        cfg=cfg,
    )


def apply_param_overrides(cfg: dict, overrides: dict[str, Any]) -> dict:
    """返回把 {"section.key": value} 写入后的配置深拷贝。"""
    out = copy.deepcopy(cfg)
    for dotted, value in overrides.items():
        section, _, key = dotted.partition(".")
        out.setdefault(section, {})[key] = value
    return out


def param_combinations(grid: dict[str, list]) -> list[dict[str, Any]]:
    """网格笛卡尔积（键按字母序，结果顺序确定）；空网格 → [{}]。"""
    if not grid:
        return [{}]
    keys = sorted(grid)
    return [dict(zip(keys, values, strict=True)) for values in itertools.product(*(grid[k] for k in keys))]


def objective_score(report: PerformanceReport, objective: str) -> float:
    """训练段打分（越大越好）；无交易日的报告记 −inf，永不被选中。"""
    if report.trading_days <= 1:
        return float("-inf")
    value = getattr(report, objective)
    return float(value) if value == value else float("-inf")  # NaN → −inf


def select_fold_params(
    bundle: HistoricalMarketBundle,
    fold: WalkForwardFold,
    cfg: dict,
    grid: dict[str, list],
    objective: str,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], float]]]:
    """在 train 窗口上逐一评估网格组合，返回 (最优组合, [(组合, 得分)])。

    只用 train 段数据（history 也从 train_start 起），与 test 段零重叠。平分时取
    网格顺序靠前者（确定性）。
    """
    scored: list[tuple[dict[str, Any], float]] = []
    for combo in param_combinations(grid):
        _pnl, report = _run_window(
            bundle,
            history_start=fold.train_start,
            eval_start=fold.train_start,
            eval_end=fold.train_end,
            cfg=apply_param_overrides(cfg, combo),
        )
        scored.append((combo, objective_score(report, objective)))
    best = max(range(len(scored)), key=lambda i: (scored[i][1], -i))
    return scored[best][0], scored


def _link_oos_equity(
    oos_parts: list[pd.DataFrame],
    *,
    initial: float,
) -> pd.DataFrame:
    """将各折 OOS equity 按日收益跨折复利链接（审计 R1）。

    每折回测从 ``initial`` 重置起步；直接 ``pd.concat`` 会在折边界制造
    ``1.10→1.0`` 假回撤，且 ``cumulative_return`` 只反映末折。此处用各折
    ``strategy_return``（缺省则从折内 equity 相对 ``initial`` 还原）连续复利，
    并重算 ``equity_btc`` / ``daily_pnl`` / ``cumulative_*``。

    step_days < test_days 时相邻折 test 窗口重叠：同一交易日的收益会出现
    在多折中。必须在复利循环内按日期去重（P0-5）——重叠折下终值实测
    1.49 vs 真实 1.27，CAGR 11.3% vs 9.2%，回撤放大一倍。重叠日保留首折
    收益（该日首次进入 OOS 的真实观测）；复利后再去重会把双重计入的
    equity 原样保留（groupby.last() 实测无效）。
    """
    if not oos_parts:
        return pd.DataFrame()
    out_parts: list[pd.DataFrame] = []
    equity = float(initial)
    seen_dates: set = set()
    for part in oos_parts:
        if part is None or part.empty or "equity_btc" not in part.columns:
            continue
        p = part.copy()
        if "strategy_return" in p.columns:
            rets = [float(x) for x in p["strategy_return"].fillna(0.0).tolist()]
        else:
            prev = float(initial)
            rets = []
            for value in p["equity_btc"].astype(float).tolist():
                value = float(value)
                rets.append((value - prev) / prev if abs(prev) > 1e-12 else 0.0)
                prev = value
        new_eq: list[float] = []
        new_pnl: list[float] = []
        keep_mask: list[bool] = []
        for dt, ret in zip(p.index, rets, strict=False):
            if dt in seen_dates:
                keep_mask.append(False)
                continue
            seen_dates.add(dt)
            keep_mask.append(True)
            prev = equity
            equity = prev * (1.0 + float(ret))
            new_eq.append(equity)
            new_pnl.append(equity - prev)
        p = p[keep_mask]
        if p.empty:
            continue
        p["equity_btc"] = new_eq
        p["daily_pnl"] = new_pnl
        p["strategy_return"] = [r for r, keep in zip(rets, keep_mask, strict=False) if keep]
        p["cumulative_pnl"] = p["equity_btc"] - float(initial)
        p["cumulative_return"] = (
            p["cumulative_pnl"] / float(initial) if initial > 0 else 0.0
        )
        out_parts.append(p)
    if not out_parts:
        return pd.DataFrame()
    linked = pd.concat(out_parts).sort_index()
    # 重算 USD 口径：各折 equity_usd/cumulative_return_usd 仍是折内重置值，
    # 与链接后的 equity_btc 互相矛盾；spot 列来自各折 attach_usd_nav，已随行
    # 保留，派生列统一交 attach_usd_nav_from_columns 以首行为基准重算。
    # 无 spot 列的折（如单测手折）保持原样——派生公式要求 spot 已在列。
    if "spot" in linked.columns:
        return attach_usd_nav_from_columns(linked)
    return linked


def run_walk_forward(
    bundle: HistoricalMarketBundle,
    cfg: dict,
    *,
    train_days: int | None = None,
    test_days: int | None = None,
    step_days: int | None = None,
) -> WalkForwardResult:
    wf = cfg.get("walk_forward", {})
    train_days = int(train_days if train_days is not None else wf.get("train_days", 60))
    test_days = int(test_days if test_days is not None else wf.get("test_days", 20))
    step_days = int(step_days if step_days is not None else wf.get("step_days", test_days))

    dates = bundle.underlying_close.index
    folds = list(iter_walk_forward_folds(
        dates, train_days=train_days, test_days=test_days, step_days=step_days,
    ))
    if not folds:
        raise ValueError(
            f"数据不足以 walk-forward：需要 ≥ {train_days + test_days} 日，"
            f"当前 {len(dates)} 日"
        )

    grid = dict(wf.get("param_grid") or {})
    objective = str(wf.get("objective", "sharpe_btc"))
    fold_reports: list[PerformanceReport] = []
    oos_parts: list[pd.DataFrame] = []
    selected_params: list[dict[str, Any]] = []
    for fold in folds:
        logger.info(
            "Walk-forward fold %s: train %s→%s | test %s→%s",
            fold.fold_id,
            fold.train_start.date(),
            fold.train_end.date(),
            fold.test_start.date(),
            fold.test_end.date(),
        )
        fold_cfg = cfg
        if grid:
            best, scored = select_fold_params(bundle, fold, cfg, grid, objective)
            logger.info(
                "fold %s 训练段选参（%s）: %s；候选 %s",
                fold.fold_id, objective, best,
                ", ".join(f"{c}={v:.3f}" for c, v in scored),
            )
            fold_cfg = apply_param_overrides(cfg, best)
            selected_params.append(best)
        pnl, report = _run_fold_backtest(bundle, fold, fold_cfg)
        fold_reports.append(report)
        if not pnl.empty:
            part = pnl.copy()
            part["fold_id"] = fold.fold_id
            oos_parts.append(part)

    initial = float(cfg.get("account", {}).get("equity_btc", 1.0))
    # 跨折复利链接（审计 R1）：勿裸 concat 各折从 initial 重置的 equity 曲线
    oos_pnl = _link_oos_equity(oos_parts, initial=initial)
    spot_oos = bundle.underlying_close.iloc[:, 0].reindex(oos_pnl.index).ffill() if not oos_pnl.empty else pd.Series(dtype=float)
    aggregate = build_performance_report(
        oos_pnl if not oos_pnl.empty else pd.DataFrame(),
        spot_oos,
        initial_equity_btc=initial,
        data_source=bundle.source,
    )
    return WalkForwardResult(
        folds=folds,
        fold_reports=fold_reports,
        oos_pnl=oos_pnl,
        aggregate=aggregate,
        metadata={
            "train_days": train_days,
            "test_days": test_days,
            "step_days": step_days,
            "n_folds": len(folds),
            "source": bundle.source,
            "param_grid": grid,
            "objective": objective,
            "selected_params": selected_params,
        },
    )
