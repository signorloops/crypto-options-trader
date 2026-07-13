"""统一合约与期权链数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class SymbolMeta:
    """单个期权合约元数据。"""

    raw_symbol: str
    underlying: str
    expiry_str: str          # YYYYMMDD
    strike: float
    option_type: str         # C | P
    settle_ccy: str
    tick_size: float = 0.0005
    contract_size: float = 1.0
    is_active: bool = True


@dataclass
class OptionQuote:
    """单个期权合约行情（REST 快照 + 可选 Greeks）。"""

    raw_symbol: str
    underlying: str
    expiry_str: str
    strike: float
    option_type: str
    bid_price: float | None = None
    ask_price: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    last_price: float | None = None
    mark_price: float | None = None
    mark_iv: float | None = None
    bid_iv: float | None = None
    ask_iv: float | None = None
    delta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    theta: float | None = None
    index_price: float | None = None
    volume: float | None = None
    open_interest: float | None = None
    timestamp: datetime | None = None

    @property
    def mid_price(self) -> float | None:
        if self.bid_price is not None and self.ask_price is not None:
            if self.bid_price > 0 and self.ask_price > 0:
                return (self.bid_price + self.ask_price) / 2
        return self.mark_price

    @property
    def mark(self) -> float:
        """Effective BTC valuation: mark_price, else mid_price, else 0.0."""
        return self.mark_price or self.mid_price or 0.0

    @property
    def dte(self) -> int:
        exp = datetime.strptime(self.expiry_str, "%Y%m%d").date()
        today = (self.timestamp or datetime.utcnow()).date()
        return max((exp - today).days, 0)


@dataclass
class OptionChainSnapshot:
    """一次 REST 全量快照。"""

    exchange: str
    underlying: str
    timestamp: datetime
    quotes: list[OptionQuote] = field(default_factory=list)
    raw: Any = None

    def filter(
        self,
        underlying: str | None = None,
        expiry: str | None = None,
        option_type: str | None = None,
    ) -> list[OptionQuote]:
        result = self.quotes
        if underlying:
            result = [q for q in result if _matches_underlying(q.underlying, underlying)]
        if expiry:
            norm = _normalize_expiry(expiry)
            result = [q for q in result if q.expiry_str == norm]
        if option_type:
            result = [q for q in result if q.option_type.upper() == option_type.upper()]
        return sorted(result, key=lambda q: (q.expiry_str, q.strike, q.option_type))


def _compact(s: str) -> str:
    return s.upper().replace("/", "").replace("-", "").replace("_", "")


def _matches_underlying(a: str, b: str) -> bool:
    return _compact(a) == _compact(b) or _compact(a).startswith(_compact(b))


def _normalize_expiry(expiry: str) -> str:
    """支持 YYYYMMDD / YYMMDD / Deribit 风格 18JUN26。"""
    expiry = expiry.strip().upper()
    if len(expiry) == 8 and expiry.isdigit():
        return expiry
    if len(expiry) == 6 and expiry.isdigit():
        return "20" + expiry
    try:
        dt = datetime.strptime(expiry, "%d%b%y")
        return dt.strftime("%Y%m%d")
    except ValueError:
        return expiry
