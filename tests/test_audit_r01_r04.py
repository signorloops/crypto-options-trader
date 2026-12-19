"""Carbon nfix 复审新发现 R-01..R-04 回归测试。

全部离线运行（虚构凭据、临时目录、桩对象），不联网、不下单、不触碰主仓状态。
"""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from config.loader import load_strategy_config

KEY_A = "fictional-client-id-rfix-A"
KEY_B = "fictional-client-id-rfix-B"
MAINNET_HOST = "https://www.deribit.com"
TESTNET_HOST = "https://test.deribit.com"


def _base_cfg(*, testnet: bool = True, host: str = TESTNET_HOST, api_key: str = KEY_A) -> dict:
    cfg = copy.deepcopy(load_strategy_config())
    cfg["deribit"].update(
        {
            "testnet": testnet,
            "host": host,
            "api_key": api_key,
            "api_secret": "fictional-secret-rfix" if api_key else "",
        }
    )
    return cfg


class TestR01MonitorAndWebhookSanitization(unittest.TestCase):
    def test_webhook_connection_error_redacts_relative_path_query_and_password(self) -> None:
        import pandas as pd
        import requests
        from urllib3.exceptions import MaxRetryError

        from run_trade.alerts import send_monitor_alert
        from run_trade.monitor import MonitorReport

        path_secret = "SUPER_SECRET_BOT_TOKEN_9988"
        query_secret = "QUERY_SECRET_TOKEN_7766"
        pass_secret = "BASIC_PASS_SECRET_5544"
        feishu_secret = "FEISHU_SIGN_SECRET_3322"
        url = (
            f"  http://user:{pass_secret}@127.0.0.1:1"
            f"/bot123456:{path_secret}/sendMessage?chat_id=99887766&sig={query_secret}  "
        )
        cfg = _base_cfg()
        cfg["monitor"]["webhook_url"] = url
        cfg["monitor"]["feishu_secret"] = f"  {feishu_secret}  "

        rel_target = f"/bot123456:{path_secret}/sendMessage?chat_id=99887766&sig={query_secret}"

        def failing_post(_url, *, json, timeout):
            # 模拟 urllib3/requests 连接失败：异常文本仅含相对路径 + query，不含 scheme://host
            err = MaxRetryError(None, rel_target, reason=OSError(f"auth :{pass_secret}@ sign={feishu_secret}"))
            raise requests.exceptions.ConnectionError(err)

        report = MonitorReport(alerts=["测试告警"])
        with self.assertLogs("run_trade.alerts", level="ERROR") as logs:
            sent = send_monitor_alert(
                cfg,
                report,
                now=pd.Timestamp("2026-12-19 10:00", tz="UTC"),
                post=failing_post,
            )

        self.assertFalse(sent)
        joined = "\n".join(logs.output)
        self.assertIn("http://127.0.0.1:1/***", joined)
        for secret in (path_secret, query_secret, pass_secret, feishu_secret, "99887766"):
            self.assertNotIn(secret, joined, f"webhook 错误日志不应泄露 {secret}")

    def test_run_monitor_sanitizes_caught_subexception_alerts_and_stripped_secrets(self) -> None:
        import pandas as pd

        from run_trade.monitor import run_monitor

        secret_key = "API_KEY_WITH_SPACE_1122"
        secret_tok = "API_SECRET_WITH_SPACE_3344"
        hook_path_secret = "FEISHU_HOOK_SECRET_5566"
        feishu_secret = "FEISHU_SIGN_SECRET_7788"
        cfg = _base_cfg(api_key=f"  {secret_key}  ")
        cfg["deribit"]["api_secret"] = f" {secret_tok}\n"
        cfg["monitor"]["webhook_url"] = f" https://open.feishu.cn/open-apis/bot/v2/hook/{hook_path_secret} "
        cfg["monitor"]["feishu_secret"] = f" {feishu_secret} "

        class _Rest:
            def public_get(self, method, _params):
                return {"index_price": 90_000.0} if method == "public/get_index_price" else {}

            def private_get(self, method, _params):
                if method == "private/get_position":
                    return {"size": 0.0}
                return []

        class _Reb:
            rest = _Rest()
            currency = "BTC"

            def get_account_summary(self):
                return {"equity": 1.0, "maintenance_margin": 0.0}

            def get_positions(self):
                return pd.Series(dtype=float)

            def get_open_orders(self):
                return []

            def strategy_position_problems(self):
                raise RuntimeError(
                    f"positions query failed key={secret_key} sec={secret_tok} "
                    f"rel=/open-apis/bot/v2/hook/{hook_path_secret} sign={feishu_secret}"
                )

        sent_reports: list = []

        def _capture_send(_cfg, report, *, now):
            sent_reports.append(report)
            return True

        with (
            patch("deribit.executor.OptionsRebalancer", return_value=_Reb()),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.alerts.send_monitor_alert", side_effect=_capture_send),
            self.assertLogs("run_trade.monitor", level="ERROR") as logs,
        ):
            rc = run_monitor(cfg, now=pd.Timestamp("2026-12-19 10:00", tz="UTC"))

        self.assertEqual(rc, 2)
        self.assertEqual(len(sent_reports), 1)
        combined = "\n".join(logs.output) + "\n" + "\n".join(sent_reports[0].alerts)
        for secret in (secret_key, secret_tok, hook_path_secret, feishu_secret):
            self.assertNotIn(secret, combined, f"巡检日志与外发告警不应泄露 {secret}")
        self.assertIn("全账户仓位核对失败", combined)


if __name__ == "__main__":
    unittest.main()
