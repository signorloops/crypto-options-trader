"""离线验证实盘配置、只读计划、账户范围与模拟目录。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from conftest import FakeDeribitRest, make_rebalancer

from config.loader import live_config_hash, live_config_json, load_config
from execution.environment import check_live_environment
from execution.live_state import LiveExecutionState, StateContentError, StateReadError, default_state_path
from run_trade.executor import _resolve_strategy_target, run_strategy
from run_trade.monitor import run_monitor
from run_trade.session import _persist_live_state
from scripts.sim_exchange.__main__ import _check_directory
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import StaticMarket


def test_environment_layers_and_config_audit(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("config.loader.CONFIG_DIR", tmp_path)
    (tmp_path / "default.yaml").write_text("factor: {iv_rank_window: 2}")
    (tmp_path / "overrides.yaml").write_text("factor: {iv_rank_window: 45, write_detail_csv: true}")
    (tmp_path / "account.yaml").write_text(
        "factor: {iv_rank_window: 50}\nderibit: {testnet: true, api_key: file-key, api_secret: hidden-secret}"
    )
    monkeypatch.setenv("DERIBIT_API_KEY", "env-key")
    monkeypatch.setenv("COT_ALERT_WEBHOOK_URL", "https://example.invalid/private-token")
    cfg = load_config(require_testnet_account=True)
    assert "overrides.yaml" in caplog.text
    assert cfg["factor"]["iv_rank_window"] == 50
    assert cfg["factor"]["write_detail_csv"] is True
    assert cfg["deribit"]["api_key"] == "env-key"
    assert cfg["margin"]["leg_notional_pct"] > 0
    assert not any(secret in live_config_json(cfg) for secret in ("env-key", "hidden-secret", "private-token"))
    digest = live_config_hash(cfg)
    cfg["deribit"]["api_key"] = "rotated"
    cfg["account"]["equity_btc"] += 1
    assert live_config_hash(cfg) == digest
    path = tmp_path / "state"
    save = LiveExecutionState.save
    with patch.object(LiveExecutionState, "load", return_value=None), patch.object(LiveExecutionState, "save", lambda st: save(st, path)):
        _persist_live_state(decision_date="2026-01-01", status="confirmed", actual={}, desired={},
                            order_ids=[], phase="cash", regime="normal", config_hash=digest)
    st = LiveExecutionState.load(path)
    assert st.config_hash == digest
    cfg["factor"]["iv_rank_window"] += 1
    with patch.object(LiveExecutionState, "load", return_value=st):
        _resolve_strategy_target(cfg, execute=True, actual={}, decision_date=st.decision_date)
    assert "生效配置与上次执行不同" in caplog.text


@pytest.mark.parametrize("account", [None, "deribit: {testnet: false}", "deribit: {testnet: 'true'}", "deribit: {api_key: example}"])
def test_drill_needs_explicit_testnet_account(tmp_path, monkeypatch, account):
    monkeypatch.setattr("config.loader.CONFIG_DIR", tmp_path)
    (tmp_path / "overrides.yaml").write_text("deribit: {testnet: true}")
    if account:
        (tmp_path / "account.yaml").write_text(account)
    with pytest.raises(ValueError, match=r"account\.yaml"):
        load_config(require_testnet_account=True)


def test_directory_requires_marker_and_rejects_foreign_state_or_symlinks(tmp_path):
    with pytest.raises(SystemExit, match="sim_marker"):
        _check_directory(tmp_path)
    (tmp_path / ".sim_marker").touch()
    assert _check_directory(tmp_path) == tmp_path.resolve()
    live = tmp_path / "live"
    live.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(SystemExit, match="符号链接"):
        _check_directory(tmp_path)
    live.unlink()
    live.mkdir()
    for name in ("execution_state.json", "execution_state.json.bak"):
        path = live / name
        path.write_text('{"phase":"cash"}')
        with pytest.raises(SystemExit, match="拒绝覆盖"):
            _check_directory(tmp_path)
        assert json.loads(path.read_text())["phase"] == "cash"
        path.unlink()


@pytest.mark.parametrize("other", ["BTC-25DEC26", "ETH-PERPETUAL", "ETH-25DEC26-3000-P", "BTC_USDC-25DEC26-90000-P"])
def test_unmanaged_positions_stop_before_market_or_orders(other):
    cfg = load_config()
    cfg["deribit"]["testnet"] = True
    rest = MagicMock(spec=["assert_clock_synced", "private_get"])
    rest.private_get.return_value = [{"size": 1, "kind": "option" if other.endswith("-P") else "future", "instrument_name": other}]
    with patch("deribit.executor.DeribitRest", return_value=rest), patch("run_trade.executor.run_step1") as collect:
        assert run_strategy(cfg, execute=True) == 1
    rest.private_get.assert_called_once_with("private/get_positions", {"currency": "any"})
    collect.assert_not_called()


def test_only_managed_contracts_pass_and_invalid_response_fails():
    rest = FakeDeribitRest(positions=[
        {"kind": "option", "instrument_name": "BTC-25DEC26-90000-P", "size": -1},
        {"kind": "future", "instrument_name": "BTC-PERPETUAL", "size": 10},
        {"kind": "future", "instrument_name": "BTC-25DEC26", "size": 0},
    ])
    r = make_rebalancer(rest)
    r.assert_strategy_positions()
    rest.positions = [{"instrument_name": "BTC-PERPETUAL", "size": "nan"}]
    with pytest.raises(RuntimeError):
        r.assert_strategy_positions()


def test_plan_uses_in_memory_chain_and_never_writes_live_files(tmp_path, monkeypatch):
    cfg = load_config()
    cfg["factor"]["write_detail_csv"] = True
    cfg["deribit"]["testnet"] = True
    cfg["data"]["append_history"] = False
    exchange = SimExchange(tmp_path / "exchange.json", StaticMarket())
    fake = rest_class(exchange)
    monkeypatch.setattr("deribit.executor.DeribitRest", fake)
    monkeypatch.setattr("step1_data.DeribitRest", fake)
    monkeypatch.setattr("step2_factor.FACTOR_DETAIL_PATH", tmp_path / "detail.csv")
    with (
        patch.object(LiveExecutionState, "load", return_value=None),
        patch("step1_data.save_cache") as save,
        patch("run_trade.executor.load_cache") as reload_cache,
        patch("step2_factor.load_cache") as reload_factor,
        patch("run_trade.executor._projected_margin_allowed", return_value=True),
    ):
        assert run_strategy(cfg, execute=False) == 0
    save.assert_not_called()
    reload_cache.assert_not_called()
    reload_factor.assert_not_called()
    assert not (tmp_path / "detail.csv").exists()
    assert not exchange.orders()


def test_monitor_reports_unreadable_state_and_index_failure():
    now = pd.Timestamp("2026-12-10 12:00", tz="UTC")
    reb = MagicMock()
    reb.get_account_summary.return_value = {"equity": 1}
    reb.get_open_orders.return_value = []
    reb.rest.private_get.return_value = []
    reb.rest.public_get.side_effect = RuntimeError("index unavailable")
    backup = LiveExecutionState(decision_date="2026-12-10")
    backup.recovered_from_backup = True
    for state, text in [(backup, ".bak"), (StateReadError("状态不可读"), "状态不可读")]:
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=reb),
            patch("run_trade.session._actual_positions", return_value={}),
            patch.object(LiveExecutionState, "load", side_effect=[state]),
            patch("run_trade.alerts.send_monitor_alert") as send,
        ):
            assert run_monitor(load_config(), now=now) == 2
            alerts = send.call_args.args[1].alerts
            assert any("指数价" in msg for msg in alerts)
            assert any(text in msg for msg in alerts)


@pytest.mark.parametrize("field", ["actual_positions", "desired_positions"])
def test_monitor_reports_invalid_position_symbol_as_content_alert(field):
    cfg = load_config()
    cfg["deribit"].update(testnet=True, api_key="offline-id")
    check_live_environment(cfg, bind=True)
    LiveExecutionState(decision_date="2026-12-10").save()
    path = default_state_path()
    payload = json.loads(path.read_text())
    symbol = "BTC-20260230-85000-P"
    payload[field] = {symbol: -1}
    path.write_text(json.dumps(payload))
    rest = FakeDeribitRest()
    rest.public_get = MagicMock(return_value={"index_price": 60000})
    with (
        patch("deribit.executor.DeribitRest", return_value=rest),
        patch("run_trade.alerts.send_monitor_alert") as send,
    ):
        assert run_monitor(cfg, now=pd.Timestamp("2026-12-10 12:00", tz="UTC")) == 2
        assert any("本地状态不可用" in msg and field in msg and symbol in msg for msg in send.call_args.args[1].alerts)


def test_monitor_with_committed_strategy_fetches_actual_quotes():
    now = pd.Timestamp("2026-12-10 12:00", tz="UTC")
    reb = MagicMock()
    reb.get_account_summary.return_value = {"equity": 1}
    reb.rest.public_get.return_value = {"index_price": 60000}
    # 审计 B-06：挂单查询回包必须是 list（MagicMock 不能证明「无挂单」）
    reb.rest.private_get.return_value = []
    reb.get_open_orders.return_value = []
    reb.strategy_position_problems.return_value = []
    sym = "BTC-18DEC26-90000-P"
    st = LiveExecutionState(decision_date="2026-12-10", strategy={"shorts": []}, actual_positions={sym: -1})
    with (
        patch("deribit.executor.OptionsRebalancer", return_value=reb),
        patch("run_trade.session._actual_positions", return_value=st.actual_positions),
        patch.object(LiveExecutionState, "load", return_value=st),
        patch("run_trade.alerts.send_monitor_alert") as send,
    ):
        assert run_monitor(load_config(), now=now) == 2
        reb.rest.public_get.assert_any_call("public/ticker", {"instrument_name": sym})
        assert any("紧急减仓线" in msg for msg in send.call_args.args[1].alerts)


def test_bad_state_refuses_empty_account_without_emergency_or_overwrite(tmp_path):
    path = tmp_path / "execution_state.json"
    path.write_text("truncated")
    load = LiveExecutionState.load
    cache = {"underlying_close": pd.DataFrame({"BTC": [100_000]}, index=pd.to_datetime(["2026-01-01"]))}
    with (
        patch("run_trade.executor._prepare_live_context", return_value=(None, None, {}, {})),
        patch("run_trade.executor.run_step1", return_value=cache),
        patch("run_trade.executor.decision_time_check", return_value=None),
        patch.object(LiveExecutionState, "load", side_effect=lambda: load(path)),
        patch.object(LiveExecutionState, "save") as save,
        patch("run_trade.executor.emergency_reduce_on_refusal") as emergency,
        patch("run_trade.executor._resolve_cold_start") as cold_start,
    ):
        assert run_strategy(load_config(), execute=True) == 1
    cold_start.assert_not_called()
    emergency.assert_not_called()
    save.assert_not_called()
    assert path.read_text() == "truncated"


# 合法 JSON、字段非法（复审 B-2）：P3-5 之外的其余 load() 调用方不得崩出未分类异常，
# 也不得把它当成「无本地状态 = 空账户」。
_SYM = "BTC-18DEC26-90000-P"
_CORRUPT_STATES = {
    "actual_positions 是 list": {"decision_date": "2026-12-10", "status": "confirmed",
                                 "actual_positions": [[_SYM, -1]], "fills": []},
    "strategy 短腿缺 quote": {"decision_date": "2026-12-10", "status": "confirmed",
                            "actual_positions": {_SYM: -1}, "fills": [],
                            "strategy": {"shorts": [{"tenor": "weekly"}]}},
    "status 非法": {"decision_date": "2026-12-10", "status": "done", "actual_positions": {_SYM: -1}, "fills": []},
}


def _redirect_load(path):
    load = LiveExecutionState.load
    return patch.object(LiveExecutionState, "load", side_effect=lambda *_a, **kw: load(path, **kw))


@pytest.mark.parametrize("name", list(_CORRUPT_STATES))
def test_monitor_alerts_on_corrupt_state_without_crash_or_empty_account(tmp_path, name):
    path = tmp_path / "execution_state.json"
    path.write_text(json.dumps(_CORRUPT_STATES[name]))
    reb = MagicMock()
    reb.get_account_summary.return_value = {"equity": 1, "maintenance_margin": 0.01}
    reb.get_open_orders.return_value = []
    reb.rest.private_get.return_value = []
    reb.rest.public_get.side_effect = lambda method, params: (
        {"index_price": 100_000} if method == "public/get_index_price" else {}
    )
    with (
        patch("deribit.executor.OptionsRebalancer", return_value=reb),
        patch("run_trade.session._actual_positions", return_value={_SYM: -1.0}),
        patch("execution.lock.live_execution_lock_age", return_value=None),
        _redirect_load(path),
        patch("run_trade.alerts.send_monitor_alert") as send,
    ):
        assert run_monitor(load_config(), now=pd.Timestamp("2026-12-10 12:00", tz="UTC")) == 2
    report = send.call_args.args[1]
    assert any("内容非法" in msg for msg in report.alerts), report.alerts
    assert not any("无本地实盘状态" in msg for msg in report.alerts + report.info)
    assert any("按交易所仓位估算" in msg for msg in report.info), "压力损失退回按交易所仓位估算"
    assert json.loads(path.read_text()) == _CORRUPT_STATES[name]


@pytest.mark.parametrize("name", list(_CORRUPT_STATES))
def test_status_and_adopt_refuse_corrupt_state_with_named_fields(tmp_path, name):
    from run_trade.cli import show_status
    from run_trade.session import adopt_live_state

    path = tmp_path / "execution_state.json"
    path.write_text(json.dumps(_CORRUPT_STATES[name]))
    reb = MagicMock()
    reb.get_open_orders.return_value = []
    reb.rest.private_get.return_value = []
    perp = MagicMock(symbol="BTC-PERPETUAL")
    field_name = name.split()[0]
    with (
        _redirect_load(path),
        patch.object(LiveExecutionState, "save") as save,
        patch("run_trade.session._prepare_live_context", return_value=(reb, perp, {}, {_SYM: -1.0})),
        patch("run_trade.session.pd.Timestamp.now", return_value=pd.Timestamp("2026-12-10 12:00", tz="UTC")),
    ):
        for call in (lambda: show_status(load_config()), lambda: adopt_live_state(load_config())):
            with pytest.raises(StateContentError) as info:
                call()
            assert any(problem.startswith(field_name) for problem in info.value.problems), info.value.problems
            assert not isinstance(info.value, StateReadError)
    save.assert_not_called()
    assert json.loads(path.read_text()) == _CORRUPT_STATES[name]
