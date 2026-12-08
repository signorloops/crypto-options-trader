"""BTC 本位覆盖容量：Call 由余币覆盖、Put 由持有的 USD（空 perp）覆盖（ADR btc-base-wheel）。"""

from __future__ import annotations

import unittest

from models.perp import InversePerpSpec
from models.symbols import OptionQuote
from strategy.lots import (
    call_cover_capacity_btc,
    coin_btc,
    put_cover_capacity_usd,
    uncovered_put_contracts,
)
from strategy.wheel import ShortLeg

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


def _call_leg(strike: float, contracts: float) -> ShortLeg:
    q = OptionQuote(f"BTC-24JUL26-{int(strike)}-C", "BTC", "20260724", strike, "C",
                    mark_price=0.02, delta=0.25, index_price=100_000)
    return ShortLeg(q, 0.02, "weekly", "C", contracts)


def _put_leg(strike: float, contracts: float) -> ShortLeg:
    q = OptionQuote(f"BTC-24JUL26-{int(strike)}-P", "BTC", "20260724", strike, "P",
                    mark_price=0.02, delta=-0.25, index_price=100_000)
    return ShortLeg(q, 0.02, "weekly", "P", contracts)


class CallCoverTest(unittest.TestCase):
    def test_all_coin_account_covers_equity_minus_sold_calls(self) -> None:
        self.assertAlmostEqual(call_cover_capacity_btc([], 0.0, 1.0, 100_000, SPEC), 1.0)
        shorts = [_call_leg(110_000, 0.4)]
        self.assertAlmostEqual(call_cover_capacity_btc(shorts, 0.0, 1.0, 100_000, SPEC), 0.6)

    def test_usd_held_is_not_coin(self) -> None:
        # 持 50,000 USD（空 perp 5000 张）@100k = 0.5 BTC 已换出
        self.assertAlmostEqual(coin_btc(1.0, -5_000.0, 100_000, SPEC), 0.5)
        self.assertAlmostEqual(call_cover_capacity_btc([], -5_000.0, 1.0, 100_000, SPEC), 0.5)

    def test_capacity_never_negative(self) -> None:
        shorts = [_call_leg(110_000, 2.0)]
        self.assertEqual(call_cover_capacity_btc(shorts, 0.0, 1.0, 100_000, SPEC), 0.0)


class PutCoverTest(unittest.TestCase):
    def test_no_usd_means_no_put_capacity(self) -> None:
        self.assertEqual(put_cover_capacity_usd([], 0.0, SPEC), 0.0)
        self.assertAlmostEqual(uncovered_put_contracts([_put_leg(90_000, 1.0)], 0.0, SPEC), 1.0)

    def test_put_consumes_strike_times_contracts_usd(self) -> None:
        shorts = [_put_leg(90_000, 0.5)]
        self.assertAlmostEqual(put_cover_capacity_usd(shorts, -9_000.0, SPEC), 45_000.0)
        self.assertEqual(uncovered_put_contracts(shorts, -9_000.0, SPEC), 0.0)

    def test_uncovered_counts_from_highest_strike(self) -> None:
        shorts = [_put_leg(80_000, 1.0), _put_leg(100_000, 1.0)]
        # 100,000 USD 先覆盖 100k Put，80k Put 全裸
        self.assertAlmostEqual(uncovered_put_contracts(shorts, -10_000.0, SPEC), 1.0)

    def test_long_perp_gives_no_usd(self) -> None:
        self.assertEqual(put_cover_capacity_usd([], 5_000.0, SPEC), 0.0)


if __name__ == "__main__":
    unittest.main()
