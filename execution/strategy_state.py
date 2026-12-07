"""Committed live WheelState / wings 序列化与成交对账。

P0-5 MVP：快照式 canonical strategy state，嵌在 LiveExecutionState.strategy。
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime
from typing import Any

from execution.fills import option_fill_cashflow
from models.instruments import PERP_COL
from models.option_math import coerce_utc
from models.symbols import OptionQuote
from strategy.lots import (
    OPTION_CONTRACT_SIZE_BTC,
    SyntheticExposureLot,
    close_lots_when_perp_flat,
    open_synthetic_lot,
    release_call_cover,
)
from strategy.premium_pool import PremiumPool
from strategy.wheel import ShortLeg, WheelPhase, WheelState, sync_phase

logger = logging.getLogger(__name__)


def _dt_to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return coerce_utc(value).isoformat()


def _dt_from_iso(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    return coerce_utc(value)


def quote_to_dict(quote: OptionQuote) -> dict[str, Any]:
    return {
        "raw_symbol": quote.raw_symbol,
        "underlying": quote.underlying,
        "expiry_str": quote.expiry_str,
        "strike": float(quote.strike),
        "option_type": quote.option_type,
        "bid_price": quote.bid_price,
        "ask_price": quote.ask_price,
        "bid_size": quote.bid_size,
        "ask_size": quote.ask_size,
        "last_price": quote.last_price,
        "mark_price": quote.mark_price,
        "mark_iv": quote.mark_iv,
        "bid_iv": quote.bid_iv,
        "ask_iv": quote.ask_iv,
        "delta": quote.delta,
        "gamma": quote.gamma,
        "vega": quote.vega,
        "theta": quote.theta,
        "index_price": quote.index_price,
        "volume": quote.volume,
        "open_interest": quote.open_interest,
        "timestamp": _dt_to_iso(quote.timestamp),
        "expiration_timestamp": _dt_to_iso(quote.expiration_timestamp),
    }


def quote_from_dict(payload: dict[str, Any]) -> OptionQuote:
    return OptionQuote(
        raw_symbol=str(payload["raw_symbol"]),
        underlying=str(payload["underlying"]),
        expiry_str=str(payload["expiry_str"]),
        strike=float(payload["strike"]),
        option_type=str(payload["option_type"]),
        bid_price=payload.get("bid_price"),
        ask_price=payload.get("ask_price"),
        bid_size=payload.get("bid_size"),
        ask_size=payload.get("ask_size"),
        last_price=payload.get("last_price"),
        mark_price=payload.get("mark_price"),
        mark_iv=payload.get("mark_iv"),
        bid_iv=payload.get("bid_iv"),
        ask_iv=payload.get("ask_iv"),
        delta=payload.get("delta"),
        gamma=payload.get("gamma"),
        vega=payload.get("vega"),
        theta=payload.get("theta"),
        index_price=payload.get("index_price"),
        volume=payload.get("volume"),
        open_interest=payload.get("open_interest"),
        timestamp=_dt_from_iso(payload.get("timestamp")),
        expiration_timestamp=_dt_from_iso(payload.get("expiration_timestamp")),
    )


def premium_to_dict(pool: PremiumPool) -> dict[str, Any]:
    return {
        "balance_btc": float(pool.balance_btc),
        "total_earned_btc": float(pool.total_earned_btc),
        "total_spent_btc": float(pool.total_spent_btc),
        "overdraft_btc": float(pool.overdraft_btc),
        "ledger": list(pool.ledger),
    }


def premium_from_dict(payload: dict[str, Any] | None) -> PremiumPool:
    payload = payload or {}
    return PremiumPool(
        balance_btc=float(payload.get("balance_btc", 0.0)),
        total_earned_btc=float(payload.get("total_earned_btc", 0.0)),
        total_spent_btc=float(payload.get("total_spent_btc", 0.0)),
        overdraft_btc=float(payload.get("overdraft_btc", 0.0)),
        ledger=list(payload.get("ledger") or []),
    )


def lot_to_dict(lot: SyntheticExposureLot) -> dict[str, Any]:
    return {
        "lot_id": lot.lot_id,
        "source_put_symbol": lot.source_put_symbol,
        "source_settlement_event_id": lot.source_settlement_event_id,
        "option_contracts": float(lot.option_contracts),
        "option_contract_size_btc": float(lot.option_contract_size_btc),
        "synthetic_btc": float(lot.synthetic_btc),
        "perp_instrument": lot.perp_instrument,
        "perp_contracts_opened": float(lot.perp_contracts_opened),
        "perp_reference_price": float(lot.perp_reference_price),
        "basis_strike_usd": float(lot.basis_strike_usd),
        "opened_at": _dt_to_iso(lot.opened_at),
        "remaining_synthetic_btc": float(lot.remaining_synthetic_btc),
        "matched_short_call_btc": float(lot.matched_short_call_btc),
        "status": lot.status,
    }


def lot_from_dict(payload: dict[str, Any]) -> SyntheticExposureLot:
    return SyntheticExposureLot(
        lot_id=str(payload["lot_id"]),
        source_put_symbol=str(payload["source_put_symbol"]),
        source_settlement_event_id=str(payload["source_settlement_event_id"]),
        option_contracts=float(payload["option_contracts"]),
        option_contract_size_btc=float(payload.get("option_contract_size_btc", 1.0)),
        synthetic_btc=float(payload["synthetic_btc"]),
        perp_instrument=str(payload["perp_instrument"]),
        perp_contracts_opened=float(payload["perp_contracts_opened"]),
        perp_reference_price=float(payload["perp_reference_price"]),
        basis_strike_usd=float(payload["basis_strike_usd"]),
        opened_at=_dt_from_iso(payload.get("opened_at")),
        remaining_synthetic_btc=float(payload["remaining_synthetic_btc"]),
        matched_short_call_btc=float(payload.get("matched_short_call_btc", 0.0)),
        status=payload.get("status", "open"),
    )


def short_leg_to_dict(leg: ShortLeg) -> dict[str, Any]:
    return {
        "quote": quote_to_dict(leg.quote),
        "entry_mark": float(leg.entry_mark),
        "tenor": leg.tenor,
        "option_type": leg.option_type,
        "contracts": float(leg.contracts),
        "exit_policy_id": leg.exit_policy_id,
        "take_profit_pct": leg.take_profit_pct,
    }


def short_leg_from_dict(payload: dict[str, Any]) -> ShortLeg:
    return ShortLeg(
        quote=quote_from_dict(payload["quote"]),
        entry_mark=float(payload["entry_mark"]),
        tenor=str(payload["tenor"]),
        option_type=str(payload["option_type"]),
        contracts=float(payload.get("contracts", 1.0)),
        exit_policy_id=str(payload.get("exit_policy_id", "default")),
        take_profit_pct=payload.get("take_profit_pct"),
    )


def wings_to_dict(wings: dict[str, tuple[OptionQuote, float]]) -> dict[str, Any]:
    return {
        side: {"quote": quote_to_dict(quote), "contracts": float(qty)}
        for side, (quote, qty) in wings.items()
    }


def wings_from_dict(payload: dict[str, Any] | None) -> dict[str, tuple[OptionQuote, float]]:
    result: dict[str, tuple[OptionQuote, float]] = {}
    for side, body in (payload or {}).items():
        if not isinstance(body, dict):
            continue
        result[str(side)] = (quote_from_dict(body["quote"]), float(body.get("contracts", 0.0)))
    return result


def strategy_to_dict(st: WheelState, wings: dict[str, tuple[OptionQuote, float]]) -> dict[str, Any]:
    return {
        "phase": st.phase.value if isinstance(st.phase, WheelPhase) else str(st.phase),
        "shorts": [short_leg_to_dict(leg) for leg in st.shorts],
        "perp_contracts": float(st.perp_contracts),
        "basis_strike": float(st.basis_strike),
        "premium": premium_to_dict(st.premium),
        "lots": [lot_to_dict(lot) for lot in st.lots],
        "wings": wings_to_dict(wings),
    }


def strategy_from_dict(payload: dict[str, Any] | None) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    if not payload:
        return WheelState(), {}
    phase_raw = payload.get("phase", "cash")
    try:
        phase = WheelPhase(phase_raw)
    except ValueError:
        phase = WheelPhase.CASH
    st = WheelState(
        phase=phase,
        shorts=[short_leg_from_dict(item) for item in payload.get("shorts") or []],
        perp_contracts=float(payload.get("perp_contracts", 0.0)),
        basis_strike=float(payload.get("basis_strike", 0.0)),
        premium=premium_from_dict(payload.get("premium")),
        lots=[lot_from_dict(item) for item in payload.get("lots") or []],
    )
    return st, wings_from_dict(payload.get("wings"))


def _fill_vwap_by_instrument(fills: list[dict]) -> dict[str, float]:
    """按 instrument 聚合**开仓方向** fill 的数量加权均价（不含 perp）。

    审计 D3-回归：旧实现把 buy/sell 混进同一 VWAP。先平后重开时，平仓买价会
    污染 short 的 entry_mark，使 take_profit_pct 阈值失真。short 腿只采 ``sell``，
    long wing 只采 ``buy``；同一 instrument 若两种方向都有成交，以净仓方向为准
    （净空→sell VWAP，净多→buy VWAP）。
    """
    sell_totals: dict[str, list[float]] = {}
    buy_totals: dict[str, list[float]] = {}
    net_qty: dict[str, float] = {}
    for fill in fills:
        instrument = str(fill.get("instrument", ""))
        if not instrument or instrument.endswith("-PERPETUAL") or instrument == PERP_COL:
            continue
        qty = abs(float(fill.get("filled_amount", 0.0) or 0.0))
        px = float(fill.get("average_price", 0.0) or 0.0)
        if qty <= 0 or px <= 0:
            continue
        action = str(fill.get("action", "")).lower()
        if action == "buy":
            bucket = buy_totals.setdefault(instrument, [0.0, 0.0])
            net_qty[instrument] = net_qty.get(instrument, 0.0) + qty
        else:
            # sell / 缺省：按开空成交计入（与 short premium 主路径一致）
            bucket = sell_totals.setdefault(instrument, [0.0, 0.0])
            net_qty[instrument] = net_qty.get(instrument, 0.0) - qty
        bucket[0] += qty * px
        bucket[1] += qty

    out: dict[str, float] = {}
    for sym, net in net_qty.items():
        # 净空或持平偏空 → 用 sell VWAP（short entry）；净多 → buy VWAP
        source = buy_totals if net > 1e-12 else sell_totals
        bucket = source.get(sym)
        if bucket and bucket[1] > 0:
            out[sym] = bucket[0] / bucket[1]
    return out


def apply_fills_to_premium(pool: PremiumPool, fills: list[dict], *, date: str) -> float:
    """用真实成交净现金流推进 PremiumPool；返回本批净额。"""
    net = 0.0
    for fill in fills:
        cashflow = option_fill_cashflow(fill)
        if cashflow is None:
            continue
        net += cashflow
        reason = f"live fill {fill.get('action', '')} {fill.get('instrument', '')}"
        if cashflow > 0:
            pool.credit(cashflow, reason, date)
        elif cashflow < 0:
            pool.force_debit(-cashflow, reason, date)
    return net


def reconcile_strategy_to_actual(
    st: WheelState,
    wings: dict[str, tuple[OptionQuote, float]],
    actual: dict[str, float],
    new_fills: list[dict],
    *,
    decision_date: str,
    previous_strategy: dict | None = None,
    expected_cashflow: float | None = None,
    cashflow_tolerance: float = 1e-6,
    all_fills: list[dict] | None = None,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    """将对账后的交易所仓位与新 fills 写入策略状态（commit 用）。

    premium 从全量成交重建（all_fills；缺省退化为 new_fills）：partial 会把成交
    写入 previous.fills 但不写入 previous.strategy.premium，若以 previous.strategy.premium
    为底叠加 new_fills，partial 期间成交会被 _new_unique_fills 去重后永久丢失（审计 C4）。
    expected_cashflow 为总余额口径，与独立 gross 累加器交叉校验（审计 C5）。
    """
    st = copy.deepcopy(st)
    wings = {side: (quote, qty) for side, (quote, qty) in wings.items()}
    # entry_mark 与 premium 同源：都用全量 fills（审计 D3/cluster 3，C3/C4 兄弟回归）。
    # C3 让 partial→confirmed retry 保留当日腿，但该腿成交在 partial 期间已落入 all_fills
    # （本轮 new_fills 为空）；若 vwaps 只看 new_fills，entry_mark 会残留 paper snap mark。
    effective_fills = all_fills if all_fills is not None else new_fills
    vwaps = _fill_vwap_by_instrument(effective_fills)

    prev_entry: dict[str, float] = {}
    if previous_strategy:
        prev_st, _ = strategy_from_dict(previous_strategy)
        prev_entry = {
            leg.quote.raw_symbol: float(leg.entry_mark) for leg in prev_st.shorts
        }
    st.premium = PremiumPool()

    kept_shorts: list[ShortLeg] = []
    for leg in st.shorts:
        sym = leg.quote.raw_symbol
        actual_qty = float(actual.get(sym, 0.0))
        # short → 交易所负数；若已平则丢弃（备兑 Call 同时释放其占用的 lot cover，审计 L2）
        if actual_qty >= -1e-9:
            if leg.option_type == "C" and st.lots and leg.contracts > 0:
                release_call_cover(st.lots, leg.contracts * OPTION_CONTRACT_SIZE_BTC)
            continue
        contracts = abs(actual_qty)
        # 备兑 Call 容忍内部分成交：释放多分配的 cover（审计 L2，保守型容量泄漏）
        if (
            leg.option_type == "C"
            and st.lots
            and contracts < leg.contracts - 1e-9
        ):
            release_call_cover(
                st.lots, (leg.contracts - contracts) * OPTION_CONTRACT_SIZE_BTC
            )
        if sym in vwaps:
            leg.entry_mark = vwaps[sym]
        elif sym in prev_entry:
            leg.entry_mark = prev_entry[sym]
        leg.contracts = contracts
        kept_shorts.append(leg)
    st.shorts = kept_shorts

    refreshed_wings: dict[str, tuple[OptionQuote, float]] = {}
    for side, (quote, _qty) in wings.items():
        actual_qty = float(actual.get(quote.raw_symbol, 0.0))
        if actual_qty <= 1e-9:
            continue
        refreshed_wings[side] = (quote, actual_qty)
    wings = refreshed_wings

    st.perp_contracts = float(actual.get(PERP_COL, 0.0))
    if abs(st.perp_contracts) < 1e-9:
        close_lots_when_perp_flat(st.lots)
        st.basis_strike = 0.0

    apply_fills_to_premium(st.premium, effective_fills, date=decision_date)
    # expected_cashflow 为总余额口径：与从 all_fills 重建的 premium 交叉校验。
    # 旧实现 net 与 expected_cf 同公式同输入恒等 → 永不告警（虚假安全感，审计 C5）。
    if (
        expected_cashflow is not None
        and abs(st.premium.balance_btc - expected_cashflow) > cashflow_tolerance
    ):
        logger.warning(
            "策略溢价池总余额 %.6f 与 fills 现金流 %.6f 不一致",
            st.premium.balance_btc,
            expected_cashflow,
        )

    sync_phase(st)
    return st, wings


def strategy_from_positions(
    actual: dict[str, float],
    *,
    snap,
    spot: float,
    decision_date: str,
    daily_max_dte: int = 3,
    perp_spec=None,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]]]:
    """由交易所实际仓位重建策略状态（冷启动 / --adopt-state 之后首跑，硬伤审查 #8）。

    旧冷启动对全部历史做 mark 重放、取「假想历史的终态」作目标——与账户真实
    仓位毫无关系，diff 之后会把真实仓位调成一段从未发生过的历史的终点。现以
    真实仓位为起点、只做单日决策。

    重建口径（历史不可知的部分取中性值）：
    - 空头期权 → ShortLeg，entry_mark = 当前 mark（止盈阈值从今天起算），
      tenor 按剩余期限（≤ daily_max_dte 天为 daily，否则 weekly）；
    - 多头期权 → 同向 wing（每个方向至多一条，策略只跟踪一条）；
    - 多头 perp → perp_contracts + 一个以当前 spot 为基准的合成敞口 lot（供备兑 Call 容量）；
    - premium 池从零开始。
    无法表示的仓位（同向多条多头期权、空头 perp、快照里找不到的合约）直接拒绝，
    否则策略不认识的仓位会在 diff 里被静默平掉。
    """
    from models.option_math import dte_at
    from models.perp import PERP_INSTRUMENT, btc_exposure_from_contracts, get_perp_spec

    quotes = {q.raw_symbol: q for q in getattr(snap, "quotes", [])}
    st = WheelState()
    wings: dict[str, tuple[OptionQuote, float]] = {}
    problems: list[str] = []
    for symbol, qty in sorted(actual.items()):
        qty = float(qty)
        if abs(qty) < 1e-9:
            continue
        if symbol == PERP_COL:
            if qty < 0:
                problems.append(f"空头 perp {qty:g} 张（策略只持有多头 perp）")
                continue
            spec = perp_spec or get_perp_spec(PERP_INSTRUMENT)
            st.perp_contracts = qty
            exposure = btc_exposure_from_contracts(qty, spot, spec)
            st.lots.append(open_synthetic_lot(
                source_put_symbol="adopted",
                settlement_event_id=f"adopt:{decision_date}",
                option_contracts=exposure / OPTION_CONTRACT_SIZE_BTC,
                perp_instrument=spec.symbol,
                perp_contracts=qty,
                perp_reference_price=spot,
                basis_strike_usd=spot,
            ))
            st.basis_strike = spot
            continue
        quote = quotes.get(symbol)
        if quote is None:
            problems.append(f"{symbol} 不在当前期权链快照中")
            continue
        if qty < 0:
            tenor = "daily" if dte_at(quote.expiry_str, decision_date) <= daily_max_dte else "weekly"
            st.shorts.append(ShortLeg(quote, float(quote.mark), tenor, quote.option_type, abs(qty)))
            continue
        side = quote.option_type
        if side in wings:
            problems.append(f"同向多头期权不止一条（{wings[side][0].raw_symbol} 与 {symbol}）")
            continue
        wings[side] = (quote, qty)
    if problems:
        raise RuntimeError("无法由实际仓位重建策略状态: " + "; ".join(problems))
    sync_phase(st)
    return st, wings
