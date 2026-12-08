"""Option symbol parsing and BTC-settled option math."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from math import erf, log, sqrt
from typing import Any

# Deribit 标准交割时间：到期日 08:00 UTC（交割价为 07:30–08:00 UTC 指数 TWAP）。
DERIBIT_SETTLEMENT_HOUR_UTC = 8


@dataclass(frozen=True)
class ParsedOptionSymbol:
    raw_symbol: str
    underlying: str
    expiry_str: str
    strike: float
    option_type: str


_RAW_RE = re.compile(
    r"^(?P<underlying>.+)-(?P<expiry>[0-9]{6}|[0-9]{8}|[0-9]{1,2}[A-Z]{3}[0-9]{2})-"
    r"(?P<strike>[0-9]+(?:\.[0-9]+)?)-(?P<option_type>[CP])$"
)


_MONTH_ABBR = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def normalize_expiry(expiry: str) -> str:
    expiry = expiry.strip().upper()
    if len(expiry) == 8 and expiry.isdigit():
        return expiry
    if len(expiry) == 6 and expiry.isdigit():
        return "20" + expiry
    # DDMMMYY（Deribit 格式）：用显式英文月份表解析，避免依赖 LC_TIME——
    # 非英文 locale 下 strptime("%d%b%y") 会因 %b 失配而崩溃（实盘部署风险）。
    m = re.match(r"^(\d{1,2})([A-Z]{3})(\d{2})$", expiry)
    if m:
        month = _MONTH_ABBR.get(m.group(2))
        if month is None:
            raise ValueError(f"无法解析月份缩写: {expiry!r}")
        return f"20{int(m.group(3)):02d}{month:02d}{int(m.group(1)):02d}"
    dt = datetime.strptime(expiry, "%d%b%y")
    return dt.strftime("%Y%m%d")


def normalize_expiry_or_none(expiry: str) -> str | None:
    """normalize_expiry 的容错版：畸形输入返回 None（供 filter 等优雅退化场景）。"""
    try:
        return normalize_expiry(expiry)
    except ValueError:
        return None


def parse_option_symbol(symbol: str) -> ParsedOptionSymbol | None:
    match = _RAW_RE.match(symbol)
    if not match:
        return None
    return ParsedOptionSymbol(
        raw_symbol=symbol,
        underlying=match.group("underlying"),
        expiry_str=normalize_expiry(match.group("expiry")),
        strike=float(match.group("strike")),
        option_type=match.group("option_type").upper(),
    )


def coerce_date(value: Any) -> date:
    """任意日期载体 → date。项目内唯一的日期归一化出口（models/fees 的
    _as_date 已并入：ISO 字符串分支由 fromisoformat 承担，Py≥3.11 同时
    接受 YYYY-MM-DD 与紧凑 YYYYMMDD；.date() 调用失败时回落字符串解析）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if hasattr(value, "to_pydatetime"):
        return value.to_pydatetime().date()
    if hasattr(value, "date") and callable(value.date):
        try:
            return value.date()
        except TypeError:
            pass
    return date.fromisoformat(str(value)[:10])


def expiry_date(expiry_str: str) -> date:
    return datetime.strptime(normalize_expiry(expiry_str), "%Y%m%d").date()


def dte_at(expiry_str: str, valuation_date: Any) -> int:
    return max((expiry_date(expiry_str) - coerce_date(valuation_date)).days, 0)


def years_to_expiry(expiry_str: str, valuation_date: Any) -> float:
    return dte_at(expiry_str, valuation_date) / 365.0


def is_after_expiry(expiry_str: str, valuation_date: Any) -> bool:
    return coerce_date(valuation_date) > expiry_date(expiry_str)


def is_expiry_date(expiry_str: str, valuation_date: Any) -> bool:
    return coerce_date(valuation_date) == expiry_date(expiry_str)


def coerce_utc(value: Any) -> datetime:
    """归一化为 timezone-aware UTC datetime。

    项目内 tz-naive 时间戳一律按 UTC 语义显式归一化（ pd.Timestamp normalize
    产生的午夜、datetime.combine 等），带时区的输入转换到 UTC。
    """
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def expiry_timestamp_utc(expiry_str: str) -> datetime:
    """到期日的 Deribit 标准交割时刻（08:00 UTC）。

    仅为 fallback：实盘应以交易所 instrument metadata 的 expiration_timestamp
    为准（SymbolMeta/OptionQuote.expiration_timestamp），不要只从 symbol 推日期。
    """
    d = expiry_date(expiry_str)
    return datetime.combine(d, time(DERIBIT_SETTLEMENT_HOUR_UTC), tzinfo=UTC)


DEFAULT_DECISION_HOUR_UTC = 9
"""wheel.decision_hour_utc 的全项目唯一 fallback（审计 #6/#10）。

config/default.yaml 是配置事实源；此常量只用于 cfg 缺键时的兜底。
放 models/option_math（纯数学、零下游依赖），backtest engine 与
strategy/run_trade 都能导入而不引入跨包重依赖。"""


def settlement_due(expiration_ts: Any, now: Any) -> bool:
    """交割时刻是否已到（>=）。expiration_ts 为交易所确认的交割时间戳。"""
    return coerce_utc(now) >= coerce_utc(expiration_ts)


def is_settled(expiry: Any, decision_ts: Any) -> bool:
    """期权是否已过 Deribit 交割时刻（08:00 UTC）——全项目唯一结算判定谓词。

    审计 #8：此前三处 scanner 各写各的（wheel/backtest 用 timestamp 规则、
    tail 用 date-only `dte_at(...) != 0`），decision_hour_utc < 8 时同一天
    会「删掉到期 wing、保留同到期 ITM 短腿」。收口为单一实现：
    - expiry 可传交易所时间戳（OptionQuote.expiration_utc，首选）或到期日
      字符串（fallback 到 expiry_timestamp_utc 的 08:00 UTC）；
    - decision_ts 用决策时刻时间戳（含 decision_hour_utc），而非裸日期。
    """
    if isinstance(expiry, str):
        expiry = expiry_timestamp_utc(expiry)
    return settlement_due(expiry, decision_ts)


def hours_to_expiry(expiration_ts: Any, now: Any) -> float:
    """距交割的小时数；已交割为负值。"""
    return (coerce_utc(expiration_ts) - coerce_utc(now)).total_seconds() / 3600.0


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + erf(x / sqrt(2.0)))


# 结算价来源：标量 = 当日交割价（研究路径逐日传入）；Mapping = 按到期日查的交易所
# 交割价表（键 "YYYY-MM-DD"，实盘 public/get_delivery_prices）；None = 无交易所价。
SettlementPrices = float | Mapping[str, float] | None


def resolve_settlement_price(
    expiry_str: str,
    delivery: SettlementPrices,
    fallback: float,
) -> tuple[float, bool]:
    """返回 (结算价, 是否交易所交割价)。

    Mapping 按该腿自己的到期日查价（硬伤审查 #6）：漏跑数日后补结算时，旧实现
    对所有已到期腿统一用「当日」价，早到期的腿用错价，可翻转 ITM/OTM。
    """
    if isinstance(delivery, Mapping):
        value = delivery.get(expiry_date(expiry_str).isoformat())
        if value is not None and float(value) > 0:
            return float(value), True
        return float(fallback), False
    if delivery is not None and float(delivery) > 0:
        return float(delivery), True
    return float(fallback), False


def option_payoff_btc(spot: float, strike: float, option_type: str) -> float:
    if spot <= 0:
        return 0.0
    if option_type.upper() == "C":
        return max(spot - strike, 0.0) / spot
    return max(strike - spot, 0.0) / spot


def black_scholes_price_btc(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    option_type: str,
) -> float:
    if spot <= 0 or strike <= 0:
        return 0.0
    if t_years <= 0 or iv <= 0:
        return option_payoff_btc(spot, strike, option_type)

    vol_sqrt_t = iv * sqrt(t_years)
    d1 = (log(spot / strike) + 0.5 * iv * iv * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    price_usd = spot * norm_cdf(d1) - strike * norm_cdf(d2) if option_type.upper() == "C" else strike * norm_cdf(-d2) - spot * norm_cdf(-d1)
    return max(price_usd / spot, 0.0)


def black_scholes_delta(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    option_type: str,
) -> float:
    if spot <= 0 or strike <= 0:
        return 0.0
    opt = option_type.upper()
    if t_years <= 0 or iv <= 0:
        if opt == "C":
            return 1.0 if spot > strike else 0.0
        return -1.0 if spot < strike else 0.0

    d1 = (log(spot / strike) + 0.5 * iv * iv * t_years) / (iv * sqrt(t_years))
    nd1 = norm_cdf(d1)
    return nd1 if opt == "C" else nd1 - 1.0


def theoretical_mark_btc(
    symbol: str,
    spot: float,
    valuation_date: Any,
    iv: float,
) -> float:
    parsed = parse_option_symbol(symbol)
    if parsed is None:
        return 0.0
    if is_after_expiry(parsed.expiry_str, valuation_date):
        return 0.0
    if is_expiry_date(parsed.expiry_str, valuation_date):
        return option_payoff_btc(spot, parsed.strike, parsed.option_type)
    return black_scholes_price_btc(
        spot,
        parsed.strike,
        years_to_expiry(parsed.expiry_str, valuation_date),
        iv,
        parsed.option_type,
    )
