"""审计 B-12 起离线回归（纯函数 / 内存桩，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-12：commit / 跨日收敛 / 采纳从成交重建溢价池时，到期结算现金流必须保留，且到期、partial 重跑、
  次日收敛三段各只计一次。
- B-13：策略外持仓让执行拒绝运行时，巡检必须单列同一阻断原因；分项仓位缺 size 不得推断为空。
- B-15：环境目录旧版 default.yaml 的有效差异未迁移时，--execute / --adopt-state 拒绝并给出脱敏差异。
- B-16：巡检采集本身失败（账户 / 仓位 / 挂单 / 状态）时发送脱敏「巡检自身失败」webhook，退出码非零。
"""

from __future__ import annotations

import unittest
from typing import ClassVar

import pandas as pd
from test_partial_convergence import _blob, _converge, _fill, _leg, _quote

from execution.strategy_state import (
    premium_from_dict,
    premium_to_dict,
    reconcile_strategy_to_actual,
    settlement_ledger_entries,
    strategy_from_dict,
    strategy_to_dict,
)
from strategy.premium_pool import PremiumPool
from strategy.wheel import WheelState
from strategy.wheel_lifecycle import _cash_settle_expired_legs

D1 = "2026-07-09"
SOLD = "BTC-260717-95000-P"       # 历史卖出的周 Put（成交净收入 0.012）
EXPIRED = "BTC-260709-105000-P"   # D1 08:00 到期、ITM 的旧短 Put（结算借记 0.03）
SETTLE_ID = f"settle:{D1}:{EXPIRED}:1.0"


def _pool_with_settlement(*, legacy: bool = False, duplicate: bool = False) -> PremiumPool:
    """审计样例：成交卖出 +0.012、到期结算 -0.03 → 池 -0.018。"""
    pool = PremiumPool()
    pool.credit(0.012, f"卖 周 P {SOLD}", D1)
    pool.force_debit(0.03, f"到期结算 {EXPIRED}", D1, event_id=None if legacy else SETTLE_ID)
    if duplicate:
        pool.force_debit(0.03, f"到期结算 {EXPIRED}", D1, event_id=None if legacy else SETTLE_ID)
    return pool


SELL_FILL = _fill(SOLD, "sell", 1.0, 0.012, "o-sold")


def _reconcile(pool: PremiumPool, fills: list[dict]) -> WheelState:
    st = WheelState(shorts=[_leg(SOLD, 1.0, entry=0.012)], premium=pool)
    out, _wings = reconcile_strategy_to_actual(
        st, {}, {SOLD: -1.0}, [], decision_date=D1, expected_cashflow=0.012, all_fills=fills,
    )
    return out


class B12SettlementCarryTest(unittest.TestCase):
    def test_settlement_tagged_with_event_id(self) -> None:
        st = WheelState(shorts=[_leg(EXPIRED, 1.0, entry=0.01)])
        _cash_settle_expired_legs(st, pd.Timestamp("2026-07-09 09:00", tz="UTC"), 75_000.0, D1, [], None)
        debit = [e for e in st.premium.ledger if e["type"] == "debit"]
        self.assertEqual(len(debit), 1)
        self.assertEqual(debit[0]["event_id"], SETTLE_ID)
        self.assertAlmostEqual(st.premium.balance_btc, -(105_000 - 75_000) / 75_000)
        # 序列化往返保留编号
        self.assertEqual(premium_from_dict(premium_to_dict(st.premium)).ledger[0]["event_id"], SETTLE_ID)

    def test_commit_keeps_settlement_debit(self) -> None:
        """审计样例：输入池 -0.018（含结算借记），成交净收入 0.012 → 重建后仍为 -0.018（旧实现 +0.012）。"""
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                out = _reconcile(_pool_with_settlement(legacy=legacy), [SELL_FILL])
                self.assertAlmostEqual(out.premium.balance_btc, -0.018)
                self.assertAlmostEqual(out.premium.total_spent_btc, 0.03)
                self.assertEqual(len(settlement_ledger_entries(out.premium)), 1)

    def test_duplicate_entries_and_repeated_commits_count_once(self) -> None:
        once = _reconcile(_pool_with_settlement(duplicate=True), [SELL_FILL])
        self.assertAlmostEqual(once.premium.balance_btc, -0.018)
        # partial 重跑 / 次日 commit：以已提交的池为底再重建（成交不变）→ 结算仍只计一次
        twice = _reconcile(once.premium, [SELL_FILL])
        self.assertAlmostEqual(twice.premium.balance_btc, -0.018)
        # 次日新增成交只叠加成交部分
        more = _reconcile(twice.premium, [SELL_FILL, _fill(SOLD, "buy", 0.5, 0.004, "o-bb")])
        self.assertAlmostEqual(more.premium.balance_btc, -0.018 - 0.002)

    def test_cashflow_cross_check_uses_fill_part_only(self) -> None:
        with self.assertNoLogs("execution.strategy_state", level="WARNING"):
            _reconcile(_pool_with_settlement(), [SELL_FILL])
        with self.assertLogs("execution.strategy_state", level="WARNING"):
            st = WheelState(shorts=[_leg(SOLD, 1.0, entry=0.012)], premium=_pool_with_settlement())
            reconcile_strategy_to_actual(
                st, {}, {SOLD: -1.0}, [], decision_date=D1, expected_cashflow=0.5, all_fills=[SELL_FILL],
            )


class B12ConvergenceTest(unittest.TestCase):
    """partial 日 D1：S0 的旧 Put 08:00 ITM 到期（S1 已结算），新 Put 部分成交 0.6。"""

    def _s1(self, *, perp: float = 0.0) -> dict:
        blob = _blob([_leg(SOLD, 1.0, entry=0.02)], perp=perp)
        blob["premium"] = premium_to_dict(_pool_with_settlement())
        return blob

    def test_pending_base_carries_partial_day_settlement_once(self) -> None:
        s0 = _blob([_leg(EXPIRED, 1.0, entry=0.01)])
        st, _wings, audit = _converge(
            s0, self._s1(), recorded={SOLD: -0.6}, actual={SOLD: -0.6},
            fills=[_fill(SOLD, "sell", 0.6, 0.02, "o-new")],
        )
        self.assertEqual(audit["base"], "pending")
        self.assertAlmostEqual(st.premium.balance_btc, 0.6 * 0.02 - 0.03)
        self.assertEqual([e["event_id"] for e in settlement_ledger_entries(st.premium)], [SETTLE_ID])

    def test_committed_redo_base_leaves_settlement_to_next_propose(self) -> None:
        """S1 已做币/USD 转换（perp -8500）但交易所 perp 仍为 S0：以 S0 为底、旧腿留给本次 propose 重做结算。"""
        s0 = _blob([_leg(EXPIRED, 1.0, entry=0.01)])
        st, _wings, audit = _converge(
            s0, self._s1(perp=-8500.0), recorded={SOLD: -0.6}, actual={SOLD: -0.6},
            fills=[_fill(SOLD, "sell", 0.6, 0.02, "o-new")],
            quote_for=lambda sym: _quote(sym),
        )
        self.assertEqual(audit["base"], "committed")
        self.assertIn(EXPIRED, audit["redo_settlement"])
        self.assertEqual(settlement_ledger_entries(st.premium), [], "redo 时结算交给下一次 propose，不得预先计入")
        self.assertAlmostEqual(st.premium.balance_btc, 0.6 * 0.02)

    def test_adopt_pool_check_keeps_settlement(self) -> None:
        """采纳 R7 的池核对与 commit 同口径：已含结算的池不被判漂移、也不被成交重建冲掉。"""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from test_audit_b01_b04_review import SPEC, _review_cfg, _SimMmRest

        from deribit.executor import OptionsRebalancer
        from deribit.perp import PerpExecutor
        from execution.live_state import LiveExecutionState
        from run_trade.session import adopt_live_state

        committed = strategy_to_dict(_reconcile(_pool_with_settlement(), [SELL_FILL]), {})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "execution_state.json"
            with patch("execution.live_state.LIVE_STATE_PATH", path):
                LiveExecutionState(
                    decision_date=D1, status="confirmed", desired_positions={SOLD: -1.0},
                    actual_positions={SOLD: -1.0}, fills=[SELL_FILL], gross_option_cashflow_btc=0.012,
                    phase="short_put", strategy=committed,
                ).save()
                rest = _SimMmRest(positions=[{"instrument_name": SOLD, "size": -1.0}])
                reb = OptionsRebalancer(_review_cfg(), rest=rest)
                perp = PerpExecutor(rest, "BTC-PERPETUAL", _review_cfg())
                perp.spec = SPEC
                with (
                    patch("run_trade.session._prepare_live_context", return_value=(reb, perp, None, {SOLD: -1.0})),
                    patch("run_trade.session.pd.Timestamp.utcnow", return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")),
                ):
                    self.assertEqual(adopt_live_state(_review_cfg()), 0)
                adopted = LiveExecutionState.load()
        st, _ = strategy_from_dict(adopted.strategy)
        self.assertAlmostEqual(st.premium.balance_btc, -0.018)
        self.assertEqual(len(settlement_ledger_entries(st.premium)), 1)


class B13StrategyPositionVisibilityTest(unittest.TestCase):
    CFG: ClassVar[dict] = {
        "deribit": {"host": "https://test.invalid", "testnet": True, "currency": "BTC", "perp_symbol": "BTC-PERPETUAL"},
        "execution": {},
        "backtest": {},
        "margin": {"exchange_mm_limit": 0.5, "emergency_reduce_limit": 0.75},
    }

    class _Rest:
        def __init__(self, any_rows, *, option_rows=None, perp=None):
            self.any_rows = any_rows
            self.option_rows = [] if option_rows is None else option_rows
            self.perp = {"size": 0.0} if perp is None else perp

        def private_get(self, method, params):
            if method == "private/get_positions":
                return self.any_rows if params.get("currency") == "any" else self.option_rows
            if method == "private/get_position":
                return self.perp
            if method == "private/get_account_summary":
                return {"equity": 1.0, "maintenance_margin": 0.0}
            if method in ("private/get_open_orders_by_instrument", "private/get_open_orders_by_currency"):
                return []
            raise RuntimeError(method)

        def public_get(self, method, params):
            if method == "public/get_index_price":
                return {"index_price": 100_000.0}
            if method == "public/get_instrument":
                return {"contract_size": 10, "settlement_currency": "BTC"}
            raise RuntimeError(method)

    def _rebalancer(self, rest):
        from deribit.executor import OptionsRebalancer

        return OptionsRebalancer(self.CFG, rest=rest)

    def test_monitor_alerts_same_blocker_as_execute(self) -> None:
        from unittest.mock import patch

        from run_trade.monitor import run_monitor

        rows = [
            {"instrument_name": "ETH-PERPETUAL", "kind": "future", "size": 100.0},
            {"instrument_name": "BTC-27DEC26-100000-C", "kind": "option", "size": 0.0},
        ]
        rest = self._Rest(rows)
        reb = self._rebalancer(rest)
        with self.assertRaisesRegex(RuntimeError, "ETH-PERPETUAL"):
            reb.assert_strategy_positions()
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=reb),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.alerts.send_monitor_alert") as send,
        ):
            self.assertEqual(run_monitor(self.CFG, now=pd.Timestamp("2026-12-15 12:00", tz="UTC")), 2)
        alerts = send.call_args.args[1].alerts
        self.assertTrue(any("策略外持仓" in a and "ETH-PERPETUAL" in a for a in alerts), alerts)

    def test_monitor_alerts_when_account_check_fails(self) -> None:
        from run_trade.monitor import evaluate_monitor

        report = evaluate_monitor(
            self.CFG, summary={"equity": 1.0, "maintenance_margin": 0.0}, actual={}, live_state=None,
            spot=100_000.0, open_orders=0, now=pd.Timestamp("2026-12-15 12:00", tz="UTC"),
            account_error="全账户仓位核对失败: 账户仓位响应无效",
        )
        self.assertIn("全账户仓位核对失败: 账户仓位响应无效", report.alerts)

    def test_missing_size_is_not_flat(self) -> None:
        from deribit.perp import PerpExecutor

        for rows in ([{"instrument_name": "BTC-27DEC26-100000-C"}], [{"size": -1.0}], "bad",
                     [{"instrument_name": "BTC-27DEC26-100000-C", "size": float("nan")}]):
            with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                self._rebalancer(self._Rest([], option_rows=rows)).get_positions()
        for perp in ({}, {"size": None}, {"size": float("inf")}):
            with self.subTest(perp=perp):
                executor = PerpExecutor(self._Rest([], perp=perp), "BTC-PERPETUAL")
                with self.assertRaises(RuntimeError):
                    executor.get_position()
                self.assertEqual(executor.get_position(allow_fallback=True), 0.0, "只读预览仍可回退")


class B15LegacyDefaultYamlTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        patcher = patch("config.loader.CONFIG_DIR", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _load(self):
        from config.loader import legacy_config_drift, load_config

        cfg = load_config()
        return cfg, legacy_config_drift(cfg)

    def test_no_legacy_or_identical_legacy_is_clean(self) -> None:
        self.assertEqual(self._load()[1], [])
        (self.dir / "default.yaml").write_text(
            "deribit: {testnet: false, currency: BTC}\nmargin: {exchange_mm_limit: 0.5}\n", encoding="utf-8",
        )
        self.assertEqual(self._load()[1], [])

    def test_unmigrated_difference_reported_with_redaction(self) -> None:
        (self.dir / "default.yaml").write_text(
            "deribit: {testnet: true, api_secret: legacy-secret-value}\n"
            "margin: {emergency_reduce_limit: 0.5}\nwheel: {old_removed_key: 3}\n",
            encoding="utf-8",
        )
        _cfg, drift = self._load()
        text = "; ".join(drift)
        self.assertIn("deribit.testnet", text)
        self.assertIn("margin.emergency_reduce_limit", text)
        self.assertIn("wheel.old_removed_key", text)
        self.assertIn("deribit.api_secret", text)
        self.assertNotIn("legacy-secret-value", text)

    def test_migrated_overrides_clear_drift(self) -> None:
        (self.dir / "default.yaml").write_text("margin: {emergency_reduce_limit: 0.5}\n", encoding="utf-8")
        (self.dir / "overrides.yaml").write_text("margin: {emergency_reduce_limit: 0.5}\n", encoding="utf-8")
        self.assertEqual(self._load()[1], [])

    def test_cli_refuses_execute_and_adopt_but_not_read_only(self) -> None:
        from unittest.mock import patch

        from run_trade.cli import main

        (self.dir / "default.yaml").write_text("deribit: {testnet: true}\n", encoding="utf-8")
        for flag, target in (("--execute", "run_trade.cli.run_strategy"), ("--adopt-state", "run_trade.cli.adopt_live_state"),
                             ("--status", "run_trade.cli.show_status")):
            with (
                self.subTest(flag=flag),
                patch("sys.argv", ["cot", flag]),
                patch("run_trade.cli.ensure_output_dirs"),
                patch("run_trade.cli.log_setup"),
                patch("run_trade.cli.confirm_mainnet", return_value=True),
                patch("run_trade.cli.live_execution_lock"),
                patch(target, return_value=0) as called,
            ):
                rc = main()
                if flag == "--status":
                    self.assertEqual(rc, 0)
                    called.assert_called_once()
                else:
                    self.assertEqual(rc, 1)
                    called.assert_not_called()


class B16MonitorSelfFailureTest(unittest.TestCase):
    SECRET = "super-secret-api-value"
    HOOK = "https://hooks.example.invalid/T0K3N-private"

    def _cfg(self) -> dict:
        cfg = dict(B13StrategyPositionVisibilityTest.CFG)
        cfg["deribit"] = {**cfg["deribit"], "api_secret": self.SECRET}
        cfg["monitor"] = {"webhook_url": self.HOOK}
        return cfg

    def _rest(self, failing: str):
        secret = self.SECRET
        base = B13StrategyPositionVisibilityTest._Rest([])

        class _Failing:
            def private_get(self, method, params):
                if method == failing:
                    raise RuntimeError(f"Deribit HTTP 503 ({method}) secret={secret}")
                return base.private_get(method, params)

            def public_get(self, method, params):
                return base.public_get(method, params)

        return _Failing()

    def test_each_collection_failure_alerts_and_exits_nonzero(self) -> None:
        from unittest.mock import patch

        from deribit.executor import OptionsRebalancer
        from run_trade.monitor import run_monitor

        for failing in (
            "private/get_account_summary", "private/get_positions", "private/get_position",
            "private/get_open_orders_by_instrument", "private/get_open_orders_by_currency",
        ):
            reb = OptionsRebalancer(self._cfg(), rest=self._rest(failing))
            posted: list[dict] = []

            def _post(url, json, timeout, _posted=posted):
                _posted.append({"url": url, "json": json})

                class _Resp:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {}

                return _Resp()

            with (
                self.subTest(failing=failing),
                patch("deribit.executor.OptionsRebalancer", return_value=reb),
                patch("execution.lock.live_execution_lock_age", return_value=None),
                patch("run_trade.alerts.requests.post", side_effect=_post),
            ):
                rc = run_monitor(self._cfg(), now=pd.Timestamp("2026-12-15 12:00", tz="UTC"))
                self.assertEqual(rc, 1)
                self.assertEqual(len(posted), 1, "巡检失败必须走 webhook")
                body = str(posted[0]["json"])
                self.assertIn("巡检自身失败", body)
                self.assertNotIn(self.SECRET, body)

    def test_state_load_crash_alerts(self) -> None:
        from unittest.mock import patch

        from deribit.executor import OptionsRebalancer
        from execution.live_state import LiveExecutionState
        from run_trade.monitor import run_monitor

        reb = OptionsRebalancer(self._cfg(), rest=self._rest("none"))
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=reb),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch.object(LiveExecutionState, "load", side_effect=PermissionError("denied")),
            patch("run_trade.alerts.send_monitor_alert") as send,
        ):
            self.assertEqual(run_monitor(self._cfg(), now=pd.Timestamp("2026-12-15 12:00", tz="UTC")), 1)
        self.assertIn("PermissionError", send.call_args.args[1].alerts[0])


if __name__ == "__main__":
    unittest.main()
