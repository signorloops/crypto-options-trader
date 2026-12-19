"""审计 B-14：状态、cache、锁按环境（网络 / 主机 / 币种 / 非敏感账户指纹）隔离。

全部离线：虚构账户 key、临时目录，run_strategy / adopt_live_state 以桩替代，不联网、不下单。
"""

from __future__ import annotations

import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

import config.paths as paths
from config.environment import account_fingerprint, live_environment, market_environment, normalize_host
from config.loader import live_config_hash
from data.cache import load_cache, save_cache
from execution.environment import (
    ENV_MARKER_NAME,
    LiveEnvironmentMismatch,
    LiveEnvironmentUnbound,
    bind_live_environment,
    check_live_environment,
    live_command_locks,
)
from execution.live_state import default_state_path
from models.symbols import OptionChainSnapshot

KEY_A = "fictional-client-id-A"
KEY_B = "fictional-client-id-B"
TESTNET = "https://test.deribit.com"
MAINNET = "https://www.deribit.com"


def _cfg(key: str = KEY_A, *, testnet: bool = True, host: str = TESTNET, currency: str = "BTC") -> dict:
    return {
        "deribit": {"testnet": testnet, "host": host, "currency": currency, "api_key": key, "api_secret": "fictional-secret"},
        "monitor": {"webhook_url": ""},
        "data": {"source": "deribit", "append_history": True, "max_history_days": 252},
    }


def _live_dir() -> Path:
    return default_state_path().parent


def _write_state() -> None:
    path = default_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 2, "decision_date": "2026-12-18", "status": "confirmed"}), encoding="utf-8")


def _main(cfg: dict, *argv: str) -> tuple[int, dict]:
    """跑 CLI main，执行目标以桩替代；返回 (退出码, {目标: mock})。"""
    from run_trade.cli import main

    with ExitStack() as stack:
        stack.enter_context(patch("sys.argv", ["cot", *argv]))
        stack.enter_context(patch("run_trade.cli.ensure_output_dirs"))
        stack.enter_context(patch("run_trade.cli.log_setup"))
        stack.enter_context(patch("run_trade.cli.load_config", return_value=cfg))
        stack.enter_context(patch("run_trade.cli.legacy_config_drift", return_value=[]))
        stack.enter_context(patch("run_trade.cli.confirm_mainnet", return_value=True))
        mocks = {
            name: stack.enter_context(patch(f"run_trade.cli.{name}", return_value=0))
            for name in ("run_strategy", "adopt_live_state", "show_status", "show_account")
        }
        return main(), mocks


class IdentityTest(unittest.TestCase):
    def test_fingerprint_is_stable_non_sensitive_and_account_specific(self) -> None:
        fp_a = account_fingerprint({"api_key": KEY_A})
        self.assertEqual(fp_a, account_fingerprint({"api_key": f" {KEY_A} "}))
        self.assertNotEqual(fp_a, account_fingerprint({"api_key": KEY_B}))
        self.assertEqual(len(fp_a), 16)
        self.assertNotIn(KEY_A, fp_a)
        self.assertEqual(account_fingerprint({}), "")

    def test_host_normalization_and_network(self) -> None:
        self.assertEqual(normalize_host("https://Test.Deribit.com/api/v2/"), TESTNET)
        self.assertEqual(normalize_host(None), MAINNET)
        self.assertEqual(live_environment(_cfg(testnet=False, host=MAINNET)).network, "mainnet")
        self.assertEqual(live_environment({"deribit": {"testnet": "true"}}).network, "mainnet", "非布尔 true 不算 testnet")

    def test_config_hash_covers_host(self) -> None:
        cfg = _cfg()
        before = live_config_hash(cfg)
        cfg["deribit"]["host"] = "https://other.example.invalid"
        self.assertNotEqual(live_config_hash(cfg), before)
        cfg2 = _cfg()
        cfg2["deribit"]["api_key"] = KEY_B
        self.assertEqual(live_config_hash(cfg2), before, "凭据不进摘要（账户由目录绑定强制核对）")


class DirectoryBindingTest(unittest.TestCase):
    def test_fresh_directory_binds_on_first_execute(self) -> None:
        rc, mocks = _main(_cfg(), "--execute")
        self.assertEqual(rc, 0)
        mocks["run_strategy"].assert_called_once()
        marker = json.loads((_live_dir() / ENV_MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual((marker["network"], marker["host"], marker["account"]), ("testnet", TESTNET, account_fingerprint({"api_key": KEY_A})))
        self.assertNotIn(KEY_A, json.dumps(marker))

    def test_other_account_in_same_directory_is_refused_everywhere(self) -> None:
        """账户 A 的目录（含状态 / fills / 权利金池）不得被账户 B 继承——空仓也一样。"""
        self.assertEqual(_main(_cfg(KEY_A), "--execute")[0], 0)
        _write_state()
        for flag, target in (("--execute", "run_strategy"), ("--adopt-state", "adopt_live_state"),
                             ("--status", "show_status"), ("--plan", "run_strategy"), ("--account", "show_account")):
            with self.subTest(flag=flag):
                rc, mocks = _main(_cfg(KEY_B), flag)
                self.assertEqual(rc, 1)
                mocks[target].assert_not_called()
        self.assertEqual(_main(_cfg(KEY_A), "--status")[0], 0, "原账户照常")

    def test_network_switch_in_same_directory_is_refused_and_cannot_be_rebound(self) -> None:
        self.assertEqual(_main(_cfg(), "--execute")[0], 0)
        mainnet = _cfg(testnet=False, host=MAINNET)
        rc, mocks = _main(mainnet, "--execute")
        self.assertEqual(rc, 1)
        mocks["run_strategy"].assert_not_called()
        self.assertEqual(_main(mainnet, "--bind-environment")[0], 1)
        with self.assertRaisesRegex(LiveEnvironmentMismatch, "network"):
            check_live_environment(mainnet)

    def test_key_rotation_requires_explicit_rebind(self) -> None:
        self.assertEqual(_main(_cfg(KEY_A), "--execute")[0], 0)
        with self.assertRaisesRegex(LiveEnvironmentMismatch, "轮换了 API key"):
            check_live_environment(_cfg(KEY_B))
        self.assertEqual(_main(_cfg(KEY_B), "--bind-environment")[0], 0)
        marker = json.loads((_live_dir() / ENV_MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual(marker["previous"]["account"], account_fingerprint({"api_key": KEY_A}))
        rc, mocks = _main(_cfg(KEY_B), "--execute")
        self.assertEqual(rc, 0)
        mocks["run_strategy"].assert_called_once()

    def test_legacy_directory_requires_explicit_migration(self) -> None:
        _write_state()  # 升级前的目录：有状态、无绑定标记
        for flag, target in (("--execute", "run_strategy"), ("--adopt-state", "adopt_live_state")):
            with self.subTest(flag=flag):
                rc, mocks = _main(_cfg(), flag)
                self.assertEqual(rc, 1)
                mocks[target].assert_not_called()
        self.assertFalse((_live_dir() / ENV_MARKER_NAME).exists(), "不得静默自动绑定旧目录")
        rc, mocks = _main(_cfg(), "--status")
        self.assertEqual(rc, 0, "只读命令只告警")
        mocks["show_status"].assert_called_once()
        with pytest.raises(LiveEnvironmentUnbound):
            check_live_environment(_cfg(), bind=True)
        self.assertEqual(_main(_cfg(), "--bind-environment")[0], 0)
        rc, mocks = _main(_cfg(), "--execute")
        self.assertEqual(rc, 0)
        mocks["run_strategy"].assert_called_once()

    def test_bind_requires_credentials(self) -> None:
        self.assertEqual(_main(_cfg(""), "--bind-environment")[0], 1)
        self.assertFalse((_live_dir() / ENV_MARKER_NAME).exists())


class MonitorEnvironmentTest(unittest.TestCase):
    def test_mismatch_is_a_monitor_failure_before_any_account_query(self) -> None:
        from run_trade.monitor import MONITOR_FAILURE_EXIT_CODE, run_monitor

        check_live_environment(_cfg(KEY_A), bind=True)
        with patch("deribit.executor.OptionsRebalancer") as rebalancer, patch("run_trade.alerts.send_monitor_alert") as send:
            self.assertEqual(run_monitor(_cfg(KEY_B)), MONITOR_FAILURE_EXIT_CODE)
        rebalancer.assert_not_called()
        send.assert_called_once()
        self.assertNotIn(KEY_B, json.dumps(send.call_args.args[1].alerts, ensure_ascii=False))

    def test_unbound_legacy_directory_is_an_alert_not_silence(self) -> None:
        from run_trade.monitor import evaluate_monitor

        report = evaluate_monitor(
            _cfg(), summary={"equity": 1.0, "maintenance_margin": 0.0}, actual={}, live_state=None,
            spot=90_000.0, open_orders=0, now=pd.Timestamp("2026-12-19 03:00", tz="UTC"),
            environment_error="输出目录未绑定实盘环境",
        )
        self.assertIn("输出目录未绑定实盘环境", report.alerts)


class AccountLockTest(unittest.TestCase):
    def test_same_account_two_directories_are_mutually_exclusive(self) -> None:
        other_dir_lock = Path(paths.LIVE_LOCK_PATH).parent.parent / "other-output" / "live" / "execution.lock"
        with live_command_locks(_cfg(KEY_A)):
            with patch.object(paths, "LIVE_LOCK_PATH", other_dir_lock), self.assertRaisesRegex(RuntimeError, "账户"):  # noqa: SIM117
                with live_command_locks(_cfg(KEY_A)):
                    self.fail("同一账户的第二个目录不应拿到锁")
            with patch.object(paths, "LIVE_LOCK_PATH", other_dir_lock), live_command_locks(_cfg(KEY_B)):
                pass  # 不同账户、不同目录互不影响
        with patch.object(paths, "LIVE_LOCK_PATH", other_dir_lock), live_command_locks(_cfg(KEY_A)):
            pass  # 释放后可重入

    def test_testnet_and_mainnet_locks_are_distinct(self) -> None:
        other_dir_lock = Path(paths.LIVE_LOCK_PATH).parent.parent / "mainnet-output" / "live" / "execution.lock"
        with live_command_locks(_cfg(KEY_A)), patch.object(paths, "LIVE_LOCK_PATH", other_dir_lock), \
                live_command_locks(_cfg(KEY_A, testnet=False, host=MAINNET)):
            pass


def _snap(day: str) -> OptionChainSnapshot:
    return OptionChainSnapshot(exchange="Deribit", underlying="BTC", timestamp=pd.Timestamp(f"{day} 09:00", tz="UTC").to_pydatetime(), quotes=[])


class LiveCacheEnvironmentTest(unittest.TestCase):
    def _old_cache(self, environment: dict | None) -> None:
        close = pd.DataFrame({"BTC": [90_000.0]}, index=[pd.Timestamp("2026-12-17")])
        save_cache(close, [_snap("2026-12-17")], paths.LIVE_CACHE_PATH, environment=environment)

    def _merge(self, cfg: dict) -> int:
        from step1_data import _append_history_if_compatible

        new_close = pd.DataFrame({"BTC": [91_000.0]}, index=[pd.Timestamp("2026-12-18")])
        _close, snaps = _append_history_if_compatible(new_close, [_snap("2026-12-18")], cfg)
        return len(snaps)

    def setUp(self) -> None:
        self._patches = ExitStack()
        tmp = default_state_path().parent
        self._patches.enter_context(patch.object(paths, "LIVE_CACHE_PATH", tmp / "option_chain.pkl"))
        self._patches.enter_context(patch("step1_data.cache_path_for", lambda cfg: paths.LIVE_CACHE_PATH))
        self._patches.enter_context(patch("data.cache.ensure_output_dirs"))
        tmp.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._patches.close()

    def test_other_network_history_is_not_merged(self) -> None:
        self._old_cache(market_environment(_cfg(testnet=False, host=MAINNET)))
        self.assertEqual(self._merge(_cfg()), 1, "testnet 不合并 mainnet 快照历史")

    def test_untagged_legacy_cache_is_not_merged_until_migrated(self) -> None:
        self._old_cache(None)
        self.assertEqual(self._merge(_cfg()), 1)
        bind_live_environment(_cfg())  # 显式迁移给 cache 打标签
        self.assertEqual(load_cache(paths.LIVE_CACHE_PATH)["environment"], market_environment(_cfg()))
        self.assertEqual(self._merge(_cfg()), 2)

    def test_same_network_history_merges(self) -> None:
        self._old_cache(market_environment(_cfg(KEY_B)))
        self.assertEqual(self._merge(_cfg(KEY_A)), 2, "行情 cache 只按网络 / 主机区分，与账户无关")

    def test_migration_refuses_cache_of_other_network(self) -> None:
        self._old_cache(market_environment(_cfg(testnet=False, host=MAINNET)))
        with self.assertRaises(LiveEnvironmentMismatch):
            bind_live_environment(_cfg())
        self.assertFalse((_live_dir() / ENV_MARKER_NAME).exists())


if __name__ == "__main__":
    unittest.main()
