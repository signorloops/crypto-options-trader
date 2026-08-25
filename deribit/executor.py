"""
Deribit 期权组合调仓执行器

将目标持仓（raw_symbol → 张数）转为实际订单。
"""

from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

import pandas as pd

from deribit.rest import DeribitRest, TransientError
from execution.live_state import position_residuals, positions_match
from execution.orders import OrderNotConfirmed, reconcile_after_transient, wait_for_order_fill
from models.fees import FeeSchedule

logger = logging.getLogger(__name__)


class OrderOutcome(StrEnum):
    """单腿执行结果，供 _execute_orders 薄编排做计数 / Phase B 屏障 / 中止决策。"""

    FILLED = "filled"            # 足额成交（含非 B 腿的部分成交——屏障只看 mandatory hedge）
    PARTIAL_HEDGE = "partial_hedge"  # mandatory hedge 部分成交：视为未确认，须阻止后续短腿
    SKIPPED = "skipped"          # 瞬时错误 / 未确认：该腿已干净跳过（成交或取消契约已满足）
    FAILED = "failed"            # 硬失败但 reduce_only：不连累其余减仓腿，继续下一腿
    ABORTED = "aborted"          # 硬失败且开新仓：后续新仓可能建立在错误前提上，中止


def _filled_amount_of(fill: dict) -> float:
    """filled_amount 缺失 / None → fail-closed 记 0。

    不可默认成请求全量——否则 mandatory hedge 部分成交会被当成足额，
    Phase B 屏障失效（审计 D4 同族 fail-closed 原则）。
    """
    return float(fill.get("filled_amount") or 0.0)


def _dedupe(items: list[str]) -> list[str]:
    """去重保序（blocked_dependents 可能被计划期与执行期各 append 一次）。"""
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


@dataclass
class OrderPlan:
    instrument: str
    action: str          # buy | sell
    amount: float        # 张数
    order_type: str
    limit_price: float | None = None
    reason: str = ""
    reduce_only: bool = False
    label: str = ""
    # A 平短/降风险 → B 买 mandatory hedge → C 卖旧 long hedge → D 开新短腿
    phase: str = "D"


@dataclass
class RebalanceResult:
    currency: str
    equity_btc: float
    target_positions: dict[str, float]
    current_positions: dict[str, float]
    orders: list[OrderPlan] = field(default_factory=list)
    executed: bool = False
    messages: list[str] = field(default_factory=list)
    confirmed_positions: dict[str, float] = field(default_factory=dict)
    confirmed_order_ids: list[str] = field(default_factory=list)
    confirmed_orders: list[dict] = field(default_factory=list)
    planning_errors: list[str] = field(default_factory=list)
    unexecutable_instruments: list[str] = field(default_factory=list)
    blocked_dependents: list[str] = field(default_factory=list)


class OptionsRebalancer:
    """根据目标持仓调仓。"""

    def __init__(self, cfg: dict):
        dcfg = cfg["deribit"]
        exec_cfg = cfg["execution"]
        self.rest = DeribitRest(
            host=dcfg["host"],
            testnet=dcfg.get("testnet", False),
            api_key=dcfg.get("api_key", ""),
            api_secret=dcfg.get("api_secret", ""),
        )
        self.currency = dcfg.get("currency", "BTC")
        self.dry_run = exec_cfg.get("dry_run", True)
        self.order_type = exec_cfg.get("order_type", "limit")
        self.limit_offset_pct = exec_cfg.get("limit_offset_pct", 0.02)
        self.min_order_value = exec_cfg.get("min_order_value", 0.001)
        self.rebalance_threshold = exec_cfg.get("rebalance_threshold", 0.10)
        self.fill_timeout_seconds = float(exec_cfg.get("fill_timeout_seconds", 15.0))
        self.fill_poll_interval_seconds = float(exec_cfg.get("fill_poll_interval_seconds", 0.5))
        self.order_label_prefix = str(exec_cfg.get("order_label_prefix", "cot"))[:24]
        self._fee_schedule = FeeSchedule.from_config(cfg)

    def get_account_summary(self) -> dict:
        result = self.rest.private_get(
            "private/get_account_summary",
            {"currency": self.currency, "extended": True},
        )
        return {
            "equity": float(result.get("equity", 0)),
            "balance": float(result.get("balance", 0)),
            "available_funds": float(result.get("available_funds", 0)),
            "maintenance_margin": float(result.get("maintenance_margin", 0)),
            "initial_margin": float(result.get("initial_margin", 0)),
        }

    def get_positions(self) -> pd.Series:
        result = self.rest.private_get(
            "private/get_positions",
            {"currency": self.currency, "kind": "option"},
        )
        holdings = {}
        for pos in result:
            sym = pos["instrument_name"]
            size = float(pos.get("size", 0))
            if size != 0:
                holdings[sym] = size
        return pd.Series(holdings, dtype=float)

    def get_open_orders(self) -> list[dict]:
        result = self.rest.private_get(
            "private/get_open_orders_by_currency",
            {"currency": self.currency, "kind": "option"},
        )
        return list(result or [])

    def _book(self, instrument: str) -> tuple[float | None, float | None, float | None]:
        """拉 public/ticker 得到 (bid, ask, mark)；缺失字段为 None，调用失败全 None。"""
        try:
            ticker = self.rest.public_get("public/ticker", {"instrument_name": instrument})
        except RuntimeError:
            return None, None, None
        bid = ticker.get("best_bid_price")
        ask = ticker.get("best_ask_price")
        mark = ticker.get("mark_price")
        return (
            float(bid) if bid else None,
            float(ask) if ask else None,
            float(mark) if mark else None,
        )

    @staticmethod
    def _mid_from_book(
        bid: float | None, ask: float | None, mark: float | None,
    ) -> float | None:
        if bid and ask and bid > 0 and ask > 0:
            return (bid + ask) / 2
        return mark

    def _fill_fee_btc(self, order_id: str, amount: float, price_btc: float) -> tuple[float, str]:
        """成交手续费（BTC）：Deribit order 对象不含 fee 字段——权利金账本若按
        gross 记账，每笔卖单多记 min(flat, cap×price) 的手续费（P0-3）。

        优先 private/get_user_trades_by_order 按 order_id 拉真实 trade 级 fee；
        查询失败（或非期权腿）回退 FeeSchedule 估算并标注 fee_source="estimated"，
        宁可少精确也不让现金流静默偏高。
        """
        oid = str(order_id or "")
        if oid:
            try:
                trades = self.rest.private_get(
                    "private/get_user_trades_by_order",
                    {"order_id": oid},
                )
            except RuntimeError as exc:
                logger.warning("get_user_trades_by_order(%s) 失败，手续费按费率表估算: %s", oid, exc)
            else:
                fee = 0.0
                found = False
                for trade in trades or []:
                    raw = trade.get("fee")
                    if raw is None:
                        continue
                    found = True
                    fee += abs(float(raw))
                if found:
                    return fee, "actual"
        # 测试与 __new__ 构造的实例可能未走 __init__；属性缺失时回退默认费率表
        schedule = getattr(self, "_fee_schedule", None) or FeeSchedule.from_config(None)
        estimated = schedule.option_trade_fee_btc(
            float(price_btc or 0.0), abs(float(amount or 0.0)),
            datetime.now(UTC).date(),
        )
        return estimated, "estimated"

    def _with_fee(self, record: dict) -> dict:
        """给 confirmed_orders 条目补上 fee / fee_source（不覆盖已存在的 fee）。"""
        if record.get("fee") is not None:
            return record
        fee, source = self._fill_fee_btc(
            str(record.get("order_id", "")),
            float(record.get("filled_amount", 0.0) or 0.0),
            float(record.get("average_price", 0.0) or 0.0),
        )
        record["fee"] = fee
        record["fee_source"] = source
        return record

    def _instrument_rules(self, instrument: str) -> tuple[float, float, dict]:
        """取合约最小下单量、数量步长与 tick 分档原始信息。

        Deribit 期权数量网格 = min_trade_amount（BTC 期权 0.1 张，同时充当步长）；
        逐合约可用 amount_step/quantity_increment 覆盖。浮点张数（如保证金定仓的
        0.37）不量化直接下单会被拒单并中止整轮调仓（价格侧已有 tick 网格对齐，
        数量侧此前缺失）。
        """
        info = self._instrument_info(instrument)
        min_amount = float(info.get("min_trade_amount", 0.1))
        amount_step = float(
            info.get("amount_step")
            or info.get("quantity_increment")
            or min_amount
        )
        if amount_step <= 0:
            amount_step = min_amount if min_amount > 0 else 0.1
        return min_amount, amount_step, info

    def _instrument_info(self, instrument: str) -> dict:
        """public/get_instrument 原始载荷；dry_run 下调用失败回退空 dict。"""
        try:
            info = self.rest.public_get(
                "public/get_instrument",
                {"instrument_name": instrument},
            )
        except RuntimeError:
            if not self.dry_run:
                raise
            info = {}
        return info or {}

    @staticmethod
    def _round_amount_down(amount: float, step: float) -> float:
        """数量向步长网格向下取整（向下：向上会超出定仓目标/保证金预算）。

        1e-9 容差吸收 target−current 浮点残渣（如 1.0−0.6=0.39999999999999997
        不应被 floor 成 0.3）。
        """
        if step <= 0:
            return amount
        return max(math.floor(amount / step + 1e-9) * step, 0.0)

    def _quantize_amount(
        self, amount: float, amount_step: float, *, symbol: str, label: str,
    ) -> tuple[float, str | None]:
        """数量按合约步长向下取整（_round_amount_down），并携带量化说明消息。

        quantized 与 amount 的差异在 1e-12 内（浮点残渣被容差吸收、值未变）
        视为未量化、不产消息；amount_step<=0 视为无网格，原样返回。
        """
        if amount_step <= 0:
            return amount, None
        quantized = self._round_amount_down(amount, amount_step)
        if quantized >= amount - 1e-12:
            return quantized, None
        return quantized, (
            f"{symbol} {label}: 数量 {amount:.6f} 按步长 {amount_step:g} "
            f"量化为 {quantized:.6f}"
        )

    @staticmethod
    def _select_tick(info: dict, price: float) -> float:
        """按价格选 tick 分档（高价档 tick 更粗）。选档基准必须是最终限价而非 mid：
        buy 的 offset 会把限价推过档边界，若用 mid 选的细 tick 对跨档价取整，会得到
        非粗档 grid 整数倍的限价，被 Deribit 10043(price_wrong_tick) 拒单（审计 D2）。"""
        tick = float(info.get("tick_size", 0.0005))
        for step in info.get("tick_size_steps", []) or []:
            if price >= float(step.get("above_price", float("inf"))):
                tick = float(step.get("tick_size", tick))
        return tick

    @staticmethod
    def _round_price(price: float, tick: float, action: str) -> float:
        if tick <= 0:
            return price
        units = price / tick
        rounded = math.ceil(units - 1e-12) if action == "buy" else math.floor(units + 1e-12)
        return max(rounded * tick, tick)

    def _build_limit_price(
        self, *, action: str, mid: float, bid: float | None, ask: float | None, info: dict,
    ) -> float:
        """可成交限价：参考价 ×(1±offset) 后 tick 对齐 + 自洽重选档。

        参考价取 ask（buy）/bid（sell），缺簿回退 mid——用 mid 会让宽价差 OTM
        期权静默挂在簿内、15s 超时取消、整轮调仓 break。选档基准必须是最终
        限价而非 mid（审计 D2）：offset 可把限价推过 tick 档边界，用 mid 的细
        tick 取整跨档价会得到非 grid 价被 Deribit 拒单。
        """
        if action == "buy":
            ref = ask if ask and ask > 0 else mid
            raw_price = ref * (1 + self.limit_offset_pct)
        else:
            ref = bid if bid and bid > 0 else mid
            raw_price = ref * (1 - self.limit_offset_pct)
        tick = self._select_tick(info, raw_price)
        limit_price = self._round_price(raw_price, tick, action)
        # 自洽：取整后的限价可能落入新档；用 limit_price 重选档再取整至稳定
        # （档随价格单调，≤2 次收敛）。
        for _ in range(2):
            tick_next = self._select_tick(info, limit_price)
            if abs(tick_next - tick) < 1e-15:
                break
            tick = tick_next
            limit_price = self._round_price(raw_price, tick, action)
        return limit_price

    def _order_label(self, instrument: str, action: str, amount: float, target: float) -> str:
        payload = f"{self.currency}|{instrument}|{action}|{amount:.8f}|{target:.8f}"
        digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
        prefix = str(getattr(self, "order_label_prefix", "cot"))[:24]
        return f"{prefix}-{digest}"[:64]

    @staticmethod
    def _order_slices(current: float, target: float) -> list[tuple[float, str, bool]]:
        delta = target - current
        if current != 0 and target != 0 and current * target < 0:
            return [(-current, "平旧仓", True), (target, "开新仓", False)]
        if abs(target) < abs(current):
            return [(delta, "减仓", True)]
        return [(delta, "开仓/加仓", False)]

    def _build_order(
        self,
        *,
        symbol: str,
        current: float,
        target: float,
        order_delta: float,
        label: str,
        is_close: bool,
        mid: float,
        bid: float | None,
        ask: float | None,
        min_amount: float,
        amount_step: float,
        info: dict,
        threshold: float,
    ) -> tuple[OrderPlan | None, str | None]:
        if abs(order_delta) < threshold:
            return None, None
        amount, plan_message = self._quantize_amount(
            abs(order_delta), amount_step, symbol=symbol, label=label,
        )
        skip = self._order_skip_reason(
            amount, min_amount=min_amount, mid=mid, symbol=symbol, label=label,
            order_delta=order_delta,
        )
        if skip:
            return None, skip

        action = "buy" if order_delta > 0 else "sell"
        limit_price = (
            self._build_limit_price(action=action, mid=mid, bid=bid, ask=ask, info=info)
            if self.order_type == "limit"
            else None
        )
        return OrderPlan(
            instrument=symbol,
            action=action,
            amount=amount,
            order_type=self.order_type,
            limit_price=limit_price,
            reason=f"{label}: 持仓 {current:+.1f} → {target:+.1f}",
            reduce_only=is_close,
            label=self._order_label(symbol, action, amount, target),
            phase=self._phase_for(action, is_close),
        ), plan_message

    def _order_skip_reason(
        self,
        amount: float,
        *,
        min_amount: float,
        mid: float,
        symbol: str,
        label: str,
        order_delta: float,
    ) -> str | None:
        """量化后不可下单的跳过原因；可执行返回 None。

        两道闸：最小下单量（amount ≤ 0 或 < min_amount，1e-12 容差吸收步长
        网格浮点残渣）与名义金额门槛 min_order_value（便宜的保护/尾部腿可能被
        跳过导致无套保——属配置权衡，消息中提示调整入口）。
        """
        if amount <= 0 or amount + 1e-12 < min_amount:
            return (
                f"跳过 {symbol} {label}: 数量 {abs(order_delta):.6f} 量化后 "
                f"{amount:.6f} < 最小 {min_amount:g}"
            )
        notional = amount * mid
        if notional < self.min_order_value:
            return (
                f"跳过 {symbol} {label}: 名义金额 {notional:.6f} < 配置门槛 min_order_value "
                f"{self.min_order_value:g}（便宜的保护/尾部腿可能被跳过、导致无套保；"
                "如需成交请在 execution.min_order_value 调低）"
            )
        return None

    def _account_snapshot(
        self,
        *,
        allow_fallback: bool,
    ) -> tuple[float, dict[str, float], list[str]]:
        try:
            equity = self.get_account_summary()["equity"]
            current = self.get_positions().to_dict()
            return equity, current, []
        except RuntimeError as exc:
            if not allow_fallback:
                raise
            return 1.0, {}, [f"无法查询账户（{exc}），使用模拟净值"]

    def _plan_instrument_orders(
        self,
        symbol: str,
        current: float,
        target: float,
        threshold: float,
    ) -> tuple[list[OrderPlan], list[str]]:
        if abs(target - current) < threshold:
            return [], []

        bid, ask, mark = self._book(symbol)
        mid = self._mid_from_book(bid, ask, mark)
        if mid is None:
            return [], [f"跳过 {symbol}: 无有效报价"]

        min_amount, amount_step, info = self._instrument_rules(symbol)
        orders: list[OrderPlan] = []
        messages: list[str] = []
        for order_delta, label, is_close in self._order_slices(current, target):
            order, message = self._build_order(
                symbol=symbol,
                current=current,
                target=target,
                order_delta=order_delta,
                label=label,
                is_close=is_close,
                mid=mid,
                bid=bid,
                ask=ask,
                min_amount=min_amount,
                amount_step=amount_step,
                info=info,
                threshold=threshold,
            )
            if message:
                messages.append(message)
            if order:
                orders.append(order)
        return orders, messages

    @staticmethod
    def _phase_for(action: str, reduce_only: bool) -> str:
        if reduce_only and action == "buy":
            return "A"
        if not reduce_only and action == "buy":
            return "B"
        if reduce_only and action == "sell":
            return "C"
        return "D"

    @staticmethod
    def _order_priority(order: OrderPlan) -> int:
        return {"A": 0, "B": 1, "C": 2, "D": 3}.get(order.phase, 3)

    def _required_phase_b_instruments(
        self,
        current_dict: dict[str, float],
        target_positions: dict[str, float],
        threshold: float,
    ) -> list[str]:
        """需要新开/加仓 long（mandatory hedge）的合约。"""
        required: list[str] = []
        for sym in sorted(set(current_dict) | set(target_positions)):
            current = float(current_dict.get(sym, 0.0))
            target = float(target_positions.get(sym, 0.0))
            if abs(target - current) < threshold:
                continue
            for order_delta, _label, is_close in self._order_slices(current, target):
                if order_delta > 0 and not is_close:
                    required.append(sym)
                    break
        return required

    def _apply_hedge_dependency_gate(
        self,
        orders: list[OrderPlan],
        *,
        current_dict: dict[str, float],
        target_positions: dict[str, float],
        threshold: float,
        messages: list[str],
    ) -> tuple[list[OrderPlan], list[str], list[str], list[str]]:
        """Phase B mandatory hedge 不可执行时，从计划中移除 Phase D dependent shorts。"""
        required_hedges = self._required_phase_b_instruments(
            current_dict, target_positions, threshold,
        )
        planned_hedges = {
            order.instrument
            for order in orders
            if order.phase == "B"
        }
        unexecutable = [sym for sym in required_hedges if sym not in planned_hedges]
        planning_errors: list[str] = []
        blocked: list[str] = []
        if not unexecutable:
            return orders, planning_errors, unexecutable, blocked

        for sym in unexecutable:
            err = f"mandatory hedge 不可执行: {sym}"
            planning_errors.append(err)
            messages.append(err)

        kept: list[OrderPlan] = []
        for order in orders:
            if order.phase == "D":
                blocked.append(order.instrument)
                msg = (
                    f"阻止 dependent short {order.instrument}: "
                    f"mandatory hedge 未进入可执行计划 ({', '.join(unexecutable)})"
                )
                messages.append(msg)
                planning_errors.append(msg)
                continue
            kept.append(order)
        # 去重但保序
        return kept, planning_errors, unexecutable, _dedupe(blocked)

    def plan_rebalance(
        self,
        target_positions: dict[str, float],
        *,
        allow_account_fallback: bool | None = None,
    ) -> RebalanceResult:
        if allow_account_fallback is None:
            allow_account_fallback = self.dry_run
        equity, current_dict, messages = self._account_snapshot(
            allow_fallback=allow_account_fallback,
        )
        all_instruments = sorted(set(current_dict.keys()) | set(target_positions.keys()))
        orders: list[OrderPlan] = []
        threshold = max(float(self.rebalance_threshold), 1e-9)
        for sym in all_instruments:
            instrument_orders, instrument_messages = self._plan_instrument_orders(
                sym,
                float(current_dict.get(sym, 0.0)),
                float(target_positions.get(sym, 0.0)),
                threshold,
            )
            orders.extend(instrument_orders)
            messages.extend(instrument_messages)

        orders, planning_errors, unexecutable, blocked = self._apply_hedge_dependency_gate(
            orders,
            current_dict=current_dict,
            target_positions=target_positions,
            threshold=threshold,
            messages=messages,
        )

        return RebalanceResult(
            currency=self.currency,
            equity_btc=equity,
            target_positions={k: v for k, v in target_positions.items() if v != 0},
            current_positions=current_dict,
            orders=sorted(orders, key=self._order_priority),
            executed=False,
            messages=messages,
            planning_errors=planning_errors,
            unexecutable_instruments=unexecutable,
            blocked_dependents=blocked,
        )

    @staticmethod
    def _order_params(order: OrderPlan) -> dict:
        """OrderPlan → Deribit private/buy|sell 请求参数。"""
        params = {
            "instrument_name": order.instrument,
            # 数量按 8 位小数序列化：消除 0.30000000000000004 这类浮点残渣
            # （对抗复审 P0-2），避免严格 decimal-string 网格校验拒单。
            "amount": round(order.amount, 8),
            "type": order.order_type,
            "label": order.label,
            "reduce_only": order.reduce_only,
        }
        if order.order_type == "limit" and order.limit_price:
            params["price"] = round(order.limit_price, 6)
        return params

    def _record_fill(
        self,
        plan: RebalanceResult,
        *,
        order: OrderPlan,
        fill: dict,
        order_state: str | None = None,
        **markers: bool,
    ) -> None:
        """把一笔已落地成交写入 plan.confirmed_order_ids / confirmed_orders。

        fill 为 wait_for_order_fill 的返回（或 OrderNotConfirmed.partial_fill 的字段）；
        order_state / markers（partial_hedge、partial_cancelled）覆盖默认值以区分场景。
        """
        record = {
            "instrument": order.instrument,
            "action": order.action,
            "requested_amount": order.amount,
            "order_id": str(fill.get("order_id", "")),
            "order_state": str(fill.get("order_state", "filled")),
            "filled_amount": _filled_amount_of(fill),
            "average_price": float(
                fill.get("average_price", fill.get("price", 0.0)) or 0.0
            ),
            "reduce_only": order.reduce_only,
            "reason": order.reason,
        }
        if order_state is not None:
            record["order_state"] = order_state
        record.update(markers)
        plan.confirmed_order_ids.append(record["order_id"])
        plan.confirmed_orders.append(self._with_fee(record))

    def _execute_single_order(self, order: OrderPlan) -> tuple[OrderOutcome, dict]:
        """下单 → 确认成交。只做这一腿，不触碰 plan（记录/计数归编排层）。

        返回 (FILLED, fill) 或 (PARTIAL_HEDGE, fill)——mandatory hedge 部分成交
        视为未确认（首版策略：阻止全部 dependent shorts）；其余异常交给
        _handle_order_exception。
        """
        result = self.rest.private_get(f"private/{order.action}", self._order_params(order))
        filled = wait_for_order_fill(
            self.rest,
            result,
            timeout_seconds=self.fill_timeout_seconds,
            poll_interval_seconds=self.fill_poll_interval_seconds,
        )
        if order.phase == "B" and _filled_amount_of(filled) + 1e-9 < order.amount:
            return OrderOutcome.PARTIAL_HEDGE, filled
        return OrderOutcome.FILLED, filled

    def _handle_order_exception(
        self,
        plan: RebalanceResult,
        order: OrderPlan,
        exc: Exception,
    ) -> OrderOutcome:
        """三种异常恢复路径，返回该腿结果（均计失败，不影响调用方计数语义）。

        - TransientError：提交侧瞬时错误，订单可能已落地但未拿到 order_id。按 label
          对账取消可能落地的挂单，满足「成交或取消」，再跳过该腿。
        - OrderNotConfirmed：限价单超时/轮询失败后已干净取消（契约已满足）：跳过该腿。
          取消前若已部分成交，真实成交已落地（持仓已变），必须记录进 confirmed_orders，
          否则权利金与 entry_mark 永久丢失（审计 D4）。
        - RuntimeError（其他硬失败）：减仓/平仓腿（reduce_only）失败不能连累其余减仓腿
          ——账户会停在更高风险状态；开新仓腿失败则中止（后续新仓可能建立在错误
          前提上，审计 P1-6）。
        """
        if isinstance(exc, TransientError):
            cancelled = reconcile_after_transient(
                self.rest, instrument=order.instrument, label=order.label,
            )
            note = f"已取消可能落地的挂单 {cancelled}" if cancelled else "未发现可取消的挂单"
            plan.messages.append(f"瞬时错误，跳过 {order.instrument}: {exc}（{note}）")
            if order.phase == "B":
                plan.messages.append(
                    f"mandatory hedge 失败 {order.instrument}，阻止后续 dependent shorts"
                )
            return OrderOutcome.SKIPPED
        if isinstance(exc, OrderNotConfirmed):
            outcome = self._handle_not_confirmed(plan, order, exc)
            if order.phase == "B":
                plan.messages.append(
                    f"mandatory hedge 未确认 {order.instrument}，阻止后续 dependent shorts"
                )
            return outcome
        plan.messages.append(f"下单失败 {order.instrument}: {exc}")
        return OrderOutcome.FAILED if order.reduce_only else OrderOutcome.ABORTED

    def _handle_not_confirmed(
        self,
        plan: RebalanceResult,
        order: OrderPlan,
        exc: OrderNotConfirmed,
    ) -> OrderOutcome:
        """OrderNotConfirmed 恢复路径：零成交跳过；部分成交先记录再跳过（审计 D4）。"""
        partial = getattr(exc, "partial_fill", None) or {}
        pf_amount = float(partial.get("filled_amount", 0.0) or 0.0)
        if pf_amount <= 1e-12:
            plan.messages.append(f"未成交/已取消 {order.instrument}: {exc}")
            return OrderOutcome.SKIPPED
        self._record_fill(plan, order=order, fill=partial,
                          order_state="cancelled", partial_cancelled=True)
        plan.messages.append(
            f"部分成交后取消 {order.instrument}: "
            f"{pf_amount:.6g}/{order.amount:.6g}（已记录部分成交）: {exc}"
        )
        return OrderOutcome.SKIPPED

    def _run_single_leg(self, plan: RebalanceResult, order: OrderPlan) -> OrderOutcome:
        """执行单腿并把成交/异常落到 plan（消息 + confirmed_orders），返回结果。"""
        try:
            outcome, filled = self._execute_single_order(order)
        except (TransientError, OrderNotConfirmed, RuntimeError) as exc:
            return self._handle_order_exception(plan, order, exc)
        self._on_fill_outcome(plan, order=order, outcome=outcome, fill=filled)
        return outcome

    def _execute_orders(
        self,
        plan: RebalanceResult,
    ) -> tuple[int, int]:
        """薄编排：遍历 plan.orders，维护 Phase B 屏障，逐腿调 _run_single_leg，
        按 OrderOutcome 计数/拉屏障/中止。返回 (successes, failures)。

        Phase B 屏障：任一 mandatory hedge 失败/部分成交/未确认 → 阻止 Phase C/D。
        """
        successes = 0
        failures = 0
        hedge_barrier_ok = True
        for order in plan.orders:
            if order.phase in {"C", "D"} and not hedge_barrier_ok:
                plan.blocked_dependents.append(order.instrument)
                plan.messages.append(
                    f"阻止 {order.phase} 腿 {order.instrument}: mandatory hedge 未确认"
                )
                failures += 1
                continue

            outcome = self._run_single_leg(plan, order)
            if outcome is OrderOutcome.FILLED:
                successes += 1
            else:
                failures += 1
                # mandatory hedge 任何未足额确认（部分成交/瞬时错误/未确认/硬失败）
                # 都拉下屏障，阻止后续 Phase C/D。
                if order.phase == "B":
                    hedge_barrier_ok = False
                if outcome is OrderOutcome.ABORTED:
                    break
        plan.blocked_dependents = _dedupe(plan.blocked_dependents)
        return successes, failures

    def _on_fill_outcome(
        self,
        plan: RebalanceResult,
        *,
        order: OrderPlan,
        outcome: OrderOutcome,
        fill: dict,
    ) -> None:
        """成交路径的消息 + 记录：足额成交常规记录；mandatory hedge 部分成交单独标注。"""
        if outcome is OrderOutcome.PARTIAL_HEDGE:
            amount = _filled_amount_of(fill)
            plan.messages.append(
                f"mandatory hedge 部分成交 {order.instrument}: "
                f"{amount:.6g}/{order.amount:.6g}，阻止后续短腿"
            )
            self._record_fill(plan, order=order, fill=fill, partial_hedge=True)
            return
        plan.messages.append(
            f"已成交 {order.action} {order.amount} {order.instrument} "
            f"order_id={fill.get('order_id', '?')}"
        )
        self._record_fill(plan, order=order, fill=fill)

    def execute_rebalance(
        self,
        target_positions: dict[str, float],
        *,
        valuation_date: str = "",
    ) -> RebalanceResult:
        vd = valuation_date or datetime.now(UTC).date().isoformat()
        plan = self.plan_rebalance(target_positions)
        if self.dry_run:
            plan.messages.append("dry_run=true，未实际下单")
            return plan

        try:
            pending = self.get_open_orders()
        except RuntimeError as exc:
            plan.messages.append(f"调仓未开始：无法查询挂单（{exc}）")
            return plan
        if pending:
            ids = ", ".join(str(order.get("order_id", "?")) for order in pending)
            plan.messages.append(f"调仓未开始：账户存在未完成期权挂单 {ids}")
            return plan

        if not plan.orders:
            plan.confirmed_positions = self.get_positions().to_dict()
            plan.executed, _ = positions_match(
                plan.confirmed_positions,
                plan.target_positions,
                valuation_date=vd,
                option_tolerance=float(getattr(self, "rebalance_threshold", 0.1)),
            )
            plan.messages.append("无需调仓" if plan.executed else "无可执行订单，但实际仓位未达到目标")
            return plan

        # blocked_dependents 去重由 _execute_orders 内部完成
        successes, failures = self._execute_orders(plan)

        try:
            plan.confirmed_positions = self.get_positions().to_dict()
        except RuntimeError as exc:
            plan.messages.append(f"调仓后仓位核对失败: {exc}")
            failures += 1
        matched, _ = positions_match(
            plan.confirmed_positions,
            plan.target_positions,
            valuation_date=vd,
            option_tolerance=float(getattr(self, "rebalance_threshold", 0.1)),
        )
        plan.executed = failures == 0 and successes == len(plan.orders) and matched
        if not matched:
            plan.messages.append("调仓未完成：成交后实际仓位与目标不一致")
        if matched:
            # 即使容差内 match，也记录非零残差——孤儿/超量成交可能被 positions_match 静默吞掉。
            residuals = position_residuals(
                plan.confirmed_positions,
                plan.target_positions,
                option_tolerance=float(getattr(self, "rebalance_threshold", 0.1)),
            )
            if residuals:
                plan.messages.append("注意：成交存在容差内残差 " + "; ".join(residuals))
        if failures:
            plan.messages.append(f"调仓未完成：成功 {successes}，失败 {failures}")
        return plan
