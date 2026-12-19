"""审计 B-18 起离线回归（研究数据与归档；纯函数 / 临时目录，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-18：快照缺口日的 funding 费率在切片时保留；引擎按 (prev, current] 逐日计提，确实缺失的
  日子显式标为回退；NavTracker 与最终回测同口径。
- B-19：研究入口校验快照实际采集时刻（决策时刻 + data.snapshot_max_delay_minutes）；同日多份
  快照与列表顺序无关地选取并收口为一份；公开归档的同日晚抓重试不覆盖准点快照。
- B-20：聚合包分代写入（暂存 → 提交标记 → 切换）+ manifest 校验和；半写中断可读、可前滚；
  重导空辅助数据删除旧 CSV；归档拒绝混源 / 异币种 / 异主机，残包不再被当空目录初始化；
  可离线从 daily 单日文件重建。
"""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from conftest import ZERO_COST_CFG
from test_archive_deribit_snapshot import _make_snapshot, _PublicOnlyRest
from test_engine_pipeline import SPEC, _day, _engine, _events_of

from accounting.ledger import EventType, Ledger
from accounting.portfolio import PositionBook
from backtest.engine import BacktestEngine, NavTracker, _RunState
from backtest.research.backtest import build_mark_matrix
from data.historical import (
    COMMIT_MARKER,
    STAGING_DIR,
    BundleIntegrityError,
    HistoricalMarketBundle,
    SnapshotTimingError,
    load_bundle,
    prepare_research_bundle_from_cfg,
    recover_bundle,
    save_bundle,
    select_decision_capture,
    validate_snapshot_timing,
)
from models.instruments import PERP_COL
from scripts.archive_deribit_snapshot import ArchiveMismatchError, archive_public_snapshot
from scripts.archive_deribit_snapshot import main as archive_main
from step1_data import _load_historical_bundle
from strategy.tail_engine.orchestrator import resolve_decision_snapshot

DEC1, DEC2, DEC3 = (pd.Timestamp(f"2026-12-0{d}") for d in (1, 2, 3))
# 审计样例：日均 8h 费率依次 0、0.001、0；收盘序列只有 12/1、12/3
FUNDING = pd.Series([0.0, 0.001, 0.0], index=[DEC1, DEC2, DEC3])
SHORT_1BTC = -10_000.0  # 10 USD/张 × 10k 张 = $100k = 1 BTC @ 100k，空头
EXPECTED = 0.003        # -(-1 BTC) × 0.001/8 × 24h：12/2 一天；12/3 费率 0


class B18FundingGapTest(unittest.TestCase):
    def _record(self, funding: pd.Series | None, cfg: dict | None = None) -> tuple[float, dict]:
        engine = _engine(cfg)
        ledger = Ledger()
        book = PositionBook({PERP_COL: SHORT_1BTC})
        state = _RunState(prev_nav=1.0, prev_date=DEC1)
        mtm = engine._record_mtm(ledger, book, _day("2026-12-03"), state, engine._normalize_funding_series(funding))
        events = _events_of(ledger, EventType.PERP_FUNDING)
        return mtm.perp_funding, (json.loads(events.iloc[0]["metadata"]) if len(events) else {})

    def test_slice_keeps_gap_day_funding(self) -> None:
        close = pd.DataFrame({"BTC": [100_000.0, 100_000.0]}, index=[DEC1, DEC3])
        bundle = HistoricalMarketBundle(underlying_close=close, snapshots=[], funding_8h=FUNDING)
        sliced = bundle.slice(DEC1, DEC3)
        self.assertEqual(list(sliced.funding_8h.index), [DEC1, DEC2, DEC3])
        self.assertAlmostEqual(float(sliced.funding_8h.loc[DEC2]), 0.001)
        self.assertEqual(list(bundle.slice(DEC2, DEC3).funding_8h.index), [DEC2, DEC3], "仍按起止日期裁剪")

    def test_gap_interval_accrues_each_day_with_its_own_rate(self) -> None:
        funding, meta = self._record(FUNDING)
        self.assertAlmostEqual(funding, EXPECTED)
        self.assertEqual(meta["funding_rate_source"], "series")
        self.assertAlmostEqual(meta["elapsed_days"], 2.0)
        self.assertEqual([row[0] for row in meta["funding_daily"]], ["2026-12-02", "2026-12-03"])
        self.assertNotIn("funding_fallback_days", meta)

    def test_missing_gap_day_rate_is_marked_as_fallback(self) -> None:
        """确实缺价的日子回退到区间末日费率，并在 ledger 元数据中标出。"""
        funding, meta = self._record(pd.Series([0.0, 0.002], index=[DEC1, DEC3]))
        self.assertAlmostEqual(funding, 2 * 3 * 0.002)
        self.assertEqual(meta["funding_rate_source"], "mixed")
        self.assertEqual(meta["funding_fallback_days"], ["2026-12-02"])
        self.assertEqual(meta["funding_daily"][0][3], "series_interval_end")

    def test_config_rate_used_when_no_series(self) -> None:
        cfg = {**ZERO_COST_CFG, "backtest": {**ZERO_COST_CFG["backtest"], "perp_funding_rate_daily": 0.003}}
        funding, meta = self._record(None, cfg)
        rate_8h = BacktestEngine(cfg, spec=SPEC).fees.tier_for("2026-12-03").perp_funding_rate_8h
        self.assertAlmostEqual(funding, 2 * 3 * rate_8h)
        self.assertEqual(meta["funding_rate_source"], "config")
        self.assertNotIn("funding_fallback_days", meta)

    def test_nav_tracker_matches_final_backtest(self) -> None:
        index = pd.DatetimeIndex([DEC1, DEC3])
        spot = pd.Series([100_000.0, 100_000.0], index=index)
        positions = pd.DataFrame({PERP_COL: [SHORT_1BTC, SHORT_1BTC]}, index=index)
        result = _engine().run(positions, pd.DataFrame(index=index), spot, funding_rates_8h=FUNDING)
        backtest_funding = float(result.pnl["perp_funding_btc"].sum())
        self.assertAlmostEqual(backtest_funding, EXPECTED)

        tracker = NavTracker(ZERO_COST_CFG, raw_spot=spot, funding_rates_8h=FUNDING)
        tracker.engine.spec = SPEC
        navs = []
        for day in index:
            tracker.mark_to_market(day, None, 100_000.0)
            navs.append(tracker.apply_target({PERP_COL: SHORT_1BTC}))
        tracked = _events_of(tracker.ledger, EventType.PERP_FUNDING)["cashflow_btc"].sum()
        self.assertAlmostEqual(float(tracked), backtest_funding)
        self.assertAlmostEqual(navs[-1], float(result.pnl["equity_btc"].iloc[-1]))


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _cap(snap) -> datetime:
    return pd.Timestamp(snap.timestamp).to_pydatetime()


DELAY_60 = pd.Timedelta(minutes=60)
CFG_60 = {"wheel": {"decision_hour_utc": 9}, "data": {"snapshot_max_delay_minutes": 60}}


class B19SnapshotTimingTest(unittest.TestCase):
    """审计样例：09:00 决策只有同日 17:00 UTC 快照 → 研究口径不得把 17:00 行情当 09:00 决策用。"""

    def test_late_only_capture_falls_back_to_prior_day_in_research(self) -> None:
        prior, late = _make_snapshot(_at(11, 9, 2), 90_000.0), _make_snapshot(_at(12, 17), 95_000.0)
        snap, ts = resolve_decision_snapshot([late, prior], "2026-12-12", 9, max_capture_delay=DELAY_60)
        self.assertEqual(ts, _at(12, 9))
        self.assertEqual(snap.timestamp, _at(12, 9), "回退前一日快照并 restamp 到决策时刻")
        self.assertAlmostEqual(snap.quotes[0].index_price, 90_000.0 * 1.001, msg="用的是 12/11 的行情而非 17:00 晚抓")

    def test_late_only_capture_without_prior_is_skipped_in_research(self) -> None:
        snap, _ts = resolve_decision_snapshot([_make_snapshot(_at(12, 17), 95_000.0)], "2026-12-12", 9, max_capture_delay=DELAY_60)
        self.assertIsNone(snap)

    def test_live_resolution_keeps_latest_capture(self) -> None:
        """实盘口径（max_capture_delay=None）：采集晚于整点不等于前视，取当日最新一份。"""
        early, late = _make_snapshot(_at(12, 9, 1), 90_000.0), _make_snapshot(_at(12, 17), 95_000.0)
        for order in ([early, late], [late, early]):
            snap, _ts = resolve_decision_snapshot(order, "2026-12-12", 9, on_missing="raise")
            self.assertEqual(_cap(snap), _at(12, 17))

    def test_shuffled_same_day_captures_select_latest_within_bound(self) -> None:
        caps = [_make_snapshot(t, 90_000.0) for t in (_at(12, 8, 55), _at(12, 9, 30), _at(12, 10, 1), _at(12, 17))]
        rng = random.Random(19)
        for _ in range(8):
            order = caps[:]
            rng.shuffle(order)
            chosen, qualified = select_decision_capture(order, _at(12, 9), DELAY_60)
            self.assertTrue(qualified)
            self.assertEqual(_cap(chosen), _at(12, 9, 30), "界限 10:00 之内最晚的一份，与列表顺序无关")
            snap, _ = resolve_decision_snapshot(order, "2026-12-12", 9, max_capture_delay=DELAY_60)
            self.assertEqual(_cap(snap), _at(12, 9, 30))

    def test_no_qualified_capture_reports_earliest_unqualified(self) -> None:
        chosen, qualified = select_decision_capture(
            [_make_snapshot(_at(12, 17), 1.0), _make_snapshot(_at(12, 10, 30), 1.0)], _at(12, 9), DELAY_60,
        )
        self.assertFalse(qualified)
        self.assertEqual(_cap(chosen), _at(12, 10, 30))
        self.assertEqual(select_decision_capture([], _at(12, 9), DELAY_60), (None, False))

    def test_naive_and_non_utc_timestamps_use_utc_day(self) -> None:
        hk = datetime(2026, 12, 13, 1, 30, tzinfo=pd.Timestamp("2026-12-13 01:30", tz="Asia/Hong_Kong").tzinfo)
        snap = _make_snapshot(hk, 90_000.0)  # = 2026-12-12 17:30 UTC
        with self.assertRaises(SnapshotTimingError):
            validate_snapshot_timing(
                HistoricalMarketBundle(
                    underlying_close=pd.DataFrame({"BTC": [90_000.0]}, index=[pd.Timestamp("2026-12-12")]),
                    snapshots=[snap],
                ),
                decision_hour_utc=9, max_delay_minutes=60,
            )

    def _bundle(self, caps: list[datetime], days: list[int], spot_by_cap: dict | None = None) -> HistoricalMarketBundle:
        spot_by_cap = spot_by_cap or {}
        snaps = [_make_snapshot(t, spot_by_cap.get(t, 90_000.0)) for t in caps]
        close = pd.DataFrame({"BTC": [90_000.0] * len(days)}, index=[pd.Timestamp(f"2026-12-{d}") for d in days])
        return HistoricalMarketBundle(underlying_close=close, snapshots=snaps, source="deribit_public_archive")

    def test_validate_rejects_late_only_day_and_lists_it(self) -> None:
        bundle = self._bundle([_at(11, 9, 5), _at(12, 17)], [11, 12])
        with self.assertRaises(SnapshotTimingError) as ctx:
            validate_snapshot_timing(bundle, decision_hour_utc=9, max_delay_minutes=60)
        self.assertIn("2026-12-12 +480min", str(ctx.exception))
        stats = validate_snapshot_timing(bundle, decision_hour_utc=9, max_delay_minutes=600)
        self.assertEqual(stats["late_days"], 0, "确认可接受时可调大容差")

    def test_validate_accepts_on_time_capture_next_to_late_retry(self) -> None:
        stats = validate_snapshot_timing(self._bundle([_at(12, 17), _at(12, 9, 5)], [12]), decision_hour_utc=9, max_delay_minutes=60)
        self.assertEqual((stats["days"], stats["late_days"]), (1, 0))
        self.assertAlmostEqual(stats["max_delay_minutes"], 5.0)

    def test_prepare_collapses_same_day_captures_for_every_consumer(self) -> None:
        """同日多份快照收口为决策选中的一份：mark 矩阵无重复日期、spot 对齐只看选中快照。"""
        # 17:00 晚抓的 index_price 与 09:00 收盘偏离 20%（> max_tol 8%）——若对齐校验读到它会误拒
        caps = [_at(12, 17), _at(11, 9, 1), _at(12, 9, 4)]
        bundle = self._bundle(caps, [11, 12], spot_by_cap={_at(12, 17): 108_000.0})
        prepared, stats = prepare_research_bundle_from_cfg(bundle, CFG_60)
        self.assertEqual([_cap(s) for s in prepared.snapshots], [_at(11, 9, 1), _at(12, 9, 4)])
        self.assertEqual(stats["dropped_snapshots"], 1)
        self.assertLess(stats["spot_max"], 0.01)
        sym = prepared.snapshots[0].quotes[0].raw_symbol
        marks = build_mark_matrix(prepared.snapshots, [sym])
        self.assertTrue(marks.index.is_unique)
        self.assertEqual(len(bundle.snapshots), 3, "不修改调用方传入的 bundle")

    def test_step1_historical_entry_validates_and_collapses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_bundle(self._bundle([_at(12, 17), _at(12, 9, 4), _at(11, 9)], [11, 12]), Path(tmp) / "ok")
            cfg = {**CFG_60, "data": {**CFG_60["data"], "historical_path": str(Path(tmp) / "ok")}}
            _close, snaps, *_rest = _load_historical_bundle(cfg)
            self.assertEqual([_cap(s) for s in snaps], [_at(11, 9), _at(12, 9, 4)])

            save_bundle(self._bundle([_at(11, 9), _at(12, 17)], [11, 12]), Path(tmp) / "late")
            cfg["data"]["historical_path"] = str(Path(tmp) / "late")
            with self.assertRaises(SnapshotTimingError):
                _load_historical_bundle(cfg)

    def test_walk_forward_entry_rejects_late_bundle(self) -> None:
        import run_walk_forward

        with tempfile.TemporaryDirectory() as tmp:
            save_bundle(self._bundle([_at(11, 9), _at(12, 17)], [11, 12]), Path(tmp) / "late")
            argv = ["run_walk_forward.py", "--bundle", str(Path(tmp) / "late")]
            with patch("sys.argv", argv), patch.object(run_walk_forward, "run_walk_forward") as run, self.assertRaises(SnapshotTimingError):
                run_walk_forward.main()
            run.assert_not_called()


class B19ArchiveRetryTest(unittest.TestCase):
    """公开归档：同日重试晚抓（17:00）不得覆盖已有的准点快照、收盘价与 daily 文件。"""

    def _archive(self, root: Path, ts: datetime, spot: float) -> dict:
        with patch("scripts.archive_deribit_snapshot.fetch_deribit_option_chain", return_value=_make_snapshot(ts, spot)):
            return archive_public_snapshot(root, rest=_PublicOnlyRest(spot))

    def test_late_retry_keeps_on_time_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "archive"
            self._archive(root, _at(12, 9, 1), 90_000.0)
            daily = (root / "daily" / "2026-12-12.pkl").read_bytes()
            result = self._archive(root, _at(12, 17), 95_000.0)
            self.assertTrue(result["kept_existing_snapshot"])
            bundle = load_bundle(root)
            self.assertEqual([_cap(s) for s in bundle.snapshots], [_at(12, 9, 1)])
            self.assertAlmostEqual(float(bundle.underlying_close.iloc[0, 0]), 90_000.0)
            self.assertEqual((root / "daily" / "2026-12-12.pkl").read_bytes(), daily)
            validate_snapshot_timing(bundle, decision_hour_utc=9, max_delay_minutes=60)

    def test_on_time_retry_replaces_late_capture(self) -> None:
        """先只有晚抓（不合格）、后来补到准点快照 → 以准点快照替换，并同步收盘价。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "archive"
            self._archive(root, _at(12, 17), 95_000.0)
            result = self._archive(root, _at(12, 9, 20), 90_000.0)
            self.assertFalse(result["kept_existing_snapshot"])
            bundle = load_bundle(root)
            self.assertEqual([_cap(s) for s in bundle.snapshots], [_at(12, 9, 20)])
            self.assertAlmostEqual(float(bundle.underlying_close.iloc[0, 0]), 90_000.0)

    def test_late_retry_without_existing_capture_still_archives(self) -> None:
        """当日首份即晚抓：照常归档（研究入口会拒绝该日），不静默丢数据。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "archive"
            result = self._archive(root, _at(12, 17), 95_000.0)
            self.assertFalse(result["kept_existing_snapshot"])
            with self.assertRaises(SnapshotTimingError):
                validate_snapshot_timing(load_bundle(root), decision_hour_utc=9, max_delay_minutes=60)


def _daily_bundle(days: list[int], *, funding: bool = True, delivery: bool = True, source: str = "synthetic") -> HistoricalMarketBundle:
    idx = [pd.Timestamp(f"2026-12-{d}") for d in days]
    return HistoricalMarketBundle(
        underlying_close=pd.DataFrame({"BTC": [90_000.0 + d for d in days]}, index=idx),
        snapshots=[_make_snapshot(_at(d, 9), 90_000.0 + d) for d in days],
        funding_8h=pd.Series([0.0001] * len(days), index=idx) if funding else pd.Series(dtype=float),
        delivery_prices=pd.Series([89_000.0] * len(days), index=idx) if delivery else pd.Series(dtype=float),
        source=source,
        metadata={"note": "keep"},
    )


class _Crash(RuntimeError):
    pass


class B20BundleWriteIntegrityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "bundle"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _crash_on_nth_replace(self, n: int):
        """在第 n 次原子替换（包目录内）时模拟进程被杀。"""
        import data.historical as hist

        real = hist.atomic_replace
        calls = {"n": 0}

        def flaky(path, writer, **kw):
            calls["n"] += 1
            if calls["n"] == n:
                raise _Crash(f"killed while replacing {Path(path).name}")
            return real(path, writer, **kw)

        return patch.object(hist, "atomic_replace", flaky)

    def test_roundtrip_records_checksums_and_drops_stale_computed_keys(self) -> None:
        save_bundle(_daily_bundle([11, 12]), self.root)
        loaded = load_bundle(self.root)
        self.assertEqual(len(loaded.snapshots), 2)
        self.assertEqual(loaded.metadata, {"note": "keep"})
        self.assertFalse((self.root / COMMIT_MARKER).exists())
        self.assertFalse((self.root / STAGING_DIR).exists())
        save_bundle(replace_snapshots(loaded, [11, 12, 13]), self.root)
        import yaml

        manifest = yaml.safe_load((self.root / "manifest.yaml").read_text(encoding="utf-8"))
        self.assertEqual(manifest["n_snapshots"], 3, "重存已加载的包时计算字段不被旧 manifest 值覆盖")
        self.assertEqual(set(manifest["files"]), {"underlying_close.csv", "snapshots.pkl", "funding_8h.csv", "delivery_prices.csv"})

    def test_crash_mid_switch_reads_complete_new_generation_and_rolls_forward(self) -> None:
        save_bundle(_daily_bundle([11]), self.root)
        # 第 1 次替换 = 提交标记；第 2 次 = 第一个数据文件；第 3 次中断 → 包目录新旧混杂
        with self._crash_on_nth_replace(3), self.assertRaises(_Crash):
            save_bundle(_daily_bundle([11, 12]), self.root)
        self.assertTrue((self.root / COMMIT_MARKER).exists())
        mid = load_bundle(self.root)
        self.assertEqual(len(mid.snapshots), 2, "读方看到的是完整新一代，而不是半新半旧")
        self.assertEqual(len(mid.underlying_close), 2)
        self.assertTrue((self.root / COMMIT_MARKER).exists(), "load_bundle 只读，不前滚")
        self.assertTrue(recover_bundle(self.root))
        self.assertFalse((self.root / COMMIT_MARKER).exists())
        done = load_bundle(self.root)
        self.assertEqual(len(done.snapshots), 2)

    def test_crash_before_commit_keeps_old_generation(self) -> None:
        save_bundle(_daily_bundle([11]), self.root)
        with self._crash_on_nth_replace(1), self.assertRaises(_Crash):
            save_bundle(_daily_bundle([11, 12]), self.root)
        self.assertTrue((self.root / STAGING_DIR).exists())
        self.assertEqual(len(load_bundle(self.root).snapshots), 1, "提交前中断：旧版完整可读")
        save_bundle(_daily_bundle([11, 12, 13]), self.root)  # 下一次写入丢弃残留暂存并正常完成
        self.assertEqual(len(load_bundle(self.root).snapshots), 3)
        self.assertFalse((self.root / STAGING_DIR).exists())

    def test_empty_aux_reexport_removes_stale_csv(self) -> None:
        save_bundle(_daily_bundle([11, 12]), self.root)
        save_bundle(_daily_bundle([11, 12], funding=False, delivery=False), self.root)
        self.assertFalse((self.root / "funding_8h.csv").exists())
        self.assertFalse((self.root / "delivery_prices.csv").exists())
        loaded = load_bundle(self.root)
        self.assertTrue(loaded.funding_8h.empty)
        self.assertTrue(loaded.delivery_prices.empty)

    def test_manual_aux_dropin_after_save_still_loads(self) -> None:
        save_bundle(_daily_bundle([11, 12], funding=False), self.root)
        pd.Series([0.0002], index=[pd.Timestamp("2026-12-11")], name="rate_8h").to_csv(self.root / "funding_8h.csv")
        self.assertAlmostEqual(float(load_bundle(self.root).funding_8h.iloc[0]), 0.0002)

    def test_mixed_files_fail_checksum(self) -> None:
        save_bundle(_daily_bundle([11, 12]), self.root)
        other = Path(self._tmp.name) / "other"
        save_bundle(_daily_bundle([1, 2, 3]), other)
        (self.root / "snapshots.pkl").write_bytes((other / "snapshots.pkl").read_bytes())
        with self.assertRaisesRegex(BundleIntegrityError, "校验和"):
            load_bundle(self.root)

    def test_half_written_legacy_bundle_raises_integrity_error(self) -> None:
        save_bundle(_daily_bundle([11, 12]), self.root)
        data = (self.root / "snapshots.pkl").read_bytes()
        (self.root / "manifest.yaml").unlink()  # 旧格式：无校验和
        (self.root / "snapshots.pkl").write_bytes(data[: len(data) // 2])
        with self.assertRaises(BundleIntegrityError):
            load_bundle(self.root)
        (self.root / "snapshots.pkl").unlink()
        with self.assertRaisesRegex(BundleIntegrityError, "核心文件缺失"):
            load_bundle(self.root)


def replace_snapshots(bundle: HistoricalMarketBundle, days: list[int]) -> HistoricalMarketBundle:
    fresh = _daily_bundle(days)
    fresh.metadata = dict(bundle.metadata)
    return fresh


class B20ArchiveIntegrityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "archive"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _archive(self, ts: datetime, spot: float, **kw) -> dict:
        with patch("scripts.archive_deribit_snapshot.fetch_deribit_option_chain", return_value=_make_snapshot(ts, spot)):
            return archive_public_snapshot(self.root, rest=_PublicOnlyRest(spot), **kw)

    def _two_days(self) -> None:
        self._archive(_at(11, 9, 1), 90_000.0)
        self._archive(_at(12, 9, 2), 91_000.0)

    def test_half_written_bundle_fails_closed_and_rebuilds_from_daily(self) -> None:
        self._two_days()
        data = (self.root / "snapshots.pkl").read_bytes()
        (self.root / "snapshots.pkl").write_bytes(data[: len(data) // 3])  # 旧写法中途被杀
        with self.assertRaises(BundleIntegrityError):
            self._archive(_at(13, 9, 3), 92_000.0)
        with (
            patch("scripts.archive_deribit_snapshot.log_setup"),
            patch("scripts.archive_deribit_snapshot.DeribitRest", return_value=_PublicOnlyRest(92_000.0)),
            patch("scripts.archive_deribit_snapshot.fetch_deribit_option_chain", return_value=_make_snapshot(_at(13, 9, 3), 92_000.0)),
        ):
            self.assertEqual(archive_main(["--archive-dir", str(self.root)]), 3, "CLI 以退出码 3 报告")
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
        rebuilt = load_bundle(self.root)
        self.assertEqual([_cap(s) for s in rebuilt.snapshots], [_at(11, 9, 1), _at(12, 9, 2)])
        self.assertEqual(rebuilt.underlying_close["BTC"].tolist(), [90_000.0, 91_000.0], "收盘价取 daily 旁注 spot")
        self.assertNotIn("close_from_index_price_days", rebuilt.metadata)
        self.assertEqual(len(rebuilt.funding_8h), 1, "仍可读的辅助 CSV 被保留")
        self.assertEqual(rebuilt.source, "deribit_public_archive")
        result = self._archive(_at(13, 9, 3), 92_000.0)  # 重建后照常增量归档
        self.assertEqual(result["total_days"], 3)

    def test_rebuild_without_sidecar_uses_index_price_and_marks_it(self) -> None:
        self._two_days()
        (self.root / "daily" / "2026-12-11.json").unlink()
        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
        rebuilt = load_bundle(self.root)
        self.assertAlmostEqual(float(rebuilt.underlying_close["BTC"].iloc[0]), 90_000.0 * 1.001)
        self.assertEqual(rebuilt.metadata["close_from_index_price_days"], ["2026-12-11"])

    def test_single_leftover_core_file_is_not_reinitialized(self) -> None:
        self._two_days()
        (self.root / "snapshots.pkl").unlink()
        with self.assertRaisesRegex(BundleIntegrityError, "核心文件缺失"):
            self._archive(_at(13, 9, 3), 92_000.0)
        self.assertTrue((self.root / "underlying_close.csv").exists(), "历史收盘价未被新包覆盖")
        self.assertEqual(len(pd.read_csv(self.root / "underlying_close.csv")), 2)

    def test_refuses_to_merge_into_synthetic_bundle(self) -> None:
        bundle = _daily_bundle([11], source="synthetic")
        bundle.metadata = {"currency": "BTC", "host": "https://www.deribit.com", "perp_symbol": "BTC-PERPETUAL"}
        save_bundle(bundle, self.root)
        with self.assertRaisesRegex(ArchiveMismatchError, "source='synthetic'"):
            self._archive(_at(12, 9, 2), 91_000.0)
        self.assertEqual(load_bundle(self.root).source, "synthetic", "未被重标为 deribit_public_archive")

    def test_refuses_other_currency_or_host(self) -> None:
        self._two_days()
        eth_chain = patch("scripts.archive_deribit_snapshot.fetch_deribit_option_chain", return_value=_make_snapshot(_at(13, 9), 3_000.0))
        with self.assertRaisesRegex(ArchiveMismatchError, "currency='BTC'"), eth_chain:
            archive_public_snapshot(self.root, rest=_PublicOnlyRest(3_000.0), currency="ETH", perp_symbol="ETH-PERPETUAL")
        with self.assertRaisesRegex(ArchiveMismatchError, "host="):
            self._archive(_at(13, 9, 3), 92_000.0, host="https://test.deribit.com")
        self.assertEqual(len(load_bundle(self.root).snapshots), 2)


if __name__ == "__main__":
    unittest.main()
