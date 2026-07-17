"""Deribit 历史辅助：funding 序列拉取（期权全链历史仍依赖落盘 bundle）。"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import pandas as pd

from deribit.rest import DeribitRest

logger = logging.getLogger(__name__)


def fetch_funding_rate_history(
    rest: DeribitRest,
    *,
    instrument: str = "BTC-PERPETUAL",
    start: pd.Timestamp | datetime | None = None,
    end: pd.Timestamp | datetime | None = None,
    count: int = 1000,
) -> pd.Series:
    """拉取 public/get_funding_rate_history，返回日频平均 8h rate。

    Deribit 返回的是区间内采样点的 interest_8h；日频回测取当日样本均值。
    """
    params: dict = {"instrument_name": instrument, "count": int(count)}
    if start is not None:
        ts = pd.Timestamp(start)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        params["start_timestamp"] = int(ts.timestamp() * 1000)
    if end is not None:
        ts = pd.Timestamp(end)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        params["end_timestamp"] = int(ts.timestamp() * 1000)

    raw = rest.public_get("public/get_funding_rate_history", params) or []
    if not raw:
        logger.warning("Deribit funding history 为空: %s", instrument)
        return pd.Series(dtype=float)

    rows: list[tuple[pd.Timestamp, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ms = item.get("timestamp")
        rate = item.get("interest_8h", item.get("interest_1h"))
        if ms is None or rate is None:
            continue
        day = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
        day_ts = pd.Timestamp(day).tz_localize(None).normalize()
        rows.append((day_ts, float(rate)))

    if not rows:
        return pd.Series(dtype=float)
    frame = pd.DataFrame(rows, columns=["date", "rate_8h"]).groupby("date")["rate_8h"].mean()
    return frame.sort_index().astype(float)
