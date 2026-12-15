"""端到端场景：走真实的实盘执行代码（run_trade.executor._execute_live_target）。

- ordering / barrier：在模拟交易所或真实 testnet 上都能跑，核对下单顺序与降风险屏障；
- FAULT_SCENARIOS：只在模拟交易所上跑，注入交易所故障，核对 fills 账本与落盘仓位
  和交易所逐笔一致；
- partial_next_day_convergence：滚仓日 D 腿部分成交 → partial，次日按交易所仓位自动
  收敛（审查 P1-1），只在模拟交易所上跑。

本模块在导入时读取 config.paths（输出目录），调用方须先设好
CRYPTO_OPTIONS_OUTPUT_DIR（__main__ 负责）。
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from config.paths import LIVE_STATE_PATH
from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.live_state import LiveExecutionState
from execution.strategy_state import strategy_from_dict, strategy_to_dict
from models.instruments import PERP_COL
from models.option_math import parse_option_symbol
from models.symbols import OptionQuote
from run_trade.convergence import LazyMarket, converge_live_state, decision_ts_for
from run_trade.executor import _execute_live_target
from run_trade.session import _actual_positions
from strategy.wheel import ShortLeg, WheelState

from .exchange import SimExchange

AMOUNT = 0.1  # 期权最小下单量
MIN_PRICE, MAX_PRICE = 0.012, 0.06  # min_order_value 0.001 BTC / 0.1 张 → 价格须 ≥ 0.01
EXPECTED_ORDER = ["A", "PERP_REDUCE", "B", "PERP_INCREASE", "C", "D"]


@dataclass
class Context:
    cfg: dict
    rebalancer: OptionsRebalancer
    perp: PerpExecutor
    exchange: SimExchange | None = None  # None = 真实 testnet
    names: dict[str, str] = field(default_factory=dict)
    log: Callable[[str], None] = print

    @property
    def rest(self):
        return self.rebalancer.rest

    def actual(self) -> dict[str, float]:
        return _actual_positions(self.rebalancer, self.perp)


def make_context(cfg: dict, rest, *, exchange: SimExchange | None = None, log=print) -> Context:
    rebalancer = OptionsRebalancer(cfg, rest=rest)
    perp = PerpExecutor(rest, cfg["deribit"].get("perp_symbol", "BTC-PERPETUAL"), cfg)
    ctx = Context(cfg=cfg, rebalancer=rebalancer, perp=perp, exchange=exchange, log=log)
    ctx.names = pick_instruments(rest)
    return ctx


def pick_instruments(rest) -> dict[str, str]:
    """四个两边都有量、价格在区间内、两天后才到期的 BTC Put：S / H / L / N。"""
    summaries = rest.public_get("public/get_book_summary_by_currency", {"currency": "BTC", "kind": "option"})
    instruments = {
        i["instrument_name"]: i
        for i in rest.public_get("public/get_instruments", {"currency": "BTC", "kind": "option", "expired": False})
    }
    soon = int(time.time() * 1000) + 2 * 86_400_000
    picked: list[str] = []
    for s in sorted(summaries, key=lambda s: s.get("ask_price") or 0):
        name = s["instrument_name"]
        inst = instruments.get(name)
        if not inst or not name.endswith("-P") or int(inst["expiration_timestamp"]) < soon:
            continue
        if not ((s.get("bid_price") or 0) >= MIN_PRICE and (s.get("ask_price") or 0) <= MAX_PRICE):
            continue
        book = rest.public_get("public/get_order_book", {"instrument_name": name, "depth": 1})
        bids, asks = book.get("bids") or [], book.get("asks") or []
        if not bids or not asks or float(bids[0][1]) < 2 * AMOUNT or float(asks[0][1]) < 2 * AMOUNT:
            continue
        picked.append(name)
        if len(picked) == 4:
            return dict(zip(("S", "H", "L", "N"), picked, strict=True))
    raise RuntimeError(f"找不到 4 个合适的 Put（价格 {MIN_PRICE}–{MAX_PRICE}、两边量 ≥ {2 * AMOUNT}）")


def run_target(ctx: Context, *, tag: str, option_target: dict[str, float], perp_target: float,
               phase_hooks_override: dict | None = None,
               proposed_strategy: dict | None = None) -> tuple[int, object]:
    """以 option_target / perp_target 为目标走一轮实盘执行；phase_hooks_override 注入 hook 失败。"""
    actual = ctx.actual()
    spot = float(ctx.rest.public_get("public/get_index_price", {"index_name": "btc_usd"})["index_price"])
    perp_plan = ctx.perp.plan_contracts(spot, perp_target, current_contracts=actual.get(PERP_COL, 0.0))
    target = {k: v for k, v in option_target.items() if abs(v) > 1e-9}
    if abs(perp_target) >= 1:
        target[PERP_COL] = perp_target
    option_plan = ctx.rebalancer.plan_rebalance(option_target)
    ctx.log(f"[{tag}] 计划：" + "; ".join(
        f"{o.phase} {o.action} {o.amount} {o.instrument}" for o in option_plan.orders
    ) + (f" | Perp {[(s['action'], s['amount'], s['reduce_only']) for s in perp_plan['steps']]}" if perp_plan else ""))
    original = ctx.rebalancer.execute_rebalance
    if phase_hooks_override is not None:
        def patched(target_positions, **kwargs):
            kwargs["phase_hooks"] = {**(kwargs.get("phase_hooks") or {}), **phase_hooks_override}
            return original(target_positions, **kwargs)

        ctx.rebalancer.execute_rebalance = patched
    try:
        rc = _execute_live_target(
            ctx.cfg, rebalancer=ctx.rebalancer, perp=ctx.perp, option_target=option_target,
            perp_plan=perp_plan, target=target, actual=actual,
            decision_date=time.strftime("%Y-%m-%d", time.gmtime()),
            phase=f"sim-{tag}", regime="normal", option_plan=option_plan,
            proposed_strategy=proposed_strategy,
        )
    finally:
        ctx.rebalancer.execute_rebalance = original
    return rc, option_plan


def _labelled_history(ctx: Context, instrument: str, since_ms: int) -> list[dict]:
    prefix = str(ctx.cfg["execution"]["order_label_prefix"])[:24]
    rows = ctx.rest.private_get(
        "private/get_order_history_by_instrument",
        {"instrument_name": instrument, "count": 50, "include_unfilled": True},
    ) or []
    return [r for r in rows if str(r.get("label", "")).startswith(prefix) and int(r["creation_timestamp"]) >= since_ms]


def _submit_key(order: dict) -> tuple[int, int]:
    """提交先后：创建时间（毫秒）；同一毫秒内按模拟交易所的订单序号（sim-N）。

    离线行情下多笔订单可能落在同一毫秒；真实 testnet 每笔都等成交往返，不会撞毫秒。
    """
    oid = str(order.get("order_id", ""))
    seq = int(oid.removeprefix("sim-")) if oid.startswith("sim-") and oid[4:].isdigit() else 0
    return int(order["creation_timestamp"]), seq


def _live_status() -> str:
    return json.loads(LIVE_STATE_PATH.read_text(encoding="utf-8")).get("status", "")


# ---------------------------------------------------------------------------
# 顺序与屏障（模拟交易所 / 真实 testnet 通用）
# ---------------------------------------------------------------------------

def ordering_and_barrier(ctx: Context) -> list[dict]:
    """场景 1 顺序：A → Perp 平仓 → B → Perp 开仓 → C → D；场景 2 屏障：Perp 加仓 hook 失败 → C/D 零提交。

    要求账户起步为空；结束时尽量平掉本函数建的全部仓位。
    """
    n = ctx.names
    if ctx.actual():
        raise RuntimeError(f"账户已有仓位 {sorted(ctx.actual())}：顺序场景需要空账户起步")
    results: list[dict] = []
    rc, _ = run_target(ctx, tag="setup", option_target={n["S"]: -AMOUNT, n["L"]: AMOUNT}, perp_target=-20)
    if rc != 0:
        return [{"name": "setup", "problems": [f"起点仓位未建成（返回码 {rc}）"]}]

    t0 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag="ordering", option_target={
        n["S"]: 0.0, n["H"]: AMOUNT, n["L"]: 0.0, n["N"]: -AMOUNT,
    }, perp_target=10)
    events = []
    for key, phase in (("S", "A"), ("H", "B"), ("L", "C"), ("N", "D")):
        events += [(_submit_key(r), phase) for r in _labelled_history(ctx, n[key], t0)]
    events += [
        (_submit_key(r), "PERP_REDUCE" if r.get("reduce_only") else "PERP_INCREASE")
        for r in _labelled_history(ctx, ctx.perp.symbol, t0)
    ]
    sequence = [phase for _key, phase in sorted(events)]
    problems = [] if rc == 0 else [f"返回码 {rc}"]
    if sequence != EXPECTED_ORDER:
        problems.append(f"交易所顺序 {sequence}，期望 {EXPECTED_ORDER}")
    results.append({"name": "下单顺序", "sequence": sequence, "problems": problems})

    t1 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag="barrier", option_target={
        n["H"]: 0.0, n["S"]: -AMOUNT, n["N"]: -AMOUNT,
    }, perp_target=20, phase_hooks_override={"C": lambda: False})
    late = _labelled_history(ctx, n["H"], t1) + _labelled_history(ctx, n["S"], t1)
    problems = [] if rc == 1 else [f"返回码 {rc}，期望 1"]
    if late:
        problems.append(f"Perp 加仓失败后仍提交了 C/D 订单 {[r['order_id'] for r in late]}")
    if _live_status() != "partial":
        problems.append(f"状态 {_live_status()}，期望 partial")
    results.append({"name": "降风险屏障", "problems": problems})

    cleanup(ctx)
    left = ctx.actual()
    if left:
        results.append({"name": "清理", "problems": [f"清理后仍有仓位 {left}"]})
    return results


def _book_depth(ctx: Context, name: str, side: str, limit: float) -> float:
    """盘口 side（asks / bids）上价格不劣于 limit 的总量。"""
    book = ctx.rest.public_get("public/get_order_book", {"instrument_name": name, "depth": 20})
    better = (lambda p: p <= limit + 1e-12) if side == "asks" else (lambda p: p >= limit - 1e-12)
    return sum(float(size) for price, size in book.get(side) or [] if better(float(price)))


def check_books_by_history(ctx: Context, since_ms: int, instruments: list[str]) -> list[str]:
    """fills 账本 vs 交易所订单历史（模拟交易所 / 真实 testnet 通用）：since_ms 之后本 label
    前缀下每笔有成交的订单都在 fills 里、数量一致、无重复；落盘仓位 = 交易所。"""
    problems = []
    state = json.loads(LIVE_STATE_PATH.read_text(encoding="utf-8"))
    fills = {str(f["order_id"]): f for f in state.get("fills", [])}
    for name in instruments:
        for order in _labelled_history(ctx, name, since_ms):
            oid, filled = str(order["order_id"]), float(order.get("filled_amount") or 0)
            if filled <= 0:
                continue
            fill = fills.get(oid)
            if fill is None:
                problems.append(f"漏记 {oid}：{order['direction']} {filled:g} {name}")
            elif abs(float(fill["filled_amount"]) - filled) > 1e-9:
                problems.append(f"数量不符 {oid}：fills {fill['filled_amount']} / 交易所 {filled}")
    ids = [str(f["order_id"]) for f in state.get("fills", [])]
    if len(ids) != len(set(ids)):
        problems.append(f"fills 有重复 order_id：{ids}")
    actual, saved = ctx.actual(), state.get("actual_positions", {})
    for key in set(actual) | set(saved):
        if abs(actual.get(key, 0.0) - saved.get(key, 0.0)) > 1e-9:
            problems.append(f"落盘仓位 {key}={saved.get(key)}，交易所 {actual.get(key)}")
    return problems


PARTIAL_MAX_CONTRACTS = 50.0  # 真实 testnet 上愿意吃下的最大张数（权利金约 ≤ 3 BTC）


def partial_fill(ctx: Context) -> list[dict]:
    """真实盘口上的部分成交 → 超时撤单 → partial：买入量 = 限价内卖盘总量 + 0.5 张。

    限价由执行器自己算（plan_rebalance），只挑卖盘吃得下、买盘也足够平仓的合约。
    盘口若在等待期间被补满（全部成交），记为 note，不算失败——账本一致性照样核对。
    要求账户起步为空；结束时平掉建的仓位。
    """
    if ctx.actual():
        raise RuntimeError(f"账户已有仓位 {sorted(ctx.actual())}：部分成交场景需要空账户起步")
    choice = None
    for name in ctx.names.values():
        orders = ctx.rebalancer.plan_rebalance({name: AMOUNT}).orders
        if not orders or orders[0].limit_price is None:
            continue
        reachable = _book_depth(ctx, name, "asks", float(orders[0].limit_price))
        if not 0 < reachable <= PARTIAL_MAX_CONTRACTS:
            continue
        sell_limit = ctx.rebalancer.plan_rebalance({name: -AMOUNT}).orders
        if not sell_limit or _book_depth(ctx, name, "bids", float(sell_limit[0].limit_price or 0)) < reachable:
            continue  # 买盘接不住，平仓会留残仓
        choice = (name, reachable)
        break
    if choice is None:
        return [{"name": "部分成交", "problems": [], "note": "没有合适的合约（卖盘超出上限或买盘太薄），跳过"}]
    name, reachable = choice
    amount = round(reachable + 0.5, 1)
    t0 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag="partial", option_target={name: amount}, perp_target=0)
    got = ctx.actual().get(name, 0.0)
    problems = check_books_by_history(ctx, t0, [name])
    result = {"name": "部分成交", "instrument": name, "ordered": amount, "filled": got, "rc": rc,
              "status": _live_status()}
    if got < amount - 1e-9:
        if rc != 1 or result["status"] != "partial":
            problems.append(f"成交 {got}/{amount} 但返回码 {rc}、状态 {result['status']}，期望 1 / partial")
        if ctx.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"}):
            problems.append("超时后仍有挂单未撤")
    else:
        result["note"] = "等待期间盘口被补满，全部成交，未形成部分成交"
    result["problems"] = problems
    cleanup(ctx)
    if ctx.actual():
        problems.append(f"清理后仍有仓位 {ctx.actual()}")
    return [result]


def cleanup(ctx: Context) -> None:
    left = ctx.actual()
    if left:
        run_target(ctx, tag="cleanup", option_target={k: 0.0 for k in left if k != PERP_COL}, perp_target=0)


# ---------------------------------------------------------------------------
# 保留现有仓位的部分成交 + 超时撤单演练（适用于已有实盘仓位的 testnet 账户）
# ---------------------------------------------------------------------------

def _positions_equal(a: dict[str, float], b: dict[str, float], tol: float = 1e-9) -> bool:
    return all(abs(a.get(k, 0.0) - b.get(k, 0.0)) <= tol for k in set(a) | set(b))


def _cancel_non_baseline_open_orders(ctx: Context, baseline: dict[str, float]) -> list[str]:
    cancelled: list[str] = []
    opens = ctx.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"}) or []
    for order in opens:
        if order.get("instrument_name") in baseline:
            continue
        oid = order.get("order_id")
        if oid:
            ctx.rest.private_get("private/cancel", {"order_id": oid})
            cancelled.append(str(oid))
    return cancelled


def restore_to_baseline(ctx: Context, baseline: dict[str, float]) -> list[str]:
    """只平掉演练新增的非基线仓位并清扫非基线挂单，严格保留 baseline 仓位不动。"""
    problems: list[str] = []
    _cancel_non_baseline_open_orders(ctx, baseline)
    current = ctx.actual()
    if not _positions_equal(current, baseline):
        base_opts = {k: v for k, v in baseline.items() if k != PERP_COL}
        base_perp = float(baseline.get(PERP_COL, 0.0))
        old_offset = ctx.rebalancer.limit_offset_pct
        old_timeout = ctx.rebalancer.fill_timeout_seconds
        try:
            ctx.rebalancer.limit_offset_pct = max(float(old_offset), 0.05)
            ctx.rebalancer.fill_timeout_seconds = max(float(old_timeout), 15.0)
            # 对每个非基线合约显式给 0.0，基线合约保持原值（delta=0 不下单）
            target_opts = {**base_opts}
            for sym in current:
                if sym != PERP_COL and sym not in base_opts:
                    target_opts[sym] = 0.0
            run_target(ctx, tag="restore", option_target=target_opts, perp_target=base_perp)
        finally:
            ctx.rebalancer.limit_offset_pct = old_offset
            ctx.rebalancer.fill_timeout_seconds = old_timeout
    left = ctx.actual()
    if not _positions_equal(left, baseline):
        problems.append(f"恢复后仓位 {left} != 基线 {baseline}")
    remaining_opens = [
        o.get("order_id")
        for o in (ctx.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"}) or [])
        if o.get("instrument_name") not in baseline
    ]
    if remaining_opens:
        problems.append(f"恢复后仍有非基线挂单: {remaining_opens}")
    return problems


def pick_partial_fill_candidates(
    rest,
    *,
    exclude: set[str] | None = None,
    max_ask_depth: float = 15.0,
    min_price: float = 0.0015,
    max_price: float = 0.03,
) -> tuple[list[dict], list[dict]]:
    """挑选适合演练「精确吃掉 ask0 并在 ask0<ask1 阶梯挂单超时」的廉价期权。

    返回 (primary_candidates, dependent_short_candidates)：
    - primary：ask0 深度小（0.2..max_ask_depth）、存在阶梯价差（无 ask1 或 ask1 > ask0）、
      买盘深度足以在最坏全成时一键平仓；优先按「有档位断层 → ask0 最小 → 买盘最深」排序。
    - dependent_short：用于验证 Phase B 屏障（非基线、价差可控的廉价合约）。
    """
    excluded = set(exclude or ())
    summaries = rest.public_get("public/get_book_summary_by_currency", {"currency": "BTC", "kind": "option"}) or []
    instruments = {
        i["instrument_name"]: i
        for i in (rest.public_get("public/get_instruments", {"currency": "BTC", "kind": "option", "expired": False}) or [])
    }
    soon = int(time.time() * 1000) + 2 * 86_400_000
    pre: list[tuple[float, float, float, str]] = []
    for s in summaries:
        name = str(s.get("instrument_name", ""))
        if not name or name in excluded:
            continue
        inst = instruments.get(name)
        if not inst or int(inst.get("expiration_timestamp", 0)) < soon:
            continue
        bid = float(s.get("bid_price") or 0.0)
        ask = float(s.get("ask_price") or 0.0)
        mark = float(s.get("mark_price") or 0.0)
        if min_price <= ask <= max_price and bid >= 0.001:
            pre.append((ask, bid, mark, name))
    pre.sort()

    primaries: list[dict] = []
    dependents: list[dict] = []
    for _ask, _bid, mark, name in pre[:35]:
        book = rest.public_get("public/get_order_book", {"instrument_name": name, "depth": 5}) or {}
        asks = book.get("asks") or []
        bids = book.get("bids") or []
        if not asks or not bids:
            continue
        ask0_p, ask0_q = float(asks[0][0]), float(asks[0][1])
        ask1_p = float(asks[1][0]) if len(asks) > 1 else None
        bid0_p, bid0_q = float(bids[0][0]), float(bids[0][1])
        total_bid = sum(float(q) for _, q in bids)
        has_gap = ask1_p is None or ask1_p > ask0_p + 1e-12
        gap_ratio = 1.0 if ask1_p is None else (ask1_p - ask0_p) / max(ask0_p, 1e-9)
        entry = {
            "instrument": name,
            "ask0_price": ask0_p,
            "ask0_size": ask0_q,
            "ask1_price": ask1_p,
            "bid0_price": bid0_p,
            "bid0_size": bid0_q,
            "total_bid": total_bid,
            "mark_price": mark or (ask0_p + bid0_p) / 2.0,
            "has_gap": has_gap,
            "gap_ratio": gap_ratio,
        }
        if bid0_q >= 0.5 and ask0_q >= 0.5:
            dependents.append(entry)
        if has_gap and 0.2 <= ask0_q <= max_ask_depth and total_bid >= ask0_q + 0.5:
            primaries.append(entry)

    # 排序：优先 ask0 小（最易一次性吃空、名义极低）且买盘深（平仓零压力），其次档位断层大
    primaries.sort(key=lambda x: (0 if x["total_bid"] >= x["ask0_size"] + 5.0 else 1, x["ask0_size"], -x["gap_ratio"], -x["bid0_size"]))
    return primaries, dependents


def partial_fill_drill(
    ctx: Context,
    *,
    timeout_seconds: float = 3.0,
    max_attempts: int = 2,
    max_excess: float = 10.0,
) -> list[dict]:
    """保留基线仓位的两阶段演练：
    1) 零成交超时撤单（远离市价限价单 limit_offset_pct=-0.40）；
    2) 阶梯盘口部分成交 → 超时撤单 → Phase B 屏障阻断 D 腿（limit_offset_pct=0.0 精确挂 ask0）。
    每阶段结束后自动恢复到演练前基线仓位。
    """
    baseline = ctx.actual()
    base_opts = {k: v for k, v in baseline.items() if k != PERP_COL}
    base_perp = float(baseline.get(PERP_COL, 0.0))
    primaries, dependents = pick_partial_fill_candidates(ctx.rest, exclude=set(baseline))
    if not primaries:
        return [{"name": "部分成交演练", "problems": ["未找到符合阶梯盘口条件的非基线期权合约"]}]

    results: list[dict] = []
    min_order_val = float(ctx.cfg.get("execution", {}).get("min_order_value", 0.001))
    old_offset = ctx.rebalancer.limit_offset_pct
    old_timeout = ctx.rebalancer.fill_timeout_seconds

    # --- 阶段 1：远离市价限价单 → 零成交超时撤单 ---
    c0 = primaries[0]
    sym0 = c0["instrument"]
    # 保证按 mid 计算名义价值 >= min_order_value（不会被规划期跳过）
    amt0 = max(1.0, round((min_order_val * 1.5) / max(c0["mark_price"], 1e-4), 1))
    try:
        ctx.rebalancer.limit_offset_pct = -0.40
        ctx.rebalancer.fill_timeout_seconds = float(timeout_seconds)
        t0 = int(time.time() * 1000)
        rc0, plan0 = run_target(
            ctx,
            tag="timeout-zero-fill",
            option_target={**base_opts, sym0: amt0},
            perp_target=base_perp,
        )
        got0 = ctx.actual().get(sym0, 0.0)
        probs0 = check_books_by_history(ctx, t0, [sym0])
        status0 = _live_status()
        opens0 = [
            o.get("order_id")
            for o in (ctx.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"}) or [])
            if o.get("instrument_name") not in baseline
        ]
        if got0 > 1e-9:
            probs0.append(f"远离市价单意外成交 {got0}/{amt0}")
        if rc0 != 1 or status0 != "partial":
            probs0.append(f"零成交超时返回码 {rc0} / 状态 {status0}，期望 1 / partial")
        if opens0:
            probs0.append(f"超时后仍有非基线挂单: {opens0}")
        limit_px0 = plan0.orders[0].limit_price if plan0.orders else None
        results.append({
            "name": "零成交超时撤单",
            "instrument": sym0,
            "limit_price": limit_px0,
            "ask0_price": c0["ask0_price"],
            "ordered": amt0,
            "filled": got0,
            "rc": rc0,
            "status": status0,
            "messages": list(getattr(plan0, "messages", [])),
            "problems": probs0,
        })
    finally:
        ctx.rebalancer.limit_offset_pct = old_offset
        ctx.rebalancer.fill_timeout_seconds = old_timeout
        restore_probs = restore_to_baseline(ctx, baseline)
        if restore_probs and results:
            results[-1]["problems"].extend(restore_probs)

    # --- 阶段 2：精确挂 ask0 阶梯盘口部分成交 → 超时撤单 → Phase B 屏障阻断 D 腿 ---
    attempt_records: list[dict] = []
    triggered_partial = False
    for attempt_idx, cand in enumerate(primaries[: max(max_attempts, 1)], start=1):
        sym = cand["instrument"]
        dep_list = [d for d in dependents if d["instrument"] != sym]
        dep = dep_list[0] if dep_list else None
        dep_sym = dep["instrument"] if dep else None
        dep_amt = max(0.5, round((min_order_val * 1.5) / max(dep["mark_price"], 1e-4), 1)) if dep else 0.0

        # 下单前实时重读盘口，取最新 ask0 深度与价差
        live_book = ctx.rest.public_get("public/get_order_book", {"instrument_name": sym, "depth": 5}) or {}
        asks = live_book.get("asks") or []
        bids = live_book.get("bids") or []
        if not asks or not bids:
            continue
        ask0_p, ask0_q = float(asks[0][0]), float(asks[0][1])
        ask1_p = float(asks[1][0]) if len(asks) > 1 else None
        total_bid = sum(float(q) for _, q in bids)
        excess = min(float(max_excess), max(0.5, round(total_bid - ask0_q, 1)))
        ordered = round(ask0_q + excess, 1)
        if ordered * ask0_p < min_order_val:
            ordered = round(max(ordered, (min_order_val * 1.5) / max(ask0_p, 1e-4)), 1)

        try:
            ctx.rebalancer.limit_offset_pct = 0.0
            ctx.rebalancer.fill_timeout_seconds = float(timeout_seconds)
            t1 = int(time.time() * 1000)
            target_opts = {**base_opts, sym: ordered}
            if dep_sym:
                target_opts[dep_sym] = -dep_amt
            rc1, plan1 = run_target(
                ctx,
                tag=f"partial-attempt-{attempt_idx}",
                option_target=target_opts,
                perp_target=base_perp,
            )
            actual_after = ctx.actual()
            got = actual_after.get(sym, 0.0)
            dep_got = actual_after.get(dep_sym, 0.0) if dep_sym else 0.0
            checked_syms = [sym] + ([dep_sym] if dep_sym else [])
            probs1 = check_books_by_history(ctx, t1, checked_syms)
            status1 = _live_status()
            opens1 = [
                o.get("order_id")
                for o in (ctx.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"}) or [])
                if o.get("instrument_name") not in baseline
            ]
            if opens1:
                probs1.append(f"超时后仍有非基线挂单: {opens1}")

            dep_submitted = _labelled_history(ctx, dep_sym, t1) if dep_sym else []
            blocked = list(getattr(plan1, "blocked_dependents", []))
            confirmed_orders = list(getattr(plan1, "confirmed_orders", []))
            partial_flagged = any(bool(o.get("partial_cancelled")) for o in confirmed_orders)
            limit_px1 = plan1.orders[0].limit_price if plan1.orders else None

            rec = {
                "name": f"部分成交超时撤单(attempt {attempt_idx})",
                "instrument": sym,
                "dependent_short": dep_sym,
                "ask0_price": ask0_p,
                "ask0_size_before": ask0_q,
                "ask1_price": ask1_p,
                "limit_price": limit_px1,
                "ordered": ordered,
                "filled": got,
                "dependent_filled": dep_got,
                "dependent_blocked": (dep_sym in blocked and not dep_submitted) if dep_sym else True,
                "partial_cancelled_flag": partial_flagged,
                "confirmed_orders": confirmed_orders,
                "rc": rc1,
                "status": status1,
                "messages": list(getattr(plan1, "messages", [])),
                "problems": probs1,
            }
            if 1e-9 < got < ordered - 1e-9:
                triggered_partial = True
                if rc1 != 1 or status1 != "partial":
                    probs1.append(f"部分成交 {got}/{ordered} 但返回码 {rc1} / 状态 {status1}，期望 1 / partial")
                if not partial_flagged:
                    probs1.append("confirmed_orders 缺少 partial_cancelled=True 标记")
                if dep_sym and (dep_submitted or dep_sym not in blocked):
                    probs1.append(f"Phase B 部分成交后未阻断 D 腿 {dep_sym}: submitted={len(dep_submitted)}, blocked={blocked}")
                rec["outcome"] = "partial_fill_verified"
            elif got <= 1e-9:
                rec["outcome"] = "zero_fill_timeout"
                rec["note"] = "下单瞬间 ask0 已被吃走，形成零成交超时撤单"
            else:
                rec["outcome"] = "full_fill_by_mm"
                rec["note"] = f"等待 {timeout_seconds}s 期间盘口被补满全成（{got}/{ordered}），账本已核对"
            attempt_records.append(rec)
        finally:
            ctx.rebalancer.limit_offset_pct = old_offset
            ctx.rebalancer.fill_timeout_seconds = old_timeout
            restore_probs = restore_to_baseline(ctx, baseline)
            if restore_probs and attempt_records:
                attempt_records[-1]["problems"].extend(restore_probs)

        if triggered_partial:
            break

    results.extend(attempt_records)
    return results


# ---------------------------------------------------------------------------
# 故障注入（只在模拟交易所上）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FaultScenario:
    name: str
    setup_opts: dict[str, float]          # 键为 S / H / L / N
    setup_perp: float
    faults: dict[str, tuple[int, ...]]    # 故障 → 相对下一笔下单的序号
    target_opts: dict[str, float]
    target_perp: float
    expect_rc: int
    not_submitted: tuple[str, ...] = ()   # 本轮不得提交订单的腿
    pending_perp: bool = False
    expect_perp: float | None = None      # 本轮结束后 Perp 应为


FAULT_SCENARIOS: tuple[FaultScenario, ...] = (
    FaultScenario("永续残单 → 无 Perp 计划也阻止 A（P3-2）",
                  {"S": -AMOUNT}, 0, {}, {}, 0, expect_rc=1, not_submitted=("S",), pending_perp=True),
    FaultScenario("A 成交响应缺 id → 清扫记账并中止（P3-3）",
                  {"S": -AMOUNT}, 0, {"missing_id": (1,)}, {"H": AMOUNT}, 0, expect_rc=1, not_submitted=("H",)),
    FaultScenario("B 异常响应 → 撤单清扫部分成交并中止（P3-3）",
                  {}, 0, {"malformed": (1,), "partial_only": (1,)}, {"H": 2 * AMOUNT, "N": -AMOUNT}, 0,
                  expect_rc=1, not_submitted=("N",)),
    FaultScenario("Perp 响应缺 id → 清扫记账，阻止 D（P3-3）",
                  {}, 0, {"missing_id": (1,)}, {"N": -AMOUNT}, -20, expect_rc=1, not_submitted=("N",), expect_perp=-20),
    FaultScenario("D 响应丢失但已成交 → 按 label 清扫记 FILLED（F5）",
                  {}, 0, {"lost_response": (1,)}, {"N": -AMOUNT}, 0, expect_rc=0),
    FaultScenario("A 未落地 → 屏障拉下、D 不提交（F1）",
                  {"S": -AMOUNT}, 0, {"lost_response_unlanded": (1,)}, {"S": 0.0, "N": -AMOUNT}, 0,
                  expect_rc=1, not_submitted=("N",)),
    FaultScenario("同量反转同 label：B 不得借 A 的成交（377eb0c）",
                  {"S": -AMOUNT}, 0, {"lost_response_unlanded": (2,)}, {"S": AMOUNT, "N": -AMOUNT}, 0,
                  expect_rc=1, not_submitted=("N",)),
    FaultScenario("B 部分成交 → 记录部分量、C/D 不提交（D4 / F1）",
                  {"L": AMOUNT}, 0, {"partial_only": (1,)}, {"H": 2 * AMOUNT, "L": 0.0, "N": -AMOUNT}, 0,
                  expect_rc=1, not_submitted=("L", "N")),
    FaultScenario("D 部分成交后撤单竞态 → 全量记 FILLED",
                  {}, 0, {"partial_only": (1,), "cancel_race": (1,)}, {"N": -AMOUNT}, 0, expect_rc=0),
    FaultScenario("Perp 响应丢失但已成交 → 清扫记成交、继续（d6c56da）",
                  {}, 0, {"lost_response": (1,)}, {}, -20, expect_rc=0),
    FaultScenario("Perp 反转开仓未落地 → 同轮补偿并记账（e7b2af8 / b676d08）",
                  {}, -20, {"lost_response_unlanded": (2,)}, {}, 10, expect_rc=1, expect_perp=10.0),
    FaultScenario("Perp 市价单部分成交 → 部分量随异常落 partial（d6c56da）",
                  {}, 0, {"partial_only": (1,)}, {}, -20, expect_rc=1),
)


def check_books(ctx: Context, since_ms: int) -> list[str]:
    """fills 账本 vs 交易所：since_ms 之后每笔有成交的订单都在 fills 里、数量一致；落盘仓位 = 交易所。"""
    assert ctx.exchange is not None
    problems = []
    state = json.loads(LIVE_STATE_PATH.read_text(encoding="utf-8"))
    fills = {f["order_id"]: f for f in state.get("fills", [])}
    for oid, order in ctx.exchange.orders().items():
        if order["creation_timestamp"] < since_ms or order["filled_amount"] <= 0:
            continue
        fill = fills.get(oid)
        if fill is None:
            problems.append(f"漏记 {oid}：{order['direction']} {order['filled_amount']:g} {order['instrument_name']}")
        elif abs(float(fill["filled_amount"]) - order["filled_amount"]) > 1e-9:
            problems.append(f"数量不符 {oid}：fills {fill['filled_amount']} / 交易所 {order['filled_amount']}")
    ids = [f["order_id"] for f in state.get("fills", [])]
    if len(ids) != len(set(ids)):
        problems.append(f"fills 有重复 order_id：{ids}")
    actual, saved = ctx.actual(), state.get("actual_positions", {})
    for key in set(actual) | set(saved):
        if abs(actual.get(key, 0.0) - saved.get(key, 0.0)) > 1e-9:
            problems.append(f"落盘仓位 {key}={saved.get(key)}，交易所 {actual.get(key)}")
    return problems


def run_fault_scenario(ctx: Context, sc: FaultScenario) -> dict:
    assert ctx.exchange is not None, "故障注入只能在模拟交易所上跑"
    ctx.exchange.reset()
    shutil.rmtree(LIVE_STATE_PATH.parent, ignore_errors=True)
    n = ctx.names
    if sc.setup_opts or sc.setup_perp:
        rc, _ = run_target(ctx, tag="setup", option_target={n[k]: v for k, v in sc.setup_opts.items()},
                           perp_target=sc.setup_perp)
        if rc != 0:
            return {"name": sc.name, "problems": [f"起点仓位未建成（返回码 {rc}）"]}
    if sc.pending_perp:
        ctx.exchange.private_get("private/buy", {
            "instrument_name": ctx.perp.symbol, "contracts": 1, "type": "limit", "price": 1, "label": "old",
        })
    prior = set(ctx.exchange.orders())
    for kind, offsets in sc.faults.items():
        ctx.exchange.inject(kind, *offsets)
    t0 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag=sc.name, option_target={n[k]: v for k, v in sc.target_opts.items()},
                       perp_target=sc.target_perp)
    problems = check_books(ctx, t0)
    if rc != sc.expect_rc:
        problems.append(f"返回码 {rc}，期望 {sc.expect_rc}")
    if _live_status() != ("partial" if sc.expect_rc else "confirmed"):
        problems.append("落盘状态与预期不符")
    submitted = [o for oid, o in ctx.exchange.orders().items() if oid not in prior]
    if {"missing_id", "malformed"}.intersection(sc.faults) and not any(o["filled_amount"] > 0 for o in submitted):
        problems.append("未触发预期的异常响应成交")
    if any(o["order_state"] == "open" for o in submitted):
        problems.append("本轮仍有挂单")
    for key in sc.not_submitted:
        late = [o["order_id"] for o in submitted if o["instrument_name"] == n[key]]
        if late:
            problems.append(f"{key} 腿不应提交，却有订单 {late}")
    if sc.expect_perp is not None and ctx.actual().get(PERP_COL, 0.0) != sc.expect_perp:
        problems.append(f"Perp {ctx.actual().get(PERP_COL, 0.0)}，期望 {sc.expect_perp}")
    return {"name": sc.name, "rc": rc, "status": _live_status(), "problems": problems}


def _sim_leg(name: str, contracts: float, *, policy: str, take_profit: float | None) -> ShortLeg:
    parsed = parse_option_symbol(name)
    assert parsed is not None, name
    quote = OptionQuote(name, "BTC", parsed.expiry_str, parsed.strike, parsed.option_type, mark_price=0.02)
    return ShortLeg(quote, 0.02, "weekly", parsed.option_type, contracts,
                    exit_policy_id=policy, take_profit_pct=take_profit)


def partial_next_day_convergence(ctx: Context) -> dict:
    """审查 P1-1：滚仓日 A 腿买回 S 成交、D 腿卖 N 只成交一半 → partial；次日自动收敛。

    核对：partial 落盘带 pending_strategy；次日收敛出的 strategy 就是交易所仓位（S 不在、
    N 为实际成交量），N 保留 pending 里的 exit policy / 止盈，entry_mark = 成交均价；
    fills 账本与交易所逐笔一致。（决策本身需要行情 cache，由 tests/test_partial_convergence.py 覆盖。）
    """
    assert ctx.exchange is not None, "收敛场景只在模拟交易所上跑"
    name = "partial 次日自动收敛（P1-1）"
    ctx.exchange.reset()
    shutil.rmtree(LIVE_STATE_PATH.parent, ignore_errors=True)
    n = ctx.names
    rc, _ = run_target(ctx, tag="setup", option_target={n["S"]: -AMOUNT}, perp_target=0)
    if rc != 0:
        return {"name": name, "problems": [f"起点仓位未建成（返回码 {rc}）"]}
    state = LiveExecutionState.load()
    state.strategy = strategy_to_dict(
        WheelState(shorts=[_sim_leg(n["S"], AMOUNT, policy="default", take_profit=None)]), {},
    )
    state.save()  # 起点：committed strategy = 交易所仓位（S）

    pending = strategy_to_dict(
        WheelState(shorts=[_sim_leg(n["N"], 2 * AMOUNT, policy="sim_rolled", take_profit=0.5)]), {},
    )
    ctx.exchange.inject("partial_only", 2)  # 第 1 笔 = A 买回 S，第 2 笔 = D 卖 N
    t0 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag=name, option_target={n["S"]: 0.0, n["N"]: -2 * AMOUNT}, perp_target=0,
                       proposed_strategy=pending)
    problems = check_books(ctx, t0)
    state = LiveExecutionState.load()
    if rc != 1 or state.status != "partial":
        problems.append(f"返回码 {rc} / 状态 {state.status}，期望 1 / partial")
    if state.pending_strategy != pending:
        problems.append("partial 未保存本轮 pending_strategy")

    actual = ctx.actual()
    tomorrow = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86_400))
    try:
        blob, audit = converge_live_state(
            ctx.cfg, state, actual=actual, decision_date=tomorrow,
            decision_ts=decision_ts_for(ctx.cfg, tomorrow),
            market=LazyMarket(ctx.cfg, tomorrow, cache_loader=lambda: None),
        )
    except RuntimeError as exc:
        problems.append(f"次日收敛失败: {exc}")
        return {"name": name, "rc": rc, "status": state.status, "problems": problems}
    legs = {leg.quote.raw_symbol: leg for leg in strategy_from_dict(blob)[0].shorts}
    sold = -float(actual.get(n["N"], 0.0))
    fills = [f for f in state.fills if f["instrument"] == n["N"] and f["action"] == "sell"]
    vwap = (sum(float(f["filled_amount"]) * float(f["average_price"]) for f in fills)
            / sum(float(f["filled_amount"]) for f in fills)) if fills else None
    if n["S"] in legs or n["S"] in actual:
        problems.append(f"已买回的 S 仍在：账本 {sorted(legs)} / 交易所 {sorted(actual)}")
    leg = legs.get(n["N"])
    if leg is None or not 0 < sold < 2 * AMOUNT:
        problems.append(f"期望 N 部分成交并进入收敛账本：交易所 {actual}，账本 {sorted(legs)}")
    else:
        if abs(leg.contracts - sold) > 1e-9:
            problems.append(f"N 张数 {leg.contracts}，交易所 {sold}")
        if (leg.exit_policy_id, leg.take_profit_pct) != ("sim_rolled", 0.5):
            problems.append(f"N 的 exit policy 丢失：{leg.exit_policy_id} / {leg.take_profit_pct}")
        if vwap is None or abs(leg.entry_mark - vwap) > 1e-12:
            problems.append(f"N 的 entry_mark {leg.entry_mark} ≠ 成交均价 {vwap}")
    if audit["base"] != "pending":
        problems.append(f"收敛底账 {audit['base']}，期望 pending")
    return {"name": name, "rc": rc, "status": state.status, "problems": problems}


def run_all(ctx: Context) -> list[dict]:
    """模拟交易所：全部故障场景 + partial 次日收敛 + 顺序与屏障。每个场景从空账户开始。"""
    assert ctx.exchange is not None
    results = []
    for sc in FAULT_SCENARIOS:
        result = run_fault_scenario(ctx, sc)
        ctx.log(f"==> {'OK ' if not result['problems'] else 'BAD'} {sc.name} {result['problems'] or ''}")
        results.append(result)
    result = partial_next_day_convergence(ctx)
    ctx.log(f"==> {'OK ' if not result['problems'] else 'BAD'} {result['name']} {result['problems'] or ''}")
    results.append(result)
    ctx.exchange.reset()
    shutil.rmtree(LIVE_STATE_PATH.parent, ignore_errors=True)
    for result in ordering_and_barrier(ctx):
        ctx.log(f"==> {'OK ' if not result['problems'] else 'BAD'} {result['name']} {result['problems'] or ''}")
        results.append(result)
    ctx.exchange.reset()
    shutil.rmtree(LIVE_STATE_PATH.parent, ignore_errors=True)
    for result in partial_fill(ctx):
        ctx.log(f"==> {'OK ' if not result['problems'] else 'BAD'} {result['name']} {result['problems'] or ''}")
        results.append(result)
    return results
