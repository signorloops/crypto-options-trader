"""应急撤单只接本地 SimExchange 或离线桩。"""

import json
import logging
import sys
from unittest.mock import Mock

import pytest

from config.environment import live_environment
from execution.environment import check_live_environment, environment_marker_path, live_artifacts, live_command_locks
from execution.live_state import default_state_path
from run_trade import cli
from run_trade.monitor import live_history_exists
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import PERP, StaticMarket


@pytest.fixture
def account(tmp_path, monkeypatch, caplog):
    cfg = {
        "deribit": {"host": "https://offline.invalid", "testnet": True, "api_key": "fake-id", "api_secret": "fake-secret"},
        "execution": {"order_label_prefix": "ours"},
    }
    exchange = SimExchange(tmp_path / "sim.json", StaticMarket())
    monkeypatch.setattr("deribit.executor.DeribitRest", rest_class(exchange))
    monkeypatch.setattr(cli, "log_setup", lambda **kw: None)
    monkeypatch.setattr(cli, "ensure_output_dirs", lambda: None)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "legacy_config_drift", lambda cfg: [])
    caplog.set_level(logging.INFO)
    return cfg, exchange


def invoke(monkeypatch, *extra):
    monkeypatch.setattr(sys, "argv", ["cot", "--cancel-open-orders", *extra])
    return cli.main()


def seed(exchange, label="ours-a", *, perp=False, price=0.0001):
    symbol = PERP if perp else next(iter(exchange.market.options))
    return exchange.private_get("private/buy", {
        "instrument_name": symbol, "amount": 2, "contracts": 2, "type": "limit", "price": price, "label": label,
    })["order"]["order_id"]


def audit_records():
    def reject(token):
        raise ValueError(f"非法 JSON 常量 {token}")

    data = default_state_path().with_name("emergency_cancel.jsonl").read_text()
    return [json.loads(line, parse_constant=reject) for line in data.splitlines()]


def test_preview_and_cancel_only_our_open_remainders(account, monkeypatch, caplog):
    _, exchange = account
    exchange.inject("partial_only", 1)
    option = seed(exchange, price=1)
    perp = seed(exchange, "ours-b", perp=True)
    foreign = [seed(exchange, label) for label in ("ours2-x", "xours-a", "manual", "")]
    foreign.append(seed(exchange, "cot-b", perp=True))
    filled = seed(exchange, price=1)
    before = exchange.load()
    assert before["orders"][option]["filled_amount"] == 1
    assert invoke(monkeypatch, "--dry-run") == 0
    assert exchange.load() == before
    assert not environment_marker_path().exists()
    assert all(oid in caplog.text for oid in [option, perp])
    assert all(oid not in caplog.text for oid in [*foreign, filled])

    assert invoke(monkeypatch) == 0
    after = exchange.load()
    assert environment_marker_path().exists()
    assert after["positions"] == before["positions"]
    assert after["submits"] == before["submits"]
    assert all(after["orders"][oid] == before["orders"][oid] for oid in [*foreign, filled])
    assert all(after["orders"][oid]["order_state"] == "cancelled" for oid in (option, perp))
    assert not default_state_path().exists()
    audit = default_state_path().with_name("emergency_cancel.jsonl").read_text()
    assert "fake-secret" not in audit and "fake-id" not in audit
    records = audit_records()
    confirmed = [r for r in records if r["event"] == "cancelled"]
    assert [(r["filled_amount"], r["partial_fill"]) for r in confirmed] == [(1, True), (0, False)]
    assert not live_history_exists()
    for oid in (option, perp):
        assert [r["event"] for r in records if r.get("order_id") == oid] == ["attempt", "cancelled"]
    assert invoke(monkeypatch) == 0
    assert exchange.load() == after


def test_cancel_race_is_not_success_and_next_order_still_cancelled(account, monkeypatch):
    _, exchange = account
    exchange.inject("cancel_race", 1)
    first = seed(exchange)
    second = seed(exchange, perp=True)
    assert invoke(monkeypatch) == 1
    assert exchange.orders()[first]["order_state"] == "filled"
    assert exchange.orders()[second]["order_state"] == "cancelled"
    race, = [r for r in audit_records() if r["event"] == "unconfirmed"]
    assert (race["order_id"], race["order_state"], race["filled_amount"]) == (first, "filled", 2)
    assert race["error"] == "ApiError"


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_binding_mismatch_blocks_before_query(account, monkeypatch, extra):
    cfg, exchange = account
    check_live_environment(cfg, bind=True)
    cfg["deribit"]["api_key"] = "another"
    assert invoke(monkeypatch, *extra) == 1
    assert not exchange.state_path.exists()


def test_old_unbound_and_held_lock_and_config_drift(account, monkeypatch):
    cfg, exchange = account
    with live_command_locks(cfg):
        assert invoke(monkeypatch) == 1
    default_state_path().write_text("{}")
    assert invoke(monkeypatch) == 1
    default_state_path().unlink()
    monkeypatch.setattr(cli, "legacy_config_drift", lambda cfg: ["execution.order_label_prefix"])
    assert invoke(monkeypatch) == 1
    assert invoke(monkeypatch, "--dry-run") == 1
    assert not exchange.state_path.exists()


def test_mainnet_guard_offline_requires_typed_word(account, monkeypatch):
    cfg, exchange = account
    cfg["deribit"]["testnet"] = False
    oid = seed(exchange)
    stdin = Mock()
    monkeypatch.setattr(sys, "stdin", stdin)
    stdin.isatty.return_value = False
    assert invoke(monkeypatch) == 1
    stdin.isatty.return_value = True
    stdin.readline.return_value = "yes\n"
    assert invoke(monkeypatch) == 1
    assert exchange.orders()[oid]["order_state"] == "open"
    stdin.readline.return_value = "MAINNET\n"
    assert invoke(monkeypatch) == 0
    assert exchange.orders()[oid]["order_state"] == "cancelled"


@pytest.mark.parametrize("args", [
    ["--execute", "--dry-run"], ["--cancel-open-orders", "--execute"], ["--cancel-open-orders", "--yes-mainnet"],
])
def test_reject_ambiguous_flags(account, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["cot", *args])
    with pytest.raises(SystemExit, match="2"):
        cli.main()


@pytest.mark.parametrize("prefix", ["", "  ", None, 123])
def test_reject_unsafe_prefix(account, monkeypatch, prefix):
    cfg, exchange = account
    cfg["execution"]["order_label_prefix"] = prefix
    assert invoke(monkeypatch) == 1
    assert not exchange.state_path.exists()


def test_ignore_wrong_instrument_and_terminal_rows(account, monkeypatch):
    _, exchange = account
    oid = seed(exchange)
    state = exchange.load()
    for index, symbol in enumerate(("BTC-25DEC26", "ETH-25DEC26-5000-C", "ETH-PERPETUAL")):
        key = f"other-{index}"
        state["orders"][key] = dict(state["orders"][oid], order_id=key, instrument_name=symbol)
    exchange.save(state)
    assert invoke(monkeypatch) == 0
    assert [o["order_state"] for o in exchange.orders().values()] == ["cancelled", "open", "open", "open"]


@pytest.mark.parametrize("bad", [None, {}, [None]])
def test_invalid_second_snapshot_aborts_before_cancel(account, monkeypatch, bad):
    _, exchange = account
    oid = seed(exchange)
    get = exchange.private_get
    monkeypatch.setattr(exchange, "private_get", lambda m, p: bad if m.endswith("_by_instrument") else get(m, p))
    assert invoke(monkeypatch) == 1
    assert exchange.orders()[oid]["order_state"] == "open"


def test_failed_audit_prevents_cancel(account, monkeypatch):
    _, exchange = account
    oid = seed(exchange)
    check_live_environment(account[0], bind=True)
    default_state_path().with_name("emergency_cancel.jsonl").mkdir()
    assert invoke(monkeypatch) == 1
    assert exchange.orders()[oid]["order_state"] == "open"


@pytest.mark.parametrize("reply", ["wrong_id", "still_open", "missing"])
def test_bad_receipt_or_remaining_order_returns_failure(account, monkeypatch, reply):
    _, exchange = account
    oid = seed(exchange)
    get = exchange.private_get
    calls = []

    def stub(method, params):
        calls.append(method)
        if method != "private/cancel":
            return get(method, params)
        if reply == "still_open":
            return {"order_id": oid, "order_state": "cancelled"}
        result = get(method, params)
        return None if reply == "missing" else dict(result, order_id="wrong")

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    assert calls.count("private/cancel") == 1
    assert calls.count("private/get_order_state") == 1
    assert set(calls) == {"private/cancel", "private/get_order_state", "private/get_open_orders_by_currency", "private/get_open_orders_by_instrument"}


def test_match_effective_label_and_skip_terminal_rows(account, monkeypatch):
    cfg, exchange = account
    cfg["execution"]["order_label_prefix"] = "a" * 25
    oid = seed(exchange, "a" * 24 + "-abc")
    get = exchange.private_get

    def stub(method, params):
        rows = get(method, params)
        if method.endswith("_by_currency"):
            rows.append(dict(exchange.orders()[oid], order_id="closed", order_state="filled"))
        return rows

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 0
    assert exchange.orders()[oid]["order_state"] == "cancelled"


@pytest.mark.parametrize("state", ["open", "untriggered", "filled", "rejected", None, ""])
def test_receipt_cannot_override_final_state(account, monkeypatch, state):
    _, exchange = account
    oid = seed(exchange)
    get = exchange.private_get

    def stub(method, params):
        result = get(method, params)
        if method == "private/get_order_state":
            return dict(result, order_state=state, filled_amount="1.5")
        return result

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    record, = [r for r in audit_records() if r["event"] == "unconfirmed"]
    assert (record["order_id"], record["order_state"], record["filled_amount"]) == (oid, state, 1.5)
    assert not live_history_exists()


@pytest.mark.parametrize("method", ["private/cancel", "private/get_order_state"])
@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -1, True, "bad", "missing"])
def test_invalid_amount_fails_with_strict_json_evidence(account, monkeypatch, method, bad):
    _, exchange = account
    seed(exchange)
    get = exchange.private_get

    def stub(m, params):
        result = get(m, params)
        if m == method:
            if bad == "missing":
                del result["filled_amount"]
            else:
                result["filled_amount"] = bad
        return result

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    record, = [r for r in audit_records() if r["event"] == "unconfirmed"]
    assert record["order_state"] == "cancelled"
    key = "cancel_filled_amount" if method == "private/cancel" else "filled_amount"
    expected = None if bad == "missing" else repr(bad) if isinstance(bad, float) else bad
    assert record[key] == expected


@pytest.mark.parametrize("bad", ["error", "wrong_id", "malformed"])
def test_state_lookup_failure_does_not_block_other_orders(account, monkeypatch, bad):
    _, exchange = account
    first = seed(exchange)
    second = seed(exchange, perp=True)
    get = exchange.private_get

    def stub(method, params):
        if method == "private/get_order_state" and params["order_id"] == first:
            if bad == "error":
                raise RuntimeError("fake-secret")
            return None if bad == "malformed" else dict(exchange.orders()[first], order_id="other")
        return get(method, params)

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    records = audit_records()
    assert "fake-secret" not in str(records)
    assert [(r["order_id"], r["event"]) for r in records if r["event"] in ("unconfirmed", "cancelled")] == [
        (first, "unconfirmed"), (second, "cancelled"),
    ]


def test_foreign_ids_are_ignored_before_validation(account, monkeypatch):
    _, exchange = account
    oid = seed(exchange)
    get = exchange.private_get

    def stub(method, params):
        rows = get(method, params)
        if method.endswith("_by_currency"):
            rows[:0] = [{"label": "ours2-x", "order_id": value} for value in (None, "null", oid, oid)]
        return rows

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 0
    assert exchange.orders()[oid]["order_state"] == "cancelled"


def test_bad_matching_rows_are_reported_without_blocking_valid_orders(account, monkeypatch, caplog):
    _, exchange = account
    oid = seed(exchange)
    get = exchange.private_get
    row = exchange.orders()[oid]
    bad = [dict(row, order_id=value) for value in (None, True, "None", " null ", " ", 0, 123, " 123 ")]
    bad.extend([
        dict(row, order_id="trigger", order_state="untriggered"),
        dict(row, order_id="month", instrument_name="BTC-25FOO26-50000-C"),
        dict(row, order_id="date", instrument_name="BTC-20260230-50000-C"),
        dict(row, order_id="empty", instrument_name=None),
        dict(row, order_id="malformed", instrument_name="invalid"),
    ])

    def stub(method, params):
        result = get(method, params)
        if method.endswith("_by_currency"):
            return bad + result
        if method.endswith("_by_instrument"):
            return [{"label": "ours-a", "order_state": "open", "instrument_name": PERP}]
        return result

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch, "--dry-run") == 1
    assert not default_state_path().with_name("emergency_cancel.jsonl").exists()
    assert exchange.orders()[oid]["order_state"] == "open"
    assert invoke(monkeypatch) == 1
    assert exchange.orders()[oid]["order_state"] == "cancelled"
    records = audit_records()
    assert [r["order_id"] for r in records if r["event"] == "attempt"] == [oid]
    for snapshot in (records[0], records[-1]):
        assert {"trigger", "month", "date", "empty", "malformed", "123"} <= {r["order_id"] for r in snapshot["unhandled"]}
        assert all(r["reason"] for r in snapshot["unhandled"])
    assert any(r.levelno == logging.ERROR and "trigger" in r.message for r in caplog.records)


@pytest.mark.parametrize("bound", [True, False])
def test_cancel_journal_alone_blocks_environment_change(account, monkeypatch, bound):
    cfg, exchange = account
    assert invoke(monkeypatch) == 0
    path = default_state_path().with_name("emergency_cancel.jsonl")
    before = path.read_bytes()
    assert live_artifacts() == [path]
    if not bound:
        environment_marker_path().unlink()
    cfg["deribit"]["api_key"] = "other-account"
    get = Mock(side_effect=AssertionError)
    monkeypatch.setattr(exchange, "private_get", get)
    assert invoke(monkeypatch, "--dry-run") == 1
    assert invoke(monkeypatch) == 1
    get.assert_not_called()
    assert environment_marker_path().exists() is bound
    assert path.read_bytes() == before


@pytest.mark.parametrize("length", [24, 25])
def test_confirm_banner_uses_resolved_environment_and_prefix(account, monkeypatch, caplog, length):
    cfg, _ = account
    cfg["deribit"].update(testnet=False, host="https://Offline.Invalid/api/v2")
    cfg["execution"]["order_label_prefix"] = "x" * length
    env = live_environment(cfg)
    stdin = Mock()
    monkeypatch.setattr(sys, "stdin", stdin)
    stdin.readline.return_value = "no\n"
    assert invoke(monkeypatch) == 1
    stdin.readline.assert_called_once()
    for key, value in env.as_dict().items():
        assert f"{key}={value}" in caplog.text
    assert "x" * 24 in caplog.text and "x" * 25 not in caplog.text
    assert ("截断" in caplog.text) == (length > 24)
    assert "fake-id" not in caplog.text and "fake-secret" not in caplog.text


@pytest.mark.parametrize("invalid", ["prefix", "host"])
def test_invalid_cancel_target_fails_before_prompt(account, monkeypatch, invalid):
    cfg, _ = account
    cfg["deribit"]["testnet"] = False
    if invalid == "prefix":
        cfg["execution"]["order_label_prefix"] = " "
    else:
        cfg["deribit"]["host"] = "https://test.deribit.com"
    stdin = Mock()
    monkeypatch.setattr(sys, "stdin", stdin)
    assert invoke(monkeypatch) == 1
    stdin.readline.assert_not_called()
    assert not environment_marker_path().exists()


def test_recheck_error_recorded_and_existing_lock_history_preserved(account, monkeypatch):
    cfg, exchange = account
    with live_command_locks(cfg):
        pass
    seed(exchange)
    get = exchange.private_get
    snapshots = 0

    def stub(method, params):
        nonlocal snapshots
        if method.endswith("_by_currency"):
            snapshots += 1
            if snapshots == 2:
                raise RuntimeError("offline")
        return get(method, params)

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    assert [r["event"] for r in audit_records()] == ["snapshot", "attempt", "cancelled", "recheck_error"]
    assert live_history_exists()


def test_attempt_audit_failure_aborts_batch(account, monkeypatch):
    _, exchange = account
    seed(exchange)
    seed(exchange, perp=True)
    before = exchange.load()

    def fail_attempt(path, data):
        if json.loads(data)["event"] == "attempt":
            raise OSError("offline")

    monkeypatch.setattr("execution.emergency_cancel.durable_append_line", fail_attempt)
    assert invoke(monkeypatch) == 1
    assert exchange.load() == before
    assert not live_history_exists()


def test_integer_order_id_normalized_and_recheck_issue_fails(account, monkeypatch):
    _, exchange = account
    oid = seed(exchange)
    row = dict(exchange.orders()[oid], order_id=123)
    calls = []

    def stub(method, params):
        if method.endswith("_by_currency"):
            return [dict(row, order_state="untriggered")] if calls else [row]
        if method.endswith("_by_instrument"):
            return []
        calls.append((method, params["order_id"]))
        return dict(row, order_state="cancelled")

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    assert calls == [("private/cancel", "123"), ("private/get_order_state", "123")]
    assert audit_records()[-1]["unhandled"][0]["order_id"] == "123"


def test_cancel_and_verify_normalizes_cancel_amount_and_rejects_mismatch(account, monkeypatch):
    """C2-FIX-C1：两步回包成交量均归一化为 float，不一致时判 unconfirmed 且不阻塞其余挂单。"""
    _, exchange = account
    first = seed(exchange)
    second = seed(exchange, perp=True)
    get = exchange.private_get

    def stub(method, params):
        result = get(method, params)
        if params.get("order_id") == first:
            if method == "private/cancel":
                return dict(result, order_state="cancelled", filled_amount="0.5")
            if method == "private/get_order_state":
                return dict(result, order_state="cancelled", filled_amount=1.0)
        if params.get("order_id") == second:
            if method == "private/cancel":
                return dict(result, order_state="cancelled", filled_amount="0.25")
            if method == "private/get_order_state":
                return dict(result, order_state="cancelled", filled_amount=0.25)
        return result

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    records = audit_records()
    unconfirmed, = [r for r in records if r["event"] == "unconfirmed"]
    assert unconfirmed["order_id"] == first
    assert unconfirmed["mismatch"] == "filled_amount"
    assert isinstance(unconfirmed["cancel_filled_amount"], float)
    assert (unconfirmed["cancel_filled_amount"], unconfirmed["filled_amount"]) == (0.5, 1.0)
    cancelled, = [r for r in records if r["event"] == "cancelled"]
    assert cancelled["order_id"] == second
    assert isinstance(cancelled["cancel_filled_amount"], float)
    assert (cancelled["cancel_filled_amount"], cancelled["filled_amount"], cancelled["partial_fill"]) == (0.25, 0.25, True)


@pytest.mark.parametrize("dup_rows_spec", [
    [("open", None), ("filled", None)],
    [("filled", None), ("open", None)],
    [("open", "ETH-25DEC26-5000-C"), ("open", None)],
    [("open", None), ("open", "ETH-25DEC26-5000-C")],
])
def test_duplicate_id_detection_is_order_independent_across_skipped_rows(account, monkeypatch, dup_rows_spec):
    """C2-FIX-C2：同 ID 混有终态/跨币种行与 open 行时，无论排列顺序均隔离至 unhandled 且不撤销。"""
    _, exchange = account
    valid = seed(exchange)
    get = exchange.private_get
    template = dict(exchange.orders()[valid], order_id="dup-1")
    cancelled_ids = []

    def stub(method, params):
        if method == "private/cancel":
            cancelled_ids.append(params["order_id"])
            return get(method, params)
        rows = get(method, params)
        if method.endswith("_by_currency"):
            dup_rows = [
                dict(template, order_state=state, **({"instrument_name": sym} if sym else {}))
                for state, sym in dup_rows_spec
            ]
            return dup_rows + rows
        return rows

    monkeypatch.setattr(exchange, "private_get", stub)
    assert invoke(monkeypatch) == 1
    assert cancelled_ids == [valid]
    assert exchange.orders()[valid]["order_state"] == "cancelled"
    snapshot = audit_records()[0]
    assert any(r["order_id"] == "dup-1" and r["reason"] == "重复订单 ID" for r in snapshot["unhandled"])


def test_bind_environment_after_cancel_only_does_not_forge_live_history(account, monkeypatch):
    """C2-FIX-C3：全新目录仅跑过 --cancel-open-orders 后再 --bind-environment，不伪造实盘历史。"""
    cfg, _ = account
    assert invoke(monkeypatch) == 0
    assert not live_history_exists()
    assert live_artifacts() == [default_state_path().with_name("emergency_cancel.jsonl")]

    cfg["deribit"]["api_key"] = "rotated-key"
    monkeypatch.setattr(sys, "argv", ["cot", "--bind-environment"])
    assert cli.main() == 0
    assert not live_history_exists()

    # 已有交易产物（如 execution_state.json）时，--bind-environment 仍会标记实盘历史
    default_state_path().write_text("{}")
    cfg["deribit"]["api_key"] = "rotated-key-2"
    monkeypatch.setattr(sys, "argv", ["cot", "--bind-environment"])
    assert cli.main() == 0
    assert live_history_exists()
