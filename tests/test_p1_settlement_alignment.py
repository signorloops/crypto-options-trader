"""P1-11 回归：Wheel/尾部结算价必须与 engine 交割价对齐。"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

import pandas as pd

from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.tail import TailConfig
from strategy.tail_engine.lifecycle import _settle_expired_wings
from strategy.tail_engine.state import _TailContext, _TailTransition
from strategy.wheel import WheelState


def _put(symbol: str, expiry: str, strike: float) -> OptionQuote:
    return OptionQuote(symbol, "BTC", expiry, strike, "P",
                       mark_price=0.01, timestamp=datetime(2026, 7, 10, 9, 0, tzinfo=UTC))


class SettlementPriceAlignmentTest(unittest.TestCase):
    def test_settle_expired_wings_uses_delivery_price_over_spot(self) -> None:
        # spot=100k（决策价）vs delivery=80k（交割价）：ITM 判定翻转
        # put 90k：spot 100k → OTM（payoff 0）；delivery 80k → ITM（payoff (90-80)/80=0.125）
        wing = _put("BTC-260710-90000-P", "20260710", 90_000)
        st = WheelState()
        st.premium.credit(1.0, "seed", "2026-07-09")
        ctx = _TailContext(
            state=st,
            snapshot=OptionChainSnapshot("test", "BTC", datetime(2026, 7, 10, 9, 0, tzinfo=UTC), [wing]),
            spot=100_000.0,
            date=pd.Timestamp("2026-07-10"),
            date_string="2026-07-10",
            contracts=1.0,
            config=TailConfig(),
            raw_config={},
        )
        transition = _TailTransition(wings={"P": (wing, 1.0)})

        _settle_expired_wings(ctx, transition, delivery_price=80_000.0)

        # 按交割价 80k 结算：payoff = (90000-80000)/80000 = 0.125 BTC
        self.assertAlmostEqual(transition.wings.get("P", (None, None))[1] or 0.0, 0.0)
        action = transition.actions[0]
        self.assertAlmostEqual(action.cashflow_btc, 0.125)
        self.assertAlmostEqual(action.metadata["spot"], 80_000.0)

    def test_settle_expired_wings_falls_back_to_spot_without_delivery(self) -> None:
        wing = _put("BTC-260710-90000-P", "20260710", 90_000)
        st = WheelState()
        ctx = _TailContext(
            state=st,
            snapshot=OptionChainSnapshot("test", "BTC", datetime(2026, 7, 10, 9, 0, tzinfo=UTC), [wing]),
            spot=100_000.0,
            date=pd.Timestamp("2026-07-10"),
            date_string="2026-07-10",
            contracts=1.0,
            config=TailConfig(),
            raw_config={},
        )
        transition = _TailTransition(wings={"P": (wing, 1.0)})

        _settle_expired_wings(ctx, transition, delivery_price=None)

        # spot=100k，put 90k OTM → payoff 0
        action = transition.actions[0]
        self.assertAlmostEqual(action.cashflow_btc, 0.0)


if __name__ == "__main__":
    unittest.main()
