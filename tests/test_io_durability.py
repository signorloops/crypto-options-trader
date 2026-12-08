"""io_durability.atomic_replace 的落盘语义（specs/tla/AtomicSave.tla F7）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import io_durability
from io_durability import atomic_replace, durable_fsync, load_with_bak


class DurableFsyncTest(unittest.TestCase):
    def test_darwin_uses_full_fsync(self) -> None:
        """macOS 的 os.fsync 不是落盘屏障：必须用 F_FULLFSYNC。"""
        import fcntl

        calls: list[tuple[int, int]] = []
        with (
            patch.object(io_durability.sys, "platform", "darwin"),
            patch.object(fcntl, "F_FULLFSYNC", 51, create=True),
            patch.object(fcntl, "fcntl", side_effect=lambda fd, op: calls.append((fd, op))),
            patch.object(io_durability.os, "fsync") as plain,
        ):
            durable_fsync(7)
        self.assertEqual(calls, [(7, 51)])
        plain.assert_not_called()

    def test_darwin_falls_back_when_full_fsync_unsupported(self) -> None:
        import fcntl

        with (
            patch.object(io_durability.sys, "platform", "darwin"),
            patch.object(fcntl, "F_FULLFSYNC", 51, create=True),
            patch.object(fcntl, "fcntl", side_effect=OSError("ENOTSUP")),
            patch.object(io_durability.os, "fsync") as plain,
        ):
            durable_fsync(7)
        plain.assert_called_once_with(7)

    def test_other_platforms_use_fsync(self) -> None:
        with (
            patch.object(io_durability.sys, "platform", "linux"),
            patch.object(io_durability.os, "fsync") as plain,
        ):
            durable_fsync(7)
        plain.assert_called_once_with(7)


class AtomicReplaceTest(unittest.TestCase):
    def test_tmp_bak_and_dir_are_all_synced(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            path.write_bytes(b"v1")
            with patch.object(io_durability, "durable_fsync", side_effect=os.fsync) as fs:
                atomic_replace(path, lambda fh: fh.write(b"v2"))
            # tmp 文件、.bak 拷贝、目录项：三次落盘
            self.assertEqual(fs.call_count, 3)
            self.assertEqual(path.read_bytes(), b"v2")
            self.assertEqual(path.with_suffix(".json.bak").read_bytes(), b"v1")

    def test_load_falls_back_to_bak(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            atomic_replace(path, lambda fh: fh.write(b"v1"))
            atomic_replace(path, lambda fh: fh.write(b"v2"))
            path.write_bytes(b"")  # 主文件损坏

            def reader(p: Path):
                data = p.read_bytes() if p.exists() else b""
                return data or None

            self.assertEqual(load_with_bak(path, reader), b"v1")


if __name__ == "__main__":
    unittest.main()
