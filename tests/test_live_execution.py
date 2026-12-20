from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from config.loader import load_config
from execution.live_state import LiveExecutionState, positions_match
from execution.lock import live_execution_lock
from models.instruments import PERP_COL
from models.perp import InversePerpSpec
from run_trade.executor import _execute_live_target
from run_trade.session import _persist_live_state, _prepare_live_context


class LiveExecutionTest(unittest.TestCase):
    def test_live_state_comparison_ignores_expired_options_only(self) -> None:
        expired = "BTC-260101-90000-P"
        matched, mismatches = positions_match(
            {expired: -1.0},
            {},
            valuation_date="2026-01-02",
        )
        self.assertTrue(matched)
        self.assertEqual(mismatches, [])

        matched, mismatches = positions_match(
            {"BTC-260201-90000-P": -1.0},
            {},
            valuation_date="2026-01-02",
        )
        self.assertFalse(matched)
        self.assertEqual(len(mismatches), 1)

    def test_live_context_injects_exchange_equity_and_contract_spec(self) -> None:
        class FakeRebalancer:
            def __init__(self, cfg):
                class _FakeRest:
                    def assert_clock_synced(self, *, max_drift_seconds: float = 60.0) -> None:
                        return None

                self.rest = _FakeRest()

            def assert_strategy_positions(self):
                pass

            def get_account_summary(self):
                return {"equity": 0.25}

            def get_positions(self):
                return pd.Series(dtype=float)

        class FakePerp:
            def __init__(self, rest, symbol, cfg):
                self.spec = InversePerpSpec(symbol, 9.0, "BTC")

            def fetch_spec_from_api(self):
                return InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")

            def get_position(self):
                return 0.0

        cfg = copy.deepcopy(load_config())
        with (
            patch("run_trade.session.OptionsRebalancer", FakeRebalancer),
            patch("run_trade.session.PerpExecutor", FakePerp),
        ):
            _, perp, summary, actual = _prepare_live_context(cfg, execute=True)

        self.assertEqual(summary["equity"], 0.25)
        self.assertEqual(actual, {})
        self.assertEqual(cfg["account"]["equity_btc"], 0.25)
        self.assertEqual(cfg["perp"]["contract_size_usd"], 10.0)
        self.assertEqual(perp.spec.contract_size_usd, 10.0)

    def test_live_execution_routes_perp_increase_before_new_shorts(self) -> None:
        """F3（specs/tla）：Perp 加仓走 hook "C"——B 保护之后、C/D 新短腿之前。

        旧顺序「期权全部 → Perp」在接管日先卖备兑 Call 再买 Perp，Perp 失败
        留下裸空 Call。hook 在期权腿之间的实际调度由 _execute_orders 测试覆盖。
        """
        calls: list[str] = []

        class FakePerp:
            def execute_plan(self, plan, *args, **kwargs):
                calls.append(f"perp:{plan['target_contracts']:.0f}")
                return {"orders": [{"order_id": "perp-1"}]}

        class FakeRebalancer:
            def execute_rebalance(self, target, *, phase_hooks=None, **kwargs):
                calls.append(f"hooks:{','.join(sorted(phase_hooks or {}))}")
                for key in sorted(phase_hooks or {}):
                    phase_hooks[key]()
                return type("Result", (), {"confirmed_order_ids": [], "executed": True})()

        target = {PERP_COL: 100.0, "BTC-260731-100000-C": -1.0}
        with (
            patch("run_trade.executor._actual_positions", return_value=target),
            patch("run_trade.executor._persist_live_state"),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-100000-C": -1.0},
                perp_plan={"target_contracts": 100.0, "steps": [
                    {"action": "buy", "amount": 100.0, "reduce_only": False},
                ]},
                target=target,
                actual={},
                decision_date="2026-07-10",
                phase="short_call",
                regime="normal",
            )

        self.assertEqual(result, 0)
        self.assertEqual(calls, ["hooks:C", "perp:100"])

    def test_live_execution_skips_risk_increasing_perp_when_options_fail(self) -> None:
        """B2：期权未达标时不得开方向 Perp。"""
        calls: list[str] = []

        class FakePerp:
            def execute_plan(self, *args, **kwargs):
                calls.append("perp")
                return {"orders": [{"order_id": "perp-1"}]}

        class FakeRebalancer:
            def execute_rebalance(self, target, **kwargs):
                calls.append("options")
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": [], "confirmed_orders": [], "executed": False},
                )()

        target = {PERP_COL: 100.0, "BTC-260731-60000-P": 1.0}
        with (
            patch("run_trade.executor._actual_positions", return_value={}),
            patch("run_trade.executor._persist_live_state"),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-60000-P": 1.0},
                perp_plan={"target_contracts": 100.0},
                target=target,
                actual={},
                decision_date="2026-07-10",
                phase="put_takeover",
                regime="volatile",
            )

        self.assertEqual(result, 1)
        self.assertEqual(calls, ["options"])

    def test_live_perp_step_failure_keeps_prior_step_fills(self) -> None:
        """多步 Perp 调仓前序步骤已成交、后续失败（PerpExecutionError）时，
        前序成交必须经 _perp_fill_records 并入 fills 落 partial，不能丢。"""
        from deribit.perp import PerpExecutionError

        perp_fill = {
            "order_id": "perp-1",
            "order_state": "filled",
            "filled_amount": 10000.0,
            "average_price": 100000.0,
            "direction": "sell",
        }
        option_fill = {
            "instrument": "BTC-260731-100000-C",
            "action": "sell",
            "order_id": "opt-1",
            "order_state": "filled",
            "filled_amount": 1.0,
            "average_price": 0.05,
        }

        class FakePerp:
            symbol = "BTC-PERPETUAL"

            def execute_plan(self, *args, **kwargs):
                raise PerpExecutionError(
                    "BTC-PERPETUAL 反转开新仓失败", confirmed_orders=[perp_fill],
                )

        class FakeRebalancer:
            def execute_rebalance(self, target, *, phase_hooks=None, **kwargs):
                ok = all(phase_hooks[key]() for key in sorted(phase_hooks or {}))
                return type(
                    "Result",
                    (),
                    {"confirmed_order_ids": ["opt-1"], "confirmed_orders": [option_fill],
                     "executed": ok},
                )()

        target = {"BTC-260731-100000-C": -1.0}
        persisted: list = []

        def _capture_persist(**kwargs):
            persisted.append(kwargs)

        with (
            patch("run_trade.executor._actual_positions", return_value=target),
            patch("run_trade.executor._persist_live_state", side_effect=_capture_persist),
        ):
            result = _execute_live_target(
                {"execution": {"rebalance_threshold": 0.1}},
                rebalancer=FakeRebalancer(),
                perp=FakePerp(),
                option_target={"BTC-260731-100000-C": -1.0},
                perp_plan={"target_contracts": 100.0},
                target=target,
                actual={},
                decision_date="2026-07-10",
                phase="short_call",
                regime="normal",
            )

        self.assertEqual(result, 1)
        self.assertEqual(persisted[0]["status"], "partial")
        fills = persisted[0]["fills"]
        self.assertTrue(any(f.get("order_id") == "opt-1" for f in fills))
        perp_records = [f for f in fills if f.get("instrument") == "BTC-PERPETUAL"]
        self.assertEqual(len(perp_records), 1, "Perp 前序步骤成交必须并入 fills")
        self.assertEqual(perp_records[0]["order_id"], "perp-1")
        self.assertEqual(perp_records[0]["action"], "sell")
        self.assertIn("perp-1", persisted[0]["order_ids"])

    def test_live_fills_not_truncated_and_cashflow_cumulative(self) -> None:
        # fills 不得截断（审计 D1/cluster 1，C4 回归根因）：reconcile 从 all_fills 重建
        # premium，gross 却无界累加；截断 fills 会让二者永久偏离、committed premium 低估。
        # 但 gross_option_cashflow_btc 必须保持累计（不受 fills 列表长度影响）。
        previous = LiveExecutionState(
            gross_option_cashflow_btc=5.0,
            fills=[
                {"order_id": f"old-{index}", "instrument": "BTC-260731-90000-P", "action": "sell",
                 "filled_amount": 1.0, "average_price": 0.005}
                for index in range(1000)
            ],
        )
        captured: list[LiveExecutionState] = []
        new_fill = {
            "instrument": "BTC-260731-90000-P",
            "action": "sell",
            "order_id": "new-1",
            "filled_amount": 1.0,
            "average_price": 0.2,
        }
        with (
            patch.object(LiveExecutionState, "load", return_value=previous),
            patch.object(LiveExecutionState, "save", lambda state: captured.append(state)),
        ):
            _persist_live_state(
                decision_date="2026-07-10",
                status="confirmed",
                desired={},
                actual={},
                order_ids=["new-1"],
                fills=[new_fill, new_fill],
                phase="cash",
                regime="normal",
            )

        # 不截断：1000 旧 + 1 新去重 = 1001
        self.assertEqual(len(captured[0].fills), 1001)
        self.assertAlmostEqual(captured[0].gross_option_cashflow_btc, 5.2)

    def test_live_execution_lock_rejects_a_concurrent_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "execution.lock"
            with live_execution_lock(path), self.assertRaisesRegex(RuntimeError, "另一个实盘进程"), live_execution_lock(path):
                self.fail("concurrent lock unexpectedly acquired")


if __name__ == "__main__":
    unittest.main()
