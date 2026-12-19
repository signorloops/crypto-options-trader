"""
Deribit 期权组合调仓执行器

将目标持仓（raw_symbol → 张数）转为实际订单。
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum

import pandas as pd

from config.schema import section_default
from deribit.orders_common import OrderPlan, RebalanceResult
from deribit.planner import RebalancePlanner, _dedupe
from deribit.portfolio_margin import finite_float
from deribit.rest import DeribitRest, TransientError
from execution.fills import normalize_order_id
from execution.live_state import position_residuals, positions_match
from execution.orders import (
    LABEL_SWEEP_SKEW_MS,
    OrderNotConfirmed,
    OrderStateUnknown,
    fill_average_price,
    fills_by_label,
    reconcile_after_transient,
    wait_for_order_fill,
)
from models.fees import FeeSchedule
from models.option_math import parse_option_symbol
from models.perp import get_perp_symbol

logger = logging.getLogger(__name__)


class OrderOutcome(StrEnum):
    """单腿执行结果，供 _execute_orders 薄编排做计数 / 降风险屏障 / 中止决策。"""

    FILLED = "filled"            # 足额成交（含 C/D 腿的部分成交——屏障只看降风险腿 A/B）
    PARTIAL_HEDGE = "partial_hedge"  # mandatory hedge 部分成交：视为未确认，须阻止后续短腿
    PARTIAL_BUYBACK = "partial_buyback"  # 买回短腿（A）部分成交：同样拉下屏障
    SKIPPED = "skipped"          # 瞬时错误 / 未确认：该腿已干净跳过（成交或取消契约已满足）
    FAILED = "failed"            # 硬失败但 reduce_only：不连累其余减仓腿，继续下一腿
    ABORTED = "aborted"          # 硬失败且开新仓：后续新仓可能建立在错误前提上，中止


def _filled_amount_of(fill: dict) -> float:
    """filled_amount 缺失 / None → fail-closed 记 0。

    不可默认成请求全量——否则 mandatory hedge 部分成交会被当成足额，
    Phase B 屏障失效（审计 D4 同族 fail-closed 原则）。
    """
    return float(fill.get("filled_amount") or 0.0)


# 降风险屏障（specs/tla/RebalanceOrdering.tla FIX 分支）：
#   执行顺序 A → [hook "B"] → B → [hook "C"] → C → D
#   A（买回短腿）/ B（mandatory hedge）/ 任一 hook 未足额确认 → 屏障拉下；
#   拉下后只继续 A/B（只降风险），C/D 腿与尚未运行的 hook 一律阻止。
BARRIER_PHASES = frozenset({"A", "B"})
DEPENDENT_PHASES = frozenset({"C", "D"})
_PHASE_PRIORITY = {"A": 0, "B": 1, "C": 2, "D": 3}

# 阶段钩子：在第一笔 >= 该阶段的订单之前运行（无此类订单则在期权腿之后运行），
# 返回 True = 足额确认。run_trade 用它把 Perp 减仓放在 B 之前、Perp 加仓放在
# C 之前（F3：先期权后 Perp 会留下裸空 Call / 无覆盖 Put）。
PhaseHook = Callable[[], bool]

def _barrier_kind(order: OrderPlan) -> str:
    return "mandatory hedge" if order.phase == "B" else "买回短腿"



class OptionsRebalancer(RebalancePlanner):
    """根据目标持仓调仓（规划域继承自 deribit.planner.RebalancePlanner，审计 #2）。"""

    def __init__(self, cfg: dict, *, rest: DeribitRest | None = None):
        dcfg = cfg["deribit"]
        exec_cfg = cfg["execution"]
        # rest 可注入（测试桩）：走真实 __init__ 构造而非 __new__ 绕过——
        # 后者迫使生产代码留 getattr 防御默认（审计 #2 前置）。
        self.rest = rest or DeribitRest(
            host=dcfg["host"],
            testnet=dcfg.get("testnet", False),
            api_key=dcfg.get("api_key", ""),
            api_secret=dcfg.get("api_secret", ""),
        )
        self.currency = dcfg.get("currency", "BTC")
        self.perp_symbol = get_perp_symbol(cfg)
        self.wheel_spread = section_default("wheel", "max_entry_spread_pct", cfg.get("wheel"))
        self.tail_spread = section_default("tail", "max_entry_spread_pct", cfg.get("tail"))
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
        """账户摘要。equity 必须是有限数值，否则抛 RuntimeError（审计 B-09）；其余字段缺失或
        非有限时为 None（不可用），由调用方显式处理——不得默认成 0 让保证金检查落空。"""
        result = self.rest.private_get(
            "private/get_account_summary",
            {"currency": self.currency, "extended": True},
        )
        if not isinstance(result, dict):
            raise RuntimeError(f"账户摘要回包无效: {type(result).__name__}")
        equity = finite_float(result.get("equity"))
        if equity is None:
            raise RuntimeError(f"账户摘要 equity 缺失或非有限: {result.get('equity')!r}")
        return {
            "equity": equity,
            **{
                key: finite_float(result.get(key))
                for key in ("balance", "available_funds", "maintenance_margin", "initial_margin")
            },
        }

    def assert_strategy_positions(self) -> None:
        """全币种查询，省略 kind 才能同时看到期权、期货与组合。存在策略外持仓即抛 RuntimeError。"""
        unexpected = self.strategy_position_problems()
        if unexpected:
            raise RuntimeError("存在策略外持仓，请使用专用子账户: " + ", ".join(unexpected))

    def strategy_position_problems(self) -> list[str]:
        """全账户策略外持仓（其他币种、非期权、非指定永续），按合约名排序。

        执行入口（assert_strategy_positions）与巡检共用同一份判定（审计 B-13）：执行因此拒绝
        运行时，巡检必须看到同一阻断原因。回包无效抛 RuntimeError，不得推断为空。
        """
        rows = self.rest.private_get("private/get_positions", {"currency": "any"})
        if not isinstance(rows, list):
            raise RuntimeError("无法核对全账户仓位")
        unexpected = []
        for row in rows:
            try:
                size = float(row["size"])
                sym = row["instrument_name"]
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("账户仓位响应无效") from exc
            if not math.isfinite(size) or not isinstance(sym, str):
                raise RuntimeError("账户仓位响应无效")
            if size == 0 or sym == self.perp_symbol:
                continue
            try:
                parsed = parse_option_symbol(sym)
            except ValueError:
                parsed = None
            if row.get("kind") != "option" or not parsed or parsed.underlying != self.currency:
                unexpected.append(sym)
        return sorted(unexpected)

    def get_positions(self) -> pd.Series:
        result = self.rest.private_get(
            "private/get_positions",
            {"currency": self.currency, "kind": "option"},
        )
        if not isinstance(result, list):
            raise RuntimeError(f"期权仓位响应无效: {type(result).__name__}")
        holdings = {}
        for pos in result:
            # 审计 B-13：缺 size / 非有限 size 不得推断为 0（空仓）
            sym = pos.get("instrument_name") if isinstance(pos, dict) else None
            size = finite_float(pos.get("size")) if isinstance(pos, dict) else None
            if not isinstance(sym, str) or not sym or size is None:
                raise RuntimeError(f"期权仓位响应条目无效: {pos!r}")
            if size != 0:
                holdings[sym] = size
        return pd.Series(holdings, dtype=float)

    def get_open_orders(self) -> list[dict]:
        result = self.rest.private_get(
            "private/get_open_orders_by_currency",
            {"currency": self.currency, "kind": "option"},
        )
        if not isinstance(result, list):
            raise RuntimeError("期权挂单响应无效")
        return result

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
        oid = normalize_order_id(order_id)
        if oid:
            try:
                trades = self.rest.private_get(
                    "private/get_user_trades_by_order",
                    {"order_id": oid},
                )
                fee = 0.0
                found = False
                for trade in trades or []:
                    raw = trade.get("fee")
                    if raw is None:
                        continue
                    found = True
                    fee += abs(float(raw))
                if found and math.isfinite(fee):
                    return fee, "actual"
            except (RuntimeError, TypeError, AttributeError, ValueError) as exc:
                logger.warning("get_user_trades_by_order(%s) 失败，手续费按费率表估算: %s", oid, exc)
        schedule = self._fee_schedule
        estimated = schedule.option_trade_fee_btc(
            float(price_btc or 0.0), abs(float(amount or 0.0)),
            datetime.now(UTC).date(),
        )
        return estimated, "estimated"

    def _with_fee(self, record: dict) -> dict:
        """给 confirmed_orders 条目补上 fee / fee_source（不覆盖已存在的 fee）。"""
        if record.get("fee") is not None:
            return record
        raw_px = record.get("average_price", 0.0)
        try:
            px_val = float(raw_px or 0.0)
        except (TypeError, ValueError, OverflowError):
            px_val = 0.0
        if not math.isfinite(px_val) or px_val < 0.0:
            px_val = 0.0
        fee, source = self._fill_fee_btc(
            normalize_order_id(record.get("order_id")),
            float(record.get("filled_amount", 0.0) or 0.0),
            px_val,
        )
        record["fee"] = fee
        record["fee_source"] = source
        return record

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
            "order_id": normalize_order_id(fill.get("order_id")),
            "order_state": str(fill.get("order_state", "filled")),
            "filled_amount": _filled_amount_of(fill),
            "average_price": fill_average_price(fill),
            "reduce_only": order.reduce_only,
            "reason": order.reason,
        }
        if order_state is not None:
            record["order_state"] = order_state
        record.update(markers)
        plan.confirmed_orders.append(self._with_fee(record))
        plan.confirmed_order_ids.append(record["order_id"])

    def _execute_single_order(self, order: OrderPlan) -> tuple[OrderOutcome, dict]:
        """下单 → 确认成交。只做这一腿，不触碰 plan（记录/计数归编排层）。

        返回 (FILLED, fill)，或降风险腿部分成交时 (PARTIAL_HEDGE | PARTIAL_BUYBACK,
        fill)——视为未确认（首版策略：阻止全部 dependent C/D 腿）；其余异常交给
        _handle_order_exception。
        """
        result = self.rest.private_get(f"private/{order.action}", self._order_params(order))
        filled = wait_for_order_fill(
            self.rest,
            result,
            timeout_seconds=self.fill_timeout_seconds,
            poll_interval_seconds=self.fill_poll_interval_seconds,
        )
        amount = _filled_amount_of(filled)
        if not math.isfinite(amount) or amount <= 0:
            raise OrderStateUnknown(f"{_barrier_kind(order) if order.phase in BARRIER_PHASES else order.phase} 成交量无效")
        if order.phase in BARRIER_PHASES and amount + 1e-9 < order.amount:
            if order.phase == "B":
                return OrderOutcome.PARTIAL_HEDGE, filled
            return OrderOutcome.PARTIAL_BUYBACK, filled
        return OrderOutcome.FILLED, filled

    def _handle_order_exception(
        self,
        plan: RebalanceResult,
        order: OrderPlan,
        exc: Exception,
        *,
        submitted_ms: int | None = None,
    ) -> OrderOutcome:
        """异常恢复路径，返回该腿结果。

        - OrderStateUnknown：订单可能仍挂着 / 成交量未知（查询或撤单失败）→ ABORTED，
          中止本轮并拉下屏障（F5/F6）。
        - TransientError：提交侧瞬时错误，订单可能已落地但未拿到 order_id。按 label
          对账取消可能落地的挂单，满足「成交或取消」；再按 label 清扫本腿成交并记录
          （可成交限价常在提交瞬间成交，响应丢失时它已不在挂单里，F5）。足额 →
          FILLED，否则跳过该腿。对账/清扫失败 → OrderStateUnknown 路径。
        - OrderNotConfirmed：限价单超时/轮询失败后已干净取消（契约已满足）：跳过该腿。
          取消前若已部分成交，真实成交已落地（持仓已变），必须记录进 confirmed_orders，
          否则权利金与 entry_mark 永久丢失（审计 D4）。
        - RuntimeError（其他硬失败）：减仓/平仓腿（reduce_only）失败不能连累其余减仓腿
          ——账户会停在更高风险状态；开新仓腿失败则中止（后续新仓可能建立在错误
          前提上，审计 P1-6）。
        """
        unknown = isinstance(exc, OrderStateUnknown) or not isinstance(exc, RuntimeError)
        if unknown or isinstance(exc, TransientError):
            since = (
                submitted_ms if submitted_ms is not None else int(time.time() * 1000)
            ) - LABEL_SWEEP_SKEW_MS
            # 响应结构异常时即使清扫足额也不能继续。撤单失败仍尝试补记已终结的成交。
            try:
                cancelled = reconcile_after_transient(
                    self.rest, instrument=order.instrument, label=order.label,
                )
            except Exception as failure:
                unknown = True
                cancelled = []
                plan.messages.append(f"挂单清理失败 {order.instrument}: {failure}")
            try:
                swept = fills_by_label(
                    self.rest, instrument=order.instrument, label=order.label, since_ms=since,
                )
                # 同量反转的 A/B 腿可能同名，不能借用已入账的订单。
                recorded = set(plan.confirmed_order_ids) - {""}
                swept = [fill for fill in swept if normalize_order_id(fill.get("order_id")) not in recorded]
                swept_amount = sum(_filled_amount_of(fill) for fill in swept)
                for fill in swept:
                    self._record_fill(plan, order=order, fill=fill, swept_after_transient=True)
            except Exception as failure:
                return self._abort_unknown(plan, order, failure)
            if unknown:
                return self._abort_unknown(plan, order, exc)
            note = f"已取消可能落地的挂单 {cancelled}" if cancelled else "未发现可取消的挂单"
            if swept and swept_amount + 1e-9 >= order.amount:
                plan.messages.append(
                    f"瞬时错误但订单已成交 {order.instrument}: {swept_amount:.6g}（按 label 清扫记录）: {exc}"
                )
                return OrderOutcome.FILLED
            if swept:
                note += f"；按 label 清扫到部分成交 {swept_amount:.6g}/{order.amount:.6g} 已记录"
            plan.messages.append(f"瞬时错误，跳过 {order.instrument}: {exc}（{note}）")
            if order.phase in BARRIER_PHASES:
                plan.messages.append(
                    f"{_barrier_kind(order)} 失败 {order.instrument}，阻止后续 C/D 腿"
                )
            return OrderOutcome.SKIPPED
        if isinstance(exc, OrderNotConfirmed):
            outcome = self._handle_not_confirmed(plan, order, exc)
            if order.phase in BARRIER_PHASES:
                plan.messages.append(
                    f"{_barrier_kind(order)} 未确认 {order.instrument}，阻止后续 C/D 腿"
                )
            return outcome
        plan.messages.append(f"下单失败 {order.instrument}: {exc}")
        return OrderOutcome.FAILED if order.reduce_only else OrderOutcome.ABORTED

    @staticmethod
    def _abort_unknown(plan: RebalanceResult, order: OrderPlan, exc: Exception) -> OrderOutcome:
        plan.messages.append(
            f"订单状态未知 {order.instrument}: {exc}；中止本轮（降风险屏障拉下），"
            "请核对该合约挂单与成交后再运行"
        )
        logger.error(plan.messages[-1])
        return OrderOutcome.ABORTED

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
        submitted_ms = int(time.time() * 1000)
        try:
            outcome, filled = self._execute_single_order(order)
            self._on_fill_outcome(plan, order=order, outcome=outcome, fill=filled)
            return outcome
        except Exception as exc:
            return self._handle_order_exception(plan, order, exc, submitted_ms=submitted_ms)

    def _execute_orders(
        self,
        plan: RebalanceResult,
        *,
        phase_hooks: Mapping[str, PhaseHook] | None = None,
    ) -> tuple[int, int]:
        """薄编排：遍历 plan.orders，维护降风险屏障，逐腿调 _run_single_leg，
        按 OrderOutcome 计数/拉屏障/中止。返回 (successes, failures)。

        屏障（specs/tla F1–F3）：A/B 任一腿未足额确认（部分成交/瞬时错误/未确认/
        硬失败）、规划期已有降风险腿不可执行、或 phase_hooks 失败 → 阻止后续
        C/D 腿与尚未运行的 hook。旧实现只由 B 拉屏障：A 买回失败时照卖新短腿
        （双倍短腿），照卖旧保护（短腿裸奔）。

        successes 只数期权腿（调用方以 successes == len(plan.orders) 判足额）；
        hook 失败 / 被阻止计入 failures。
        """
        successes = 0
        failures = 0
        barrier_ok = not plan.unexecutable_instruments
        pending_hooks = sorted(
            (phase_hooks or {}).items(), key=lambda item: _PHASE_PRIORITY[item[0]],
        )

        def run_hooks_until(priority: int) -> None:
            nonlocal barrier_ok, failures
            while pending_hooks and _PHASE_PRIORITY[pending_hooks[0][0]] <= priority:
                phase, hook = pending_hooks.pop(0)
                if not barrier_ok:
                    plan.messages.append(f"阻止 {phase} 前置步骤：降风险屏障已拉下")
                    failures += 1
                    continue
                try:
                    ok = bool(hook())
                except Exception as exc:  # hook 自行落账；此处只保证屏障语义
                    plan.messages.append(f"{phase} 前置步骤异常: {type(exc).__name__}: {exc}")
                    ok = False
                if not ok:
                    plan.messages.append(f"{phase} 前置步骤未确认，阻止后续 C/D 腿")
                    barrier_ok = False
                    failures += 1

        for order in plan.orders:
            run_hooks_until(_PHASE_PRIORITY.get(order.phase, 3))
            if order.phase in DEPENDENT_PHASES and not barrier_ok:
                plan.blocked_dependents.append(order.instrument)
                plan.messages.append(
                    f"阻止 {order.phase} 腿 {order.instrument}: 降风险腿未确认"
                )
                failures += 1
                continue

            outcome = self._run_single_leg(plan, order)
            if outcome is OrderOutcome.FILLED:
                successes += 1
            else:
                failures += 1
                if order.phase in BARRIER_PHASES or outcome is OrderOutcome.ABORTED:
                    barrier_ok = False
                if outcome is OrderOutcome.ABORTED:
                    break
        run_hooks_until(len(_PHASE_PRIORITY))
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
        """成交路径的消息 + 记录：足额成交常规记录；降风险腿部分成交单独标注。"""
        if outcome in (OrderOutcome.PARTIAL_HEDGE, OrderOutcome.PARTIAL_BUYBACK):
            amount = _filled_amount_of(fill)
            plan.messages.append(
                f"{_barrier_kind(order)} 部分成交 {order.instrument}: "
                f"{amount:.6g}/{order.amount:.6g}，阻止后续 C/D 腿"
            )
            marker = "partial_hedge" if outcome is OrderOutcome.PARTIAL_HEDGE else "partial_buyback"
            self._record_fill(plan, order=order, fill=fill, **{marker: True})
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
        plan: RebalanceResult | None = None,
        phase_hooks: Mapping[str, PhaseHook] | None = None,
    ) -> RebalanceResult:
        """执行调仓到目标仓位。

        plan：可选的已完成 plan_rebalance 结果（审计 #7）。提供时直接执行
        该 plan，跳过内部 re-plan——每遍规划都要重新拉 account+positions
        +逐合约 ticker/instrument，重复规划不仅双倍行情延迟，还会让
        「操作员审阅过的 plan」与「实际执行的 plan」来自两个不同时刻的
        盘口快照。None 时保持旧行为（内部自行规划）。

        phase_hooks：{"B": fn, "C": fn}，见 _execute_orders。仅在真正下单时运行；
        任一 hook 失败或被屏障阻止 → executed=False。dry_run / 存在挂单时不运行。
        """
        vd = valuation_date or datetime.now(UTC).date().isoformat()
        if plan is None:
            plan = self.plan_rebalance(target_positions)
        if self.dry_run:
            plan.messages.append("dry_run=true，未实际下单")
            return plan

        try:
            pending = self.get_open_orders()
            perp_pending = self.rest.private_get(
                "private/get_open_orders_by_instrument", {"instrument_name": self.perp_symbol},
            )
            if not isinstance(perp_pending, list):
                raise RuntimeError("永续挂单响应无效")
            pending = pending + perp_pending
        except RuntimeError as exc:
            plan.messages.append(f"调仓未开始：无法查询挂单（{exc}）")
            logger.error(plan.messages[-1])
            return plan
        if pending:
            ids = ", ".join(str(order.get("order_id", "?")) for order in pending)
            plan.messages.append(f"调仓未开始：账户存在未完成期权或永续挂单 {ids}")
            logger.error(plan.messages[-1])
            return plan

        if not plan.orders:
            _ok, hook_failures = self._execute_orders(plan, phase_hooks=phase_hooks)
            plan.confirmed_positions = self.get_positions().to_dict()
            matched, _ = positions_match(
                plan.confirmed_positions,
                plan.target_positions,
                valuation_date=vd,
                option_tolerance=float(self.rebalance_threshold),
            )
            plan.executed = matched and hook_failures == 0
            if not matched:
                plan.messages.append("无可执行订单，但实际仓位未达到目标")
            elif hook_failures:
                plan.messages.append(f"期权无需调仓，但 Perp 阶段未完成（{hook_failures} 项失败或被阻止）")
            else:
                plan.messages.append("无需调仓")
            return plan

        # blocked_dependents 去重由 _execute_orders 内部完成
        successes, failures = self._execute_orders(plan, phase_hooks=phase_hooks)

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
                option_tolerance=float(self.rebalance_threshold),
            )
            if residuals:
                plan.messages.append("注意：成交存在容差内残差 " + "; ".join(residuals))
        if failures:
            plan.messages.append(f"调仓未完成：成功 {successes}，失败 {failures}")
        return plan
