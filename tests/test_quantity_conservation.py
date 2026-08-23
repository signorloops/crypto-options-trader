"""P0-2（交接文档 §6）：Put → Perp → Call 数量守恒的最小复现。

Phase 2 验收：Put 接管按合约数守恒；daily+weekly Call 合计不超过 lot；
tail/wing 按聚合短 Put 风险量匹配。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.margin import MarginConfig
from models.perp import InversePerpSpec, btc_exposure_from_contracts, contracts_for_btc_exposure
from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.tail import TailConfig
from strategy.tail_engine.lifecycle import _buy_required_tail
from strategy.tail_engine.state import _exposure, _TailContext, _TailTransition
from strategy.wheel import ShortLeg, WheelConfig, WheelPhase, WheelState, run_wheel_day

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


class QuantityConservationTest(unittest.TestCase):
    def test_expired_put_takeover_matches_expired_quantity(self) -> None:
        quote = OptionQuote(
            "BTC-260102-100000-P",
            "BTC",
            "20260102",
            100_000,
            "P",
            mark_price=0.12,
            delta=-0.8,
            index_price=90_000,
            timestamp=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        )
        state = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(quote, 0.12, "weekly", "P", 0.3)],
        )
        cfg = WheelConfig(iv_rank_min=1.0, margin=MarginConfig(), perp_size_btc=1.0, perp_spec=SPEC)
        snap = OptionChainSnapshot(
            "Synthetic", "BTC", datetime(2026, 1, 2, 9, 0, tzinfo=UTC), [],
        )

        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap, 90_000, 0.0, cfg,
            return_actions=True,
        )

        takeover_btc = btc_exposure_from_contracts(state.perp_contracts, 90_000, SPEC)
        # synthetic_takeover_btc == expired_put_contracts × option_contract_size_btc
        self.assertAlmostEqual(takeover_btc, 0.3 * 1.0)

    def test_short_calls_never_exceed_synthetic_lot(self) -> None:
        spot = 100_000.0
        now = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
        state = WheelState(
            phase=WheelPhase.LONG_PERP,
            perp_contracts=contracts_for_btc_exposure(spot, 1.0, SPEC),
            basis_strike=90_000,
        )
        weekly_call = OptionQuote(
            "BTC-260109-100000-C", "BTC", "20260109", 100_000, "C",
            mark_price=0.02, delta=0.25, index_price=spot, timestamp=now,
        )
        daily_call = OptionQuote(
            "BTC-260103-100000-C", "BTC", "20260103", 100_000, "C",
            mark_price=0.02, delta=0.25, index_price=spot, timestamp=now,
        )
        snap = OptionChainSnapshot("Synthetic", "BTC", now, [weekly_call, daily_call])
        cfg = WheelConfig(
            iv_rank_min=0.0,
            margin=MarginConfig(
                max_mm_pct_volatile=100.0,
                new_risk_limit_volatile=100.0,
                min_contracts=0.1,
                contracts_per_leg=1.0,
            ),
            perp_spec=SPEC,
            min_sell_premium_btc=0.0,
        )

        state, _, _, _ = run_wheel_day(
            state, pd.Timestamp("2026-01-02 09:00:00"), snap, spot, 0.8, cfg,
            regime="volatile", atm_iv=0.5, return_actions=True,
        )

        aggregate_calls = sum(leg.contracts for leg in state.shorts if leg.option_type == "C")
        lot_btc = btc_exposure_from_contracts(state.perp_contracts, spot, SPEC)
        # aggregate_unwinged_short_call_btc <= open_synthetic_perp_lot_btc
        self.assertLessEqual(aggregate_calls, lot_btc + 1e-9)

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
        self.assertTrue(tail_buys, "有短 Put 敞口时必须买 Put wing")
        # wing 数量必须按聚合短 Put 风险量匹配，不能固定 contracts_per_leg
        self.assertAlmostEqual(tail_buys[0].quantity_delta, 2.0)


if __name__ == "__main__":
    unittest.main()
