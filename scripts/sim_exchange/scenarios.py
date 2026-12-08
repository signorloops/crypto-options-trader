"""端到端场景：走真实的实盘执行代码（run_trade.executor._execute_live_target）。

- ordering / barrier：在模拟交易所或真实 testnet 上都能跑，核对下单顺序与降风险屏障；
- FAULT_SCENARIOS：只在模拟交易所上跑，注入交易所故障，核对 fills 账本与落盘仓位
  和交易所逐笔一致。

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
from models.instruments import PERP_COL
from run_trade.executor import _execute_live_target
from run_trade.session import _actual_positions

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
               phase_hooks_override: dict | None = None) -> tuple[int, object]:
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
    expect_perp: float | None = None      # 本轮结束后 Perp 应为


FAULT_SCENARIOS: tuple[FaultScenario, ...] = (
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
    for kind, offsets in sc.faults.items():
        ctx.exchange.inject(kind, *offsets)
    t0 = int(time.time() * 1000)
    rc, _ = run_target(ctx, tag=sc.name, option_target={n[k]: v for k, v in sc.target_opts.items()},
                       perp_target=sc.target_perp)
    problems = check_books(ctx, t0)
    if rc != sc.expect_rc:
        problems.append(f"返回码 {rc}，期望 {sc.expect_rc}")
    for key in sc.not_submitted:
        late = [o["order_id"] for o in ctx.exchange.orders().values()
                if o["instrument_name"] == n[key] and o["creation_timestamp"] >= t0]
        if late:
            problems.append(f"{key} 腿不应提交，却有订单 {late}")
    if sc.expect_perp is not None and ctx.actual().get(PERP_COL, 0.0) != sc.expect_perp:
        problems.append(f"Perp {ctx.actual().get(PERP_COL, 0.0)}，期望 {sc.expect_perp}")
    return {"name": sc.name, "rc": rc, "status": _live_status(), "problems": problems}


def run_all(ctx: Context) -> list[dict]:
    """模拟交易所：全部故障场景 + 顺序与屏障。每个场景从空账户开始。"""
    assert ctx.exchange is not None
    results = []
    for sc in FAULT_SCENARIOS:
        result = run_fault_scenario(ctx, sc)
        ctx.log(f"==> {'OK ' if not result['problems'] else 'BAD'} {sc.name} {result['problems'] or ''}")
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
