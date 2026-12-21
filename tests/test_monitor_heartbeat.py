"""``--monitor`` 外部心跳落盘与退出码双通道告警脚本的离线回归测试。

全程仅使用临时目录、虚构凭据、本地桩脚本与 mock HTTP，严禁触碰真实 launchd / testnet / mainnet。
"""

from __future__ import annotations

import json
import multiprocessing
import os
import shlex
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

import pandas as pd
import pytest

from config.environment import account_fingerprint
from execution.environment import LiveEnvironmentMismatch, LiveEnvironmentUnbound
from run_trade.monitor import (
    ALERT_EXIT_CODE,
    MONITOR_FAILURE_EXIT_CODE,
    MonitorReport,
    monitor_heartbeat_path,
    run_monitor,
    write_monitor_heartbeat,
)
from scripts.check_monitor_heartbeat import (
    EXIT_COMMAND_NOT_FOUND,
    EXIT_COMMAND_TIMEOUT,
    EXIT_CONFIG_ERROR,
    EXIT_HEARTBEAT_ALERT,
    EXIT_OK,
    AlertChannelConfig,
    collect_sanitization_cfgs,
    dispatch_secondary_alerts,
    evaluate_heartbeat,
    resolve_heartbeat_file,
    sanitize_text,
    wrap_monitor_command,
)
from scripts.check_monitor_heartbeat import (
    main as heartbeat_main,
)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_monitor_heartbeat.py"
NOW = pd.Timestamp("2026-12-20 03:30:00", tz="UTC")
NOW_DT = datetime(2026, 12, 20, 3, 30, tzinfo=UTC)


class _FakeResp:
    def __init__(self, status_code: int = 200, body: dict | None = None):
        self.status_code = status_code
        self._body = body if body is not None else {"ok": True}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._body


def _sample_cfg(
    *,
    testnet: bool = True,
    api_key: str = "FAKE_KEY_ALPHA",
    api_secret: str = "FAKE_SECRET_BETA",
    webhook_url: str = "https://hooks.invalid/primary/PrimaryToken?sig=PrimarySig",
    feishu_secret: str = "PrimaryFeishuSecret",
    telegram_chat_id: str = "-100999888",
) -> dict:
    return {
        "deribit": {
            "testnet": testnet,
            "currency": "BTC",
            "api_key": api_key,
            "api_secret": api_secret,
        },
        "monitor": {
            "webhook_url": webhook_url,
            "webhook_format": "auto",
            "webhook_timeout_seconds": 5.0,
            "feishu_secret": feishu_secret,
            "telegram_chat_id": telegram_chat_id,
        },
    }


def _make_stub_script(tmp_path: Path, name: str, python_body: str) -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n" + python_body, encoding="utf-8")
    path.chmod(0o700)
    return path


# ---------------------------------------------------------------------------
# 1. run_monitor 原子心跳落盘与脱敏
# ---------------------------------------------------------------------------


def test_run_monitor_writes_atomic_heartbeat_on_ok_alert_and_error(tmp_path):
    cfg = _sample_cfg()
    hb_path = tmp_path / "live" / "monitor_heartbeat.json"
    t0 = pd.Timestamp("2026-12-20 03:00:00", tz="UTC")
    t1 = pd.Timestamp("2026-12-20 03:15:00", tz="UTC")
    t2 = pd.Timestamp("2026-12-20 03:30:00", tz="UTC")

    # (1) 正常退出 0：updated_at == last_completed_at == last_ok_at
    with patch("run_trade.monitor._collect_monitor_report", return_value=MonitorReport(info=["ok"])):
        assert run_monitor(cfg, now=t0, heartbeat_path=hb_path) == 0

    data0 = json.loads(hb_path.read_text(encoding="utf-8"))
    assert data0["version"] == 1
    assert data0["exit_code"] == 0
    assert data0["status"] == "ok"
    assert data0["updated_at"] == "2026-12-20T03:00:00+00:00"
    assert data0["last_completed_at"] == "2026-12-20T03:00:00+00:00"
    assert data0["last_ok_at"] == "2026-12-20T03:00:00+00:00"
    assert data0["alert_count"] == 0
    assert data0["alerts"] == []
    assert data0["error"] == ""
    assert data0["webhook_sent"] is None
    assert data0["environment"] == {
        "network": "testnet",
        "currency": "BTC",
        "account": account_fingerprint(cfg["deribit"]),
    }
    assert not list(hb_path.parent.glob("*.tmp"))

    # (2) 风险告警 2：推进 last_completed_at，保留 last_ok_at，记录 webhook_sent 并脱敏
    raw_alert = "risk FAKE_KEY_ALPHA FAKE_SECRET_BETA https://hooks.invalid/primary/PrimaryToken?sig=PrimarySig"
    with (
        patch("run_trade.monitor._collect_monitor_report", return_value=MonitorReport(alerts=[raw_alert])),
        patch("run_trade.alerts.send_monitor_alert", return_value=False),
    ):
        assert run_monitor(cfg, now=t1, heartbeat_path=hb_path) == ALERT_EXIT_CODE

    raw_text1 = hb_path.read_text(encoding="utf-8")
    for secret in ("FAKE_KEY_ALPHA", "FAKE_SECRET_BETA", "PrimaryToken", "PrimarySig", "PrimaryFeishuSecret"):
        assert secret not in raw_text1
    data1 = json.loads(raw_text1)
    assert data1["exit_code"] == 2
    assert data1["status"] == "alert"
    assert data1["updated_at"] == "2026-12-20T03:15:00+00:00"
    assert data1["last_completed_at"] == "2026-12-20T03:15:00+00:00"
    assert data1["last_ok_at"] == "2026-12-20T03:00:00+00:00"
    assert data1["alert_count"] == 1
    assert data1["webhook_sent"] is False

    # (3) 巡检自身失败 1：不推进 last_completed_at / last_ok_at，脱敏写入 error
    with (
        patch(
            "run_trade.monitor._collect_monitor_report",
            side_effect=RuntimeError("boom FAKE_KEY_ALPHA PrimaryFeishuSecret"),
        ),
        patch("run_trade.alerts.send_monitor_alert", return_value=True),
    ):
        assert run_monitor(cfg, now=t2, heartbeat_path=hb_path) == MONITOR_FAILURE_EXIT_CODE

    raw_text2 = hb_path.read_text(encoding="utf-8")
    for secret in ("FAKE_KEY_ALPHA", "PrimaryFeishuSecret"):
        assert secret not in raw_text2
    data2 = json.loads(raw_text2)
    assert data2["exit_code"] == 1
    assert data2["status"] == "error"
    assert data2["updated_at"] == "2026-12-20T03:30:00+00:00"
    assert data2["last_completed_at"] == "2026-12-20T03:15:00+00:00"
    assert data2["last_ok_at"] == "2026-12-20T03:00:00+00:00"
    assert data2["webhook_sent"] is True
    assert "RuntimeError: boom" in data2["error"]
    assert not list(hb_path.parent.glob("*.tmp"))


def test_run_monitor_skips_heartbeat_on_live_environment_mismatch(tmp_path):
    cfg = _sample_cfg()
    hb_path = tmp_path / "live" / "monitor_heartbeat.json"
    # 先存在另一环境的旧心跳；环境冲突时绝不能被覆盖
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel = {"sentinel": "do-not-overwrite"}
    hb_path.write_text(json.dumps(sentinel), encoding="utf-8")

    with (
        patch(
            "run_trade.monitor._collect_monitor_report",
            side_effect=LiveEnvironmentMismatch("目录绑定到其他网络"),
        ),
        patch("run_trade.alerts.send_monitor_alert", return_value=True),
    ):
        assert run_monitor(cfg, now=NOW, heartbeat_path=hb_path) == MONITOR_FAILURE_EXIT_CODE

    assert json.loads(hb_path.read_text(encoding="utf-8")) == sentinel


def test_run_monitor_preserves_exit_code_when_heartbeat_write_fails(tmp_path, caplog):
    cfg = _sample_cfg()
    with (
        patch("run_trade.monitor._collect_monitor_report", return_value=MonitorReport(alerts=["risk"])),
        patch("run_trade.alerts.send_monitor_alert", return_value=True),
        patch("run_trade.monitor.write_monitor_heartbeat", side_effect=OSError("disk full FAKE_SECRET_BETA")),
        caplog.at_level("ERROR", logger="run_trade.monitor"),
    ):
        assert run_monitor(cfg, now=NOW, heartbeat_path=tmp_path / "hb.json") == ALERT_EXIT_CODE
    assert "巡检心跳文件写入失败: OSError" in caplog.text
    assert "FAKE_SECRET_BETA" not in caplog.text


def test_heartbeat_resets_preserved_timestamps_on_environment_change(tmp_path):
    hb_path = tmp_path / "hb.json"
    cfg_a = _sample_cfg(testnet=True, api_key="KEY_A")
    cfg_b = _sample_cfg(testnet=False, api_key="KEY_B")
    write_monitor_heartbeat(cfg_a, now=NOW, exit_code=0, alerts=[], heartbeat_path=hb_path)
    write_monitor_heartbeat(
        cfg_b,
        now=NOW + pd.Timedelta(minutes=5),
        exit_code=1,
        alerts=["fail"],
        error="net err",
        webhook_sent=False,
        heartbeat_path=hb_path,
    )
    data = json.loads(hb_path.read_text(encoding="utf-8"))
    assert data["environment"]["network"] == "mainnet"
    assert data["last_completed_at"] is None
    assert data["last_ok_at"] is None


def test_run_monitor_default_heartbeat_path_stays_in_isolated_tmp_dir():
    cfg = _sample_cfg()
    with patch("run_trade.monitor._collect_monitor_report", return_value=MonitorReport()):
        assert run_monitor(cfg, now=NOW) == 0
    default_hb = monitor_heartbeat_path()
    assert default_hb.is_file()
    assert json.loads(default_hb.read_text(encoding="utf-8"))["status"] == "ok"


def test_bad_webhook_url_stays_fail_closed_in_heartbeat_file(tmp_path):
    cfg = _sample_cfg(webhook_url="https://[broken.invalid/SecretHookPath")
    hb_path = tmp_path / "hb.json"
    with (
        patch("run_trade.monitor._collect_monitor_report", return_value=MonitorReport(alerts=["risk /SecretHookPath"])),
        patch("run_trade.alerts.requests.post") as post,
    ):
        assert run_monitor(cfg, now=NOW, heartbeat_path=hb_path) == ALERT_EXIT_CODE
        post.assert_not_called()
    raw = hb_path.read_text(encoding="utf-8")
    assert "SecretHookPath" not in raw
    assert "详情已隐藏" in raw


# ---------------------------------------------------------------------------
# 2. evaluate_heartbeat 外部心跳检查规则
# ---------------------------------------------------------------------------


def test_evaluate_heartbeat_healthy(tmp_path):
    hb_path = tmp_path / "hb.json"
    write_monitor_heartbeat(_sample_cfg(), now=NOW - pd.Timedelta(minutes=10), exit_code=0, alerts=[], heartbeat_path=hb_path)

    res = evaluate_heartbeat(hb_path, now=NOW_DT, max_age_seconds=2400, expected_network="testnet")
    assert res.ok is True
    assert res.exit_code == EXIT_OK
    assert res.alerts == []
    assert res.env_label == "TESTNET"
    assert res.age_seconds == pytest.approx(600.0, abs=1.0)


def test_evaluate_heartbeat_missing_and_directory_and_corrupt(tmp_path):
    missing = evaluate_heartbeat(tmp_path / "missing.json", now=NOW_DT)
    assert not missing.ok and missing.exit_code == EXIT_HEARTBEAT_ALERT
    assert any("缺失" in a for a in missing.alerts)

    dir_path = tmp_path / "as_dir"
    dir_path.mkdir()
    as_dir = evaluate_heartbeat(dir_path, now=NOW_DT)
    assert not as_dir.ok and as_dir.exit_code == EXIT_HEARTBEAT_ALERT
    assert any("普通文件" in a for a in as_dir.alerts)

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{broken json", encoding="utf-8")
    res_corrupt = evaluate_heartbeat(corrupt, now=NOW_DT)
    assert not res_corrupt.ok and res_corrupt.exit_code == EXIT_HEARTBEAT_ALERT
    assert any("JSON 损坏" in a for a in res_corrupt.alerts)

    non_dict = tmp_path / "list.json"
    non_dict.write_text("[]", encoding="utf-8")
    res_list = evaluate_heartbeat(non_dict, now=NOW_DT)
    assert not res_list.ok and any("顶层结构非法" in a for a in res_list.alerts)


def test_evaluate_heartbeat_timeout_and_future_skew_and_inconsistency(tmp_path):
    hb_path = tmp_path / "hb.json"
    # 超时（45 分钟 > 40 分钟）
    write_monitor_heartbeat(_sample_cfg(), now=NOW - pd.Timedelta(minutes=45), exit_code=0, alerts=[], heartbeat_path=hb_path)
    stale = evaluate_heartbeat(hb_path, now=NOW_DT, max_age_seconds=40 * 60)
    assert not stale.ok and stale.exit_code == EXIT_HEARTBEAT_ALERT
    assert any("心跳超时" in a for a in stale.alerts)

    # 未来时间戳（超前 10 分钟 > 5 分钟容差）
    write_monitor_heartbeat(_sample_cfg(), now=NOW + pd.Timedelta(minutes=10), exit_code=0, alerts=[], heartbeat_path=hb_path)
    future = evaluate_heartbeat(hb_path, now=NOW_DT, max_future_skew_seconds=300)
    assert not future.ok and any("晚于当前时间" in a for a in future.alerts)

    # 布尔 version / 布尔 exit_code / naive timestamp / status 不一致
    bad_payload = {
        "version": True,
        "updated_at": "2026-12-20T03:25:00",  # naive，缺时区
        "last_completed_at": "2026-12-20T03:25:00+00:00",
        "exit_code": False,
        "status": "ok",
    }
    hb_path.write_text(json.dumps(bad_payload), encoding="utf-8")
    bad = evaluate_heartbeat(hb_path, now=NOW_DT)
    assert not bad.ok
    assert any("版本" in a for a in bad.alerts)
    assert any("updated_at" in a for a in bad.alerts)
    assert any("exit_code" in a for a in bad.alerts)

    # 已完成评估（exit=0）但 updated_at 远晚于 last_completed_at
    tampered = {
        "version": 1,
        "updated_at": "2026-12-20T03:29:00+00:00",
        "last_completed_at": "2026-12-20T03:00:00+00:00",
        "exit_code": 0,
        "status": "ok",
        "environment": {"network": "testnet", "currency": "BTC", "account": ""},
    }
    hb_path.write_text(json.dumps(tampered), encoding="utf-8")
    res_tampered = evaluate_heartbeat(hb_path, now=NOW_DT)
    assert not res_tampered.ok
    assert any("updated_at 远晚于 last_completed_at" in a for a in res_tampered.alerts)


def test_evaluate_heartbeat_error_loop_eventually_times_out_even_in_freshness_only(tmp_path):
    cfg = _sample_cfg()
    hb_path = tmp_path / "hb.json"
    # 50 分钟前成功完成一次，此后 5 分钟前失败（exit=1）
    write_monitor_heartbeat(cfg, now=NOW - pd.Timedelta(minutes=50), exit_code=0, alerts=[], heartbeat_path=hb_path)
    write_monitor_heartbeat(
        cfg,
        now=NOW - pd.Timedelta(minutes=5),
        exit_code=1,
        alerts=["fail"],
        error="HTTP 503",
        webhook_sent=False,
        heartbeat_path=hb_path,
    )

    # 默认模式：同时报心跳超时与最近失败
    full = evaluate_heartbeat(hb_path, now=NOW_DT, max_age_seconds=40 * 60)
    assert not full.ok
    assert any("心跳超时" in a for a in full.alerts)
    assert any("exit=1" in a for a in full.alerts)

    # 即使 --freshness-only，last_completed_at 超时仍必须告警
    fresh_only = evaluate_heartbeat(hb_path, now=NOW_DT, max_age_seconds=40 * 60, freshness_only=True)
    assert not fresh_only.ok
    assert any("心跳超时" in a for a in fresh_only.alerts)

    # 从未完成过一次完整评估时，--freshness-only 也必须告警
    never_hb = tmp_path / "never.json"
    write_monitor_heartbeat(
        cfg,
        now=NOW - pd.Timedelta(minutes=2),
        exit_code=1,
        alerts=["fail"],
        error="auth error",
        webhook_sent=False,
        heartbeat_path=never_hb,
    )
    res_never = evaluate_heartbeat(never_hb, now=NOW_DT, freshness_only=True)
    assert not res_never.ok
    assert any("尚未成功完成" in a for a in res_never.alerts)


def test_evaluate_heartbeat_nonzero_exit_freshness_only_and_network_mismatch(tmp_path):
    cfg = _sample_cfg(testnet=True)
    hb_path = tmp_path / "hb.json"
    write_monitor_heartbeat(
        cfg,
        now=NOW - pd.Timedelta(minutes=5),
        exit_code=2,
        alerts=["交易所维持保证金超上限"],
        webhook_sent=False,
        heartbeat_path=hb_path,
    )

    default_res = evaluate_heartbeat(hb_path, now=NOW_DT)
    assert not default_res.ok
    assert any("exit=2" in a and "主 webhook=失败或未配置" in a for a in default_res.alerts)

    fresh_only = evaluate_heartbeat(hb_path, now=NOW_DT, freshness_only=True, expected_network="testnet")
    assert fresh_only.ok and fresh_only.exit_code == EXIT_OK

    wrong_net = evaluate_heartbeat(hb_path, now=NOW_DT, freshness_only=True, expected_network="mainnet")
    assert not wrong_net.ok
    assert any("环境不匹配" in a for a in wrong_net.alerts)


@pytest.mark.parametrize(
    "exit_code,delivery,expected",
    [
        (2, {"webhook_sent": True}, 0),
        (2, {"webhook_sent": False}, 2),
        (1, {"webhook_sent": True}, 0),
        (1, {"webhook_sent": None}, 2),
        (2, {}, 2),
        (2, {"webhook_sent": 1}, 2),
    ],
)
def test_check_skip_delivered_exit_alerts(tmp_path, capsys, exit_code, delivery, expected):
    hb_path = tmp_path / "hb.json"
    data = {
        "version": 1, "updated_at": NOW_DT.isoformat(), "last_completed_at": NOW_DT.isoformat(),
        "exit_code": exit_code, "status": "alert" if exit_code == 2 else "error", **delivery,
    }
    hb_path.write_text(json.dumps(data), encoding="utf-8")
    assert evaluate_heartbeat(hb_path, now=NOW_DT).exit_code == EXIT_HEARTBEAT_ALERT

    with (
        patch("scripts.check_monitor_heartbeat._configure_logging"),
        patch("requests.post", return_value=_FakeResp()) as post,
    ):
        rc = heartbeat_main([
            "check", "--skip-delivered-exit-alerts", "--heartbeat-file", str(hb_path),
            "--now", NOW_DT.isoformat(), "--fallback-webhook-url", "https://hooks.invalid/test",
            "--alert-command", "", "--json",
        ])
    result = json.loads(capsys.readouterr().out)
    assert rc == result["exit_code"] == expected
    if expected == 0:
        post.assert_not_called()
        assert not result["alerts"]
        assert any(f"退出码={exit_code}" in line for line in result["info"])
    else:
        post.assert_called_once()
        assert any(f"exit={exit_code}" in line for line in result["alerts"])


@pytest.mark.parametrize(
    "now,overrides,expected_alert",
    [
        pytest.param(NOW_DT + timedelta(hours=1), {}, "心跳超时", id="stale"),
        pytest.param(NOW_DT, {"environment": {"network": "mainnet"}}, "环境不匹配", id="network-mismatch"),
        pytest.param(NOW_DT, {"status": "ok"}, "status 与 exit_code (2) 不一致", id="status-mismatch"),
        pytest.param(NOW_DT, {"last_completed_at": None}, "尚未成功完成", id="never-completed"),
    ],
)
def test_skip_delivered_exit_still_alerts_on_heartbeat_errors(tmp_path, now, overrides, expected_alert):
    hb_path = tmp_path / "hb.json"
    write_monitor_heartbeat(_sample_cfg(), now=NOW, exit_code=2, alerts=["risk"], webhook_sent=True, heartbeat_path=hb_path)
    if overrides:
        data = json.loads(hb_path.read_text(encoding="utf-8"))
        data.update(overrides)
        hb_path.write_text(json.dumps(data), encoding="utf-8")

    result = evaluate_heartbeat(hb_path, now=now, expected_network="testnet", skip_delivered_exit_alerts=True)
    assert result.exit_code == EXIT_HEARTBEAT_ALERT
    assert len(result.alerts) == 1 and expected_alert in result.alerts[0]
    assert any("跳过退出码告警" in line for line in result.info)


# ---------------------------------------------------------------------------
# 3. 二级告警转发钩子与全通道脱敏
# ---------------------------------------------------------------------------


def test_dispatch_secondary_alerts_webhook_and_command_hook_strip_secrets(tmp_path, monkeypatch):
    capture_file = tmp_path / "hook_capture.json"
    hook = _make_stub_script(
        tmp_path,
        "alert_hook.py",
        f"""
import json, os, sys
payload = json.loads(sys.stdin.read())
out = {{
    "payload": payload,
    "alert_env": {{k: v for k, v in os.environ.items() if k.startswith("COT_ALERT_")}},
    "leaked_keys": [k for k in (
        "DERIBIT_API_KEY", "DERIBIT_API_SECRET",
        "COT_ALERT_WEBHOOK_URL", "COT_FEISHU_WEBHOOK_SECRET",
        "COT_FALLBACK_WEBHOOK_URL", "COT_FALLBACK_FEISHU_WEBHOOK_SECRET",
    ) if k in os.environ],
}}
with open({str(capture_file)!r}, "w", encoding="utf-8") as fh:
    json.dump(out, fh, ensure_ascii=False)
""",
    )

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "account.yaml").write_text(
        "deribit:\n  api_key: FileApiKey999\n  api_secret: FileApiSecret888\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DERIBIT_API_KEY", "EnvApiKey111")
    monkeypatch.setenv("DERIBIT_API_SECRET", "EnvApiSecret222")
    monkeypatch.setenv("COT_ALERT_WEBHOOK_URL", "https://hooks.invalid/primary/EnvPrimaryTok")
    monkeypatch.setenv("COT_FALLBACK_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/FallbackHookTok")
    monkeypatch.setenv("COT_FALLBACK_FEISHU_WEBHOOK_SECRET", "FallbackFeishuSec")

    channels = AlertChannelConfig(
        webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/FallbackHookTok",
        feishu_secret="FallbackFeishuSec",
        alert_command=shlex.quote(str(hook)),
    )
    san_cfgs = collect_sanitization_cfgs(config_dir=cfg_dir, channels=channels)

    posted: list[tuple[str, dict]] = []

    def fake_post(url: str, *, json: dict, timeout: float):
        posted.append((url, json))
        return _FakeResp(200, {"code": 0})

    dirty_alert = (
        "stale FileApiKey999 FileApiSecret888 EnvApiKey111 EnvApiSecret222 "
        "EnvPrimaryTok FallbackHookTok FallbackFeishuSec"
    )
    res = dispatch_secondary_alerts(
        channels,
        source="monitor_heartbeat",
        source_title="Monitor Heartbeat Alert",
        env_label="TESTNET",
        exit_code=2,
        alerts=[dirty_alert],
        info=["info ok"],
        now=NOW_DT,
        sanitization_cfgs=san_cfgs,
        post=fake_post,
    )
    assert res.attempted is True
    assert res.webhook_sent is True
    assert res.command_sent is True

    # Feishu 签名格式与脱敏校验
    assert len(posted) == 1
    assert posted[0][1]["msg_type"] == "text"
    assert "sign" in posted[0][1]
    webhook_text = posted[0][1]["content"]["text"]
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["leaked_keys"] == []
    assert captured["payload"]["source"] == "monitor_heartbeat"
    assert captured["payload"]["exit_code"] == 2
    assert captured["alert_env"]["COT_ALERT_EXIT_CODE"] == "2"

    for secret in (
        "FileApiKey999",
        "FileApiSecret888",
        "EnvApiKey111",
        "EnvApiSecret222",
        "EnvPrimaryTok",
        "FallbackHookTok",
        "FallbackFeishuSec",
    ):
        assert secret not in webhook_text
        assert secret not in json.dumps(captured, ensure_ascii=False)


def test_secondary_webhook_recovers_after_http_and_channel_failures(caplog):
    channels = AlertChannelConfig(
        webhook_url="https://api.telegram.org/botPRIVATE_TOKEN/sendMessage",
        telegram_chat_id="42",
        webhook_timeout_seconds=4,
    )
    post = Mock(side_effect=[_FakeResp(503), _FakeResp(200, {"ok": False, "description": "private-body"}), _FakeResp()])
    with patch("run_trade.alerts.time.sleep") as sleep, caplog.at_level("WARNING"):
        result = dispatch_secondary_alerts(
            channels, source="monitor_heartbeat", source_title="Heartbeat Alert", env_label="TEST",
            exit_code=2, alerts=["stale"], info=[], now=NOW_DT, post=post,
        )
    assert result.webhook_sent is True
    assert sleep.call_args_list == [call(1), call(2)]
    assert post.call_count == 3 and post.call_args.kwargs["timeout"] == 4
    assert all(attempt == post.call_args for attempt in post.call_args_list)
    assert "PRIVATE_TOKEN" not in caplog.text and "private-body" not in caplog.text


def test_dispatch_channel_independence_and_redacted_webhook_error(tmp_path, caplog):
    marker = tmp_path / "hook_ran"
    hook = _make_stub_script(
        tmp_path,
        "ok_hook.py",
        f"open({str(marker)!r}, 'w').write('ok')\n",
    )
    channels = AlertChannelConfig(
        webhook_url="https://api.telegram.org/botSUPER_TG_TOKEN/sendMessage",
        telegram_chat_id="-100123",
        alert_command=shlex.quote(str(hook)),
    )

    def failing_post(url: str, *, json: dict, timeout: float):
        raise RuntimeError(f"boom {url} private-body")

    with patch("run_trade.alerts.time.sleep") as sleep, caplog.at_level("WARNING"):
        res = dispatch_secondary_alerts(
            channels,
            source="monitor_heartbeat",
            source_title="Heartbeat Alert",
            env_label="TESTNET",
            exit_code=2,
            alerts=["heartbeat missing"],
            info=[],
            now=NOW_DT,
            sanitization_cfgs=collect_sanitization_cfgs(channels=channels),
            post=failing_post,
        )
    assert sleep.call_args_list == [call(1), call(2)]
    assert res.webhook_sent is False
    assert res.command_sent is True
    assert marker.read_text(encoding="utf-8") == "ok"
    assert "SUPER_TG_TOKEN" not in caplog.text
    assert "private-body" not in caplog.text
    assert "https://api.telegram.org/***" in caplog.text


def test_dispatch_telegram_app_error_and_dry_run_and_failing_hook(tmp_path, caplog):
    bad_hook = _make_stub_script(
        tmp_path,
        "fail_hook.py",
        "import sys; print('hook failed SecretVal'); sys.exit(9)\n",
    )
    channels = AlertChannelConfig(
        webhook_url="https://api.telegram.org/botTG_TOK/sendMessage",
        telegram_chat_id="42",
        alert_command=shlex.quote(str(bad_hook)),
    )
    san_cfgs = [{"deribit": {"api_secret": "SecretVal"}}, channels.as_sanitization_cfg()]
    with patch("run_trade.alerts.time.sleep") as sleep, caplog.at_level("WARNING"):
        res = dispatch_secondary_alerts(
            channels,
            source="monitor_heartbeat",
            source_title="Heartbeat Alert",
            env_label="TESTNET",
            exit_code=2,
            alerts=["stale"],
            info=[],
            now=NOW_DT,
            sanitization_cfgs=san_cfgs,
            post=lambda *a, **kw: _FakeResp(200, {"ok": False, "description": "bad chat"}),
        )
    assert sleep.call_count == 2
    assert res.webhook_sent is False
    assert res.command_sent is False
    assert "SecretVal" not in caplog.text
    assert "TG_TOK" not in caplog.text

    # dry-run 不发 HTTP、不跑命令
    dry_channels = AlertChannelConfig(
        webhook_url="https://hooks.invalid/notify",
        alert_command=shlex.quote(str(bad_hook)),
        dry_run=True,
    )
    called = []
    dry_res = dispatch_secondary_alerts(
        dry_channels,
        source="monitor_heartbeat",
        source_title="Heartbeat Alert",
        env_label="TESTNET",
        exit_code=2,
        alerts=["stale"],
        info=[],
        now=NOW_DT,
        post=lambda *a, **kw: called.append(a),
    )
    assert dry_res.attempted is False
    assert dry_res.dry_run is True
    assert called == []


def test_corrupt_config_dir_does_not_break_sanitization_collection(tmp_path):
    cfg_dir = tmp_path / "broken_cfg"
    cfg_dir.mkdir()
    (cfg_dir / "account.yaml").write_text(":::invalid: [yaml", encoding="utf-8")
    cfgs = collect_sanitization_cfgs(
        config_dir=cfg_dir,
        env={"DERIBIT_API_SECRET": "EnvSecOnly"},
    )
    assert sanitize_text("leak EnvSecOnly", cfgs) == "leak ***"


# ---------------------------------------------------------------------------
# 4. wrap_monitor_command 退出码双通道包装
# ---------------------------------------------------------------------------


def test_wrap_zero_exit_does_not_alert(tmp_path):
    ok_cmd = _make_stub_script(tmp_path, "mon_ok.py", "print('healthy')\n")
    called = []
    res = wrap_monitor_command(
        [str(ok_cmd)],
        channels=AlertChannelConfig(webhook_url="https://hooks.invalid/fallback"),
        post=lambda *a, **kw: called.append(a),
    )
    assert res.exit_code == 0
    assert res.alerts == []
    assert res.dispatch.attempted is False
    assert called == []


@pytest.mark.parametrize("code,expected_hint", [(2, "风控告警"), (1, "巡检自身失败")])
def test_wrap_nonzero_exit_forwards_sanitized_alert_and_preserves_exit_code(tmp_path, code, expected_hint):
    hb_path = tmp_path / "live" / "monitor_heartbeat.json"
    write_monitor_heartbeat(
        _sample_cfg(),
        now=NOW,
        exit_code=code,
        alerts=["risk"],
        error="err" if code == 1 else "",
        webhook_sent=False,
        heartbeat_path=hb_path,
    )
    # 故意把敏感串放在输出截尾边界附近，验证「先脱敏再截尾」不会截出半截密钥
    cmd = _make_stub_script(
        tmp_path,
        f"mon_rc_{code}.py",
        f"""
import sys
print("A" * 100 + "TOP_SECRET_TOKEN_XYZ" + "B" * 20)
sys.exit({code})
""",
    )
    posted: list[dict] = []
    channels = AlertChannelConfig(webhook_url="https://hooks.invalid/fallback/FbSecret")
    san_cfgs = [
        {"deribit": {"api_secret": "TOP_SECRET_TOKEN_XYZ"}},
        channels.as_sanitization_cfg(),
    ]
    res = wrap_monitor_command(
        [str(cmd), "--monitor"],
        channels=channels,
        heartbeat_path=hb_path,
        max_output_chars=30,
        sanitization_cfgs=san_cfgs,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res.exit_code == code
    assert res.dispatch.webhook_sent is True
    assert len(posted) == 1
    body = posted[0]["text"]
    assert expected_hint in body
    assert "TOP_SECRET_TOKEN_XYZ" not in body
    assert "TOP_SECRET" not in body
    assert "FbSecret" not in body
    assert "主 webhook=失败或未配置" in body
    assert res.env_label == "TESTNET"


def test_wrap_timeout_missing_and_signal_exit_codes(tmp_path):
    # (1) 超时 -> 124
    slow = _make_stub_script(
        tmp_path,
        "slow.py",
        "import sys, time; print('partial SecretPart', flush=True); time.sleep(10)\n",
    )
    posted: list[dict] = []
    channels = AlertChannelConfig(webhook_url="https://hooks.invalid/fb")
    res_timeout = wrap_monitor_command(
        [str(slow)],
        channels=channels,
        command_timeout_seconds=0.3,
        sanitization_cfgs=[{"deribit": {"api_secret": "SecretPart"}}],
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res_timeout.exit_code == EXIT_COMMAND_TIMEOUT
    assert res_timeout.dispatch.webhook_sent is True
    assert "SecretPart" not in posted[-1]["text"]
    assert "超时" in posted[-1]["text"]

    # (2) 不存在的命令 -> 127
    res_missing = wrap_monitor_command(
        [str(tmp_path / "does_not_exist_bin")],
        channels=channels,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res_missing.exit_code == EXIT_COMMAND_NOT_FOUND
    assert res_missing.dispatch.webhook_sent is True
    assert "不存在或不可执行" in posted[-1]["text"]

    # (3) 信号终止 -> 128 + SIGTERM
    killer = _make_stub_script(
        tmp_path,
        "sigterm.py",
        "import os, signal; os.kill(os.getpid(), signal.SIGTERM)\n",
    )
    res_sig = wrap_monitor_command(
        [str(killer)],
        channels=channels,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res_sig.exit_code == 128 + int(signal.SIGTERM)
    assert res_sig.dispatch.webhook_sent is True
    assert "被信号 15 终止" in posted[-1]["text"]


def test_wrap_verify_heartbeat_catches_silent_stale_zero_exit(tmp_path):
    hb_path = tmp_path / "live" / "monitor_heartbeat.json"
    # 旧心跳（10 分钟前，仍在 40 分钟内，但不是本次运行刷新的）
    old_ts = pd.Timestamp(datetime.now(UTC) - timedelta(minutes=10))
    write_monitor_heartbeat(_sample_cfg(), now=old_ts, exit_code=0, alerts=[], heartbeat_path=hb_path)

    noop_cmd = _make_stub_script(tmp_path, "noop.py", "print('pretend ok')\n")
    posted: list[dict] = []
    res_stale = wrap_monitor_command(
        [str(noop_cmd)],
        channels=AlertChannelConfig(webhook_url="https://hooks.invalid/fb"),
        heartbeat_path=hb_path,
        verify_heartbeat=True,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res_stale.exit_code == EXIT_HEARTBEAT_ALERT
    assert res_stale.dispatch.webhook_sent is True
    assert any("未刷新心跳" in a for a in res_stale.alerts)

    # 真正刷新心跳的命令 -> 0 且不告警
    refresh_cmd = _make_stub_script(
        tmp_path,
        "refresh.py",
        f"""
import json, os
from datetime import UTC, datetime
from pathlib import Path
ts = datetime.now(UTC).isoformat()
Path({str(hb_path)!r}).write_text(json.dumps({{
    "version": 1,
    "updated_at": ts,
    "last_completed_at": ts,
    "last_ok_at": ts,
    "exit_code": 0,
    "status": "ok",
    "alert_count": 0,
    "alerts": [],
    "error": "",
    "webhook_sent": None,
    "environment": {{"network": "testnet", "currency": "BTC", "account": ""}},
    "pid": 1,
    "run_id": os.environ["COT_MONITOR_RUN_ID"],
}}), encoding="utf-8")
""",
    )
    posted.clear()
    res_ok = wrap_monitor_command(
        [str(refresh_cmd)],
        channels=AlertChannelConfig(webhook_url="https://hooks.invalid/fb"),
        heartbeat_path=hb_path,
        verify_heartbeat=True,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp(200))[1],
    )
    assert res_ok.exit_code == 0
    assert posted == []


def test_wrap_max_output_chars_zero_omits_excerpt(tmp_path):
    cmd = _make_stub_script(tmp_path, "err.py", "import sys; print('noisy detail'); sys.exit(2)\n")
    res = wrap_monitor_command(
        [str(cmd)],
        channels=AlertChannelConfig(),
        max_output_chars=0,
    )
    assert res.exit_code == 2
    assert res.output_excerpt == ""


# ---------------------------------------------------------------------------
# 5. CLI 端到端独立子进程验证（隔离环境、清空 DERIBIT 凭据）
# ---------------------------------------------------------------------------


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "CRYPTO_OPTIONS_OUTPUT_DIR": str(tmp_path / "out"),
        "CRYPTO_OPTIONS_LOCK_DIR": str(tmp_path / "locks"),
    }
    for key in ("HOME", "TMPDIR", "CRYPTO_OPTIONS_OUTPUT_DIR", "CRYPTO_OPTIONS_LOCK_DIR"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    return env


def test_cli_check_and_wrap_subprocess_end_to_end(tmp_path):
    env = _isolated_env(tmp_path)
    hb_path = Path(env["CRYPTO_OPTIONS_OUTPUT_DIR"]) / "live" / "monitor_heartbeat.json"
    write_monitor_heartbeat(_sample_cfg(), now=NOW - pd.Timedelta(minutes=5), exit_code=0, alerts=[], heartbeat_path=hb_path)

    # (1) check --json 健康
    proc_ok = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check",
            "--now",
            "2026-12-20T03:30:00Z",
            "--expected-network",
            "testnet",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    data_ok = json.loads(proc_ok.stdout)
    assert data_ok["ok"] is True
    assert data_ok["env"] == "TESTNET"

    # (2) check --json 超时并触发外部命令钩子
    hook_out = tmp_path / "cli_hook.json"
    hook = _make_stub_script(
        tmp_path,
        "cli_hook.py",
        f"import sys; open({str(hook_out)!r}, 'w', encoding='utf-8').write(sys.stdin.read())\n",
    )
    proc_stale = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "check",
            "--now",
            "2026-12-20T05:00:00Z",
            "--max-age-seconds",
            "1800",
            "--alert-command",
            shlex.quote(str(hook)),
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_stale.returncode == EXIT_HEARTBEAT_ALERT, proc_stale.stderr
    data_stale = json.loads(proc_stale.stdout)
    assert data_stale["ok"] is False
    assert data_stale["dispatch"]["command_sent"] is True
    hook_payload = json.loads(hook_out.read_text(encoding="utf-8"))
    assert hook_payload["source"] == "monitor_heartbeat"
    assert any("心跳超时" in item for item in hook_payload["alerts"])

    # (3) wrap --json -- <cmd> --monitor 非零退出码转发并原样返回 exit=2
    mon_stub = _make_stub_script(
        tmp_path,
        "fake_cot.py",
        "import sys; assert '--monitor' in sys.argv; print('alert from fake cot'); sys.exit(2)\n",
    )
    wrap_hook_out = tmp_path / "wrap_hook.json"
    wrap_hook = _make_stub_script(
        tmp_path,
        "wrap_hook.py",
        f"import sys; open({str(wrap_hook_out)!r}, 'w', encoding='utf-8').write(sys.stdin.read())\n",
    )
    proc_wrap = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "wrap",
            "--output-dir",
            env["CRYPTO_OPTIONS_OUTPUT_DIR"],
            "--alert-command",
            shlex.quote(str(wrap_hook)),
            "--json",
            "--",
            str(mon_stub),
            "--monitor",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_wrap.returncode == 2, proc_wrap.stderr
    wrap_json = json.loads(proc_wrap.stdout)
    assert wrap_json["exit_code"] == 2
    assert wrap_json["dispatch"]["command_sent"] is True
    wrap_hook_payload = json.loads(wrap_hook_out.read_text(encoding="utf-8"))
    assert wrap_hook_payload["source"] == "monitor_wrapper"
    assert wrap_hook_payload["exit_code"] == 2


@pytest.mark.parametrize(
    "http_status,hook_exit,dry_run,expected",
    [
        (200, None, False, 0),
        (503, None, False, 1),
        (None, 0, False, 0),
        (200, 0, False, 0),
        (200, 9, False, 1),
        (503, 0, False, 1),
        (None, None, False, 1),
        (200, 0, True, 1),
    ],
)
def test_cli_secondary_test_delivery(tmp_path, capsys, http_status, hook_exit, dry_run, expected):
    env = _isolated_env(tmp_path)
    env["COT_HEARTBEAT_MAX_AGE_SECONDS"] = "unused"
    if http_status is not None:
        env["COT_FALLBACK_WEBHOOK_URL"] = "https://hooks.invalid/secondary"
    capture = tmp_path / "received.json"
    if hook_exit is not None:
        hook = _make_stub_script(
            tmp_path, "hook.py",
            f"import sys\nopen({str(capture)!r}, 'w').write(sys.stdin.read())\nsys.exit({hook_exit})\n",
        )
        env["COT_FALLBACK_ALERT_CMD"] = shlex.quote(str(hook))

    args = ["test", "--json", "--env-label", "watchdog"]
    if dry_run:
        args.append("--dry-run-alerts")
    with (
        patch.dict(os.environ, env, clear=True),
        patch("scripts.check_monitor_heartbeat._configure_logging"),
        patch("scripts.check_monitor_heartbeat.evaluate_heartbeat") as evaluate,
        patch("run_trade.alerts.time.sleep"),
        patch("requests.post", return_value=_FakeResp(http_status)) as post,
    ):
        rc = heartbeat_main(args)
    evaluate.assert_not_called()
    result = json.loads(capsys.readouterr().out)
    assert rc == result["exit_code"] == expected
    assert result["ok"] is (expected == 0)
    dispatch = result["dispatch"]
    assert dispatch["dry_run"] is dry_run
    assert dispatch["webhook_sent"] is (None if dry_run or http_status is None else http_status == 200)
    assert dispatch["command_sent"] is (None if dry_run or hook_exit is None else hook_exit == 0)

    payloads = []
    if http_status is not None and not dry_run:
        assert post.call_count == (1 if http_status == 200 else 3)
        payloads.append(post.call_args.kwargs["json"])
    else:
        post.assert_not_called()
    if hook_exit is not None and not dry_run:
        payloads.append(json.loads(capture.read_text(encoding="utf-8")))
        assert payloads[-1]["source"] == "test"
    else:
        assert not capture.exists()
    for payload in payloads:
        assert "[TEST]" in payload["title"] and "[WATCHDOG]" in payload["title"]
        assert payload["alerts"] == ["[TEST] 二级通道测试，未检查心跳"]


@pytest.mark.parametrize(
    "args",
    [
        ["test", "--hook-timeout", "0"],
        ["test", "--webhook-timeout", "invalid"],
        ["check", "--freshness-only", "--skip-delivered-exit-alerts"],
    ],
)
def test_heartbeat_cli_rejects_invalid_options(args):
    with patch("scripts.check_monitor_heartbeat._configure_logging"), pytest.raises(SystemExit) as exc:
        heartbeat_main(args)
    assert exc.value.code == 2


def test_cli_validation_errors_return_config_error(tmp_path):
    assert heartbeat_main(["check", "--heartbeat-file", str(tmp_path / "hb.json"), "--max-age-seconds", "0"]) == EXIT_CONFIG_ERROR
    assert heartbeat_main(["check", "--heartbeat-file", str(tmp_path / "hb.json"), "--now", "not-a-timestamp"]) == EXIT_CONFIG_ERROR
    assert heartbeat_main(["wrap", "--"]) == EXIT_CONFIG_ERROR
    assert heartbeat_main(["wrap", "--max-output-chars", "-1", "--", "echo", "hi"]) == EXIT_CONFIG_ERROR


def test_resolve_heartbeat_file_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("COT_MONITOR_HEARTBEAT_FILE", str(tmp_path / "env_hb.json"))
    monkeypatch.setenv("CRYPTO_OPTIONS_OUTPUT_DIR", str(tmp_path / "env_out"))
    assert resolve_heartbeat_file(heartbeat_file=tmp_path / "explicit.json") == tmp_path / "explicit.json"
    assert resolve_heartbeat_file(output_dir=tmp_path / "arg_out") == tmp_path / "arg_out" / "live" / "monitor_heartbeat.json"
    assert resolve_heartbeat_file() == tmp_path / "env_hb.json"
    monkeypatch.delenv("COT_MONITOR_HEARTBEAT_FILE")
    assert resolve_heartbeat_file() == tmp_path / "env_out" / "live" / "monitor_heartbeat.json"


def test_corrupt_previous_heartbeat_environment_does_not_preserve_timestamps(tmp_path):
    hb_path = tmp_path / "hb.json"
    hb_path.write_text(
        json.dumps({
            "version": 1,
            "updated_at": "2026-12-20T03:00:00+00:00",
            "last_completed_at": "2026-12-20T03:00:00+00:00",
            "last_ok_at": "2026-12-20T03:00:00+00:00",
            "environment": "corrupted-non-dict",
        }),
        encoding="utf-8",
    )
    write_monitor_heartbeat(
        _sample_cfg(),
        now=NOW,
        exit_code=1,
        alerts=["fail"],
        error="net error",
        webhook_sent=False,
        heartbeat_path=hb_path,
    )
    data = json.loads(hb_path.read_text(encoding="utf-8"))
    assert data["last_completed_at"] is None
    assert data["last_ok_at"] is None


def test_malformed_fallback_webhook_keeps_redaction_and_still_runs_command_hook(tmp_path, caplog):
    marker = tmp_path / "hook_payload.json"
    hook = _make_stub_script(
        tmp_path,
        "capture.py",
        f"import sys; open({str(marker)!r}, 'w', encoding='utf-8').write(sys.stdin.read())\n",
    )
    channels = AlertChannelConfig(
        webhook_url="https://[broken.invalid/BadFallbackSecret",
        alert_command=shlex.quote(str(hook)),
    )
    san_cfgs = collect_sanitization_cfgs(channels=channels)
    with patch("run_trade.alerts.time.sleep") as sleep, caplog.at_level("WARNING"):
        res = dispatch_secondary_alerts(
            channels,
            source="monitor_heartbeat",
            source_title="Heartbeat Alert",
            env_label="TESTNET",
            exit_code=2,
            alerts=["stale /BadFallbackSecret"],
            info=[],
            now=NOW_DT,
            sanitization_cfgs=san_cfgs,
        )
    assert res.webhook_sent is False
    assert res.command_sent is True
    sleep.assert_not_called()
    assert "BadFallbackSecret" not in caplog.text
    payload_text = marker.read_text(encoding="utf-8")
    assert "BadFallbackSecret" not in payload_text
    assert "详情已隐藏" in payload_text


def test_alert_command_hook_handles_bad_quotes_missing_binary_and_timeout(tmp_path):
    slow_hook = _make_stub_script(tmp_path, "slow_hook.py", "import time; time.sleep(5)\n")
    for cmd in ("/bin/echo 'unclosed", str(tmp_path / "no_such_hook"), shlex.quote(str(slow_hook))):
        res = dispatch_secondary_alerts(
            AlertChannelConfig(alert_command=cmd, hook_timeout_seconds=0.2),
            source="monitor_heartbeat",
            source_title="Heartbeat Alert",
            env_label="TESTNET",
            exit_code=2,
            alerts=["stale"],
            info=[],
            now=NOW_DT,
        )
        assert res.attempted is True
        assert res.command_sent is False


def test_cli_runs_from_external_cwd_and_passes_flags_after_double_dash(tmp_path):
    env = _isolated_env(tmp_path)
    stub = _make_stub_script(
        tmp_path,
        "flag_echo.py",
        "import sys; assert sys.argv[1:] == ['--monitor', '--json', '--unknown-flag']; sys.exit(0)\n",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "wrap",
            "--json",
            "--",
            str(stub),
            "--monitor",
            "--json",
            "--unknown-flag",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["exit_code"] == 0
    assert data["command"][1:] == ["--monitor", "--json", "--unknown-flag"]


def _delayed_ok_monitor(path, ready, release):
    def collect(cfg, *, now):
        ready.set()
        assert release.wait(15)
        return MonitorReport()

    with patch("run_trade.monitor._collect_monitor_report", side_effect=collect):
        assert run_monitor(_sample_cfg(), now=NOW - pd.Timedelta(seconds=1), heartbeat_path=path) == 0


def test_heartbeat_two_processes_reverse_completion_and_failure_inheritance(tmp_path):
    path = tmp_path / "heartbeat.json"
    cfg = _sample_cfg()
    earlier = NOW - pd.Timedelta(minutes=1)
    write_monitor_heartbeat(cfg, now=earlier, exit_code=0, alerts=[], heartbeat_path=path)
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    slow = ctx.Process(target=_delayed_ok_monitor, args=(path, ready, release))
    slow.start()
    try:
        assert ready.wait(15)
        write_monitor_heartbeat(cfg, now=NOW, exit_code=2, alerts=["risk"], heartbeat_path=path)
    finally:
        release.set()
        slow.join(20)
        if slow.is_alive():
            slow.kill()
            slow.join()
    assert slow.exitcode == 0
    assert evaluate_heartbeat(path, now=NOW).exit_code == 2
    write_monitor_heartbeat(cfg, now=NOW + pd.Timedelta(seconds=1), exit_code=1, alerts=["failed"], heartbeat_path=path)
    data = json.loads(path.read_text())
    assert data["last_completed_at"] == NOW.isoformat()
    assert data["last_ok_at"] == earlier.isoformat()


def test_heartbeat_equal_timestamp_prefers_risk_then_failure(tmp_path):
    path = tmp_path / "heartbeat.json"
    for code, expected in [(0, 0), (1, 1), (0, 1), (2, 2), (1, 2), (0, 2)]:
        write_monitor_heartbeat(_sample_cfg(), now=NOW, exit_code=code, alerts=[], heartbeat_path=path)
        assert json.loads(path.read_text())["exit_code"] == expected


@pytest.mark.parametrize("failed", [False, True])
def test_unbound_protects_sentinel_even_if_collection_fails(tmp_path, failed):
    path = tmp_path / "heartbeat.json"
    path.write_bytes(b"sentinel")
    with (
        patch("execution.environment.check_live_environment", side_effect=LiveEnvironmentUnbound("legacy")),
        patch("deribit.executor.OptionsRebalancer") as executor,
        patch("run_trade.session._actual_positions", return_value={}),
        patch("run_trade.alerts.send_monitor_alert", return_value=True) as send,
    ):
        account = executor.return_value
        account.rest.private_get.return_value = []
        account.rest.public_get.return_value = {"index_price": 90000}
        account.strategy_position_problems.return_value = []
        account.get_account_summary.return_value = {"equity": 1, "maintenance_margin": 0}
        if failed:
            account.get_account_summary.side_effect = RuntimeError("offline")
        assert run_monitor(_sample_cfg(), now=NOW, heartbeat_path=path) == (1 if failed else 2)
        account.get_account_summary.assert_called_once()
        send.assert_called_once()
        assert ("offline" if failed else "未绑定") in send.call_args.args[1].alerts[0]
    assert path.read_bytes() == b"sentinel"
    assert list(tmp_path.iterdir()) == [path]


def test_check_json_only_exports_sanitized_known_fields(tmp_path):
    env = _isolated_env(tmp_path)
    secret = "SyntheticFeishu"
    env["COT_FEISHU_WEBHOOK_SECRET"] = secret
    path = tmp_path / f"{secret}.json"
    write_monitor_heartbeat(_sample_cfg(), now=NOW, exit_code=1, alerts=[], heartbeat_path=path)
    data = json.loads(path.read_text())
    data.update(error=secret, alerts=[secret, {"private": "unknown-extra"}], unexpected="unknown-extra")
    data["environment"].update(account=secret, private="unknown-extra")
    path.write_text(json.dumps(data))
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "check", "--heartbeat-file", str(path), "--now", NOW.isoformat(), "--json"],
        env=env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 2
    assert secret not in proc.stdout + proc.stderr
    assert "unknown-extra" not in proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["heartbeat"]["exit_code"] == 1


def test_fallback_secrets_and_overlapping_tokens_never_reach_heartbeat(tmp_path, monkeypatch, caplog):
    cfg = _sample_cfg(api_key="FakePrefix")
    monkeypatch.setenv("COT_FALLBACK_WEBHOOK_URL", "https://hooks.invalid/fb/FakePrefixPathSuffix")
    monkeypatch.setenv("COT_FALLBACK_FEISHU_WEBHOOK_SECRET", "FakePrefixSecretSuffix")
    monkeypatch.setenv("COT_FALLBACK_TELEGRAM_CHAT_ID", "FakeChatId")
    dirty = "FakePrefixPathSuffix FakePrefixSecretSuffix FakeChatId"
    path = tmp_path / "hb.json"
    with (
        patch("run_trade.monitor._collect_monitor_report", side_effect=RuntimeError(dirty)),
        patch("run_trade.alerts.send_monitor_alert", return_value=False) as send,
    ):
        assert run_monitor(cfg, now=NOW, heartbeat_path=path) == 1
    cleaned = sanitize_text(dirty, collect_sanitization_cfgs(extra_cfgs=[cfg]))
    for output in (path.read_text(), caplog.text, str(send.call_args.args[1].alerts), cleaned):
        assert "Suffix" not in output and "FakeChatId" not in output and "FakePrefix" not in output


def test_wrap_does_not_pass_fallback_credentials_to_monitor(monkeypatch):
    monkeypatch.setenv("COT_FALLBACK_WEBHOOK_URL", "https://hooks.invalid/fb/FakePath")
    monkeypatch.setenv("COT_FALLBACK_FEISHU_WEBHOOK_SECRET", "FakeSecret")
    monkeypatch.setenv("COT_FALLBACK_TELEGRAM_CHAT_ID", "FakeChatId")
    result = wrap_monitor_command(
        [sys.executable, "-c", "import os; assert not any(k.startswith('COT_FALLBACK_') for k in os.environ)"],
        channels=AlertChannelConfig(),
    )
    assert result.exit_code == 0


@pytest.mark.parametrize("mode", ["check", "wrap"])
def test_non_utf8_heartbeat_alerts_and_calls_hook(tmp_path, mode):
    path = tmp_path / "hb.json"
    path.write_bytes(b"\xff")
    marker = tmp_path / "hook.json"
    hook = _make_stub_script(tmp_path, "hook.py", f"import sys; open({str(marker)!r}, 'w').write(sys.stdin.read())")
    args = [mode, "--heartbeat-file", str(path), "--alert-command", shlex.quote(str(hook)), "--json"]
    if mode == "wrap":
        args.extend(["--verify-heartbeat", "--", sys.executable, "-c", "pass"])
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], env=_isolated_env(tmp_path), capture_output=True, text=True, timeout=15)
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["dispatch"]["command_sent"] is True
    payload = json.loads(marker.read_text())
    assert payload["exit_code"] == 2 and "UTF-8" in payload["text"]


@pytest.mark.parametrize(("action", "rc"), [
    ("sys.exit(2)", 2),
    ("time.sleep(10)", 124),
    ("os.kill(os.getpid(), signal.SIGTERM)", 143),
])
def test_nul_in_output_keeps_wrapper_exit_and_hook_delivery(tmp_path, action, rc):
    marker = tmp_path / "hook.json"
    hook = _make_stub_script(
        tmp_path, "hook.py",
        "import os, sys, json\n"
        f"json.dump([json.load(sys.stdin), os.environ['COT_ALERT_TEXT']], open({str(marker)!r}, 'w'))",
    )
    code = "import os, signal, sys, time; print('a'+chr(0)+'b', flush=True); " + action
    result = wrap_monitor_command(
        [sys.executable, "-c", code], channels=AlertChannelConfig(alert_command=shlex.quote(str(hook))),
        command_timeout_seconds=0.5,
    )
    assert result.exit_code == rc and result.dispatch.command_sent is True
    payload, text = json.loads(marker.read_text())
    assert payload["exit_code"] == rc and "a\x00b" in payload["text"]
    assert r"a\x00b" in text


def test_hook_start_value_error_does_not_change_exit_code():
    result = wrap_monitor_command(
        [sys.executable, "-c", "raise SystemExit(2)"], channels=AlertChannelConfig(alert_command="bad\x00hook"),
    )
    assert result.exit_code == 2 and result.dispatch.command_sent is False


@pytest.mark.parametrize("other_writer", [False, True])
def test_verify_rejects_recent_unchanged_or_foreign_heartbeat(tmp_path, other_writer):
    path = tmp_path / "hb.json"
    write_monitor_heartbeat(_sample_cfg(), now=pd.Timestamp.now(tz="UTC"), exit_code=0, alerts=[], heartbeat_path=path)
    code = "pass"
    if other_writer:
        code = f"""
import json
from datetime import UTC, datetime
from pathlib import Path
p = Path({str(path)!r})
data = json.loads(p.read_text())
ts = datetime.now(UTC).isoformat()
data.update(updated_at=ts, last_completed_at=ts, last_ok_at=ts, run_id="a"*32)
p.write_text(json.dumps(data))
"""
    result = wrap_monitor_command(
        [sys.executable, "-c", code], channels=AlertChannelConfig(), heartbeat_path=path, verify_heartbeat=True,
    )
    assert result.exit_code == 2
    assert any("未刷新心跳" in alert for alert in result.alerts)


def test_verify_accepts_own_writer_but_not_replay(tmp_path):
    path = tmp_path / "hb.json"
    code = f"""
from pathlib import Path
import pandas as pd
from run_trade.monitor import write_monitor_heartbeat
write_monitor_heartbeat({{"deribit": {{"testnet": True}}}}, now=pd.Timestamp.now(tz="UTC"), exit_code=0, alerts=[], heartbeat_path=Path({str(path)!r}))
"""
    result = wrap_monitor_command([sys.executable, "-c", code], channels=AlertChannelConfig(), heartbeat_path=path, verify_heartbeat=True)
    assert result.exit_code == 0
    replay = wrap_monitor_command([sys.executable, "-c", "pass"], channels=AlertChannelConfig(), heartbeat_path=path, verify_heartbeat=True)
    assert replay.exit_code == 2


def test_watchdog_uses_default_config_dir_for_redaction(tmp_path, monkeypatch):
    monkeypatch.delenv("CRYPTO_OPTIONS_CONFIG_DIR", raising=False)
    monkeypatch.setattr("config.paths.CONFIG_DIR", tmp_path)
    (tmp_path / "account.yaml").write_text("deribit:\n  api_secret: DefaultFileSecret\n")
    (tmp_path / "overrides.yaml").write_text("monitor:\n  feishu_secret: DefaultHookSecret\n")
    cfgs = collect_sanitization_cfgs()
    assert sanitize_text("DefaultFileSecret DefaultHookSecret", cfgs) == "*** ***"


def test_secret_label_filtered_in_json_hook_and_generic_webhook(tmp_path, monkeypatch):
    marker = tmp_path / "hook.json"
    hook = _make_stub_script(
        tmp_path, "hook.py",
        "import json, os, sys\n"
        "env = {k: v for k, v in os.environ.items() if k.startswith('COT_ALERT_')}\n"
        f"json.dump([json.load(sys.stdin), env], open({str(marker)!r}, 'w'))",
    )
    secret = "FakeLabelSecret"
    label = secret.upper()
    monkeypatch.setenv("COT_ALERT_ENV_LABEL", label)
    cfgs = [{"monitor": {"feishu_secret": secret}}]
    posted = []
    channels = AlertChannelConfig(webhook_url="https://hooks.invalid/fb", alert_command=shlex.quote(str(hook)))
    dispatch = dispatch_secondary_alerts(
        channels, source="monitor_heartbeat", source_title="Alert", env_label=label,
        exit_code=2, alerts=["alert"], info=[], now=NOW_DT, sanitization_cfgs=cfgs,
        post=lambda url, *, json, timeout: (posted.append(json), _FakeResp())[1],
    )
    assert dispatch.command_sent and dispatch.webhook_sent
    check = evaluate_heartbeat(tmp_path / "missing.json", env_label=secret, sanitization_cfgs=cfgs)
    wrap = wrap_monitor_command([sys.executable, "-c", "pass"], channels=channels, env_label=label, sanitization_cfgs=cfgs)
    for result in (marker.read_text(), json.dumps(posted), json.dumps(check.as_dict()), json.dumps(wrap.as_dict())):
        assert label not in result.upper()
    assert evaluate_heartbeat(tmp_path / "missing.json", env_label="desk-2", sanitization_cfgs=cfgs).env_label == "DESK-2"


@pytest.mark.parametrize("code", [124, 127, 143])
def test_explicit_exit_is_not_misclassified_as_wrapper_failure(code):
    result = wrap_monitor_command([sys.executable, "-c", f"raise SystemExit({code})"], channels=AlertChannelConfig())
    assert result.exit_code == code
    assert f"非零退出 (exit={code})" in result.alerts[0]
