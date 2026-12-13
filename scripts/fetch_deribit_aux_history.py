#!/usr/bin/env python3
"""拉取 Deribit 免费公开历史辅助数据（交割价 delivery_prices.csv + 永续资金费率 funding_8h.csv）。

严格只读：仅调用 Deribit 公开 REST 接口（public/get_delivery_prices、
public/get_funding_rate_history），不传任何凭据、不触碰私有/下单接口。
输出 CSV 列名与索引格式直接对齐 ``data/historical.py::load_bundle``：
  - ``delivery_prices.csv``：日期索引 + ``price`` 列（每日 08:00 UTC 交割 TWAP）
  - ``funding_8h.csv``：日期索引 + ``rate_8h`` 列（UTC 日均 8h funding rate）
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from config.logging_setup import log_setup
from config.paths import OUTPUT_DIR
from data.deribit_history import (
    fetch_delivery_prices,
    fetch_funding_rate_history,
    index_name_for,
)
from deribit.rest import DeribitRest

logger = logging.getLogger(__name__)

DEFAULT_HOST = "https://www.deribit.com"
DEFAULT_OUTPUT_DIR = OUTPUT_DIR / "historical" / "deribit_aux"


def _normalize_daily_series(series: pd.Series) -> pd.Series:
    if series.empty:
        return pd.Series(dtype=float)
    out = series.copy()
    out.index = pd.DatetimeIndex(out.index).tz_localize(None).normalize()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out.astype(float)


def _filter_date_range(
    series: pd.Series,
    *,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> pd.Series:
    if series.empty:
        return series
    out = series
    if start is not None:
        out = out.loc[out.index >= pd.Timestamp(start).tz_localize(None).normalize()]
    if end is not None:
        out = out.loc[out.index <= pd.Timestamp(end).tz_localize(None).normalize()]
    return out


def _write_csv_atomic(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    frame.to_csv(tmp)
    tmp.replace(path)


def export_deribit_aux_history(
    output_dir: Path | str,
    *,
    rest: DeribitRest | None = None,
    host: str = DEFAULT_HOST,
    currency: str = "BTC",
    perp_symbol: str = "BTC-PERPETUAL",
    start: str | pd.Timestamp | datetime = "2021-01-01",
    end: str | pd.Timestamp | datetime | None = None,
    delivery_count: int | None = None,
    chunk_days: int = 30,
) -> dict[str, Any]:
    """拉取并落盘 Deribit 免费交割价与 8h funding 序列。"""
    client = rest or DeribitRest(host=host, testnet=False, api_key="", api_secret="")
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    start_ts = pd.Timestamp(start)
    if start_ts.tzinfo is None:
        start_ts = start_ts.tz_localize("UTC")
    end_ts = pd.Timestamp(end) if end is not None else pd.Timestamp(datetime.now(tz=UTC))
    if end_ts.tzinfo is None:
        # 仅给日期（00:00:00）时覆盖到当日 23:59:59.999 UTC，避免漏掉当日后半天 funding 样本
        if end_ts.hour == 0 and end_ts.minute == 0 and end_ts.second == 0:
            end_ts = end_ts + pd.Timedelta(days=1) - pd.Timedelta(milliseconds=1)
        end_ts = end_ts.tz_localize("UTC")

    idx_name = index_name_for(currency)
    delivery = _normalize_daily_series(
        fetch_delivery_prices(client, index_name=idx_name, count=delivery_count)
    )
    delivery = _filter_date_range(delivery, start=start_ts, end=end_ts)

    funding = _normalize_daily_series(
        fetch_funding_rate_history(
            client,
            instrument=perp_symbol,
            start=start_ts,
            end=end_ts,
            chunk_days=chunk_days,
        )
    )
    funding = _filter_date_range(funding, start=start_ts, end=end_ts)

    delivery_path = out_root / "delivery_prices.csv"
    funding_path = out_root / "funding_8h.csv"
    _write_csv_atomic(delivery.to_frame("price"), delivery_path)
    _write_csv_atomic(funding.to_frame("rate_8h"), funding_path)

    summary = {
        "source": "deribit_public_aux",
        "host": host,
        "currency": currency,
        "index_name": idx_name,
        "perp_symbol": perp_symbol,
        "fetched_at_utc": datetime.now(tz=UTC).isoformat(),
        "delivery_prices": {
            "path": str(delivery_path),
            "rows": len(delivery),
            "start": str(delivery.index[0].date()) if len(delivery) else None,
            "end": str(delivery.index[-1].date()) if len(delivery) else None,
        },
        "funding_8h": {
            "path": str(funding_path),
            "rows": len(funding),
            "start": str(funding.index[0].date()) if len(funding) else None,
            "end": str(funding.index[-1].date()) if len(funding) else None,
        },
    }
    manifest_tmp = out_root / "aux_manifest.yaml.tmp"
    with open(manifest_tmp, "w", encoding="utf-8") as fh:
        yaml.safe_dump(summary, fh, allow_unicode=True, sort_keys=False)
    manifest_tmp.replace(out_root / "aux_manifest.yaml")

    logger.info(
        "已落盘 Deribit 辅助历史 -> %s (delivery=%s 天 [%s..%s], funding=%s 天 [%s..%s])",
        out_root,
        summary["delivery_prices"]["rows"],
        summary["delivery_prices"]["start"],
        summary["delivery_prices"]["end"],
        summary["funding_8h"]["rows"],
        summary["funding_8h"]["start"],
        summary["funding_8h"]["end"],
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="拉取 Deribit 免费公开交割价与永续 funding 历史")
    parser.add_argument("--output-dir", type=str, default=str(DEFAULT_OUTPUT_DIR), help="输出目录")
    parser.add_argument("--host", type=str, default=DEFAULT_HOST, help="Deribit 公开只读 REST 主机")
    parser.add_argument("--currency", type=str, default="BTC", help="币种（默认 BTC）")
    parser.add_argument("--perp-symbol", type=str, default="BTC-PERPETUAL", help="永续合约名")
    parser.add_argument("--start", type=str, default="2021-01-01", help="起始日期 (YYYY-MM-DD, UTC)")
    parser.add_argument("--end", type=str, default="", help="结束日期 (YYYY-MM-DD, UTC；空=当前 UTC)")
    parser.add_argument(
        "--delivery-count",
        type=int,
        default=0,
        help="拉取交割价条数（0=自动翻页拉全量）",
    )
    parser.add_argument("--chunk-days", type=int, default=30, help="funding 分页时间窗（天，须 ≤30）")
    args = parser.parse_args(argv)

    log_setup()
    export_deribit_aux_history(
        args.output_dir,
        host=args.host,
        currency=args.currency,
        perp_symbol=args.perp_symbol,
        start=args.start,
        end=args.end or None,
        delivery_count=None if args.delivery_count <= 0 else args.delivery_count,
        chunk_days=args.chunk_days,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
