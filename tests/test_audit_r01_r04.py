"""Carbon nfix 复审新发现 R-01..R-04 回归测试。

全部离线运行（虚构凭据、临时目录、桩对象），不联网、不下单、不触碰主仓状态。
"""

from __future__ import annotations

import copy
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import config.paths as paths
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


def _run_cli(cfg: dict, *argv: str, mock_handlers: bool = True) -> tuple[int, dict]:
    from run_trade.cli import main

    with ExitStack() as stack:
        stack.enter_context(patch("sys.argv", ["cot", *argv]))
        stack.enter_context(patch("run_trade.cli.ensure_output_dirs"))
        stack.enter_context(patch("run_trade.cli.log_setup"))
        stack.enter_context(patch("run_trade.cli.load_config", return_value=cfg))
        stack.enter_context(patch("run_trade.cli.legacy_config_drift", return_value=[]))
        stack.enter_context(patch("run_trade.cli.confirm_mainnet", return_value=True))
        mocks: dict = {}
        if mock_handlers:
            mocks = {
                name: stack.enter_context(patch(f"run_trade.cli.{name}", return_value=0))
                for name in ("run_strategy", "adopt_live_state", "show_status", "show_account")
            }
        return main(), mocks


class TestR02RejectedCommandsPreserveBindOnlyLock(unittest.TestCase):
    def test_rejected_execute_and_adopt_do_not_flip_live_history(self) -> None:
        import pandas as pd

        from run_trade.monitor import live_history_exists

        cfg_a = _base_cfg(api_key=KEY_A)
        cfg_b = _base_cfg(api_key=KEY_B)
        cfg_empty = _base_cfg(api_key="")

        # 1. 全新目录预绑定账户 A：锁文件存在但 live_history_exists() 为 False
        rc, _ = _run_cli(cfg_a, "--bind-environment")
        self.assertEqual(rc, 0)
        self.assertTrue(paths.LIVE_LOCK_PATH.exists())
        self.assertFalse(live_history_exists())

        # 2. 账户不匹配 / 空 API key 的被拒 --execute / --adopt-state 不得改写预绑定锁标签
        for bad_cfg, flag in (
            (cfg_b, "--execute"),
            (cfg_b, "--adopt-state"),
            (cfg_empty, "--execute"),
            (cfg_empty, "--adopt-state"),
        ):
            with self.subTest(flag=flag, api_key=bad_cfg["deribit"]["api_key"]):
                rc, mocks = _run_cli(bad_cfg, flag)
                self.assertEqual(rc, 1)
                self.assertFalse(live_history_exists(), f"被环境核对拒绝的 {flag} 不应改写目录锁历史")
                mocks["run_strategy"].assert_not_called()
                mocks["adopt_live_state"].assert_not_called()

        # 3. 环境通过但 _prepare_live_context 或 decision_time_check 拒绝的 --execute 也不得改写锁历史
        with patch("run_trade.executor._prepare_live_context", side_effect=RuntimeError("auth failed")):
            rc, _ = _run_cli(cfg_a, "--execute", mock_handlers=False)
        self.assertEqual(rc, 1)
        self.assertFalse(live_history_exists(), "前置检查失败的 --execute 不应翻转 live_history_exists")

        fake_cache = {
            "underlying_close": pd.DataFrame(
                {"BTC": [90_000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-12-19")])
            )
        }
        with (
            patch("run_trade.executor._prepare_live_context", return_value=(object(), object(), {"equity": 1.0}, {})),
            patch("run_trade.executor.run_step1", return_value=fake_cache),
            patch("run_trade.executor.decision_time_check", return_value="早于决策时刻 09:00 UTC"),
        ):
            rc, _ = _run_cli(cfg_a, "--execute", mock_handlers=False)
        self.assertEqual(rc, 1)
        self.assertFalse(live_history_exists(), "早于决策时刻被拒的 --execute 不应翻转 live_history_exists")

        # 4. 通过前置检查进入策略决策后，目录锁才晋升为实盘历史
        with (
            patch("run_trade.executor._prepare_live_context", return_value=(object(), object(), {"equity": 1.0}, {})),
            patch("run_trade.executor.run_step1", return_value=fake_cache),
            patch("run_trade.executor.decision_time_check", return_value=""),
            patch("run_trade.executor._resolve_strategy_target", side_effect=RuntimeError("downstream error")),
        ):
            rc, _ = _run_cli(cfg_a, "--execute", mock_handlers=False)
        self.assertEqual(rc, 1)
        self.assertTrue(live_history_exists(), "通过前置检查进入策略决策后应记录实盘历史")

        # 5. 已有实盘历史后再遇到被拒命令，不得退回未运行状态
        rc, _ = _run_cli(cfg_b, "--execute")
        self.assertEqual(rc, 1)
        self.assertTrue(live_history_exists())


class TestR03OptionQuoteDteUtc(unittest.TestCase):
    def test_option_quote_dte_converts_non_utc_timestamp_to_utc_date(self) -> None:
        from datetime import UTC, datetime, timedelta, timezone

        from models.symbols import OptionQuote

        tz_plus8 = timezone(timedelta(hours=8))
        tz_minus5 = timezone(timedelta(hours=-5))

        # +08:00 跨 UTC 零点：2026-12-16 00:30+08:00 == 2026-12-15 16:30 UTC → 距 2026-12-19 应为 4 天
        q_plus8 = OptionQuote(
            raw_symbol="BTC-19DEC26-90000-P",
            underlying="BTC",
            expiry_str="20261219",
            strike=90_000.0,
            option_type="P",
            timestamp=datetime(2026, 12, 16, 0, 30, tzinfo=tz_plus8),
        )
        self.assertEqual(q_plus8.dte, 4)

        # -05:00 跨 UTC 零点：2026-12-15 22:00-05:00 == 2026-12-16 03:00 UTC → 距 2026-12-19 应为 3 天
        q_minus5 = OptionQuote(
            raw_symbol="BTC-19DEC26-90000-P",
            underlying="BTC",
            expiry_str="20261219",
            strike=90_000.0,
            option_type="P",
            timestamp=datetime(2026, 12, 15, 22, 0, tzinfo=tz_minus5),
        )
        self.assertEqual(q_minus5.dte, 3)

        # 支持未归一化的 Deribit expiry_str 与 naive UTC timestamp
        q_unnorm = OptionQuote(
            raw_symbol="BTC-19DEC26-90000-P",
            underlying="BTC",
            expiry_str="19DEC26",
            strike=90_000.0,
            option_type="P",
            timestamp=datetime(2026, 12, 15, 16, 30),
        )
        self.assertEqual(q_unnorm.dte, 4)

        # timestamp=None 时使用 UTC 当前日期，返回非负整数
        q_now = OptionQuote(
            raw_symbol="BTC-19DEC99-90000-P",
            underlying="BTC",
            expiry_str="20991219",
            strike=90_000.0,
            option_type="P",
            timestamp=None,
        )
        expected_now_dte = (datetime(2099, 12, 19, tzinfo=UTC).date() - datetime.now(UTC).date()).days
        self.assertEqual(q_now.dte, expected_now_dte)


class TestR04RebuildBundleAuxManifestVerification(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_archive_two_days(self, *, with_funding: bool = True) -> None:
        from datetime import UTC, datetime

        from models.symbols import OptionChainSnapshot, OptionQuote
        from scripts.archive_deribit_snapshot import archive_public_snapshot

        def _snap(day: int, spot: float) -> OptionChainSnapshot:
            ts = datetime(2026, 12, day, 9, 1, tzinfo=UTC)
            q = OptionQuote(
                raw_symbol=f"BTC-{day + 1:02d}DEC26-90000-P",
                underlying="BTC",
                expiry_str=f"202612{day + 1:02d}",
                strike=90_000.0,
                option_type="P",
                mark_price=0.02,
                mark_iv=0.5,
                delta=-0.25,
                index_price=spot,
                timestamp=ts,
            )
            return OptionChainSnapshot(exchange="Deribit", underlying="BTC", timestamp=ts, quotes=[q])

        class _Rest:
            def __init__(self, spot: float) -> None:
                self.spot = spot

            def public_get(self, method: str, _params: dict):
                if method == "public/get_index_price":
                    return {"index_price": self.spot}
                if method == "public/get_delivery_prices":
                    return {"data": [{"date": "2026-12-11", "delivery_price": 89_500.0}]}
                if method == "public/get_funding_rate_history":
                    if not with_funding:
                        return []
                    ts_ms = int(datetime(2026, 12, 11, 8, 0, tzinfo=UTC).timestamp() * 1000)
                    return [{"timestamp": ts_ms, "interest_8h": 0.0001}]
                raise AssertionError(method)

        for day, spot in ((11, 90_000.0), (12, 91_000.0)):
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_snap(day, spot),
            ):
                archive_public_snapshot(self.root, rest=_Rest(spot))

    def test_parseable_truncation_never_resigns_unverified_aux(self) -> None:
        from data.historical import load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        # 旧 format-2 写入顺序是 source、元数据、计数、版本、摘要。
        prefix = (
            "source: deribit_public_archive\ncurrency: BTC\nhost: https://archive.invalid\n"
            "n_days: 2\nn_snapshots: 2\nhas_funding_8h: true\nhas_delivery_prices: true\n"
        )
        for manifest in ("{}", prefix, prefix + "bundle_format:", "bundle_format: null", "bundle_format: 0",
                         "bundle_format: -1", "bundle_format: 1\nfiles:", "source: deribit_public_archive"):
            with self.subTest(manifest=manifest):
                self._make_archive_two_days()
                (self.root / "funding_8h.csv").write_text(",rate_8h\n2026-12-11,0.9999\n")
                (self.root / "manifest.yaml").write_text(manifest)
                with patch("scripts.archive_deribit_snapshot.log_setup"):
                    self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
                rebuilt = load_bundle(self.root)
                self.assertTrue(rebuilt.funding_8h.empty)
                self.assertTrue(rebuilt.delivery_prices.empty)
                self.assertFalse((self.root / "funding_8h.csv").exists())

    def test_version_first_and_recognizable_legacy_compatibility(self) -> None:
        from scripts.archive_deribit_snapshot import rebuild_bundle_from_daily

        self._make_archive_two_days()
        path = self.root / "manifest.yaml"
        self.assertTrue(path.read_text().startswith("bundle_format: 2\n"))
        for legacy in (
            "bundle_format: 1\n",
            "source: deribit_public_archive\nn_days: 2\nn_snapshots: 2\nhas_funding_8h: true\n"
            "has_delivery_prices: true\ncurrency: BTC\nhost: https://archive.invalid\n",
        ):
            path.write_text(legacy)
            rebuilt = rebuild_bundle_from_daily(self.root)
            self.assertEqual(rebuilt.funding_8h.tolist(), [0.0001])
            self.assertEqual(rebuilt.delivery_prices.tolist(), [89_500.0])

    def test_rebuild_parses_verified_bytes_even_if_csv_is_replaced(self) -> None:
        from data.historical import load_bundle, read_series_csv
        from scripts.archive_deribit_snapshot import main as archive_main

        self._make_archive_two_days()
        funding = self.root / "funding_8h.csv"

        def swap_before_parse(source, column):
            if column == "rate_8h":
                replacement = self.root / "replacement.csv"
                replacement.write_text(",rate_8h\n2026-12-11,0.9999\n")
                replacement.replace(funding)
            return read_series_csv(source, column)

        with (
            patch("scripts.archive_deribit_snapshot.log_setup"),
            patch("scripts.archive_deribit_snapshot.read_series_csv", side_effect=swap_before_parse) as parse,
        ):
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
            self.assertEqual(parse.call_count, 2)
        rebuilt = load_bundle(self.root)
        self.assertEqual(rebuilt.funding_8h.tolist(), [0.0001])
        self.assertEqual(rebuilt.delivery_prices.tolist(), [89_500.0])

    def test_corrupt_or_nondict_manifest_discards_unverified_aux_csvs(self) -> None:
        import pandas as pd

        from data.historical import load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        for label, bad_manifest in (
            ("yaml-syntax-error", ":::not-valid-yaml: [\n"),
            ("list-top-level", "- item1\n- item2\n"),
            ("empty-truncated", ""),
            ("format2-null-files", "bundle_format: 2\nfiles: null\n"),
        ):
            with self.subTest(case=label):
                self._make_archive_two_days()
                pd.Series([0.9999], index=[pd.Timestamp("2026-12-11")], name="rate_8h").to_csv(
                    self.root / "funding_8h.csv"
                )
                (self.root / "manifest.yaml").write_text(bad_manifest, encoding="utf-8")

                with patch("scripts.archive_deribit_snapshot.log_setup"):
                    self.assertEqual(
                        archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]),
                        0,
                    )
                rebuilt = load_bundle(self.root)
                self.assertTrue(rebuilt.funding_8h.empty, f"{label}: 损坏/异常 manifest 时不得重签残留 funding_8h.csv")
                self.assertTrue(
                    rebuilt.delivery_prices.empty,
                    f"{label}: 损坏/异常 manifest 时不得重签未校验的 delivery_prices.csv",
                )

    def test_format2_manifest_rejects_unlisted_aux_csv_while_keeping_verified_one(self) -> None:
        import pandas as pd

        from data.historical import load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        # 先构建不含 funding_8h.csv（仅含 delivery_prices.csv）的合法 format-2 归档
        self._make_archive_two_days(with_funding=False)
        self.assertFalse((self.root / "funding_8h.csv").exists())
        # 往 format-2 包目录混入未登记在 manifest.files 里的篡改 funding_8h.csv
        pd.Series([0.9999], index=[pd.Timestamp("2026-12-11")], name="rate_8h").to_csv(
            self.root / "funding_8h.csv"
        )

        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(
                archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]),
                0,
            )
        rebuilt = load_bundle(self.root)
        self.assertTrue(rebuilt.funding_8h.empty, "format-2 包中未登记在 manifest.files 的辅助 CSV 不得被保留重签")
        self.assertEqual(len(rebuilt.delivery_prices), 1, "已登记且校验和匹配的 delivery_prices.csv 应保留")

    def test_legacy_format1_or_missing_manifest_still_preserves_readable_aux_csvs(self) -> None:
        import yaml

        from data.historical import load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        # 场景 A：旧版 format-1 manifest（合法 dict 且无 bundle_format / files）
        self._make_archive_two_days()
        (self.root / "manifest.yaml").write_text(
            yaml.safe_dump({"source": "deribit_public_archive", "currency": "BTC"}),
            encoding="utf-8",
        )
        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(
                archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]),
                0,
            )
        rebuilt_v1 = load_bundle(self.root)
        self.assertEqual(len(rebuilt_v1.funding_8h), 1)
        self.assertEqual(len(rebuilt_v1.delivery_prices), 1)

        # 场景 B：无 manifest.yaml
        (self.root / "manifest.yaml").unlink()
        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(
                archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]),
                0,
            )
        rebuilt_none = load_bundle(self.root)
        self.assertEqual(len(rebuilt_none.funding_8h), 1)
        self.assertEqual(len(rebuilt_none.delivery_prices), 1)


if __name__ == "__main__":
    unittest.main()
