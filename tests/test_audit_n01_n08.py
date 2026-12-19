"""Carbon 复审新发现 N-01..N-08 回归测试。

全部离线运行（虚构凭据、临时目录、桩对象），不联网、不下单、不触碰主仓状态。
"""

from __future__ import annotations

import copy
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import config.paths as paths
from config.environment import live_environment, market_environment
from config.loader import load_strategy_config, validate_config
from config.schema import ConfigError
from deribit.rest import DeribitRest
from execution.environment import (
    ENV_MARKER_NAME,
    LiveEnvironmentError,
    bind_live_environment,
    check_live_environment,
)
from execution.live_state import default_state_path

KEY_A = "fictional-client-id-nfix-A"
MAINNET_HOST = "https://www.deribit.com"
TESTNET_HOST = "https://test.deribit.com"


def _base_cfg(*, testnet: bool = True, host: str = MAINNET_HOST, api_key: str = KEY_A) -> dict:
    cfg = copy.deepcopy(load_strategy_config())
    cfg["deribit"].update(
        {
            "testnet": testnet,
            "host": host,
            "api_key": api_key,
            "api_secret": "fictional-secret-nfix" if api_key else "",
        }
    )
    return cfg


def _run_cli(cfg: dict, *argv: str) -> tuple[int, dict]:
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


class TestN02TestnetHostAndEmptyAccount(unittest.TestCase):
    def test_testnet_with_default_mainnet_host_aligns_with_rest_and_allows_explicit_host(self) -> None:
        cfg_implicit = _base_cfg(testnet=True, host=MAINNET_HOST)
        cfg_explicit = _base_cfg(testnet=True, host=TESTNET_HOST)

        env = live_environment(cfg_implicit)
        rest = DeribitRest(host=cfg_implicit["deribit"]["host"], testnet=True)
        self.assertEqual(env.network, "testnet")
        self.assertEqual(env.host, TESTNET_HOST)
        self.assertEqual(rest.base_url, f"{TESTNET_HOST}/api/v2")
        self.assertEqual(market_environment(cfg_implicit), {"network": "testnet", "host": TESTNET_HOST})

        # 先按仅配 testnet: true 绑定目录，再显式补写 host: https://test.deribit.com，不应冲突锁死
        bind_live_environment(cfg_implicit)
        marker = json.loads((default_state_path().parent / ENV_MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual(marker["host"], TESTNET_HOST)
        self.assertEqual(check_live_environment(cfg_explicit), env)

    def test_mainnet_flag_with_testnet_host_is_rejected(self) -> None:
        for bad_host in (TESTNET_HOST, "https://TEST.DERIBIT.COM/api/v2", "test.deribit.com"):
            with self.subTest(host=bad_host):
                cfg = _base_cfg(testnet=False, host=bad_host)
                with self.assertRaises(ConfigError):
                    validate_config(cfg)
                with self.assertRaises(ValueError):
                    live_environment(cfg)

    def test_bind_true_rejects_empty_account_and_leaves_no_marker(self) -> None:
        cfg_no_key = _base_cfg(testnet=True, host=TESTNET_HOST, api_key="")
        with self.assertRaises(LiveEnvironmentError):
            check_live_environment(cfg_no_key, bind=True)
        marker_path = default_state_path().parent / ENV_MARKER_NAME
        self.assertFalse(marker_path.exists())

        for flag, target in (("--execute", "run_strategy"), ("--adopt-state", "adopt_live_state")):
            with self.subTest(flag=flag):
                rc, mocks = _run_cli(cfg_no_key, flag)
                self.assertEqual(rc, 1)
                mocks[target].assert_not_called()
                self.assertFalse(marker_path.exists())

        # 补齐 API key 后可正常绑定并执行
        rc, mocks = _run_cli(_base_cfg(testnet=True, host=TESTNET_HOST, api_key=KEY_A), "--execute")
        self.assertEqual(rc, 0)
        mocks["run_strategy"].assert_called_once()
        self.assertTrue(marker_path.exists())


if __name__ == "__main__":
    unittest.main()
