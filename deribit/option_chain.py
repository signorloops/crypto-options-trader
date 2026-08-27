"""Deribit 期权链数据拉取与解析。"""

from __future__ import annotations

from datetime import UTC, datetime

from deribit.rest import DeribitRest
from models.option_math import black_scholes_delta, years_to_expiry
from models.symbols import OptionChainSnapshot, OptionQuote, SymbolMeta


def _expiry_from_ts(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=UTC).strftime("%Y%m%d")


def parse_deribit_instrument(row: dict) -> SymbolMeta | None:
    if not row.get("is_active", True):
        return None
    if row.get("kind") != "option":
        return None

    name = row["instrument_name"]
    parts = name.split("-")
    if len(parts) < 4:
        return None
    underlying_prefix = "-".join(parts[:-3])
    cp = parts[-1]
    cp = cp.upper()[0]

    return SymbolMeta(
        raw_symbol=name,
        underlying=underlying_prefix,
        expiry_str=_expiry_from_ts(row["expiration_timestamp"]),
        strike=float(row["strike"]),
        option_type=cp,
        settle_ccy=row.get("quote_currency") or row.get("settlement_currency", "BTC"),
        tick_size=float(row.get("tick_size", 0.0005)),
        contract_size=float(row.get("contract_size", 1.0)),
        is_active=row.get("is_active", True),
        expiration_timestamp=datetime.fromtimestamp(
            row["expiration_timestamp"] / 1000, tz=UTC,
        ),
        creation_date=(
            datetime.fromtimestamp(row["creation_timestamp"] / 1000, tz=UTC)
            .date()
            .isoformat()
            if row.get("creation_timestamp")
            else None
        ),
    )


def fetch_deribit_option_chain(
    rest: DeribitRest,
    currency: str = "BTC",
    fetch_tickers: bool = False,
) -> OptionChainSnapshot:
    """拉取 Deribit 期权链（优先 book_summary，可选 ticker 补 Greeks）。"""
    instruments = rest.public_get(
        "public/get_instruments",
        {"currency": currency, "kind": "option", "expired": False},
    )
    meta_by_symbol: dict[str, SymbolMeta] = {}
    for row in instruments:
        meta = parse_deribit_instrument(row)
        if meta:
            meta_by_symbol[meta.raw_symbol] = meta

    summaries = rest.public_get(
        "public/get_book_summary_by_currency",
        {"currency": currency, "kind": "option"},
    )

    ticker_by_symbol: dict[str, dict] = {}
    if fetch_tickers:
        for sym in meta_by_symbol:
            try:
                ticker_by_symbol[sym] = rest.public_get(
                    "public/ticker", {"instrument_name": sym}
                )
            except RuntimeError:
                continue

    now = datetime.now(tz=UTC)
    quotes: list[OptionQuote] = []

    for row in summaries:
        sym = row.get("instrument_name") or row.get("symbol")
        if not sym or sym not in meta_by_symbol:
            continue
        meta = meta_by_symbol[sym]
        ticker = ticker_by_symbol.get(sym, {})
        greeks = ticker.get("greeks") or {}
        mark_iv = _normalize_iv(_f(row.get("mark_iv")))
        index_price = _f(row.get("underlying_price") or row.get("index_price"))
        delta = _f(greeks.get("delta"))
        if delta is None and mark_iv is not None and index_price is not None:
            delta = black_scholes_delta(
                index_price,
                meta.strike,
                max(years_to_expiry(meta.expiry_str, now), 1 / 365),
                mark_iv,
                meta.option_type,
            )

        quotes.append(OptionQuote(
            raw_symbol=sym,
            underlying=meta.underlying,
            expiry_str=meta.expiry_str,
            strike=meta.strike,
            option_type=meta.option_type,
            bid_price=_f(row.get("bid_price")),
            ask_price=_f(row.get("ask_price")),
            last_price=_f(row.get("last")),
            mark_price=_f(row.get("mark_price")),
            mark_iv=mark_iv,
            index_price=index_price,
            volume=_f(row.get("volume")),
            open_interest=_f(row.get("open_interest")),
            delta=delta,
            gamma=_f(greeks.get("gamma")),
            vega=_f(greeks.get("vega")),
            theta=_f(greeks.get("theta")),
            bid_iv=_normalize_iv(_f(ticker.get("bid_iv"))),
            ask_iv=_normalize_iv(_f(ticker.get("ask_iv"))),
            bid_size=_f(ticker.get("best_bid_amount")),
            ask_size=_f(ticker.get("best_ask_amount")),
            timestamp=now,
            expiration_timestamp=meta.expiration_timestamp,
            creation_date=meta.creation_date,
        ))

    quotes.sort(key=lambda q: (q.expiry_str, q.strike, q.option_type))
    return OptionChainSnapshot(
        exchange="Deribit",
        underlying=currency,
        timestamp=now,
        quotes=quotes,
        raw={"instruments": instruments, "summaries": summaries},
    )


def _normalize_iv(v: float | None) -> float | None:
    """Deribit 返回百分数 (50.0)，统一为小数 (0.50)。"""
    if v is None:
        return None
    return v / 100.0


def _f(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
