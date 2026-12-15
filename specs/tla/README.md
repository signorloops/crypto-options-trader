# TLA+ 形式化分析：实盘执行与状态推进

基线：`fix/live-exec-safety` @ `1df3dce`（BTC 本位 Wheel 之后提交为 `83b8ad3`，执行路径未变）。分析日期 2026-12-08。修复已提交，见 §6。

## 0. 结论速览

用 TLC 对 4 个子协议做穷举模型检验，**现状代码在 3 个子协议上共出 7 类反例**；每类都给出了修复规则，并用同一模型的 `FIX = TRUE` 变体验证修复后性质成立。

| # | 严重度 | 问题 | 模型 / 性质 | 代码位置 |
|---|--------|------|-------------|----------|
| F1 | 高 | Phase A（买回短腿）失败或在规划期被跳过时，C（卖保护翼）/ D（开新短腿）照样执行 → 裸空或双倍短腿 | RebalanceOrdering / `AtRestRiskBounded` | `deribit/executor.py:319-339` |
| F2 | 高 | 规划期 mandatory hedge 不可执行时只移除 D，**不移除 C**：尾部滚动时旧保护被卖、新保护没买 → 短 Put 裸奔 | RebalanceOrdering / `HEDGE_ROLL` | `deribit/planner.py:346-357` |
| F3 | 中高 | 「先期权后 Perp」：Wheel 行权/接管当日先卖新短腿，再调 Perp；任一期权腿失败则 Perp 不执行。旧 Wheel 下是裸空 Call 或 Perp 与短 Put 叠加；BTC 本位 Wheel 下是无 USD 覆盖的 Put 或无币覆盖的 Call | RebalanceOrdering / `TAKEOVER_CC`、`CALLAWAY_PUT`、`BTC_CALLAWAY_PUT`、`BTC_PUTBACK_CALL` | `run_trade/executor.py:296-320` |
| F4 | 高 | **跨日陈旧策略**：partial 后次日、或 `--adopt-state` 之后，决策基于与交易所不符的旧 strategy | RunProtocol / `SoundBasis` | `run_trade/session.py:103-109,140-148`；`run_trade/executor.py:246-249` |
| F5 | 中 | 成交漏记：提交瞬时错误但订单已成交、撤单后 `_capture_partial_fill` 失败、撤单歧义后复查失败 → 成交不进 `confirmed_orders` | OrderLifecycle / `FillsAccounted` | `execution/orders.py:29-40,65-90,101-140` |
| F6 | 中 | 孤儿挂单：`reconcile_after_transient` 把「查挂单失败」当「无挂单」、撤单失败静默吞掉，腿判 SKIPPED 后订单仍挂着 | OrderLifecycle / `NoOrphanOnReturn` | `execution/orders.py:120-139` |
| F7 | 低 | macOS 上 `os.fsync` 不是落盘屏障（需 `F_FULLFSYNC`），掉电可让已返回的 `live_state.json` 丢失或回滚 | AtomicSave / `NeverLost` | `io_durability.py:44,54` |

**已验证成立的性质：**
- `FilledIsTrue`：`FILLED` 从不误报。Phase B 屏障信任 FILLED，这一点成立，§0.22 #5 的撤单/成交竞态修复是有效的。
- `atomic_replace` 协议本身正确：在真实 fsync 语义下（Linux，或 macOS 加 `F_FULLFSYNC`），掉电后不会丢失已确认的保存，也不会回滚。
- 7 类问题在各自的 `FIX` 变体下全部通过，`RebalanceOrdering` 的修复在全部良构起点/目标组合上穷举通过（旧 Wheel 471,860 个状态，BTC 本位 Wheel 36,543 个状态）。

> **BTC 本位 Wheel（工作区未提交改造，非本分析所改）。** 改造后 Call ITM 时以 K 卖币，即建空 Perp、持 USD；短 Put 以 USD 覆盖，短 Call 以余币（权益 − USD）覆盖；`LONG_PERP` 由 `HOLD_USD` 取代。`run_trade/executor.py` 与 planner 未改，仍然是期权先于 Perp。`RebalanceOrdering.tla` 增加了 `WHEEL = "btc"` 模式，风险度量直接取代码自己的覆盖规则（`uncovered_put_contracts` / `call_cover_capacity_btc`）。结果是 **F3 以镜像形式仍然存在**：
> - `BTC_CALLAWAY_PUT`：Call 行权当日先卖新 Put（D），空 Perp（USD）还没建立。即使全部成交，中间也有一个无 USD 覆盖的裸 Put 窗口；Perp 失败或被跳过时，裸 Put 留到下一轮。
> - `BTC_PUTBACK_CALL`：Put 行权当日先卖备兑 Call，此时币仍全是 USD（空 Perp 未平），形成裸空 Call 窗口；Perp 平仓失败时留到下一轮。
>
> 同一条修复规则在 btc 模式下穷举通过（36,543 个状态）。F1、F2、F4–F7 与 Wheel 方向无关。

## 1. 建模范围

| 模型 | 对应代码 | 抽象 |
|------|----------|------|
| `RebalanceOrdering.tla` | `deribit/planner.py`（切分、`_phase_for`、排序、对冲依赖门）、`deribit/executor.py::_execute_orders`、`run_trade/executor.py::_execute_live_target` | 6 个合约各 1 张：P1/P2 短 Put、C1 短 Call、H1/H2 尾部长 Put、PERP。下行裸敞口 = 短 Put + 多 Perp − 长 Put；上行裸敞口 = 短 Call − 多 Perp。每腿结果 ∈ {成交, 跳过, 已成交但判跳过, 硬失败}；规划期可任意丢腿（无报价 / `min_order_value`） |
| `OrderLifecycle.tla` | `execution/orders.py` 全部、`deribit/executor.py` 异常分流 | 单订单 vs 异步交易所：成交/部分成交/交易所撤单随时发生；提交、轮询、撤单、复查、查挂单每一步都可能网络失败或响应丢失 |
| `RunProtocol.tla` | `run_trade/executor.py::_resolve_strategy_target`、`run_trade/session.py`、`execution/live_state.py::positions_match`、`execution/strategy_state.py::reconcile_strategy_to_actual` | 账本 = {put, call, perp} 子集；期权次日 08:00 到期；Wheel 抽象为「到期结算（ITM 接管 / 行权）→ 开新腿」；执行可 confirmed / partial / 崩溃；操作员可随时 adopt |
| `AtomicSave.tla` | `io_durability.py` | 每个文件名维护「掉电后可能内容」集合；建模 tmp 写、fsync、copy2、rename、目录 fsync、后台回写、掉电 |

**安全性准则。** 保证金闸门（`run_trade/margin_gate.py`）只检查目标组合。因此执行过程中账户在任何时刻都不应比「起点」和「目标」两者都更危险，即 `Risk(pos) ≤ max(Risk(start), Risk(target))`。其中 `AtRest` 只看一轮结束后的状态（也就是账户停留到下一次运行的状态），`Transient` 还要求腿与腿之间也成立。

## 2. 反例详解

### F1：A 腿失败 / 被跳过后 C、D 仍执行

`_execute_orders` 的屏障只由 Phase B 拉下（`executor.py:336`），只拦 C/D（`:321`）。A 腿（reduce_only 买回短腿）的 SKIPPED/FAILED 不影响后续任何腿。

TLC 最短反例（`TP_RESELL`：日权止盈买回 P1，同轮卖新 P2）：

```
start  = {P1:-1, H1:+1}           target = {P2:-1, H1:+1}
P1 的 A 腿：无报价被规划期跳过（或 15s 限价超时被取消）
P2 的 D 腿：filled
终态   = {P1:-1, P2:-1, H1:+1}    下行裸敞口 1 > max(0, 0)
```

`TP_UNHEDGE`（止盈后释放尾部保护）同理：A 失败，C 卖掉 H1，P1 裸奔。

触发条件很平常：周/日期权盘口宽，买回限价 15 秒未成交被撤单就会走 `OrderNotConfirmed → SKIPPED`。

### F2：规划期对冲依赖门漏掉 Phase C

`_apply_hedge_dependency_gate` 发现 B 不可执行时只移除 `order.phase == "D"`（`planner.py:348`）。

```
HEDGE_ROLL：start = {P1:-1, H1:+1}  target = {P1:-1, H2:+1}
H2（新远期 Put）无报价 / 名义 < min_order_value → B 被规划期丢弃
H1 的 C 腿（卖旧保护）照常 filled
终态 = {P1:-1}   短 Put 无保护
```

`_order_skip_reason` 的提示文案自己写着「便宜的保护/尾部腿可能被跳过、导致无套保」，这条路径确实会走到。执行期的 B 失败会拦住 C，只有规划期这条路径漏了。

### F3：期权先于 Perp

`run_wheel_day` 在同一天先结算（Put ITM → `sync_phase` 进入 LONG_PERP）、再 `_open_new_short_legs` 卖备兑 Call，所以接管日的目标同时含有 `+perp` 和 `−call`。执行顺序是「期权全部 → `executed` 才跑 Perp」：

```
TAKEOVER_CC：start = {H1:+1}  target = {PERP:+1, C1:-1, H1:+1}
C1（D）成交，但被记为跳过（或任一其它期权腿失败）→ option_result.executed = False → Perp 不执行
终态 = {C1:-1, H1:+1}   裸空 Call
```

即使全部成功，卖出 C1 到买入 Perp 之间也有一个裸空 Call 窗口（`Transient` 反例）。`CALLAWAY_PUT` 是镜像：Call 被行权后先卖新 Put，Perp 平仓没执行，结果 Perp 多头和短 Put 叠加。

### F4：跨日陈旧策略（RunProtocol）

`_persist_live_state(commit_strategy=False)` 会沿用 `previous.strategy`（`session.py:103-109`）。partial 和 `--adopt-state`（`session.py:140-148`）都走这条路。下一次运行只校验 `live_state.actual_positions == 交易所`，**不校验 strategy 与交易所是否一致**，就直接 `_resolve_from_committed_strategy`（`executor.py:246-249`）。

反例 A（崩溃 + adopt，`PARTIALS = FALSE` 下独立复现）：

```
D1  冷启动卖 put → confirmed，strategy = {put}@D1
D2  put 到期 ITM，决策 = 接管 {perp, call}；买入 perp 后进程被杀（cron 超时 / Ctrl-C / 掉电）
    下次运行因仓位不一致被拒 → 操作员 --adopt-state
    adopt 记录 actual = {perp}，但 strategy 仍是 {put}@D1
D3  决策基于 {put}@D1：它不知道 D2 的 perp 和 lots，会重新做一次 D2 的结算
```

反例 B（partial 次日）：D2 partial（包括「订单全部成交但 reconcile/commit 抛异常」的第二个 except 分支），D2 当天没有重跑，D3 的 cron 拿 D1 末的 strategy 去决策。

后果：diff 会把策略不认识的仓位平掉（例如崩溃那一轮新买的尾部保护被卖掉），把策略以为还在的仓位重新开出来。`lots` / `basis_strike` / `entry_mark` 与真实仓位脱节，止盈阈值和备兑容量都会算错。`strategy_from_positions`（硬伤审查 #8）正是为「从真实仓位重建」写的，但 adopt 之后因为保留了旧 strategy，这条路径永远走不到。

同日重跑 partial 是安全的：strategy 仍是当日起点账本，重新 propose 同一天会得到同一目标（设计 C3）。模型把这种情况作为例外放行。

### F5：成交漏记

`OrderLifecycle` 中 `FillsAccounted` 的反例路径（`-continue` 枚举）：

1. **提交响应丢失，订单已成交**：限价是 `ask×(1+offset)` 的可成交价，提交即成交很常见。读超时后 `reconcile_after_transient` 只查挂单，已成交的订单不在挂单里，于是 SKIPPED，不记录任何成交。
2. **撤单成功，`_capture_partial_fill` 查询失败** → `partial_fill=None` → 按零成交 SKIPPED。
3. **撤单已生效但响应丢失，`_try_cancel` 复查也失败** → 抛 RuntimeError → HARDFAIL，部分成交未记录。

后果：仓位侧是安全的（轮末用交易所真实仓位核对，失败落 partial），但 `gross_option_cashflow_btc` 和权利金池（从 `all_fills` 重建）会少记，`entry_mark` 回落到纸面 mark。权利金池偏低会直接压缩尾部预算。

### F6：孤儿挂单

`reconcile_after_transient` 对查挂单失败返回 `[]`（`orders.py:126-127`），撤单失败 `pass`（`:138-139`），然后腿判 SKIPPED，后续腿继续执行，而这张订单可能还挂着并在稍后成交。`_try_cancel` 的「自动取消失败」虽然在 docstring 中已注明不可恢复，但对 reduce_only 腿它只判 FAILED，本轮其余腿照常执行。

`LATE_LANDING = TRUE`（提交请求在网关排队，客户端超时之后才进撮合）在修复后也无法靠客户端对账完全消除。Deribit 的 label 只是标签，不是幂等键。这是剩余风险，依赖轮末挂单清扫和 `--monitor` 告警兜底。

### F7：macOS fsync

在 `FULL_FSYNC = FALSE` 下，`save()` 返回后掉电，主文件和 `.bak`（`copy2` 从未 fsync）可能同时不可读，`load_with_bak` 返回 None。下游是 fail-closed 的（「账户有仓位但无本地状态」→ adopt），但 fills 账本会丢失。（深审 P3-5 之后 `LiveExecutionState.load` 不再走 `load_with_bak`：双双不可读抛 `StateReadError`，空仓账户也拒绝冷启动、不覆盖文件；fills 账本丢失的结论不变。）只有真正掉电才触发，内核 panic 不影响盘缓存，所以定为低。

## 3. 修复规则（均已在 `FIX = TRUE` 下验证）

**F1 + F2 + F3：统一的「降风险屏障」**（`RebalanceOrdering` 的 `FIX` 分支）
1. 执行顺序改为 `A → Perp 减仓 → B → Perp 加仓 → C → D`，Perp 从期权之后挪到中间。
2. A、Perp 减仓、B、Perp 加仓中任何一步没有足额成交，或在规划期被丢弃，屏障就拉下。拉下之后只允许继续执行 A（买回短腿）。Perp 减仓也必须等：备兑 Call 没买回时先卖 Perp，会留下裸空 Call（TLC 在第一版修复中找到了这个反例）。
3. 规划期的依赖门同样改为：A/B 不可执行时，从计划中移除 C、D 和 Perp 加仓。

**F4：** 直接执行 `SoundBasis` 的条件——committed strategy 的账本必须等于交易所仓位（已到期期权除外）：
- `_resolve_strategy_target`：不一致且不是同日 partial 重跑时，拒绝执行，提示人工核对后 `--adopt-state`（plan 模式只告警）。
- `adopt_live_state`：strategy 与采纳的仓位一致则保留（lots / basis / entry_mark 无法从仓位恢复），不一致则清空，下一次运行由 `strategy_from_positions` 从真实仓位重建。

最初的规则（adopt 一律清空、partial 次日一律拒绝）同样通过，但会丢掉一致的 strategy、拒绝无害的 partial；现规则在 `FIX = TRUE` 下穷举通过（78,768 / 20,736 个状态）。

**F4 的可用性缺口（深度审查 P1-1，2026-12-15 修复）。** 上面的规则保住了 `SoundBasis`，但「partial 改动了仓位 → 次日 strategy 必然与交易所不一致 → `--execute` 永久拒绝」；唯一出路 `--adopt-state` 又会清空 strategy，丢掉 lots / basis / entry_mark / 止盈策略。模型新增常量 `CONVERGE` 与不变式 `NoStaleRefusal`（空闲、partial、跨日、本地记录的仓位与交易所一致时不得拒绝）：`FIX = TRUE, CONVERGE = FALSE`（即 P1-1 修复前）下 `SoundBasis` 通过、`NoStaleRefusal` 失败，反例为「D1 冷启动卖 put → D2 partial（只买到 perp）→ D3 拒绝」。修复规则（`CONVERGE = TRUE`）：
- partial 时把本轮 proposed strategy（S1）存为 `pending_strategy`，committed（S0）不变。
- 次日（`status = partial` 且 `decision_date < 今天`）在 `_check_strategy_basis` 之前自动收敛（`execution/strategy_state.py::converge_partial_strategy`）：按 perp 选基准——交易所 perp ≈ S1 → 以 S1 为基准（partial 轮的结算已执行，不重做）；≈ S0 → 以 S0 为基准，并把 partial 轮之前到期的 S0 腿留给本次 `propose` 重做结算；都不像 → 以 S1（否则 S0）为基准并按交易所 perp 调整 lots（缩减 FIFO / 按 spot 补一笔 / 归零）。仍持有的腿按交易所账本取，元数据 S1 → S0 → 按快照重建；partial 结束时还持有、之后已到期的腿只在交易所 perp ≈ 记录 perp（结算尚未发生）时才保留给结算。收敛结果必须通过 `strategy_book_matches` 才会写回；无法表示的仓位照旧拒绝。
- `--adopt-state` 在 strategy 不一致时同样先尝试收敛（以 strategy 为 S0、本地记录仓位为 P_rec），只有收敛失败才退回旧行为（清空 strategy）。崩溃后 adopt 的反例 A 由上面「已到期腿的 perp 参照」规则堵住：D2 已执行的接管（perp 已变）不会在 D3 重做。
- 模型中收敛决策以 `CvBook` 为账本、持久化到 `st`；`FIX = TRUE, CONVERGE = TRUE` 下 `SoundBasis + NoStaleRefusal` 同时成立。

> 验证说明：修改模型的那台机器没有 Java，TLC 没有在本地跑，结果以 CI `tla` job 为准。本地用逐 action 对照的 Python 广度优先复刻做了穷举：复刻在去掉 `pend` 字段时精确复现上面的 78,768 / 20,736 个状态；新模型 `FIX = CONVERGE = TRUE` 下 `SoundBasis + NoStaleRefusal` 通过（112,360 个状态），`PARTIALS = FALSE` 通过（24,488），`FIX = TRUE, CONVERGE = FALSE` 下 `SoundBasis` 通过（83,160）、`NoStaleRefusal` 失败，`current` 照旧失败。

**`NoStaleRefusal` 的前提（复审 B2，2026-12-15 标注）。** 模型把自动收敛当作总能成功：只要空闲、partial、跨日、本地记录的仓位与交易所一致，就不得拒绝。**实现比模型弱**——收敛是一个可能失败的操作，失败时照旧拒绝（fail-closed），模型里没有这个分支。因此读这条不变式时必须带上前提：

- **前提**：自动收敛成功（`converge_partial_strategy` 能由交易所仓位与两份账本重建出一个账本，且重建结果通过 `strategy_book_matches`）。
- **前提不成立（收敛失败）时仍会拒绝**（这是有意的，不是回归）：
  - 状态类（`StateConsistencyError`，进降风险通道）：多头 perp（BTC 本位策略只持空 perp）；同向两条多头期权；两份账本都不认识、也不在当日快照里的实时合约；收敛结果与交易所仍不一致。
  - 行情类（`MarketDataUnavailable`，不进通道）：收敛所需的行情取不到（实盘 cache / 当日快照 / spot 不可用）。
- **不属于收敛失败**（复审 B-3 更正，2026-12-15）：重做结算的腿缺其到期日的交割价。此时收敛本身成功（execute 下收敛结果已先落盘），失败发生在其后的 propose 阶段（`run_trade/executor.py::_propose_single_day` → `_missing_settlement_prices`，execute 下拒绝以 spot 近似结算真实仓位），按 B1 属 propose 阶段异常，**不进**降风险通道。它同样让本轮被拒，但模型的 `Refuse` 只刻画状态核对拒绝、不刻画 propose 失败——这类数据缺失在任何一天都可能发生，与 partial 无关，不是 `NoStaleRefusal` 的反例。
- 拒绝时的行为：`_resolve_strategy_target` 抛 `StateConsistencyError`（状态 / 收敛类）→ `run_strategy` 按交易所实际仓位跑降风险通道（`run_trade/emergency.py`，只买回短腿、reduce-only、须超紧急线）；行情不可用（`MarketDataUnavailable`）与 propose 阶段异常（含上面的缺交割价）不进该通道（复审 B1）。都拒绝按策略决策、退出码 1：状态类直到人工 `--adopt-state`；行情 / propose 类在数据恢复后下一轮自动重试（已落盘的收敛结果可重复收敛）。

模型未改（`NoStaleRefusal` 与 `run_tlc.sh` 的断言保持原样）；若后续要在模型里补「收敛失败」分支，须同步 `run_tlc.sh` 的期望并以 CI `tla` job 实跑为准。

布尔账本模型无法表达「perp 数量」，所以「双重结算」只能在模型里以「到期腿是否保留」近似；数量层面由 `tests/test_partial_convergence.py::RedoSettlementEndToEndTest` 用真实 `propose_live_day` 覆盖（漏掉的接管次日补做、已执行的接管不重做）。

**F5 + F6：** 引入显式的 `UNKNOWN` 结果，它与 ABORTED 同样中止本轮并拉下屏障：
- `reconcile_after_transient`：查挂单失败或撤单失败时返回 UNKNOWN，不再当作「无挂单」；撤单后按 label 查本腿成交（`get_user_trades_by_instrument` 过滤 label，或 `get_order_history_by_instrument`）并记入 `confirmed_orders`。
- `_capture_partial_fill` 失败、`_try_cancel` 复查失败时都返回 UNKNOWN。

**F7：** `atomic_replace` 在 darwin 上对文件和目录改用 `fcntl.fcntl(fd, fcntl.F_FULLFSYNC)`，失败时回退到 `os.fsync`；`.bak` 也做一次 fsync。

## 4. 运行

```bash
# 需要 Java 11+ 与 tla2tools.jar（https://github.com/tlaplus/tlaplus/releases）
JAVA=/path/to/java TLA2TOOLS=/path/to/tla2tools.jar specs/tla/run_tlc.sh      # 汇总
JAVA=... TLA2TOOLS=... specs/tla/run_tlc.sh -v                                  # 附反例轨迹
```

期望输出：`current` 对应 F1–F6 的行为 FAIL（含 `BTC_*` 场景与 `ANY, btc wheel`）；`current / FilledIsTrue` 与全部 `fixed` / `AtomicSave` 行为 PASS；`fixed / late landing` FAIL（剩余风险）；`AtomicSave macOS` FAIL；`F4 only / SoundBasis` PASS、`F4 only / NoStaleRefusal` FAIL（P1-1 修复前的行为）。脚本逐项断言结果与期望一致（不符或出现 `ERROR` 时退出码 1），已接入 CI（`.github/workflows/ci.yml` `tla` job，固定 `v1.7.4` 并校验 SHA-256）。整套在 M 系列 Mac 上约 30 秒。

## 5. 抽象的边界

- **有界穷举，不是证明。** 数量粒度为 1 张（`OrderLifecycle` 中 Q=2 以表示部分成交），`RunProtocol` 跑 4 天。所发现的反例在这些规模下已经出现，更大规模只会多出同类路径。
- **模型与代码的对应关系是人工建立的**（每个 action 的注释标了函数名）。代码改动后需要同步更新模型。
- **未建模的部分：**
  - Wheel 定仓、保证金数值和 IV 逻辑：纯函数，已有 hypothesis 属性测试覆盖。
  - `--plan` 与 `--execute` 并发写 cache：两者都走 `atomic_replace`，且同一日数据相同。
  - flock 互斥：`--execute` / `--adopt-state` 全程持锁，进程死亡时由内核释放；人工检查成立。
  - 同一轮内多条腿之间的 label 冲突：`OrderLifecycle` 只建模单个订单。期权 label 只由（合约, 方向, 数量, 目标）决定，同量反转（-1 → +1）时 A 买回与 B 买入同名；成交清扫因此剔除本轮已记录的订单（代码审查发现，测试 `test_sweep_ignores_fill_already_recorded_for_same_label`）。

## 6. 修复落地

每项一个提交，按依赖顺序：F2 `e4e18ce` → F1 `4c27bd0` → F3 `19213b1` → F4 `b1e60dc` → F6 `dbf1c14` → F5 `11fda01` → F7 `6e3ec0a`（F1 的规划期门控建在 F2 之上，F5 的成交清扫建在 F6 的 `OrderStateUnknown` 之上）。每个提交单独跑全套测试均通过。

| # | 代码 | 回归测试 |
|---|------|----------|
| F1 | `deribit/executor.py::_execute_orders`：屏障由 A、B 共同拉下（失败 / 未确认 / 部分成交 `PARTIAL_BUYBACK`），拉下后只继续 A/B；`deribit/planner.py`：买回腿不受 `min_order_value` 约束 | `test_executor_order_pipeline.py::RiskReducingBarrierTest`、`test_execution_dependencies.py::PlanningGateTest` |
| F2 | `deribit/planner.py::_apply_hedge_dependency_gate`：A/B 任一不可执行 → 移除 C 与 D，并登记 `unexecutable_instruments`（执行期据此阻止 Perp） | `PlanningGateTest::test_hedge_roll_without_new_tail_keeps_old_tail` 等 |
| F3 | `execute_rebalance(phase_hooks=...)`：hook 在第一笔 ≥ 该阶段的期权腿之前运行；`run_trade/executor.py` 把 Perp 计划切成减仓（hook `B`）与加仓（hook `C`），顺序 A → Perp 减 → B → Perp 加 → C → D | `RiskReducingBarrierTest::test_hooks_run_between_phases` 等、`test_live_execution.py::test_live_execution_routes_perp_increase_before_new_shorts` |
| F4 | `run_trade/session.py::strategy_book_matches`；`run_trade/executor.py::_check_strategy_basis`；`adopt_live_state` | `test_live_state_reconciliation.py::StaleStrategyBasisTest` |
| F5 | `execution/orders.py`：`_capture_partial_fill` 失败抛 `OrderStateUnknown`；`fills_by_label` 按 label + 时间窗清扫成交，提交超时后已成交的腿记 FILLED | `test_executor_order_pipeline.py::OrderStateUnknownTest` |
| F6 | `reconcile_after_transient`：查挂单失败 / 撤单失败（复查不能证明订单已终态）抛 `OrderStateUnknown`；执行器对其一律 ABORTED（含 reduce_only 腿）；`deribit/perp.py` 同样上抛 | 同上 |
| F7 | `io_durability.durable_fsync`：darwin 用 `fcntl(F_FULLFSYNC)`，失败回退 `os.fsync`；`.bak` 也落盘 | `tests/test_io_durability.py` |
| P1-1 | `execution/strategy_state.py::converge_partial_strategy`；`run_trade/convergence.py`；`run_trade/executor.py::_converge_partial_basis`；`run_trade/session.py`（`pending_strategy` / `audit_log`、`adopt_live_state` 收敛）；`run_trade/emergency.py`（拒绝时的紧急减仓通道） | `tests/test_partial_convergence.py`、`test_live_state_reconciliation.py::StaleStrategyBasisTest` |

新增测试在原代码上均失败（准入行为的测试除外，如同日 partial 重跑、到期腿不算不一致）。全套 492 个测试通过，ruff 无告警。

行为变化与剩余项：
- 测试替身需要提供 `private/get_order_history_by_instrument`（`conftest.FakeDeribitRest` 已加空槽位），撤单后需要能查到 `get_order_state`；旧替身靠「查询失败当零成交」的漏洞通过。
- Perp 两步反转（先平后开）现在拆成两个子计划：减仓在 hook `B`，开新仓在 hook `C`。加仓子计划带 `reversal_open` 标记，开新仓失败时 `_recover_reversal` 仍做同轮补偿；补偿后仍按失败处理，屏障阻止 C/D、落 partial。两种 Wheel 的 Perp 都不跨零，这条路径实际很少走到。
- Perp 腿失败时也按 label 清扫成交（`PerpExecutor._landed_fills`）：撤单前的部分成交、撤单竞态中的成交、提交响应丢失但已成交的订单都随 `PerpExecutionError.confirmed_orders` 落进 partial 的 fills；清扫到足额成交则这一步按成功继续。
- `fills_by_label` 依赖 Deribit 订单历史返回已成交 / 部分成交订单的 `label` 与 `creation_timestamp`。2026-12-08 已在 testnet 上确认（默认参数、count=20）：全部成交、部分成交后撤单的订单都会返回，字段齐全，清扫量与交易所成交量一致；零成交撤单默认不返回，不影响清扫；结果按新到旧排序，提交后 0.2 秒内可见。
- `LATE_LANDING`（网关排队后才进撮合）仍是剩余风险，见 F6。


### P3-2 / P3-3 订单前置检查与异常响应

- `RebalanceOrdering` 在 FIX 模式枚举期权或永续残单。发现残单直接进入 `refused`，`NoSubmitWithPending` 检查仓位和提交日志均未变化。
- `OrderLifecycle` 增加响应缺少订单号或结构异常的路径。`MalformedStops` 检查清理挂单、按 label 核对成交后仍以 `UNKNOWN` 中止，包括查到足额成交的情形。提交超时且清扫足额的既有路径仍可继续。
- `scripts/sim_exchange/scenarios.py` 对应覆盖无永续计划时的残单、A 腿缺订单号、B 腿部分成交且响应异常、永续缺订单号。延迟落单的反例仍保留。
