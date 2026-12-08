"""BTC 本位 Wheel 的覆盖账本：BTC（币）与 USD（空 perp）两种「现金」。

币本位账户的计价单位是 BTC，Wheel 的「另一种资产」是 USD（ADR btc-base-wheel）：

- 卖 inverse Call：每张到期最多亏 (S−K)/S < 1 BTC，由账户里的 BTC 天然覆盖
  （cash-secured call）。可卖张数 ≤ 手上的币 = 权益 − 已换成 USD 的部分。
- Call 到期 ITM：现金结算 (S−K)/S BTC，再开 c×K USD 名义的空 perp——两者合起来
  精确复制「以 K 卖出 c 个 BTC、持有 c×K USD」（实物交割等价）。
- 持 USD 时卖 inverse Put：行权价 K_p 的一张 Put 需 K_p USD 覆盖。空 perp N USD 在
  S→0 时赚 N/S BTC，恰好抵消 Put 的 (K_p−S)/S 负债发散——有覆盖的 Put 亏损有界。
- Put 到期 ITM：现金结算 (K_p−S)/S BTC，再平掉 c×K_p USD 空 perp，等价于「用 USD
  以 K_p 买回 c 个 BTC」。

inverse perp 每张固定 contract_size USD 名义，USD 敞口不随 spot 漂移，所以账本
直接按 USD 记（旧「多头 perp 合成 BTC lot」按 BTC 记，rally 后会产生幽灵 cover）。
lot 只记录来源与成本（basis），可卖张数一律由 perp 与短腿现场推导，无分配状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import uuid4

from models.perp import InversePerpSpec

# Deribit BTC inverse option：1 contract ≈ 1 BTC 名义（payoff 以 BTC 计）。
OPTION_CONTRACT_SIZE_BTC = 1.0


@dataclass
class UsdLot:
    """一次「以 K 卖出 BTC 换 USD」的来源记录（Call 行权或冷启动接管）。"""

    lot_id: str
    source_call_symbol: str
    source_settlement_event_id: str
    option_contracts: float
    strike_usd: float
    usd_notional: float
    perp_instrument: str
    perp_contracts_opened: float     # 带符号：空 perp 为负
    opened_at: datetime | None
    remaining_usd: float
    status: Literal["open", "partially_closed", "closed"] = "open"


def new_lot_id() -> str:
    return uuid4().hex


def open_usd_lot(
    *,
    source_call_symbol: str,
    settlement_event_id: str,
    option_contracts: float,
    strike_usd: float,
    perp_instrument: str,
    perp_contracts: float,
    opened_at: datetime | None = None,
    option_contract_size_btc: float = OPTION_CONTRACT_SIZE_BTC,
) -> UsdLot:
    usd = option_contracts * option_contract_size_btc * strike_usd
    return UsdLot(
        lot_id=new_lot_id(),
        source_call_symbol=source_call_symbol,
        source_settlement_event_id=settlement_event_id,
        option_contracts=option_contracts,
        strike_usd=strike_usd,
        usd_notional=usd,
        perp_instrument=perp_instrument,
        perp_contracts_opened=perp_contracts,
        opened_at=opened_at,
        remaining_usd=usd,
    )


def aggregate_short_contracts(shorts: list, option_type: str) -> float:
    return sum(float(leg.contracts) for leg in shorts if leg.option_type == option_type)


def short_perp_usd(perp_contracts: float, spec: InversePerpSpec) -> float:
    """空 perp 的 USD 名义（「手上的 USD」）；多头或零仓为 0。"""
    return max(-float(perp_contracts), 0.0) * spec.contract_size_usd


def put_cover_usd(shorts: list) -> float:
    """已卖 Put 占用的 USD：Σ 张数 × 行权价（买回 BTC 的承诺金额）。"""
    return sum(
        float(leg.contracts) * OPTION_CONTRACT_SIZE_BTC * float(leg.quote.strike)
        for leg in shorts
        if leg.option_type == "P" and leg.contracts > 0
    )


def put_cover_capacity_usd(shorts: list, perp_contracts: float, spec: InversePerpSpec) -> float:
    """尚未被 short Put 占用的 USD（新 Put 可卖张数 = 本值 / 行权价）。"""
    return max(0.0, short_perp_usd(perp_contracts, spec) - put_cover_usd(shorts))


def uncovered_put_contracts(shorts: list, perp_contracts: float, spec: InversePerpSpec) -> float:
    """超出 USD 覆盖的 short Put 张数（按行权价从高到低消耗 USD；BTC 本位下的裸 Put）。"""
    usd = short_perp_usd(perp_contracts, spec)
    naked = 0.0
    puts = sorted(
        (leg for leg in shorts if leg.option_type == "P" and leg.contracts > 0),
        key=lambda leg: -float(leg.quote.strike),
    )
    for leg in puts:
        need = float(leg.contracts) * OPTION_CONTRACT_SIZE_BTC * float(leg.quote.strike)
        used = min(usd, need)
        usd -= used
        if need > used + 1e-9:
            naked += (need - used) / float(leg.quote.strike)
    return naked


def coin_btc(equity_btc: float, perp_contracts: float, spot: float, spec: InversePerpSpec) -> float:
    """手上的币：权益减去已换成 USD 的部分（空 perp USD 名义按现价折 BTC）。"""
    if spot <= 0:
        return 0.0
    return max(float(equity_btc), 0.0) - short_perp_usd(perp_contracts, spec) / spot


def call_cover_capacity_btc(
    shorts: list,
    perp_contracts: float,
    equity_btc: float,
    spot: float,
    spec: InversePerpSpec,
    *,
    option_contract_size_btc: float = OPTION_CONTRACT_SIZE_BTC,
) -> float:
    """尚未被 short Call 占用的币（BTC）：新 Call 可卖张数上限。"""
    used = aggregate_short_contracts(shorts, "C") * option_contract_size_btc
    return max(0.0, coin_btc(equity_btc, perp_contracts, spot, spec) - used)


def reduce_lots_usd(lots: list[UsdLot], usd: float) -> float:
    """Put 行权买回 BTC：按 FIFO 消耗 lot 的剩余 USD，返回实际消耗量。"""
    remaining = max(0.0, usd)
    used = 0.0
    for lot in lots:
        if remaining <= 0 or lot.status == "closed":
            continue
        take = min(lot.remaining_usd, remaining)
        lot.remaining_usd -= take
        if lot.remaining_usd <= 1e-9:
            lot.remaining_usd = 0.0
            lot.status = "closed"
        else:
            lot.status = "partially_closed"
        used += take
        remaining -= take
    return used


def close_lots_when_perp_flat(lots: list[UsdLot]) -> int:
    """perp 已归零后关闭全部 open lot（USD 已全部换回 BTC）。"""
    closed = 0
    for lot in lots:
        if lot.status == "closed":
            continue
        lot.remaining_usd = 0.0
        lot.status = "closed"
        closed += 1
    return closed


def weighted_basis_usd(lots: list[UsdLot]) -> float:
    """open lot 按剩余 USD 加权的卖出价（仅展示/日志用，不约束行权价）。"""
    open_lots = [lot for lot in lots if lot.status != "closed" and lot.remaining_usd > 0]
    total = sum(lot.remaining_usd for lot in open_lots)
    if total <= 0:
        return 0.0
    # 每张 lot 的 BTC 数 = remaining_usd / strike；加权价 = ΣUSD / ΣBTC
    btc = sum(lot.remaining_usd / lot.strike_usd for lot in open_lots if lot.strike_usd > 0)
    return total / btc if btc > 0 else 0.0
