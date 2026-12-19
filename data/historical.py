"""历史市场数据包：chain 快照 + funding + delivery。

目录约定（research 模式）::

    <bundle>/
      manifest.yaml           # source, currency, notes
      underlying_close.csv    # date index, spot column —— 必须是「决策时刻」的指数价：
                              # 建议用当日 08:00 UTC 交割价（决策在 09:00）。**不能**用
                              # 日 K 收盘价（当日 24:00 = 决策后 15 小时，前视）
      funding_8h.csv          # date, rate_8h
      delivery_prices.csv     # date, price  （按到期日指数交割价）
      snapshots.parquet       # list[OptionChainSnapshot]（P2-26 从 pickle 迁入）

也可用 ``save_bundle`` / ``load_bundle`` 与 step1 cache 互转。
Deribit 公开 API 通常给不出完整历史期权链；正式 research 用本目录接入
Tardis/自建落盘，再用 ``data.source: historical`` 加载。
"""

from __future__ import annotations

import pickle
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from models.symbols import OptionChainSnapshot


@dataclass
class HistoricalMarketBundle:
    """一次可回放的研究数据集。"""

    underlying_close: pd.DataFrame
    snapshots: list[OptionChainSnapshot]
    funding_8h: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    delivery_prices: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    source: str = "historical"
    metadata: dict[str, Any] = field(default_factory=dict)

    def slice(self, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None) -> HistoricalMarketBundle:
        """按日期闭区间切片（含端点）。"""
        close = self.underlying_close.sort_index()
        if start is not None:
            close = close.loc[close.index >= pd.Timestamp(start).normalize()]
        if end is not None:
            close = close.loc[close.index <= pd.Timestamp(end).normalize()]
        keep = set(close.index)

        snapshots = [
            s for s in self.snapshots
            if pd.Timestamp(s.timestamp).tz_localize(None).normalize() in keep
        ]
        funding = self.funding_8h
        if not funding.empty and not close.empty:
            funding = funding.copy()
            funding.index = pd.DatetimeIndex(funding.index).tz_localize(None).normalize()
            # 审计 B-18：与交割价同理按起止日期范围切片，不 reindex(close.index)——快照缺口日的
            # funding 费率必须保留，引擎按区间逐日计提，否则缺口日费率被删、由区间末日费率覆盖。
            if start is not None:
                funding = funding.loc[funding.index >= pd.Timestamp(start).normalize()]
            if end is not None:
                funding = funding.loc[funding.index <= pd.Timestamp(end).normalize()]
            funding = funding.dropna(how="all")
        elif not funding.empty:
            funding = pd.Series(dtype=float)
        delivery = self.delivery_prices
        if not delivery.empty and not close.empty:
            delivery = delivery.copy()
            delivery.index = pd.DatetimeIndex(delivery.index).tz_localize(None).normalize()
            # 按起止日期范围切片而非 reindex(close.index)：快照缺口日（如交易所/Tardis
            # 单日断流）对应的交割价必须保留，否则次日结算缺口日到期腿会误报
            # DeliveryPriceMissingError。
            if start is not None:
                delivery = delivery.loc[delivery.index >= pd.Timestamp(start).normalize()]
            if end is not None:
                delivery = delivery.loc[delivery.index <= pd.Timestamp(end).normalize()]
            delivery = delivery.dropna()
        elif not delivery.empty:
            delivery = pd.Series(dtype=float)

        return HistoricalMarketBundle(
            underlying_close=close,
            snapshots=snapshots,
            funding_8h=funding if isinstance(funding, pd.Series) else pd.Series(dtype=float),
            delivery_prices=delivery if isinstance(delivery, pd.Series) else pd.Series(dtype=float),
            source=self.source,
            metadata=dict(self.metadata),
        )


class SpotAlignmentError(ValueError):
    """underlying_close 与快照 index_price 不在同一时刻（潜在前视）。"""


def validate_spot_alignment(
    bundle: HistoricalMarketBundle,
    *,
    median_tol: float = 0.01,
    max_tol: float = 0.08,
) -> dict[str, float]:
    """校验 underlying_close 与同日快照的 index_price 是同一时刻的价格（理论审查 #6）。

    决策在 09:00 UTC 用 ``underlying_close.loc[date]`` 定仓、算压力、做 perp MTM；
    若数据包放的是日 K 收盘价（当日 24:00），等于用 15 小时后的价格决策。BTC 1 小时
    波动 ~0.6%、15 小时 ~2.4%：逐日相对偏差的中位数超过 median_tol（默认 1%）或
    任一日超过 max_tol（默认 8%）即判定错位并拒绝。快照无 index_price 的日子跳过。
    返回 {"days", "median", "max"}；无可比日时 days=0。
    """
    close = bundle.underlying_close.iloc[:, 0] if len(bundle.underlying_close.columns) else pd.Series(dtype=float)
    deviations: dict[pd.Timestamp, float] = {}
    for snap in bundle.snapshots:
        day = pd.Timestamp(snap.timestamp).tz_localize(None).normalize()
        if day not in close.index:
            continue
        prices = [float(q.index_price) for q in snap.quotes if q.index_price]
        ref = float(close.loc[day])
        if not prices or ref <= 0:
            continue
        index_price = float(pd.Series(prices).median())
        deviations[day] = abs(ref / index_price - 1.0)
    if not deviations:
        return {"days": 0, "median": 0.0, "max": 0.0}
    series = pd.Series(deviations)
    stats = {"days": len(series), "median": float(series.median()), "max": float(series.max())}
    if stats["median"] > median_tol or stats["max"] > max_tol:
        worst = series.sort_values(ascending=False).head(3)
        detail = ", ".join(f"{d.date()} {v:.2%}" for d, v in worst.items())
        raise SpotAlignmentError(
            f"underlying_close 与快照 index_price 偏差中位数 {stats['median']:.2%}"
            f"（容差 {median_tol:.2%}）/ 最大 {stats['max']:.2%}（容差 {max_tol:.2%}），"
            f"最差: {detail}。underlying_close 必须是决策时刻（建议 08:00 UTC 交割价）的"
            "指数价，不能用日 K 收盘价（前视）"
        )
    return stats


class SnapshotTimingError(ValueError):
    """决策日选用的快照晚于决策时刻 + 容许延迟采集（潜在前视，审计 B-19）。"""


def snapshot_capture_ts(snap: OptionChainSnapshot) -> pd.Timestamp:
    """快照实际采集时刻（UTC，tz-aware；naive 时间戳按 UTC 解释）。"""
    ts = pd.Timestamp(snap.timestamp)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def snapshot_day(snap: OptionChainSnapshot) -> pd.Timestamp:
    """快照所属自然日（UTC，naive，零点）。"""
    return snapshot_capture_ts(snap).tz_localize(None).normalize()


def select_decision_capture(
    candidates: list[OptionChainSnapshot],
    decision_ts: Any,
    max_delay: pd.Timedelta | None,
) -> tuple[OptionChainSnapshot | None, bool]:
    """同日多份快照选取——研究解析、入口校验与公开归档合并共用（审计 B-19）。

    与列表顺序无关：
    - max_delay 为 None（实盘口径）：取采集最晚的一份（最新行情），恒视为合格；
    - 否则取「采集时刻 <= 决策时刻 + max_delay」中最晚的一份；全部晚于该界限时返回
      采集最早的一份，并以 qualified=False 标出（调用方须当作无合格快照处理）。
    返回 (snapshot 或 None, qualified)。
    """
    if not candidates:
        return None, False
    ordered = sorted(candidates, key=snapshot_capture_ts)
    if max_delay is None:
        return ordered[-1], True
    cutoff = pd.Timestamp(decision_ts)
    cutoff = (cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")) + max_delay
    qualified = [snap for snap in ordered if snapshot_capture_ts(snap) <= cutoff]
    if qualified:
        return qualified[-1], True
    return ordered[0], False


def validate_snapshot_timing(
    bundle: HistoricalMarketBundle,
    *,
    decision_hour_utc: int,
    max_delay_minutes: float,
) -> dict[str, float]:
    """研究入口校验快照实际采集时刻（审计 B-19）。

    决策按「决策日 + decision_hour_utc」解读；若某日只有晚于决策时刻 + max_delay_minutes
    采集的快照（如 09:00 决策只有 17:00 重试晚抓），研究会用晚间行情（且同一晚间时点的 spot
    能通过 spot 对齐校验）在名义上的 09:00 决策——拒绝加载并列出这些日子。同日多份快照按
    ``select_decision_capture`` 选取（与列表顺序无关）。只校验 underlying_close 覆盖的日子。
    返回 {"days", "late_days", "max_delay_minutes"}（max_delay_minutes 为选中快照相对决策时刻的最大延迟）。
    """
    delay = pd.Timedelta(minutes=float(max_delay_minutes))
    close_days = set(pd.DatetimeIndex(bundle.underlying_close.index).tz_localize(None).normalize())
    by_day: dict[pd.Timestamp, list[OptionChainSnapshot]] = {}
    for snap in bundle.snapshots:
        day = snapshot_day(snap)
        if not close_days or day in close_days:
            by_day.setdefault(day, []).append(snap)
    late: dict[pd.Timestamp, float] = {}
    worst = 0.0
    for day, snaps in sorted(by_day.items()):
        decision_ts = day.tz_localize("UTC") + pd.Timedelta(hours=int(decision_hour_utc))
        chosen, qualified = select_decision_capture(snaps, decision_ts, delay)
        lag = (snapshot_capture_ts(chosen) - decision_ts).total_seconds() / 60.0
        worst = max(worst, lag)
        if not qualified:
            late[day] = lag
    stats = {"days": len(by_day), "late_days": len(late), "max_delay_minutes": worst}
    if late:
        detail = ", ".join(f"{d.date()} +{v:.0f}min" for d, v in list(late.items())[:5])
        raise SnapshotTimingError(
            f"{len(late)} 个决策日只有晚于决策时刻 {int(decision_hour_utc):02d}:00 UTC + {float(max_delay_minutes):g} 分钟"
            f"采集的快照（{detail}{' …' if len(late) > 5 else ''}）：按决策时刻解读存在前视。"
            "请补齐准点快照、剔除这些日子，或在确认可接受时调大 data.snapshot_max_delay_minutes"
        )
    return stats


def canonical_decision_snapshots(
    snapshots: list[OptionChainSnapshot],
    *,
    decision_hour_utc: int,
    max_delay: pd.Timedelta,
) -> list[OptionChainSnapshot]:
    """研究口径：每个自然日只保留 ``select_decision_capture`` 选中的一份快照（审计 B-19）。

    决策解析、mark 矩阵、因子帧与 spot 对齐校验都按「日」消费快照；同日多份快照若原样
    下传，各消费方会按列表顺序各取一份（mark 矩阵还会出现重复日期索引）。在研究入口统一
    收口为一份，与决策选取同一规则；全部晚于界限的日子整日剔除（决策日已由
    ``validate_snapshot_timing`` 拒绝，此处只会剔除非决策日）。按采集时刻升序返回。
    """
    by_day: dict[pd.Timestamp, list[OptionChainSnapshot]] = {}
    for snap in snapshots:
        by_day.setdefault(snapshot_day(snap), []).append(snap)
    out: list[OptionChainSnapshot] = []
    for day, snaps in sorted(by_day.items()):
        decision_ts = day.tz_localize("UTC") + pd.Timedelta(hours=int(decision_hour_utc))
        chosen, qualified = select_decision_capture(snaps, decision_ts, max_delay)
        if chosen is not None and qualified:
            out.append(chosen)
    return out


def prepare_research_bundle_from_cfg(bundle: HistoricalMarketBundle, cfg: dict) -> tuple[HistoricalMarketBundle, dict[str, float]]:
    """研究入口统一校验（step1 historical / walk-forward 共用，审计 B-19 + 理论审查 #6）。

    顺序：先校验快照采集时刻（晚抓 → SnapshotTimingError），再把同日多份快照收口为决策选中的
    一份，最后在收口后的快照上做 spot 对齐校验（与列表顺序无关）。返回 (新 bundle, stats)。
    """
    from models.option_math import DEFAULT_DECISION_HOUR_UTC

    timing = validate_snapshot_timing_from_cfg(bundle, cfg)
    canonical = canonical_decision_snapshots(
        bundle.snapshots,
        decision_hour_utc=int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC)),
        max_delay=snapshot_max_delay_from_cfg(cfg),
    )
    prepared = replace(bundle, snapshots=canonical)
    spot = validate_spot_alignment_from_cfg(prepared, cfg)
    stats = {
        "timing_days": timing["days"],
        "max_delay_minutes": timing["max_delay_minutes"],
        "dropped_snapshots": len(bundle.snapshots) - len(canonical),
        "spot_days": spot["days"],
        "spot_median": spot["median"],
        "spot_max": spot["max"],
    }
    return prepared, stats


def snapshot_max_delay_from_cfg(cfg: dict) -> pd.Timedelta:
    """data.snapshot_max_delay_minutes → Timedelta（研究解析与入口校验共用）。"""
    from config.schema import section_default

    return pd.Timedelta(minutes=float(section_default("data", "snapshot_max_delay_minutes", cfg.get("data", {}))))


def validate_snapshot_timing_from_cfg(bundle: HistoricalMarketBundle, cfg: dict) -> dict[str, float]:
    """按 wheel.decision_hour_utc 与 data.snapshot_max_delay_minutes 校验（step1 historical / walk-forward 入口共用）。"""
    from models.option_math import DEFAULT_DECISION_HOUR_UTC

    return validate_snapshot_timing(
        bundle,
        decision_hour_utc=int(cfg.get("wheel", {}).get("decision_hour_utc", DEFAULT_DECISION_HOUR_UTC)),
        max_delay_minutes=snapshot_max_delay_from_cfg(cfg).total_seconds() / 60.0,
    )


def validate_spot_alignment_from_cfg(bundle: HistoricalMarketBundle, cfg: dict) -> dict[str, float]:
    """按 data.spot_alignment_* 配置校验（step1 historical / walk-forward 入口共用）。"""
    from config.schema import section_default

    data_cfg = cfg.get("data", {})
    return validate_spot_alignment(
        bundle,
        median_tol=float(section_default("data", "spot_alignment_median_tol", data_cfg)),
        max_tol=float(section_default("data", "spot_alignment_max_tol", data_cfg)),
    )


def _normalize_series(series: pd.Series) -> pd.Series:
    out = series.copy()
    out.index = pd.DatetimeIndex(out.index).tz_localize(None).normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out.astype(float)


def save_bundle(bundle: HistoricalMarketBundle, path: Path | str) -> Path:
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    bundle.underlying_close.to_csv(root / "underlying_close.csv")
    funding = _normalize_series(bundle.funding_8h) if not bundle.funding_8h.empty else pd.Series(dtype=float)
    if not funding.empty:
        funding.to_frame("rate_8h").to_csv(root / "funding_8h.csv")
    delivery = _normalize_series(bundle.delivery_prices) if not bundle.delivery_prices.empty else pd.Series(dtype=float)
    if not delivery.empty:
        delivery.to_frame("price").to_csv(root / "delivery_prices.csv")
    with open(root / "snapshots.pkl", "wb") as fh:
        pickle.dump(bundle.snapshots, fh)
    manifest = {
        "source": bundle.source,
        "n_days": len(bundle.underlying_close),
        "n_snapshots": len(bundle.snapshots),
        "has_funding_8h": not funding.empty,
        "has_delivery_prices": not delivery.empty,
        **bundle.metadata,
    }
    with open(root / "manifest.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(manifest, fh, allow_unicode=True, sort_keys=False)
    return root


def load_bundle(path: Path | str) -> HistoricalMarketBundle:
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(f"历史数据包不存在: {root}")

    close = pd.read_csv(root / "underlying_close.csv", index_col=0, parse_dates=True)
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()

    with open(root / "snapshots.pkl", "rb") as fh:
        snapshots = pickle.load(fh)
    if not isinstance(snapshots, list):
        raise TypeError(f"{root}/snapshots.pkl 必须是 OptionChainSnapshot 列表")

    funding = pd.Series(dtype=float)
    funding_path = root / "funding_8h.csv"
    if funding_path.exists():
        frame = pd.read_csv(funding_path, index_col=0, parse_dates=True)
        col = "rate_8h" if "rate_8h" in frame.columns else frame.columns[0]
        funding = _normalize_series(frame[col])

    delivery = pd.Series(dtype=float)
    delivery_path = root / "delivery_prices.csv"
    if delivery_path.exists():
        frame = pd.read_csv(delivery_path, index_col=0, parse_dates=True)
        col = "price" if "price" in frame.columns else frame.columns[0]
        delivery = _normalize_series(frame[col])

    metadata: dict[str, Any] = {}
    manifest_path = root / "manifest.yaml"
    if manifest_path.exists():
        with open(manifest_path, encoding="utf-8") as fh:
            metadata = yaml.safe_load(fh) or {}
    source = str(metadata.pop("source", "historical"))

    return HistoricalMarketBundle(
        underlying_close=close,
        snapshots=snapshots,
        funding_8h=funding,
        delivery_prices=delivery,
        source=source,
        metadata=metadata,
    )


def bundle_from_cache(
    cache: dict,
    *,
    source: str = "cache",
    funding_8h: pd.Series | None = None,
    delivery_prices: pd.Series | None = None,
) -> HistoricalMarketBundle:
    """从 step1 pickle cache 构造 bundle。

    审计 bundle-cache：``cache_from_bundle`` / step1 会把 funding_8h、delivery_prices
    写入 cache；若调用方未显式传参，必须从 cache 回读，否则 walk-forward 的 cache
    回退路径会静默丢掉 funding / delivery（回测不计 perp funding、交割退 spot proxy）。
    显式参数优先于 cache 内字段。
    """
    if funding_8h is None:
        funding_8h = cache.get("funding_8h")
    if delivery_prices is None:
        delivery_prices = cache.get("delivery_prices")
    return HistoricalMarketBundle(
        underlying_close=cache["underlying_close"],
        snapshots=list(cache["snapshots"]),
        funding_8h=_normalize_series(funding_8h) if funding_8h is not None and len(funding_8h) else pd.Series(dtype=float),
        delivery_prices=(
            _normalize_series(delivery_prices)
            if delivery_prices is not None and len(delivery_prices)
            else pd.Series(dtype=float)
        ),
        source=source,
    )


def cache_from_bundle(bundle: HistoricalMarketBundle) -> dict:
    """写入 step1 cache 兼容结构（含可选 funding / delivery）。"""
    return {
        "underlying_close": bundle.underlying_close,
        "snapshots": bundle.snapshots,
        "funding_8h": bundle.funding_8h,
        "delivery_prices": bundle.delivery_prices,
        "data_source": bundle.source,
    }
