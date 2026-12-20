"""常规提交与手工补录的账本闭环。"""

import json
from functools import partial
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from execution.live_state import LiveExecutionState, StateReadError, default_state_path, load_emergency_events
from run_trade.emergency import emergency_reduce_on_refusal
from run_trade.executor import _resolve_strategy_target, run_strategy
from run_trade.session import _new_unique_fills, _persist_live_state, persist_emergency_fills
from run_trade.state_errors import StateConsistencyError

DATE = "2026-12-21"
FILL = {
    "instrument": "BTC-20270625-100000-P", "action": "sell",
    "filled_amount": 0.1, "average_price": 0.02, "fee": 0.0001,
}


def _save(status="confirmed", fills=None):
    _persist_live_state(
        decision_date=DATE, status=status, desired={}, actual={}, order_ids=[],
        phase="cash", regime="normal", fills=fills,
    )


@pytest.mark.parametrize(("fills", "gross"), [([FILL], 0.0), ([], 0.0019)])
def test_divergence_blocks_execution_and_confirmed_write(fills, gross):
    LiveExecutionState(
        decision_date=DATE, status="confirmed", phase="cash", fills=fills, gross_option_cashflow_btc=gross,
    ).save()
    before = default_state_path().read_bytes()
    with pytest.raises(StateConsistencyError, match=r"gross_option_cashflow_btc.*fills.*--adopt-state") as exc:
        _resolve_strategy_target({"execution": {}}, execute=True, actual={}, decision_date=DATE)
    assert isinstance(exc.value.__cause__, StateReadError)
    with pytest.raises(StateReadError, match="差额"):
        _save(fills=[dict(FILL, order_id="new")])
    assert default_state_path().read_bytes() == before


def test_divergence_runs_emergency_assessment_without_orders_below_limit(caplog):
    actual = {FILL["instrument"]: -0.1}
    LiveExecutionState(decision_date=DATE, status="partial", actual_positions=actual, fills=[FILL]).save()
    before = default_state_path().read_bytes()
    now = pd.Timestamp(DATE, tz="UTC")
    cache = {"underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=[now]), "snapshots": []}
    rebalancer, perp = Mock(), Mock()
    perp.spec = None
    with (
        patch("run_trade.executor._prepare_live_context", return_value=(rebalancer, perp, {"equity": 10.0}, actual)),
        patch("run_trade.executor.run_step1", return_value=cache),
        patch("run_trade.executor.decision_time_check", return_value=None),
        patch("run_trade.executor.emergency_reduce_on_refusal", wraps=partial(emergency_reduce_on_refusal, now=now)) as emergency,
        patch("run_trade.executor._execute_live_target") as execute_target,
        caplog.at_level("INFO", logger="run_trade.emergency"),
    ):
        assert run_strategy({"data": {}, "execution": {}}, execute=True) == 1
    emergency.assert_called_once()
    assert emergency.call_args.kwargs["execute"] is True
    assert emergency.call_args.kwargs["actual"] == actual
    assert "StateConsistencyError: gross_option_cashflow_btc" in emergency.call_args.kwargs["reason"]
    assert "未超线，不减仓" in caplog.text
    execute_target.assert_not_called()
    rebalancer.execute_rebalance.assert_not_called()
    perp.execute_plan.assert_not_called()
    assert default_state_path().read_bytes() == before


def test_partial_preserves_evidence_and_locks_on_divergence():
    LiveExecutionState(decision_date=DATE, status="partial", fills=[FILL]).save()
    new = dict(FILL, order_id="new")
    _save("partial", [new])
    state = LiveExecutionState.load()
    assert state.status == "partial" and state.manual_review_required
    assert state.fills == [FILL, new]
    assert state.gross_option_cashflow_btc == pytest.approx(0.0019)
    assert state.audit_log[-1]["kind"] == "cashflow_mismatch"


def test_migrated_cashflow_and_fee_exclude_perp():
    _save(fills=[FILL])
    path = default_state_path()
    payload = json.loads(path.read_text())
    payload["version"] = 1
    payload["actual_option_cashflow_btc"] = payload.pop("gross_option_cashflow_btc")
    path.write_text(json.dumps(payload))
    _save(fills=[dict(FILL, instrument="BTC-PERPETUAL"), dict(FILL, trade_id="t2")])
    state = LiveExecutionState.load()
    assert state.version == 2
    assert len(state.fills) == 3
    assert state.gross_option_cashflow_btc == pytest.approx(0.0038)


@pytest.mark.parametrize("field", ["trade_id", "trade_seq", "timestamp"])
def test_manual_fills_distinct_and_replay_safe(field):
    first = {**FILL, field: 1}
    second = {**FILL, field: 2}
    assert _new_unique_fills([first], [second, dict(second)]) == [second]
    assert _new_unique_fills([], [first, second, first]) == [first, second]


def test_manual_fills_same_timestamp_keep_distinct_prices_and_ignore_replays():
    first = dict(FILL, timestamp=1_798_000_000_000)
    second = dict(first, average_price=0.03)
    assert _new_unique_fills([], [first, second, dict(first), dict(second)]) == [first, second]
    assert _new_unique_fills([first, second], [dict(first), dict(second)]) == []


def test_trade_id_conflicts_and_order_id_precedence():
    first = dict(FILL, trade_id="t1")
    with pytest.raises(StateReadError, match="trade_id"):
        _new_unique_fills([first], [dict(first, fee=0)])
    assert not _new_unique_fills([dict(first, order_id=123)], [dict(first, order_id="123", trade_id="t2")])
    assert not _new_unique_fills([FILL], [dict(FILL)])


def test_emergency_fill_on_split_ledger_keeps_checkpoint_and_records_evidence():
    LiveExecutionState(decision_date=DATE, status="confirmed", phase="cash", fills=[FILL]).save()
    before = default_state_path().read_bytes()
    new = dict(FILL, action="buy", order_id="buyback")
    persist_emergency_fills([new], decision_date=DATE, audit={"kind": "emergency_reduce"})
    assert default_state_path().read_bytes() == before
    event, = load_emergency_events(default_state_path())
    assert event["manual_review_required"] and event["fills"] == [new]
    assert "gross_option_cashflow_btc" in event["state_problems"][0]


def test_roundoff_within_tolerance_keeps_incremental_cashflow():
    LiveExecutionState(decision_date=DATE, status="partial", fills=[FILL], gross_option_cashflow_btc=0.0019000001).save()
    _save(fills=[dict(FILL, order_id="new")])
    assert LiveExecutionState.load().gross_option_cashflow_btc == pytest.approx(0.0038000001, abs=1e-12)
