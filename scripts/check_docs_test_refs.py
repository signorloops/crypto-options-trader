#!/usr/bin/env python3
"""CI 守卫：docs/ 里引用的 tests/test_*.py 必须真实存在（审计 #18）。

pytest 收集只能发现代码 import 的测试，发现不了文档里 referenced-but-deleted
的文件——AI_AGENT_HANDOFF.md 的可运行 pytest 命令就是因此失效的。
例外：docs/audits/ 下的历史审计报告按当时事实引用（含已删除/建议创建的
文件名），不做检查。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC_GLOB = "docs/**/*.md"
REF_RE = re.compile(r"tests/test_[a-z0-9_]+\.py")


def main() -> int:
    missing: list[tuple[Path, int, str]] = []
    for doc in sorted(ROOT.glob(DOC_GLOB)):
        if "docs/audits/" in doc.as_posix():
            continue  # 历史审计报告按当时事实引用，不检查
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for ref in REF_RE.findall(line):
                if not (ROOT / ref).exists():
                    missing.append((doc, lineno, ref))
    if missing:
        for doc, lineno, ref in missing:
            print(f"{doc.relative_to(ROOT)}:{lineno}: 引用了不存在的 {ref}")
        return 1
    print("docs/ 中的测试文件引用全部有效")
    return 0


if __name__ == "__main__":
    sys.exit(main())
