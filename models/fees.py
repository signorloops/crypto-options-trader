"""Deribit 费用规则（带生效日；历史回测按事件日取费率）。

截至交接审查所依据的 BTC inverse 规则（可被配置覆盖）：
  - option trade: MIN(0.0003 BTC, 12.5% × price) × amount
  - daily option delivery: 0
  - 其他 option delivery: 0.015%（以合约名义近似），受 option value cap
  - perp trade: 按 BTC 名义 × bps
  - perp funding: 8h rate 连续计提（日频回测用 elapsed_days 积分）

费率不是永远正确——以 effective_from 分段，正式回测应按账户 tier / 官方更新校准。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


def _as_date(value: Any) -> date:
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
    text = str(value)[:10]
    return date.fromisoformat(text)


@dataclass(frozen=True)
class FeeTier:
    """某一生效日起的费率档。"""

    effective_from: date
    option_trade_fee_btc: float = 0.0003
    option_trade_fee_cap_pct: float = 0.125
    option_delivery_rate: float = 0.00015  # 0.015%
    option_delivery_cap_pct: float = 0.125
    perp_trade_fee_bps: float = 5.0  # 0.05% of BTC notional
    # 8 小时 funding rate；连续计提时按 rate_8h / 8 * hours
    perp_funding_rate_8h: float = 0.0


DEFAULT_TIERS: tuple[FeeTier, ...] = (
    FeeTier(effective_from=date(2000, 1, 1)),
)


@dataclass
class FeeSchedule:
    tiers: tuple[FeeTier, ...] = field(default_factory=lambda: DEFAULT_TIERS)

    @classmethod
    def from_config(cls, cfg: dict | None) -> FeeSchedule:
        """从 backtest 配置构建；保留旧扁平字段作为覆盖。"""
        cfg = cfg or {}
        b = cfg.get("backtest", {})
        # delivery / perp trade 默认 0：旧测试与零成本 smoke 不意外扣费；
        # 正式费率在 config/default.yaml 显式给出。
        base = FeeTier(
            effective_from=date(2000, 1, 1),
            option_trade_fee_btc=float(b.get("option_trade_fee_btc", b.get("option_fee_btc_per_contract", 0.0003))),
            option_trade_fee_cap_pct=float(b.get("option_trade_fee_cap_pct", 0.125)),
            option_delivery_rate=float(b.get("option_delivery_rate", 0.0)),
            option_delivery_cap_pct=float(b.get("option_delivery_cap_pct", 0.125)),
            perp_trade_fee_bps=float(b.get("perp_trade_fee_bps", 0.0)),
            perp_funding_rate_8h=float(
                b.get(
                    "perp_funding_rate_8h",
                    # 旧配置是日频；换算为 8h：daily / 3
                    float(b.get("perp_funding_rate_daily", 0.0)) / 3.0,
                )
            ),
        )
        return cls(tiers=(base,))

    def tier_for(self, as_of: Any) -> FeeTier:
        day = _as_date(as_of)
        applicable = [t for t in self.tiers if t.effective_from <= day]
        if not applicable:
            return self.tiers[0]
        return max(applicable, key=lambda t: t.effective_from)

    def option_trade_fee_btc(self, price_btc: float, amount: float, as_of: Any) -> float:
        """MIN(flat, cap_pct × price) × |amount|。"""
        tier = self.tier_for(as_of)
        qty = abs(float(amount))
        if qty <= 0 or price_btc < 0:
            return 0.0
        per = min(tier.option_trade_fee_btc, tier.option_trade_fee_cap_pct * float(price_btc))
        return per * qty

    def option_delivery_fee_btc(
        self,
        *,
        amount: float,
        option_price_btc: float,
        is_daily: bool,
        as_of: Any,
    ) -> float:
        if is_daily:
            return 0.0
        tier = self.tier_for(as_of)
        qty = abs(float(amount))
        if qty <= 0:
            return 0.0
        raw = tier.option_delivery_rate * qty
        cap = tier.option_delivery_cap_pct * max(float(option_price_btc), 0.0) * qty
        # cap 是「不超过 option value 的 X%」上界；OTM 时 option value=0 → cap=0 →
        # 交割费应为 0（作废期权无交割）。旧 `else raw` 分支会对作废周权收 raw
        # 且费用随 payoff 非单调（审计 F1）。
        return min(raw, cap)

    def perp_trade_fee_btc(self, notional_btc: float, as_of: Any) -> float:
        tier = self.tier_for(as_of)
        return abs(float(notional_btc)) * (tier.perp_trade_fee_bps / 10_000.0)

    def perp_funding_btc(
        self,
        signed_notional_btc: float,
        *,
        elapsed_days: float,
        as_of: Any,
        rate_8h: float | None = None,
    ) -> float:
        """连续计提：funding = -notional × (rate_8h / 8) × hours。

        多头在正 funding rate 下付费（与既有引擎符号约定一致）。
        """
        tier = self.tier_for(as_of)
        rate = tier.perp_funding_rate_8h if rate_8h is None else float(rate_8h)
        if rate == 0.0 or elapsed_days <= 0 or signed_notional_btc == 0:
            return 0.0
        hours = float(elapsed_days) * 24.0
        return -float(signed_notional_btc) * (rate / 8.0) * hours


def is_daily_option_expiry(expiry_str: str) -> bool:
    """无 instrument kind 时的启发式：非周五到期视为 daily（周权/月权多为周五）。

    正式回测应从 Deribit instrument metadata 读取 kind；此启发式仅服务 synthetic smoke。
    """
    from models.option_math import expiry_date

    return expiry_date(expiry_str).weekday() != 4


def is_daily_option_expiry_by_creation(expiry_str: str, creation_date_str: str | None) -> bool:
    """优先用「创建日 → 到期日」的期间差判断 daily；无法确定时回落周五启发式。

    Deribit daily 期权是当日创建、次日或第三日到期（1–2 天）；周权是每周五创建、
    下周五到期（7 天）；月权是月末周五。用创建-到期差 ≤ 2 天判 daily 比
    「非周五=日权」更准——周五到期的 daily（如节假日调整）不再被误收交割费。
    """
    from models.option_math import expiry_date

    expiry = expiry_date(expiry_str)
    if creation_date_str:
        try:
            from datetime import datetime
            creation = datetime.strptime(creation_date_str, "%Y-%m-%d").date()
            delta_days = (expiry - creation).days
            if 0 < delta_days <= 2:
                return True
            if delta_days >= 6:
                return False
        except ValueError:
            pass
    return expiry.weekday() != 4
