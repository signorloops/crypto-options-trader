"""每日 Deribit 公开行情只读归档测试。"""

from __future__ import annotations

import pickle
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from data.historical import load_bundle, validate_spot_alignment
from models.symbols import OptionChainSnapshot, OptionQuote
from scripts.archive_deribit_snapshot import archive_public_snapshot, main


def _make_snapshot(ts: datetime, spot: float) -> OptionChainSnapshot:
    exp = datetime(ts.year, ts.month, ts.day, 8, 0, tzinfo=UTC) + pd.Timedelta(days=7)
    exp_str = exp.strftime("%Y%m%d")
    return OptionChainSnapshot(
        exchange="Deribit",
        underlying="BTC",
        timestamp=ts,
        quotes=[
            OptionQuote(
                raw_symbol=f"BTC-{exp_str}-90000-C",
                underlying="BTC",
                expiry_str=exp_str,
                strike=90000.0,
                option_type="C",
                bid_price=0.020,
                ask_price=0.022,
                mark_price=0.021,
                mark_iv=0.60,
                delta=0.45,
                index_price=spot * 1.001,
                timestamp=ts,
                expiration_timestamp=exp,
                creation_date=ts.date().isoformat(),
            ),
            OptionQuote(
                raw_symbol=f"BTC-{exp_str}-90000-P",
                underlying="BTC",
                expiry_str=exp_str,
                strike=90000.0,
                option_type="P",
                bid_price=0.019,
                ask_price=0.021,
                mark_price=0.020,
                mark_iv=0.61,
                delta=-0.55,
                index_price=spot * 1.001,
                timestamp=ts,
                expiration_timestamp=exp,
                creation_date=ts.date().isoformat(),
            ),
        ],
        raw={"huge": "should_be_stripped"},
    )


class _PublicOnlyRest:
    def __init__(self, spot: float, *, fail_aux: bool = False):
        self.spot = spot
        self.fail_aux = fail_aux
        self.calls: list[str] = []

    def public_get(self, method: str, params: dict | None = None):
        self.calls.append(method)
        if method == "public/get_index_price":
            return {"index_price": self.spot}
        if method == "public/get_delivery_prices":
            if self.fail_aux:
                raise RuntimeError("delivery unavailable")
            return {"data": [{"date": "2026-12-12", "delivery_price": self.spot - 100.0}], "records_total": 1}
        if method == "public/get_funding_rate_history":
            if self.fail_aux:
                raise RuntimeError("funding unavailable")
            ts_ms = int(datetime(2026, 12, 12, 8, 0, tzinfo=UTC).timestamp() * 1000)
            return [{"timestamp": ts_ms, "interest_8h": 0.0001}]
        raise AssertionError(f"unexpected public method: {method}")

    def private_get(self, *args, **kwargs):  # pragma: no cover - must never be called
        raise AssertionError("只读归档严禁调用 private_get")


class ArchiveDeribitSnapshotTest(unittest.TestCase):
    def test_incremental_archive_and_same_day_idempotency(self) -> None:
        day1 = datetime(2026, 12, 12, 9, 1, tzinfo=UTC)
        day1_rerun = datetime(2026, 12, 12, 9, 5, tzinfo=UTC)
        day2 = datetime(2026, 12, 13, 9, 2, tzinfo=UTC)

        with tempfile.TemporaryDirectory() as tmp:
            archive_dir = Path(tmp) / "archive"

            # 第 1 天首次归档
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_make_snapshot(day1, 90000.0),
            ):
                r1 = archive_public_snapshot(archive_dir, rest=_PublicOnlyRest(90000.0))
            self.assertEqual(r1["total_days"], 1)
            self.assertEqual(r1["quote_count"], 2)

            # 同日重跑：覆盖当日，不产生重复行
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_make_snapshot(day1_rerun, 90100.0),
            ):
                r1b = archive_public_snapshot(archive_dir, rest=_PublicOnlyRest(90100.0))
            self.assertEqual(r1b["total_days"], 1)

            # 第 2 天增量归档
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_make_snapshot(day2, 91500.0),
            ):
                r2 = archive_public_snapshot(archive_dir, rest=_PublicOnlyRest(91500.0))
            self.assertEqual(r2["total_days"], 2)

            bundle = load_bundle(archive_dir)
            self.assertEqual(bundle.source, "deribit_public_archive")
            self.assertEqual(len(bundle.snapshots), 2)
            self.assertEqual(len(bundle.underlying_close), 2)
            self.assertAlmostEqual(float(bundle.underlying_close.loc[pd.Timestamp("2026-12-12"), "BTC"]), 90100.0)
            self.assertAlmostEqual(float(bundle.underlying_close.loc[pd.Timestamp("2026-12-13"), "BTC"]), 91500.0)
            self.assertIsNone(bundle.snapshots[0].raw, "默认剥离 raw 以控制体积")
            self.assertGreater(len(bundle.delivery_prices), 0)
            self.assertGreater(len(bundle.funding_8h), 0)

            stats = validate_spot_alignment(bundle)
            self.assertEqual(stats["days"], 2)
            self.assertLess(stats["max"], 0.01)

            # 验证每日独立快照文件可读
            with open(archive_dir / "daily" / "2026-12-13.pkl", "rb") as fh:
                daily_snap = pickle.load(fh)
            self.assertEqual(len(daily_snap.quotes), 2)

    def test_aux_failure_preserves_existing_aux_and_still_archives_chain(self) -> None:
        day1 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
        day2 = datetime(2026, 12, 13, 14, 30, tzinfo=UTC)

        with tempfile.TemporaryDirectory() as tmp:
            archive_dir = Path(tmp) / "archive"
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_make_snapshot(day1, 90000.0),
            ):
                archive_public_snapshot(archive_dir, rest=_PublicOnlyRest(90000.0, fail_aux=False))

            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_make_snapshot(day2, 91000.0),
            ):
                res = archive_public_snapshot(archive_dir, rest=_PublicOnlyRest(91000.0, fail_aux=True))

            self.assertEqual(res["total_days"], 2)
            bundle = load_bundle(archive_dir)
            self.assertEqual(len(bundle.delivery_prices), 1)
            self.assertEqual(len(bundle.funding_8h), 1)

    def test_empty_chain_fails_closed(self) -> None:
        empty = OptionChainSnapshot("Deribit", "BTC", datetime(2026, 12, 13, 9, 0, tzinfo=UTC), [])
        with tempfile.TemporaryDirectory() as tmp, patch(
            "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
            return_value=empty,
        ), self.assertRaises(RuntimeError):
            archive_public_snapshot(tmp, rest=_PublicOnlyRest(90000.0))

    def test_cli_main_forwards_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
            "scripts.archive_deribit_snapshot.archive_public_snapshot"
        ) as mock_arch:
            rc = main(["--archive-dir", tmp, "--currency", "BTC", "--aux-backfill-days", "14"])
            self.assertEqual(rc, 0)
            mock_arch.assert_called_once()
            _, kwargs = mock_arch.call_args
            self.assertEqual(kwargs["currency"], "BTC")
            self.assertEqual(kwargs["aux_backfill_days"], 14)


if __name__ == "__main__":
    unittest.main()
