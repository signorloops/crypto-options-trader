"""模拟交易所的行情来源：只实现 public 接口。

- TestnetMarket：直连 https://test.deribit.com（真实合约、盘口、指数，需要网络）；
- StaticMarket：离线固定行情（6 个 7 天后到期的 BTC Put + 永续），供 CI 与回归测试。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any

from deribit.rest import ApiError, DeribitRest

PERP = "BTC-PERPETUAL"
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


class TestnetMarket:
    """public 接口原样转发给 Deribit testnet。"""

    __test__ = False  # 名字以 Test 开头：别让 pytest 当成测试类收集

    def __init__(self, timeout: float = 15.0) -> None:
        self._rest = DeribitRest(testnet=True, timeout=timeout)

    def public_get(self, method: str, params: dict | None = None) -> Any:
        return self._rest.public_get(method, params or {})


class StaticMarket:
    """离线固定行情：每个合约两边各 3 档、每档 1 张，价格不随时间变化。

    到期日取「今天 + 7 天」08:00 UTC，测试不会随日期老化。
    """

    def __init__(self, *, spot: float = 100_000.0, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        expiry = (now + timedelta(days=7)).replace(hour=8, minute=0, second=0, microsecond=0)
        self.expiry_ms = int(expiry.timestamp() * 1000)
        tag = f"{expiry.day}{_MONTHS[expiry.month - 1]}{expiry:%y}"
        self.spot = spot
        # 行权价越高 Put 越贵；mid 落在 0.015–0.045 BTC
        self.options: dict[str, float] = {
            f"BTC-{tag}-{strike}-P": 0.015 + 0.006 * i
            for i, strike in enumerate(range(80_000, 92_000, 2_000))
        }

    def _levels(self, name: str) -> tuple[list[list[float]], list[list[float]]]:
        if name == PERP:
            bid, ask, step = self.spot - 5.0, self.spot + 5.0, 0.5
            size = 10_000.0  # USD
        else:
            mid = self.options[name]
            bid, ask, step, size = mid - 0.001, mid + 0.001, 0.0005, 1.0
        bids = [[round(bid - k * step, 6), size] for k in range(3)]
        asks = [[round(ask + k * step, 6), size] for k in range(3)]
        return bids, asks

    def _require(self, name: str) -> None:
        if name != PERP and name not in self.options:
            raise ApiError(f"static market: 未知合约 {name}")

    def public_get(self, method: str, params: dict | None = None) -> Any:
        params = params or {}
        m = method.removeprefix("public/")
        if m == "get_time":
            return int(time.time() * 1000)
        if m == "get_index_price":
            return {"index_price": self.spot}
        if m == "get_instruments":
            return [
                {"instrument_name": name, "expiration_timestamp": self.expiry_ms, "kind": "option",
                 "strike": float(name.split("-")[-2]), "min_trade_amount": 0.1, "tick_size": 0.0005, "contract_size": 1.0}
                for name in self.options
            ]
        if m == "get_instrument":
            name = params["instrument_name"]
            self._require(name)
            if name == PERP:
                return {"instrument_name": PERP, "contract_size": 10, "settlement_currency": "BTC",
                        "tick_size": 0.5, "min_trade_amount": 10}
            return {"instrument_name": name, "expiration_timestamp": self.expiry_ms,
                    "min_trade_amount": 0.1, "tick_size": 0.0005, "contract_size": 1.0}
        if m == "get_book_summary_by_currency":
            return [
                {"instrument_name": name, "bid_price": mid - 0.001, "ask_price": mid + 0.001,
                 "mark_price": mid}
                for name, mid in self.options.items()
            ]
        if m in ("get_order_book", "ticker"):
            name = params["instrument_name"]
            self._require(name)
            bids, asks = self._levels(name)
            mark = self.spot if name == PERP else self.options[name]
            return {"instrument_name": name, "bids": bids, "asks": asks,
                    "best_bid_price": bids[0][0], "best_ask_price": asks[0][0],
                    "mark_price": mark, "index_price": self.spot}
        raise ApiError(f"static market: 未实现 {method}")
