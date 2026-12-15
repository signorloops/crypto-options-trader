#!/usr/bin/env bash
# Testnet 每日定时连跑脚本（供 macOS launchd 调用）。
# 严格只经 cot-testnet 入口运行，绝不触碰主网或 output/live/。
# 顺序：先执行 --execute，无论成功与否都紧接着执行 --monitor（确保异常/partial 能及时巡检与告警）。
#
# --execute 退出码非 0 时同日自动重跑（审查 P1-1 修法 1）：partial 的同日重跑是已验证的
# 收敛路径（C3，specs/tla/RunProtocol.tla）；其它失败（前置检查、闸门拒绝、状态核对拒绝）
# 重跑同样 fail-closed、不会多下单。次日仍未收敛时由 --execute 自身的自动收敛接手。
#   COT_EXECUTE_RETRIES      重跑次数（默认 2，0 = 不重跑）
#   COT_EXECUTE_RETRY_DELAY  每次重跑前等待秒数（默认 300：给撤单 / 盘口恢复留时间）
set -uo pipefail

COT_TESTNET="${COT_TESTNET_BIN:-$HOME/.config/crypto-options-trader/testnet/cot-testnet}"
RETRIES="${COT_EXECUTE_RETRIES:-2}"
RETRY_DELAY="${COT_EXECUTE_RETRY_DELAY:-300}"

if [[ ! -x "$COT_TESTNET" ]]; then
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] ERROR: cot-testnet 入口不存在或不可执行: $COT_TESTNET" >&2
  exit 127
fi
if ! [[ "$RETRIES" =~ ^[0-9]+$ && "$RETRY_DELAY" =~ ^[0-9]+$ ]]; then
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] ERROR: COT_EXECUTE_RETRIES / COT_EXECUTE_RETRY_DELAY 须为非负整数" >&2
  exit 2
fi

echo "============================================================"
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] [local $(date '+%Y-%m-%d %H:%M:%S %Z')] 开始 testnet 每日任务"

attempt=0
while :; do
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] -> cot-testnet --execute (attempt $((attempt + 1)))"
  "$COT_TESTNET" --execute
  exec_rc=$?
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] <- cot-testnet --execute exit=$exec_rc"
  if [[ $exec_rc -eq 0 || $attempt -ge $RETRIES ]]; then
    break
  fi
  attempt=$((attempt + 1))
  echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] --execute 失败，${RETRY_DELAY}s 后同日重跑（第 ${attempt}/${RETRIES} 次）"
  sleep "$RETRY_DELAY"
done

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] -> cot-testnet --monitor"
"$COT_TESTNET" --monitor
mon_rc=$?
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] <- cot-testnet --monitor exit=$mon_rc"

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] 结束 testnet 每日任务 (execute=$exec_rc, attempts=$((attempt + 1)), monitor=$mon_rc)"

if [[ $exec_rc -ne 0 ]]; then
  exit "$exec_rc"
fi
exit "$mon_rc"
