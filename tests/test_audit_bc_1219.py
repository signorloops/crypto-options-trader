"""12 月 19 日复审回归。只使用离线请求、虚构凭据和临时目录。"""

import os
import time
from unittest.mock import patch
from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests
from urllib3.exceptions import MaxRetryError

import config.paths as paths
from execution.lock import live_execution_lock, live_execution_lock_age, mark_live_lock_history
from run_trade.alerts import sanitize_monitor_text, send_monitor_alert
from run_trade.monitor import MonitorReport, evaluate_monitor, live_history_exists, run_monitor

NOW = pd.Timestamp("2026-12-19 09:20", tz="UTC")


@pytest.mark.parametrize("tail", [
    "/bot123:%48ookSample/sendMessage",
    "/hook/HookSample?sig=QuerySample&text=a%2fb",
    "/hook/HookSample?sig=QuerySample&text=中文 空格",
])
def test_prepared_webhook_components(tail):
    url = "https://hooks.invalid" + tail
    prepared = requests.Request("POST", url).prepare()
    parts = urlsplit(prepared.url)
    text = "risk " + " ".join([url, prepared.url, prepared.path_url, parts.path, parts.query])
    clean = sanitize_monitor_text({"monitor": {"webhook_url": url}}, text)
    assert "risk" in clean
    assert "HookSample" not in clean
    assert "QuerySample" not in clean


def test_send_failure_omits_exception_body(caplog):
    url = "https://hooks.invalid/bot123:%48ookSample/sendMessage?sig=QuerySample&text=a%2fb"

    def fail(url, **kwargs):
        target = requests.Request("POST", url).prepare().path_url
        raise requests.ConnectionError(MaxRetryError(None, target, reason=OSError("private-body")))

    assert not send_monitor_alert({"monitor": {"webhook_url": url}}, MonitorReport(alerts=["risk"]), now=NOW, post=fail)
    assert "https://hooks.invalid/***" in caplog.text
    assert "ConnectionError" in caplog.text
    for secret in ("private-body", "HookSample", "QuerySample"):
        assert secret not in caplog.text


@pytest.mark.parametrize("host", ["[broken.invalid", "hooks.invalid:bad", "hooks.invalid:99999"])
@pytest.mark.parametrize(("rc", "category"), [(2, "风险告警"), (1, "巡检自身失败")])
def test_bad_webhook_preserves_monitor_outcome(host, rc, category, caplog):
    url = f"https://{host}/HookSample"
    cfg = {"monitor": {"webhook_url": url}}
    result = MonitorReport(alerts=["LOCAL_RISK /HookSample"]) if rc == 2 else RuntimeError("ORIGINAL_ERROR /HookSample")
    with (
        patch("run_trade.monitor._collect_monitor_report", side_effect=[result]),
        patch("run_trade.alerts.requests.post") as post,
    ):
        assert run_monitor(cfg, now=NOW) == rc
        post.assert_not_called()
    assert "[ALERT]" in caplog.text
    assert category in caplog.text
    assert "webhook" in caplog.text
    assert "HookSample" not in caplog.text
    assert "详情已隐藏" in caplog.text


@pytest.mark.parametrize("has_history", [False, True])
def test_lock_promotion_keeps_original_timeout(tmp_path, has_history):
    path = tmp_path / "execution.lock"
    if has_history:
        path.write_text("1234")
    with live_execution_lock(path, record_history=False):
        start = time.time() - 1860
        os.utime(path, (start, start))
        inode = path.stat().st_ino
        assert live_execution_lock_age(path) >= 1860
        before = path.stat().st_mtime_ns
        assert mark_live_lock_history(path)
        after = path.stat().st_mtime_ns
        age = live_execution_lock_age(path)
        report = evaluate_monitor(
            {}, summary={"equity": 1, "maintenance_margin": 0}, actual={}, live_state=None,
            spot=90_000, open_orders=1, now=NOW, execution_running_seconds=age,
        )
        assert report.exit_code == 2
        assert any("持锁" in line for line in report.alerts)
        assert any("未完成挂单" in line for line in report.alerts)
        assert age == pytest.approx(1860, abs=2)
        if has_history:
            assert after == before
        assert mark_live_lock_history(path)
        assert path.stat().st_mtime_ns == after
        assert path.stat().st_ino == inode
        with pytest.raises(RuntimeError, match="另一个实盘进程"), live_execution_lock(path):
            pass
    assert not mark_live_lock_history(path)
    assert live_execution_lock_age(path) is None


def test_empty_existing_lock_preserves_history(caplog):
    path = paths.LIVE_LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    assert live_history_exists()
    with live_execution_lock(path, record_history=False):
        assert live_history_exists()
    assert live_history_exists()
    assert "锁文件为空" in caplog.text


def test_fresh_and_rejected_lock_remain_bind_only():
    path = paths.LIVE_LOCK_PATH
    for _ in range(2):
        with live_execution_lock(path, record_history=False):
            assert not live_history_exists()
        assert not live_history_exists()
    with live_execution_lock(path, record_history=False):
        assert mark_live_lock_history(path)
        assert live_history_exists()
    assert live_history_exists()


def test_short_secret_not_echoed_in_send_failure(caplog):
    cfg = {"monitor": {"webhook_url": "https://hooks.invalid/notify", "feishu_secret": "xyz"}}

    def fail(*args, **kwargs):
        raise RuntimeError("echo=xyz")

    assert not send_monitor_alert(cfg, MonitorReport(alerts=["risk"]), now=NOW, post=fail)
    assert "xyz" not in caplog.text


def test_short_secrets_in_monitor_errors():
    cfg = {"deribit": {"api_key": "ab", "api_secret": "q"}, "monitor": {"feishu_secret": " xyz "}}
    assert sanitize_monitor_text(cfg, "risk ab/q/xyz") == "risk ***/***/***"


@pytest.mark.parametrize("state_error", ["", "state unavailable"])
def test_transient_info_sanitized_in_logs_and_payload(state_error, caplog):
    cfg = {"deribit": {"testnet": True, "api_key": "SampleID"}, "monitor": {"webhook_url": "https://hooks.invalid/notify"}}
    intent = {
        "intent_id": "pending", "decision_date": "2026-12-19",
        "orders": [{"instrument": "BTC-PERPETUAL", "action": "buy", "label": "SampleID"}],
    }
    with patch("run_trade.monitor.unresolved_execution_intents", return_value=[intent]):
        report = evaluate_monitor(
            cfg, summary={"equity": 1, "maintenance_margin": 0}, actual={}, live_state=None,
            spot=90_000, open_orders=0, now=NOW, execution_running_seconds=120, state_error=state_error,
        )
    with (
        patch("run_trade.monitor._collect_monitor_report", return_value=report),
        patch("run_trade.alerts.requests.post") as post,
        caplog.at_level("INFO", logger="run_trade.monitor"),
    ):
        assert run_monitor(cfg, now=NOW) == (2 if state_error else 0)
    if state_error:
        payload = post.call_args.kwargs["json"]
        assert "SampleID" not in str(payload)
        assert "label=***" in payload["text"]
        assert any("label=***" in line for line in payload["info"])
    else:
        post.assert_not_called()
    assert "SampleID" not in caplog.text
    assert "label=***" in caplog.text
