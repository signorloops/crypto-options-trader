"""状态损坏阻止执行，保留只读核对通道。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from execution.live_state import LiveExecutionState, StateContentError, StateReadError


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
        with self.assertRaisesRegex(RuntimeError, "bak"):
            LiveExecutionState.load(self.path)
        st = LiveExecutionState.load(self.path, allow_backup=True)
        self.assertTrue(st.recovered_from_backup)
        self.assertIsNotNone(st)
        self.assertEqual(st.phase, "cash")  # .bak 是上一版
        self.assertAlmostEqual(st.gross_option_cashflow_btc, 0.5)
        with self.assertRaisesRegex(RuntimeError, "只读"):
            st.save(self.path)
        self.path.unlink()
        with self.assertRaisesRegex(RuntimeError, "bak"):
            LiveExecutionState.load(self.path)

    def test_both_corrupted_refuses_cold_start(self) -> None:
        self.path.write_text("not json", encoding="utf-8")
        Path(str(self.path) + ".bak").write_text("also broken {", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "不可读"):
            LiveExecutionState.load(self.path)
        self.assertEqual(self.path.read_text(), "not json")

    def test_invalid_payload_does_not_look_like_empty_account(self) -> None:
        """根本不是状态文件（P3-5）→ StateReadError：拒绝冷启动，也不进降风险通道。"""
        for data in ('[]', '{}', '{"phase":"cash"}', '"text"', "null"):
            with self.subTest(data=data):
                self.path.write_text(data)
                with self.assertRaises(StateReadError):
                    LiveExecutionState.load(self.path)

    def test_state_file_with_illegal_fields_is_content_error_not_read_error(self) -> None:
        """确是状态文件、字段非法（复审 B-2 范围）→ StateContentError，与 StateReadError 分开。

        合并 B-2 前这几条与上一条同归 StateReadError（P3 的 _valid_payload）；现在归内容
        非法：run_trade/executor.py 据此进降风险通道，其余调用方照样拿不到对象（不会被当成
        「无状态 = 空账户」）。
        """
        for data, field_name in (
            ('{"actual_positions": {}, "fills": null}', "fills"),
            ('{"actual_positions": [], "fills": []}', "actual_positions"),
            ('{"actual_positions": {"BTC": NaN}, "fills": []}', "actual_positions"),
            ('{"actual_positions": {}, "fills": [], "gross_option_cashflow_btc": "bad"}', "gross_option_cashflow_btc"),
            ('{"decision_date": "2026-01-01", "status": "done"}', "status"),
            ('{"actual_positions": {}, "fills": [], "strategy": [1, 2]}', "strategy"),
        ):
            with self.subTest(data=data):
                self.path.write_text(data)
                with self.assertRaises(StateContentError) as ctx:
                    LiveExecutionState.load(self.path)
                self.assertNotIsInstance(ctx.exception, StateReadError)
                self.assertTrue(any(p.startswith(field_name) for p in ctx.exception.problems), ctx.exception.problems)
                self.assertIsInstance(ctx.exception.state, LiveExecutionState)
                self.assertEqual(ctx.exception.state.content_problems() + ctx.exception.state.strategy_problems(),
                                 ctx.exception.problems)

    def test_illegal_fields_do_not_fall_back_to_bak(self) -> None:
        """主文件字段非法时不回退 .bak（复审 C-R4）：即便有合法 .bak，也报内容非法、主文件原样保留。"""
        LiveExecutionState(phase="cash", gross_option_cashflow_btc=0.5).save(self.path)
        LiveExecutionState(phase="short_put", gross_option_cashflow_btc=0.7).save(self.path)
        self.path.write_text('{"actual_positions": [], "fills": []}', encoding="utf-8")
        for allow_backup in (False, True):
            with self.subTest(allow_backup=allow_backup), self.assertRaises(StateContentError) as ctx:
                LiveExecutionState.load(self.path, allow_backup=allow_backup)
            self.assertFalse(ctx.exception.state.recovered_from_backup)
        self.assertEqual(self.path.read_text(encoding="utf-8"), '{"actual_positions": [], "fills": []}')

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
