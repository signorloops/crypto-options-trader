"""Deribit 免费交割价与 funding 分页拉取及落盘测试。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from data.deribit_history import fetch_delivery_prices, fetch_funding_rate_history
from data.historical import HistoricalMarketBundle, load_bundle, save_bundle
from models.symbols import OptionChainSnapshot, OptionQuote
from scripts.fetch_deribit_aux_history import export_deribit_aux_history, main


class _FakeRest:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def public_get(self, method: str, params: dict | None = None):
        p = dict(params or {})
        self.calls.append((method, p))
        return self._handler(method, p)


class FundingPaginationTest(unittest.TestCase):
    def test_multi_chunk_pagination_and_boundary_dedup(self) -> None:
        """长跨度自动按 chunk_days 分页，相邻窗口重复的边界时间戳去重后再求日均值。"""
        base = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)
        # 造 70 天、每日 2 个采样点（08:00 与 16:00 UTC）+ 边界 00:00 UTC
        all_points: list[dict] = []
        for day_idx in range(70):
            day_dt = base + timedelta(days=day_idx)
            for hour, val in ((0, 0.0001), (12, 0.0003)):
                ts_ms = int((day_dt + timedelta(hours=hour)).timestamp() * 1000)
                all_points.append({"timestamp": ts_ms, "interest_8h": val + day_idx * 1e-6})

        def handler(method: str, params: dict):
            self.assertEqual(method, "public/get_funding_rate_history")
            lo = params["start_timestamp"]
            hi = params["end_timestamp"]
            # 模拟相邻 chunk 边界闭区间重复返回同一条记录
            return [p for p in all_points if lo <= p["timestamp"] <= hi]

        rest = _FakeRest(handler)
        series = fetch_funding_rate_history(
            rest,
            instrument="BTC-PERPETUAL",
            start=pd.Timestamp("2025-01-01"),
            end=pd.Timestamp("2025-03-11 23:59:59"),
            chunk_days=30,
        )
        # 70 天 / 30 天每窗 => 3 次分页请求
        self.assertEqual(len(rest.calls), 3)
        self.assertEqual(len(series), 70)
        self.assertEqual(series.index[0], pd.Timestamp("2025-01-01"))
        self.assertEqual(series.index[-1], pd.Timestamp("2025-03-11"))
        # 第 30 天边界 timestamp=00:00 被两个窗口同时返回，去重后日均仍为 (0.0001 + 0.0003)/2 + 30e-6
        self.assertAlmostEqual(float(series.loc[pd.Timestamp("2025-01-31")]), 0.0002 + 30e-6, places=10)

    def test_invalid_chunk_days_raises(self) -> None:
        rest = _FakeRest(lambda m, p: [])
        with self.assertRaises(ValueError):
            fetch_funding_rate_history(rest, chunk_days=0)

    def test_end_before_start_returns_empty(self) -> None:
        rest = _FakeRest(lambda m, p: [])
        series = fetch_funding_rate_history(
            rest,
            start=pd.Timestamp("2025-02-01"),
            end=pd.Timestamp("2025-01-01"),
        )
        self.assertTrue(series.empty)
        self.assertEqual(len(rest.calls), 0)

    def test_start_none_single_call_backward_compat(self) -> None:
        ts_ms = int(datetime(2025, 5, 1, 8, 0, tzinfo=UTC).timestamp() * 1000)
        rest = _FakeRest(lambda m, p: [{"timestamp": ts_ms, "interest_1h": 0.00005}])
        series = fetch_funding_rate_history(rest, end=pd.Timestamp("2025-05-02"))
        self.assertEqual(len(rest.calls), 1)
        self.assertNotIn("start_timestamp", rest.calls[0][1])
        self.assertIn("end_timestamp", rest.calls[0][1])
        self.assertAlmostEqual(float(series.loc[pd.Timestamp("2025-05-01")]), 0.00005)


class DeliveryPricesAllPagesTest(unittest.TestCase):
    def test_count_none_fetches_all_pages_respecting_100_page_cap(self) -> None:
        all_rows = [
            {
                "date": (pd.Timestamp("2025-01-01") + pd.Timedelta(days=i)).strftime("%Y-%m-%d"),
                "delivery_price": 90000.0 + i,
            }
            for i in range(215)
        ]

        def handler(method: str, params: dict):
            self.assertEqual(method, "public/get_delivery_prices")
            # 模拟 Deribit 真实上限：每页最多返回 100 条
            offset = int(params["offset"])
            take = min(int(params["count"]), 100)
            return {"data": all_rows[offset : offset + take], "records_total": len(all_rows)}

        rest = _FakeRest(handler)
        series = fetch_delivery_prices(rest, index_name="btc_usd", count=None)
        self.assertEqual(len(rest.calls), 3)
        self.assertEqual([c[1]["offset"] for c in rest.calls], [0, 100, 200])
        self.assertEqual(len(series), 215)
        self.assertAlmostEqual(float(series.iloc[0]), 90000.0)
        self.assertAlmostEqual(float(series.iloc[-1]), 90214.0)

    def test_count_120_paginates_past_100(self) -> None:
        all_rows = [
            {
                "date": (pd.Timestamp("2025-01-01") + pd.Timedelta(days=i)).strftime("%Y-%m-%d"),
                "delivery_price": 80000.0 + i,
            }
            for i in range(150)
        ]

        def handler(method: str, params: dict):
            offset = int(params["offset"])
            take = min(int(params["count"]), 100)
            return {"data": all_rows[offset : offset + take], "records_total": len(all_rows)}

        rest = _FakeRest(handler)
        series = fetch_delivery_prices(rest, index_name="btc_usd", count=120)
        self.assertEqual(len(rest.calls), 2)
        self.assertEqual(len(series), 120)


class ExportDeribitAuxHistoryTest(unittest.TestCase):
    def test_export_writes_bundle_compatible_csvs(self) -> None:
        d1 = datetime(2025, 1, 1, 8, 0, tzinfo=UTC)
        d2 = datetime(2025, 1, 2, 8, 0, tzinfo=UTC)

        def handler(method: str, params: dict):
            if method == "public/get_delivery_prices":
                return {
                    "data": [
                        {"date": "2025-01-02", "delivery_price": 96000.0},
                        {"date": "2025-01-01", "delivery_price": 95000.0},
                        {"date": "2024-12-31", "delivery_price": 94000.0},
                    ]
                }
            if method == "public/get_funding_rate_history":
                return [
                    {"timestamp": int(d1.timestamp() * 1000), "interest_8h": 0.00012},
                    {"timestamp": int(d2.timestamp() * 1000), "interest_8h": 0.00018},
                ]
            raise AssertionError(f"unexpected method: {method}")

        rest = _FakeRest(handler)
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "aux"
            summary = export_deribit_aux_history(
                out_dir,
                rest=rest,
                start="2025-01-01",
                end="2025-01-02",
                delivery_count=None,
            )
            self.assertEqual(summary["delivery_prices"]["rows"], 2)
            self.assertEqual(summary["funding_8h"]["rows"], 2)

            # 验证导出 CSV 能直接被 data/historical.py::load_bundle 识别
            bundle_dir = Path(tmp) / "bundle"
            idx = pd.DatetimeIndex([pd.Timestamp("2025-01-01"), pd.Timestamp("2025-01-02")])
            snap = OptionChainSnapshot(
                exchange="Deribit",
                underlying="BTC",
                timestamp=datetime(2025, 1, 1, 9, 0, tzinfo=UTC),
                quotes=[
                    OptionQuote(
                        raw_symbol="BTC-8JAN25-95000-C",
                        underlying="BTC",
                        expiry_str="20250108",
                        strike=95000.0,
                        option_type="C",
                        mark_price=0.02,
                        mark_iv=0.60,
                        index_price=95000.0,
                        timestamp=datetime(2025, 1, 1, 9, 0, tzinfo=UTC),
                    )
                ],
            )
            save_bundle(
                HistoricalMarketBundle(
                    underlying_close=pd.DataFrame({"BTC": [95000.0, 96000.0]}, index=idx),
                    snapshots=[snap],
                ),
                bundle_dir,
            )
            (bundle_dir / "delivery_prices.csv").write_text(
                (out_dir / "delivery_prices.csv").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (bundle_dir / "funding_8h.csv").write_text(
                (out_dir / "funding_8h.csv").read_text(encoding="utf-8"), encoding="utf-8"
            )
            loaded = load_bundle(bundle_dir)
            self.assertAlmostEqual(float(loaded.delivery_prices.loc[pd.Timestamp("2025-01-01")]), 95000.0)
            self.assertAlmostEqual(float(loaded.funding_8h.loc[pd.Timestamp("2025-01-02")]), 0.00018)

    def test_cli_main_invokes_exporter(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, patch(
            "scripts.fetch_deribit_aux_history.export_deribit_aux_history"
        ) as mock_exp:
            rc = main(["--output-dir", tmp, "--start", "2025-01-01", "--end", "2025-01-10", "--chunk-days", "15"])
            self.assertEqual(rc, 0)
            mock_exp.assert_called_once()
            _, kwargs = mock_exp.call_args
            self.assertEqual(kwargs["start"], "2025-01-01")
            self.assertEqual(kwargs["end"], "2025-01-10")
            self.assertEqual(kwargs["chunk_days"], 15)


if __name__ == "__main__":
    unittest.main()
