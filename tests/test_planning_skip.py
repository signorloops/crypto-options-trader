"""规划跳过只补审计与巡检文案，不改变执行结果、仓位目标或巡检退出码。"""

from __future__ import annotations

import pandas as pd
import pytest
from conftest import FakeDeribitRest, make_rebalancer
from test_audit_b01_b04_review import D2, NOW_D2, _review_cfg

from deribit.perp import PerpExecutor
from execution.live_state import LiveExecutionState
from run_trade.executor import _execute_live_target
from run_trade.monitor import evaluate_monitor

OLD_SHORT = "BTC-270129-90000-P"
NEW_SHORT = "BTC-270129-95000-P"
OLD_WING = "BTC-270326-60000-P"
NEW_WING = "BTC-270326-65000-P"


def _execute(current, target, *, no_quote=(), minimum=0.0, internal=False):
    class Rest(FakeDeribitRest):
        def public_get(self, method, params):
            if method == "public/ticker" and params["instrument_name"] in no_quote:
                return {}
            return super().public_get(method, params)

    rest = Rest(positions=[{"instrument_name": k, "size": v} for k, v in current.items()])
    reb = make_rebalancer(rest, min_order_value=minimum)
    cfg = _review_cfg()
    plan = None if internal else reb.plan_rebalance(target)
    rc = _execute_live_target(
        cfg, rebalancer=reb, perp=PerpExecutor(rest), option_target=target, perp_plan=None,
        target=target, actual=current, decision_date=D2, phase="short_put", regime="normal", option_plan=plan,
    )
    state = LiveExecutionState.load()
    assert state.desired_positions == target
    assert state.actual_positions == current
    return rc, state


def _monitor(state):
    return evaluate_monitor(
        _review_cfg(), summary={"equity": 1.0, "maintenance_margin": 0.0}, actual=state.actual_positions,
        live_state=state, spot=100_000.0, open_orders=0, now=pd.Timestamp(NOW_D2),
    )


@pytest.mark.parametrize(("current", "target", "phase", "instrument", "risk_class"), [
    ({OLD_SHORT: -1}, {}, "A", OLD_SHORT, "risk"),
    ({OLD_SHORT: -1}, {OLD_SHORT: -1, NEW_WING: 1}, "B", NEW_WING, "risk"),
    ({OLD_WING: 1}, {}, "C", OLD_WING, "benign"),
    ({}, {NEW_SHORT: -1}, "D", NEW_SHORT, "benign"),
])
def test_skip_keeps_partial_and_alert(current, target, phase, instrument, risk_class):
    rc, state = _execute(current, target, no_quote={instrument}, internal=phase == "C")
    assert (rc, state.status, state.manual_review_required, _monitor(state).exit_code) == (1, "partial", False, 2)
    audit, = state.audit_log
    assert audit["kind"] == "planning_skip"
    assert audit["risk_class"] == risk_class
    assert audit["at"] == state.updated_at
    leg, = audit["legs"]
    assert (leg["phase"], leg["instrument"]) == (phase, instrument)
    assert "无有效报价" in leg["reason"]
    alert = " ".join(_monitor(state).alerts)
    consequence = {"A": "旧短腿未买回", "B": "存量短腿可能无保护", "C": "旧保护未卖出", "D": "新短腿未开"}
    assert "partial" in alert and consequence[phase] in alert
    assert instrument in alert and "无有效报价" in alert


def test_missing_hedge_and_blocked_sales_are_one_risk_event():
    rc, state = _execute({OLD_WING: 1}, {NEW_WING: 0.1, NEW_SHORT: -1}, minimum=0.01)
    assert (rc, state.status, _monitor(state).exit_code) == (1, "partial", 2)
    audit, = state.audit_log
    assert audit["risk_class"] == "risk"
    reasons = {(leg["phase"], leg["instrument"]): leg["reason"] for leg in audit["legs"]}
    assert "min_order_value" in reasons["B", NEW_WING]
    assert "阻止" in reasons["C", OLD_WING]
    assert "阻止" in reasons["D", NEW_SHORT]
    alert = " ".join(_monitor(state).alerts)
    assert "保护翼不可执行" in alert and NEW_WING in alert and "min_order_value" in alert
    assert "存量短腿可能无保护" in alert and "良性" not in alert


def test_no_skip_on_unchanged_position_or_execution_failure():
    rc, state = _execute({}, {})
    assert (rc, state.status, state.audit_log, _monitor(state).exit_code) == (0, "confirmed", [], 0)
    # 规划成功，但桩拒绝提交。执行期失败不能被归因为规划跳过。
    rc, state = _execute({}, {NEW_SHORT: -1})
    assert (rc, state.status, state.audit_log, _monitor(state).exit_code) == (1, "partial", [], 2)


def test_failed_buyback_alongside_skipped_sale_is_not_benign():
    rc, state = _execute({OLD_SHORT: -1, OLD_WING: 1}, {}, no_quote={OLD_WING})
    assert (rc, state.status, _monitor(state).exit_code) == (1, "partial", 2)
    audit, = state.audit_log
    assert [leg["phase"] for leg in audit["legs"]] == ["C"]
    assert audit["risk_class"] == "risk"


def test_planning_skip_records_reversal_slices_guard_and_minimum_only():
    rest = FakeDeribitRest(positions=[{"instrument_name": OLD_SHORT, "size": -1}], book={})
    reb = make_rebalancer(rest)
    assert [leg["phase"] for leg in reb.plan_rebalance({OLD_SHORT: 1}).planning_skips] == ["A", "B"]
    rest.positions = []
    rest.book = {"best_bid_price": 0.001, "best_ask_price": 0.1, "mark_price": 0.05}
    skip, = reb.plan_rebalance({NEW_SHORT: -1}).planning_skips
    assert skip["phase"] == "D" and "mark" in skip["reason"]
    assert not reb.plan_rebalance({NEW_SHORT: -0.05}).planning_skips
    rest.instrument = {"min_trade_amount": 0.5}
    skip, = reb.plan_rebalance({NEW_WING: 0.1}).planning_skips
    assert skip["phase"] == "B" and "最小" in skip["reason"]


def test_same_day_retry_retains_history_without_stale_monitor_reason():
    _, previous = _execute({}, {NEW_WING: 1}, no_quote={NEW_WING})
    assert any("保护翼不可执行" in text for text in _monitor(previous).alerts)
    rc, state = _execute({}, {NEW_WING: 1})
    assert state.audit_log == previous.audit_log
    report = _monitor(state)
    assert (rc, state.status, report.exit_code) == (1, "partial", 2)
    assert not any("规划跳过" in text for text in report.alerts)


@pytest.mark.parametrize("bad_legs", [None, ["bad"], [{"phase": [], "instrument": NEW_SHORT, "reason": {}}]])
def test_malformed_skip_does_not_break_partial_alert(bad_legs):
    _, state = _execute({}, {NEW_SHORT: -1}, no_quote={NEW_SHORT})
    state.audit_log[-1]["legs"] = bad_legs
    report = _monitor(state)
    assert report.exit_code == 2
    assert any("partial" in text for text in report.alerts)
