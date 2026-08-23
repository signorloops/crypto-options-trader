"""Deribit 币本位永续（Wheel 接管 / Delta 对冲）。"""

from __future__ import annotations

import hashlib
import math

from deribit.rest import DeribitRest
from execution.orders import reconcile_after_transient, wait_for_order_fill
from models.perp import (
    PERP_INSTRUMENT,
    InversePerpSpec,
    btc_exposure_from_contracts,
    contracts_from_usd_size,
    get_perp_spec,
)


class PerpExecutor:
    def __init__(self, rest: DeribitRest, symbol: str = PERP_INSTRUMENT, cfg: dict | None = None):
        self.rest = rest
        self.symbol = symbol
        self.spec: InversePerpSpec = get_perp_spec(symbol, cfg)
        exec_cfg = (cfg or {}).get("execution", {})
        self.fill_timeout_seconds = float(exec_cfg.get("fill_timeout_seconds", 15.0))
        self.fill_poll_interval_seconds = float(exec_cfg.get("fill_poll_interval_seconds", 0.5))
        self.order_label_prefix = str(exec_cfg.get("order_label_prefix", "cot"))[:24]

    def get_position(self, *, allow_fallback: bool = False) -> float:
        """Return the signed position in internal contract units."""
        try:
            result = self.rest.private_get(
                "private/get_position",
                {"instrument_name": self.symbol},
            )
            if not isinstance(result, dict):
                raise RuntimeError(f"{self.symbol} 仓位响应格式无效")
            size_usd = float(result.get("size", 0.0))
            # 审计 F3：float("nan") 不抛异常，会绕过后置 abs(x)>=1 校验
            if size_usd != size_usd:  # NaN
                raise ValueError(f"{self.symbol} size 为 NaN")
            return contracts_from_usd_size(size_usd, self.spec)
        except (TypeError, ValueError, ZeroDivisionError) as exc:
            if allow_fallback:
                return 0.0
            raise RuntimeError(f"{self.symbol} 仓位响应数值无效: {exc}") from exc
        except RuntimeError:
            if allow_fallback:
                return 0.0
            raise

    def plan_contracts(
        self,
        spot: float,
        target_contracts: float,
        current_contracts: float | None = None,
        *,
        allow_fallback: bool = False,
    ) -> dict | None:
        cur = (
            current_contracts
            if current_contracts is not None
            else self.get_position(allow_fallback=allow_fallback)
        )
        target_contracts = float(round(target_contracts))
        cur = float(round(cur))
        delta = target_contracts - cur
        if abs(delta) < 1.0:
            return None
        steps: list[dict] = []
        if cur != 0 and target_contracts != 0 and cur * target_contracts < 0:
            steps.append({
                "action": "buy" if cur < 0 else "sell",
                "amount": abs(cur),
                "reduce_only": True,
                "reason": "平旧仓",
            })
            steps.append({
                "action": "buy" if target_contracts > 0 else "sell",
                "amount": abs(target_contracts),
                "reduce_only": False,
                "reason": "开新仓",
            })
        else:
            steps.append({
                "action": "buy" if delta > 0 else "sell",
                "amount": abs(delta),
                "reduce_only": abs(target_contracts) < abs(cur),
                "reason": "减仓" if abs(target_contracts) < abs(cur) else "开仓/加仓",
            })
        target_btc = btc_exposure_from_contracts(target_contracts, spot, self.spec) if spot > 0 else 0.0
        return {
            "instrument": self.symbol,
            "action": steps[0]["action"] if len(steps) == 1 else "rebalance",
            "amount": sum(step["amount"] for step in steps),
            "amount_unit": "contracts",
            "current_contracts": cur,
            "target_contracts": target_contracts,
            "target_btc": target_btc,
            "steps": steps,
            "reason": (
                f"Inverse Perp: {cur:.0f} → {target_contracts:.0f} 张 "
                f"(≈{target_btc:.4f} BTC @ {spot:,.0f})"
            ),
        }

    def execute_plan(
        self,
        plan: dict | None,
        *,
        dry_run: bool = True,
        order_type: str = "market",
        limit_offset_pct: float = 0.002,
    ) -> dict | None:
        if plan is None:
            return None
        if dry_run:
            return {
                "dry_run": True,
                "steps": [
                    self._order_params(step, plan, order_type, limit_offset_pct)
                    for step in plan.get("steps", [plan])
                ],
            }

        api_spec = self.fetch_spec_from_api()
        if (
            abs(api_spec.contract_size_usd - self.spec.contract_size_usd) > 1e-12
            or api_spec.settle_ccy != self.spec.settle_ccy
        ):
            raise RuntimeError(
                f"{self.symbol} 本地规格为 {self.spec.contract_size_usd:g} {self.spec.settle_ccy}，"
                f"交易所为 {api_spec.contract_size_usd:g} {api_spec.settle_ccy}"
            )

        pending = self.rest.private_get(
            "private/get_open_orders_by_instrument",
            {"instrument_name": self.symbol},
        )
        if pending:
            ids = ", ".join(str(order.get("order_id", "?")) for order in pending)
            raise RuntimeError(f"{self.symbol} 存在未完成挂单 {ids}")

        confirmed_orders: list[dict] = []
        steps = plan.get("steps", [plan])
        for index, step in enumerate(steps):
            params = self._order_params(step, plan, order_type, limit_offset_pct, index=index)
            try:
                result = self.rest.private_get(f"private/{step['action']}", params)
                confirmed_orders.append(wait_for_order_fill(
                    self.rest,
                    result,
                    timeout_seconds=self.fill_timeout_seconds,
                    poll_interval_seconds=self.fill_poll_interval_seconds,
                ))
            except RuntimeError as exc:
                # 提交/轮询瞬时错误：永续订单可能已落地。按 label 对账取消该 instrument
                # 下可能存在的挂单，避免孤儿单，再上抛由调用方记 partial。
                cancelled = reconcile_after_transient(
                    self.rest, instrument=self.symbol, label=params.get("label"),
                )
                # 两步反转的第二步（开新仓）失败：账户停在对冲归零状态（审计 P1-7）。
                # 无论瞬时错误是否伴随落地挂单，同轮都尝试补偿一次——把仓位推向
                # 目标方向，避免裸暴露到下一轮。补偿失败如实报告。
                if (
                    index == len(steps) - 1
                    and len(steps) > 1
                    and not step.get("reduce_only", False)
                    and confirmed_orders
                ):
                    recovery = self._recover_reversal(plan, order_type, limit_offset_pct)
                    raise RuntimeError(
                        f"{self.symbol} 反转开新仓失败: {exc}；{recovery}"
                    ) from exc
                if cancelled:
                    raise RuntimeError(
                        f"{self.symbol} 步骤瞬时错误，已取消可能落地的挂单 {cancelled}: {exc}"
                    ) from exc
                raise

        confirmed_contracts = self.get_position()
        target_contracts = float(plan["target_contracts"])
        if abs(confirmed_contracts - target_contracts) >= 1.0:
            raise RuntimeError(
                f"{self.symbol} 成交后仓位 {confirmed_contracts:.0f} 与目标 {target_contracts:.0f} 不一致"
            )
        return {
            "orders": confirmed_orders,
            "order": confirmed_orders[-1] if confirmed_orders else {},
            "confirmed_contracts": confirmed_contracts,
        }

    def _recover_reversal(
        self,
        plan: dict,
        order_type: str,
        limit_offset_pct: float,
    ) -> str:
        """两步反转的开新仓腿失败后，朝目标方向重试一次（把仓位推向 target）。

        返回注入到异常消息里的补偿说明；补偿本身失败时如实报告，调用方需人工介入。
        补偿前必须重读真实仓位（不 allow_fallback）——读取失败说明仓位未知，
        任何定量补偿都可能超调，此时只报告不动作。
        """
        current = self.get_position()  # 读取失败直接抛，不静默回退 0.0
        target = float(plan["target_contracts"])
        if abs(current - target) < 1.0:
            return "补偿检查：当前仓位已等于目标，无需恢复"
        rebuild = {
            "action": "buy" if current < target else "sell",
            "amount": abs(target - current),
            "reduce_only": False,
            "reason": "反转失败补偿",
        }
        try:
            params = self._order_params(rebuild, plan, order_type, limit_offset_pct, index=99)
            result = self.rest.private_get(f"private/{rebuild['action']}", params)
            wait_for_order_fill(
                self.rest,
                result,
                timeout_seconds=self.fill_timeout_seconds,
                poll_interval_seconds=self.fill_poll_interval_seconds,
            )
            restored = self.get_position()
            return f"补偿成交 {rebuild['action']} {rebuild['amount']:.0f} 张，仓位恢复至 {restored:.0f}"
        except RuntimeError as exc2:
            return f"补偿下单也失败（{exc2}），账户停在对冲归零状态，需人工介入"

    def _order_params(
        self,
        step: dict,
        plan: dict,
        order_type: str,
        limit_offset_pct: float,
        *,
        index: int = 0,
    ) -> dict:
        params = {
            "instrument_name": plan["instrument"],
            "contracts": step["amount"],
            "type": order_type,
            "reduce_only": bool(step.get("reduce_only", False)),
            "label": self._order_label(step, plan, index),
        }
        if order_type == "limit":
            price = self._limit_price(step["action"], limit_offset_pct)
            if price is None:
                raise RuntimeError(f"{self.symbol} 无有效报价，无法生成限价单")
            params["price"] = self._round_price_to_tick(price, step["action"])
        return params

    def _order_label(self, step: dict, plan: dict, index: int) -> str:
        payload = (
            f"{self.symbol}|{step['action']}|{step['amount']:.8f}|"
            f"{plan['target_contracts']:.8f}|{index}"
        )
        digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
        return f"{self.order_label_prefix}-{digest}"[:64]

    def _round_price_to_tick(self, price: float, action: str) -> float:
        info = self.rest.public_get(
            "public/get_instrument",
            {"instrument_name": self.symbol},
        )
        tick = float((info or {}).get("tick_size", 0.5))
        if tick <= 0:
            return round(price, 8)
        units = price / tick
        # 方向感知：买单向上取整（积极跨价确保成交），卖单向下取整，
        # 与 OptionsRebalancer._round_price 一致，避免买单被向下取整后低于
        # 预期偏移而被动挂单、超时不成交。
        rounded = math.ceil(units - 1e-12) if action == "buy" else math.floor(units + 1e-12)
        return round(max(rounded * tick, tick), 8)

    def _limit_price(self, action: str, offset: float) -> float | None:
        ticker = self.rest.public_get("public/ticker", {"instrument_name": self.symbol})
        bid = ticker.get("best_bid_price")
        ask = ticker.get("best_ask_price")
        mark = ticker.get("mark_price") or ticker.get("index_price")
        if action == "buy":
            base = ask or mark
            return float(base) * (1.0 + offset) if base else None
        base = bid or mark
        return float(base) * (1.0 - offset) if base else None

    def fetch_spec_from_api(self) -> InversePerpSpec:
        info = self.rest.public_get("public/get_instrument", {"instrument_name": self.symbol})
        if not isinstance(info, dict):
            raise RuntimeError(f"{self.symbol} 合约规格响应格式无效")
        try:
            contract_size = float(info["contract_size"])
            settlement_currency = str(info["settlement_currency"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"{self.symbol} 合约规格缺少有效字段: {exc}") from exc
        if contract_size <= 0 or not settlement_currency:
            raise RuntimeError(f"{self.symbol} 合约规格数值无效")
        return InversePerpSpec(
            symbol=self.symbol,
            contract_size_usd=contract_size,
            settle_ccy=settlement_currency,
        )
