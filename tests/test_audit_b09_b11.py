"""审计 B-09 起风控 / 配置项离线回归（内存桩，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-09：非有限保证金 / 权益 / spot / 永续规格不得被按 0 或「未超限」处理；巡检对缺失 MM 显式告警。
- B-10：只缩空永续、保留短 Put（覆盖下降）不得因压力模型下降而在 MM 缺失时获超限豁免。
- B-11：闸门整体拒绝含买回的目标时（现行限制，不自动拆出买回），单列告警列出未执行的买回。
"""

from __future__ import annotations

import unittest
from typing import ClassVar

import pandas as pd
from test_margin_gate_divergence import _COVER, _LIMITS, _stress
from test_margin_gate_divergence import _PUT as _DIV_PUT
from test_margin_gate_divergence import _gate as _div_gate

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import _mm_from_simulation, finite_float
from models.instruments import PERP_COL
from models.perp import PERP_INSTRUMENT, get_perp_spec
from run_trade.emergency import emergency_reduce_on_refusal
from run_trade.margin_gate import _projected_margin_allowed
from run_trade.monitor import evaluate_monitor

NOW = pd.Timestamp("2026-12-15 09:00", tz="UTC")
PUT = "BTC-25DEC26-85000-P"
SPOT = 90_000.0
_CFG = {
    "margin": {
        "new_risk_limit_calm": 0.35,
        "new_risk_limit_volatile": 0.20,
        "emergency_reduce_limit": 0.75,
        "exchange_mm_limit": 0.50,
    },
    "execution": {"rebalance_threshold": 0.1},
}


class _MmRest:
    currency = "BTC"

    def __init__(self, simulate_reply):
        self.simulate_reply = simulate_reply
        self.rest = self

    def private_get(self, method, params):
        if method == "private/simulate_portfolio":
            return self.simulate_reply
        raise RuntimeError(method)


class _Perp:
    def __init__(self):
        self.spec = get_perp_spec(PERP_INSTRUMENT)


def _gate(*, simulate_reply, summary=None, spot=SPOT, target=None, current=None, execute=True) -> bool:
    return _projected_margin_allowed(
        _CFG,
        execute=execute,
        rebalancer=_MmRest(simulate_reply),
        perp=_Perp(),
        summary={"equity": 1.0} if summary is None else summary,
        target={PUT: -0.1} if target is None else target,
        current={} if current is None else current,
        regime="normal",
        strategy=None,
        spot=spot,
        now=NOW,
    )


class B09FiniteParsingTest(unittest.TestCase):
    def test_finite_float(self) -> None:
        for bad in (None, True, "x", float("nan"), float("inf"), -float("inf"), [], {}):
            with self.subTest(bad=bad):
                self.assertIsNone(finite_float(bad))
        self.assertEqual(finite_float("0.5"), 0.5)
        self.assertEqual(finite_float(0), 0.0)

    def test_simulation_mm_non_finite_or_negative_is_unavailable(self) -> None:
        for bad in (float("nan"), float("inf"), "oops", True, -0.01):
            with self.subTest(bad=bad):
                self.assertIsNone(_mm_from_simulation({"maintenance_margin": bad}))
                # 首个存在的字段非法时不得回落到 projected（剔除最近到期合约，会低估）
                self.assertIsNone(
                    _mm_from_simulation({"maintenance_margin": bad, "projected_maintenance_margin": 0.01})
                )
                self.assertIsNone(_mm_from_simulation({"portfolio": {"maintenance_margin": bad}}))
        self.assertEqual(_mm_from_simulation({"maintenance_margin": 0.02}), 0.02)
        self.assertEqual(_mm_from_simulation({"portfolio": {"projected_maintenance_margin": 0.03}}), 0.03)

    def test_account_summary_requires_finite_equity_and_keeps_bad_fields_unavailable(self) -> None:
        class _Rest:
            def __init__(self, reply):
                self.reply = reply

            def private_get(self, method, params):
                assert method == "private/get_account_summary"
                return self.reply

        cfg = {"deribit": {"host": "https://test.invalid", "testnet": True}, "execution": {}, "backtest": {}}
        for bad_equity in (None, float("nan"), "x", float("inf")):
            with self.subTest(equity=bad_equity), self.assertRaisesRegex(RuntimeError, "equity"):
                OptionsRebalancer(cfg, rest=_Rest({"equity": bad_equity, "maintenance_margin": 0.1})).get_account_summary()
        summary = OptionsRebalancer(cfg, rest=_Rest({"equity": 1.0, "maintenance_margin": float("nan")})).get_account_summary()
        self.assertEqual(summary["equity"], 1.0)
        self.assertIsNone(summary["maintenance_margin"], "非有限 MM 不得默认成 0")
        self.assertIsNone(summary["balance"], "缺失字段为不可用而非 0")

    def test_perp_spec_rejects_non_finite_contract_size(self) -> None:
        class _Rest:
            def __init__(self, size):
                self.size = size

            def public_get(self, method, params):
                return {"contract_size": self.size, "settlement_currency": "BTC"}

        for bad in (float("nan"), float("inf"), "nan"):
            with self.subTest(size=bad), self.assertRaisesRegex(RuntimeError, "合约规格"):
                PerpExecutor(_Rest(bad), "BTC-PERPETUAL").fetch_spec_from_api()


class B09GateTest(unittest.TestCase):
    """审计原样例：空仓新增 0.1 张 Put，权益 1，spot 90000。"""

    def test_nan_mm_rejected_like_unavailable(self) -> None:
        self.assertFalse(_gate(simulate_reply={"maintenance_margin": float("nan")}))
        self.assertFalse(_gate(simulate_reply={"maintenance_margin": None}))
        self.assertFalse(_gate(simulate_reply={"maintenance_margin": 1.0}))
        self.assertFalse(_gate(simulate_reply={"maintenance_margin": float("inf")}))
        # 对照：有效且低于上限的 MM 照常放行（0.1 张压力远低于 35%）
        self.assertTrue(_gate(simulate_reply={"maintenance_margin": 0.01}))

    def test_invalid_equity_or_spot_fail_closed(self) -> None:
        ok = {"maintenance_margin": 0.01}
        for equity in (float("nan"), float("inf"), None, 0.0, -1.0):
            with self.subTest(equity=equity), self.assertLogs("run_trade.margin_gate", level="WARNING") as logs:
                self.assertFalse(_gate(simulate_reply=ok, summary={"equity": equity}))
                self.assertIn("账户权益缺失、非有限或非正", "\n".join(logs.output))
        self.assertFalse(_gate(simulate_reply=ok, spot=float("nan")))
        self.assertFalse(_gate(simulate_reply=ok, spot=float("inf")))
        # plan 模式只告警不拦（与其他 fail-closed 分支一致）
        self.assertTrue(_gate(simulate_reply=ok, summary={"equity": float("nan")}, execute=False))

    def test_non_finite_stress_does_not_grant_reduction_exemption(self) -> None:
        from unittest.mock import patch

        current = {PUT: -1.0}
        with patch("run_trade.margin_gate._positions_stress_btc", return_value=float("nan")):
            # 减仓目标 + MM 不可用：压力比较非有限 → 不能当作「压力不增」放行
            self.assertFalse(_gate(simulate_reply={"maintenance_margin": None}, target={PUT: -0.5}, current=current))


class B09MonitorAndEmergencyTest(unittest.TestCase):
    def _monitor(self, summary):
        return evaluate_monitor(
            _CFG, summary=summary, actual={}, live_state=None, spot=SPOT, open_orders=0, now=NOW,
        )

    def test_missing_or_nan_mm_alerts(self) -> None:
        for mm in (None, float("nan"), -0.1):
            with self.subTest(mm=mm):
                report = self._monitor({"equity": 1.0, "maintenance_margin": mm})
                self.assertTrue(any("维持保证金缺失或非法" in a for a in report.alerts), report.alerts)
        report = self._monitor({"equity": 1.0})
        self.assertTrue(any("维持保证金缺失或非法" in a for a in report.alerts), report.alerts)
        self.assertEqual(self._monitor({"equity": 1.0, "maintenance_margin": 0.1}).alerts, [])

    def test_nan_equity_alerts(self) -> None:
        report = self._monitor({"equity": float("nan"), "maintenance_margin": 0.1})
        self.assertTrue(any("账户权益异常" in a for a in report.alerts), report.alerts)

    def test_emergency_channel_does_not_evaluate_with_nan_equity(self) -> None:
        idx = pd.DatetimeIndex([pd.Timestamp("2026-12-15")])
        cache = {"underlying_close": pd.DataFrame({"BTC": [SPOT]}, index=idx), "snapshots": []}
        for equity, spot in ((float("nan"), SPOT), (1.0, float("nan"))):
            cache["underlying_close"].iloc[0, 0] = spot
            with self.subTest(equity=equity, spot=spot):
                plan = emergency_reduce_on_refusal(
                    _CFG, execute=False, rebalancer=None, perp=None, summary={"equity": equity},
                    actual={PUT: -1.0}, cache=cache, decision_date="2026-12-15", reason="test", now=NOW,
                )
                self.assertIsNone(plan)
        # 对照：有效权益 / spot 时照常评估（1 张 Put 压力 83% > 紧急线 75%）
        cache["underlying_close"].iloc[0, 0] = SPOT
        plan = emergency_reduce_on_refusal(
            _CFG, execute=False, rebalancer=None, perp=None, summary={"equity": 1.0},
            actual={PUT: -1.0}, cache=cache, decision_date="2026-12-15", reason="test", now=NOW,
        )
        self.assertIsNotNone(plan)
        self.assertTrue(plan.breached)


class B10CoverageReductionExemptionTest(unittest.TestCase):
    """审计样例：短 Put 1 张 + 空永续 -8500（满覆盖），权益 0.25，模拟 MM 不可得。"""

    CURRENT: ClassVar[dict[str, float]] = {_DIV_PUT: -1.0, PERP_COL: _COVER}

    @staticmethod
    def _unavailable(positions):
        return None

    def _target(self, ratio: float) -> dict[str, float]:
        target = {_DIV_PUT: -1.0}
        if ratio > 0:
            target[PERP_COL] = round(_COVER * ratio)
        return target

    def test_premise_stress_falls_when_cover_cut_to_60pct(self) -> None:
        cfg = {"margin": dict(_LIMITS)}
        cur, tgt = _stress(cfg, self.CURRENT), _stress(cfg, self._target(0.6))
        self.assertAlmostEqual(cur, 0.457324, places=5)
        self.assertAlmostEqual(tgt, 0.299114, places=5)
        self.assertGreater(tgt / 0.25, 0.75, "目标压力仍超紧急线（审计 119.65%）")

    def test_cover_reduction_never_exempt_at_four_points(self) -> None:
        for ratio in (1.0, 0.8, 0.6, 0.0):
            with self.subTest(cover=ratio):
                self.assertFalse(
                    _div_gate(current=self.CURRENT, target=self._target(ratio), equity=0.25, mm_fn=self._unavailable),
                    "覆盖下降的目标不得按纯降风险越限放行",
                )
                # MM 可得且不升也不豁免：覆盖约束独立于风险度量
                self.assertFalse(
                    _div_gate(current=self.CURRENT, target=self._target(ratio), equity=0.25, mm_fn=lambda pos: 0.01),
                )

    def test_coverage_preserving_reductions_still_exempt(self) -> None:
        # 买回一半短 Put、同比例减覆盖：未覆盖量不增，仍按降风险越限放行
        target = {_DIV_PUT: -0.5, PERP_COL: _COVER / 2}
        self.assertTrue(_div_gate(current=self.CURRENT, target=target, equity=0.25 / 4, mm_fn=self._unavailable))
        # 多余覆盖的削减（半张 Put 持整张覆盖 → 半张覆盖）
        current = {_DIV_PUT: -0.5, PERP_COL: _COVER}
        self.assertTrue(_div_gate(current=current, target=target, equity=0.25 / 4, mm_fn=self._unavailable))

    def test_allow_naked_puts_has_no_cover_floor(self) -> None:
        cfg = {"margin": dict(_LIMITS), "wheel": {"allow_naked_puts": True}}
        self.assertTrue(
            _div_gate(current=self.CURRENT, target=self._target(0.6), equity=0.25, mm_fn=self._unavailable, cfg=cfg),
            "允许裸 Put 时不设覆盖下限，只按压力度量判断（模型压力下降）",
        )


class B11RejectedBuybackAlertTest(unittest.TestCase):
    def test_rejected_buybacks_extracts_short_reductions_only(self) -> None:
        from run_trade.executor import _rejected_buybacks

        actual = {PUT: -1.0, "BTC-25DEC26-80000-P": -0.5, "BTC-25DEC26-60000-P": 0.3, PERP_COL: -8500.0}
        target = {PUT: -0.4, "BTC-25DEC26-80000-P": -0.5, "BTC-25DEC26-95000-P": -1.0}
        self.assertEqual(_rejected_buybacks(actual, target), {PUT: 0.6})
        self.assertEqual(_rejected_buybacks(actual, {PUT: 0.2}), {PUT: 1.0, "BTC-25DEC26-80000-P": 0.5})
        self.assertEqual(_rejected_buybacks(None, target), {})

    def test_run_strategy_alerts_when_gate_rejects_target_with_buyback(self) -> None:
        from unittest.mock import MagicMock, patch

        from run_trade.executor import run_strategy

        idx = pd.DatetimeIndex([pd.Timestamp("2026-12-15")])
        cache = {"underlying_close": pd.DataFrame({"BTC": [SPOT]}, index=idx)}
        actual = {PUT: -1.0}
        target = {"BTC-25DEC26-95000-P": -2.0}  # 买回旧短腿 + 开更大的新短腿，整体被拒
        cfg = {"data": {}, "execution": {}, "account": {}, "margin": dict(_CFG["margin"])}
        for gate in ("pre", "post"):
            perp = MagicMock(symbol="BTC-PERPETUAL")
            perp.get_position.return_value = 0.0
            perp.plan_contracts.return_value = None
            rebalancer = MagicMock()
            rebalancer.plan_rebalance.return_value = MagicMock(
                orders=[], messages=[], current_positions=dict(actual), equity_btc=1.0,
            )
            with (
                self.subTest(gate=gate),
                patch("run_trade.executor._prepare_live_context", return_value=(rebalancer, perp, {"equity": 1.0}, actual)),
                patch("run_trade.executor.run_step1", return_value=cache),
                patch("run_trade.executor.decision_time_check", return_value=None),
                patch("run_trade.executor._resolve_strategy_target", return_value=(target, "short_put", "normal", None)),
                patch("run_trade.executor._projected_margin_allowed", return_value=gate == "post"),
                patch("run_trade.executor._post_plan_risk_allowed", return_value=False),
                patch("run_trade.executor._warn_if_unreduced_above_emergency"),
                patch("run_trade.executor._execute_live_target") as execute,
                self.assertLogs("run_trade.executor", level="ERROR") as logs,
            ):
                self.assertEqual(run_strategy(cfg, execute=True), 1)
                execute.assert_not_called()
            self.assertTrue(any("可独立执行的旧短腿买回" in line and PUT in line for line in logs.output), logs.output)


class SpotGateTest(unittest.TestCase):
    PUT = "BTC-20270625-100000-P"

    def test_naked_put_requires_valid_spot(self) -> None:
        kwargs = {"simulate_reply": {"maintenance_margin": 0.01}, "target": {self.PUT: -1.0}}
        self.assertFalse(_gate(**kwargs, spot=100_000.0))
        for spot in (None, 0.0, -5.0, float("nan"), float("inf"), -float("inf")):
            with self.subTest(spot=spot):
                self.assertFalse(_gate(**kwargs, spot=spot))
                self.assertTrue(_gate(**kwargs, spot=spot, execute=False))

    def test_missing_summary_only_allowed_in_plan(self) -> None:
        for execute in (False, True):
            with self.subTest(execute=execute), self.assertLogs("run_trade.margin_gate", level="WARNING") as logs:
                allowed = _projected_margin_allowed(
                    _CFG, execute=execute, rebalancer=_MmRest({"maintenance_margin": 0.01}),
                    perp=_Perp(), summary=None, target={self.PUT: -1.0}, current={},
                    regime="normal", spot=100_000.0, now=NOW,
                )
                self.assertEqual(allowed, not execute)
                self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
                self.assertIn("账户摘要缺失，无法评估", logs.output[0])
                self.assertEqual("拒绝执行" in logs.output[0], execute)

    def test_account_unavailable_spot_preserves_exchange_mm(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from run_trade.cli import show_account

        state = SimpleNamespace(desired_positions={self.PUT: -1.0}, strategy=None)
        with (
            patch("run_trade.cli.LiveExecutionState.load", return_value=state),
            patch("run_trade.cli.OptionsRebalancer") as reb,
            patch("run_trade.cli.PerpExecutor") as perp,
        ):
            reb.return_value.currency = "BTC"
            reb.return_value.rest = _MmRest({"maintenance_margin": 0.01})
            reb.return_value.get_account_summary.return_value = {"equity": 1.0, "maintenance_margin": 0.02}
            perp.return_value.get_position.return_value = 0.0
            perp.return_value.fetch_spec_from_api.return_value = _Perp().spec
            for spot in (None, 0.0, -5.0, float("nan"), float("inf"), -float("inf")):
                perp.return_value._limit_price.return_value = spot
                with self.subTest(spot=spot):
                    with self.assertLogs("run_trade.cli", level="INFO") as logs:
                        show_account(_CFG)
                    output = "\n".join(logs.output)
                    self.assertIn("压力损失 不可用（缺有效价格）", output)
                    self.assertNotIn("压力损失: 0.000000 BTC", output)
                    self.assertIn("目标组合交易所 MM: 0.010000 BTC", output)


if __name__ == "__main__":
    unittest.main()
