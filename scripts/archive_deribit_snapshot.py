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
- **幂等增量**：每日落盘独立快照 ``daily/YYYY-MM-DD.pkl``（及同名 ``.json`` 记录抓取时刻与
  spot），并合并更新顶层 ``HistoricalMarketBundle``；同日重跑覆盖当日快照而不重复。
- **完整性**（审计 B-20）：聚合包经 ``save_bundle`` 分代写入；已有包须能完整加载（半写/
  校验和不符即退出码 3，不再当空目录重新初始化），且来源、币种、主机须与本次一致才合并。
  ``--rebuild-from-daily`` 离线从 daily 单日文件重建聚合包（不联网）。
"""

from __future__ import annotations

import argparse
import json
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
    BundleIntegrityError,
    HistoricalMarketBundle,
    bundle_exists,
    load_bundle,
    read_series_csv,
    save_bundle,
    select_decision_capture,
    snapshot_capture_ts,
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
ARCHIVE_SOURCE = "deribit_public_archive"
EXIT_INTEGRITY = 3  # 聚合包损坏/混源：重试无用，需人工 --rebuild-from-daily 或换目录


class ArchiveMismatchError(ValueError):
    """既有数据包与本次归档的来源 / 币种 / 主机不一致（审计 B-20：禁止混源后重标来源）。"""


def _check_existing_archive(existing: HistoricalMarketBundle, root: Path, *, currency: str, host: str, perp_symbol: str) -> None:
    problems = []
    if existing.source != ARCHIVE_SOURCE:
        problems.append(f"source={existing.source!r}（应为 {ARCHIVE_SOURCE!r}）")
    meta = existing.metadata
    for key, want in (("currency", currency), ("host", host), ("perp_symbol", perp_symbol)):
        have = meta.get(key)
        if have is None:
            problems.append(f"manifest 缺少 {key}")
        elif str(have) != want:
            problems.append(f"{key}={have!r}（本次 {want!r}）")
    columns = existing.underlying_close.columns.tolist()
    if columns != [currency]:
        problems.append(f"underlying_close 列 {columns}（本次 {currency}）")
    other = sorted({s.underlying for s in existing.snapshots if s.underlying != currency})
    if other:
        problems.append(f"快照含其他标的 {other}")
    if problems:
        raise ArchiveMismatchError(
            f"{root} 不是同源的 Deribit 公开归档（{'; '.join(problems)}）：拒绝合并以免混合历史被重标为 {ARCHIVE_SOURCE}。"
            "请换一个归档目录"
        )


def _daily_sidecar(daily_path: Path) -> Path:
    return daily_path.with_suffix(".json")


def rebuild_bundle_from_daily(
    archive_dir: Path | str,
    *,
    currency: str = "BTC",
    host: str = DEFAULT_HOST,
    perp_symbol: str = "BTC-PERPETUAL",
) -> HistoricalMarketBundle:
    """从 ``daily/YYYY-MM-DD.pkl`` 重建聚合包（审计 B-20：聚合包半写/损坏后的恢复入口，不联网）。

    收盘价优先取同名 ``.json`` 里记录的 spot（抓取时刻须与快照一致），否则回退快照
    index_price 中位数（与抓取时 get_index_price 失败的回退同口径，并在 metadata 中列出）。
    funding / delivery 尽力从包目录里仍可读的 CSV 保留，读不出则置空（下次归档按
    --aux-backfill-days 补拉近期部分）。
    """
    root = Path(archive_dir)
    paths = sorted((root / "daily").glob("????-??-??.pkl"))
    if not paths:
        raise RuntimeError(f"{root}/daily 下没有单日快照，无法重建")
    snapshots: list[OptionChainSnapshot] = []
    closes: dict[pd.Timestamp, float] = {}
    proxied: list[str] = []
    for path in paths:
        with open(path, "rb") as fh:
            snap = pickle.load(fh)
        if not isinstance(snap, OptionChainSnapshot):
            raise BundleIntegrityError(f"{path} 不是 OptionChainSnapshot")
        if snap.underlying != currency:
            raise ArchiveMismatchError(f"{path} 标的为 {snap.underlying}，本次重建 {currency}")
        day = snapshot_day(snap)
        if day != pd.Timestamp(path.stem):
            raise BundleIntegrityError(f"{path} 的快照日期 {day.date()} 与文件名不符")
        spot = None
        sidecar = _daily_sidecar(path)
        if sidecar.exists():
            info = json.loads(sidecar.read_text(encoding="utf-8"))
            if pd.Timestamp(info.get("captured_utc")) == snapshot_capture_ts(snap) and float(info.get("spot", 0)) > 0:
                spot = float(info["spot"])
        if spot is None:
            prices = [float(q.index_price) for q in snap.quotes if q.index_price and q.index_price > 0]
            if not prices:
                raise BundleIntegrityError(f"{path} 无 spot 记录且快照无 index_price，无法重建收盘价")
            spot = float(pd.Series(prices).median())
            proxied.append(str(day.date()))
        snapshots.append(snap)
        closes[day] = spot

    # 审计 N-01 / R-04：保留残留辅助 CSV 前，区分两类旧目录：
    # - 无 manifest.yaml 或旧版 format-1 manifest.yaml（合法 dict 且 bundle_format is None / < 2，
    #   且 files 为空或合法 dict）：未在 files 中登记的辅助 CSV 允许保留（已登记的仍核对 sha256）；
    # - manifest.yaml 存在但无法解析 / 非 dict / bundle_format 非法或 >= 2 / files 字段非法：
    #   一律要求在可信的 old_manifest_files 中找到匹配 sha256 才保留，否则告警置空（待下次归档补拉），
    #   避免旧 manifest 损坏或混入未登记坏 CSV 时被重签洗白进新包。
    old_manifest_files: dict[str, Any] = {}
    require_aux_checksum = False
    old_manifest_path = root / "manifest.yaml"
    if old_manifest_path.exists():
        try:
            import yaml

            parsed_manifest = yaml.safe_load(old_manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("%s 无法读取，残留辅助 CSV 无法校验，重建后将置空: %s", old_manifest_path, exc)
            require_aux_checksum = True
        else:
            if not isinstance(parsed_manifest, dict):
                logger.warning(
                    "%s 顶层非 mapping（%s），残留辅助 CSV 无法校验，重建后将置空",
                    old_manifest_path,
                    type(parsed_manifest).__name__,
                )
                require_aux_checksum = True
            else:
                bundle_format = parsed_manifest.get("bundle_format")
                raw_files = parsed_manifest.get("files")
                if bundle_format is not None and (isinstance(bundle_format, bool) or not isinstance(bundle_format, int)):
                    logger.warning(
                        "%s 的 bundle_format 非法（%r），残留辅助 CSV 无法校验，重建后将置空",
                        old_manifest_path,
                        bundle_format,
                    )
                    require_aux_checksum = True
                elif bundle_format is not None and bundle_format >= 2:
                    require_aux_checksum = True
                    if isinstance(raw_files, dict):
                        old_manifest_files = raw_files
                    else:
                        logger.warning(
                            "%s（bundle_format=%d）缺少合法的 files 校验清单，残留辅助 CSV 将置空",
                            old_manifest_path,
                            bundle_format,
                        )
                elif raw_files is None:
                    old_manifest_files = {}
                elif isinstance(raw_files, dict):
                    old_manifest_files = raw_files
                else:
                    logger.warning(
                        "%s 的 files 字段非 mapping，残留辅助 CSV 无法校验，重建后将置空",
                        old_manifest_path,
                    )
                    require_aux_checksum = True

    aux: dict[str, pd.Series] = {}
    for name, col in (("funding_8h.csv", "rate_8h"), ("delivery_prices.csv", "price")):
        aux_path = root / name
        if not aux_path.exists():
            aux[name] = pd.Series(dtype=float)
            continue
        if require_aux_checksum and name not in old_manifest_files:
            logger.warning(
                "%s 未在可信的旧 manifest.files 中登记（旧 manifest 损坏或为未校验文件），"
                "重建后置空（待下次归档补拉）",
                aux_path,
            )
            aux[name] = pd.Series(dtype=float)
            continue
        if name in old_manifest_files:
            import hashlib

            expected = old_manifest_files[name]
            try:
                actual_digest = hashlib.sha256(aux_path.read_bytes()).hexdigest()
            except OSError as exc:
                logger.warning("%s 无法读取，重建后置空: %s", aux_path, exc)
                aux[name] = pd.Series(dtype=float)
                continue
            if not isinstance(expected, str) or not expected or actual_digest != expected:
                logger.warning(
                    "%s 校验和与旧 manifest 不符（疑似截断或混源），重建后置空（待下次归档补拉）",
                    aux_path,
                )
                aux[name] = pd.Series(dtype=float)
                continue
        try:
            aux[name] = read_series_csv(aux_path, col)
        except (OSError, ValueError, KeyError, IndexError) as exc:
            logger.warning("%s 无法读取，重建后置空: %s", aux_path, exc)
            aux[name] = pd.Series(dtype=float)

    metadata: dict[str, Any] = {
        "currency": currency,
        "host": host,
        "perp_symbol": perp_symbol,
        "read_only": True,
        "target_hour_utc": TARGET_HOUR_UTC,
        "rebuilt_from_daily_utc": datetime.now(tz=UTC).isoformat(),
    }
    if proxied:
        metadata["close_from_index_price_days"] = proxied
    close = pd.DataFrame({currency: pd.Series(closes)}).sort_index()
    close.index = pd.DatetimeIndex(close.index)
    return HistoricalMarketBundle(
        underlying_close=close,
        snapshots=snapshots,
        funding_8h=aux["funding_8h.csv"],
        delivery_prices=aux["delivery_prices.csv"],
        source=ARCHIVE_SOURCE,
        metadata=metadata,
    )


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

    # 审计 B-20：目录里有任何数据包痕迹就必须完整加载（半写/校验和不符 → BundleIntegrityError），
    # 不得因只剩一个核心文件就当作空目录重新初始化而丢掉历史；并须同源同币种同主机。
    existing: HistoricalMarketBundle | None = None
    if bundle_exists(root):
        existing = load_bundle(root)
        _check_existing_archive(existing, root, currency=currency, host=host, perp_symbol=perp_symbol)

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
            ts_utc.strftime("%H:%M"), snapshot_capture_ts(chosen).strftime("%H:%M"),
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
        source=ARCHIVE_SOURCE,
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
        # 收盘价旁注：供 --rebuild-from-daily 还原同一 spot（抓取时刻用于核对与 pkl 同代）
        sidecar = json.dumps({"captured_utc": ts_utc.isoformat(), "spot": float(spot), "currency": currency, "host": host})
        atomic_replace(_daily_sidecar(daily_path), lambda fh: fh.write(sidecar.encode("utf-8")))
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
    parser.add_argument(
        "--rebuild-from-daily", action="store_true",
        help="离线从 daily/ 单日文件重建聚合包后退出（聚合包半写/损坏时使用；不联网、不抓新快照）",
    )
    args = parser.parse_args(argv)

    log_setup()
    try:
        if args.rebuild_from_daily:
            bundle = rebuild_bundle_from_daily(
                args.archive_dir, currency=args.currency, host=args.host, perp_symbol=args.perp_symbol,
            )
            save_bundle(bundle, args.archive_dir, discard_broken_staging=True)
            logger.info("已从 daily 重建聚合包: %s | %s 天", args.archive_dir, len(bundle.snapshots))
            return 0
        archive_public_snapshot(
            args.archive_dir,
            host=args.host,
            currency=args.currency,
            perp_symbol=args.perp_symbol,
            fetch_tickers=args.fetch_tickers,
            aux_backfill_days=args.aux_backfill_days,
            keep_raw=args.keep_raw,
        )
    except (BundleIntegrityError, ArchiveMismatchError) as exc:
        logger.error("归档目录不可用（重试无效，需人工处理）: %s", exc)
        return EXIT_INTEGRITY
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
