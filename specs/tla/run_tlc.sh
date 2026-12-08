#!/usr/bin/env bash
# 跑全部 TLA+ 模型并汇总结论。
#
#   JAVA=/path/to/java TLA2TOOLS=/path/to/tla2tools.jar specs/tla/run_tlc.sh [-v]
#
# 期望结果：现状配置（*.cfg）出反例 = FAIL；*_fixed.cfg / AtomicSave.cfg = PASS。
# -v 打印每个 FAIL 的完整反例轨迹。
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
JAVA="${JAVA:-java}"
TLA2TOOLS="${TLA2TOOLS:-$HERE/tla2tools.jar}"
VERBOSE="${1:-}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/tlc.XXXXXX")"
# 不用 trap EXIT：macOS 自带 bash 3.2 会在 $(...) 子 shell 里触发它，提前删掉 $WORK

if [[ ! -f "$TLA2TOOLS" ]]; then
  echo "找不到 tla2tools.jar：设置 TLA2TOOLS=... （https://github.com/tlaplus/tlaplus/releases）" >&2
  exit 2
fi

run() {  # run <module> <cfg-path> <label>
  local module="$1" cfg="$2" label="$3" out
  # 规格必须以相对路径给出：TLC 2.19 收到绝对路径规格时，会在规格目录下解析 -config
  out="$(cd "$HERE" && "$JAVA" -XX:+UseParallelGC -cp "$TLA2TOOLS" tlc2.TLC -workers auto -deadlock \
        -metadir "$WORK/meta-$RANDOM" -config "$cfg" "$module.tla" 2>&1)"
  local states
  states="$(grep -Eo '[0-9,]+ distinct states found' <<<"$out" | head -1 | cut -d' ' -f1)"
  if grep -q "Model checking completed. No error has been found" <<<"$out"; then
    printf '  PASS  %-46s (%s distinct states)\n' "$label" "${states:-?}"
  elif grep -Eq "(Invariant|Action property|Temporal properties?) .*(violated)" <<<"$out"; then
    local which
    which="$(grep -Eo '(Invariant|Action property) [A-Za-z]+ (is )?violated|Temporal properties were violated' <<<"$out" | head -1)"
    printf '  FAIL  %-46s %s\n' "$label" "$which"
    [[ "$VERBOSE" == "-v" ]] && sed -n '/The behavior up to this point is/,/states generated/p' <<<"$out" | sed 's/^/        /'
  else
    printf '  ERROR %-46s\n' "$label"
    sed 's/^/        /' <<<"$out" | tail -25
  fi
}

# 单不变式 / 单场景配置（定位每一类反例）
cfg() {  # cfg <name> <body>  -> 结果路径写入全局 CFG
  CFG="$WORK/$1.cfg"
  printf '%s\n' "$2" >"$CFG"
}

echo "== RebalanceOrdering：单轮下单顺序与对冲屏障 =="
run RebalanceOrdering "$HERE/RebalanceOrdering.cfg"       "current  / ANY"
run RebalanceOrdering "$HERE/RebalanceOrdering_fixed.cfg" "fixed    / ANY (+transient)"
for sw in TP_RESELL:legacy TP_UNHEDGE:legacy TAKEOVER_CC:legacy CALLAWAY_PUT:legacy HEDGE_ROLL:legacy \
          BTC_CALLAWAY_PUT:btc BTC_PUTBACK_CALL:btc; do
  s="${sw%%:*}"; w="${sw##*:}"
  for fix in FALSE TRUE; do
    cfg "ro_${s}_${fix}" "CONSTANTS FIX = $fix SCENARIO = \"$s\" PLAN_SKIPS = TRUE WHEEL = \"$w\"
SPECIFICATION Spec
INVARIANTS AtRestRiskBounded
CHECK_DEADLOCK FALSE"; c="$CFG"
    run RebalanceOrdering "$c" "$([[ $fix == TRUE ]] && echo "fixed   " || echo current)  / $s (at rest)"
  done
done
cfg ro_transient "CONSTANTS FIX = FALSE SCENARIO = \"TAKEOVER_CC\" PLAN_SKIPS = FALSE WHEEL = \"legacy\"
SPECIFICATION Spec
INVARIANTS TransientRiskBounded
CHECK_DEADLOCK FALSE"; c="$CFG"
run RebalanceOrdering "$c" "current  / TAKEOVER_CC (transient)"

for fix in FALSE TRUE; do
  cfg "ro_btc_any_${fix}" "CONSTANTS FIX = $fix SCENARIO = \"ANY\" PLAN_SKIPS = TRUE WHEEL = \"btc\"
SPECIFICATION Spec
INVARIANTS TypeOK AtRestRiskBounded TransientRiskBounded HappyPathReachesTarget
CHECK_DEADLOCK FALSE"; c="$CFG"
  run RebalanceOrdering "$c" "$([[ $fix == TRUE ]] && echo "fixed   " || echo current)  / ANY, btc wheel (+transient)"
done

echo "== OrderLifecycle：单腿订单与交易所异步交互 =="
for inv in NoOrphanOnReturn FillsAccounted FilledIsTrue; do
  for fix in FALSE TRUE; do
    cfg "ol_${inv}_${fix}" "CONSTANTS FIX = $fix LATE_LANDING = FALSE Q = 2
SPECIFICATION Spec
INVARIANTS TypeOK $inv
CHECK_DEADLOCK FALSE"; c="$CFG"
    run OrderLifecycle "$c" "$([[ $fix == TRUE ]] && echo "fixed   " || echo current)  / $inv"
  done
done
cfg ol_late "CONSTANTS FIX = TRUE LATE_LANDING = TRUE Q = 2
SPECIFICATION Spec
INVARIANTS NoOrphanOnReturn
CHECK_DEADLOCK FALSE"; c="$CFG"
run OrderLifecycle "$c" "fixed    / NoOrphanOnReturn + late landing"

echo "== RunProtocol：跨轮 / 跨日状态推进 =="
run RunProtocol "$HERE/RunProtocol.cfg"       "current  / SoundBasis"
run RunProtocol "$HERE/RunProtocol_fixed.cfg" "fixed    / SoundBasis"
for fix in FALSE TRUE; do
  cfg "rp_adopt_${fix}" "CONSTANTS FIX = $fix PARTIALS = FALSE MaxDay = 4
SPECIFICATION Spec
INVARIANTS SoundBasis
CHECK_DEADLOCK FALSE"; c="$CFG"
  run RunProtocol "$c" "$([[ $fix == TRUE ]] && echo "fixed   " || echo current)  / SoundBasis, crash+adopt only"
done

echo "== AtomicSave：live_state.json 原子落盘 =="
run AtomicSave "$HERE/AtomicSave.cfg"       "full fsync      / NeverLost+NoRollback"
run AtomicSave "$HERE/AtomicSave_macos.cfg" "macOS os.fsync  / NeverLost+NoRollback"

rm -rf "$WORK"
