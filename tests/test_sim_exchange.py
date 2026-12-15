"""模拟交易所（scripts/sim_exchange）：撮合语义单测 + 离线端到端场景。

端到端场景走真实的实盘执行代码（_execute_live_target），注入交易所故障，核对
fills 账本、落盘仓位与交易所逐笔一致；另跑下单顺序与降风险屏障。在子进程里
运行：输出目录指向临时目录，绝不碰 output/live/。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from deribit.rest import ApiError, TransientError
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import PERP, StaticMarket

ROOT = Path(__file__).resolve().parent.parent


class SimExchangeMatchingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.market = StaticMarket()
        self.ex = SimExchange(Path(self._tmp.name) / "state.json", self.market)
        self.rest = rest_class(self.ex)()
        self.put = next(iter(self.market.options))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _order(self, side: str, amount: float, **extra) -> dict:
        params = {"instrument_name": self.put, "amount": amount, "type": "limit", "label": "t", **extra}
        return self.rest.private_get(f"private/{side}", params)["order"]

    def test_marketable_limit_walks_levels_and_rests_remainder(self) -> None:
        ask = self.market.options[self.put] + 0.001
        order = self._order("buy", 2.5, price=ask + 0.0005)  # 吃两档（各 1 张），第三档在限价之外
        self.assertEqual(order["filled_amount"], 2.0)
        self.assertEqual(order["order_state"], "open")
        self.assertAlmostEqual(order["average_price"], ask + 0.00025)
        self.assertEqual(self.ex.positions(), {self.put: 2.0})
        opens = self.rest.private_get("private/get_open_orders_by_currency", {"currency": "BTC"})
        self.assertEqual([o["order_id"] for o in opens], [order["order_id"]])

    def test_market_order_remainder_is_cancelled_and_perp_uses_usd(self) -> None:
        order = self.rest.private_get("private/sell", {
            "instrument_name": PERP, "contracts": 5_000, "type": "market", "label": "p",
        })["order"]
        self.assertEqual(order["order_state"], "cancelled")  # 盘口 3 档 × 10,000 USD < 50,000 USD
        self.assertEqual(order["filled_amount"], 30_000.0)
        pos = self.rest.private_get("private/get_position", {"instrument_name": PERP})
        self.assertEqual(pos["size"], -30_000.0)

    def test_reduce_only_is_capped_and_premium_moves_balance(self) -> None:
        start = self.ex.load()["balance"]
        sold = self._order("sell", 1.0, price=0.0001)
        self.assertGreater(self.ex.load()["balance"], start)  # 卖出收权利金
        bought = self._order("buy", 3.0, price=1.0, reduce_only=True)
        self.assertEqual(bought["amount"], 1.0)
        self.assertEqual(self.ex.positions(), {})
        self.assertEqual(sold["order_state"], "filled")
        with self.assertRaises(ApiError):
            self._order("buy", 1.0, price=1.0, reduce_only=True)

    def test_history_matches_deribit_defaults(self) -> None:
        """testnet 已确认：只含已结束订单；零成交默认不返回；新到旧。"""
        filled = self._order("buy", 0.5, price=1.0)
        resting = self._order("buy", 1.0, price=0.0001)  # 零成交挂着
        self.rest.private_get("private/cancel", {"order_id": resting["order_id"]})
        hist = self.rest.private_get("private/get_order_history_by_instrument", {"instrument_name": self.put})
        self.assertEqual([o["order_id"] for o in hist], [filled["order_id"]])
        hist = self.rest.private_get("private/get_order_history_by_instrument",
                                     {"instrument_name": self.put, "include_unfilled": True})
        self.assertEqual([o["order_id"] for o in hist], [resting["order_id"], filled["order_id"]])

    def test_faults_are_one_shot(self) -> None:
        self.ex.inject("lost_response", 1)
        self.ex.inject("lost_response_unlanded", 2)
        with self.assertRaises(TransientError):
            self._order("buy", 0.1, price=1.0)
        self.assertEqual(self.ex.positions(), {self.put: 0.1})  # 已落地
        with self.assertRaises(TransientError):
            self._order("buy", 0.1, price=1.0)
        self.assertEqual(self.ex.positions(), {self.put: 0.1})  # 未落地
        self.assertEqual(self._order("buy", 0.1, price=1.0)["order_state"], "filled")

    def test_cancel_race_fills_then_reports_not_open(self) -> None:
        self.ex.inject("partial_only", 1)
        self.ex.inject("cancel_race", 1)
        order = self._order("sell", 1.0, price=0.0001)
        self.assertEqual(order["filled_amount"], 0.5)
        with self.assertRaisesRegex(ApiError, "not_open_order"):
            self.rest.private_get("private/cancel", {"order_id": order["order_id"]})
        final = self.rest.private_get("private/get_order_state", {"order_id": order["order_id"]})
        self.assertEqual((final["order_state"], final["filled_amount"]), ("filled", 1.0))
        self.assertEqual(self.ex.positions(), {self.put: -1.0})

    def test_unknown_fault_kind_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.ex.inject("lost_respons", 1)


class SimExchangeScenariosTest(unittest.TestCase):
    """离线行情上跑全部端到端场景（故障注入 12 个 + partial 次日收敛 + 顺序 + 屏障 + 部分成交）。"""

    def test_offline_scenarios_all_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".sim_marker").touch()
            env = {**os.environ, "SIM_EXCHANGE_DIR": tmp}
            env.pop("CRYPTO_OPTIONS_OUTPUT_DIR", None)
            proc = subprocess.run(
                [sys.executable, "-m", "scripts.sim_exchange", "scenarios", "--offline"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
            )
            result_path = Path(tmp) / "scenarios.result.json"
            results = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else []
            from scripts.sim_exchange.__main__ import _check_directory

            self.assertEqual(_check_directory(Path(tmp)), Path(tmp).resolve())
            # 场景确实写在临时目录里，而不是 output/live/
            self.assertTrue((Path(tmp) / "live" / "execution_state.json").exists())
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertEqual(len(results), 16)
        self.assertEqual([r["name"] for r in results if r["problems"]], [])
        self.assertIn("partial 次日自动收敛（P1-1）", [r["name"] for r in results])
        partial = results[-1]
        self.assertEqual((partial["name"], partial["status"]), ("部分成交", "partial"))
        self.assertLess(partial["filled"], partial["ordered"])

    def test_partial_fill_drill_preserves_baseline_and_blocks_phase_d(self) -> None:
        """离线模拟：保留已有基线空头仓位不动，完整跑通零成交超时撤单 + 部分成交超时撤单 + Phase B 屏障。"""
        script = """
import json, os, sys
from pathlib import Path
os.environ["CRYPTO_OPTIONS_OUTPUT_DIR"] = sys.argv[1]
from config.loader import load_config
from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import StaticMarket
from scripts.sim_exchange import scenarios

market = StaticMarket()
# 挑第一个合约当作不可触碰的基线空头（模拟 101.7 BTC-18DEC26-50000-C）
baseline_sym = next(iter(market.options))
ex = SimExchange(Path(sys.argv[1]) / "ex.json", market)
rest = rest_class(ex)()
# 预置基线空头仓位（直接写入模拟账户，不污染订单历史）
st = ex.load()
st["positions"][baseline_sym] = -101.7
ex.save(st)

cfg = load_config(Path("config/default.yaml"))
cfg["deribit"]["testnet"] = True
cfg["deribit"]["api_key"] = cfg["deribit"]["api_secret"] = "sim"
cfg["execution"]["dry_run"] = False
cfg["execution"]["order_label_prefix"] = "simdrill"
cfg["execution"]["fill_poll_interval_seconds"] = 0.02

rebalancer = OptionsRebalancer(cfg, rest=rest)
perp = PerpExecutor(rest, cfg["deribit"].get("perp_symbol", "BTC-PERPETUAL"), cfg)
ctx = scenarios.Context(cfg=cfg, rebalancer=rebalancer, perp=perp, exchange=ex)
results = scenarios.partial_fill_drill(ctx, timeout_seconds=0.15, max_attempts=2, max_excess=1.0)
baseline_orders = [o for o in ex.orders().values() if o["instrument_name"] == baseline_sym]
payload = {
    "results": results,
    "final_positions": ctx.actual(),
    "baseline_sym": baseline_sym,
    "baseline_orders": len(baseline_orders),
}
Path(sys.argv[1], "drill.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
"""
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-c", script, tmp],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads((Path(tmp) / "drill.json").read_text(encoding="utf-8"))
        results = payload["results"]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["name"], "零成交超时撤单")
        self.assertEqual(results[0]["problems"], [])
        self.assertEqual(results[0]["filled"], 0.0)
        self.assertEqual(results[1]["problems"], [])
        self.assertEqual(results[1]["outcome"], "partial_fill_verified")
        self.assertGreater(results[1]["filled"], 0.0)
        self.assertLess(results[1]["filled"], results[1]["ordered"])
        self.assertTrue(results[1]["partial_cancelled_flag"])
        self.assertTrue(results[1]["dependent_blocked"])
        # 基线空头仓位毫发无损且零订单触碰
        self.assertEqual(payload["final_positions"], {payload["baseline_sym"]: -101.7})
        self.assertEqual(payload["baseline_orders"], 0)


if __name__ == "__main__":
    unittest.main()
