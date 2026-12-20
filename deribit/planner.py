"""期权调仓规划域：目标持仓 → 订单计划（审计 #2 自 executor.py 拆出）。

RebalancePlanner 负责「想下什么单」：行情/合约规则读取、张数与价格的
网格量化、A→B→C→D 四阶段排序、降风险依赖门（A 买回短腿 / B mandatory
hedge 不可执行则阻止依赖它们的 C/D 腿，specs/tla F1/F2）。下单与成交确认（「怎么下」）在
deribit/executor.py 的 OptionsRebalancer 执行域——继承本类获得规划
能力，方法名与拆分前逐一同名（测试 pin 不动）。

OrderPlan / RebalanceResult 数据类定义在 executor.py（执行域同用），
此处导入。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

from deribit.orders_common import OrderPlan, RebalanceResult, make_order_label, slices
from deribit.pricing import build_limit_price, round_to_tick, select_tick
from models.instruments import PERP_COL, QTY_EPS, quantize_down_to_step, reaches_threshold

logger = logging.getLogger(__name__)


def achievable_positions(
    current: Mapping[str, float],
    option_plan: RebalanceResult,
    perp_plan: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """由当前持仓 + 量化与依赖门过滤后的实际可执行订单，重建成交后实际可达组合（审计 B-04）。"""
    positions: dict[str, float] = {
        sym: float(qty) for sym, qty in current.items() if abs(float(qty)) > QTY_EPS
    }
    for order in option_plan.orders:
        delta = float(order.amount) if order.action == "buy" else -float(order.amount)
        positions[order.instrument] = positions.get(order.instrument, 0.0) + delta
    if perp_plan:
        steps = perp_plan.get("steps")
        if steps:
            for step in steps:
                amt = float(step.get("amount", 0.0))
                delta = amt if step.get("action") == "buy" else -amt
                positions[PERP_COL] = positions.get(PERP_COL, 0.0) + delta
        elif "target_contracts" in perp_plan:
            positions[PERP_COL] = float(perp_plan["target_contracts"])
        elif perp_plan.get("amount"):
            amt = float(perp_plan["amount"])
            delta = amt if perp_plan.get("action") == "buy" else -amt
            positions[PERP_COL] = positions.get(PERP_COL, 0.0) + delta
    return {sym: qty for sym, qty in positions.items() if abs(qty) > QTY_EPS}


def _dedupe(items: list[str]) -> list[str]:
    """去重保序（blocked_dependents 可能被计划期与执行期各 append 一次）。"""
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


class RebalancePlanner:
    """规划域：构造参数由 OptionsRebalancer.__init__ 设置（rest/currency/
    order_type/limit_offset_pct/min_order_value/rebalance_threshold/
    order_label_prefix），与拆分前同源。"""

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
        return quantize_down_to_step(amount, step)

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

    # tick 分档 / 方向感知取整 / 限价生成统一收口在 deribit/pricing.py（永续共用）；
    # 下列薄委托仅为保留既有调用点（含测试 pin 的方法名与审计 D2 语义注释）。

    @staticmethod
    def _select_tick(info: dict, price: float) -> float:
        """按价格选 tick 分档（高价档 tick 更粗）。选档基准必须是最终限价而非 mid：
        buy 的 offset 会把限价推过档边界，若用 mid 选的细 tick 对跨档价取整，会得到
        非粗档 grid 整数倍的限价，被 Deribit 10043(price_wrong_tick) 拒单（审计 D2）。"""
        return select_tick(info, price)

    @staticmethod
    def _round_price(price: float, tick: float, action: str) -> float:
        """方向感知取整（buy 向上 / sell 向下），实现见 deribit/pricing.round_to_tick。"""
        return round_to_tick(price, tick, action)

    def _build_limit_price(
        self, *, action: str, mid: float, bid: float | None, ask: float | None, info: dict,
    ) -> float:
        """可成交限价：参考价 ×(1±offset) 后 tick 对齐 + 自洽重选档。

        参考价取 ask（buy）/bid（sell），缺簿回退 mid——用 mid 会让宽价差 OTM
        期权静默挂在簿内、15s 超时取消、整轮调仓 break。选档基准必须是最终
        限价而非 mid（审计 D2）：offset 可把限价推过 tick 档边界，用 mid 的细
        tick 取整跨档价会得到非 grid 价被 Deribit 拒单。
        """
        ref = (
            ask if ask and ask > 0 else mid
        ) if action == "buy" else bid if bid and bid > 0 else mid
        return build_limit_price(
            action=action, ref=ref, offset_pct=self.limit_offset_pct, info=info,
        )

    def _order_label(self, instrument: str, action: str, amount: float, target: float) -> str:
        return make_order_label(
            str(self.order_label_prefix),
            [self.currency, instrument, action, f"{amount:.8f}", f"{target:.8f}"],
        )

    @staticmethod
    def _order_slices(current: float, target: float) -> list[tuple[float, str, bool]]:
        """订单切分的期权视图：共享切分树（orders_common.slices）→ (带符号 delta, 标签, 平仓)。

        共享树给出 (action, 数量)；期权侧历史上以带符号 delta 驱动 _build_order
        （方向由符号重推，reduce_only 由平仓标记决定），故按 action 还原符号。
        """
        return [
            (amount if action == "buy" else -amount, tag, reduce_only)
            for action, amount, reduce_only, tag in slices(current, target, min_delta=0.0)
        ]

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
        if not reaches_threshold(order_delta, threshold):
            return None, None
        amount, plan_message = self._quantize_amount(
            abs(order_delta), amount_step, symbol=symbol, label=label,
        )
        skip = self._order_skip_reason(
            amount, min_amount=min_amount, mid=mid, symbol=symbol, label=label,
            order_delta=order_delta,
            buyback=is_close and order_delta > 0,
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
        buyback: bool = False,
    ) -> str | None:
        """量化后不可下单的跳过原因；可执行返回 None。

        两道闸：最小下单量（amount ≤ 0 或 < min_amount，1e-12 容差吸收步长
        网格浮点残渣）与名义金额门槛 min_order_value（便宜的保护/尾部腿可能被
        跳过导致无套保——属配置权衡，消息中提示调整入口）。

        buyback（Phase A：reduce_only 买回短腿）不受名义门槛约束：买回只降风险，
        而跳过它会触发降风险屏障、连带阻止本轮全部 C/D 腿（TLA+ F1），
        近乎归零的短腿会让策略在到期前一直无法开新短腿。
        """
        if amount <= 0 or amount + 1e-12 < min_amount:
            return (
                f"跳过 {symbol} {label}: 数量 {abs(order_delta):.6f} 量化后 "
                f"{amount:.6f} < 最小 {min_amount:g}"
            )
        notional = amount * mid
        if not buyback and notional < self.min_order_value:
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
        skips: list[dict[str, str]],
    ) -> tuple[list[OrderPlan], list[str]]:
        if not reaches_threshold(target - current, threshold):
            return [], []

        bid, ask, mark = self._book(symbol)
        mid = self._mid_from_book(bid, ask, mark)
        if mid is None or not math.isfinite(mid) or mid <= 0:
            reason = f"跳过 {symbol}: 无有效报价"
            for delta, _label, is_close in self._order_slices(current, target):
                if reaches_threshold(delta, threshold):
                    phase = self._phase_for("buy" if delta > 0 else "sell", is_close)
                    skips.append({"instrument": symbol, "phase": phase, "reason": reason})
            return [], [reason]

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
            if order is None:
                if message:  # 小于调仓阈值的无操作不算规划跳过
                    phase = self._phase_for("buy" if order_delta > 0 else "sell", is_close)
                    skips.append({"instrument": symbol, "phase": phase, "reason": message})
                continue
            if order.limit_price is not None and order.phase in {"A", "B", "D"}:
                # 沿用策略的入场价差上限。低价合约至少容纳 2 档盘口偏移和 1 档取整。
                limit = order.limit_price
                tick = self._select_tick(info, limit)
                spread = self.tail_spread if order.phase == "B" else self.wheel_spread
                if not mark or not math.isfinite(mark) or mark <= 0 or abs(limit - mark) > max(mark * spread, 3 * tick) + 1e-12:
                    detail = f"{symbol} {order.phase} 限价 {limit:g} 超出 mark 保护带或缺少有效 mark（mark={mark}）"
                    if order.phase != "A":
                        messages.append(f"跳过 {detail}")
                        skips.append({"instrument": symbol, "phase": order.phase, "reason": messages[-1]})
                        continue
                    logger.warning("%s，保留 reduce_only 买回", detail)
                    messages.append(f"警告：{detail}，保留买回")
            orders.append(order)
        return orders, messages

    @staticmethod
    def _phase_for(action: str, reduce_only: bool) -> str:
        """切分标签 + 方向 → 执行阶段（A 平短 / B mandatory hedge / C 卖 long / D 开新短）。

        reduce_only buy = 平旧空（A）；非 reduce_only buy = mandatory hedge，
        平旧仓重开与纯开新仓都属开新方向（B）；reduce_only sell = 减仓或卖旧
        long（C）；非 reduce_only sell = 开新短（D）。
        """
        if reduce_only:
            return "A" if action == "buy" else "C"
        return "B" if action == "buy" else "D"

    @staticmethod
    def _order_priority(order: OrderPlan) -> int:
        return {"A": 0, "B": 1, "C": 2, "D": 3}.get(order.phase, 3)

    def _required_risk_reducing_legs(
        self,
        current_dict: dict[str, float],
        target_positions: dict[str, float],
        threshold: float,
    ) -> list[tuple[str, str]]:
        """目标要求、且属于降风险屏障的腿：(合约, 阶段)。

        A = reduce_only 买回短腿，B = 新开/加仓 long（mandatory hedge）。
        二者都是 C（卖旧保护）/ D（开新短腿）的前提（specs/tla F1/F2）。
        """
        required: list[tuple[str, str]] = []
        for sym in sorted(set(current_dict) | set(target_positions)):
            current = float(current_dict.get(sym, 0.0))
            target = float(target_positions.get(sym, 0.0))
            if not reaches_threshold(target - current, threshold):
                continue
            for order_delta, _label, is_close in self._order_slices(current, target):
                if order_delta > 0 and reaches_threshold(order_delta, threshold):
                    required.append((sym, "A" if is_close else "B"))
        return required

    def _apply_hedge_dependency_gate(
        self,
        orders: list[OrderPlan],
        *,
        current_dict: dict[str, float],
        target_positions: dict[str, float],
        threshold: float,
        messages: list[str],
        skips: list[dict[str, str]],
    ) -> tuple[list[OrderPlan], list[str], list[str], list[str]]:
        """降风险腿（A 买回短腿 / B mandatory hedge）不可执行时，从计划中移除
        依赖它们的 C（卖旧 long 保护）与 D（开新短腿）。

        旧实现只移除 D：尾部滚动时新保护（B）被规划期丢弃，旧保护（C）照卖，
        短 Put 裸奔；A 被丢弃时 C/D 也照常执行（specs/tla F1/F2，HEDGE_ROLL /
        TP_RESELL 反例）。A/B 本身保留——它们只降风险。
        """
        required = self._required_risk_reducing_legs(
            current_dict, target_positions, threshold,
        )
        planned = {(order.instrument, order.phase) for order in orders}
        missing = [(sym, phase) for sym, phase in required if (sym, phase) not in planned]
        unexecutable = _dedupe([sym for sym, _phase in missing])
        planning_errors: list[str] = []
        blocked: list[str] = []
        if not missing:
            return orders, planning_errors, unexecutable, blocked

        for sym, phase in missing:
            kind = "mandatory hedge" if phase == "B" else "买回短腿"
            err = f"{kind} 不可执行: {sym}"
            planning_errors.append(err)
            messages.append(err)

        kept: list[OrderPlan] = []
        for order in orders:
            if order.phase in {"C", "D"}:
                blocked.append(order.instrument)
                kind = "dependent short" if order.phase == "D" else "long 保护卖出"
                msg = (
                    f"阻止 {kind} {order.instrument}: "
                    f"降风险腿未进入可执行计划 ({', '.join(unexecutable)})"
                )
                messages.append(msg)
                planning_errors.append(msg)
                skips.append({"instrument": order.instrument, "phase": order.phase, "reason": msg})
                continue
            kept.append(order)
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
        threshold = max(float(self.rebalance_threshold), 0.0)
        skips: list[dict[str, str]] = []
        for sym in all_instruments:
            instrument_orders, instrument_messages = self._plan_instrument_orders(
                sym,
                float(current_dict.get(sym, 0.0)),
                float(target_positions.get(sym, 0.0)),
                threshold,
                skips,
            )
            orders.extend(instrument_orders)
            messages.extend(instrument_messages)

        orders, planning_errors, unexecutable, blocked = self._apply_hedge_dependency_gate(
            orders,
            current_dict=current_dict,
            target_positions=target_positions,
            threshold=threshold,
            messages=messages,
            skips=skips,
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
            planning_skips=skips,
        )
