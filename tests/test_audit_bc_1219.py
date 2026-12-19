"""12 月 19 日复审回归。只使用离线请求、虚构凭据和临时目录。"""

from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests
from urllib3.exceptions import MaxRetryError

from run_trade.alerts import sanitize_monitor_text, send_monitor_alert
from run_trade.monitor import MonitorReport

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
