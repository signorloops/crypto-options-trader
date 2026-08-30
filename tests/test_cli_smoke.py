"""run_trade/cli.py 冒烟测试（审计 #19：0% → 主分发路径可跑）。

只覆盖 main() 的 --status 分支（无网络、无实盘状态的空目录场景）与
错误分支——证明 argparse 分发、日志初始化、load_config 链路可用。
--plan/--execute/--account 涉及网络与锁，由 dry-run harness 类测试
（test_live_execution 等）从下层覆盖，不在 CLI 层重复。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from run_trade.cli import main


class CliMainSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.EMPTY_DIR = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_on_empty_output_dir_returns_zero(self) -> None:
        """--status 在无实盘状态、无 journal 的空输出目录下正常退出。"""
        with patch("sys.argv", ["cot", "--status"]), \
             patch("run_trade.cli.ensure_output_dirs"), \
             patch("run_trade.cli.log_setup"), \
             patch("run_trade.cli.WHEEL_JOURNAL_PATH", self.EMPTY_DIR / "wheel_journal.json"), \
             patch("run_trade.cli.LIVE_LOG_PATH", self.EMPTY_DIR / "live.log"):
            rc = main()
        self.assertEqual(rc, 0)

    def test_dispatch_error_returns_one(self) -> None:
        """分发目标抛异常时 main() 捕获并返回 1（不裸抛）。"""
        with patch("sys.argv", ["cot", "--status"]), \
             patch("run_trade.cli.ensure_output_dirs"), \
             patch("run_trade.cli.log_setup"), \
             patch("run_trade.cli.load_config", return_value={}), \
             patch("run_trade.cli.show_status", side_effect=RuntimeError("boom")):
            rc = main()
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
