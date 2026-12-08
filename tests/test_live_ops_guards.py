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


if __name__ == "__main__":
    unittest.main()
