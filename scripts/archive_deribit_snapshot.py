#!/usr/bin/env python3
"""每日只读归档 Deribit 公开期权链快照，增量产出 HistoricalMarketBundle。

设计约束：
- **严格只读**：只调 Deribit 公开 REST（``public/get_instruments``、
  ``public/get_book_summary_by_currency``、``public/get_index_price``、
  ``public/get_delivery_prices``、``public/get_funding_rate_history``），
  不传 API Key/Secret，不触碰私有/下单接口，不碰 ``output/live/`` 与 ``output/testnet/``。
- **格式对齐**：直接复用 ``deribit/option_chain.py::fetch_deribit_option_chain`` 与
  ``data/historical.py::save_bundle``，产出目录可直接被 ``data.source: historical``
  与 ``run_walk_forward.py --bundle`` 加载。
- **幂等增量**：每日落盘独立快照 ``daily/YYYY-MM-DD.pkl``，并合并更新顶层
  ``HistoricalMarketBundle``；同日重跑覆盖当日快照而不重复。
"""

from __future__ import annotations

import argparse
import logging
import pickle
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from config.logging_setup import log_setup
from config.paths import OUTPUT_DIR
from data.deribit_history import (
    fetch_delivery_prices,
    fetch_funding_rate_history,
    index_name_for,
)
from data.historical import (
    HistoricalMarketBundle,
    load_bundle,
    save_bundle,
    select_decision_capture,
    snapshot_day,
    snapshot_max_delay_from_cfg,
    validate_spot_alignment,
)
from deribit.option_chain import fetch_deribit_option_chain
from deribit.rest import DeribitRest
from io_durability import atomic_replace
from models.symbols import OptionChainSnapshot

logger = logging.getLogger(__name__)

DEFAULT_HOST = "https://www.deribit.com"
DEFAULT_ARCHIVE_DIR = OUTPUT_DIR / "historical" / "deribit_archive"
TARGET_HOUR_UTC = 9  # 归档目标时刻 = 默认决策时刻（wheel.decision_hour_utc 默认值）


def _strip_raw(snap: OptionChainSnapshot) -> OptionChainSnapshot:
    return OptionChainSnapshot(
        exchange=snap.exchange,
        underlying=snap.underlying,
        timestamp=snap.timestamp,
        quotes=list(snap.quotes),
        raw=None,
    )


def _merge_series(existing: pd.Series, incoming: pd.Series) -> pd.Series:
    parts = [s for s in (existing, incoming) if s is not None and len(s)]
    if not parts:
        return pd.Series(dtype=float)
    combined = pd.concat(parts)
    combined.index = pd.DatetimeIndex(combined.index).tz_localize(None).normalize()
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    return combined.astype(float)


def _merge_close(existing: pd.DataFrame | None, day: pd.Timestamp, currency: str, spot: float) -> pd.DataFrame:
    incoming = pd.DataFrame({currency: [float(spot)]}, index=pd.DatetimeIndex([day]))
    if existing is None or existing.empty:
        return incoming
    if currency not in existing.columns:
        raise ValueError(f"归档目录币种不匹配：已有 {existing.columns.tolist()}，本次 {currency}")
    combined = pd.concat([existing[[currency]], incoming])
    combined.index = pd.DatetimeIndex(combined.index).tz_localize(None).normalize()
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    return combined


def _merge_snapshots(
    existing: list[OptionChainSnapshot],
    snap: OptionChainSnapshot,
) -> list[OptionChainSnapshot]:
    # 按 UTC 自然日归并（与研究解析 snapshot_day 同口径；非 UTC 时区的时间戳不得按本地日落错日）
    by_day: dict[pd.Timestamp, OptionChainSnapshot] = {}
    for item in existing:
        by_day[snapshot_day(item)] = item
    by_day[snapshot_day(snap)] = snap
    return [by_day[d] for d in sorted(by_day)]


def _fetch_spot_price(rest: DeribitRest, currency: str, snap: OptionChainSnapshot) -> float:
    idx_name = index_name_for(currency)
    try:
        payload = rest.public_get("public/get_index_price", {"index_name": idx_name})
        price = float(payload["index_price"])
        if price > 0:
            return price
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        logger.warning("public/get_index_price 失败，回退快照 index_price 中位数: %s", exc)
    prices = [float(q.index_price) for q in snap.quotes if q.index_price and q.index_price > 0]
    if not prices:
        raise RuntimeError(f"无法获取 {currency} 有效指数价格")
    return float(pd.Series(prices).median())


def archive_public_snapshot(
    archive_dir: Path | str,
    *,
    rest: DeribitRest | None = None,
    host: str = DEFAULT_HOST,
    currency: str = "BTC",
    perp_symbol: str = "BTC-PERPETUAL",
    fetch_tickers: bool = False,
    aux_backfill_days: int = 30,
    keep_raw: bool = False,
    spot_median_tol: float = 0.01,
    spot_max_tol: float = 0.08,
) -> dict[str, Any]:
    """抓取当前 Deribit 公开期权链快照并增量合并到本地 HistoricalMarketBundle。"""
    client = rest or DeribitRest(host=host, testnet=False, api_key="", api_secret="")
    root = Path(archive_dir)
    root.mkdir(parents=True, exist_ok=True)

    raw_snap = fetch_deribit_option_chain(client, currency=currency, fetch_tickers=fetch_tickers)
    if not raw_snap.quotes:
        raise RuntimeError(f"Deribit 公开期权链为空: {currency}")

    snap = raw_snap if keep_raw else _strip_raw(raw_snap)
    ts_utc = pd.Timestamp(snap.timestamp)
    ts_utc = ts_utc.tz_localize("UTC") if ts_utc.tzinfo is None else ts_utc.tz_convert("UTC")
    if ts_utc.hour != TARGET_HOUR_UTC:
        logger.info("当前抓取时刻为 %s UTC（推荐每日 09:00 UTC 窗口），仍正常归档", ts_utc.strftime("%H:%M"))

    spot = _fetch_spot_price(client, currency, snap)
    day = ts_utc.tz_localize(None).normalize()

    existing: HistoricalMarketBundle | None = None
    if (root / "underlying_close.csv").exists() and (root / "snapshots.pkl").exists():
        existing = load_bundle(root)

    # 审计 B-19：同日重试晚抓不得覆盖已有的准点快照（否则按日覆盖后研究会用晚间行情做 09:00 决策）。
    # 与研究解析同一选取规则：目标时刻 + 容许延迟之内取最晚，全部过晚取最早。
    existing_same_day = [s for s in (existing.snapshots if existing else []) if snapshot_day(s) == day]
    chosen, _qualified = select_decision_capture(
        [*existing_same_day, snap],
        day.tz_localize("UTC") + pd.Timedelta(hours=TARGET_HOUR_UTC),
        snapshot_max_delay_from_cfg({}),
    )
    kept_existing = chosen is not snap and existing is not None
    if kept_existing:
        logger.warning(
            "本次抓取 %s UTC 晚于当日已有快照 %s UTC 的选取优先级，保留已有快照与收盘价（只更新辅助数据）",
            ts_utc.strftime("%H:%M"), pd.Timestamp(chosen.timestamp).strftime("%H:%M"),
        )
        underlying_close = existing.underlying_close
        snapshots = list(existing.snapshots)
    else:
        underlying_close = _merge_close(existing.underlying_close if existing else None, day, currency, spot)
        snapshots = _merge_snapshots(existing.snapshots if existing else [], snap)

    delivery = existing.delivery_prices if existing else pd.Series(dtype=float)
    funding = existing.funding_8h if existing else pd.Series(dtype=float)

    if aux_backfill_days > 0:
        try:
            new_delivery = fetch_delivery_prices(
                client,
                index_name=index_name_for(currency),
                count=max(int(aux_backfill_days), 10),
            )
            delivery = _merge_series(delivery, new_delivery)
        except RuntimeError as exc:
            logger.warning("拉取交割价失败（保留已有归档）: %s", exc)

        try:
            start_day = min(underlying_close.index.min(), day - pd.Timedelta(days=int(aux_backfill_days)))
            new_funding = fetch_funding_rate_history(
                client,
                instrument=perp_symbol,
                start=start_day,
                end=ts_utc.to_pydatetime(),
            )
            funding = _merge_series(funding, new_funding)
        except RuntimeError as exc:
            logger.warning("拉取 funding 失败（保留已有归档）: %s", exc)

    bundle = HistoricalMarketBundle(
        underlying_close=underlying_close,
        snapshots=snapshots,
        funding_8h=funding,
        delivery_prices=delivery,
        source="deribit_public_archive",
        metadata={
            "currency": currency,
            "host": host,
            "perp_symbol": perp_symbol,
            "read_only": True,
            "target_hour_utc": TARGET_HOUR_UTC,
            "last_captured_utc": datetime.now(tz=UTC).isoformat(),
            # 保留已有快照时，quote 数描述的是包内当日实际保留的那一份
            "latest_quote_count": len((chosen if kept_existing else snap).quotes),
        },
    )
    alignment = validate_spot_alignment(bundle, median_tol=spot_median_tol, max_tol=spot_max_tol)

    daily_dir = root / "daily"
    daily_dir.mkdir(parents=True, exist_ok=True)
    daily_path = daily_dir / f"{day.strftime('%Y-%m-%d')}.pkl"
    if not kept_existing:
        atomic_replace(daily_path, lambda fh: pickle.dump(snap, fh))
    save_bundle(bundle, root)

    result = {
        "archive_dir": str(root),
        "daily_path": str(daily_path),
        "date": str(day.date()),
        "captured_utc": ts_utc.isoformat(),
        "kept_existing_snapshot": kept_existing,
        "spot": spot,
        "quote_count": len(snap.quotes),
        "total_days": len(bundle.snapshots),
        "delivery_rows": len(bundle.delivery_prices),
        "funding_rows": len(bundle.funding_8h),
        "spot_alignment": alignment,
    }
    logger.info(
        "归档完成: %s | date=%s spot=%.2f quotes=%s | 累计 %s 天 (delivery=%s, funding=%s) | spot偏差 med=%.3f%% max=%.3f%%",
        root,
        result["date"],
        spot,
        result["quote_count"],
        result["total_days"],
        result["delivery_rows"],
        result["funding_rows"],
        100.0 * alignment["median"],
        100.0 * alignment["max"],
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读归档 Deribit 公开期权链快照到 HistoricalMarketBundle")
    parser.add_argument("--archive-dir", type=str, default=str(DEFAULT_ARCHIVE_DIR), help="归档目录")
    parser.add_argument("--host", type=str, default=DEFAULT_HOST, help="Deribit 公开只读主机")
    parser.add_argument("--currency", type=str, default="BTC", help="币种（默认 BTC）")
    parser.add_argument("--perp-symbol", type=str, default="BTC-PERPETUAL", help="永续合约名")
    parser.add_argument("--fetch-tickers", action="store_true", help="逐合约拉 public/ticker 补全 Greeks（较慢）")
    parser.add_argument("--aux-backfill-days", type=int, default=30, help="同步补拉近 N 天交割价/funding（0=跳过）")
    parser.add_argument("--keep-raw", action="store_true", help="保留原始 REST JSON 到 snapshots.pkl")
    args = parser.parse_args(argv)

    log_setup()
    archive_public_snapshot(
        args.archive_dir,
        host=args.host,
        currency=args.currency,
        perp_symbol=args.perp_symbol,
        fetch_tickers=args.fetch_tickers,
        aux_backfill_days=args.aux_backfill_days,
        keep_raw=args.keep_raw,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
