"""统一合约与期权链数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from models.option_math import (
    coerce_utc,
    expiry_date,
    expiry_timestamp_utc,
    hours_to_expiry,
    normalize_expiry_or_none,
)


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
    # 交易所 instrument metadata 的交割时刻（tz-aware UTC）；缺失时由
    # expiration_utc 回退到 expiry_str 的 Deribit 标准 08:00 UTC。
    expiration_timestamp: datetime | None = None
    # Deribit instrument 的创建/上市日期（ISO 格式 YYYY-MM-DD）；用于
    # is_daily_option_expiry_by_creation 区分「周五到期的 daily」与周权。
    creation_date: str | None = None

    @property
    def expiration_utc(self) -> datetime:
        if self.expiration_timestamp is not None:
            return coerce_utc(self.expiration_timestamp)
        return expiry_timestamp_utc(self.expiry_str)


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
    # 交易所 instrument metadata 的交割时刻（tz-aware UTC）；缺失时回退
    # expiry_str 的 Deribit 标准 08:00 UTC（见 expiration_utc）。
    expiration_timestamp: datetime | None = None
    # Deribit instrument 的创建/上市日期（ISO 格式 YYYY-MM-DD）；用于
    # is_daily_option_expiry_by_creation 区分「周五到期的 daily」与周权。
    creation_date: str | None = None

    @property
    def expiration_utc(self) -> datetime:
        if self.expiration_timestamp is not None:
            return coerce_utc(self.expiration_timestamp)
        return expiry_timestamp_utc(self.expiry_str)

    @property
    def hours_to_expiry(self) -> float:
        """距交割的小时数（按 quote timestamp；已交割为负值）。"""
        now = self.timestamp or datetime.now(UTC)
        return hours_to_expiry(self.expiration_utc, now)

    @property
    def mid_price(self) -> float | None:
        if self.bid_price is not None and self.ask_price is not None and self.bid_price > 0 and self.ask_price > 0:
            return (self.bid_price + self.ask_price) / 2
        return self.mark_price

    @property
    def mark(self) -> float:
        """Effective BTC valuation: mark_price, else mid_price, else 0.0."""
        return self.mark_price or self.mid_price or 0.0

    @property
    def dte(self) -> int:
        exp = expiry_date(self.expiry_str)
        today = coerce_utc(self.timestamp or datetime.now(UTC)).date()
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
            norm = normalize_expiry_or_none(expiry)
            result = [q for q in result if q.expiry_str == norm]
        if option_type:
            result = [q for q in result if q.option_type.upper() == option_type.upper()]
        return sorted(result, key=lambda q: (q.expiry_str, q.strike, q.option_type))


def _compact(s: str) -> str:
    return s.upper().replace("/", "").replace("-", "").replace("_", "")


def _matches_underlying(a: str, b: str) -> bool:
    return _compact(a) == _compact(b) or _compact(a).startswith(_compact(b))


def quote_spread_pct(q: OptionQuote) -> float | None:
    """(ask - bid) / mid。bid/ask 缺失或非正时返回 None——缺簿的哨兵方向是领域选择
    （捡尸体视为最紧 0.0 不触发；滚动视为最宽 1.0 不滚动），用 spread_or 带上各自默认值。"""
    if q.bid_price and q.ask_price and q.bid_price > 0 and q.ask_price > 0:
        mid = (q.bid_price + q.ask_price) / 2
        if mid > 0:
            return (q.ask_price - q.bid_price) / mid
    return None


def spread_or(q: OptionQuote, default: float) -> float:
    """quote_spread_pct 的缺簿兜底：spread 为 None 时返回 ``default``。"""
    spread = quote_spread_pct(q)
    return default if spread is None else spread
