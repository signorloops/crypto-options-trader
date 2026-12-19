"""历史市场数据包：chain 快照 + funding + delivery。

目录约定（research 模式）::

    <bundle>/
      manifest.yaml           # source, currency, notes
      underlying_close.csv    # date index, spot column —— 必须是「决策时刻」的指数价：
                              # 建议用当日 08:00 UTC 交割价（决策在 09:00）。**不能**用
                              # 日 K 收盘价（当日 24:00 = 决策后 15 小时，前视）
      funding_8h.csv          # date, rate_8h
      delivery_prices.csv     # date, price  （按到期日指数交割价）
      snapshots.pkl           # pickle 序列化的 list[OptionChainSnapshot]

也可用 ``save_bundle`` / ``load_bundle`` 与 step1 cache 互转。

写入完整性（审计 B-20）：``save_bundle`` 先把整代文件写进 ``.bundle-staging/`` 并校验，
再原子写提交标记 ``.bundle-commit.json``，最后逐个原子替换到包目录（manifest 最后），
完成后删除标记与暂存目录。中途中断时：标记之前 → 包目录仍是完整旧版；标记之后 →
``load_bundle`` 只读地从暂存目录读出完整新版，下一次 ``save_bundle`` / ``recover_bundle``
前滚完成。manifest 记录各数据文件 sha256（``files``），加载时校验，混用/半写即拒绝。
未列入 manifest 的 funding / delivery CSV 视为保存后手工放入的文件照常加载（告警）；
重新导出时空的辅助数据会删除旧 CSV，不再残留。
Deribit 公开 API 通常给不出完整历史期权链；正式 research 用本目录接入
Tardis/自建落盘，再用 ``data.source: historical`` 加载。
"""

from __future__ import annotations

import hashlib
import json
import logging
import pickle
import shutil
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from io_durability import _fsync_parent_dir, atomic_replace, durable_fsync
from models.symbols import OptionChainSnapshot

logger = logging.getLogger(__name__)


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


BUNDLE_FORMAT = 2
CORE_FILES = ("underlying_close.csv", "snapshots.pkl")
AUX_FILES = ("funding_8h.csv", "delivery_prices.csv")
MANIFEST_FILE = "manifest.yaml"
STAGING_DIR = ".bundle-staging"
COMMIT_MARKER = ".bundle-commit.json"
_ALLOWED_DATA_FILES = frozenset({*CORE_FILES, *AUX_FILES})
_ALLOWED_BUNDLE_FILES = frozenset({*CORE_FILES, *AUX_FILES, MANIFEST_FILE})
_ALLOWED_REMOVE_FILES = frozenset(AUX_FILES)
# manifest 中由 save_bundle 计算的键：加载时剥离，避免重存时旧值覆盖新计算值
_COMPUTED_MANIFEST_KEYS = ("source", "n_days", "n_snapshots", "has_funding_8h", "has_delivery_prices", "bundle_format", "files")


class BundleIntegrityError(RuntimeError):
    """数据包文件缺失、半写、校验和不符或与暂存代不一致（审计 B-20）。"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bundle_payloads(bundle: HistoricalMarketBundle) -> dict[str, bytes]:
    """数据文件内容（不含 manifest）；空的 funding / delivery 不产出文件。"""
    payloads = {
        "underlying_close.csv": bundle.underlying_close.to_csv().encode("utf-8"),
        "snapshots.pkl": pickle.dumps(bundle.snapshots),
    }
    funding = _normalize_series(bundle.funding_8h) if not bundle.funding_8h.empty else pd.Series(dtype=float)
    if not funding.empty:
        payloads["funding_8h.csv"] = funding.to_frame("rate_8h").to_csv().encode("utf-8")
    delivery = _normalize_series(bundle.delivery_prices) if not bundle.delivery_prices.empty else pd.Series(dtype=float)
    if not delivery.empty:
        payloads["delivery_prices.csv"] = delivery.to_frame("price").to_csv().encode("utf-8")
    return payloads


def _manifest_payload(bundle: HistoricalMarketBundle, files: dict[str, str]) -> bytes:
    manifest = {
        "source": bundle.source,
        **{k: v for k, v in bundle.metadata.items() if k not in _COMPUTED_MANIFEST_KEYS},
        "n_days": len(bundle.underlying_close),
        "n_snapshots": len(bundle.snapshots),
        "has_funding_8h": "funding_8h.csv" in files,
        "has_delivery_prices": "delivery_prices.csv" in files,
        "bundle_format": BUNDLE_FORMAT,
        "files": dict(files),
    }
    return yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False).encode("utf-8")


def _write_durable(path: Path, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        durable_fsync(fh.fileno())


def _validate_commit_marker(root: Path, marker: Any) -> dict:
    """校验提交标记结构与文件名白名单（防路径穿越与越界删除，审计 N-05）。"""
    if not isinstance(marker, dict):
        raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: 顶层必须是 JSON 对象")
    files = marker.get("files")
    if not isinstance(files, dict) or not files:
        raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: 缺少合法的 files 校验清单")
    for name, digest in files.items():
        if not isinstance(name, str) or name not in _ALLOWED_BUNDLE_FILES:
            raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: files 包含非法文件名 {name!r}")
        if not isinstance(digest, str) or not digest:
            raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: files[{name!r}] 校验和非法")
    remove = marker.get("remove", [])
    if not isinstance(remove, list):
        raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: remove 必须是列表")
    for name in remove:
        if not isinstance(name, str) or name not in _ALLOWED_REMOVE_FILES:
            raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: remove 包含非法文件名 {name!r}")
    return marker


def _read_commit_marker(root: Path) -> dict | None:
    marker_path = root / COMMIT_MARKER
    if not marker_path.exists():
        return None
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BundleIntegrityError(f"{marker_path} 无法解析（{exc}）：数据包处于未知写入状态，请从源头重建") from exc
    return _validate_commit_marker(root, marker)


def _verify_staged(root: Path, marker: dict) -> Path:
    """提交标记所指的暂存代必须逐文件存在且校验和一致。"""
    marker = _validate_commit_marker(root, marker)
    staging = root / STAGING_DIR
    for name, digest in marker["files"].items():
        path = staging / name
        if not path.exists() or _sha256(path.read_bytes()) != digest:
            raise BundleIntegrityError(
                f"{root}: 提交标记存在但暂存文件 {name} 缺失或校验和不符，无法前滚；请从源头重建数据包"
            )
    return staging


def recover_bundle(path: Path | str) -> bool:
    """前滚上一次中断的 save_bundle（写方调用；读方 load_bundle 只读不改）。返回是否做了前滚。

    - 有提交标记：校验暂存代后逐个原子替换到包目录（manifest 最后），删除陈旧辅助文件、标记与暂存目录；
    - 只有暂存目录、无标记：上次写入在提交前中断，包目录仍是旧版——丢弃暂存目录。
    """
    root = Path(path)
    marker = _read_commit_marker(root)
    staging = root / STAGING_DIR
    if marker is None:
        if staging.exists():
            logger.warning("%s: 发现未提交的暂存目录（上次写入在提交前中断），丢弃", root)
            shutil.rmtree(staging)
        return False
    _verify_staged(root, marker)
    order = [n for n in marker["files"] if n != MANIFEST_FILE] + ([MANIFEST_FILE] if MANIFEST_FILE in marker["files"] else [])
    for name in order:
        data = (staging / name).read_bytes()
        atomic_replace(root / name, lambda fh, data=data: fh.write(data), rotate_backup=False)
    for name in marker.get("remove", []):
        if name not in _ALLOWED_REMOVE_FILES:
            raise BundleIntegrityError(f"{root}/{COMMIT_MARKER}: remove 包含非法文件名 {name!r}")
        (root / name).unlink(missing_ok=True)
    _fsync_parent_dir(root / MANIFEST_FILE)
    (root / COMMIT_MARKER).unlink()
    _fsync_parent_dir(root / COMMIT_MARKER)
    shutil.rmtree(staging, ignore_errors=True)
    return True


def save_bundle(
    bundle: HistoricalMarketBundle,
    path: Path | str,
    *,
    discard_broken_staging: bool = False,
) -> Path:
    """分代写入（审计 B-20）：暂存整代 → 校验 → 原子写提交标记 → 逐文件原子切换 → 清理。

    ``discard_broken_staging=True`` 仅供离线重建入口（如 ``--rebuild-from-daily``，审计 N-01）
    在已有提交标记或暂存目录损坏时显式传入：清理坏标记与暂存目录后直接写入权威重建代，
    避免修复命令在 ``recover_bundle`` 上自锁。
    """
    root = Path(path)
    root.mkdir(parents=True, exist_ok=True)
    if discard_broken_staging:
        marker_path = root / COMMIT_MARKER
        if marker_path.exists():
            logger.warning("%s: 重建模式丢弃残留提交标记 %s", root, COMMIT_MARKER)
            marker_path.unlink()
            _fsync_parent_dir(marker_path)
        broken_staging = root / STAGING_DIR
        if broken_staging.exists():
            logger.warning("%s: 重建模式丢弃残留暂存目录 %s", root, STAGING_DIR)
            shutil.rmtree(broken_staging)
    else:
        recover_bundle(root)  # 先完成上一次被中断的写入，避免新旧两代交叉

    payloads = _bundle_payloads(bundle)
    files = {name: _sha256(data) for name, data in payloads.items()}
    payloads[MANIFEST_FILE] = _manifest_payload(bundle, files)

    staging = root / STAGING_DIR
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    for name, data in payloads.items():
        _write_durable(staging / name, data)
    _fsync_parent_dir(staging / MANIFEST_FILE)
    _load_bundle_dir(staging, staging)  # 暂存代必须能完整读回（含校验和）

    marker = {
        "generation": uuid.uuid4().hex,
        "files": {name: _sha256(data) for name, data in payloads.items()},
        # 本代没有的辅助文件：切换时删除，防止重导空 funding / delivery 时读到旧 CSV
        "remove": [name for name in AUX_FILES if name not in payloads],
    }
    atomic_replace(root / COMMIT_MARKER, lambda fh: fh.write(json.dumps(marker).encode("utf-8")), rotate_backup=False)
    recover_bundle(root)
    return root


def _read_close(path: Path) -> pd.DataFrame:
    close = pd.read_csv(path, index_col=0, parse_dates=True)
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()
    return close


def read_series_csv(path: Path, preferred: str) -> pd.Series:
    frame = pd.read_csv(path, index_col=0, parse_dates=True)
    col = preferred if preferred in frame.columns else frame.columns[0]
    return _normalize_series(frame[col])


def _load_bundle_dir(root: Path, data_dir: Path) -> HistoricalMarketBundle:
    """从 data_dir 读一代数据（root 仅用于报错信息）；format 2 校验 manifest 中的 sha256。"""
    metadata: dict[str, Any] = {}
    manifest_path = data_dir / MANIFEST_FILE
    if manifest_path.exists():
        try:
            with open(manifest_path, encoding="utf-8") as fh:
                loaded_manifest = yaml.safe_load(fh)
        except (OSError, yaml.YAMLError) as exc:
            raise BundleIntegrityError(f"{root}/{MANIFEST_FILE} 无法解析: {exc}") from exc
        if loaded_manifest is None:
            metadata = {}
        elif isinstance(loaded_manifest, dict):
            metadata = loaded_manifest
        else:
            raise BundleIntegrityError(
                f"{root}/{MANIFEST_FILE} 顶层必须是 mapping，实为 {type(loaded_manifest).__name__}"
            )
    bundle_format = metadata.get("bundle_format")
    raw_files = metadata.get("files")
    if bundle_format is not None:
        if isinstance(bundle_format, bool) or not isinstance(bundle_format, int):
            raise BundleIntegrityError(f"{root}/{MANIFEST_FILE}: bundle_format 非法（{bundle_format!r}）")
        if bundle_format >= 2:
            if not isinstance(raw_files, dict):
                raise BundleIntegrityError(
                    f"{root}/{MANIFEST_FILE}: bundle_format={bundle_format} 缺少合法的 files 校验清单"
                )
            missing_in_manifest = [name for name in CORE_FILES if name not in raw_files]
            if missing_in_manifest:
                raise BundleIntegrityError(
                    f"{root}/{MANIFEST_FILE}: files 清单缺少核心文件 {missing_in_manifest}"
                )
    if raw_files is not None and not isinstance(raw_files, dict):
        raise BundleIntegrityError(f"{root}/{MANIFEST_FILE}: files 字段必须是 mapping")
    files: dict[str, str] | None = None
    if isinstance(raw_files, dict):
        for name, digest in raw_files.items():
            if not isinstance(name, str) or name not in _ALLOWED_DATA_FILES:
                raise BundleIntegrityError(f"{root}/{MANIFEST_FILE}: files 包含非法文件名 {name!r}")
            if not isinstance(digest, str) or not digest:
                raise BundleIntegrityError(f"{root}/{MANIFEST_FILE}: files[{name!r}] 校验和非法")
        files = raw_files

    missing = [name for name in CORE_FILES if not (data_dir / name).exists()]
    if missing:
        raise BundleIntegrityError(f"{root}: 数据包核心文件缺失 {missing}（半写或被删）；归档目录可用 --rebuild-from-daily 重建")
    if files is not None:
        for name, digest in files.items():
            path = data_dir / name
            if not path.exists():
                raise BundleIntegrityError(f"{root}: manifest 列出的 {name} 不存在（半写或被删）")
            if _sha256(path.read_bytes()) != digest:
                raise BundleIntegrityError(
                    f"{root}: {name} 校验和与 manifest 不符（中途写坏或与其他数据包混用）；"
                    "如属有意替换，请用 save_bundle 重新导出整包"
                )

    try:
        close = _read_close(data_dir / "underlying_close.csv")
        with open(data_dir / "snapshots.pkl", "rb") as fh:
            snapshots = pickle.load(fh)
    except (OSError, ValueError, EOFError, pickle.UnpicklingError, AttributeError, ImportError, IndexError) as exc:
        raise BundleIntegrityError(f"{root}: 核心文件无法读取（{type(exc).__name__}: {exc}）；归档目录可用 --rebuild-from-daily 重建") from exc
    if not isinstance(snapshots, list):
        raise TypeError(f"{root}/snapshots.pkl 必须是 OptionChainSnapshot 列表")

    aux: dict[str, pd.Series] = {}
    for name, col in (("funding_8h.csv", "rate_8h"), ("delivery_prices.csv", "price")):
        path = data_dir / name
        if not path.exists():
            aux[name] = pd.Series(dtype=float)
            continue
        if files is not None and name not in files:
            logger.warning("%s: %s 不在 manifest 校验清单内（保存后手工放入），照常加载", root, name)
        try:
            aux[name] = read_series_csv(path, col)
        except Exception as exc:
            raise BundleIntegrityError(
                f"{root}: 辅助文件 {name} 无法读取（{type(exc).__name__}: {exc}）；归档目录可用 --rebuild-from-daily 重建"
            ) from exc

    for key in _COMPUTED_MANIFEST_KEYS:
        if key != "source":
            metadata.pop(key, None)
    source = str(metadata.pop("source", "historical"))

    return HistoricalMarketBundle(
        underlying_close=close,
        snapshots=snapshots,
        funding_8h=aux["funding_8h.csv"],
        delivery_prices=aux["delivery_prices.csv"],
        source=source,
        metadata=metadata,
    )


def load_bundle(path: Path | str) -> HistoricalMarketBundle:
    """读数据包（只读，不做前滚）。存在提交标记时读暂存目录里已校验的完整新一代。"""
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(f"历史数据包不存在: {root}")
    marker = _read_commit_marker(root)
    if marker is not None:
        logger.warning("%s: 上次写入未完成切换，读取暂存目录中的完整新一代（下次写入时前滚）", root)
        return _load_bundle_dir(root, _verify_staged(root, marker))
    return _load_bundle_dir(root, root)


def bundle_exists(path: Path | str) -> bool:
    """目录里是否已有（哪怕不完整的）数据包痕迹——写方据此拒绝把残包当空目录初始化。"""
    root = Path(path)
    names = (*CORE_FILES, *AUX_FILES, MANIFEST_FILE, COMMIT_MARKER, STAGING_DIR)
    return any((root / name).exists() for name in names)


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
