"""P0-2（交接文档 §6）：BTC 本位 Wheel 的数量守恒（ADR btc-base-wheel）。

- 周 Call ITM 卖币换 USD：空 perp USD 名义 == 到期张数 × 行权价；
- 卖 Call 张数（daily+weekly 合计）≤ 手上的币（权益 − 已换成 USD 的部分）；
- 卖 Put 占用 USD（Σ 张数 × 行权价）≤ 持有的 USD（空 perp 名义）；
- tail/wing 按聚合裸 Put 风险量匹配。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.margin import MarginConfig
from models.perp import InversePerpSpec
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.lots import coin_btc, put_cover_usd, short_perp_usd
from strategy.tail import TailConfig
from strategy.tail_engine.lifecycle import _buy_required_tail
from strategy.tail_engine.state import _exposure, _TailContext, _TailTransition
from strategy.wheel import ShortLeg, WheelConfig, WheelPhase, WheelState, run_wheel_day

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
NOW = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)


def _wide_cfg() -> WheelConfig:
    return WheelConfig(
        iv_rank_min=0.0,
        margin=MarginConfig(
            max_mm_pct_volatile=100.0,
            new_risk_limit_volatile=100.0,
            min_contracts=0.1,
            contracts_per_leg=5.0,
        ),
        perp_spec=SPEC,
        min_sell_premium_btc=0.0,
    )


class QuantityConservationTest(unittest.TestCase):
    def test_expired_call_sells_exactly_contracts_times_strike_usd(self) -> None:
        quote = OptionQuote(
            "BTC-260102-90000-C", "BTC", "20260102", 90_000, "C",
            mark_price=0.12, delta=0.8, index_price=100_000,
            timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        )
        state = WheelState(phase=WheelPhase.SHORT_CALL, shorts=[ShortLeg(quote, 0.12, "weekly", "C", 0.3)])
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig(), perp_spec=SPEC)
        snap = OptionChainSnapshot("Synthetic", "BTC", NOW, [])

        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap, 100_000, 0.0, cfg, return_actions=True,
        )

        self.assertAlmostEqual(short_perp_usd(state.perp_contracts, SPEC), 0.3 * 90_000)
        self.assertEqual(state.phase, WheelPhase.HOLD_USD)

    def test_short_calls_never_exceed_coin_held(self) -> None:
        spot = 100_000.0
        # 1 BTC 权益中 0.5 BTC 已换成 50,000 USD
        state = WheelState(phase=WheelPhase.HOLD_USD, perp_contracts=-5_000.0)
        calls = [
            OptionQuote("BTC-260109-110000-C", "BTC", "20260109", 110_000, "C",
                        mark_price=0.02, delta=0.25, index_price=spot, timestamp=NOW),
            OptionQuote("BTC-260103-105000-C", "BTC", "20260103", 105_000, "C",
                        mark_price=0.02, delta=0.25, index_price=spot, timestamp=NOW),
        ]
        snap = OptionChainSnapshot("Synthetic", "BTC", NOW, calls)

        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap, spot, 0.8, _wide_cfg(),
            regime="volatile", atm_iv=0.5, return_actions=True,
        )

        sold_calls = sum(leg.contracts for leg in state.shorts if leg.option_type == "C")
        self.assertGreater(sold_calls, 0.0)
        self.assertLessEqual(sold_calls, coin_btc(1.0, state.perp_contracts, spot, SPEC) + 1e-9)

    def test_short_puts_never_exceed_usd_held(self) -> None:
        spot = 100_000.0
        state = WheelState(phase=WheelPhase.HOLD_USD, perp_contracts=-9_000.0)  # 90,000 USD
        puts = [
            OptionQuote("BTC-260109-95000-P", "BTC", "20260109", 95_000, "P",
                        mark_price=0.02, delta=-0.25, index_price=spot, timestamp=NOW),
            OptionQuote("BTC-260103-97000-P", "BTC", "20260103", 97_000, "P",
                        mark_price=0.02, delta=-0.25, index_price=spot, timestamp=NOW),
        ]
        snap = OptionChainSnapshot("Synthetic", "BTC", NOW, puts)

        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap, spot, 0.8, _wide_cfg(),
            regime="volatile", atm_iv=0.5, return_actions=True,
        )

        self.assertTrue(any(leg.option_type == "P" for leg in state.shorts))
        self.assertLessEqual(put_cover_usd(state.shorts), short_perp_usd(state.perp_contracts, SPEC) + 1e-6)

    def test_tail_quantity_tracks_aggregate_short_put_quantity(self) -> None:
        now = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        weekly_put = OptionQuote(
            "BTC-260109-90000-P", "BTC", "20260109", 90_000, "P",
            mark_price=0.05, delta=-0.25, index_price=100_000, timestamp=now,
        )
        daily_put = OptionQuote(
            "BTC-260103-95000-P", "BTC", "20260103", 95_000, "P",
            mark_price=0.03, delta=-0.25, index_price=100_000, timestamp=now,
        )
        state = WheelState(shorts=[
            ShortLeg(weekly_put, 0.05, "weekly", "P", 1.0),
            ShortLeg(daily_put, 0.03, "daily", "P", 1.0),
        ])
        state.premium.credit(1.0, "seed", "2026-01-01")
        far_put = OptionQuote(
            "BTC-260306-60000-P", "BTC", "20260306", 60_000, "P",
            mark_price=0.01, delta=-0.12, index_price=100_000, timestamp=now,
        )
        snap = OptionChainSnapshot("Synthetic", "BTC", now, [far_put])
        context = _TailContext(
            state, snap, 100_000.0, pd.Timestamp("2026-01-02 09:00:00"), "2026-01-02",
            1.0, TailConfig(premium_pct_to_tail=1.0), {},
        )
        transition = _TailTransition()

        _buy_required_tail(context, transition, "P", _exposure(state))

        tail_buys = [a for a in transition.actions if a.action_type == "buy_tail"]
        self.assertTrue(tail_buys, "有裸 Put（无 USD 覆盖）时必须买 Put wing")
        # wing 数量必须按聚合裸 Put 风险量匹配，不能固定 contracts_per_leg
        self.assertAlmostEqual(tail_buys[0].quantity_delta, 2.0)


if __name__ == "__main__":
    unittest.main()
