"""审计确认回归：option_chain.pkl 的原子写/回退对齐 execution/live_state.py。

修复前 data/cache.py 弱于 live_state：save 无 .bak 轮转、无目录项 fsync；
load 裸 pickle.load，掉电/截断（EOFError / UnpicklingError）直接炸穿
step2/step4/run_trade 的所有入口。
"""

from __future__ import annotations

import pickle
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from data.cache import load_cache, save_cache
from models.symbols import OptionChainSnapshot


def _snap(day: str) -> OptionChainSnapshot:
    return OptionChainSnapshot(
        exchange="Synthetic",
        underlying="BTC",
        timestamp=datetime.fromisoformat(day).replace(tzinfo=UTC),
        quotes=[],
    )


def _frame(day: str, price: float) -> pd.DataFrame:
    return pd.DataFrame({"BTC": [price]}, index=[pd.Timestamp(day)])


class CacheDurabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.path = self.root / "option_chain.pkl"
        # save_cache 会把 underlying_close 落盘到全局 UNDERLYING_PATH，测试里
        # 重定向到临时目录，避免污染仓库 output/。
        self.underlying = self.root / "underlying_close.csv"
        patches = [
            patch("data.cache.UNDERLYING_PATH", self.underlying),
            patch("data.cache.ensure_output_dirs", lambda: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        self.dir.cleanup()

    def test_corrupted_main_falls_back_to_bak(self) -> None:
        save_cache(_frame("2026-08-20", 58000.0), [_snap("2026-08-20")], self.path)
        save_cache(_frame("2026-08-21", 59000.0), [_snap("2026-08-21")], self.path)
        # 掉电截断主文件（EOFError 路径）
        self.path.write_bytes(self.path.read_bytes()[:12])
        cache = load_cache(self.path)
        self.assertIsNotNone(cache)
        # .bak 是上一版（v1）
        self.assertEqual(cache["underlying_close"].iloc[-1, 0], 58000.0)
        self.assertEqual(cache["snapshots"][0].timestamp.date().isoformat(), "2026-08-20")

    def test_garbage_main_falls_back_to_bak(self) -> None:
        save_cache(_frame("2026-08-20", 58000.0), [_snap("2026-08-20")], self.path)
        save_cache(_frame("2026-08-21", 59000.0), [_snap("2026-08-21")], self.path)
        # 非 pickle 字节（UnpicklingError 路径）
        self.path.write_bytes(b"\x00\x01not a pickle at all\xff")
        cache = load_cache(self.path)
        self.assertIsNotNone(cache)
        # .bak 是上一版（v1）
        self.assertEqual(cache["underlying_close"].iloc[-1, 0], 58000.0)

    def test_both_corrupted_returns_none_not_exception(self) -> None:
        self.path.write_bytes(b"garbage main")
        Path(str(self.path) + ".bak").write_bytes(b"garbage bak")
        # 修复前 UnpicklingError/EOFError 直接炸穿调用方，此处必须返回 None
        self.assertIsNone(load_cache(self.path))

    def test_non_dict_payload_returns_none(self) -> None:
        # 完好 pickle 但不是 dict（手写/旧工具产物）：视为损坏而非透传
        self.path.write_bytes(pickle.dumps(["not", "a", "cache"]))
        self.assertIsNone(load_cache(self.path))

    def test_missing_file_returns_none(self) -> None:
        self.assertIsNone(load_cache(self.path))

    def test_save_rotates_bak_and_leaves_no_tmp(self) -> None:
        save_cache(_frame("2026-08-20", 58000.0), [_snap("2026-08-20")], self.path)
        save_cache(_frame("2026-08-21", 59000.0), [_snap("2026-08-21")], self.path)
        cache = load_cache(self.path)
        self.assertEqual(cache["underlying_close"].iloc[-1, 0], 59000.0)
        # .bak 保留上一版
        bak = Path(str(self.path) + ".bak")
        self.assertTrue(bak.exists())
        bak_cache = pickle.loads(bak.read_bytes())
        self.assertEqual(bak_cache["underlying_close"].iloc[-1, 0], 58000.0)
        # 无残留 .tmp
        self.assertFalse(Path(str(self.path) + ".tmp").exists())
        # side-effect CSV 正常落盘
        self.assertTrue(self.underlying.exists())

    def test_legacy_cache_without_optional_fields_loads(self) -> None:
        # 早期 schema 只有 underlying_close + snapshots（无 funding_8h /
        # delivery_prices / data_source）；调用方全部走 .get()，必须照常加载。
        legacy = {"underlying_close": _frame("2026-08-19", 57000.0), "snapshots": [_snap("2026-08-19")]}
        self.path.write_bytes(pickle.dumps(legacy))
        cache = load_cache(self.path)
        self.assertIsNotNone(cache)
        self.assertEqual(cache["underlying_close"].iloc[-1, 0], 57000.0)
        self.assertNotIn("funding_8h", cache)
        self.assertNotIn("data_source", cache)
        # 典型消费路径（bundle_from_cache / step4）对 legacy cache 的 .get 均为 None
        self.assertIsNone(cache.get("funding_8h"))
        self.assertIsNone(cache.get("delivery_prices"))


if __name__ == "__main__":
    unittest.main()
