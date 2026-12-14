#!/usr/bin/env python3
"""将 Tardis.dev Deribit ``options_chain`` 每日 CSV(.gz) 流式导入为 HistoricalMarketBundle。

核心口径（见 docs/design/historical-options-data.md）：
1. **流式截帧**：逐行读取每日 ``OPTIONS.csv.gz``（tick 级），在决策截止时刻
   （默认 09:00:00 UTC）后带少量容差即提前停止扫描，避免把整日百 MB–GB 级文件读入内存。
2. **合约过滤**：默认仅保留币本位反向合约（如 ``BTC-...``），自动剔除 ``BTC_USDC-...``
   线性合约与 ``ETH-...`` 等其他币种，并过滤 ``expiration <= cutoff`` 的当日已交割合约。
3. **单位归一化**：Tardis ``mark_iv`` / ``bid_iv`` / ``ask_iv`` 为百分数（如 ``65.0``），
   统一 ``/ 100.0`` 转为小数；缺失 ``delta`` 时按 ``black_scholes_delta`` 补算。
4. **决策时刻 spot 对齐**：取 09:00 UTC 最近未到期期限的 ``underlying_price`` 中位数
   作为决策时刻现货参考价（避免远期期货基差污染），写入 ``underlying_close.csv`` 与
   ``OptionQuote.index_price``，并经 ``validate_spot_alignment`` 强校验。
5. **免费辅助数据合并**：支持传入 ``--delivery-csv`` / ``--funding-csv``（如由
   ``scripts/fetch_deribit_aux_history.py`` 拉取的 Deribit 官方免费数据）并入同一 bundle。
6. **数据来源如实标注**：``write_tardis_csv_gz_from_snapshot`` 生成的合成样本逐行在
   ``exchange`` 列写 ``SYNTHETIC_EXCHANGE_TAG``（真实 Tardis 导出恒为交易所名，如 ``deribit``）。
   导入时按行判定来源：合成样本的 bundle ``source`` 自动为 ``synthetic``（回测报告据此标
   ``smoke_test``），真实数据为 ``tardis_options_chain``；manifest 另记 ``data_provenance``。
   同一批输入混有真实与合成数据，或显式把合成样本标成非 smoke 标签，一律拒绝
   （``DataProvenanceError``）。
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

import pandas as pd
import requests

from backtest.metrics import SMOKE_DATA_SOURCES, is_smoke_source
from config.logging_setup import log_setup
from data.historical import (
    HistoricalMarketBundle,
    save_bundle,
    validate_spot_alignment,
)
from models.option_math import black_scholes_delta, years_to_expiry
from models.symbols import OptionChainSnapshot, OptionQuote

logger = logging.getLogger(__name__)

TARDIS_DATASET_URL = (
    "https://datasets.tardis.dev/v1/{exchange}/options_chain/{year}/{month:02d}/{day:02d}/OPTIONS.csv.gz"
)

_DATE_IN_NAME_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


TARDIS_SOURCE_LABEL = "tardis_options_chain"
SYNTHETIC_SOURCE_LABEL = "synthetic"
# 合成样本写入 ``exchange`` 列的来源标记。标记跟着每一行走，文件改名、挪进真实数据目录
# 后导入时仍能识别；真实 Tardis 导出的该列恒为交易所名（``deribit``），不会撞上。
SYNTHETIC_EXCHANGE_TAG = "synthetic"
INPUT_FORMAT = "tardis_options_chain_csv"
PROVENANCE_TARDIS = "tardis"
PROVENANCE_SYNTHETIC = "synthetic"


class TardisDownloadError(RuntimeError):
    """Tardis 数据下载受限或失败（如匿名 IP 触发 429 transfer limit 或需 API Key）。"""


class DataProvenanceError(ValueError):
    """数据来源与标签不符：合成样本被标成真实数据，或真实与合成数据混在同一批输入里。"""


def resolve_source_label(
    synthetic_by_input: list[tuple[str, bool]],
    source_label: str | None = None,
) -> tuple[str, str]:
    """按逐个输入的来源判定 bundle ``source`` 标签，返回 ``(source, data_provenance)``。

    - 真实与合成输入混在一起 → ``DataProvenanceError``（不得合并成同一 bundle）；
    - 未显式给标签 → 真实数据 ``tardis_options_chain``，合成样本 ``synthetic``；
    - 合成样本只能用 smoke 标签（``SMOKE_DATA_SOURCES``），否则 ``DataProvenanceError``：
      非 smoke 标签会让回测报告标 ``research``，把合成结果当成研究结论；
    - 真实数据允许自定义标签（如带区间后缀）；``data_provenance`` 始终如实记录。
    """
    synthetic = [name for name, is_syn in synthetic_by_input if is_syn]
    real = [name for name, is_syn in synthetic_by_input if not is_syn]
    if synthetic and real:
        raise DataProvenanceError(
            f"输入混有 {len(real)} 个真实 Tardis 数据与 {len(synthetic)} 个合成样本"
            f"（合成如 {synthetic[0]}，真实如 {real[0]}），拒绝合并为同一 bundle"
        )
    provenance = PROVENANCE_SYNTHETIC if synthetic else PROVENANCE_TARDIS
    label = (source_label or "").strip()
    if not label:
        return (SYNTHETIC_SOURCE_LABEL if synthetic else TARDIS_SOURCE_LABEL), provenance
    if synthetic and not is_smoke_source(label):
        raise DataProvenanceError(
            f"输入是合成样本（exchange={SYNTHETIC_EXCHANGE_TAG!r}），source 标签只能是 "
            f"{sorted(SMOKE_DATA_SOURCES)} 之一，不能标为 {label!r}"
        )
    return label, provenance


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if val != val:  # NaN
        return None
    return val


def _parse_pos_float(value: str | None) -> float | None:
    val = _parse_float(value)
    if val is None or val <= 0.0:
        return None
    return val


def _parse_iv(value: str | None) -> float | None:
    """Tardis IV 为百分数（65.0 → 0.65）。"""
    val = _parse_pos_float(value)
    return None if val is None else val / 100.0


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return None


def _parse_option_type(raw_type: str | None, symbol: str) -> str | None:
    t = (raw_type or "").strip().lower()
    if t in {"call", "c"}:
        return "C"
    if t in {"put", "p"}:
        return "P"
    parts = symbol.split("-")
    if len(parts) >= 4 and parts[-1].upper() in {"C", "P"}:
        return parts[-1].upper()
    return None


def _is_coin_margined_symbol(symbol: str, currency: str) -> bool:
    """仅匹配币本位期权（如 BTC-28MAR25-90000-C），排除 BTC_USDC-... 线性合约。"""
    parts = symbol.split("-")
    return len(parts) >= 4 and parts[0].upper() == currency.upper()


def infer_date_from_filename(path: Path | str) -> pd.Timestamp | None:
    name = Path(path).name
    match = _DATE_IN_NAME_RE.search(name)
    if not match:
        return None
    try:
        return pd.Timestamp(f"{match.group(1)}-{match.group(2)}-{match.group(3)}")
    except ValueError:
        return None


def _resolve_nearest_expiry_spot(rows_by_symbol: dict[str, dict[str, Any]]) -> float | None:
    """取最近未到期期限的 underlying_price 中位数，逼近 09:00 UTC 现货指数价。"""
    by_expiry: dict[str, list[float]] = {}
    for entry in rows_by_symbol.values():
        up = entry.get("underlying_price")
        if up is not None and up > 0:
            by_expiry.setdefault(entry["expiry_str"], []).append(float(up))
    if not by_expiry:
        return None
    nearest_expiry = min(by_expiry)
    return float(pd.Series(by_expiry[nearest_expiry]).median())


def extract_snapshot_from_stream(
    stream: TextIO,
    *,
    target_date: pd.Timestamp | datetime | str | None = None,
    currency: str = "BTC",
    target_hour_utc: int = 9,
    target_minute_utc: int = 0,
    max_staleness_minutes: int = 540,
    early_stop_grace_seconds: int = 60,
    fallback_spot: float | None = None,
) -> tuple[OptionChainSnapshot, float, dict[str, int]]:
    """从 Tardis options_chain CSV 文本流截取目标时刻（默认 09:00 UTC）横截面快照。

    流式逐行读取：
    - 保留每个符合条件的币本位合约在 ``[cutoff - max_staleness, cutoff]`` 内的最新报价；
    - 跳过已交割合约（``expiration <= cutoff``）；
    - 当 ``local_timestamp``（缺省用 ``timestamp``）超过 ``cutoff + grace`` 时提前停止扫描。
    """
    reader = csv.DictReader(stream)
    cutoff_dt: datetime | None = None
    cutoff_us: int | None = None
    min_ts_us: int | None = None
    stop_us: int | None = None

    def _init_cutoff(day_ts: pd.Timestamp) -> None:
        nonlocal cutoff_dt, cutoff_us, min_ts_us, stop_us
        norm = day_ts.tz_localize(None).normalize()
        cutoff_dt = datetime(
            norm.year, norm.month, norm.day, int(target_hour_utc), int(target_minute_utc), tzinfo=UTC
        )
        cutoff_us = int(cutoff_dt.timestamp() * 1_000_000)
        min_ts_us = cutoff_us - int(max_staleness_minutes) * 60 * 1_000_000
        stop_us = cutoff_us + int(early_stop_grace_seconds) * 1_000_000

    if target_date is not None:
        _init_cutoff(pd.Timestamp(target_date))

    latest_by_symbol: dict[str, dict[str, Any]] = {}
    stats = {"rows_scanned": 0, "rows_matched": 0, "stopped_early": 0, "synthetic_rows": 0, "synthetic": 0}

    for row in reader:
        stats["rows_scanned"] += 1
        if (row.get("exchange") or "").strip().lower() == SYNTHETIC_EXCHANGE_TAG:
            stats["synthetic_rows"] += 1
        ts_us = _parse_int(row.get("timestamp"))
        if ts_us is None:
            continue
        local_us = _parse_int(row.get("local_timestamp")) or ts_us

        if cutoff_us is None:
            first_dt = datetime.fromtimestamp(ts_us / 1_000_000.0, tz=UTC)
            _init_cutoff(pd.Timestamp(first_dt.date()))

        assert cutoff_us is not None and min_ts_us is not None and stop_us is not None and cutoff_dt is not None

        if local_us > stop_us:
            stats["stopped_early"] = 1
            break
        if ts_us > cutoff_us or ts_us < min_ts_us:
            continue

        symbol = (row.get("symbol") or "").strip().upper()
        if not symbol or not _is_coin_margined_symbol(symbol, currency):
            continue

        exp_us = _parse_int(row.get("expiration"))
        if exp_us is None or exp_us <= cutoff_us:
            continue

        strike = _parse_pos_float(row.get("strike_price"))
        opt_type = _parse_option_type(row.get("type"), symbol)
        if strike is None or opt_type is None:
            continue

        prev = latest_by_symbol.get(symbol)
        if prev is not None and prev["ts_us"] > ts_us:
            continue

        exp_dt = datetime.fromtimestamp(exp_us / 1_000_000.0, tz=UTC)
        latest_by_symbol[symbol] = {
            "ts_us": ts_us,
            "symbol": symbol,
            "expiry_str": exp_dt.strftime("%Y%m%d"),
            "expiration_timestamp": exp_dt,
            "strike": strike,
            "option_type": opt_type,
            "bid_price": _parse_pos_float(row.get("bid_price")),
            "ask_price": _parse_pos_float(row.get("ask_price")),
            "bid_size": _parse_pos_float(row.get("bid_amount")),
            "ask_size": _parse_pos_float(row.get("ask_amount")),
            "last_price": _parse_pos_float(row.get("last_price")),
            "mark_price": _parse_pos_float(row.get("mark_price")),
            "mark_iv": _parse_iv(row.get("mark_iv")),
            "bid_iv": _parse_iv(row.get("bid_iv")),
            "ask_iv": _parse_iv(row.get("ask_iv")),
            "open_interest": _parse_float(row.get("open_interest")),
            "underlying_price": _parse_pos_float(row.get("underlying_price")),
            "delta": _parse_float(row.get("delta")),
            "gamma": _parse_float(row.get("gamma")),
            "vega": _parse_float(row.get("vega")),
            "theta": _parse_float(row.get("theta")),
        }
        stats["rows_matched"] += 1

    if 0 < stats["synthetic_rows"] < stats["rows_scanned"]:
        day_hint = cutoff_dt.date() if cutoff_dt is not None else "?"
        raise DataProvenanceError(
            f"{day_hint} 的数据混有 {stats['synthetic_rows']}/{stats['rows_scanned']} 行合成标记"
            f"（exchange={SYNTHETIC_EXCHANGE_TAG!r}），真实与合成数据不得出现在同一文件"
        )
    stats["synthetic"] = int(stats["synthetic_rows"] > 0)

    if cutoff_dt is None or not latest_by_symbol:
        raise ValueError(f"流中未提取到有效 {currency} 期权横截面（scanned={stats['rows_scanned']}）")

    spot = _resolve_nearest_expiry_spot(latest_by_symbol)
    if spot is None or spot <= 0:
        spot = fallback_spot
    if spot is None or spot <= 0:
        raise ValueError(f"{cutoff_dt.date()} 缺少有效 underlying_price 与回退 spot")

    quotes: list[OptionQuote] = []
    for entry in latest_by_symbol.values():
        mark_iv = entry["mark_iv"]
        delta = entry["delta"]
        forward_or_spot = entry["underlying_price"] or spot
        if delta is None and mark_iv is not None and forward_or_spot > 0:
            delta = black_scholes_delta(
                forward_or_spot,
                entry["strike"],
                max(years_to_expiry(entry["expiry_str"], cutoff_dt), 1.0 / 365.0),
                mark_iv,
                entry["option_type"],
            )
        quotes.append(
            OptionQuote(
                raw_symbol=entry["symbol"],
                underlying=currency.upper(),
                expiry_str=entry["expiry_str"],
                strike=entry["strike"],
                option_type=entry["option_type"],
                bid_price=entry["bid_price"],
                ask_price=entry["ask_price"],
                bid_size=entry["bid_size"],
                ask_size=entry["ask_size"],
                last_price=entry["last_price"],
                mark_price=entry["mark_price"],
                mark_iv=mark_iv,
                bid_iv=entry["bid_iv"],
                ask_iv=entry["ask_iv"],
                delta=delta,
                gamma=entry["gamma"],
                vega=entry["vega"],
                theta=entry["theta"],
                # 统一填决策时刻现货参考价，避免远期期货基差污染 validate_spot_alignment
                index_price=float(spot),
                open_interest=entry["open_interest"],
                timestamp=cutoff_dt,
                expiration_timestamp=entry["expiration_timestamp"],
            )
        )

    quotes.sort(key=lambda q: (q.expiry_str, q.strike, q.option_type))
    snap = OptionChainSnapshot(
        exchange="Deribit",
        underlying=currency.upper(),
        timestamp=cutoff_dt,
        quotes=quotes,
        raw=None,
    )
    return snap, float(spot), stats


def extract_snapshot_from_file(
    path: Path | str,
    *,
    currency: str = "BTC",
    target_hour_utc: int = 9,
    target_minute_utc: int = 0,
    max_staleness_minutes: int = 540,
    fallback_spot: float | None = None,
) -> tuple[OptionChainSnapshot, float, dict[str, int]]:
    file_path = Path(path)
    target_date = infer_date_from_filename(file_path)
    if file_path.suffix == ".gz":
        with gzip.open(file_path, "rt", encoding="utf-8", newline="") as fh:
            return extract_snapshot_from_stream(
                fh,
                target_date=target_date,
                currency=currency,
                target_hour_utc=target_hour_utc,
                target_minute_utc=target_minute_utc,
                max_staleness_minutes=max_staleness_minutes,
                fallback_spot=fallback_spot,
            )
    with open(file_path, encoding="utf-8", newline="") as fh:
        return extract_snapshot_from_stream(
            fh,
            target_date=target_date,
            currency=currency,
            target_hour_utc=target_hour_utc,
            target_minute_utc=target_minute_utc,
            max_staleness_minutes=max_staleness_minutes,
            fallback_spot=fallback_spot,
        )


def stream_extract_tardis_day(
    date_str: str,
    *,
    exchange: str = "deribit",
    currency: str = "BTC",
    target_hour_utc: int = 9,
    target_minute_utc: int = 0,
    max_staleness_minutes: int = 540,
    api_key: str = "",
    timeout: float = 30.0,
    fallback_spot: float | None = None,
) -> tuple[OptionChainSnapshot, float, dict[str, int]]:
    """直接流式下载单日 Tardis ``OPTIONS.csv.gz`` 并截帧（截到 09:00 UTC 即断开连接）。"""
    day = pd.Timestamp(date_str)
    url = TARDIS_DATASET_URL.format(exchange=exchange, year=day.year, month=day.month, day=day.day)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    resp = requests.get(url, headers=headers, stream=True, timeout=timeout)
    try:
        if resp.status_code != 200:
            body_preview = resp.text[:240].strip()
            raise TardisDownloadError(
                f"Tardis 下载失败 ({date_str}, HTTP {resp.status_code}): {body_preview}"
            )
        resp.raw.decode_content = False
        with gzip.GzipFile(fileobj=resp.raw) as gz_fh:
            text_stream = io.TextIOWrapper(gz_fh, encoding="utf-8", newline="")
            return extract_snapshot_from_stream(
                text_stream,
                target_date=day,
                currency=currency,
                target_hour_utc=target_hour_utc,
                target_minute_utc=target_minute_utc,
                max_staleness_minutes=max_staleness_minutes,
                fallback_spot=fallback_spot,
            )
    finally:
        resp.close()


def _load_optional_series(path: Path | str | None, preferred_col: str) -> pd.Series:
    if not path:
        return pd.Series(dtype=float)
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"辅助数据文件不存在: {p}")
    frame = pd.read_csv(p, index_col=0, parse_dates=True)
    if frame.empty:
        return pd.Series(dtype=float)
    col = preferred_col if preferred_col in frame.columns else frame.columns[0]
    series = frame[col].astype(float)
    series.index = pd.DatetimeIndex(series.index).tz_localize(None).normalize()
    return series[~series.index.duplicated(keep="last")].sort_index()


def discover_tardis_files(input_dir: Path | str, *, exclude: set[Path] | None = None) -> list[Path]:
    root = Path(input_dir)
    if root.is_file():
        return [root]
    excluded = {p.resolve() for p in (exclude or set())}
    files = sorted(
        p for p in root.iterdir()
        if p.is_file()
        and not p.name.startswith((".", "_"))
        and (p.name.endswith(".csv.gz") or p.name.endswith(".csv"))
        and p.resolve() not in excluded
    )
    return files


def import_tardis_bundle(
    input_files: list[Path | str],
    output_dir: Path | str,
    *,
    currency: str = "BTC",
    target_hour_utc: int = 9,
    target_minute_utc: int = 0,
    max_staleness_minutes: int = 540,
    delivery_csv: Path | str | None = None,
    funding_csv: Path | str | None = None,
    source_label: str | None = None,
    spot_median_tol: float = 0.01,
    spot_max_tol: float = 0.08,
) -> dict[str, Any]:
    """将多日 Tardis options_chain CSV(.gz) 导入并落盘为项目 HistoricalMarketBundle。

    ``source_label`` 缺省时按数据来源自动标注（见 ``resolve_source_label``）。
    """
    if not input_files:
        raise ValueError("input_files 不能为空")

    delivery = _load_optional_series(delivery_csv, "price")
    funding = _load_optional_series(funding_csv, "rate_8h")

    extracted: list[tuple[str, OptionChainSnapshot, float, dict[str, int]]] = []
    for item in sorted(Path(p) for p in input_files):
        inferred = infer_date_from_filename(item)
        fallback = float(delivery.loc[inferred]) if inferred is not None and inferred in delivery.index else None
        snap, spot, stats = extract_snapshot_from_file(
            item,
            currency=currency,
            target_hour_utc=target_hour_utc,
            target_minute_utc=target_minute_utc,
            max_staleness_minutes=max_staleness_minutes,
            fallback_spot=fallback,
        )
        extracted.append((item.name, snap, spot, stats))

    return _save_extracted_bundle(
        extracted,
        output_dir,
        currency=currency,
        target_hour_utc=target_hour_utc,
        target_minute_utc=target_minute_utc,
        delivery=delivery,
        funding=funding,
        source_label=source_label,
        spot_median_tol=spot_median_tol,
        spot_max_tol=spot_max_tol,
    )


def _save_extracted_bundle(
    extracted: list[tuple[str, OptionChainSnapshot, float, dict[str, int]]],
    output_dir: Path | str,
    *,
    currency: str,
    target_hour_utc: int,
    target_minute_utc: int,
    delivery: pd.Series,
    funding: pd.Series,
    source_label: str | None,
    spot_median_tol: float = 0.01,
    spot_max_tol: float = 0.08,
) -> dict[str, Any]:
    """本地文件与 ``--dates`` 在线下载共用：判定来源 → 组装 bundle → 校验 spot → 落盘。"""
    # 先判来源再做任何落盘，混合 / 误标的输入不会留下半成品 bundle
    source, provenance = resolve_source_label(
        [(name, bool(stats.get("synthetic", 0))) for name, _snap, _spot, stats in extracted],
        source_label,
    )

    by_day: dict[pd.Timestamp, tuple[OptionChainSnapshot, float]] = {}
    total_scanned = 0
    early_stopped_days = 0
    for _name, snap, spot, stats in extracted:
        day = pd.Timestamp(snap.timestamp).tz_localize(None).normalize()
        by_day[day] = (snap, spot)
        total_scanned += stats["rows_scanned"]
        early_stopped_days += stats["stopped_early"]

    ordered_days = sorted(by_day)
    snapshots = [by_day[d][0] for d in ordered_days]
    underlying_close = pd.DataFrame(
        {currency.upper(): [by_day[d][1] for d in ordered_days]},
        index=pd.DatetimeIndex(ordered_days),
    )

    if not delivery.empty:
        # 保留 [start, end] 区间内全部交割价（含快照缺口日），避免次日补结算时丢交割价
        delivery = delivery.loc[
            (delivery.index >= ordered_days[0]) & (delivery.index <= ordered_days[-1])
        ].dropna()
    if not funding.empty:
        funding = funding.reindex(underlying_close.index).dropna()

    bundle = HistoricalMarketBundle(
        underlying_close=underlying_close,
        snapshots=snapshots,
        funding_8h=funding,
        delivery_prices=delivery,
        source=source,
        metadata={
            "data_provenance": provenance,
            "input_format": INPUT_FORMAT,
            "n_input_files": len(extracted),
            "currency": currency.upper(),
            "target_hour_utc": int(target_hour_utc),
            "target_minute_utc": int(target_minute_utc),
            "imported_at_utc": datetime.now(tz=UTC).isoformat(),
            "start_date": str(ordered_days[0].date()),
            "end_date": str(ordered_days[-1].date()),
            "rows_scanned": total_scanned,
            "early_stopped_days": early_stopped_days,
        },
    )
    alignment = validate_spot_alignment(bundle, median_tol=spot_median_tol, max_tol=spot_max_tol)
    out_root = save_bundle(bundle, output_dir)

    summary = {
        "bundle_dir": str(out_root),
        "source": source,
        "data_provenance": provenance,
        "n_days": len(ordered_days),
        "start_date": str(ordered_days[0].date()),
        "end_date": str(ordered_days[-1].date()),
        "avg_quotes": sum(len(s.quotes) for s in snapshots) / len(snapshots),
        "has_delivery_prices": not delivery.empty,
        "has_funding_8h": not funding.empty,
        "rows_scanned": total_scanned,
        "early_stopped_days": early_stopped_days,
        "spot_alignment": alignment,
    }
    logger.info(
        "Tardis 导入完成 -> %s | source=%s (%s) | %s 天 [%s..%s], 日均 %.0f 合约, delivery=%s, funding=%s, spot偏差 med=%.3f%%",
        out_root,
        source,
        provenance,
        summary["n_days"],
        summary["start_date"],
        summary["end_date"],
        summary["avg_quotes"],
        summary["has_delivery_prices"],
        summary["has_funding_8h"],
        100.0 * alignment["median"],
    )
    if provenance == PROVENANCE_SYNTHETIC:
        logger.warning("输入为合成样本，bundle 标为 %r：回测结果只是 smoke test，不作收益结论", source)
    return summary


def write_tardis_csv_gz_from_snapshot(
    snap: OptionChainSnapshot,
    out_path: Path | str,
    *,
    spot_override: float | None = None,
    include_noise_rows: bool = True,
) -> Path:
    """将 OptionChainSnapshot 序列化为与 Tardis ``options_chain`` 同构的 ``.csv.gz``（测试/smoke 用）。

    包含微秒时间戳、百分数 IV（×100）、早于截帧时刻的过期合约、非 BTC/线性合约噪声行，
    以及 09:05 UTC 截帧后更新行（用于验证流式提前停止）。

    每一行的 ``exchange`` 列都写 ``SYNTHETIC_EXCHANGE_TAG`` 作来源标记：导入后 bundle 自动
    标 ``source: synthetic`` / ``data_provenance: synthetic``，不会被当成真实 Tardis 数据，
    也不能与真实文件混在同一批导入（见 ``resolve_source_label``）。
    """
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    snap_dt = pd.Timestamp(snap.timestamp)
    snap_dt = snap_dt.tz_localize("UTC") if snap_dt.tzinfo is None else snap_dt.tz_convert("UTC")
    base_dt = snap_dt.to_pydatetime()
    ts_us = int(base_dt.timestamp() * 1_000_000)

    fieldnames = [
        "exchange",
        "symbol",
        "timestamp",
        "local_timestamp",
        "type",
        "strike_price",
        "expiration",
        "open_interest",
        "last_price",
        "bid_price",
        "bid_amount",
        "bid_iv",
        "ask_price",
        "ask_amount",
        "ask_iv",
        "mark_price",
        "mark_iv",
        "underlying_index",
        "underlying_price",
        "delta",
        "gamma",
        "vega",
        "theta",
        "rho",
    ]
    rows: list[dict[str, Any]] = []
    if include_noise_rows and snap.quotes:
        # 1) 08:00 UTC 已交割合约（须被过滤）
        exp_past = datetime(base_dt.year, base_dt.month, base_dt.day, 8, 0, tzinfo=UTC)
        rows.append({
            "exchange": SYNTHETIC_EXCHANGE_TAG,
            "symbol": f"BTC-{base_dt.strftime('%d%b%y').upper()}-90000-C",
            "timestamp": ts_us - 3_600_000_000,
            "local_timestamp": ts_us - 3_600_000_000,
            "type": "call",
            "strike_price": 90000.0,
            "expiration": int(exp_past.timestamp() * 1_000_000),
            "mark_price": 0.001,
            "mark_iv": 50.0,
            "underlying_price": spot_override or snap.quotes[0].index_price or 90000.0,
        })
        # 2) 非目标币种与线性 USDC 合约（须被过滤）
        future_exp_us = int((base_dt + timedelta(days=7)).timestamp() * 1_000_000)
        for noisy_sym in ("ETH-28MAR26-3000-C", "BTC_USDC-28MAR26-90000-C"):
            rows.append({
                "exchange": SYNTHETIC_EXCHANGE_TAG,
                "symbol": noisy_sym,
                "timestamp": ts_us - 60_000_000,
                "local_timestamp": ts_us - 60_000_000,
                "type": "call",
                "strike_price": 90000.0,
                "expiration": future_exp_us,
                "mark_price": 0.02,
                "mark_iv": 60.0,
                "underlying_price": 90000.0,
            })

    for q in snap.quotes:
        exp_us = int(q.expiration_utc.timestamp() * 1_000_000)
        up = spot_override if spot_override is not None else q.index_price
        rows.append({
            "exchange": SYNTHETIC_EXCHANGE_TAG,
            "symbol": q.raw_symbol,
            "timestamp": ts_us - 5_000_000,
            "local_timestamp": ts_us - 4_000_000,
            "type": "call" if q.option_type.upper() == "C" else "put",
            "strike_price": q.strike,
            "expiration": exp_us,
            "open_interest": "" if q.open_interest is None else q.open_interest,
            "last_price": "" if q.last_price is None else q.last_price,
            "bid_price": "" if q.bid_price is None else q.bid_price,
            "bid_amount": "" if q.bid_size is None else q.bid_size,
            "bid_iv": "" if q.bid_iv is None else round(q.bid_iv * 100.0, 4),
            "ask_price": "" if q.ask_price is None else q.ask_price,
            "ask_amount": "" if q.ask_size is None else q.ask_size,
            "ask_iv": "" if q.ask_iv is None else round(q.ask_iv * 100.0, 4),
            "mark_price": "" if q.mark_price is None else q.mark_price,
            "mark_iv": "" if q.mark_iv is None else round(q.mark_iv * 100.0, 4),
            "underlying_index": f"SYN.{q.underlying}-{q.expiry_str}",
            "underlying_price": "" if up is None else up,
            "delta": "" if q.delta is None else q.delta,
            "gamma": "" if q.gamma is None else q.gamma,
            "vega": "" if q.vega is None else q.vega,
            "theta": "" if q.theta is None else q.theta,
            "rho": "",
        })

    if include_noise_rows and snap.quotes:
        # 3) 09:05 UTC 截帧后数据（流式扫描须提前终止且不把该行混入 09:00 快照）
        q0 = snap.quotes[0]
        rows.append({
            "exchange": SYNTHETIC_EXCHANGE_TAG,
            "symbol": q0.raw_symbol,
            "timestamp": ts_us + 300_000_000,
            "local_timestamp": ts_us + 300_000_000,
            "type": "call" if q0.option_type.upper() == "C" else "put",
            "strike_price": q0.strike,
            "expiration": int(q0.expiration_utc.timestamp() * 1_000_000),
            "mark_price": 0.9999,
            "mark_iv": 999.0,
            "underlying_price": 999999.0,
        })

    rows.sort(key=lambda r: int(r["local_timestamp"]))
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 Tardis options_chain CSV(.gz) 导入为 HistoricalMarketBundle")
    parser.add_argument("--input-dir", type=str, default="", help="包含每日 Tardis .csv/.csv.gz 文件的目录")
    parser.add_argument("--input-files", nargs="*", default=[], help="显式指定 Tardis CSV(.gz) 文件路径")
    parser.add_argument("--dates", nargs="*", default=[], help="在线流式下载指定日期 (YYYY-MM-DD，每月 1 日免费但受匿名流量限额约束)")
    parser.add_argument("--output-dir", type=str, required=True, help="输出 HistoricalMarketBundle 目录")
    parser.add_argument("--currency", type=str, default="BTC", help="目标币本位币种（默认 BTC）")
    parser.add_argument("--target-hour-utc", type=int, default=9, help="截帧时刻（UTC 小时，默认 9）")
    parser.add_argument("--target-minute-utc", type=int, default=0, help="截帧时刻（UTC 分钟，默认 0）")
    parser.add_argument("--max-staleness-minutes", type=int, default=540, help="单合约报价最大陈旧分钟数（默认 540 = 当日 00:00 起）")
    parser.add_argument("--delivery-csv", type=str, default="", help="可选：Deribit 交割价 CSV（date,price）")
    parser.add_argument("--funding-csv", type=str, default="", help="可选：Deribit 8h funding CSV（date,rate_8h）")
    parser.add_argument(
        "--source-label",
        type=str,
        default="",
        help="写入 manifest 的 source 标签（默认按数据来源自动标注：真实 tardis_options_chain / 合成 synthetic；合成样本只能用 smoke 标签）",
    )
    parser.add_argument("--api-key", type=str, default="", help="可选 Tardis API Key（也可通过 TARDIS_API_KEY 传入）")
    args = parser.parse_args(argv)

    log_setup()

    if args.dates:
        delivery = _load_optional_series(args.delivery_csv or None, "price")
        funding = _load_optional_series(args.funding_csv or None, "rate_8h")
        api_key = args.api_key or os.environ.get("TARDIS_API_KEY", "")
        extracted: list[tuple[str, OptionChainSnapshot, float, dict[str, int]]] = []
        for d in args.dates:
            day_ts = pd.Timestamp(d).tz_localize(None).normalize()
            fallback = float(delivery.loc[day_ts]) if day_ts in delivery.index else None
            snap, spot, stats = stream_extract_tardis_day(
                d,
                currency=args.currency,
                target_hour_utc=args.target_hour_utc,
                target_minute_utc=args.target_minute_utc,
                max_staleness_minutes=args.max_staleness_minutes,
                api_key=api_key,
                fallback_spot=fallback,
            )
            extracted.append((f"tardis:{d}", snap, spot, stats))
        _save_extracted_bundle(
            extracted,
            args.output_dir,
            currency=args.currency,
            target_hour_utc=args.target_hour_utc,
            target_minute_utc=args.target_minute_utc,
            delivery=delivery,
            funding=funding,
            source_label=args.source_label or None,
        )
        return 0

    exclude_paths = {Path(p) for p in (args.delivery_csv, args.funding_csv) if p}
    files: list[Path | str] = []
    if args.input_dir:
        files.extend(discover_tardis_files(args.input_dir, exclude=exclude_paths))
    if args.input_files:
        files.extend(args.input_files)
    if not files:
        raise SystemExit("请提供 --input-dir、--input-files 或 --dates")

    import_tardis_bundle(
        files,
        args.output_dir,
        currency=args.currency,
        target_hour_utc=args.target_hour_utc,
        target_minute_utc=args.target_minute_utc,
        max_staleness_minutes=args.max_staleness_minutes,
        delivery_csv=args.delivery_csv or None,
        funding_csv=args.funding_csv or None,
        source_label=args.source_label or None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
