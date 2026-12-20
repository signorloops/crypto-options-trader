"""审计 B-01..B-04 专项回归测试（全离线/模拟，不触碰主网或私有接口）。

- B-01: 紧急买回后持久化独立待人工核对标志，明确 --adopt-state 后才解除；覆盖全平、
  回到旧记录、调度脚本自动重试不得重新开仓。
- B-02: 内容非法时紧急记账不得覆盖唯一可用 .bak，审计/成交另存独立追加 JSONL 日志；
  覆盖零成交、部分成交、坏记账字段下原两份文件不变且事件可恢复。
- B-03: load 内容校验补齐嵌套损坏（日期、成交方向、数量/价格/费用有限性、ledger 元素、
  腿字段、旧版显式迁移与非法版本拒绝）。
- B-04: 一档差额用整数档比较（0.0999... 不跳过一档）、阈值为 0 时区分 QTY_EPS 数值容差、触发失配与达到最小可执行量产单、
  保护腿向下量化后重建实际可达组合再校验覆盖与压力。
"""

from __future__ import annotations

import json
import math
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from conftest import FakeDeribitRest, make_rebalancer

from deribit.orders_common import OrderPlan, RebalanceResult
from deribit.perp import PerpExecutor
from deribit.planner import achievable_positions
from execution.fills import option_fill_cashflow
from execution.live_state import (
    LiveExecutionState,
    StateContentError,
    load_emergency_events,
    positions_match,
    unacknowledged_emergency_events,
)
from execution.strategy_state import strategy_to_dict
from models.instruments import PERP_COL, delta_in_steps, reaches_threshold
from models.perp import get_perp_spec
from models.symbols import OptionChainSnapshot, OptionQuote
from run_trade.executor import _resolve_strategy_target, run_strategy
from run_trade.margin_gate import (
    _post_plan_risk_allowed,
    _projected_margin_allowed,
    post_plan_coverage_problems,
)
from run_trade.monitor import ALERT_EXIT_CODE, evaluate_monitor
from run_trade.session import adopt_live_state, persist_emergency_fills
from run_trade.state_errors import StateConsistencyError
from strategy.wheel import ShortLeg, WheelState

D1 = "2027-01-10"
D2 = "2027-01-11"
NOW_D1 = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)
NOW_D2 = datetime(2027, 1, 11, 9, 0, tzinfo=UTC)
SHORT_PUT_1 = "BTC-270129-90000-P"
SHORT_PUT_2 = "BTC-270129-95000-P"
TAIL_PUT = "BTC-270326-60000-P"
SPEC = get_perp_spec("BTC-PERPETUAL")


def _quote(symbol: str, *, mark: float = 0.03, ts: datetime = NOW_D1) -> OptionQuote:
    _, day, strike, kind = symbol.split("-")
    return OptionQuote(
        symbol,
        "BTC",
        "20" + day,
        float(strike),
        kind,
        mark_price=mark,
        mark_iv=0.6,
        delta=-0.25 if kind == "P" else 0.25,
        index_price=100_000.0,
        timestamp=ts,
    )


def _leg(symbol: str, contracts: float, *, entry: float = 0.03) -> ShortLeg:
    q = _quote(symbol, mark=entry)
    return ShortLeg(q, entry, "weekly", q.option_type, contracts)


def _fill(
    symbol: str,
    action: str,
    qty: float,
    price: float,
    oid: str = "o-1",
    fee: float = 0.0,
) -> dict:
    return {
        "instrument": symbol,
        "action": action,
        "order_id": oid,
        "filled_amount": qty,
        "average_price": price,
        "fee": fee,
    }


def _strategy_blob(shorts: list[ShortLeg], *, perp: float = 0.0) -> dict:
    return strategy_to_dict(WheelState(shorts=shorts, perp_contracts=perp), {})


def _valid_payload(**overrides) -> dict:
    payload = asdict(
        LiveExecutionState(
            decision_date=D1,
            status="confirmed",
            desired_positions={SHORT_PUT_1: -1.0},
            actual_positions={SHORT_PUT_1: -1.0},
            order_ids=["o1"],
            fills=[_fill(SHORT_PUT_1, "sell", 1.0, 0.02, "o1")],
            gross_option_cashflow_btc=0.02,
            phase="short_put",
            regime="normal",
            strategy=_strategy_blob([_leg(SHORT_PUT_1, 1.0)]),
            strategy_committed_at="2027-01-10T09:05:00+00:00",
        )
    )
    del payload["recovered_from_backup"]
    payload.update(overrides)
    return payload


def _base_cfg() -> dict:
    return {
        "deribit": {"host": "https://test.invalid", "testnet": True, "currency": "BTC", "perp_symbol": "BTC-PERPETUAL"},
        "perp": {"contract_size_usd": 10, "settle_ccy": "BTC"},
        "account": {"equity_btc": 0.1},
        "margin": {
            "new_risk_limit_calm": 0.35,
            "new_risk_limit_volatile": 0.20,
            "emergency_reduce_limit": 0.75,
            "exchange_mm_limit": 0.50,
            "min_contracts": 0.1,
        },
        "wheel": {"decision_hour_utc": 9, "daily_max_dte": 3, "allow_naked_puts": False},
        "tail": {"enabled": True, "force_hedge_on_short_put": True},
        "execution": {"one_decision_per_day": True, "rebalance_threshold": 0.1},
        "risk": {"strict": True},
        "data": {"source": "deribit"},
    }


class _IsolatedStateMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "execution_state.json"
        self.bak_path = Path(str(self.state_path) + ".bak")
        state_path_patch = patch("execution.live_state.LIVE_STATE_PATH", self.state_path)
        state_path_patch.start()
        self.addCleanup(state_path_patch.stop)


class _MutableBuybackRebalancer:
    """离线可编程 Rebalancer：执行 Phase A 买回并实时更新内存持仓。"""

    def __init__(self, positions: dict[str, float]) -> None:
        self.positions = positions
        self.currency = "BTC"
        self.rest = FakeDeribitRest()
        self.executed_orders: list[OrderPlan] = []
        self._seq = 0

    def plan_rebalance(self, target: dict[str, float]) -> RebalanceResult:
        orders: list[OrderPlan] = []
        for sym in sorted(set(self.positions) | set(target)):
            cur = float(self.positions.get(sym, 0.0))
            tgt = float(target.get(sym, 0.0))
            diff = tgt - cur
            if abs(diff) < 1e-9:
                continue
            if diff > 0 and cur < 0:
                amt = min(diff, -cur)
                orders.append(
                    OrderPlan(
                        instrument=sym,
                        action="buy",
                        amount=amt,
                        order_type="limit",
                        limit_price=0.031,
                        reduce_only=True,
                        phase="A",
                    )
                )
        return RebalanceResult(
            currency="BTC",
            equity_btc=0.1,
            target_positions=dict(target),
            current_positions=dict(self.positions),
            orders=orders,
        )

    def execute_rebalance(self, target: dict[str, float], *, valuation_date: str, plan: RebalanceResult, **_kw):
        for order in plan.orders:
            self._seq += 1
            self.executed_orders.append(order)
            delta = order.amount if order.action == "buy" else -order.amount
            new_qty = self.positions.get(order.instrument, 0.0) + delta
            if abs(new_qty) <= 1e-9:
                self.positions.pop(order.instrument, None)
            else:
                self.positions[order.instrument] = new_qty
            oid = f"em-{self._seq}"
            plan.confirmed_order_ids.append(oid)
            plan.confirmed_orders.append(_fill(order.instrument, order.action, order.amount, 0.03, oid))
        plan.executed = True
        return plan

    def get_open_orders(self):
        return []


class _DummyPerp:
    symbol = "BTC-PERPETUAL"
    spec = SPEC

    def get_position(self) -> float:
        return 0.0


# ---------------------------------------------------------------------------
# B-01：紧急买回后持久化独立待人工核对标志
# ---------------------------------------------------------------------------


class AuditB01EmergencyManualReviewTest(_IsolatedStateMixin, unittest.TestCase):
    def _cache(self, decision_date: str = D1) -> dict:
        ts = NOW_D1 if decision_date == D1 else NOW_D2
        snap = OptionChainSnapshot(
            "sim", "BTC", ts,
            [_quote(SHORT_PUT_1, mark=0.02, ts=ts), _quote(SHORT_PUT_2, mark=0.05, ts=ts)],
        )
        uc = pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(decision_date)]))
        return {"snapshots": [snap], "underlying_close": uc}

    def _run_once(
        self,
        positions: dict[str, float],
        rebalancer: _MutableBuybackRebalancer,
        *,
        decision_date: str = D1,
        equity: float = 0.1,
    ) -> tuple[int, list]:
        propose_calls: list[str] = []
        cfg = _base_cfg()
        perp = _DummyPerp()

        def spy_propose(*args, **kwargs):
            propose_calls.append(decision_date)
            raise AssertionError("待人工核对期间不得进入 _propose_single_day 重新开仓")

        with (
            patch("run_trade.executor._prepare_live_context", return_value=(rebalancer, perp, {"equity": equity}, dict(positions))),
            patch("run_trade.executor.run_step1", return_value=self._cache(decision_date)),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.emergency._actual_positions", side_effect=lambda _r, _p: dict(positions)),
            patch("run_trade.executor._propose_single_day", side_effect=spy_propose),
            patch("run_trade.executor._execute_live_target", side_effect=AssertionError("不得进入常规开仓执行")),
        ):
            rc = run_strategy(cfg, execute=True)
        return rc, propose_calls

    def _adopt(self, positions: dict[str, float], *, now: pd.Timestamp | None = None) -> int:
        ts = pd.Timestamp(NOW_D1) if now is None else now
        class _AdoptRest:
            def private_get(self, _m, _p):
                return []

            def public_get(self, _m, _p):
                return {"index_price": 100_000.0}

        class _AdoptReb:
            rest = _AdoptRest()
            currency = "BTC"

            def get_open_orders(self):
                return []

        with (
            patch("run_trade.session._prepare_live_context", return_value=(_AdoptReb(), _DummyPerp(), None, dict(positions))),
            patch("run_trade.session.pd.Timestamp.now", return_value=ts),
        ):
            return adopt_live_state(_base_cfg())

    def test_full_close_without_local_state_sets_manual_review_and_blocks_reopen(self) -> None:
        """B-01 全平场景：无本地状态 → 紧急买回全平后 actual={}，同日/次日重跑均不得重新开仓，adopt 后才解除。"""
        positions = {SHORT_PUT_1: -2.0}
        rebalancer = _MutableBuybackRebalancer(positions)

        rc1, calls1 = self._run_once(positions, rebalancer, decision_date=D1, equity=0.1)
        self.assertEqual(rc1, 1)
        self.assertEqual(calls1, [])
        self.assertEqual(positions, {}, "紧急买回后账户应已全平")

        saved = LiveExecutionState.load()
        self.assertIsNotNone(saved)
        self.assertTrue(saved.manual_review_required, "紧急买回后必须持久化独立待人工核对标志")
        self.assertEqual(saved.actual_positions, {})
        self.assertEqual(saved.phase, "emergency_reduce")

        # 同日重跑：虽然 actual={} 与 saved.actual_positions={} 匹配，仍必须拒绝且不得进 propose
        rc2, calls2 = self._run_once(positions, rebalancer, decision_date=D1, equity=0.1)
        self.assertEqual(rc2, 1)
        self.assertEqual(calls2, [])
        self.assertEqual(len(rebalancer.executed_orders), 1, "同日重试不得再次下单")

        # 次日重跑：未 adopt 依然锁定
        rc3, calls3 = self._run_once(positions, rebalancer, decision_date=D2, equity=0.1)
        self.assertEqual(rc3, 1)
        self.assertEqual(calls3, [])

        # 巡检也必须告警
        report = evaluate_monitor(
            _base_cfg(),
            summary={"equity": 0.1, "maintenance_margin": 0.0},
            actual={},
            live_state=saved,
            spot=100_000.0,
            open_orders=0,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertEqual(report.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("待人工核对" in msg for msg in report.alerts))

        # 人工明确 --adopt-state 后解除
        self.assertEqual(self._adopt(positions, now=pd.Timestamp(NOW_D1)), 0)
        adopted = LiveExecutionState.load()
        self.assertFalse(adopted.manual_review_required)
        self.assertEqual([f["order_id"] for f in adopted.fills], ["em-1"])
        self.assertEqual(adopted.audit_log[-1]["kind"], "adopt_manual_review_cleared")

        # adopt 之后可恢复正常决策解析（不再报待人工核对；审计 N-03：同日采纳不复用，正常执行当日策略决策）
        with patch(
            "run_trade.executor._propose_single_day",
            return_value=({}, "cash", "normal", _strategy_blob([])),
        ) as mock_propose:
            target, phase, _regime, _st = _resolve_strategy_target(
                _base_cfg(), execute=True, actual={}, decision_date=D1, cache=self._cache(D1),
            )
        mock_propose.assert_called_once()
        self.assertEqual(target, {})
        self.assertEqual(phase, "cash")

    def test_buyback_returning_to_old_record_still_blocks_until_adopt(self) -> None:
        """B-01 回到旧记录场景：买回多余短腿后持仓恰好回到旧 confirmed 记录，仍须靠独立标志拦截。"""
        # 旧记录：confirmed 持有 1 张 SHORT_PUT_1
        LiveExecutionState(
            decision_date=D1,
            status="confirmed",
            desired_positions={SHORT_PUT_1: -1.0},
            actual_positions={SHORT_PUT_1: -1.0},
            phase="short_put",
            regime="normal",
            strategy=_strategy_blob([_leg(SHORT_PUT_1, 1.0)]),
        ).save()
        # 交易所漂移：多了 1 张 SHORT_PUT_2（市值更大，紧急通道会优先买回它）
        positions = {SHORT_PUT_1: -1.0, SHORT_PUT_2: -1.0}
        rebalancer = _MutableBuybackRebalancer(positions)

        # 权益设在让 2 张超 75%、买回 1 张（SHORT_PUT_2，mark 更大）后回到 <=75% 的区间
        # 2 张压力约 2.61 BTC、单张约 1.25 BTC → equity=2.0 时 2 张 130% 超线、1 张 ~62% 回到安全线内
        rc1, _ = self._run_once(positions, rebalancer, decision_date=D1, equity=2.0)
        self.assertEqual(rc1, 1)
        self.assertEqual(positions, {SHORT_PUT_1: -1.0}, "紧急买回后恰好回到旧记录仓位")

        saved = LiveExecutionState.load()
        self.assertTrue(saved.manual_review_required)
        self.assertEqual(saved.status, "confirmed")
        self.assertEqual(saved.actual_positions, {SHORT_PUT_1: -1.0})

        # 同日重跑：即使 actual == saved.actual_positions 且 status == confirmed，仍必须拒绝
        with self.assertRaises(StateConsistencyError) as ctx:
            _resolve_strategy_target(
                _base_cfg(), execute=True, actual=dict(positions), decision_date=D1, cache=self._cache(D1),
            )
        self.assertIn("待人工核对", str(ctx.exception))

        rc2, calls2 = self._run_once(positions, rebalancer, decision_date=D1, equity=2.0)
        self.assertEqual(rc2, 1)
        self.assertEqual(calls2, [])

        # adopt 后解除
        self.assertEqual(self._adopt(positions, now=pd.Timestamp(NOW_D1)), 0)
        self.assertFalse(LiveExecutionState.load().manual_review_required)

    def test_scheduler_auto_retry_script_never_reopens_positions(self) -> None:
        """B-01 调度自动重试：run_testnet_daily.sh 连续重试 3 次，紧急全平后后续重试均拒绝且不开新仓。"""
        script_path = Path(__file__).resolve().parent.parent / "scripts" / "run_testnet_daily.sh"
        exchange_file = Path(self._tmp.name) / "sim_positions.json"
        exchange_file.write_text(json.dumps({SHORT_PUT_1: -2.0}), encoding="utf-8")
        counter_file = Path(self._tmp.name) / "events.jsonl"
        stub_bin = Path(self._tmp.name) / "cot-testnet"
        repo_root = Path(__file__).resolve().parent.parent

        stub_bin.write_text(
            f"""#!{sys.executable}
import json, sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
import pandas as pd

sys.path.insert(0, {str(repo_root)!r})
from deribit.orders_common import OrderPlan, RebalanceResult
from execution.live_state import LiveExecutionState
from models.perp import get_perp_spec
from models.symbols import OptionChainSnapshot, OptionQuote
from run_trade.executor import run_strategy
from run_trade.monitor import evaluate_monitor

STATE_PATH = Path({str(self.state_path)!r})
EX_FILE = Path({str(exchange_file)!r})
LOG_FILE = Path({str(counter_file)!r})
SHORT = {SHORT_PUT_1!r}
NOW = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)

cfg = {{
    "deribit": {{"host": "https://test.invalid", "testnet": True, "currency": "BTC", "perp_symbol": "BTC-PERPETUAL"}},
    "perp": {{"contract_size_usd": 10, "settle_ccy": "BTC"}},
    "account": {{"equity_btc": 0.1}},
    "margin": {{"new_risk_limit_calm": 0.35, "new_risk_limit_volatile": 0.20, "emergency_reduce_limit": 0.75, "exchange_mm_limit": 0.50}},
    "wheel": {{"decision_hour_utc": 9, "daily_max_dte": 3}},
    "tail": {{"enabled": False}},
    "execution": {{"one_decision_per_day": True, "rebalance_threshold": 0.1}},
    "risk": {{"strict": True}},
    "data": {{"source": "deribit"}},
}}

mode = sys.argv[1]
with patch("execution.live_state.LIVE_STATE_PATH", STATE_PATH):
    positions = json.loads(EX_FILE.read_text(encoding="utf-8"))
    if mode == "--monitor":
        st = LiveExecutionState.load(allow_backup=True)
        rep = evaluate_monitor(
            cfg,
            summary={{"equity": 0.1, "maintenance_margin": 0.0}},
            actual=positions,
            live_state=st,
            spot=100000.0,
            open_orders=0,
            now=pd.Timestamp(NOW),
        )
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"mode": "monitor", "exit": rep.exit_code, "alerts": rep.alerts}}) + "\\n")
        sys.exit(rep.exit_code)

    class Reb:
        currency = "BTC"
        def plan_rebalance(self, target):
            orders = []
            for sym, cur in list(positions.items()):
                tgt = float(target.get(sym, 0.0))
                if tgt > cur and cur < 0:
                    orders.append(
                        OrderPlan(
                            instrument=sym,
                            action="buy",
                            amount=min(tgt - cur, -cur),
                            order_type="limit",
                            limit_price=0.031,
                            reduce_only=True,
                            phase="A",
                        )
                    )
            return RebalanceResult(
                currency="BTC",
                equity_btc=0.1,
                target_positions=dict(target),
                current_positions=dict(positions),
                orders=orders,
            )
        def execute_rebalance(self, target, *, valuation_date, plan, **_kw):
            for o in plan.orders:
                positions.pop(o.instrument, None)
                EX_FILE.write_text(json.dumps(positions), encoding="utf-8")
                plan.confirmed_order_ids.append("em-sched")
                plan.confirmed_orders.append(
                    {{
                        "instrument": o.instrument,
                        "action": "buy",
                        "order_id": "em-sched",
                        "filled_amount": o.amount,
                        "average_price": 0.03,
                        "fee": 0.0,
                    }}
                )
            plan.executed = True
            return plan

    class Perp:
        symbol = "BTC-PERPETUAL"
        spec = get_perp_spec("BTC-PERPETUAL")

    q = OptionQuote(
        SHORT, "BTC", "20270129", 90000.0, "P",
        mark_price=0.03, mark_iv=0.6, delta=-0.25, index_price=100000.0, timestamp=NOW,
    )
    uc = pd.DataFrame({{"BTC": [100000.0]}}, index=pd.DatetimeIndex([pd.Timestamp("2027-01-10")]))
    cache = {{"snapshots": [OptionChainSnapshot("sim", "BTC", NOW, [q])], "underlying_close": uc}}
    propose_hit = []
    with (
        patch("run_trade.executor._prepare_live_context", return_value=(Reb(), Perp(), {{"equity": 0.1}}, dict(positions))),
        patch("run_trade.executor.run_step1", return_value=cache),
        patch("run_trade.executor.decision_time_check", return_value=None),
        patch("run_trade.emergency._actual_positions", side_effect=lambda _r, _p: dict(positions)),
        patch("run_trade.executor._propose_single_day", side_effect=lambda *a, **k: propose_hit.append(1) or ({{}}, "cash", "normal", {{}})),
    ):
        rc = run_strategy(cfg, execute=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"mode": "execute", "exit": rc, "positions": positions, "propose_hit": len(propose_hit)}}) + "\\n")
    sys.exit(rc)
""",
            encoding="utf-8",
        )
        stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)

        env = {
            **os.environ,
            "COT_TESTNET_BIN": str(stub_bin),
            "COT_EXECUTE_RETRIES": "2",
            "COT_EXECUTE_RETRY_DELAY": "0",
        }
        proc = subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        records = [json.loads(line) for line in counter_file.read_text(encoding="utf-8").splitlines()]
        exec_runs = [r for r in records if r["mode"] == "execute"]
        mon_runs = [r for r in records if r["mode"] == "monitor"]
        self.assertEqual(len(exec_runs), 3, "1 次初跑 + 2 次自动重试")
        self.assertTrue(all(r["exit"] == 1 for r in exec_runs))
        self.assertTrue(all(r["propose_hit"] == 0 for r in exec_runs), "自动重试全过程不得进入 propose 重新开仓")
        self.assertEqual(exec_runs[-1]["positions"], {})
        self.assertEqual(len(mon_runs), 1)
        self.assertEqual(mon_runs[0]["exit"], ALERT_EXIT_CODE)


# ---------------------------------------------------------------------------
# B-02：内容非法时紧急记账不得覆盖唯一可用 .bak
# ---------------------------------------------------------------------------


class AuditB02ProtectBackupOnCorruptEmergencyTest(_IsolatedStateMixin, unittest.TestCase):
    def _seed_corrupt_main_and_valid_bak(self, **corrupt_overrides) -> tuple[str, str]:
        self.bak_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        self.state_path.write_text(json.dumps(_valid_payload(**corrupt_overrides), indent=2), encoding="utf-8")
        return self.state_path.read_text(encoding="utf-8"), self.bak_path.read_text(encoding="utf-8")

    def test_zero_fills_aborted_preserves_main_and_bak_and_logs_event(self) -> None:
        """零成交（计划放弃）：主文件 status=BROKEN 与备份 confirmed 原样不变，事件另存独立追加日志。"""
        main_before, bak_before = self._seed_corrupt_main_and_valid_bak(status="BROKEN")

        persist_emergency_fills(
            [],
            decision_date=D2,
            audit={"kind": "emergency_reduce", "outcome": "aborted: 计划为空"},
        )

        self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
        self.assertEqual(self.bak_path.read_text(encoding="utf-8"), bak_before)
        self.assertEqual(json.loads(self.bak_path.read_text(encoding="utf-8"))["status"], "confirmed")

        events = load_emergency_events(self.state_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["fills"], [])
        self.assertIn("aborted", events[0]["audit"]["outcome"])
        self.assertFalse(events[0]["manual_review_required"])

    def test_partial_fills_preserve_both_files_and_recover_via_adopt(self) -> None:
        """部分成交：主文件与 .bak 原样不变；人工恢复 .bak 前先拦截，--adopt-state 时恢复成交并确认日志。"""
        main_before, bak_before = self._seed_corrupt_main_and_valid_bak(status="BROKEN")
        partial_fill = _fill(SHORT_PUT_1, "buy", 0.5, 0.04, "em-part-1")

        persist_emergency_fills(
            [partial_fill],
            decision_date=D2,
            audit={"kind": "emergency_reduce", "outcome": "incomplete: partial"},
        )

        self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
        self.assertEqual(self.bak_path.read_text(encoding="utf-8"), bak_before)

        events = load_emergency_events(self.state_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["fills"], [partial_fill])
        self.assertAlmostEqual(events[0]["option_cashflow_btc"], -0.02)
        self.assertTrue(events[0]["manual_review_required"])

        # 人工把 .bak 拷回主文件，但尚未执行 --adopt-state：独立日志中未核对事件仍须阻断自动决策
        self.state_path.write_text(bak_before, encoding="utf-8")
        with self.assertRaises(StateConsistencyError) as ctx:
            _resolve_strategy_target(_base_cfg(), execute=True, actual={SHORT_PUT_1: -1.0}, decision_date=D2)
        self.assertIn("未核对的独立降风险事件", str(ctx.exception))

        # 人工运行 --adopt-state：合并独立日志成交、累加现金流、标记已核对
        class _AdoptRest:
            def private_get(self, _m, _p):
                return []

            def public_get(self, _m, _p):
                return {"index_price": 100_000.0}

        class _AdoptReb:
            rest = _AdoptRest()
            currency = "BTC"

            def get_open_orders(self):
                return []

        with (
            patch(
                "run_trade.session._prepare_live_context",
                return_value=(_AdoptReb(), _DummyPerp(), None, {SHORT_PUT_1: -0.5}),
            ),
            patch("run_trade.session.pd.Timestamp.now", return_value=pd.Timestamp(NOW_D2)),
        ):
            self.assertEqual(adopt_live_state(_base_cfg()), 0)

        restored = LiveExecutionState.load()
        self.assertFalse(restored.manual_review_required)
        self.assertEqual([f["order_id"] for f in restored.fills], ["o1", "em-part-1"])
        self.assertAlmostEqual(restored.gross_option_cashflow_btc, 0.02 - 0.02)
        self.assertEqual(unacknowledged_emergency_events(self.state_path), [])
        # 历史事件仍保留（只追加不删）
        self.assertEqual(len(load_emergency_events(self.state_path)), 2)

    def test_corrupt_bookkeeping_fields_do_not_crash_and_preserve_both_files(self) -> None:
        """坏记账字段（fills / cashflow / audit_log 自身损坏）下紧急记账不抛错，原两份文件不变且事件可恢复。"""
        cases = {
            "fills 不是列表": {"fills": "corrupt"},
            "fills 含坏 filled_amount": {"fills": [{"instrument": SHORT_PUT_1, "action": "sell", "filled_amount": "oops", "average_price": 0.02}]},
            "gross_option_cashflow_btc 非数字": {"gross_option_cashflow_btc": "oops"},
            "audit_log 不是列表": {"audit_log": 5},
        }
        for idx, (label, overrides) in enumerate(cases.items(), start=1):
            with self.subTest(label):
                main_before, bak_before = self._seed_corrupt_main_and_valid_bak(**overrides)
                fill = _fill(SHORT_PUT_1, "buy", 1.0, 0.03, f"em-corrupt-{idx}")
                persist_emergency_fills(
                    [fill],
                    decision_date=D2,
                    audit={"kind": "emergency_reduce", "outcome": "executed"},
                )
                self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
                self.assertEqual(self.bak_path.read_text(encoding="utf-8"), bak_before)
                events = load_emergency_events(self.state_path)
                self.assertEqual(events[-1]["fills"], [fill])
                self.assertAlmostEqual(events[-1]["option_cashflow_btc"], -0.03)

    def test_save_does_not_overwrite_valid_bak_with_corrupt_main(self) -> None:
        """纵深防御：即使调用 save()，损坏的主文件也不得轮转覆盖最近一次验证通过的 .bak。"""
        _, bak_before = self._seed_corrupt_main_and_valid_bak(status="BROKEN")
        LiveExecutionState(decision_date=D2, status="confirmed", phase="adopted").save()
        self.assertEqual(self.bak_path.read_text(encoding="utf-8"), bak_before)


# ---------------------------------------------------------------------------
# B-03：load 内容校验补齐嵌套损坏与版本显式迁移/拒绝
# ---------------------------------------------------------------------------


class AuditB03DeepLoadValidationTest(_IsolatedStateMixin, unittest.TestCase):
    def _write_and_expect_content_error(self, payload: dict, expected_fragment: str) -> None:
        self.state_path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(StateContentError) as ctx:
            LiveExecutionState.load()
        joined = "; ".join(ctx.exception.problems)
        self.assertIn(expected_fragment, joined, f"期望包含 {expected_fragment!r}，实际: {joined}")

    def test_nested_uncomputable_values_rejected_at_load(self) -> None:
        """覆盖能通过 JSON 解析但不能参与计算/会记错方向的值。"""
        # 1) premium.ledger=[1]
        st_bad_ledger = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        st_bad_ledger["premium"]["ledger"] = [1]
        self._write_and_expect_content_error(_valid_payload(strategy=st_bad_ledger), "premium.ledger[0]")

        # 2) premium.ledger 元素日期/类型/金额非法
        st_bad_ledger_date = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        st_bad_ledger_date["premium"]["ledger"] = [{"date": "xx", "type": "credit", "amount": 0.1}]
        self._write_and_expect_content_error(_valid_payload(strategy=st_bad_ledger_date), "premium.ledger[0].date")

        st_bad_ledger_type = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        st_bad_ledger_type["premium"]["ledger"] = [{"date": D1, "type": "bogus", "amount": 0.1}]
        self._write_and_expect_content_error(_valid_payload(strategy=st_bad_ledger_type), "premium.ledger[0].type")

        st_bad_ledger_amt = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        st_bad_ledger_amt["premium"]["ledger"] = [{"date": D1, "type": "credit", "amount": "oops"}]
        self._write_and_expect_content_error(_valid_payload(strategy=st_bad_ledger_amt), "premium.ledger[0].amount")

        # 3) 无 order_id 且 filled_amount="oops" 的 fill
        self._write_and_expect_content_error(
            _valid_payload(fills=[{"instrument": SHORT_PUT_1, "action": "sell", "filled_amount": "oops", "average_price": 0.02}]),
            "fills[0].filled_amount",
        )

        # 4) 缺 action 或非法 action 的 fill（不得默认按卖出计正现金流）
        self._write_and_expect_content_error(
            _valid_payload(fills=[{"instrument": SHORT_PUT_1, "filled_amount": 1.0, "average_price": 0.02}]),
            "fills[0].action",
        )
        self._write_and_expect_content_error(
            _valid_payload(fills=[{"instrument": SHORT_PUT_1, "action": "hold", "filled_amount": 1.0, "average_price": 0.02}]),
            "fills[0].action",
        )

        # 5) fill 价格与费用有限性
        for bad_field, bad_val in (
            ("filled_amount", float("nan")),
            ("filled_amount", -1.0),
            ("average_price", float("inf")),
            ("average_price", "oops"),
            ("fee", float("nan")),
            ("fee", True),
        ):
            with self.subTest(bad_field=bad_field, bad_val=bad_val):
                bad_fill = _fill(SHORT_PUT_1, "sell", 1.0, 0.02, "o1")
                bad_fill[bad_field] = bad_val
                self._write_and_expect_content_error(_valid_payload(fills=[bad_fill]), f"fills[0].{bad_field}")

        # 6) decision_date="xx" / 非法日历日期
        for bad_date in ("xx", "2026-13-45", "20260709"):
            with self.subTest(bad_date=bad_date):
                self._write_and_expect_content_error(_valid_payload(decision_date=bad_date), "decision_date")

        # 7) 腿字段（quote 日期/行权价/mark、contracts、entry_mark、option_type、wings、lots）
        bad_expiry = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        bad_expiry["shorts"][0]["quote"]["expiry_str"] = "xx"
        self._write_and_expect_content_error(_valid_payload(strategy=bad_expiry), "quote.expiry_str")

        bad_strike = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        bad_strike["shorts"][0]["quote"]["strike"] = math.nan
        self._write_and_expect_content_error(_valid_payload(strategy=bad_strike), "quote.strike")

        bad_contracts = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        bad_contracts["shorts"][0]["contracts"] = "oops"
        self._write_and_expect_content_error(_valid_payload(strategy=bad_contracts), "short_leg.contracts")

        bad_wing_shape = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        bad_wing_shape["wings"] = {"P": "not_a_dict"}
        self._write_and_expect_content_error(_valid_payload(strategy=bad_wing_shape), "wings[P]")

        bad_lot = _strategy_blob([_leg(SHORT_PUT_1, 1.0)])
        bad_lot["lots"] = [{"lot_id": "corrupt-lot"}]
        self._write_and_expect_content_error(_valid_payload(strategy=bad_lot), "remaining_usd")

    def test_option_fill_cashflow_rejects_missing_action_and_non_finite_values(self) -> None:
        """execution/fills.py 直接调用也不得把缺 action 的期权 fill 当卖出计正现金流。"""
        with self.assertRaises(ValueError):
            option_fill_cashflow({"instrument": SHORT_PUT_1, "filled_amount": 1.0, "average_price": 0.05})
        with self.assertRaises(ValueError):
            option_fill_cashflow({"instrument": SHORT_PUT_1, "action": "sell", "filled_amount": "oops", "average_price": 0.05})
        with self.assertRaises(ValueError):
            option_fill_cashflow({"instrument": SHORT_PUT_1, "action": "sell", "filled_amount": 1.0, "average_price": math.nan})
        with self.assertRaises(ValueError):
            option_fill_cashflow({"instrument": SHORT_PUT_1, "action": "sell", "filled_amount": 1.0, "average_price": 0.05, "fee": math.inf})

    def test_legacy_v1_explicit_migration_and_unsupported_version_rejection(self) -> None:
        """旧版 v1 显式迁移；键冲突或未知/未来版本明确拒绝。"""
        # 显式 v1 迁移
        v1 = _valid_payload()
        v1["version"] = 1
        v1["actual_option_cashflow_btc"] = v1.pop("gross_option_cashflow_btc")
        self.state_path.write_text(json.dumps(v1), encoding="utf-8")
        loaded = LiveExecutionState.load()
        self.assertEqual(loaded.version, 2)
        self.assertAlmostEqual(loaded.gross_option_cashflow_btc, 0.02)

        # 旧键与新键并存冲突：明确拒绝
        conflict = _valid_payload(version=1, actual_option_cashflow_btc=0.99)
        self._write_and_expect_content_error(conflict, "迁移冲突")

        # 不受支持的版本号（0 / -1 / 3 / "2" / True）：明确拒绝而非静默迁为 v2
        for bad_ver in (0, -1, 3, "2", True):
            with self.subTest(bad_ver=bad_ver):
                self._write_and_expect_content_error(_valid_payload(version=bad_ver), "version")

    def test_monitor_handles_invalid_decision_date_without_dateparse_crash(self) -> None:
        """巡检即使收到内存中的坏 decision_date='xx'，也应转成告警而非抛 DateParseError。"""
        bad_state = LiveExecutionState(decision_date="xx", status="confirmed", actual_positions={})
        report = evaluate_monitor(
            _base_cfg(),
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            actual={},
            live_state=bad_state,
            spot=100_000.0,
            open_orders=0,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertEqual(report.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("decision_date" in msg for msg in report.alerts))


# ---------------------------------------------------------------------------
# B-04：整数档比较、阈值为 0、保护腿量化后重建可达组合复验覆盖与压力
# ---------------------------------------------------------------------------


class AuditB04IntegerStepAndPostQuantizationTest(unittest.TestCase):
    def test_one_step_float_residue_not_skipped_in_match_and_planner(self) -> None:
        """-0.3 → -0.2 差额 0.09999999999999998 在默认阈值 0.1 下必须计为一整档，不得跳过 A 或放行 D。"""
        diff = abs(-0.2 - (-0.3))
        self.assertLess(diff, 0.1, "前置确认：裸浮点差确实 < 0.1")
        self.assertEqual(delta_in_steps(diff, 0.1), 1)
        self.assertTrue(reaches_threshold(diff, 0.1))

        # 1) positions_match 必须判不匹配
        matched, mismatches = positions_match(
            {SHORT_PUT_1: -0.3},
            {SHORT_PUT_1: -0.2},
            valuation_date=D1,
            option_tolerance=0.1,
        )
        self.assertFalse(matched)
        self.assertEqual(len(mismatches), 1)

        # 2) 真实 planner 有报价时：必须规划 Phase A 买回 0.1 张，不得省去 A
        rest_ok = FakeDeribitRest(positions=[{"instrument_name": SHORT_PUT_1, "size": -0.3}])
        reb_ok = make_rebalancer(rest_ok, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        plan_ok = reb_ok.plan_rebalance({SHORT_PUT_1: -0.2, SHORT_PUT_2: -0.2})
        phases = {(o.instrument, o.phase, round(o.amount, 6)) for o in plan_ok.orders}
        self.assertIn((SHORT_PUT_1, "A", 0.1), phases)
        self.assertIn((SHORT_PUT_2, "D", 0.2), phases)

        # 3) A 无报价不可执行时：依赖检查必须要求 A 并阻止 D
        class _NoQuoteForA(FakeDeribitRest):
            def public_get(self, method, params):
                if method == "public/ticker" and params.get("instrument_name") == SHORT_PUT_1:
                    return {}
                return super().public_get(method, params)

        rest_no_a = _NoQuoteForA(positions=[{"instrument_name": SHORT_PUT_1, "size": -0.3}])
        reb_no_a = make_rebalancer(rest_no_a, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        plan_no_a = reb_no_a.plan_rebalance({SHORT_PUT_1: -0.2, SHORT_PUT_2: -0.2})
        self.assertIn(SHORT_PUT_1, plan_no_a.unexecutable_instruments)
        self.assertIn(SHORT_PUT_2, plan_no_a.blocked_dependents)
        self.assertEqual(plan_no_a.orders, [])

    def test_zero_threshold_matches_equal_nonempty_positions_and_flags_any_diff(self) -> None:
        """rebalance_threshold=0（schema 允许）时：QTY_EPS（1e-9）内判匹配，超过 QTY_EPS 触发失配/调仓规划，达到最小步长（0.1）才实际产单（复审 R11）。"""
        matched, mismatches = positions_match(
            {SHORT_PUT_1: -1.0, TAIL_PUT: 0.5},
            {SHORT_PUT_1: -1.0, TAIL_PUT: 0.5},
            valuation_date=D1,
            option_tolerance=0.0,
        )
        self.assertTrue(matched, mismatches)

        # 绝对容差 QTY_EPS（1e-9）内的浮点噪声（如 1e-10）仍判匹配
        matched_eps, _ = positions_match(
            {SHORT_PUT_1: -1.0},
            {SHORT_PUT_1: -1.0 - 1e-10},
            valuation_date=D1,
            option_tolerance=0.0,
        )
        self.assertTrue(matched_eps)

        # 已到期合约在 0 阈值且交易所为空仓时同样判匹配
        matched_exp, _ = positions_match(
            {"BTC-270103-90000-P": -1.0},
            {},
            valuation_date=D1,
            option_tolerance=0.0,
        )
        self.assertTrue(matched_exp)

        # 超过 QTY_EPS 但小于最小步长 0.1 的差额（-1.0 → -1.05）：对账判失配并触发调仓规划，但因未达最小可执行量 0.1 不产出订单
        matched_diff, _ = positions_match(
            {SHORT_PUT_1: -1.0},
            {SHORT_PUT_1: -1.05},
            valuation_date=D1,
            option_tolerance=0.0,
        )
        self.assertFalse(matched_diff)

        rest = FakeDeribitRest(positions=[{"instrument_name": SHORT_PUT_1, "size": -1.0}])
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.0)
        self.assertEqual(reb.plan_rebalance({SHORT_PUT_1: -1.0}).orders, [])
        self.assertEqual(reb.plan_rebalance({SHORT_PUT_1: -1.05}).orders, [])
        plan_move = reb.plan_rebalance({SHORT_PUT_1: -1.1})
        self.assertEqual([(o.instrument, o.action, round(o.amount, 6)) for o in plan_move.orders], [(SHORT_PUT_1, "sell", 0.1)])

    def test_only_unexecutable_reducing_legs_log_at_error(self) -> None:
        cfg = _base_cfg()
        current = {SHORT_PUT_1: -1.0}
        target = {TAIL_PUT: 1.0}
        rest = FakeDeribitRest(positions=[{"instrument_name": SHORT_PUT_1, "size": -1}], book={})
        reb = make_rebalancer(rest, dry_run=True)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        snap = OptionChainSnapshot("sim", "BTC", NOW_D1, [_quote(SHORT_PUT_1), _quote(TAIL_PUT)])
        cache = {"snapshots": [snap], "underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=[pd.Timestamp(D1)])}
        with (
            patch("run_trade.executor._prepare_live_context", return_value=(reb, perp, {"equity": 1.0}, current)),
            patch("run_trade.executor.run_step1", return_value=cache),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor._resolve_strategy_target", return_value=(target, "cash", "normal", None)),
            patch("run_trade.executor._projected_margin_allowed", return_value=True),
            patch("run_trade.executor._post_plan_risk_allowed", return_value=True),
            self.assertLogs("run_trade.executor", level="INFO") as logs,
        ):
            self.assertEqual(run_strategy(cfg, execute=False), 0)
        levels = {r.getMessage().strip(): r.levelname for r in logs.records}
        self.assertEqual(levels[f"[买回短腿 不可执行: {SHORT_PUT_1}]"], "ERROR")
        self.assertEqual(levels[f"[mandatory hedge 不可执行: {TAIL_PUT}]"], "ERROR")
        self.assertEqual(levels[f"[跳过 {TAIL_PUT}: 无有效报价]"], "INFO")

    def test_protective_leg_quantized_down_rejected_by_post_plan_coverage_and_executor(self) -> None:
        """保护腿目标 0.19 按步长 0.1 向下取整为 0.1、短腿 D 保持 -0.2：重建可达组合后必须因覆盖不足被拒。"""
        rest = FakeDeribitRest(positions=[], instrument={"min_trade_amount": 0.1, "tick_size": 0.0005})
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        target = {TAIL_PUT: 0.19, SHORT_PUT_1: -0.2}
        option_plan = reb.plan_rebalance(target)

        # 确认 planner 确实把 B 量化为 0.1 而 D 保持 0.2
        self.assertEqual(
            [(o.instrument, o.phase, round(o.amount, 6)) for o in option_plan.orders],
            [(TAIL_PUT, "B", 0.1), (SHORT_PUT_1, "D", 0.2)],
        )
        achievable = achievable_positions({}, option_plan)
        self.assertAlmostEqual(achievable[TAIL_PUT], 0.1)
        self.assertAlmostEqual(achievable[SHORT_PUT_1], -0.2)

        problems = post_plan_coverage_problems(
            target=target,
            achievable=achievable,
            current={},
            option_plan=option_plan,
            spec=SPEC,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertTrue(problems, "Put 保护腿从 0.19 量化到 0.1 留下未覆盖短 Put，必须报覆盖问题")

        cfg = _base_cfg()
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        allowed = _post_plan_risk_allowed(
            cfg,
            execute=True,
            rebalancer=reb,
            perp=perp,
            summary={"equity": 10.0},
            target=target,
            current={},
            option_plan=option_plan,
            perp_plan=None,
            regime="normal",
            strategy=None,
            spot=100_000.0,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertFalse(allowed, "覆盖校验失败必须阻止执行")

        # 端到端 run_strategy：闸门预检放行后，规划后复验必须拦截，不得进入 _execute_live_target
        snap = OptionChainSnapshot("sim", "BTC", NOW_D1, [_quote(SHORT_PUT_1), _quote(TAIL_PUT, mark=0.005)])
        cache = {"snapshots": [snap], "underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D1)]))}
        with (
            patch("run_trade.executor._prepare_live_context", return_value=(reb, perp, {"equity": 10.0}, {})),
            patch("run_trade.executor.run_step1", return_value=cache),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor._resolve_strategy_target", return_value=(dict(target), "short_put", "normal", None)),
            patch("run_trade.executor._projected_margin_allowed", return_value=True),
            patch("run_trade.executor._execute_live_target", side_effect=AssertionError("量化后覆盖不足不得下单")),
        ):
            rc = run_strategy(cfg, execute=True)
        self.assertEqual(rc, 1)

    def test_protective_leg_quantized_down_rejected_by_post_plan_stress_reevaluation(self) -> None:
        """覆盖满足但保护腿向下取整导致实际可达组合压力损失超预算时，规划后复验必须拒绝。"""
        # 目标：0.2 张短 Put + 0.19 张保护 Put，空 perp 1800 张（$18,000 = 0.2×90,000，USD 100% 覆盖短 Put，
        # 因此覆盖校验通过，专门验证压力/MM 复验分支）
        # 构造模拟 MM：目标 0.19 时 MM=0.10（通过），量化到 0.10 时 MM=0.60（超 50% 上限）
        class _StressSensitiveRest(FakeDeribitRest):
            def private_get(self, method, params):
                if method == "private/simulate_portfolio":
                    sim = params.get("simulated_positions") or {}
                    tail_qty = float(sim.get(TAIL_PUT, 0.0))
                    mm = 0.10 if tail_qty >= 0.15 else 0.60
                    return {"maintenance_margin": mm, "initial_margin": mm * 1.2}
                return super().private_get(method, params)

        rest = _StressSensitiveRest(positions=[], instrument={"min_trade_amount": 0.1, "tick_size": 0.0005})
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        cfg = _base_cfg()
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC

        target = {TAIL_PUT: 0.19, SHORT_PUT_1: -0.2, PERP_COL: -1800.0}
        # 量化前目标通过闸门
        pre_ok = _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=reb,
            perp=perp,
            summary={"equity": 1.0},
            target=target,
            current={},
            regime="normal",
            strategy=None,
            spot=100_000.0,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertTrue(pre_ok, "前置确认：量化前目标在预算内")

        option_plan = reb.plan_rebalance({TAIL_PUT: 0.19, SHORT_PUT_1: -0.2})
        perp_plan = {"action": "sell", "amount": 1800.0, "target_contracts": -1800.0, "steps": [{"action": "sell", "amount": 1800.0, "reduce_only": False}]}
        # 量化后可达组合为 TAIL_PUT=0.1 → 复验 MM=0.60 > 0.50 → 拒绝
        post_ok = _post_plan_risk_allowed(
            cfg,
            execute=True,
            rebalancer=reb,
            perp=perp,
            summary={"equity": 1.0},
            target=target,
            current={},
            option_plan=option_plan,
            perp_plan=perp_plan,
            regime="normal",
            strategy=None,
            spot=100_000.0,
            now=pd.Timestamp(NOW_D1),
        )
        self.assertFalse(post_ok, "保护腿量化后实际可达组合超保证金/压力预算必须拒绝")

    def test_harmonious_quantization_and_pure_buy_protection_still_allowed(self) -> None:
        """对照：双边同步向下取整后仍全覆盖且在预算内，以及纯加买保护（无 C/D），均正常放行。"""
        class _SafeSimRest(FakeDeribitRest):
            def private_get(self, method, params):
                if method == "private/simulate_portfolio":
                    return {"maintenance_margin": 0.05, "initial_margin": 0.06}
                return super().private_get(method, params)

        rest = _SafeSimRest(positions=[], instrument={"min_trade_amount": 0.1, "tick_size": 0.0005})
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        cfg = _base_cfg()
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC

        # 1) B=0.19→0.1 且 D=-0.19→-0.1：实际可达 {TAIL: 0.1, SHORT: -0.1}，完全覆盖且在预算内
        target_sym = {TAIL_PUT: 0.19, SHORT_PUT_1: -0.19}
        plan_sym = reb.plan_rebalance(target_sym)
        self.assertTrue(
            _post_plan_risk_allowed(
                cfg,
                execute=True,
                rebalancer=reb,
                perp=perp,
                summary={"equity": 10.0},
                target=target_sym,
                current={},
                option_plan=plan_sym,
                perp_plan=None,
                regime="normal",
                strategy=None,
                spot=100_000.0,
                now=pd.Timestamp(NOW_D1),
            )
        )

        # 2) 已持有 -0.2 短 Put，仅加买 0.19→0.1 保护（无 C/D）：纯降风险，覆盖校验不得拦截
        rest_held = _SafeSimRest(
            positions=[{"instrument_name": SHORT_PUT_1, "size": -0.2}],
            instrument={"min_trade_amount": 0.1, "tick_size": 0.0005},
        )
        reb_held = make_rebalancer(rest_held, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        plan_b_only = reb_held.plan_rebalance({SHORT_PUT_1: -0.2, TAIL_PUT: 0.19})
        self.assertEqual([(o.instrument, o.phase) for o in plan_b_only.orders], [(TAIL_PUT, "B")])
        self.assertEqual(
            post_plan_coverage_problems(
                target={SHORT_PUT_1: -0.2, TAIL_PUT: 0.19},
                achievable=achievable_positions({SHORT_PUT_1: -0.2}, plan_b_only),
                current={SHORT_PUT_1: -0.2},
                option_plan=plan_b_only,
                spec=SPEC,
                now=pd.Timestamp(NOW_D1),
            ),
            [],
        )


if __name__ == "__main__":
    unittest.main()
