"""应急撤单只接本地 SimExchange 或离线桩。"""

import json
import logging
import sys
from unittest.mock import Mock

import pytest

from execution.environment import check_live_environment, environment_marker_path, live_command_locks
from execution.live_state import default_state_path
from run_trade import cli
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
    records = [json.loads(line) for line in audit.splitlines()]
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
    assert "unconfirmed" in default_state_path().with_name("emergency_cancel.jsonl").read_text()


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


@pytest.mark.parametrize("bad", [None, {}, [None], [{"label": "ours-a", "order_state": "open", "instrument_name": PERP}]])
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
    default_state_path().with_name("emergency_cancel.jsonl").mkdir(parents=True)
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
    assert set(calls) == {"private/cancel", "private/get_open_orders_by_currency", "private/get_open_orders_by_instrument"}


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
