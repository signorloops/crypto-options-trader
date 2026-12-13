#!/usr/bin/env bash
# Testnet 每日定时连跑脚本（供 macOS launchd 调用）。
# 严格只经 cot-testnet 入口运行，绝不触碰主网或 output/live/。
# 顺序：先执行 --execute，无论成功与否都紧接着执行 --monitor（确保异常/partial 能及时巡检与告警）。
set -uo pipefail

COT_TESTNET="${COT_TESTNET_BIN:-$HOME/.config/crypto-options-trader/testnet/cot-testnet}"

if [[ ! -x "$COT_TESTNET" ]]; then
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] ERROR: cot-testnet 入口不存在或不可执行: $COT_TESTNET" >&2
  exit 127
fi

echo "============================================================"
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] [local $(date '+%Y-%m-%d %H:%M:%S %Z')] 开始 testnet 每日任务"

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] -> cot-testnet --execute"
"$COT_TESTNET" --execute
exec_rc=$?
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] <- cot-testnet --execute exit=$exec_rc"

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] -> cot-testnet --monitor"
"$COT_TESTNET" --monitor
mon_rc=$?
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] <- cot-testnet --monitor exit=$mon_rc"

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] 结束 testnet 每日任务 (execute=$exec_rc, monitor=$mon_rc)"

if [[ $exec_rc -ne 0 ]]; then
  exit "$exec_rc"
fi
exit "$mon_rc"
