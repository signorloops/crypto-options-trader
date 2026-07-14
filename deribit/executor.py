"""
Deribit 期权组合调仓执行器

将目标持仓（raw_symbol → 张数）转为实际订单。
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd

from deribit.rest import DeribitRest, TransientError
from execution.live_state import position_residuals, positions_match
from execution.orders import OrderNotConfirmed, reconcile_after_transient, wait_for_order_fill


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

    def _instrument_rules(self, instrument: str, price: float) -> tuple[float, float]:
        try:
            info = self.rest.public_get(
                "public/get_instrument",
                {"instrument_name": instrument},
            )
        except RuntimeError:
            if not self.dry_run:
                raise
            info = {}
        min_amount = float((info or {}).get("min_trade_amount", 0.1))
        tick = float((info or {}).get("tick_size", 0.0005))
        for step in (info or {}).get("tick_size_steps", []) or []:
            if price >= float(step.get("above_price", float("inf"))):
                tick = float(step.get("tick_size", tick))
        return min_amount, tick

    @staticmethod
    def _round_price(price: float, tick: float, action: str) -> float:
        if tick <= 0:
            return price
        units = price / tick
        rounded = math.ceil(units - 1e-12) if action == "buy" else math.floor(units + 1e-12)
        return max(rounded * tick, tick)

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
        tick: float,
        threshold: float,
    ) -> tuple[OrderPlan | None, str | None]:
        if abs(order_delta) < threshold:
            return None, None
        amount = abs(order_delta)
        if amount + 1e-12 < min_amount:
            return None, f"跳过 {symbol} {label}: 数量 {amount:.6f} < 最小 {min_amount:g}"
        notional = amount * mid
        if notional < self.min_order_value:
            return None, f"跳过 {symbol} {label}: 名义金额 {notional:.6f} < 最小 {self.min_order_value}"

        action = "buy" if order_delta > 0 else "sell"
        limit_price = None
        if self.order_type == "limit":
            offset = self.limit_offset_pct
            # 可成交限价：买挂到卖一(ask)之上、卖挂到买一(bid)之下（对齐 perp._limit_price
            # 用 ask/bid-or-mark）。用 mid 会让宽价差 OTM 期权——Wheel 的核心产品——
            # 静默挂在簿内、15s 超时取消、整轮调仓 break。
            if action == "buy":
                ref = ask if (ask and ask > 0) else mid
            else:
                ref = bid if (bid and bid > 0) else mid
            raw_price = ref * (1 + offset) if action == "buy" else ref * (1 - offset)
            limit_price = self._round_price(raw_price, tick, action)
        return OrderPlan(
            instrument=symbol,
            action=action,
            amount=amount,
            order_type=self.order_type,
            limit_price=limit_price,
            reason=f"{label}: 持仓 {current:+.1f} → {target:+.1f}",
            reduce_only=is_close,
            label=self._order_label(symbol, action, amount, target),
        ), None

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

        min_amount, tick = self._instrument_rules(symbol, mid)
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
                tick=tick,
                threshold=threshold,
            )
            if message:
                messages.append(message)
            if order:
                orders.append(order)
        return orders, messages

    @staticmethod
    def _order_priority(order: OrderPlan) -> int:
        if order.reduce_only and order.action == "buy":
            return 0
        if not order.reduce_only and order.action == "buy":
            return 1
        if order.reduce_only and order.action == "sell":
            return 2
        return 3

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

        return RebalanceResult(
            currency=self.currency,
            equity_btc=equity,
            target_positions={k: v for k, v in target_positions.items() if v != 0},
            current_positions=current_dict,
            orders=sorted(orders, key=self._order_priority),
            executed=False,
            messages=messages,
        )

    def execute_rebalance(
        self,
        target_positions: dict[str, float],
        *,
        valuation_date: str = "",
    ) -> RebalanceResult:
        vd = valuation_date or datetime.now(timezone.utc).date().isoformat()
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

        successes = 0
        failures = 0
        for order in plan.orders:
            params = {
                "instrument_name": order.instrument,
                "amount": order.amount,
                "type": order.order_type,
                "label": order.label,
                "reduce_only": order.reduce_only,
            }
            if order.order_type == "limit" and order.limit_price:
                params["price"] = round(order.limit_price, 6)

            method = f"private/{order.action}"
            try:
                result = self.rest.private_get(method, params)
                filled = wait_for_order_fill(
                    self.rest,
                    result,
                    timeout_seconds=float(getattr(self, "fill_timeout_seconds", 15.0)),
                    poll_interval_seconds=float(getattr(self, "fill_poll_interval_seconds", 0.5)),
                )
                plan.messages.append(
                    f"已成交 {order.action} {order.amount} {order.instrument} "
                    f"order_id={filled.get('order_id', '?')}"
                )
                plan.confirmed_order_ids.append(str(filled.get("order_id", "")))
                plan.confirmed_orders.append({
                    "instrument": order.instrument,
                    "action": order.action,
                    "requested_amount": order.amount,
                    "order_id": str(filled.get("order_id", "")),
                    "order_state": str(filled.get("order_state", "filled")),
                    "filled_amount": float(filled.get("filled_amount", order.amount)),
                    "average_price": float(filled.get("average_price", filled.get("price", 0.0)) or 0.0),
                    "reduce_only": order.reduce_only,
                    "reason": order.reason,
                })
                successes += 1
            except TransientError as exc:
                # 提交侧瞬时错误：订单可能已落地但未拿到 order_id。按 label 对账取消可能
                # 落地的挂单，满足「成交或取消」，再跳过该腿继续后续调仓。
                cancelled = reconcile_after_transient(
                    self.rest, instrument=order.instrument, label=order.label,
                )
                note = f"已取消可能落地的挂单 {cancelled}" if cancelled else "未发现可取消的挂单"
                plan.messages.append(f"瞬时错误，跳过 {order.instrument}: {exc}（{note}）")
                failures += 1
                continue
            except OrderNotConfirmed as exc:
                # 限价单超时/轮询失败后已干净取消（契约已满足）：跳过该腿，不一错即中止整轮。
                plan.messages.append(f"未成交/已取消 {order.instrument}: {exc}")
                failures += 1
                continue
            except RuntimeError as exc:
                plan.messages.append(f"下单失败 {order.instrument}: {exc}")
                failures += 1
                break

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
