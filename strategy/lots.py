"""Synthetic exposure lot：Put 结算 → Perp 合成敞口 → Call 配平的数量账本。

Inverse option 每张合约对应 OPTION_CONTRACT_SIZE_BTC 的 BTC 名义；
到期 ITM short Put 开出的 Perp 必须以该数量守恒，不能套固定 perp_size_btc。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import uuid4

from models.perp import InversePerpSpec, btc_exposure_from_contracts

# Deribit BTC inverse option：1 contract ≈ 1 BTC 名义（payoff 以 BTC 计）。
OPTION_CONTRACT_SIZE_BTC = 1.0


@dataclass
class SyntheticExposureLot:
    lot_id: str
    source_put_symbol: str
    source_settlement_event_id: str
    option_contracts: float
    option_contract_size_btc: float
    synthetic_btc: float
    perp_instrument: str
    perp_contracts_opened: float
    perp_reference_price: float
    basis_strike_usd: float
    opened_at: datetime | None
    remaining_synthetic_btc: float
    matched_short_call_btc: float
    status: Literal["open", "partially_closed", "closed"] = "open"

    @property
    def unmatched_btc(self) -> float:
        return max(0.0, self.remaining_synthetic_btc - self.matched_short_call_btc)


def new_lot_id() -> str:
    return uuid4().hex


def open_synthetic_lot(
    *,
    source_put_symbol: str,
    settlement_event_id: str,
    option_contracts: float,
    option_contract_size_btc: float = OPTION_CONTRACT_SIZE_BTC,
    perp_instrument: str,
    perp_contracts: float,
    perp_reference_price: float,
    basis_strike_usd: float,
    opened_at: datetime | None = None,
) -> SyntheticExposureLot:
    synthetic_btc = option_contracts * option_contract_size_btc
    return SyntheticExposureLot(
        lot_id=new_lot_id(),
        source_put_symbol=source_put_symbol,
        source_settlement_event_id=settlement_event_id,
        option_contracts=option_contracts,
        option_contract_size_btc=option_contract_size_btc,
        synthetic_btc=synthetic_btc,
        perp_instrument=perp_instrument,
        perp_contracts_opened=perp_contracts,
        perp_reference_price=perp_reference_price,
        basis_strike_usd=basis_strike_usd,
        opened_at=opened_at,
        remaining_synthetic_btc=synthetic_btc,
        matched_short_call_btc=0.0,
        status="open",
    )


def aggregate_short_contracts(shorts: list, option_type: str) -> float:
    return sum(float(leg.contracts) for leg in shorts if leg.option_type == option_type)


def open_synthetic_btc(lots: list[SyntheticExposureLot], perp_contracts: float, spot: float, spec: InversePerpSpec) -> float:
    """当前可用作 Call cover 的合成 BTC 总量。

    lot 以固定 BTC 记账，inverse perp 的 BTC 等价随 spot 漂移；必须以实际
    perp 敞口为硬上限，避免 rally 后「幽灵 lot」虚增 cover。
    """
    perp_btc = btc_exposure_from_contracts(perp_contracts, spot, spec)
    open_lots = [lot for lot in lots if lot.status != "closed"]
    if not open_lots:
        return perp_btc
    lot_btc = sum(max(0.0, lot.remaining_synthetic_btc) for lot in open_lots)
    return min(lot_btc, perp_btc)


def call_cover_capacity_btc(
    lots: list[SyntheticExposureLot],
    shorts: list,
    perp_contracts: float,
    spot: float,
    spec: InversePerpSpec,
    *,
    option_contract_size_btc: float = OPTION_CONTRACT_SIZE_BTC,
) -> float:
    """尚未被 short Call 占用的 cover 容量（BTC）。"""
    perp_btc = btc_exposure_from_contracts(perp_contracts, spot, spec)
    open_lots = [lot for lot in lots if lot.status != "closed"]
    short_call_btc = aggregate_short_contracts(shorts, "C") * option_contract_size_btc
    if open_lots:
        unmatched = sum(lot.unmatched_btc for lot in open_lots)
        # inverse perp 的 BTC 敞口随 spot 上涨而缩小（perp_btc = contracts*10/spot），
        # 但 lot.matched_short_call_btc 按固定 BTC 记账不缩；必须从 perp_btc 扣减已
        # 被占用的 matched，否则 rally 后新增卖 Call 会越过实际 perp 对冲量变裸 Call
        # （审计 L1）。与无 lot 分支 max(0, perp_btc - matched) 对称。
        lot_matched = sum(max(0.0, lot.matched_short_call_btc) for lot in open_lots)
        # 审计 E4/F1：perp=0 时开出的 Call 永不进 lot.matched；建 lot 后若只看
        # lot_matched 会看不见这些孤儿 Call → capacity 高估。有效占用取二者上界。
        matched = max(lot_matched, short_call_btc)
        return max(0.0, min(unmatched, perp_btc - matched))
    return max(0.0, perp_btc - short_call_btc)


def close_lots_when_perp_flat(lots: list[SyntheticExposureLot]) -> int:
    """perp 已全平后强制关闭全部 open lot，消除 spot 漂移留下的幽灵剩余。"""
    closed = 0
    for lot in lots:
        if lot.status == "closed":
            continue
        lot.remaining_synthetic_btc = 0.0
        lot.matched_short_call_btc = 0.0
        lot.status = "closed"
        closed += 1
    return closed


def allocate_call_cover(lots: list[SyntheticExposureLot], call_btc: float) -> float:
    """按 FIFO 把 short Call 名义分配到 lot；返回实际分配量。"""
    remaining = max(0.0, call_btc)
    allocated = 0.0
    for lot in lots:
        if remaining <= 0 or lot.status == "closed":
            continue
        room = lot.unmatched_btc
        if room <= 0:
            continue
        take = min(room, remaining)
        lot.matched_short_call_btc += take
        allocated += take
        remaining -= take
    return allocated


def release_call_cover(lots: list[SyntheticExposureLot], call_btc: float) -> float:
    """Call 平仓/OTM 到期时释放 allocation（LIFO，与最近开仓配对）。"""
    remaining = max(0.0, call_btc)
    released = 0.0
    for lot in reversed(lots):
        if remaining <= 0 or lot.status == "closed":
            continue
        take = min(lot.matched_short_call_btc, remaining)
        lot.matched_short_call_btc -= take
        released += take
        remaining -= take
    return released


def reduce_lots_on_itm_call(lots: list[SyntheticExposureLot], call_btc: float) -> float:
    """ITM Call 结算：按比例关闭 lot 剩余合成敞口，返回关闭的 BTC 量。"""
    remaining = max(0.0, call_btc)
    closed_btc = 0.0
    for lot in lots:
        if remaining <= 0 or lot.status == "closed":
            continue
        take = min(lot.remaining_synthetic_btc, remaining)
        lot.remaining_synthetic_btc -= take
        # matched 已在腿移除时 release；此处只缩减 remaining
        if lot.remaining_synthetic_btc <= 1e-12:
            lot.remaining_synthetic_btc = 0.0
            lot.matched_short_call_btc = 0.0
            lot.status = "closed"
        else:
            lot.status = "partially_closed"
        closed_btc += take
        remaining -= take
    return closed_btc
