"""Deribit 历史辅助：funding / 交割价 / DVOL 序列拉取（期权全链历史仍依赖落盘 bundle）。

交割价与 DVOL 回填（硬伤审查 #6/#7）：实盘 cache 此前只有「自己跑过的那些天」的
快照——IV rank 需要 iv_rank_window 天历史，新部署的前几周 rank 全为 NaN（卖单门控
fail-closed，策略不开仓）；趋势/regime 判断也缺价格历史；到期结算只能用决策时 spot
近似交割价。三者均可从 Deribit 公共接口补齐。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pandas as pd

from deribit.rest import DeribitRest

logger = logging.getLogger(__name__)


_MS_PER_DAY = 86_400_000


def _to_utc_ms(value: pd.Timestamp | datetime) -> int:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.timestamp() * 1000)


def _collect_funding_samples(raw: list, samples: dict[int, float]) -> None:
    for item in raw:
        if not isinstance(item, dict):
            continue
        ms = item.get("timestamp")
        rate = item.get("interest_8h", item.get("interest_1h"))
        if ms is None or rate is None:
            continue
        try:
            ts_ms = int(float(ms))
            rate_val = float(rate)
        except (TypeError, ValueError):
            continue
        samples[ts_ms] = rate_val


def fetch_funding_rate_history(
    rest: DeribitRest,
    *,
    instrument: str = "BTC-PERPETUAL",
    start: pd.Timestamp | datetime | None = None,
    end: pd.Timestamp | datetime | None = None,
    count: int = 1000,
    chunk_days: int = 30,
) -> pd.Series:
    """拉取 public/get_funding_rate_history，返回日频平均 8h rate。

    Deribit 按小时返回区间内采样点的 interest_8h，单次请求实测最多返回 1 个月
    （744 条，超长跨度会被截断为尾部 1 个月）。当提供 ``start`` 时，按
    ``chunk_days``（默认 30 天 = 720 小时 < 744 上限）分窗拉取并按毫秒时间戳
    去重，再聚合为 UTC 日均值。
    """
    if int(chunk_days) < 1:
        raise ValueError("chunk_days 必须 ≥ 1")

    samples: dict[int, float] = {}
    if start is not None:
        start_ms = _to_utc_ms(start)
        end_ms = _to_utc_ms(end) if end is not None else int(datetime.now(tz=UTC).timestamp() * 1000)
        if end_ms < start_ms:
            return pd.Series(dtype=float, name="rate_8h")
        chunk_ms = int(chunk_days) * _MS_PER_DAY
        cursor = start_ms
        while cursor <= end_ms:
            window_end = min(cursor + chunk_ms, end_ms)
            raw = rest.public_get(
                "public/get_funding_rate_history",
                {
                    "instrument_name": instrument,
                    "start_timestamp": cursor,
                    "end_timestamp": window_end,
                    "count": int(count),
                },
            ) or []
            if isinstance(raw, list):
                _collect_funding_samples(raw, samples)
            if window_end >= end_ms:
                break
            cursor = window_end
    else:
        params: dict = {"instrument_name": instrument, "count": int(count)}
        if end is not None:
            params["end_timestamp"] = _to_utc_ms(end)
        raw = rest.public_get("public/get_funding_rate_history", params) or []
        if isinstance(raw, list):
            _collect_funding_samples(raw, samples)

    if not samples:
        logger.warning("Deribit funding history 为空: %s", instrument)
        return pd.Series(dtype=float, name="rate_8h")

    rows: list[tuple[pd.Timestamp, float]] = []
    for ts_ms, rate_val in sorted(samples.items()):
        day = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
        day_ts = pd.Timestamp(day).tz_localize(None).normalize()
        rows.append((day_ts, rate_val))

    frame = pd.DataFrame(rows, columns=["date", "rate_8h"]).groupby("date")["rate_8h"].mean()
    return frame.sort_index().astype(float)


# 币种 → Deribit 指数名（get_index_price / get_delivery_prices 共用）
_INDEX_NAMES = {"BTC": "btc_usd", "ETH": "eth_usd", "BTC_USDC": "btc_usdc", "ETH_USDC": "eth_usdc"}


def index_name_for(currency: str) -> str:
    return _INDEX_NAMES.get(currency, currency.lower())


_DELIVERY_PAGE_SIZE = 100


def fetch_delivery_prices(
    rest: DeribitRest,
    *,
    index_name: str = "btc_usd",
    count: int | None = 120,
) -> pd.Series:
    """public/get_delivery_prices → 日频交割价（每日 08:00 UTC 指数 30 分钟 TWAP）。

    Deribit 该接口单页上限为 100 条（传更大 ``count`` 仍只返回 100 条），因此按
    ``_DELIVERY_PAGE_SIZE=100`` + ``offset`` 翻页，并结合 ``records_total`` 终止。
    ``count=None`` 时拉取全部可用历史。
    返回按日期升序的 Series（索引为 tz-naive 午夜）。同一序列两用：期权到期
    现金结算价（per-expiry，见 models.option_math.resolve_settlement_price），
    以及实盘 cache 的价格历史回填。
    """
    rows: list[tuple[pd.Timestamp, float]] = []
    offset = 0
    remaining: int | None = None if count is None else max(int(count), 0)
    max_pages = 100  # 100 * 100 = 10,000 天 ≈ 27 年，防止服务端异常死循环
    for _ in range(max_pages):
        if remaining is not None and remaining <= 0:
            break
        batch = _DELIVERY_PAGE_SIZE if remaining is None else min(remaining, _DELIVERY_PAGE_SIZE)
        raw = rest.public_get(
            "public/get_delivery_prices",
            {"index_name": index_name, "offset": offset, "count": batch},
        ) or {}
        data = raw.get("data") if isinstance(raw, dict) else None
        if not data:
            break
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                day = pd.Timestamp(str(item["date"])).normalize()
                price = float(item["delivery_price"])
            except (KeyError, TypeError, ValueError):
                continue
            if price > 0:
                rows.append((day, price))
        offset += len(data)
        if remaining is not None:
            remaining -= len(data)
        records_total = raw.get("records_total") if isinstance(raw, dict) else None
        if records_total is not None and offset >= int(records_total):
            break
        if len(data) < batch and records_total is None:
            break
    if not rows:
        logger.warning("Deribit 交割价历史为空: %s", index_name)
        return pd.Series(dtype=float, name="delivery_price")
    series = pd.Series(dict(rows), name="delivery_price").sort_index()
    series.index.name = "date"
    return series[~series.index.duplicated(keep="last")].astype(float)


def fetch_dvol_history(
    rest: DeribitRest,
    *,
    currency: str = "BTC",
    start: pd.Timestamp | datetime,
    end: pd.Timestamp | datetime,
) -> pd.Series:
    """public/get_volatility_index_data（DVOL，30 天常数期限隐含波动率指数）→ 日收盘（小数）。

    DVOL 只有 BTC / ETH；BTC_USDC 等线性币种取其基础币。分页按 continuation 推进。
    """
    base = currency.split("_")[0].upper()
    start_ms, end_ms = _to_utc_ms(start), _to_utc_ms(end)
    points: dict[pd.Timestamp, float] = {}
    for _ in range(20):  # 1D 分辨率每页约 1000 点，20 页足够数十年
        raw = rest.public_get(
            "public/get_volatility_index_data",
            {"currency": base, "start_timestamp": start_ms, "end_timestamp": end_ms, "resolution": "1D"},
        ) or {}
        data = raw.get("data") if isinstance(raw, dict) else None
        for row in data or []:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            day = pd.Timestamp(datetime.fromtimestamp(float(row[0]) / 1000.0, tz=UTC)).tz_localize(None).normalize()
            close = float(row[4])
            if close > 0:
                points[day] = close / 100.0
        continuation = raw.get("continuation") if isinstance(raw, dict) else None
        if not continuation or not data:
            break
        # continuation 是下一页的 end_timestamp（向更早翻页）
        if int(continuation) <= start_ms:
            break
        end_ms = int(continuation)
    if not points:
        logger.warning("Deribit DVOL 历史为空: %s", base)
        return pd.Series(dtype=float, name="dvol")
    return pd.Series(points, name="dvol").sort_index().astype(float)
