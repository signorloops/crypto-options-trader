"""历史市场数据包：chain 快照 + funding + delivery。

目录约定（research 模式）::

    <bundle>/
      manifest.yaml           # source, currency, notes
      underlying_close.csv    # date index, spot column
      funding_8h.csv          # date, rate_8h
      delivery_prices.csv     # date, price  （按到期日指数交割价）
      snapshots.parquet       # list[OptionChainSnapshot]（P2-26 从 pickle 迁入）

也可用 ``save_bundle`` / ``load_bundle`` 与 step1 cache 互转。
Deribit 公开 API 通常给不出完整历史期权链；正式 research 用本目录接入
Tardis/自建落盘，再用 ``data.source: historical`` 加载。
"""

from __future__ import annotations

import pickle
from dataclasses import dataclass, field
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
        if not funding.empty:
            funding = funding.copy()
            funding.index = pd.DatetimeIndex(funding.index).tz_localize(None).normalize()
            funding = funding.reindex(close.index).dropna(how="all")
        delivery = self.delivery_prices
        if not delivery.empty:
            delivery = delivery.copy()
            delivery.index = pd.DatetimeIndex(delivery.index).tz_localize(None).normalize()
            delivery = delivery.reindex(close.index).dropna()

        return HistoricalMarketBundle(
            underlying_close=close,
            snapshots=snapshots,
            funding_8h=funding if isinstance(funding, pd.Series) else pd.Series(dtype=float),
            delivery_prices=delivery if isinstance(delivery, pd.Series) else pd.Series(dtype=float),
            source=self.source,
            metadata=dict(self.metadata),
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
