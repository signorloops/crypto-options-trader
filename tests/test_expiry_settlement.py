"""P0-4（交接文档 §6 / §9 Phase 1 / §10.3）：精确到期时间与 settlement ledger。

Deribit 标准交割为到期日 08:00 UTC（交割价取 07:30–08:00 指数 TWAP）。锁定：
  - 到期日 08:00 UTC 之前不得提前结算；
  - 08:00 UTC 之后结算且只结算一次（幂等，迟到行情不得重复入账）；
  - 周末/跨年到期正常处理；
  - 回测中到期头寸产生带 delivery price 的 settlement ledger event；
  - delivery price 缺失时显式报错或使用带标记的 proxy，绝不静默记 0；
  - daily 选择器不得开出低于 cutoff 的腿；
  - 合成数据日历为 7×24 自然日，日频年化使用 sqrt(365)。
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from accounting.ledger import EventType
from backtest.engine import BacktestEngine
from models.margin import MarginConfig
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.actions import StrategyActionType
from strategy.calendar import pick_sell_leg
from strategy.wheel import ShortLeg, WheelConfig, WheelPhase, WheelState, run_wheel_day

ZERO_COST_CFG = {
    "account": {"equity_btc": 1.0},
    "perp": {"contract_size_usd": 10.0, "settle_ccy": "BTC"},
    "deribit": {"perp_symbol": "BTC-PERPETUAL"},
    "backtest": {
        "option_fee_btc_per_contract": 0.0,
        "option_slippage_pct": 0.0,
        "perp_funding_rate_daily": 0.0,
    },
}

EXPIRY_SYMBOL = "BTC-260102-100000-P"  # 2026-01-02 08:00 UTC 到期


def _weekly_put_state() -> tuple[WheelState, OptionQuote]:
    quote = OptionQuote(
        EXPIRY_SYMBOL,
        "BTC",
        "20260102",
        100_000,
        "P",
        mark_price=0.12,
        delta=-0.8,
        index_price=90_000,
        timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc),
    )
    state = WheelState(
        phase=WheelPhase.SHORT_PUT,
        shorts=[ShortLeg(quote, 0.12, "weekly", "P", 1.0)],
    )
    return state, quote


def _run_at(state: WheelState, quote: OptionQuote, when: str):
    ts = pd.Timestamp(when)  # naive → 显式按 UTC 归一化
    snap_ts = ts.to_pydatetime().replace(tzinfo=timezone.utc)
    snap = OptionChainSnapshot("Synthetic", "BTC", snap_ts, [quote])
    cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig())
    return run_wheel_day(state, ts, snap, 90_000, 0.0, cfg, return_actions=True)


def _settlement_actions(actions) -> list:
    return [a for a in actions if a.action_type == StrategyActionType.OPTION_SETTLEMENT]


class PreciseExpiryTimestampTest(unittest.TestCase):
    def test_expiration_defaults_to_0800_utc(self) -> None:
        from models.symbols import SymbolMeta

        meta = SymbolMeta("BTC-260103-90000-P", "BTC", "20260103", 90_000, "P", "BTC")
        self.assertEqual(meta.expiration_utc, datetime(2026, 1, 3, 8, 0, tzinfo=timezone.utc))

        quote = OptionQuote(
            "BTC-260103-90000-P",
            "BTC",
            "20260103",
            90_000,
            "P",
            timestamp=datetime(2026, 1, 3, 7, 59, 59, tzinfo=timezone.utc),
        )
        self.assertEqual(quote.expiration_utc, datetime(2026, 1, 3, 8, 0, tzinfo=timezone.utc))
        # 到期日 07:59:59 UTC：尚未交割，剩余时间 > 0
        self.assertGreater(quote.hours_to_expiry, 0.0)

    def test_deribit_instrument_carries_exchange_expiration_timestamp(self) -> None:
        from deribit.option_chain import parse_deribit_instrument

        meta = parse_deribit_instrument({
            "is_active": True,
            "kind": "option",
            "instrument_name": "BTC-3JAN26-90000-P",
            "expiration_timestamp": 1767427200000,  # 2026-01-03 08:00:00 UTC
            "strike": 90000,
            "quote_currency": "BTC",
        })

        self.assertIsNotNone(meta)
        self.assertEqual(meta.expiry_str, "20260103")
        self.assertEqual(
            meta.expiration_timestamp,
            datetime(2026, 1, 3, 8, 0, tzinfo=timezone.utc),
        )

    def test_naive_timestamps_are_explicitly_normalized_to_utc(self) -> None:
        from models.option_math import hours_to_expiry, settlement_due

        expiration = datetime(2026, 1, 3, 8, 0, tzinfo=timezone.utc)
        self.assertFalse(settlement_due(expiration, datetime(2026, 1, 3, 7, 59, 59)))
        self.assertTrue(settlement_due(expiration, pd.Timestamp("2026-01-03 08:00:00")))
        self.assertAlmostEqual(
            hours_to_expiry(expiration, datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc)),
            24.0,
        )


class WheelSettlementTimingTest(unittest.TestCase):
    def test_no_settlement_before_0800_utc_on_expiry_day(self) -> None:
        for when in ("2026-01-02 07:29:00", "2026-01-02 07:30:00", "2026-01-02 07:59:59"):
            state, quote = _weekly_put_state()
            state, positions, _, actions = _run_at(state, quote, when)
            self.assertEqual(
                _settlement_actions(actions),
                [],
                f"{when} 不得提前结算",
            )
            self.assertEqual(len(state.shorts), 1, f"{when} 腿应仍然存续")
            self.assertEqual(state.perp_contracts, 0.0)

    def test_settlement_fires_at_and_after_0800_utc(self) -> None:
        expected_payoff = (100_000 - 90_000) / 90_000
        for when in ("2026-01-02 08:00:00", "2026-01-02 08:00:01"):
            state, quote = _weekly_put_state()
            state, positions, _, actions = _run_at(state, quote, when)
            settlements = _settlement_actions(actions)
            self.assertEqual(len(settlements), 1, f"{when} 应结算且只结算一次")
            self.assertAlmostEqual(settlements[0].cashflow_btc, -expected_payoff)
            self.assertEqual(state.shorts, [])
            self.assertGreater(state.perp_contracts, 0.0)

    def test_settlement_replay_does_not_double_count(self) -> None:
        state, quote = _weekly_put_state()
        state, _, _, first_actions = _run_at(state, quote, "2026-01-02 08:00:01")
        spent_after_first = state.premium.total_spent_btc

        state, _, _, second_actions = _run_at(state, quote, "2026-01-03 09:00:00")

        self.assertEqual(len(_settlement_actions(first_actions)), 1)
        self.assertEqual(_settlement_actions(second_actions), [])
        self.assertEqual(state.premium.total_spent_btc, spent_after_first)


class BacktestSettlementLedgerTest(unittest.TestCase):
    """复现交接文档 §11 漏记：到期跨过缺行/周末时 payoff 不得丢失。"""

    SYMBOL = "BTC-260103-90000-P"  # 周六 2026-01-03 08:00 UTC 到期

    def _inputs(self, extra_row: bool = False):
        dates = ["2026-01-02", "2026-01-05"] + (["2026-01-06"] if extra_row else [])
        index = pd.to_datetime(dates)
        positions = pd.DataFrame({self.SYMBOL: [-1.0] + [0.0] * (len(dates) - 1)}, index=index)
        marks = pd.DataFrame({self.SYMBOL: [0.01] + [0.0] * (len(dates) - 1)}, index=index)
        spot = pd.Series([100_000.0] + [70_000.0] * (len(dates) - 1), index=index)
        return positions, marks, spot

    def test_weekend_expiry_settles_once_with_delivery_price(self) -> None:
        positions, marks, spot = self._inputs()
        engine = BacktestEngine(ZERO_COST_CFG)

        result = engine.run(positions, marks, spot, delivery_prices={self.SYMBOL: 70_000.0})

        payoff = (90_000 - 70_000) / 70_000  # 0.285714286
        settle = result.events[result.events["event_type"] == EventType.OPTION_SETTLEMENT.value]
        self.assertEqual(len(settle), 1, "到期头寸必须产生一次且仅一次 settlement event")
        row = settle.iloc[0]
        self.assertEqual(row["instrument"], self.SYMBOL)
        self.assertAlmostEqual(row["cashflow_btc"], -payoff)
        self.assertEqual(row["position_after"], 0.0)
        metadata = json.loads(row["metadata"])
        self.assertEqual(metadata["delivery_price"], 70_000.0)
        self.assertFalse(metadata["delivery_price_proxy"])
        self.assertEqual(metadata["settlement_event_id"], f"{self.SYMBOL}|20260103")
        # 经济 PnL = 权利金 0.01 − 赔付 0.285714286 = −0.275714286（文档复现值）
        self.assertAlmostEqual(result.pnl.iloc[-1]["cumulative_pnl"], 0.01 - payoff)

    def test_settlement_fires_once_across_multiple_post_expiry_rows(self) -> None:
        positions, marks, spot = self._inputs(extra_row=True)
        engine = BacktestEngine(ZERO_COST_CFG)

        result = engine.run(positions, marks, spot, delivery_prices={self.SYMBOL: 70_000.0})

        settle = result.events[result.events["event_type"] == EventType.OPTION_SETTLEMENT.value]
        self.assertEqual(len(settle), 1, "迟到/多行数据不得造成重复结算")

    def test_missing_delivery_price_fails_loud(self) -> None:
        positions, marks, spot = self._inputs()
        engine = BacktestEngine(ZERO_COST_CFG)  # 默认不允许 proxy

        with self.assertRaisesRegex(RuntimeError, "交割价|delivery_price"):
            engine.run(positions, marks, spot)

    def test_delivery_price_proxy_is_explicitly_disclosed(self) -> None:
        positions, marks, spot = self._inputs()
        cfg = {
            **ZERO_COST_CFG,
            "backtest": {**ZERO_COST_CFG["backtest"], "allow_delivery_price_proxy": True},
        }
        engine = BacktestEngine(cfg)

        result = engine.run(positions, marks, spot)

        settle = result.events[result.events["event_type"] == EventType.OPTION_SETTLEMENT.value]
        self.assertEqual(len(settle), 1)
        metadata = json.loads(settle.iloc[0]["metadata"])
        self.assertTrue(metadata["delivery_price_proxy"])
        self.assertEqual(metadata["delivery_price"], 70_000.0)


class DailySelectorCutoffTest(unittest.TestCase):
    NOW = datetime(2026, 7, 17, 9, 0, tzinfo=timezone.utc)  # 到期日，已交割

    def _quote(self, symbol: str, expiry: str) -> OptionQuote:
        return OptionQuote(
            symbol,
            "BTC",
            expiry,
            100_000,
            "P",
            mark_price=0.02,
            delta=-0.25,
            index_price=100_000,
            timestamp=self.NOW,
        )

    def test_never_opens_an_already_settled_leg(self) -> None:
        expired_today = self._quote("BTC-260717-100000-P", "20260717")

        selected = pick_sell_leg(
            [expired_today],
            "P",
            tenor="daily",
            daily_max_dte=3,
            min_premium_btc=0.0,
        )

        self.assertIsNone(selected, "已交割（hours_to_expiry <= 0）的合约永远不可开仓")

    def test_minimum_hours_to_expiry_cutoff(self) -> None:
        expired_today = self._quote("BTC-260717-100000-P", "20260717")
        tomorrow = self._quote("BTC-260718-100000-P", "20260718")  # 剩 23h

        selected = pick_sell_leg(
            [expired_today, tomorrow],
            "P",
            tenor="daily",
            daily_max_dte=3,
            min_premium_btc=0.0,
            minimum_hours_to_expiry=20.0,
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected.raw_symbol, "BTC-260718-100000-P")


class CalendarConventionTest(unittest.TestCase):
    def test_synthetic_calendar_covers_weekends(self) -> None:
        from step1_data import generate_synthetic_option_chain

        underlying, _ = generate_synthetic_option_chain(trading_days=14, seed=1)

        weekdays = set(pd.DatetimeIndex(underlying.index).weekday)
        self.assertTrue({5, 6} & weekdays, "BTC 7×24 交易，合成日历必须包含周六/周日")

    def test_realized_vol_annualized_with_365(self) -> None:
        from strategy.regime import realized_vol

        close = pd.Series([100.0, 101.0, 99.0, 102.0, 98.0, 100.5, 99.5])
        rv = realized_vol(close, window=6)

        log_ret = np.log(close / close.shift(1)).dropna()
        expected = float(log_ret.std()) * np.sqrt(365)
        self.assertAlmostEqual(float(rv.iloc[-1]), expected)


if __name__ == "__main__":
    unittest.main()
