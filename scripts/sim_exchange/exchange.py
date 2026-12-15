"""模拟 Deribit 账户：private 接口本地撮合，状态持久化到 JSON（跨多次 CLI 调用延续）。

撮合规则：下单时按行情来源的盘口逐档吃单（限价不越过 price）；吃不完的限价单
挂着、之后不再撮合（由执行器超时撤单处理），市价单剩余部分撤销。期权权利金
计入 balance（BTC）；永续只记仓位（USD），不算盈亏。

故障注入（一次性，按「第 n 笔下单」计数，见 SimExchange.inject）：
  lost_response           正常撮合，但响应丢失（抛 TransientError）
  lost_response_unlanded  抛 TransientError，订单没有落地
  missing_id / malformed  正常撮合，但响应缺 order_id / order 字段类型异常
  partial_only            最多成交一半，剩余挂着（市价单则撤销）
  cancel_race             订单若挂着，撤单时先全部成交、再报 not_open_order
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from deribit.rest import ApiError, DeribitRest, TransientError

PERP = "BTC-PERPETUAL"
PERP_USD_PER_CONTRACT = 10.0
FAULT_KINDS = ("lost_response", "lost_response_unlanded", "partial_only", "cancel_race", "missing_id", "malformed")


def _now_ms() -> int:
    return int(time.time() * 1000)


class SimExchange:
    def __init__(self, state_path: Path, market, *, balance_btc: float = 10.0) -> None:
        self.state_path = Path(state_path)
        self.market = market
        self.initial_balance = balance_btc

    # ---------------- 状态 ----------------
    def load(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"balance": self.initial_balance, "positions": {}, "orders": {},
                "seq": 0, "submits": 0, "faults": {}}

    def save(self, st: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(st, indent=1), encoding="utf-8")

    def reset(self) -> None:
        self.state_path.unlink(missing_ok=True)

    def inject(self, kind: str, *offsets: int) -> None:
        """给接下来的第 offsets 笔下单（1 = 下一笔）挂一次性故障；可叠加多种。"""
        if kind not in FAULT_KINDS:
            raise ValueError(f"未知故障 {kind}，可选 {FAULT_KINDS}")
        st = self.load()
        st["faults"].setdefault(kind, []).extend(st["submits"] + k for k in offsets)
        self.save(st)

    def positions(self) -> dict[str, float]:
        return {k: v for k, v in self.load()["positions"].items() if abs(v) > 1e-12}

    def orders(self) -> dict[str, dict]:
        return self.load()["orders"]

    # ---------------- private 接口 ----------------
    def private_get(self, method: str, params: dict | None = None) -> Any:
        st = self.load()
        try:
            return self._dispatch(st, method.removeprefix("private/"), params or {})
        finally:
            self.save(st)

    def _mark(self, name: str) -> float:
        return float(self.market.public_get("public/ticker", {"instrument_name": name}).get("mark_price") or 0.0)

    def _spot(self) -> float:
        return float(self.market.public_get("public/get_index_price", {"index_name": "btc_usd"})["index_price"])

    def _mm(self, positions: dict[str, float]) -> float:
        """粗略维持保证金：空期权 0.1 BTC / 张，永续名义 1%。只为让保证金闸门有数可比。"""
        mm = 0.0
        for name, size in positions.items():
            if name == PERP:
                mm += abs(size) / max(self._spot(), 1.0) * 0.01
            elif size < 0:
                mm += abs(size) * 0.1
        return mm

    def _dispatch(self, st: dict, m: str, p: dict) -> Any:
        positions = st["positions"]
        if m == "get_account_summary":
            equity = st["balance"] + sum(
                size * self._mark(name) for name, size in positions.items() if name != PERP and size
            )
            mm = self._mm(positions)
            return {"currency": "BTC", "equity": equity, "balance": st["balance"],
                    "available_funds": equity - mm, "maintenance_margin": mm, "initial_margin": mm * 1.3}
        if m == "get_positions":
            return [{"instrument_name": n, "size": s, "kind": "future" if n == PERP else "option"}
                    for n, s in positions.items() if (n != PERP or p.get("currency") == "any") and abs(s) > 1e-12]
        if m == "get_position":
            return {"instrument_name": p["instrument_name"], "size": positions.get(p["instrument_name"], 0.0)}
        if m == "get_open_orders_by_currency":
            return [o for o in st["orders"].values() if o["order_state"] == "open" and o["instrument_name"] != PERP]
        if m == "get_open_orders_by_instrument":
            return [o for o in st["orders"].values()
                    if o["order_state"] == "open" and o["instrument_name"] == p["instrument_name"]]
        if m == "get_order_state":
            if p["order_id"] not in st["orders"]:
                raise ApiError("order_not_found")
            return dict(st["orders"][p["order_id"]])
        if m == "get_order_history_by_instrument":
            # Deribit 语义（testnet 已确认）：只含已结束订单；零成交默认不返回；新到旧
            rows = [o for o in st["orders"].values()
                    if o["instrument_name"] == p["instrument_name"] and o["order_state"] != "open"
                    and (o["filled_amount"] > 0 or p.get("include_unfilled"))]
            rows.sort(key=lambda o: (o["creation_timestamp"], int(o["order_id"].split("-")[1])), reverse=True)
            return [dict(o) for o in rows[: int(p.get("count", 20))]]
        if m == "get_user_trades_by_order":
            order = st["orders"].get(p["order_id"], {})
            return [{"order_id": p["order_id"], "fee": 0.0003 * order.get("filled_amount", 0.0)}]
        if m == "simulate_portfolio":
            simulated = {k: float(v) for k, v in (p.get("simulated_positions") or {}).items()}
            return {"maintenance_margin": self._mm(simulated)}
        if m in ("buy", "sell"):
            return self._submit(st, m, p)
        if m == "cancel":
            return self._cancel(st, p["order_id"])
        raise ApiError(f"sim exchange: 未实现 {m}")

    def _submit(self, st: dict, side: str, p: dict) -> dict:
        st["submits"] += 1
        n = st["submits"]
        faults = st["faults"]

        def hit(kind: str) -> bool:
            return n in faults.get(kind, [])

        if hit("lost_response_unlanded"):
            raise TransientError("sim: read timeout（订单未落地）")
        name = p["instrument_name"]
        is_perp = name == PERP
        amount = float(p["contracts"]) * PERP_USD_PER_CONTRACT if is_perp else float(p["amount"])
        position = st["positions"].get(name, 0.0)
        if p.get("reduce_only"):
            reducible = max(-position, 0.0) if side == "buy" else max(position, 0.0)
            amount = min(amount, reducible)
            if amount <= 0:
                raise ApiError("sim: reduce_only 没有可减的仓位")
        book = self.market.public_get("public/get_order_book", {"instrument_name": name, "depth": 10})
        levels = book.get("asks" if side == "buy" else "bids") or []
        limit = p.get("price")
        cap = amount / 2 if hit("partial_only") else amount
        filled = cost = 0.0
        for price, size in levels:
            if limit is not None and (price > limit if side == "buy" else price < limit):
                break
            take = min(float(size), cap - filled)
            if take <= 0:
                break
            filled += take
            cost += take * float(price)
        sign = 1.0 if side == "buy" else -1.0
        st["positions"][name] = round(position + sign * filled, 8)
        if not is_perp:
            st["balance"] -= sign * cost
        if filled >= amount - 1e-12:
            state = "filled"
        elif p.get("type") == "market":
            state = "cancelled"
        else:
            state = "open"
        st["seq"] += 1
        order = {
            "order_id": f"sim-{st['seq']}", "instrument_name": name, "direction": side,
            "label": p.get("label", ""), "amount": amount, "filled_amount": round(filled, 8),
            "average_price": cost / filled if filled else 0.0, "price": limit,
            "order_state": state, "order_type": p.get("type", "limit"),
            "reduce_only": bool(p.get("reduce_only")),
            "contracts": amount / PERP_USD_PER_CONTRACT if is_perp else amount,
            "creation_timestamp": _now_ms(), "last_update_timestamp": _now_ms(),
            "_cancel_race": hit("cancel_race"),
        }
        st["orders"][order["order_id"]] = order
        if hit("lost_response"):
            raise TransientError("sim: read timeout（订单已落地）")
        if hit("missing_id"):
            return {"order": {k: v for k, v in order.items() if k != "order_id"}}
        if hit("malformed"):
            return {"order": ["invalid"]}
        return {"order": dict(order), "trades": []}

    def _cancel(self, st: dict, order_id: str) -> dict:
        order = st["orders"].get(order_id)
        if order is None or order["order_state"] != "open":
            raise ApiError("sim: not_open_order (code=11044)")
        if order.get("_cancel_race"):
            # 撤单请求到达前，剩余部分按限价全部成交
            rest_amt = order["amount"] - order["filled_amount"]
            sign = 1.0 if order["direction"] == "buy" else -1.0
            name = order["instrument_name"]
            st["positions"][name] = round(st["positions"].get(name, 0.0) + sign * rest_amt, 8)
            price = order["price"] or order["average_price"]
            if name != PERP:
                st["balance"] -= sign * rest_amt * price
            order["average_price"] = (
                order["average_price"] * order["filled_amount"] + price * rest_amt
            ) / order["amount"]
            order.update(filled_amount=order["amount"], order_state="filled", last_update_timestamp=_now_ms())
            raise ApiError("sim: not_open_order (code=11044)")
        order.update(order_state="cancelled", last_update_timestamp=_now_ms())
        return dict(order)


def rest_class(exchange: SimExchange) -> type[DeribitRest]:
    """返回一个 DeribitRest 子类：public → 行情来源，private → 模拟账户。

    项目代码在内部 `DeribitRest(...)` 构造客户端，入口据此替换模块里的类名；
    构造参数（host / testnet / 凭据）一律忽略。
    """

    class SimRest(DeribitRest):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(testnet=True)

        def public_get(self, method: str, params: dict | None = None) -> Any:
            return exchange.market.public_get(method, params or {})

        def private_get(self, method: str, params: dict | None = None) -> Any:
            return exchange.private_get(method, params or {})

    return SimRest
