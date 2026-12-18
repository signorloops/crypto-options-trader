"""审计 B-18 起离线回归（研究数据与归档；纯函数 / 临时目录，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-18：快照缺口日的 funding 费率在切片时保留；引擎按 (prev, current] 逐日计提，确实缺失的
  日子显式标为回退；NavTracker 与最终回测同口径。
"""

from __future__ import annotations

import json
import unittest

import pandas as pd
from conftest import ZERO_COST_CFG
from test_engine_pipeline import SPEC, _day, _engine, _events_of

from accounting.ledger import EventType, Ledger
from accounting.portfolio import PositionBook
from backtest.engine import BacktestEngine, NavTracker, _RunState
from data.historical import HistoricalMarketBundle
from models.instruments import PERP_COL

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


if __name__ == "__main__":
    unittest.main()
