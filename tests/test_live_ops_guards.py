"""实盘运维护栏（硬伤审查 #10）：主网显式确认 + 只读风控巡检。"""

from __future__ import annotations

import io
import unittest
from datetime import UTC, datetime

import pandas as pd

from config.loader import load_config
from execution.live_state import LiveExecutionState
from execution.strategy_state import strategy_to_dict
from models.symbols import OptionQuote
from run_trade.cli import confirm_mainnet
from run_trade.monitor import ALERT_EXIT_CODE, evaluate_monitor
from strategy.wheel import ShortLeg, WheelPhase, WheelState


class _Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool):
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


MAINNET = {"testnet": False, "host": "https://www.deribit.com"}


class MainnetConfirmTest(unittest.TestCase):
    def test_testnet_needs_no_confirmation(self) -> None:
        self.assertTrue(confirm_mainnet({"testnet": True}, assume_yes=False, stdin=_Stdin("", tty=False)))

    def test_non_interactive_mainnet_requires_flag(self) -> None:
        self.assertFalse(confirm_mainnet(MAINNET, assume_yes=False, stdin=_Stdin("", tty=False)))
        self.assertTrue(confirm_mainnet(MAINNET, assume_yes=True, stdin=_Stdin("", tty=False)))

    def test_interactive_mainnet_requires_typed_word(self) -> None:
        self.assertTrue(confirm_mainnet(MAINNET, assume_yes=False, stdin=_Stdin("MAINNET\n", tty=True)))
        for answer in ("y\n", "yes\n", "mainnet\n", "\n"):
            self.assertFalse(confirm_mainnet(MAINNET, assume_yes=False, stdin=_Stdin(answer, tty=True)))


SYM = "BTC-261218-90000-P"
NOW = pd.Timestamp("2026-12-10 12:00", tz="UTC")


def _live(status: str = "confirmed", decision_date: str = "2026-12-10", contracts: float = 0.3) -> LiveExecutionState:
    quote = OptionQuote(
        SYM, "BTC", "20261218", 90_000, "P", mark_price=0.01, mark_iv=0.6, delta=-0.25,
        index_price=100_000, timestamp=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
    )
    st = WheelState(phase=WheelPhase.SHORT_PUT, shorts=[ShortLeg(quote, 0.01, "weekly", "P", contracts)])
    return LiveExecutionState(
        decision_date=decision_date, status=status,
        desired_positions={SYM: -contracts}, actual_positions={SYM: -contracts},
        strategy=strategy_to_dict(st, {}),
    )


class MonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()

    def _eval(self, **overrides):
        kwargs = dict(
            summary={"equity": 1.0, "maintenance_margin": 0.05},
            actual={SYM: -0.3},
            live_state=_live(),
            spot=100_000.0,
            open_orders=0,
            now=NOW,
        )
        kwargs.update(overrides)
        return evaluate_monitor(self.cfg, **kwargs)

    def test_healthy_account_has_no_alerts(self) -> None:
        report = self._eval()
        self.assertEqual(report.alerts, [], report.alerts)
        self.assertEqual(report.exit_code, 0)

    def test_stress_uses_worse_of_partial_and_committed_positions(self) -> None:
        for book, actual in [(0.1, 1.0), (1.0, 0.1)]:
            report = self._eval(spot=60_000, live_state=_live("partial", contracts=book), actual={SYM: -actual})
            self.assertTrue(any("紧急减仓线" in a for a in report.alerts), report.alerts)

    def test_missing_index_alerts_even_without_state(self) -> None:
        for spot in (0, -1, float("nan"), float("inf")):
            report = self._eval(spot=spot, actual={}, live_state=None)
            self.assertTrue(any("无法取得指数价" in a for a in report.alerts))

    def test_exchange_mm_breach_alerts(self) -> None:
        report = self._eval(summary={"equity": 1.0, "maintenance_margin": 0.8})
        self.assertEqual(report.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("维持保证金" in a for a in report.alerts))

    def test_crash_pushes_stress_over_emergency_line(self) -> None:
        # 同样 0.3 张：现价 100k 时压力损失正常；崩到 60k 后按当前价重算越过紧急线
        self.assertEqual(self._eval().alerts, [])
        report = self._eval(spot=60_000.0, live_state=_live(contracts=1.0), actual={SYM: -1.0})
        self.assertTrue(any("紧急减仓线" in a for a in report.alerts), report.alerts)

    def test_position_mismatch_partial_and_open_orders_alert(self) -> None:
        self.assertTrue(any("不一致" in a for a in self._eval(actual={SYM: -1.0}).alerts))
        self.assertTrue(any("partial" in a for a in self._eval(live_state=_live(status="partial")).alerts))
        self.assertTrue(any("挂单" in a for a in self._eval(open_orders=2).alerts))

    def test_missed_daily_run_alerts(self) -> None:
        report = self._eval(live_state=_live(decision_date="2026-12-09"))
        self.assertTrue(any("尚无成功决策" in a for a in report.alerts), report.alerts)
        # 决策时刻 + 1h 宽限期之前不告警
        early = self._eval(live_state=_live(decision_date="2026-12-09"), now=pd.Timestamp("2026-12-10 09:30", tz="UTC"))
        self.assertFalse(any("尚无成功决策" in a for a in early.alerts))

    def test_execution_in_flight_downgrades_transient_alerts(self) -> None:
        """巡检与 --execute 重叠：挂单 / 仓位不一致是执行途中的过渡态，不误报。"""
        report = self._eval(open_orders=1, actual={SYM: -1.0}, execution_running_seconds=120.0)
        self.assertEqual(report.alerts, [], report.alerts)
        self.assertTrue(any("实盘执行进行中" in line for line in report.info))
        # 保证金告警不受豁免
        report = self._eval(summary={"equity": 1.0, "maintenance_margin": 0.8},
                            execution_running_seconds=120.0)
        self.assertTrue(any("维持保证金" in a for a in report.alerts))

    def test_stuck_execution_alerts_and_stops_exempting(self) -> None:
        report = self._eval(open_orders=1, execution_running_seconds=3_600.0)
        self.assertTrue(any("持锁" in a for a in report.alerts), report.alerts)
        self.assertTrue(any("挂单" in a for a in report.alerts), report.alerts)

    def test_lock_age_probe_sees_holder_without_taking_lock(self) -> None:
        import tempfile
        from pathlib import Path

        from execution.lock import live_execution_lock, live_execution_lock_age

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "live.lock"
            self.assertIsNone(live_execution_lock_age(path))
            with live_execution_lock(path):
                age = live_execution_lock_age(path)
                self.assertIsNotNone(age)
                self.assertLess(age, 60.0)
            self.assertIsNone(live_execution_lock_age(path))
            with live_execution_lock(path):  # 探测不残留锁
                pass

    def test_positions_without_local_state_alert(self) -> None:
        report = self._eval(live_state=None)
        self.assertTrue(any("adopt-state" in a for a in report.alerts))

    def test_settled_shorts_excluded_from_stress_loss(self) -> None:
        """已过交割时刻（08:00 UTC）的短腿不计入压力损失，空仓时应为 0 且不误报紧急线。"""
        # SYM 到期日 2026-12-18 08:00 UTC；12-18 07:59 仍计入，08:00 及之后归零
        before_expiry = self._eval(
            live_state=_live(decision_date="2026-12-18", contracts=1.0),
            actual={SYM: -1.0},
            spot=60_000.0,
            now=pd.Timestamp("2026-12-18 07:59", tz="UTC"),
        )
        self.assertTrue(any("紧急减仓线" in a for a in before_expiry.alerts), before_expiry.alerts)

        at_expiry = self._eval(
            live_state=_live(decision_date="2026-12-18", contracts=1.0),
            actual={},
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            spot=60_000.0,
            now=pd.Timestamp("2026-12-18 08:00", tz="UTC"),
        )
        self.assertEqual(at_expiry.alerts, [], at_expiry.alerts)
        self.assertTrue(any("压力损失 0.000000 BTC = 0.0%" in line for line in at_expiry.info), at_expiry.info)

        # 跨日空仓（如 12-10 合约在 12-13 巡检）：仅报今日漏跑，不计旧腿压力损失
        after_expiry = self._eval(
            live_state=_live(decision_date="2026-12-10", contracts=1.0),
            actual={},
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            spot=60_000.0,
            now=pd.Timestamp("2026-12-20 12:00", tz="UTC"),
        )
        self.assertFalse(any("紧急减仓线" in a for a in after_expiry.alerts), after_expiry.alerts)
        self.assertTrue(any("压力损失 0.000000 BTC = 0.0%" in line for line in after_expiry.info), after_expiry.info)

    def test_settled_wing_does_not_offset_active_short_stress(self) -> None:
        """已交割保护翼不得继续抵扣未到期短腿的压力损失。"""
        active_put = OptionQuote(
            "BTC-261225-90000-P", "BTC", "20261225", 90_000, "P", mark_price=0.02, mark_iv=0.6,
            delta=-0.25, index_price=100_000, timestamp=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        )
        expired_wing = OptionQuote(
            "BTC-261218-80000-P", "BTC", "20261218", 80_000, "P", mark_price=0.005, mark_iv=0.7,
            delta=-0.08, index_price=100_000, timestamp=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        )
        st = WheelState(phase=WheelPhase.SHORT_PUT, shorts=[ShortLeg(active_put, 0.02, "weekly", "P", 1.0)])
        with_expired_wing = LiveExecutionState(
            decision_date="2026-12-19", status="confirmed",
            desired_positions={active_put.raw_symbol: -1.0, expired_wing.raw_symbol: 1.0},
            actual_positions={active_put.raw_symbol: -1.0},
            strategy=strategy_to_dict(st, {"P": (expired_wing, 1.0)}),
        )
        without_wing = LiveExecutionState(
            decision_date="2026-12-19", status="confirmed",
            desired_positions={active_put.raw_symbol: -1.0},
            actual_positions={active_put.raw_symbol: -1.0},
            strategy=strategy_to_dict(st, {}),
        )
        now = pd.Timestamp("2026-12-19 12:00", tz="UTC")
        r_expired = self._eval(
            live_state=with_expired_wing, actual={active_put.raw_symbol: -1.0}, spot=70_000.0, now=now,
        )
        r_plain = self._eval(
            live_state=without_wing, actual={active_put.raw_symbol: -1.0}, spot=70_000.0, now=now,
        )
        stress_expired = [line for line in r_expired.info if "压力损失" in line]
        stress_plain = [line for line in r_plain.info if "压力损失" in line]
        self.assertEqual(stress_expired, stress_plain)

    def test_adopt_state_empty_strategy_estimates_stress_from_actual_positions(self) -> None:
        """--adopt-state 当天 strategy 为空时，仍须按交易所实际仓位估算压力损失并触发紧急线。"""
        adopted_small = LiveExecutionState(
            decision_date="2026-12-10",
            status="confirmed",
            desired_positions={SYM: -0.3},
            actual_positions={SYM: -0.3},
            phase="adopted",
            strategy=None,
        )
        healthy = self._eval(live_state=adopted_small, actual={SYM: -0.3}, spot=100_000.0)
        # 审计 B-17：12:00 已过决策时刻 + 1h，仅有当日采纳记录 = 尚无策略决策，单独告警；此外不得有告警。
        self.assertEqual(
            [a for a in healthy.alerts if "仅有 --adopt-state 采纳记录" not in a], [], healthy.alerts,
        )
        self.assertEqual(len(healthy.alerts), 1, healthy.alerts)
        self.assertTrue(
            any("压力损失（按交易所仓位估算）" in line and "0.000000 BTC" not in line for line in healthy.info),
            healthy.info,
        )

        # 交易所 MM 很低（5%）但崩盘后短腿压力损失越过 75% 紧急减仓线 → 必须告警
        adopted_heavy = LiveExecutionState(
            decision_date="2026-12-10",
            status="confirmed",
            desired_positions={SYM: -1.0},
            actual_positions={SYM: -1.0},
            phase="adopted",
            strategy=None,
        )
        breached = self._eval(
            live_state=adopted_heavy,
            actual={SYM: -1.0},
            summary={"equity": 1.0, "maintenance_margin": 0.05},
            spot=60_000.0,
        )
        self.assertEqual(breached.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("紧急减仓线" in a for a in breached.alerts), breached.alerts)

    def test_adopt_state_stress_respects_wings_perp_and_settled_options(self) -> None:
        """无 strategy 时按实仓估算压力：计入保护翼抵扣、Perp 敞口，并剔除已交割合约。"""
        from models.instruments import PERP_COL

        wing_sym = "BTC-261225-75000-P"
        adopted_naked = LiveExecutionState(
            decision_date="2026-12-10", status="confirmed",
            desired_positions={SYM: -1.0}, actual_positions={SYM: -1.0},
            phase="adopted", strategy=None,
        )
        adopted_hedged = LiveExecutionState(
            decision_date="2026-12-10", status="confirmed",
            desired_positions={SYM: -1.0, wing_sym: 1.0},
            actual_positions={SYM: -1.0, wing_sym: 1.0},
            phase="adopted", strategy=None,
        )
        r_naked = self._eval(live_state=adopted_naked, actual={SYM: -1.0}, spot=80_000.0)
        r_hedged = self._eval(live_state=adopted_hedged, actual={SYM: -1.0, wing_sym: 1.0}, spot=80_000.0)

        def _extract_stress_btc(report) -> float:
            for line in report.info:
                if "压力损失" in line:
                    # "... 0.123456 BTC = ..."
                    return float(line.split(" BTC")[0].split()[-1])
            raise AssertionError(f"missing stress line in {report.info}")

        self.assertLess(_extract_stress_btc(r_hedged), _extract_stress_btc(r_naked))

        # 多头 Perp（崩盘亏损）在无 strategy 时也能触发压力损失估算与告警
        adopted_perp = LiveExecutionState(
            decision_date="2026-12-10", status="confirmed",
            desired_positions={PERP_COL: 20_000.0},
            actual_positions={PERP_COL: 20_000.0},
            phase="adopted", strategy=None,
        )
        r_perp = self._eval(live_state=adopted_perp, actual={PERP_COL: 20_000.0}, spot=100_000.0)
        self.assertGreater(_extract_stress_btc(r_perp), 0.0)
        self.assertTrue(any("紧急减仓线" in a for a in r_perp.alerts), r_perp.alerts)

        # 已过交割时刻的合约不计压力损失
        r_settled = self._eval(
            live_state=LiveExecutionState(
                decision_date="2026-12-18", status="confirmed",
                desired_positions={SYM: -1.0}, actual_positions={SYM: -1.0},
                phase="adopted", strategy=None,
            ),
            actual={SYM: -1.0},
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            spot=60_000.0,
            now=pd.Timestamp("2026-12-18 08:00", tz="UTC"),
        )
        self.assertEqual(_extract_stress_btc(r_settled), 0.0)

    def test_no_local_state_with_dangerous_positions_also_alerts_stress(self) -> None:
        """无本地状态且交易所存在高风险仓位时，同时提示 adopt-state 与压力损失超紧急线。"""
        report = self._eval(live_state=None, actual={SYM: -1.0}, spot=60_000.0)
        self.assertTrue(any("adopt-state" in a for a in report.alerts), report.alerts)
        self.assertTrue(any("紧急减仓线" in a for a in report.alerts), report.alerts)

    def test_run_monitor_fetches_live_ticker_when_strategy_empty_and_falls_back(self) -> None:
        """run_monitor 在 strategy 为空时优先拉取 ticker 估值，ticker 失败则无缝回退 BS 估算。"""
        from unittest.mock import MagicMock, patch

        from run_trade.monitor import run_monitor

        adopted = LiveExecutionState(
            decision_date="2026-12-10", status="confirmed",
            desired_positions={SYM: -1.0}, actual_positions={SYM: -1.0},
            phase="adopted", strategy=None,
        )
        fake_rebalancer = MagicMock()
        fake_rebalancer.get_account_summary.return_value = {"equity": 1.0, "maintenance_margin": 0.05}
        fake_rebalancer.get_open_orders.return_value = []
        fake_rebalancer.rest.private_get.return_value = []
        fake_perp = MagicMock()
        fake_perp.symbol = "BTC-PERPETUAL"

        def public_get_ok(method, params):
            if method == "public/get_index_price":
                return {"index_price": 60_000.0}
            if method == "public/ticker":
                return {"mark_price": 0.55, "mark_iv": 95.0, "greeks": {"delta": -0.85}, "index_price": 60_000.0}
            return {}

        fake_rebalancer.rest.public_get.side_effect = public_get_ok
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=fake_rebalancer),
            patch("deribit.perp.PerpExecutor", return_value=fake_perp),
            patch("run_trade.session._actual_positions", return_value={SYM: -1.0}),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.monitor.LiveExecutionState.load", return_value=adopted),
        ):
            rc_live = run_monitor(self.cfg, now=NOW)
        self.assertEqual(rc_live, ALERT_EXIT_CODE)

        # ticker 报错时仍回退 BS 估算并告警，不崩溃
        def public_get_ticker_fail(method, params):
            if method == "public/get_index_price":
                return {"index_price": 60_000.0}
            raise RuntimeError("ticker unavailable")

        fake_rebalancer.rest.public_get.side_effect = public_get_ticker_fail
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=fake_rebalancer),
            patch("deribit.perp.PerpExecutor", return_value=fake_perp),
            patch("run_trade.session._actual_positions", return_value={SYM: -1.0}),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.monitor.LiveExecutionState.load", return_value=adopted),
        ):
            rc_fallback = run_monitor(self.cfg, now=NOW)
        self.assertEqual(rc_fallback, ALERT_EXIT_CODE)


class _FakeResp:
    def __init__(self, status_code: int = 200, body: dict | None = None):
        self.status_code = status_code
        self._body = body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        if self._body is None:
            raise ValueError("not json")
        return self._body


class MonitorWebhookAlertTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()
        self.cfg["deribit"]["testnet"] = True

    def _alert_report(self):
        from run_trade.monitor import MonitorReport

        return MonitorReport(
            alerts=["交易所维持保证金 80.0% 超上限 50%"],
            info=["交易所 MM 0.800000 BTC = 80.0% 权益（上限 50%）"],
        )

    def test_unconfigured_webhook_is_noop(self) -> None:
        from run_trade.alerts import send_monitor_alert

        calls = []
        sent = send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=lambda *a, **kw: calls.append((a, kw)))
        self.assertFalse(sent)
        self.assertEqual(calls, [])

    def test_healthy_report_never_triggers_webhook(self) -> None:
        from run_trade.alerts import send_monitor_alert
        from run_trade.monitor import MonitorReport

        self.cfg["monitor"]["webhook_url"] = "https://hooks.example.com/cot-alert"
        calls = []
        sent = send_monitor_alert(self.cfg, MonitorReport(info=["正常"]), now=NOW, post=lambda *a, **kw: calls.append((a, kw)))
        self.assertFalse(sent)
        self.assertEqual(calls, [])

    def test_generic_webhook_payload(self) -> None:
        from run_trade.alerts import send_monitor_alert

        self.cfg["monitor"]["webhook_url"] = "https://hooks.example.com/alert/secret-path"
        captured = {}

        def fake_post(url, *, json, timeout):
            captured["url"] = url
            captured["json"] = json
            captured["timeout"] = timeout
            return _FakeResp(200, {"ok": True})

        sent = send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=fake_post)
        self.assertTrue(sent)
        self.assertEqual(captured["url"], "https://hooks.example.com/alert/secret-path")
        self.assertEqual(captured["timeout"], 10.0)
        self.assertEqual(captured["json"]["env"], "testnet")
        self.assertEqual(captured["json"]["title"], "[cot][TESTNET] Monitor Alert (1)")
        self.assertEqual(captured["json"]["alerts"], ["交易所维持保证金 80.0% 超上限 50%"])
        self.assertIn("交易所维持保证金 80.0%", captured["json"]["text"])

    def test_feishu_webhook_auto_detect_signature_and_app_error(self) -> None:
        import base64
        import hashlib
        import hmac

        from run_trade.alerts import build_webhook_payload, detect_webhook_format, send_monitor_alert

        url = "https://open.feishu.cn/open-apis/bot/v2/hook/FAKE-HOOK-ID"
        self.assertEqual(detect_webhook_format(url, "auto"), "feishu")
        payload = build_webhook_payload(
            "feishu",
            title="T",
            text="hello",
            env_label="TESTNET",
            alerts=["a"],
            info=[],
            now=NOW,
            feishu_secret="my-secret",
            feishu_timestamp=1700000000,
            url=url,
        )
        expected_sign = base64.b64encode(
            hmac.new(b"1700000000\nmy-secret", digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(payload["content"], {"text": "hello"})
        self.assertEqual(payload["timestamp"], "1700000000")
        self.assertEqual(payload["sign"], expected_sign)

        # HTTP 200 但业务 code != 0 → 识别为失败且不抛异常
        self.cfg["monitor"]["webhook_url"] = url
        self.cfg["monitor"]["feishu_secret"] = "my-secret"
        sent = send_monitor_alert(
            self.cfg,
            self._alert_report(),
            now=NOW,
            post=lambda *a, **kw: _FakeResp(200, {"code": 19021, "msg": "sign match fail"}),
        )
        self.assertFalse(sent)

    def test_telegram_webhook_auto_detect_and_chat_id(self) -> None:
        from run_trade.alerts import detect_webhook_format, send_monitor_alert

        url = "https://api.telegram.org/botFAKE_TOKEN_123/sendMessage"
        self.assertEqual(detect_webhook_format(url, "auto"), "telegram")
        self.cfg["monitor"]["webhook_url"] = url

        # 缺 chat_id 时安全失败，不抛异常、不发 HTTP
        calls = []
        self.assertFalse(send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=lambda *a, **kw: calls.append(a)))
        self.assertEqual(calls, [])

        # 配了 telegram_chat_id 后正常发送
        self.cfg["monitor"]["telegram_chat_id"] = "-100123456"
        captured = {}

        def fake_post(u, *, json, timeout):
            captured["json"] = json
            return _FakeResp(200, {"ok": True})

        self.assertTrue(send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=fake_post))
        self.assertEqual(captured["json"]["chat_id"], "-100123456")
        self.assertIn("Monitor Alert", captured["json"]["text"])

        # ok: false 判失败
        self.assertFalse(
            send_monitor_alert(
                self.cfg,
                self._alert_report(),
                now=NOW,
                post=lambda *a, **kw: _FakeResp(200, {"ok": False, "description": "chat not found"}),
            )
        )

    def test_webhook_retries_then_stops_on_success(self) -> None:
        from unittest.mock import Mock, patch

        import requests

        from run_trade.alerts import send_monitor_alert

        self.cfg["monitor"]["webhook_url"] = "https://hooks.invalid/secret-path"
        for failures in ([requests.Timeout("secret-path")], [_FakeResp(429), _FakeResp(503)]):
            post = Mock(side_effect=[*failures, _FakeResp()])
            with (
                self.subTest(attempts=len(failures) + 1),
                patch("run_trade.alerts.time.sleep") as sleep,
                self.assertLogs("run_trade.alerts", level="WARNING") as logs,
            ):
                self.assertTrue(send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=post))
                self.assertEqual(post.call_count, len(failures) + 1)
                self.assertEqual([c.args for c in sleep.call_args_list], [(1,), (2,)][:len(failures)])
                self.assertTrue(all(c == post.call_args_list[0] for c in post.call_args_list))
                self.assertNotIn("secret-path", str(logs.output))

    def test_test_alert_only_sends_fixed_message_and_reports_delivery(self) -> None:
        from unittest.mock import patch

        from run_trade.cli import main

        url = "https://hooks.invalid/secret-path"
        for endpoint, status, rc, attempts in [(url, 200, 0, 1), (url, 503, 1, 3), ("", 200, 1, 0)]:
            self.cfg["monitor"]["webhook_url"] = endpoint
            with (
                self.subTest(status=status, attempts=attempts),
                patch("sys.argv", ["cot", "--monitor", "--test-alert"]),
                patch("run_trade.cli.ensure_output_dirs"),
                patch("run_trade.cli.log_setup"),
                patch("run_trade.cli.load_config", return_value=self.cfg),
                patch("run_trade.cli.run_monitor") as monitor,
                patch("run_trade.monitor._record_monitor_heartbeat") as heartbeat,
                patch("run_trade.alerts.time.sleep") as sleep,
                patch("run_trade.alerts.requests.post", return_value=_FakeResp(status)) as post,
            ):
                self.assertEqual(main(), rc)
                monitor.assert_not_called()
                heartbeat.assert_not_called()
                self.assertEqual(post.call_count, attempts)
                self.assertEqual(sleep.call_count, max(0, attempts - 1))
                if attempts:
                    payload = post.call_args.kwargs["json"]
                    self.assertEqual(payload["alerts"], ["[TEST] 测试告警，未执行风险巡检"])
                    self.assertTrue(payload["title"].startswith("[TEST] "))
                    self.assertEqual(payload["text"].splitlines()[0], payload["title"])
                    self.assertEqual(payload["info"], [])

    def test_test_alert_requires_monitor_before_loading_config(self) -> None:
        from unittest.mock import patch

        from run_trade.cli import main

        with (
            patch("sys.argv", ["cot", "--execute", "--test-alert"]),
            patch("run_trade.cli.ensure_output_dirs"),
            patch("run_trade.cli.log_setup"),
            patch("run_trade.cli.load_config") as load,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--test-alert 仅适用于 --monitor", stderr.getvalue())
        load.assert_not_called()

    def test_webhook_failure_redacts_secrets_from_logs(self) -> None:
        from run_trade.alerts import send_monitor_alert

        secret_url = "https://api.telegram.org/botSUPER_SECRET_TOKEN/sendMessage"
        self.cfg["monitor"]["webhook_url"] = secret_url
        self.cfg["monitor"]["telegram_chat_id"] = "42"

        def failing_post(url, *, json, timeout):
            raise RuntimeError(f"connection failed for {url}")

        with self.assertLogs("run_trade.alerts", level="ERROR") as logs:
            sent = send_monitor_alert(self.cfg, self._alert_report(), now=NOW, post=failing_post)
        self.assertFalse(sent)
        joined = "\n".join(logs.output)
        self.assertNotIn("SUPER_SECRET_TOKEN", joined)
        self.assertIn("https://api.telegram.org/***", joined)

    def test_env_vars_override_monitor_webhook_config(self) -> None:
        import os
        from unittest.mock import patch

        env = {
            "COT_ALERT_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/ENV-HOOK",
            "COT_ALERT_WEBHOOK_FORMAT": "feishu",
            "COT_TELEGRAM_CHAT_ID": "999",
            "COT_FEISHU_WEBHOOK_SECRET": "env-secret",
        }
        with patch.dict(os.environ, env, clear=False):
            cfg = load_config()
        self.assertEqual(cfg["monitor"]["webhook_url"], env["COT_ALERT_WEBHOOK_URL"])
        self.assertEqual(cfg["monitor"]["webhook_format"], "feishu")
        self.assertEqual(cfg["monitor"]["telegram_chat_id"], "999")
        self.assertEqual(cfg["monitor"]["feishu_secret"], "env-secret")

    def test_run_monitor_dispatches_webhook_and_preserves_exit_code_on_failure(self) -> None:
        from unittest.mock import MagicMock, patch

        from run_trade.monitor import run_monitor

        self.cfg["monitor"]["webhook_url"] = "https://hooks.example.com/alert"
        fake_rebalancer = MagicMock()
        fake_rebalancer.get_account_summary.return_value = {"equity": 1.0, "maintenance_margin": 0.8}
        fake_rebalancer.get_open_orders.return_value = []
        fake_rebalancer.rest.public_get.return_value = {"index_price": 100_000.0}
        fake_rebalancer.rest.private_get.return_value = []
        fake_perp = MagicMock()
        fake_perp.symbol = "BTC-PERPETUAL"

        with (
            patch("deribit.executor.OptionsRebalancer", return_value=fake_rebalancer),
            patch("deribit.perp.PerpExecutor", return_value=fake_perp),
            patch("run_trade.session._actual_positions", return_value={SYM: -0.3}),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.monitor.LiveExecutionState.load", return_value=_live()),
            patch("run_trade.alerts.time.sleep") as sleep,
            patch("run_trade.alerts.requests.post", side_effect=RuntimeError("network down")) as mock_post,
        ):
            rc = run_monitor(self.cfg, now=NOW)
        self.assertEqual(rc, ALERT_EXIT_CODE)
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual([c.args for c in sleep.call_args_list], [(1,), (2,)])


if __name__ == "__main__":
    unittest.main()
