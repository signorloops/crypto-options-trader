"""run() 主循环拆分后的四阶段管线单测（结算 / MTM / 调仓 / 快照）。

每个子方法独立可测：不经过完整 run()，直接构造 ledger/book/state 驱动
_settle_expired → _record_mtm → _rebalance → _snapshot，断言各阶段
只做自己的事，且与 run() 全链路结果等价。
"""

from __future__ import annotations

import unittest

import pandas as pd
from conftest import ZERO_COST_CFG

from accounting.ledger import EventType, Ledger
from accounting.portfolio import PositionBook
from backtest.engine import BacktestEngine
from models.instruments import PERP_COL
from models.perp import InversePerpSpec

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
SETTLE_SYMBOL = "BTC-260103-90000-P"  # 2026-01-03（周六）08:00 UTC 到期


def _engine(cfg: dict | None = None) -> BacktestEngine:
    return BacktestEngine(cfg or ZERO_COST_CFG, spec=SPEC)


def _day(
    when: str,
    *,
    marks: dict[str, float] | None = None,
    spot: float = 100_000.0,
    engine: BacktestEngine | None = None,
):
    from backtest.engine import _DayContext

    ts = pd.Timestamp(when)
    engine = engine or _engine()
    decision_ts = ts if ts != ts.normalize() else ts + pd.Timedelta(hours=engine.decision_hour_utc)
    return _DayContext(
        date=ts,
        date_str=str(ts.date()),
        marks=pd.Series(marks or {}, dtype=float),
        spot=spot,
        decision_ts=decision_ts,
    )


def _events_of(ledger: Ledger, event_type: EventType) -> pd.DataFrame:
    frame = ledger.to_frame()
    return frame[frame["event_type"] == event_type.value]


class SettleExpiredTest(unittest.TestCase):
    """阶段 1 · 结算扫描：入账 settlement、清仓、幂等。"""

    def test_settles_expired_position_with_delivery_price(self) -> None:
        engine = _engine()
        ledger = Ledger(initial_equity_btc=1.0)
        book = PositionBook({SETTLE_SYMBOL: -1.0})
        settled_ids: set[str] = set()
        day = _day("2026-01-05", spot=70_000.0)  # 过到期日，行 spot 70k

        engine._settle_expired(ledger, book, day, {SETTLE_SYMBOL: 70_000.0}, None, settled_ids)

        settle = _events_of(ledger, EventType.OPTION_SETTLEMENT)
        self.assertEqual(len(settle), 1)
        payoff = (90_000 - 70_000) / 70_000
        self.assertAlmostEqual(settle.iloc[0]["cashflow_btc"], -payoff)
        self.assertEqual(settle.iloc[0]["position_after"], 0.0)
        self.assertEqual(book.get(SETTLE_SYMBOL), 0.0)
        self.assertEqual(settled_ids, {f"{SETTLE_SYMBOL}|20260103"})

    def test_not_yet_expired_position_is_untouched(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({SETTLE_SYMBOL: -1.0})
        settled_ids: set[str] = set()
        # 到期日当天但决策时刻 07:00（08:00 交割之前）：不得提前结算
        day = _day("2026-01-03 07:00:00", spot=100_000.0)

        engine._settle_expired(ledger, book, day, {SETTLE_SYMBOL: 70_000.0}, None, settled_ids)

        self.assertEqual(_events_of(ledger, EventType.OPTION_SETTLEMENT).empty, True)
        self.assertEqual(book.get(SETTLE_SYMBOL), -1.0)
        self.assertEqual(settled_ids, set())

    def test_second_call_is_idempotent_via_settled_ids(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({SETTLE_SYMBOL: -1.0})
        settled_ids: set[str] = set()
        day = _day("2026-01-05", spot=70_000.0)
        delivery = {SETTLE_SYMBOL: 70_000.0}

        engine._settle_expired(ledger, book, day, delivery, None, settled_ids)
        engine._settle_expired(ledger, book, day, delivery, None, settled_ids)

        self.assertEqual(len(_events_of(ledger, EventType.OPTION_SETTLEMENT)), 1)

    def test_perp_and_non_option_symbols_are_skipped(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({PERP_COL: 1_000.0, "NOT_AN_OPTION": 2.0})
        day = _day("2026-01-05")

        engine._settle_expired(ledger, book, day, None, None, set())

        self.assertTrue(ledger.events == [])
        self.assertEqual(book.get(PERP_COL), 1_000.0)


class RecordMtmTest(unittest.TestCase):
    """阶段 2 · MTM：期权 MTM、perp MTM、funding 三项各自入账并汇总。"""

    def _state(self, prev_marks=None, prev_spot=None, prev_date=None, prev_nav=1.0):
        from backtest.engine import _RunState

        return _RunState(
            prev_nav=prev_nav,
            prev_marks=prev_marks,
            prev_spot=prev_spot,
            prev_date=prev_date,
        )

    def test_option_mtm_recorded(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({"OPT": -1.0})
        state = self._state(prev_marks=pd.Series({"OPT": 0.10}))
        day = _day("2026-01-02", marks={"OPT": 0.08})

        mtm = engine._record_mtm(ledger, book, day, state, None)

        self.assertAlmostEqual(mtm.opt_pnl, 0.02)
        events = _events_of(ledger, EventType.OPTION_MTM)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events.iloc[0]["pnl_btc"], 0.02)
        # 只做 MTM：不得动仓位
        self.assertEqual(book.get("OPT"), -1.0)

    def test_perp_mtm_recorded(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({PERP_COL: 10_000.0})
        state = self._state(prev_spot=100_000.0)
        day = _day("2026-01-02", spot=90_000.0)

        mtm = engine._record_mtm(ledger, book, day, state, None)

        # 多头 10k 张（$100k 名义）从 100k 跌到 90k：-0.1111 BTC
        self.assertAlmostEqual(mtm.perp_pnl, -0.11111111111111108)
        self.assertAlmostEqual(
            _events_of(ledger, EventType.PERP_MTM).iloc[0]["pnl_btc"],
            -0.11111111111111108,
        )

    def test_funding_from_series_with_elapsed_days(self) -> None:
        cfg = {
            **ZERO_COST_CFG,
            "backtest": {**ZERO_COST_CFG["backtest"], "perp_funding_rate_daily": 0.001},
        }
        engine = _engine(cfg)
        ledger = Ledger()
        book = PositionBook({PERP_COL: -1_000.0})  # 空 1000 张 = $10k 名义 = 0.1 BTC
        day = _day("2026-01-04")
        state = self._state(prev_date=pd.Timestamp("2026-01-01"))  # 3 天间隔
        funding = pd.Series([0.0003], index=pd.to_datetime(["2026-01-04"]))

        mtm = engine._record_mtm(ledger, book, day, state, funding)

        # 空头正 rate 收 funding：+notional × rate_8h/8 × 72h = 0.1×0.0003/8×72
        self.assertAlmostEqual(mtm.perp_funding, 0.1 * 0.0003 / 8.0 * 72.0)
        events = _events_of(ledger, EventType.PERP_FUNDING)
        self.assertEqual(len(events), 1)
        import json

        metadata = json.loads(events.iloc[0]["metadata"])
        # 审计 B-18：逐日计提；序列缺 1/2、1/3 时回退到区间末日费率并显式标出（序列有值时用各日自己的费率）
        self.assertEqual(metadata["funding_rate_source"], "mixed")
        self.assertEqual(metadata["funding_fallback_days"], ["2026-01-02", "2026-01-03"])
        self.assertAlmostEqual(metadata["elapsed_days"], 3.0)

    def test_first_day_has_zero_mtm(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({"OPT": -1.0, PERP_COL: 1_000.0})
        state = self._state()  # prev_marks/prev_spot/prev_date 全空
        day = _day("2026-01-01", marks={"OPT": 0.10}, spot=100_000.0)

        mtm = engine._record_mtm(ledger, book, day, state, None)

        self.assertAlmostEqual(mtm.opt_pnl, 0.0)
        self.assertAlmostEqual(mtm.perp_pnl, 0.0)
        self.assertAlmostEqual(mtm.perp_funding, 0.0)
        self.assertTrue(ledger.events == [])


class RebalanceTest(unittest.TestCase):
    """阶段 3 · 调仓：期权与 perp 调到目标，返回调仓前 NAV。"""

    def test_option_and_perp_rebalanced_to_target(self) -> None:
        engine = _engine()
        ledger = Ledger(initial_equity_btc=1.0)
        book = PositionBook()
        day = _day("2026-01-02", marks={"OPT": 0.10}, spot=100_000.0)
        target = pd.Series({"OPT": -2.0, PERP_COL: 10_000.0})

        nav_before = engine._rebalance(ledger, book, day, target, ["OPT"], set())

        trades = _events_of(ledger, EventType.OPTION_TRADE)
        self.assertEqual(len(trades), 1)
        self.assertAlmostEqual(trades.iloc[0]["quantity"], -2.0)
        self.assertAlmostEqual(trades.iloc[0]["cashflow_btc"], 0.20)  # 卖 2 张 × 0.10
        self.assertEqual(book.get("OPT"), -2.0)
        self.assertEqual(book.get(PERP_COL), 10_000.0)
        self.assertTrue(_events_of(ledger, EventType.PERP_REBALANCE).iloc[0]["quantity"] == 10_000.0)
        # 零成本无现金流：调仓前 NAV = 初始 1.0
        self.assertAlmostEqual(nav_before, 1.0)

    def test_settled_option_cannot_be_reopened(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook()
        day = _day("2026-01-05", spot=70_000.0)  # 已过 SETTLE_SYMBOL 到期
        settled = {f"{SETTLE_SYMBOL}|20260103"}
        target = pd.Series({SETTLE_SYMBOL: -1.0})

        engine._rebalance(ledger, book, day, target, [SETTLE_SYMBOL], settled)

        self.assertEqual(book.get(SETTLE_SYMBOL), 0.0)
        self.assertTrue(_events_of(ledger, EventType.OPTION_TRADE).empty)

    def test_no_trade_when_already_at_target(self) -> None:
        engine = _engine()
        ledger = Ledger()
        book = PositionBook({"OPT": -1.0})
        day = _day("2026-01-02", marks={"OPT": 0.10})
        target = pd.Series({"OPT": -1.0})

        engine._rebalance(ledger, book, day, target, ["OPT"], set())

        self.assertTrue(ledger.events == [])

    def test_expiry_day_close_is_fee_free(self) -> None:
        cfg = {
            **ZERO_COST_CFG,
            "backtest": {**ZERO_COST_CFG["backtest"], "option_fee_btc_per_contract": 0.0003},
        }
        engine = _engine(cfg)
        ledger = Ledger()
        book = PositionBook({SETTLE_SYMBOL: -1.0})
        # 到期日当天（2026-01-03）目标归零 = 现金结算路径，免交易费
        day = _day("2026-01-03", marks={SETTLE_SYMBOL: 0.01})
        target = pd.Series({SETTLE_SYMBOL: 0.0})

        engine._rebalance(ledger, book, day, target, [SETTLE_SYMBOL], set())

        trade = _events_of(ledger, EventType.OPTION_TRADE).iloc[0]
        import json

        self.assertAlmostEqual(json.loads(trade["metadata"])["fee_btc"], 0.0)
        self.assertAlmostEqual(trade["cashflow_btc"], -0.01)  # -delta × price，无费（delta=+1 买回）


class SnapshotTest(unittest.TestCase):
    """阶段 4 · 快照：NAV 快照事件 + 日收益行 + 状态滚动。"""

    def _state(self, prev_marks=None, prev_spot=None, prev_date=None, prev_nav=1.0):
        from backtest.engine import _RunState

        return _RunState(
            prev_nav=prev_nav,
            prev_marks=prev_marks,
            prev_spot=prev_spot,
            prev_date=prev_date,
        )

    def test_row_and_nav_snapshot_recorded_and_state_advanced(self) -> None:
        from backtest.engine import _MTMResult

        engine = _engine()
        ledger = Ledger(initial_equity_btc=1.0)
        book = PositionBook({"OPT": -1.0})
        day = _day("2026-01-02", marks={"OPT": 0.08})
        state = self._state(
            prev_marks=pd.Series({"OPT": 0.10}),
            prev_spot=100_000.0,
            prev_date=pd.Timestamp("2026-01-01"),
        )
        rows: list[dict[str, float]] = []

        nav = engine._snapshot(
            ledger,
            book,
            day,
            _MTMResult(opt_pnl=0.02),
            state,
            rows,
            nav_before_rebalance=1.05,
        )

        # NAV = 1.0 现金 + (-1)×0.08 期权价值（空头为负债）
        self.assertAlmostEqual(nav, 0.92)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertAlmostEqual(row["daily_pnl"], -0.08)
        self.assertAlmostEqual(row["strategy_return"], -0.08)
        self.assertAlmostEqual(row["cumulative_pnl"], -0.08)
        self.assertAlmostEqual(row["cumulative_return"], -0.08)
        self.assertAlmostEqual(row["equity_btc"], 0.92)
        self.assertAlmostEqual(row["gross_exposure_btc"], 0.08)
        snaps = _events_of(ledger, EventType.NAV_SNAPSHOT)
        self.assertEqual(len(snaps), 1)
        self.assertAlmostEqual(snaps.iloc[0]["nav_btc"], 0.92)
        # 状态滚动到当日
        self.assertAlmostEqual(state.prev_nav, 0.92)
        self.assertEqual(state.prev_date, pd.Timestamp("2026-01-02"))
        self.assertAlmostEqual(state.prev_spot, 100_000.0)
        self.assertAlmostEqual(state.prev_marks.get("OPT"), 0.08)

    def test_first_day_return_is_zero(self) -> None:
        from backtest.engine import _MTMResult

        engine = _engine()
        ledger = Ledger(initial_equity_btc=1.0)
        book = PositionBook()
        day = _day("2026-01-01")
        state = self._state()
        rows: list[dict[str, float]] = []

        engine._snapshot(ledger, book, day, _MTMResult(), state, rows, nav_before_rebalance=1.0)

        self.assertAlmostEqual(rows[0]["strategy_return"], 0.0)
        self.assertAlmostEqual(rows[0]["daily_pnl"], 0.0)


class PipelineParityTest(unittest.TestCase):
    """四阶段手动驱动与 run() 全链路逐字段等价（防拆分改变语义）。"""

    INDEX = pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-06"])
    SYMBOL = SETTLE_SYMBOL

    def _inputs(self):
        positions = pd.DataFrame(
            {self.SYMBOL: [-1.0, 0.0, 0.0], PERP_COL: [0.0, 1_000.0, 1_000.0]},
            index=self.INDEX,
        )
        marks = pd.DataFrame({self.SYMBOL: [0.01, 0.0, 0.0]}, index=self.INDEX)
        spot = pd.Series([100_000.0, 90_000.0, 95_000.0], index=self.INDEX)
        return positions, marks, spot

    def test_manual_pipeline_matches_run(self) -> None:
        positions, marks, spot = self._inputs()
        delivery = {self.SYMBOL: 70_000.0}

        via_run = _engine().run(positions, marks, spot, delivery_prices=delivery)

        engine = _engine()
        ledger = Ledger(initial_equity_btc=engine.initial_equity_btc)
        book = PositionBook()
        settled_ids: set[str] = set()
        from backtest.engine import _RunState

        state = _RunState(prev_nav=engine.initial_equity_btc)
        rows: list[dict[str, float]] = []
        opt_cols = [c for c in positions.columns if c != engine.perp_col]
        spot_aligned = spot.reindex(positions.index).ffill()
        marks_aligned = marks.reindex(columns=opt_cols, fill_value=0.0).reindex(positions.index).ffill().fillna(0.0)

        for date, target in positions.iterrows():
            day = engine._day_context(date, marks_aligned, spot_aligned, has_options=bool(opt_cols))
            engine._settle_expired(ledger, book, day, delivery, spot, settled_ids)
            mtm = engine._record_mtm(ledger, book, day, state, None)
            nav_before = engine._rebalance(ledger, book, day, target, opt_cols, settled_ids)
            engine._snapshot(ledger, book, day, mtm, state, rows, nav_before_rebalance=nav_before)

        pd.testing.assert_frame_equal(pd.DataFrame(rows, index=self.INDEX), via_run.pnl)
        self.assertEqual(len(ledger.events), len(via_run.ledger.events))


if __name__ == "__main__":
    unittest.main()


# ---- r15-R2 结算幂等（审计 #17 自 test_audit_r15_walkforward_settlement.py 拆入）----


class EngineSettlementIdempotencyTest(unittest.TestCase):
    def test_target_past_expiry_does_not_resettle(self) -> None:
        """R2：target 跨到期日仍非零时，不得结算→重开→再结算累积 phantom payoff。
        引擎需 settled-set + 禁止对已到期/已结算合约 reopen。"""
        symbol = "BTC-260103-90000-P"
        dates = pd.date_range("2026-01-02", periods=3, freq="D")
        positions = pd.DataFrame(
            {symbol: [-1.0, -1.0, -1.0], PERP_COL: [0.0, 0.0, 0.0]},
            index=dates,
        )
        marks = pd.DataFrame({symbol: [0.01, 0.0, 0.0]}, index=dates)
        spot = pd.Series([100_000.0, 70_000.0, 70_000.0], index=dates)
        engine = BacktestEngine({
            "account": {"equity_btc": 1.0},
            "backtest": {
                "allow_delivery_price_proxy": True,
                "option_trade_fee_rate": 0.0,
                "option_delivery_rate": 0.0,
                "perp_trade_fee_bps": 0.0,
                "perp_funding_rate_8h": 0.0,
            },
        })
        result = engine.run(
            positions, marks, spot, delivery_prices={symbol: 70_000.0},
        )
        settle = result.events[result.events["event_type"] == "option_settlement"]
        self.assertEqual(len(settle), 1, "同一合约到期只应结算一次")
        # 到期后不得 reopen：该 symbol 最终仓位应为 0
        sym_events = result.events[result.events["instrument"] == symbol]
        self.assertAlmostEqual(float(sym_events.iloc[-1]["position_after"]), 0.0)
