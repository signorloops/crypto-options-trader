"""执行器：部分成交、tick 跨档与 MM 门。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_audit_r14…（D2/D3/D4/D5）
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from conftest import FakeDeribitRest, make_rebalancer
from conftest import on_grid as _on_grid
from conftest import put_quote as _put_quote

from deribit.rest import DeribitRest, TransientError
from execution.strategy_state import (
    reconcile_strategy_to_actual,
    strategy_from_dict,
    strategy_to_dict,
)
from strategy.wheel import ShortLeg, WheelPhase, WheelState


class TickTierCrossGridTest(unittest.TestCase):
    def test_buy_limit_reselects_tick_tier_on_cross(self) -> None:
        """D2（cluster 2）：buy 限价跨 tick 分档时，须用最终价（而非 mid）重选档取整，
        否则生成非 grid 限价被 Deribit 10043(price_wrong_tick) 拒单 → break 中止整轮。
        真实 BTC inverse option 分档：base 0.0001，>=0.005 用 0.0005。

        本用例是全库唯一证明 tick_size_steps 从 public/get_instrument 载荷经
        _instrument_rules 流入 plan_rebalance 定价的端到端接线用例（缩无可缩）。"""

        class FakeRest:
            def private_get(self, method, params):
                if method == "private/get_account_summary":
                    return {"equity": 1.0}
                if method == "private/get_positions":
                    return []
                raise RuntimeError(method)

            def public_get(self, method, params):
                if method == "public/get_instrument":
                    return {
                        "min_trade_amount": 0.1,
                        "tick_size": 0.0001,
                        "tick_size_steps": [{"above_price": 0.005, "tick_size": 0.0005}],
                    }
                # mid 0.004925 < 0.005 → 旧实现选细 tick 0.0001；buy ask 0.00495*(1.02)=0.005049 跨入粗档
                return {"best_bid_price": 0.00490, "best_ask_price": 0.00495, "mark_price": 0.00490}

        rebalancer = make_rebalancer(FakeRest(), dry_run=True, rebalance_threshold=0.0,
                                     order_label_prefix="test")

        plan = rebalancer.plan_rebalance({"BTC-260918-120000-C": 1.0})  # buy 1

        self.assertEqual(len(plan.orders), 1)
        self.assertEqual(plan.orders[0].action, "buy")
        limit = plan.orders[0].limit_price
        # 限价 >=0.005 落粗档(0.0005)，必须是 0.0005 的整数倍（旧实现给 0.0051，非 grid）
        self.assertGreaterEqual(limit, 0.005)
        self.assertTrue(
            _on_grid(limit, 0.0005),
            f"buy 限价 {limit} 跨入粗档却非 0.0005 grid 整数倍 → Deribit 拒单",
        )


class EntryMarkAllFillsTest(unittest.TestCase):
    def test_entry_mark_uses_all_fills_not_just_new(self) -> None:
        """D3（cluster 3，C3/C4 兄弟回归）：reconcile 的 entry_mark 应从全量 fills 取 VWAP。
        C3 让 partial→confirmed retry 保留当日腿，但该腿的成交在 partial 期间已落入
        all_fills（本轮 new_fills 为空）；旧 vwaps=_fill_vwap_by_instrument(new_fills)
        取不到 → entry_mark 残留 paper snap mark，污染止盈时机。"""
        sym = "BTC-260731-90000-P"
        all_fills = [{
            "instrument": sym, "action": "sell", "order_id": "x",
            "filled_amount": 1.0, "average_price": 0.08, "fee": 0.0,
        }]
        proposed = strategy_to_dict(
            WheelState(phase=WheelPhase.SHORT_PUT,
                       shorts=[ShortLeg(_put_quote(sym, mark=0.10), 0.10, "weekly", "P", 1.0)]),
            {},
        )
        committed, _ = reconcile_strategy_to_actual(
            *strategy_from_dict(proposed),
            {sym: -1.0},
            [],  # 本轮无新 fill（retry 时腿已全成）
            decision_date="2026-07-10",
            previous_strategy=None,
            all_fills=all_fills,
            expected_cashflow=0.08,
        )
        # entry_mark 应为真实成交 0.08，而非 paper snap mark 0.10
        self.assertAlmostEqual(committed.shorts[0].entry_mark, 0.08)


class PartialFillOnCancelTest(unittest.TestCase):
    def test_partial_fill_before_cancel_is_recorded(self) -> None:
        """D4：限价单部分成交后超时取消，已成交的部分量必须进 confirmed_orders。
        旧 execute_rebalance 的 OrderNotConfirmed 分支只 failures+=1、continue，
        而 wait_for_order_fill 超时取消后直接 raise 不返回部分成交 → 真实部分成交
        （交易所持仓已变）却从 confirmed_orders 丢失 → 权利金与 entry_mark 永久偏离。
        限价单 OTM 期权（Wheel 核心产品）部分成交+超时是常见路径。"""

        class FakeRest(FakeDeribitRest):
            def __init__(self) -> None:
                super().__init__(instrument={"min_trade_amount": 0.1, "tick_size": 0.0001})
                self.cancelled = False

            def private_get(self, method, params):
                if method == "private/sell":
                    return {"order": {"order_id": "o1", "order_state": "open"}}
                if method == "private/get_order_state":
                    # 取消前：open + 部分成交 0.6（永不 filled → 超时）；取消后：cancelled + 0.6
                    state = "cancelled" if self.cancelled else "open"
                    return {"order_id": "o1", "order_state": state,
                            "filled_amount": 0.6, "average_price": 0.052}
                if method == "private/cancel":
                    self.cancelled = True
                    return {"order_id": "o1", "order_state": "cancelled",
                            "filled_amount": 0.6, "average_price": 0.052}
                if method == "private/get_positions":
                    return [{"instrument_name": "BTC-260731-90000-P", "size": -0.6}]
                return super().private_get(method, params)

        rest = FakeRest()
        rebalancer = make_rebalancer(rest, order_label_prefix="test",
                                     fill_timeout_seconds=0.05, fill_poll_interval_seconds=0.01)

        plan = rebalancer.execute_rebalance(
            {"BTC-260731-90000-P": -1.0}, valuation_date="2026-07-10",
        )

        partials = [
            o for o in plan.confirmed_orders
            if abs(float(o.get("filled_amount", 0.0)) - 0.6) < 1e-9
        ]
        self.assertTrue(
            partials,
            "部分成交 0.6 必须进 confirmed_orders，否则权利金/entry_mark 永久丢失",
        )


class PartialFillOnDirectCancelTest(unittest.TestCase):
    def test_cancelled_with_partial_fill_recorded_and_hedge_barrier_pulled(self) -> None:
        """订单直接到达终态 cancelled 但已有部分成交（市价残量被撤/MMP）：
        真实成交必须进 confirmed_orders（partial_cancelled=True），该腿 SKIP
        而非 ABORTED 中止整轮；Phase B（mandatory hedge）时仍拉下屏障阻止
        dependent shorts。旧实现 raise 裸 RuntimeError 不带 partial_fill。"""

        attempted: list[str] = []

        class FakeRest(FakeDeribitRest):
            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    attempted.append(method)
                    if method == "private/buy":
                        return {"order": {"order_id": "c1", "order_state": "cancelled",
                                          "filled_amount": 0.6, "average_price": 0.05}}
                    return {"order": {"order_id": "s1", "order_state": "filled",
                                      "filled_amount": params["amount"], "average_price": 0.05}}
                return super().private_get(method, params)

        rebalancer = make_rebalancer(FakeRest(), order_label_prefix="test")

        result = rebalancer.execute_rebalance(
            {TAIL: 1.0, SHORT: -1.0}, valuation_date="2026-07-10",
        )

        partials = [o for o in result.confirmed_orders if o.get("partial_cancelled")]
        self.assertEqual(len(partials), 1, "部分成交必须进 confirmed_orders")
        self.assertAlmostEqual(partials[0]["filled_amount"], 0.6)
        self.assertEqual(partials[0]["order_state"], "cancelled")
        # Phase B 未足额确认 → 屏障拉下，dependent short 被阻止（不得再卖开仓）
        self.assertIn(SHORT, result.blocked_dependents)
        self.assertNotIn("private/sell", attempted)


class MmGateLowerBoundTest(unittest.TestCase):
    def test_zero_api_mm_for_nonempty_target_blocks(self) -> None:
        """D5：非空目标组合却从 simulate_portfolio_mm 得到 <=0（API 异常：rate-limit
        截断 / simulated_positions 未识别 / 接口 bug），实盘闸门不得放行。
        旧实现 projected_pct=0<=limit 直接 return True，真实高 MM 组合越过上限被静默执行。
        带 divergence 容差的 portfolio_mm_btc 是死代码（生产零调用）。"""
        from run_trade.margin_gate import _projected_margin_allowed

        class FakePerp:
            spec = None

        class FakeRebalancer:
            def __init__(self) -> None:
                self.rest = object()
                self.currency = "BTC"

        with patch("deribit.portfolio_margin.simulate_portfolio_mm", return_value=0.0) as simulate:
            allowed = _projected_margin_allowed(
                {"execution": {}}, execute=True,
                rebalancer=FakeRebalancer(), perp=FakePerp(),
                summary={"equity": 5.0},
                target={"BTC-260731-90000-P": -0.1}, regime="normal", spot=100_000.0,
            )
            simulate.assert_called_once()
        self.assertFalse(allowed, "非空组合 MM<=0（API 异常）必须 fail-closed，不得放行")


if __name__ == "__main__":
    unittest.main()


# ---- residuals-A5 fill 缺失阻断（审计 #17 重组拆入）----


class AuditResidualA5Test(unittest.TestCase):
    def test_missing_filled_amount_blocks_phase_b_dependents(self) -> None:
        """A5: Phase B 成交回报缺 filled_amount → 屏障失败，阻断 short。"""
        attempted: list[str] = []

        class FakeRest(FakeDeribitRest):
            def private_get(self, method, params):
                if method in ("private/buy", "private/sell"):
                    attempted.append(method)
                    if method == "private/buy":
                        return {
                            "order": {
                                "order_id": "h-1",
                                "order_state": "filled",
                                "average_price": 0.05,
                            },
                        }
                    return {
                        "order": {
                            "order_id": "s-1",
                            "order_state": "filled",
                            "filled_amount": params["amount"],
                            "average_price": 0.05,
                        },
                    }
                return super().private_get(method, params)

        rebalancer = make_rebalancer(FakeRest(), order_label_prefix="test")

        with patch(
            "deribit.executor.wait_for_order_fill",
            side_effect=lambda rest, result, **kw: (result or {}).get("order") or {},
        ):
            result = rebalancer.execute_rebalance({TAIL: 1.0, SHORT: -1.0})

        self.assertFalse(result.executed)
        self.assertNotIn("private/sell", attempted)
        self.assertTrue(
            any("mandatory hedge" in msg or "部分成交" in msg for msg in result.messages),
        )


# ---- a8 缺结果护栏（审计 #17 重组拆入）----


class A8MissingResultTest(unittest.TestCase):
    def test_missing_result_raises_transient(self) -> None:
        from unittest.mock import MagicMock

        rest = DeribitRest(api_key="k", api_secret="s")
        fake = MagicMock()
        fake.raise_for_status.return_value = None
        fake.json.return_value = {"status": "ok"}
        rest._session.get = MagicMock(return_value=fake)
        with self.assertRaises(TransientError):
            rest.public_get("public/get_time", {})


# ---- 拆入类的常量（审计 #17）----

TAIL = "BTC-25SEP26-60000-P"
SHORT = "BTC-24JUL26-90000-P"
