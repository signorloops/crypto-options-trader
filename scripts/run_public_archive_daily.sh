#!/usr/bin/env bash
# Deribit 公开期权链每日只读归档脚本（供 macOS launchd 调用）。
# 仅访问 Deribit 公开只读行情接口；显式清除可能存在的 API Key 环境变量，
# 绝不触碰私有/下单接口、output/live/ 或 output/testnet/。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${COT_PYTHON_BIN:-$PROJECT_DIR/.venv/bin/python}"
ARCHIVE_DIR="${COT_ARCHIVE_DIR:-$PROJECT_DIR/output/historical/deribit_archive}"

unset DERIBIT_API_KEY DERIBIT_API_SECRET

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] ERROR: Python 不可执行: $PYTHON_BIN" >&2
  exit 127
fi

echo "============================================================"
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] [local $(date '+%Y-%m-%d %H:%M:%S %Z')] 开始 Deribit 公开行情只读归档"

cd "$PROJECT_DIR"
"$PYTHON_BIN" "$PROJECT_DIR/scripts/archive_deribit_snapshot.py" \
  --archive-dir "$ARCHIVE_DIR" \
  --currency BTC \
  --aux-backfill-days 30
rc=$?

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] 结束 Deribit 公开行情只读归档 (exit=$rc)"
exit "$rc"
