"""P0-4 回归：execution_state.json 损坏不得锁死运维通道。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from execution.live_state import LiveExecutionState


class LiveStateDurabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "execution_state.json"

    def tearDown(self) -> None:
        self.dir.cleanup()

    def test_corrupted_main_falls_back_to_bak(self) -> None:
        LiveExecutionState(phase="cash", gross_option_cashflow_btc=0.5).save(self.path)
        LiveExecutionState(phase="short_put", gross_option_cashflow_btc=0.7).save(self.path)
        # 掉电截断主文件
        self.path.write_text('{"phase": "short_put", "gross_opt', encoding="utf-8")
        st = LiveExecutionState.load(self.path)
        self.assertIsNotNone(st)
        self.assertEqual(st.phase, "cash")  # .bak 是上一版
        self.assertAlmostEqual(st.gross_option_cashflow_btc, 0.5)

    def test_both_corrupted_returns_none_not_exception(self) -> None:
        self.path.write_text("not json", encoding="utf-8")
        Path(str(self.path) + ".bak").write_text("also broken {", encoding="utf-8")
        # JSONDecodeError 是 ValueError 子类，曾逃过所有 except RuntimeError
        st = LiveExecutionState.load(self.path)
        self.assertIsNone(st)

    def test_missing_file_returns_none(self) -> None:
        self.assertIsNone(LiveExecutionState.load(self.path))

    def test_save_writes_fsynced_content_and_rotates_bak(self) -> None:
        LiveExecutionState(phase="v1", gross_option_cashflow_btc=0.1).save(self.path)
        LiveExecutionState(phase="v2", gross_option_cashflow_btc=0.2).save(self.path)
        st = LiveExecutionState.load(self.path)
        self.assertEqual(st.phase, "v2")
        bak = Path(str(self.path) + ".bak")
        self.assertTrue(bak.exists())
        self.assertIn('"phase": "v1"', bak.read_text(encoding="utf-8"))
        # 无残留 .tmp
        self.assertFalse(Path(str(self.path) + ".tmp").exists())

    def test_legacy_field_migration_still_works(self) -> None:
        self.path.write_text(
            '{"phase": "x", "actual_option_cashflow_btc": 0.42, "unknown_key": 1}',
            encoding="utf-8",
        )
        st = LiveExecutionState.load(self.path)
        self.assertAlmostEqual(st.gross_option_cashflow_btc, 0.42)


if __name__ == "__main__":
    unittest.main()
