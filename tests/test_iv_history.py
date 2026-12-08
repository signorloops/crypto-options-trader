"""IV 来源与历史回填（硬伤审查 #7）。

1. ATM IV 改为 30 天常数期限（总方差插值），不再取最近到期——1 天日权 IV 的
   日间噪声不得进入 IV rank；
2. 实盘 cache 回填 DVOL 历史，IV rank 首日即可算，且整条 rank 序列只用一个来源；
3. 交割价 / DVOL 拉取的响应解析（形状以 2026-12 实测公共接口为准）；
4. 实盘 cache 与研究 cache 路径分离。
"""

from __future__ import annotations

import math
import unittest
from datetime import UTC, datetime

import pandas as pd

from config.paths import CACHE_PATH, LIVE_CACHE_PATH, cache_path_for
from data.deribit_history import fetch_delivery_prices, fetch_dvol_history
from data.factors import atm_iv_from_snapshot, build_factor_frame
from models.symbols import OptionChainSnapshot, OptionQuote

TS = datetime(2026, 7, 10, 8, 0, tzinfo=UTC)


def _q(expiry: str, strike: float, iv: float, otype: str = "C") -> OptionQuote:
    return OptionQuote(
        f"BTC-{expiry[2:]}-{int(strike)}-{otype}", "BTC", expiry, strike, otype,
        mark_price=0.01, mark_iv=iv, index_price=100_000, timestamp=TS,
    )


class ConstantMaturityIvTest(unittest.TestCase):
    def setUp(self) -> None:
        # 1 天日权 IV 150%（事件噪声），7 天 60%，60 天 50%（到期 08:00 UTC，快照 08:00 UTC）
        self.snap = OptionChainSnapshot("t", "BTC", TS, [
            _q("20260711", 100_000, 1.50), _q("20260711", 100_000, 1.50, "P"),
            _q("20260717", 100_000, 0.60), _q("20260717", 100_000, 0.60, "P"),
            _q("20260908", 100_000, 0.50), _q("20260908", 100_000, 0.50, "P"),
            _q("20260717", 110_000, 0.90),  # 非 ATM 行权价不参与
        ])

    def test_thirty_day_iv_interpolates_total_variance(self) -> None:
        iv = atm_iv_from_snapshot(self.snap, 100_000)
        t0, t1, t = 7 / 365, 60 / 365, 30 / 365
        w = 0.60**2 * t0 + (0.50**2 * t1 - 0.60**2 * t0) * (t - t0) / (t1 - t0)
        self.assertAlmostEqual(iv, math.sqrt(w / t), places=9)
        self.assertLess(iv, 0.60)
        self.assertGreater(iv, 0.50)

    def test_daily_noise_does_not_leak_into_thirty_day_iv(self) -> None:
        self.assertAlmostEqual(atm_iv_from_snapshot(self.snap, 100_000, tenor_days=0), 1.50)
        self.assertLess(atm_iv_from_snapshot(self.snap, 100_000), 0.60)

    def test_tenor_outside_listed_range_uses_nearest_end(self) -> None:
        self.assertAlmostEqual(atm_iv_from_snapshot(self.snap, 100_000, tenor_days=365), 0.50)
        self.assertAlmostEqual(atm_iv_from_snapshot(self.snap, 100_000, tenor_days=0.5), 1.50)


class DvolRankSourceTest(unittest.TestCase):
    def _cache(self, with_history: bool) -> dict:
        days = pd.date_range("2026-07-01", periods=3)
        snaps = [
            OptionChainSnapshot("t", "BTC", d.to_pydatetime().replace(tzinfo=UTC), [
                _q((d + pd.Timedelta(days=30)).strftime("%Y%m%d"), 100_000, 0.5),
            ])
            for d in days
        ]
        cache = {"underlying_close": pd.DataFrame({"BTC": [100_000.0] * 3}, index=days), "snapshots": snaps}
        if with_history:
            hist_days = pd.date_range("2026-05-01", "2026-07-03")
            values = [0.40 + 0.002 * i for i in range(len(hist_days))]
            cache["iv_history"] = pd.Series(values, index=hist_days)
        return cache

    def _cfg(self, source: str = "auto") -> dict:
        return {"factor": {"iv_rank_window": 20, "iv_rank_min": 0.3, "iv_rank_source": source}}

    def test_snapshot_only_cache_has_no_rank_on_day_one(self) -> None:
        frame = build_factor_frame(self._cache(with_history=False), self._cfg())
        self.assertTrue(frame["iv_rank"].isna().all(), "只有 3 天快照：rank 须 NaN（门控 fail-closed）")

    def test_dvol_backfill_gives_rank_immediately(self) -> None:
        frame = build_factor_frame(self._cache(with_history=True), self._cfg())
        self.assertFalse(frame["iv_rank"].isna().any())
        self.assertAlmostEqual(frame["iv_rank"].iloc[-1], 1.0)  # DVOL 单调上行 → 当前为窗口最高

    def test_snapshot_source_ignores_history(self) -> None:
        frame = build_factor_frame(self._cache(with_history=True), self._cfg("snapshot"))
        self.assertTrue(frame["iv_rank"].isna().all())


class _Rest:
    def __init__(self, responses: list):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def public_get(self, method, params):
        self.calls.append((method, dict(params)))
        return self.responses.pop(0) if self.responses else {}


class HistoryFetchParsingTest(unittest.TestCase):
    def test_delivery_prices_parse_and_sort(self) -> None:
        rest = _Rest([{"data": [
            {"date": "2026-12-07", "delivery_price": 47947.83},
            {"date": "2026-12-06", "delivery_price": 43860.82},
        ], "records_total": 2692}])
        series = fetch_delivery_prices(rest, index_name="btc_usd", count=2)
        self.assertEqual(list(series.index), [pd.Timestamp("2026-12-06"), pd.Timestamp("2026-12-07")])
        self.assertAlmostEqual(series.iloc[-1], 47947.83)
        self.assertEqual(rest.calls[0][1]["index_name"], "btc_usd")

    def test_dvol_parse_percent_to_decimal(self) -> None:
        rest = _Rest([{"data": [
            [1796169600000, 49.73, 51.25, 45.6, 51.17],
            [1796256000000, 51.17, 80.92, 50.15, 74.1],
        ], "continuation": None}])
        series = fetch_dvol_history(
            rest, currency="BTC_USDC", start=pd.Timestamp("2026-11-30"), end=pd.Timestamp("2026-12-07"),
        )
        self.assertEqual(rest.calls[0][1]["currency"], "BTC")
        self.assertAlmostEqual(series.iloc[0], 0.5117)
        self.assertAlmostEqual(series.iloc[-1], 0.741)


class CachePathSeparationTest(unittest.TestCase):
    def test_live_and_research_caches_are_distinct(self) -> None:
        self.assertEqual(cache_path_for({"data": {"source": "deribit"}}), LIVE_CACHE_PATH)
        for source in ("synthetic", "historical"):
            self.assertEqual(cache_path_for({"data": {"source": source}}), CACHE_PATH)
        self.assertNotEqual(LIVE_CACHE_PATH, CACHE_PATH)


if __name__ == "__main__":
    unittest.main()
