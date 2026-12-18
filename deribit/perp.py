"""Deribit 币本位永续（Wheel 接管 / Delta 对冲）。"""

from __future__ import annotations

import math
import time

from deribit.orders_common import make_order_label, slices
from deribit.pricing import DEFAULT_PERP_TICK, round_to_tick
from deribit.rest import DeribitRest
from execution.fills import normalize_order_id
from execution.orders import (
    LABEL_SWEEP_SKEW_MS,
    OrderStateUnknown,
    fill_average_price,
    fills_by_label,
    reconcile_after_transient,
    wait_for_order_fill,
)
from models.perp import (
    PERP_INSTRUMENT,
    InversePerpSpec,
    btc_exposure_from_contracts,
    contracts_from_usd_size,
    get_perp_spec,
)


class PerpExecutionError(RuntimeError):
    """多步调仓失败时携带已成交订单（前序步骤已落地、后续步骤失败）。

    保持 RuntimeError 子类以兼容现有 ``except RuntimeError`` 调用方；
    run_trade/executor._execute_live_target 据 confirmed_orders 把已成交
    订单并入 fills 落 partial，否则前序步骤的真实成交丢失（权利金/仓位
    账目与交易所不一致）。unverified_orders 保留方向或数值异常、待人工核对的原始成交证据（复审 R10）。
    """

    def __init__(
        self,
        msg: str,
        *,
        confirmed_orders: list[dict] | None = None,
        unverified_orders: list[dict] | None = None,
    ) -> None:
        super().__init__(msg)
        self.confirmed_orders: list[dict] = list(confirmed_orders or [])
        self.unverified_orders: list[dict] = list(unverified_orders or [])


class PerpFillAttributionError(OrderStateUnknown):
    """永续成交回包方向与已知下单步骤矛盾或数值非法，需保留原始成交证据并要求人工核对（复审 R10）。"""

    def __init__(self, msg: str, *, raw_fill: dict) -> None:
        super().__init__(msg)
        self.raw_fill = dict(raw_fill)


class PerpExecutor:
    # 限价模式取整所需的 instrument 信息在计划期取一次缓存到实例：
    # 消除旧实现「每下一单都 public/get_instrument 取 tick_size」的 API 开销。
    # 类级默认 None：绕过 __init__ 构造的实例（测试）也能安全惰性拉取。
    _instrument_info: dict | None = None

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
            if result.get("size") is None or isinstance(result.get("size"), bool):
                # 审计 B-13：缺 size 不得推断为空仓
                raise ValueError(f"{self.symbol} 仓位响应缺少 size")
            size_usd = float(result["size"])
            # 审计 F3：float("nan") 不抛异常，会绕过后置 abs(x)>=1 校验（Inf 同理）
            if not math.isfinite(size_usd):
                raise ValueError(f"{self.symbol} size 非有限: {size_usd!r}")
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
        # 共享切分树（orders_common.slices）：反转先平旧仓再开新仓 / 减仓 / 开仓，
        # 与期权侧 OptionsRebalancer._order_slices 同一份逻辑。
        slices_out = slices(cur, target_contracts, min_delta=1.0)
        if not slices_out:
            return None
        steps: list[dict] = [
            {"action": action, "amount": amount, "reduce_only": reduce_only, "reason": tag}
            for action, amount, reduce_only, tag in slices_out
        ]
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
        if not isinstance(pending, list):
            # null / 错误结构不能证明「无挂单」（审计 B-06）
            raise RuntimeError(f"{self.symbol} 挂单查询回包无效（{type(pending).__name__}），拒绝下单")
        if pending:
            ids = ", ".join(str(order.get("order_id", "?")) for order in pending)
            raise RuntimeError(f"{self.symbol} 存在未完成挂单 {ids}")

        confirmed_orders: list[dict] = []
        unverified_orders: list[dict] = []
        steps = plan.get("steps", [plan])
        for index, step in enumerate(steps):
            params = self._order_params(step, plan, order_type, limit_offset_pct, index=index)
            submitted_ms = int(time.time() * 1000)
            try:
                result = self.rest.private_get(f"private/{step['action']}", params)
                raw_fill = wait_for_order_fill(
                    self.rest,
                    result,
                    timeout_seconds=self.fill_timeout_seconds,
                    poll_interval_seconds=self.fill_poll_interval_seconds,
                )
                confirmed_orders.append(self._normalize_step_fill(raw_fill, step["action"]))
            except PerpFillAttributionError as attr_exc:
                unverified_orders.append(attr_exc.raw_fill)
                raise PerpExecutionError(
                    f"{self.symbol} 成交回包归属校验失败，需人工核对: {attr_exc}",
                    confirmed_orders=confirmed_orders,
                    unverified_orders=unverified_orders,
                ) from attr_exc
            except Exception as exc:
                # 提交/轮询瞬时错误：永续订单可能已落地。按 label 对账取消该 instrument
                # 下可能存在的挂单，避免孤儿单，再上抛由调用方记 partial。
                try:
                    cancelled = reconcile_after_transient(
                        self.rest, instrument=self.symbol, label=params.get("label"),
                    )
                    landed = self._landed_fills(
                        exc, step=step, label=params.get("label"),
                        since_ms=submitted_ms - LABEL_SWEEP_SKEW_MS, known=confirmed_orders,
                        unverified=unverified_orders,
                    )
                except Exception as unknown:
                    # 挂单查询 / 撤单 / 成交查询失败：订单可能仍挂着或成交量未知，
                    # 不做反转补偿（可能叠加下单）。
                    raise PerpExecutionError(
                        f"{self.symbol} 步骤失败且订单状态未知（{unknown}），需人工核对挂单: {exc}",
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    ) from exc
                # 已落地的成交（撤单前部分成交、撤单竞态中成交、提交响应丢失但已成交）
                # 先并入 confirmed_orders，否则 partial 状态的 fills 账本漏记。
                confirmed_orders.extend(landed)
                if unverified_orders:
                    raise PerpExecutionError(
                        f"{self.symbol} 清扫成交存在方向或数值矛盾，需人工核对: {exc}",
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    ) from exc
                if isinstance(exc, OrderStateUnknown) or not isinstance(exc, RuntimeError):
                    raise PerpExecutionError(
                        f"{self.symbol} 订单状态未知，已按 label 核对，停止后续步骤及补偿: {exc}",
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    ) from exc
                if any(str(f.get("order_state", "")).lower() == "filled" for f in landed):
                    continue  # 这一步其实已足额成交，照常执行下一步
                # 两步反转的第二步（开新仓）失败：账户停在对冲归零状态（审计 P1-7）。
                # 无论瞬时错误是否伴随落地挂单，同轮都尝试补偿一次——把仓位推向
                # 目标方向，避免裸暴露到下一轮。补偿失败如实报告。
                # run_trade 把反转拆成减仓 / 加仓两个子计划（F3），加仓子计划只有
                # 一步，由 reversal_open 标记它是已确认平仓之后的开新仓。
                second_leg = (len(steps) > 1 and bool(confirmed_orders)) or bool(
                    plan.get("reversal_open")
                )
                if (
                    index == len(steps) - 1
                    and second_leg
                    and not step.get("reduce_only", False)
                ):
                    recovery = self._recover_reversal(
                        plan, order_type, limit_offset_pct,
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    )
                    raise PerpExecutionError(
                        f"{self.symbol} 反转开新仓失败: {exc}；{recovery}",
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    ) from exc
                if cancelled:
                    raise PerpExecutionError(
                        f"{self.symbol} 步骤瞬时错误，已取消可能落地的挂单 {cancelled}: {exc}",
                        confirmed_orders=confirmed_orders,
                        unverified_orders=unverified_orders,
                    ) from exc
                raise PerpExecutionError(
                    f"{self.symbol} 步骤失败: {exc}",
                    confirmed_orders=confirmed_orders,
                    unverified_orders=unverified_orders,
                ) from exc

        try:
            confirmed_contracts = self.get_position()
        except Exception as pos_exc:
            raise PerpExecutionError(
                f"{self.symbol} 成交后持仓查询失败: {pos_exc}",
                confirmed_orders=confirmed_orders,
                unverified_orders=unverified_orders,
            ) from pos_exc
        target_contracts = float(plan["target_contracts"])
        if abs(confirmed_contracts - target_contracts) >= 1.0:
            raise PerpExecutionError(
                f"{self.symbol} 成交后仓位 {confirmed_contracts:.0f} 与目标 {target_contracts:.0f} 不一致",
                confirmed_orders=confirmed_orders,
                unverified_orders=unverified_orders,
            )
        return {
            "orders": confirmed_orders,
            "order": confirmed_orders[-1] if confirmed_orders else {},
            "confirmed_contracts": confirmed_contracts,
        }

    def _normalize_step_fill(self, fill: dict, expected_action: str) -> dict:
        """将成交与已知下单步骤关联并核验回包方向与数值（复审 R10）。"""
        expected = str(expected_action).strip().lower()
        if expected not in {"buy", "sell"}:
            raise PerpFillAttributionError(
                f"{self.symbol} 未知下单方向 {expected_action!r}",
                raw_fill=fill,
            )
        raw_dir = fill.get("direction")
        if raw_dir is None or (isinstance(raw_dir, str) and raw_dir.strip().lower() in {"", expected}):
            direction = expected
        else:
            raise PerpFillAttributionError(
                f"{self.symbol} 回包 direction={raw_dir!r} 与下单步骤 {expected!r} 矛盾",
                raw_fill=fill,
            )
        raw_qty = fill.get("filled_amount", 0.0)
        if raw_qty is None:
            raw_qty = 0.0
        raw_px = fill_average_price(fill)
        if isinstance(raw_qty, bool) or isinstance(raw_px, bool):
            raise PerpFillAttributionError(
                f"{self.symbol} 回包数量或价格类型非法",
                raw_fill=fill,
            )
        try:
            qty = float(raw_qty)
            px = float(raw_px)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PerpFillAttributionError(
                f"{self.symbol} 回包数量或价格无法解析: {exc}",
                raw_fill=fill,
            ) from exc
        if not math.isfinite(qty) or qty < 0.0 or not math.isfinite(px) or px < 0.0:
            raise PerpFillAttributionError(
                f"{self.symbol} 回包数量或价格越界: filled_amount={raw_qty!r}, average_price={raw_px!r}",
                raw_fill=fill,
            )
        return {**fill, "order_id": normalize_order_id(fill.get("order_id")), "direction": direction, "filled_amount": qty, "average_price": px}

    def _landed_fills(
        self,
        exc: Exception,
        *,
        step: dict,
        label: str | None,
        since_ms: int,
        known: list[dict],
        unverified: list[dict] | None = None,
    ) -> list[dict]:
        """失败步骤已落地的成交：OrderNotConfirmed.partial_fill + 按 label 清扫。

        与期权执行器的 F5 清扫同一机制：label 含步骤序号，since_ms 排除更早运行的
        同名订单；已在 known 里的订单不重复记录。查询失败抛 OrderStateUnknown。
        """
        seen = {normalize_order_id(order.get("order_id")) for order in known}
        candidates: list[dict] = []
        partial = getattr(exc, "partial_fill", None)
        if partial:
            candidates.append(partial)
        if label:
            candidates.extend(
                fills_by_label(self.rest, instrument=self.symbol, label=label, since_ms=since_ms)
            )
        landed: list[dict] = []
        for fill in candidates:
            order_id = normalize_order_id(fill.get("order_id"))
            if float(fill.get("filled_amount", 0.0) or 0.0) <= 0.0 or (order_id and order_id in seen):
                continue
            seen.add(order_id)
            try:
                landed.append(self._normalize_step_fill(fill, step["action"]))
            except PerpFillAttributionError as attr_exc:
                if unverified is not None:
                    unverified.append(attr_exc.raw_fill)
                else:
                    raise
        return landed

    def _recover_reversal(
        self,
        plan: dict,
        order_type: str,
        limit_offset_pct: float,
        *,
        confirmed_orders: list[dict],
        unverified_orders: list[dict] | None = None,
    ) -> str:
        """两步反转的开新仓腿失败后，朝目标方向重试一次（把仓位推向 target）。

        返回注入到异常消息里的补偿说明；补偿本身失败时如实报告，调用方需人工介入。
        补偿前必须重读真实仓位（不 allow_fallback）——读取失败说明仓位未知，
        任何定量补偿都可能超调，此时只报告不动作。

        补偿单的成交（含失败时已落地的部分）追加进 confirmed_orders：它随
        PerpExecutionError 落进 partial 的 fills，否则账本漏记这笔真实成交。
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
        params: dict = {}
        submitted_ms = int(time.time() * 1000)
        try:
            params = self._order_params(rebuild, plan, order_type, limit_offset_pct, index=99)
            result = self.rest.private_get(f"private/{rebuild['action']}", params)
            fill = wait_for_order_fill(
                self.rest,
                result,
                timeout_seconds=self.fill_timeout_seconds,
                poll_interval_seconds=self.fill_poll_interval_seconds,
            )
            confirmed_orders.append(self._normalize_step_fill(fill, rebuild["action"]))
            restored = self.get_position()
            return f"补偿成交 {rebuild['action']} {rebuild['amount']:.0f} 张，仓位恢复至 {restored:.0f}"
        except PerpFillAttributionError as attr_exc:
            if unverified_orders is not None:
                unverified_orders.append(attr_exc.raw_fill)
            return f"补偿成交回包方向矛盾需人工核对（{attr_exc}）"
        except Exception as exc2:
            note = ""
            if params.get("label"):
                try:
                    reconcile_after_transient(self.rest, instrument=self.symbol, label=params["label"])
                    landed = self._landed_fills(
                        exc2, step=rebuild, label=params["label"],
                        since_ms=submitted_ms - LABEL_SWEEP_SKEW_MS, known=confirmed_orders,
                        unverified=unverified_orders,
                    )
                    confirmed_orders.extend(landed)
                    if landed:
                        note = f"；补偿单已落地成交 {len(landed)} 笔，已记录"
                except Exception as unknown:
                    note = f"；补偿单状态未知（{unknown}），需人工核对挂单"
            return f"补偿下单也失败（{exc2}）{note}，账户可能停在对冲归零状态，需人工介入"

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
        # 对账关联键（orders_common.make_order_label 契约）：拼接顺序/格式勿改
        return make_order_label(
            self.order_label_prefix,
            [self.symbol, step["action"], f"{step['amount']:.8f}",
             f"{plan['target_contracts']:.8f}", str(index)],
        )

    def _round_price_to_tick(self, price: float, action: str) -> float:
        # 方向感知：买单向上取整（积极跨价确保成交），卖单向下取整，
        # 与期权侧同一实现（deribit/pricing.round_to_tick），避免买单被向下取整
        # 后低于预期偏移而被动挂单、超时不成交。
        return round(
            round_to_tick(
                price,
                float((self._fetch_instrument_info() or {}).get("tick_size", DEFAULT_PERP_TICK)),
                action,
            ),
            8,
        )

    def _limit_price(self, action: str, offset: float) -> float | None:
        """限价参考价：ask（buy）/bid（sell），缺簿回退 mark/index。

        tick 对齐与方向取整在 _order_params 里走共享 round_to_tick（永续不分档：
        get_instrument 无 tick_size_steps，select_tick 恒返回基础 tick，与期权
        自洽重选档路径同源、行为单趟等价）。
        """
        ticker = self.rest.public_get("public/ticker", {"instrument_name": self.symbol})
        bid = ticker.get("best_bid_price")
        ask = ticker.get("best_ask_price")
        mark = ticker.get("mark_price") or ticker.get("index_price")
        if action == "buy":
            base = ask or mark
            return float(base) * (1.0 + offset) if base else None
        base = bid or mark
        return float(base) * (1.0 - offset) if base else None

    def _fetch_instrument_info(self) -> dict:
        """public/get_instrument 载荷，实例级缓存一次（限价模式不再每单一查）。

        缓存仅服务取整用的 tick_size；合约规格一致性校验仍走 fetch_spec_from_api
        （每次 execute_plan 实时拉取，防止交易所改规格后本地失配下单）。
        查询失败原样上抛（fail-closed，与重构前逐单查询的失败语义一致），
        只有成功结果才进缓存。
        """
        if self._instrument_info is None:
            self._instrument_info = self.rest.public_get(
                "public/get_instrument",
                {"instrument_name": self.symbol},
            ) or {}
        return self._instrument_info

    def fetch_spec_from_api(self) -> InversePerpSpec:
        info = self.rest.public_get("public/get_instrument", {"instrument_name": self.symbol})
        if not isinstance(info, dict):
            raise RuntimeError(f"{self.symbol} 合约规格响应格式无效")
        try:
            contract_size = float(info["contract_size"])
            settlement_currency = str(info["settlement_currency"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"{self.symbol} 合约规格缺少有效字段: {exc}") from exc
        # NaN / Inf 不满足 <=0，须显式核对有限性（审计 B-09）
        if not math.isfinite(contract_size) or contract_size <= 0 or not settlement_currency:
            raise RuntimeError(f"{self.symbol} 合约规格数值无效")
        return InversePerpSpec(
            symbol=self.symbol,
            contract_size_usd=contract_size,
            settle_ccy=settlement_currency,
        )
