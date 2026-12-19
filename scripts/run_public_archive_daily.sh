#!/usr/bin/env bash
# Deribit 公开期权链每日只读归档脚本（供 macOS launchd 调用）。
# 仅访问 Deribit 公开只读行情接口；显式清除可能存在的 API Key 环境变量，
# 绝不触碰私有/下单接口、output/live/ 或 output/testnet/。
#   COT_ARCHIVE_RETRIES      同日重试次数（默认 2，0 = 不重试）
#   COT_ARCHIVE_RETRY_DELAY  重试前等待秒数（默认 900，给维护窗口留时间）
# 归档进程退出码 3 = 聚合包损坏或混源（审计 B-20）：不重试，日志给出 --rebuild-from-daily 修复命令。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${COT_PYTHON_BIN:-$PROJECT_DIR/.venv/bin/python}"
ARCHIVE_DIR="${COT_ARCHIVE_DIR:-$PROJECT_DIR/output/historical/deribit_archive}"
RETRIES="${COT_ARCHIVE_RETRIES:-2}"
RETRY_DELAY="${COT_ARCHIVE_RETRY_DELAY:-900}"

unset DERIBIT_API_KEY DERIBIT_API_SECRET

log() {
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] $*"
}
trap 'log "结束 Deribit 公开行情只读归档 (exit=$?)"' EXIT

if ! [[ "$RETRIES" =~ ^[0-9]+$ && "$RETRY_DELAY" =~ ^[0-9]+$ ]]; then
  log "ERROR: COT_ARCHIVE_RETRIES / COT_ARCHIVE_RETRY_DELAY 须为非负整数" >&2
  exit 2
fi
if [[ ! -x "$PYTHON_BIN" ]]; then
  log "ERROR: Python 不可执行: $PYTHON_BIN" >&2
  exit 127
fi

echo "============================================================"
log "[local $(date '+%Y-%m-%d %H:%M:%S %Z')] 开始 Deribit 公开行情只读归档"

cd "$PROJECT_DIR"
start_day=$(date '+%Y%m%d')
attempt=1
while :; do
  log "归档 attempt $attempt 开始"
  if "$PYTHON_BIN" "$PROJECT_DIR/scripts/archive_deribit_snapshot.py" \
    --archive-dir "$ARCHIVE_DIR" \
    --currency BTC \
    --aux-backfill-days 30; then
    exit 0
  else
    rc=$?
  fi
  log "归档 attempt $attempt 失败 (exit=$rc)" >&2
  if (( rc == 3 )); then
    # 审计 B-20：聚合包半写/损坏或与本次来源不一致，同日重试无效；需人工处理
    log "归档目录完整性/来源校验失败，停止重试；修复：$PYTHON_BIN scripts/archive_deribit_snapshot.py --archive-dir \"$ARCHIVE_DIR\" --rebuild-from-daily" >&2
    break
  fi
  if (( attempt > 10#$RETRIES )); then
    break
  fi

  # 以 launchd 所在地的自然日为准。等待前检查余量，唤醒后再防止休眠跨日。
  read -r day hour minute second <<< "$(date '+%Y%m%d %H %M %S')"
  remaining=$((86400 - 10#$hour * 3600 - 10#$minute * 60 - 10#$second))
  if [[ "$day" != "$start_day" ]] || (( 10#$RETRY_DELAY >= remaining )); then
    log "重试将跨日，停止归档"
    break
  fi
  log "${RETRY_DELAY}s 后同日重试（第 $attempt/$RETRIES 次）"
  if ! sleep "$RETRY_DELAY"; then
    log "重试等待失败，停止归档" >&2
    break
  fi
  if [[ "$(date '+%Y%m%d')" != "$start_day" ]]; then
    log "等待期间跨日，停止归档"
    break
  fi
  attempt=$((attempt + 1))
done
exit "$rc"
