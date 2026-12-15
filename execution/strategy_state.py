"""Committed live WheelState / wings 序列化与成交对账。

P0-5 MVP：快照式 canonical strategy state，嵌在 LiveExecutionState.strategy。
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from execution.fills import option_fill_cashflow
from models.instruments import PERP_COL
from models.option_math import coerce_utc, dte_at, is_settled, parse_option_symbol
from models.symbols import OptionQuote
from strategy.lots import (
    UsdLot,
    close_lots_when_perp_flat,
    open_usd_lot,
    reduce_lots_usd,
    short_perp_usd,
    weighted_basis_usd,
)
from strategy.premium_pool import PremiumPool
from strategy.wheel import ShortLeg, WheelPhase, WheelState, sync_phase

logger = logging.getLogger(__name__)


class UnrepresentablePositionsError(RuntimeError):
    """交易所仓位无法由策略状态表示（``strategy_from_positions`` 拒绝重建）。

    多头 perp、同向多条多头期权、当前期权链快照里找不到的合约。单列一个类型，
    让调用方只把「仓位无法表示」归为状态类失败（复审 B-1），而不是捕获整个
    ``RuntimeError``——后者还会吞掉 ``NotImplementedError`` 等与状态无关的异常。
    仍是 ``RuntimeError`` 子类，旧的 ``except RuntimeError`` 调用方行为不变。
    """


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


def lot_to_dict(lot: UsdLot) -> dict[str, Any]:
    return {
        "lot_id": lot.lot_id,
        "source_call_symbol": lot.source_call_symbol,
        "source_settlement_event_id": lot.source_settlement_event_id,
        "option_contracts": float(lot.option_contracts),
        "strike_usd": float(lot.strike_usd),
        "usd_notional": float(lot.usd_notional),
        "perp_instrument": lot.perp_instrument,
        "perp_contracts_opened": float(lot.perp_contracts_opened),
        "opened_at": _dt_to_iso(lot.opened_at),
        "remaining_usd": float(lot.remaining_usd),
        "status": lot.status,
    }


def lot_from_dict(payload: dict[str, Any]) -> UsdLot | None:
    """反序列化 USD lot；旧版（多头 perp 合成 BTC lot）记录返回 None 并由调用方丢弃。"""
    if "remaining_usd" not in payload:
        logger.warning("忽略旧版合成 BTC lot %s（BTC 本位改造前的状态格式）", payload.get("lot_id"))
        return None
    return UsdLot(
        lot_id=str(payload["lot_id"]),
        source_call_symbol=str(payload["source_call_symbol"]),
        source_settlement_event_id=str(payload["source_settlement_event_id"]),
        option_contracts=float(payload["option_contracts"]),
        strike_usd=float(payload["strike_usd"]),
        usd_notional=float(payload["usd_notional"]),
        perp_instrument=str(payload["perp_instrument"]),
        perp_contracts_opened=float(payload["perp_contracts_opened"]),
        opened_at=_dt_from_iso(payload.get("opened_at")),
        remaining_usd=float(payload["remaining_usd"]),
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
    lots = [lot_from_dict(item) for item in payload.get("lots") or []]
    st = WheelState(
        phase=phase,
        shorts=[short_leg_from_dict(item) for item in payload.get("shorts") or []],
        perp_contracts=float(payload.get("perp_contracts", 0.0)),
        basis_strike=float(payload.get("basis_strike", 0.0)),
        premium=premium_from_dict(payload.get("premium")),
        lots=[lot for lot in lots if lot is not None],
    )
    # 相位由持仓推导（旧版状态可能含已废弃的 long_perp 相位）
    sync_phase(st)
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
        # short → 交易所负数；若已平则丢弃（覆盖容量由 perp 与短腿现场推导，自动释放）
        if actual_qty >= -1e-9:
            continue
        contracts = abs(actual_qty)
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
    st.basis_strike = weighted_basis_usd(st.lots)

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
    - 空头 perp → perp_contracts（= 持有的 USD）+ 一个以当前 spot 为卖出价的 USD lot；
    - premium 池从零开始。
    无法表示的仓位（同向多条多头期权、多头 perp——BTC 本位策略从不持有——、快照里
    找不到的合约）直接拒绝（``UnrepresentablePositionsError``），否则策略不认识的
    仓位会在 diff 里被静默平掉。
    """
    from models.option_math import dte_at
    from models.perp import PERP_INSTRUMENT, get_perp_spec

    quotes = {q.raw_symbol: q for q in getattr(snap, "quotes", [])}
    st = WheelState()
    wings: dict[str, tuple[OptionQuote, float]] = {}
    problems: list[str] = []
    for symbol, qty in sorted(actual.items()):
        qty = float(qty)
        if abs(qty) < 1e-9:
            continue
        if symbol == PERP_COL:
            if qty > 0:
                problems.append(f"多头 perp {qty:g} 张（BTC 本位策略只持有空 perp = USD）")
                continue
            spec = perp_spec or get_perp_spec(PERP_INSTRUMENT)
            st.perp_contracts = qty
            usd = -qty * spec.contract_size_usd
            st.lots.append(open_usd_lot(
                source_call_symbol="adopted",
                settlement_event_id=f"adopt:{decision_date}",
                option_contracts=usd / spot if spot > 0 else 0.0,
                strike_usd=spot,
                perp_instrument=spec.symbol,
                perp_contracts=qty,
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
        raise UnrepresentablePositionsError("无法由实际仓位重建策略状态: " + "; ".join(problems))
    sync_phase(st)
    return st, wings


def converge_partial_strategy(
    committed: dict | None,
    pending: dict | None,
    *,
    recorded: dict[str, float],
    actual: dict[str, float],
    fills: list[dict],
    partial_decision_ts: Any,
    decision_ts: Any,
    decision_date: str,
    quote_for: Callable[[str], OptionQuote | None],
    spot: Callable[[], float | None] | float | None = None,
    daily_max_dte: int = 3,
    daily_take_profit_pct: float | None = None,
    perp_spec=None,
    perp_tolerance: float = 1.0,
) -> tuple[WheelState, dict[str, tuple[OptionQuote, float]], dict[str, Any]]:
    """partial 次日自动收敛（审查 P1-1）：由交易所仓位与两份账本重建「就是交易所仓位」的策略状态。

    partial 不推进 committed strategy（S0 = 当日起点账本），本轮 propose 的结果
    （S1 = pending）随 partial 一起落盘。次日 S0 已不是交易所仓位（F4 / SoundBasis），
    旧实现在这里整体拒绝、直到人工 --adopt-state 清空 strategy。本函数改为按腿重建：

    - 仓位一律以交易所为准：实时仓位 ``actual`` 给出未到期的腿与 perp；partial 结束时
      记录的 ``recorded`` 给出「partial 之后才到期、仍待策略结算」的腿（交易所已交割，
      实时仓位里看不到）——仅当 perp 自记录以来没变（记录之后没有未落盘的运行动过
      它，否则这些腿的转换可能已做过）。自动收敛前 positions_match 已保证这一点；
      --adopt-state（崩溃之后）则可能不满足，此时这些腿不再结算。
    - 每条腿的策略字段按 S1 → S0 查找：tenor、exit_policy_id、take_profit_pct、quote
      原样保留；entry_mark 与 reconcile_strategy_to_actual 同源（全量 fills 的开仓 VWAP，
      无成交时沿用账本值）。两份账本都不认识的实时腿按快照重建（与冷启动同口径），
      exit policy 按 tenor 取开仓时的规则。
    - perp 张数取交易所。USD lots：交易所 perp 与 S1 一致 → 用 S1 的 lots（本轮的
      币/USD 转换已成交）；与 S0 一致 → 用 S0 的 lots，并**保留 S0 中在 partial 之前
      已到期的腿**，由本次 propose 重做结算与 perp 转换（转换没有成交，等于把 C3 的
      同日重跑推迟一天）；两者都不一致（perp 部分成交）→ 以 S1（无 S1 时 S0）为底、
      按差额 FIFO 缩减 lots 或补一笔按当前 spot 计价的 lot，不重做结算，绝不重复转换。
    - 权利金池与 commit 同口径：从全量 fills 重建。

    无法表示的仓位（多头 perp、同向两条多头期权、快照里找不到的未知实时合约）抛
    RuntimeError——调用方据此拒绝按策略决策（降风险通道仍按实际仓位运行）。

    返回 (state, wings, audit)；audit 记录每条腿 / lots 的来源，供落盘审计。
    """
    from models.perp import PERP_INSTRUMENT, get_perp_spec
    from strategy.tail_engine.state import _merge_wings
    from strategy.wheel import wheel_positions

    spec = perp_spec or get_perp_spec(PERP_INSTRUMENT)
    s0, w0 = strategy_from_dict(committed)
    s1, w1 = strategy_from_dict(pending) if pending else (None, None)
    problems: list[str] = []
    notes: list[str] = []

    p_perp = float(actual.get(PERP_COL, 0.0))
    if p_perp > perp_tolerance - 1e-9:
        problems.append(f"多头 perp {p_perp:g} 张（BTC 本位策略只持有空 perp = USD）")

    if s1 is not None and abs(p_perp - s1.perp_contracts) < perp_tolerance:
        base, base_name, redo = s1, "pending", False
    elif abs(p_perp - s0.perp_contracts) < perp_tolerance:
        base, base_name, redo = s0, "committed", True
    else:
        base, base_name, redo = (s1, "pending", False) if s1 is not None else (s0, "committed", False)

    known_shorts: dict[str, tuple[ShortLeg, str]] = {}
    known_wings: dict[str, tuple[str, OptionQuote, str]] = {}
    for label, st_src, wings_src in (("committed", s0, w0), ("pending", s1, w1)):
        if st_src is None:
            continue
        for leg in st_src.shorts:  # 后写覆盖先写：S1 优先
            known_shorts[leg.quote.raw_symbol] = (leg, label)
        for side, (quote, _qty) in (wings_src or {}).items():
            known_wings[quote.raw_symbol] = (side, quote, label)

    vwaps = _fill_vwap_by_instrument(fills)
    leg_sources: dict[str, str] = {}
    wing_sources: dict[str, str] = {}
    shorts: list[ShortLeg] = []
    wings: dict[str, tuple[OptionQuote, float]] = {}

    def _short(sym: str, contracts: float, *, allow_rebuild: bool) -> ShortLeg | None:
        known = known_shorts.get(sym)
        if known is not None:
            leg, source = copy.deepcopy(known[0]), known[1]
        elif allow_rebuild:
            quote = quote_for(sym)
            if quote is None:
                problems.append(f"{sym} 不在两份账本中，也不在当前期权链快照中")
                return None
            daily = dte_at(quote.expiry_str, decision_date) <= daily_max_dte
            leg = ShortLeg(
                quote, float(quote.mark), "daily" if daily else "weekly", quote.option_type, contracts,
                exit_policy_id="daily_take_profit" if daily else "default",
                take_profit_pct=daily_take_profit_pct if daily else None,
            )
            source = "rebuilt"
        else:
            notes.append(f"已交割的 {sym}（{contracts:g} 张）两份账本都不认识，交易所已结算，跳过")
            return None
        leg.contracts = contracts
        if sym in vwaps:
            leg.entry_mark = vwaps[sym]
        leg_sources[sym] = source
        return leg

    def _wing(sym: str, qty: float, *, live: bool) -> None:
        known = known_wings.get(sym)
        if known is not None:
            side, quote, source = known
        elif live:
            quote = quote_for(sym)
            if quote is None:
                problems.append(f"{sym} 不在两份账本中，也不在当前期权链快照中")
                return
            side, source = quote.option_type, "rebuilt"
        else:
            notes.append(f"已交割的多头 {sym} 两份账本都不认识，跳过")
            return
        if side in wings:
            message = f"同向多头期权不止一条（{wings[side][0].raw_symbol} 与 {sym}）"
            if live:
                problems.append(message)
            else:
                notes.append(message + "，已交割的一条不计入")
            return
        wings[side] = (quote, qty)
        wing_sources[sym] = source

    # 1) 未到期的实时仓位（交易所为准）
    for sym, raw_qty in sorted(actual.items()):
        qty = float(raw_qty)
        if sym == PERP_COL or abs(qty) < 1e-9:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None:
            problems.append(f"无法识别的合约 {sym}")
            continue
        if is_settled(parsed.expiry_str, decision_ts):
            continue
        if qty < 0:
            leg = _short(sym, -qty, allow_rebuild=True)
            if leg is not None:
                shorts.append(leg)
        else:
            _wing(sym, qty, live=True)

    # 2) partial 结束时仍持有、此后才到期的腿：交易所已交割，策略尚未结算。
    #    记录之后若有未落盘的运行（崩溃后 --adopt-state）动过 perp，这些腿的币/USD 转换
    #    可能已经做过——不再结算（宁可少转一次，绝不重复转换，F4 反例 A）。自动收敛前
    #    positions_match 已核对记录 = 交易所，这一条件恒成立。
    recorded_perp = float(recorded.get(PERP_COL, 0.0))
    settle_held = abs(p_perp - recorded_perp) < perp_tolerance
    for sym, raw_qty in sorted(recorded.items()):
        qty = float(raw_qty)
        if sym == PERP_COL or abs(qty) < 1e-9:
            continue
        parsed = parse_option_symbol(sym)
        if parsed is None or not is_settled(parsed.expiry_str, decision_ts):
            continue
        if is_settled(parsed.expiry_str, partial_decision_ts):
            continue  # partial 之前已交割：交给下面的 redo 判定
        if not settle_held:
            notes.append(
                f"{sym} 记录后已交割，但 perp 自记录以来已变（{recorded_perp:g} → {p_perp:g}），"
                "可能已被未落盘的运行结算，不再结算"
            )
            continue
        if qty < 0:
            leg = _short(sym, -qty, allow_rebuild=False)
            if leg is not None:
                shorts.append(leg)
        else:
            _wing(sym, qty, live=False)

    # 3) perp 转换没有成交（交易所 perp = S0）：S0 中 partial 之前已到期的腿留给本次 propose 重做结算
    redo_legs: list[str] = []
    if redo:
        held = {leg.quote.raw_symbol for leg in shorts}
        for leg in s0.shorts:
            sym = leg.quote.raw_symbol
            if sym in held or not is_settled(leg.quote.expiration_utc, partial_decision_ts):
                continue
            shorts.append(copy.deepcopy(leg))
            leg_sources[sym] = "committed:redo_settlement"
            redo_legs.append(sym)

    if problems:
        raise RuntimeError("partial 次日自动收敛失败: " + "; ".join(problems))

    st = WheelState(shorts=shorts, perp_contracts=p_perp, lots=copy.deepcopy(base.lots))
    lots_note = "kept"
    if abs(p_perp - base.perp_contracts) >= perp_tolerance:
        if abs(p_perp) < perp_tolerance:
            close_lots_when_perp_flat(st.lots)
            lots_note = "closed (perp flat)"
        else:
            diff_usd = short_perp_usd(p_perp, spec) - short_perp_usd(base.perp_contracts, spec)
            if diff_usd < 0:
                reduce_lots_usd(st.lots, -diff_usd)
                lots_note = f"reduced {-diff_usd:,.0f} USD (FIFO)"
            else:
                spot_value = spot() if callable(spot) else spot
                strike = float(spot_value) if spot_value and float(spot_value) > 0 else float(base.basis_strike)
                if strike <= 0:
                    raise RuntimeError("partial 次日自动收敛失败: perp 多出的 USD 无法计价（无 spot / basis）")
                st.lots.append(open_usd_lot(
                    source_call_symbol="converged",
                    settlement_event_id=f"converge:{decision_date}",
                    option_contracts=diff_usd / strike,
                    strike_usd=strike,
                    perp_instrument=spec.symbol,
                    perp_contracts=-diff_usd / spec.contract_size_usd,
                ))
                lots_note = f"added {diff_usd:,.0f} USD @ {strike:,.0f}"
    st.basis_strike = weighted_basis_usd(st.lots)
    apply_fills_to_premium(st.premium, fills, date=decision_date)
    sync_phase(st)

    book = wheel_positions(st)
    _merge_wings(book, wings)
    audit = {
        "kind": "auto_converge",
        "decision_date": decision_date,
        "base": base_name,
        "perp": {
            "exchange": p_perp,
            "pending": s1.perp_contracts if s1 is not None else None,
            "committed": s0.perp_contracts,
        },
        "lots": lots_note,
        "legs": leg_sources,
        "wings": wing_sources,
        "redo_settlement": redo_legs,
        "notes": notes,
        "book": book,
    }
    return st, wings, audit
