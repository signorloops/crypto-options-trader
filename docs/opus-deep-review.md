# crypto-options-trader 深度代码审查

> 审查日期：2026-12-15（第三十一轮，交接文档 §0.28）<br>
> 审查对象：本地 `master` @ `b83fd40`<br>
> 性质：**只审查，不改代码**。全程没有连接主网，没有读取或修改凭据和 `account.yaml`，没有下单。复现脚本只调用纯函数和假 REST 桩；运行时把输出目录重定向到 `/tmp`，仓库 `output/` 没有被写入。<br>
> 基线：`.venv/bin/python -m pytest`（输出目录重定向到临时目录）556 passed。

---

## 0. 范围、方法与严重度

审查重点和对应模块：

| 重点 | 模块 |
|------|------|
| 实盘执行路径的 fail-closed 逻辑 | `run_trade/cli.py` → `run_trade/executor.py` → `deribit/executor.py`、`deribit/planner.py`、`deribit/perp.py`、`execution/orders.py`、`deribit/rest.py` |
| 订单生命周期与部分成交 | `execution/orders.py`、`deribit/executor.py`、`deribit/perp.py` |
| 风控闸门（压力损失、保证金） | `run_trade/margin_gate.py`、`deribit/portfolio_margin.py`、`models/margin.py`、`run_trade/monitor.py` |
| 状态持久化与崩溃恢复 | `execution/live_state.py`、`run_trade/session.py`、`execution/strategy_state.py`、`io_durability.py`、`execution/lock.py` |
| testnet / mainnet 隔离 | `config/paths.py`、`config/loader.py`、`step1_data.py`（实盘 cache）、`scripts/sim_exchange/`、`scripts/run_testnet_daily.sh` |

方法：逐文件精读，把每个候选问题追到具体触发路径；能在本地复现的用脚本复现（附录 A）。交接文档里已列为已知或已修的项（A1–A13、B/C/D/E/F 系列、R18、TLA F1–F7 等）不重复列出。

严重度定义：

| 级别 | 定义 |
|------|------|
| P0 严重 | 正常运行条件下可直接造成大额真金损失或不可恢复状态 |
| P1 高 | 现实条件下可触发，使自动风控失效，或必须人工介入才能恢复 |
| P2 中 | 特定条件下风控判断或账本出错，或形成运维盲区 |
| P3 低 | 边缘条件、纵深防御、可观测性 |

**本轮没有发现 P0。** 共 18 条：P1 1 条，P2 7 条，P3 10 条。

---

## 1. 问题总览

| # | 级别 | 主题 | 主要位置 | 证据 |
|---|------|------|----------|------|
| P1-1 | 高 | partial 之后次日起整体拒绝执行（含紧急减仓），没有自动收敛路径（**已修复**，分支 `fix-partial-convergence`，见 §2 P1-1 修复状态） | `run_trade/executor.py:227-262` | 复现 A.3 |
| P2-1 | 中 | 净减仓豁免把「减空 perp」一律当降风险，超限目标被放行 | `run_trade/margin_gate.py:76-96,157` | 复现 A.1 |
| P2-2 | 中 | 交易所 MM 不可用时连纯减仓也被拦；闸门不通过时整单拒绝 | `run_trade/margin_gate.py:127-133` | 复现 A.1 |
| P2-3 | 中 | 闸门对新增风险只按紧急线兜底，不按 new_risk 校验 | `run_trade/margin_gate.py:141` | 代码 |
| P2-4 | 中 | `--monitor` 自身失败时退出码为 1、不发 webhook | `run_trade/monitor.py:255-298` | 复现 A.4 |
| P2-5 | 中 | 实盘权利金池每次 commit 只由成交重建，丢弃到期结算现金流 | `execution/strategy_state.py:317,348` | 复现 A.2 |
| P2-6 | 中 | 下单到落盘之间崩溃，本轮成交永久漏记 | `run_trade/executor.py:372-538` | 代码 |
| P2-7 | 中 | 状态、cache、锁都没有环境指纹，隔离完全依赖仓库外的包装脚本 | `config/paths.py:13-14`、`execution/live_state.py:19-34` | 代码 |
| P3-1 | 低 | monitor 压力损失有 strategy 时不看实际仓位；取不到指数价时静默跳过 | `run_trade/monitor.py:79-96` | 代码 |
| P3-2 | 低 | 执行前只检查期权挂单 | `deribit/executor.py:492-500` | 代码 |
| P3-3 | 低 | 腿级恢复只覆盖 RuntimeError；响应缺 order_id 时不做 label 清扫 | `deribit/executor.py:367-375` | 代码 |
| P3-4 | 低 | 限价没有相对 mark 的保护带 | `deribit/planner.py:116-131` | 代码 |
| P3-5 | 低 | 状态文件「存在但不可读」被当成「无状态」 | `execution/live_state.py:36-77` | 代码 |
| P3-6 | 低 | entry_mark 均价混入同合约已平仓的旧批次 | `execution/strategy_state.py:228-266` | 复现 A.5 |
| P3-7 | 低 | `CRYPTO_OPTIONS_CONFIG_DIR` 整体替换 default.yaml，各环境参数是副本 | `config/paths.py:13,30` | 代码 |
| P3-8 | 低 | `--plan` 不持锁，却写实盘 cache 与因子文件 | `run_trade/cli.py:240-241` | 代码 |
| P3-9 | 低 | sim_exchange 的 `--dir` 只拒绝仓库内几个路径 | `scripts/sim_exchange/__main__.py:57-66` | 代码 |
| P3-10 | 低 | 账户内非策略合约对对账与闸门不可见 | `run_trade/session.py:26-31` | 代码 |

---

## 2. 详细问题

### P1-1 partial 之后次日起整体拒绝执行（含紧急减仓），没有自动收敛路径

- **位置**
  - `run_trade/executor.py:227-262`：`_check_strategy_basis` 只豁免同日 partial 重跑（第 244 行 `same_day_redo`）。
  - `run_trade/executor.py:301-306`：有 committed strategy 时先过这道检查，再调用 `propose_live_day`。
  - `run_trade/session.py:172-197`：`--adopt-state` 发现 strategy 与仓位不一致时清空 strategy。
  - `scripts/run_testnet_daily.sh:17-20`：每天只跑一次 `--execute`，失败不重试。
- **触发条件**：某天执行停在 partial，而且本轮已经改变了仓位（任一 A/B/Perp 腿成交，或 D 腿部分成交），当天没有人重跑。最常见的是滚仓日：A 腿买回旧短腿成交，D 腿卖新短腿 15 秒内没成交（或只成交一部分）→ `OrderNotConfirmed` → SKIPPED → `executed=False` → partial。这是正常行情下就会出现的情况。
- **影响**
  - 次日 `--execute` 时，`positions_match(live_state.actual_positions, actual)` 能通过（partial 已记录实际仓位），但 committed strategy 仍是前一天的起点账本，`strategy_book_matches` 不一致 → `RuntimeError` → 退出码 1。之后每天都拒绝，直到有人运行 `--adopt-state`。
  - 拒绝发生在 `propose_live_day` 之前，所以策略内唯一的自动去风险机制也一起停摆：strict 下 `_apply_margin_controls` 的 force-reduce、`_force_reduce_perp`、`_buy_back_uncovered_puts` 都不会运行。账户停在 partial 时的仓位上，`--monitor` 只告警。
  - `--adopt-state` 会清空 strategy：lots、entry_mark、exit_policy / take_profit_pct、翼的跟踪全部丢失，下次冷启动按当前 mark 和当前 spot 重建。
  - `docs/mainnet-launch-checklist.md` §1.5 把「≥ 1 次 partial 次日自动收敛」列为通过标准，但代码里没有这条路径，该项按现状无法达成。
- **建议修法**（投入从小到大）
  1. 调度层：`--execute` 退出码非 0 且状态为 partial 时，同日隔几分钟自动重跑 1–2 次。同日重跑是已经验证过的收敛路径（TLA `RunProtocol` 覆盖）。
  2. 次日遇到 partial 不一致时不直接拒绝，改走「自动 adopt-lite」：用 `strategy_from_positions` 按实际仓位重建，同时保留能确定的字段（权利金池本来就从 fills 重建；perp 没变时保留 lots；仍持有的短腿保留原 entry_mark / exit policy），并写审计日志。要同步更新 `specs/tla/RunProtocol.tla` 里 SoundBasis 的论证。
  3. 至少提供降风险专用通道：拒绝按 strategy 决策时，仍按实际仓位（`stress_legs_from_positions`）计算压力损失；超过 `emergency_reduce_limit` 时只允许生成「买回短腿」的 reduce-only 目标。
- **修复状态（2026-12-15，分支 `fix-partial-convergence`，未合入 master）**：三条建议都已实现。
  1. `scripts/run_testnet_daily.sh`：`--execute` 非零退出时同日重试（`COT_EXECUTE_RETRIES` 默认 2 次，间隔 `COT_EXECUTE_RETRY_DELAY` 默认 300 秒）。
  2. partial 时把本轮 proposed strategy 存为 `pending_strategy`；次日在 `_check_strategy_basis` 之前自动收敛（`execution/strategy_state.py::converge_partial_strategy`、`run_trade/convergence.py`），保留仍持有腿的 entry_mark / exit policy / take_profit 与 lots，结果写回 committed strategy 并记 `audit_log`。`--adopt-state` 在 strategy 不一致时也先尝试收敛，失败才清空。
  3. `run_trade/emergency.py`：任何原因拒绝决策时，按实际仓位算压力损失，超过 `emergency_reduce_limit` 只买回空头期权（reduce-only，Phase A），不动 perp、不改 strategy。
  - A.3 原场景回归：`tests/test_partial_convergence.py::ReviewA3RegressionTest`。TLA `RunProtocol` 增加 `CONVERGE` 与 `NoStaleRefusal`（见 `specs/tla/README.md` F4 一节），sim_exchange 增加「partial 次日自动收敛（P1-1）」场景。
  4. 修正上线清单 §1.5 的表述。
- **证据**：附录 A.3。同日重跑放行；次日同一状态报「committed strategy 与交易所仓位不一致」并拒绝。

### P2-1 净减仓豁免把「减空 perp」一律当降风险，超限目标被放行

> **修复状态（2026-12-15）**：已修，见交接文档 §0.29、ADR `live-execution-path.md` D-5 修订。超限放行改为「目标压力 ≤ 当前、目标 MM ≤ 当前」，逐腿规则降为必要条件并更名 `_structurally_reduces`。

- **位置**：`run_trade/margin_gate.py:76-96`（`_only_reduces_risk`：第 92 行只把多头期权的减少排除在外，Perp 不论方向，减仓都算降风险）；第 157-159 行超限后据此放行。
- **触发条件**：目标组合的压力损失或交易所 MM 超限，而目标相对当前「只减不加」，其中包括减少空 perp、短 Put 保留。这条规则写于 2026-10（交接文档 §0.21），早于 BTC 本位 Wheel 改造（§0.23）。改造之后，空 perp 就是短 Put 的 USD 覆盖。
- **影响**：按模块 docstring 的说法，这道闸门是策略层之外的兜底，用来防「模型 / 状态漂移」。本地复现：当前持仓为 {短 Put −1，空 perp 8500 张作覆盖}，目标为 {短 Put −1，perp 0}，压力损失从 44.0% 权益升到 80.0%，超过 75% 紧急线，但 `_only_reduces_risk` 仍返回 True，闸门放行。也就是说，策略层一旦出错（或 `_buy_back_uncovered_puts` 只买回了一部分），兜底恰好在最该拦的情形下放行，有覆盖的 Put 会变成裸 Put；BTC 本位下裸 Put 的亏损 (K−S)/S 没有上界。
- **建议修法**：用风险度量本身判断是否降风险，不要逐腿看符号。当前和目标都计算压力损失与交易所 MM（当前侧压力可用 `stress_legs_from_positions(current)`，交易所侧用 `simulate_portfolio(current)`）。超限时只在「目标压力 ≤ 当前压力、目标 MM ≤ 当前 MM、且没有新合约」时放行。与 P2-3 在同一处修改。在 `tests/test_margin_gate_divergence.py` 补一条「减空 perp、保留短 Put」的用例。
- **证据**：附录 A.1 的 [1]。

### P2-2 交易所 MM 不可用时连纯减仓也被拦；闸门不通过时整单拒绝

> **修复状态（2026-12-15）**：第 1、3 点已修（MM 取不到时纯降风险目标放行并告警；`simulate_portfolio` 瞬时错误有限重试）。第 2 点（降风险子目标回退）未做，见交接文档 §0.29 遗留。

- **位置**
  - `run_trade/margin_gate.py:127-133`：`exchange_mm_btc is None`，或组合非空但 MM ≤ 0 时直接 `_fail_closed`，在第 157 行的净减仓判断之前就返回。
  - `run_trade/executor.py:599-611`：闸门返回 False，整轮退出，一笔单也不下。
- **触发条件**：`private/simulate_portfolio` 超时、被限流、返回结构变化，或目标里有交易所不认识的合约。行情剧烈时交易所接口退化的概率更高。另一种情形：目标里同时有减仓腿和新开腿（例如滚仓与 force-reduce 同时发生），而交易所 MM 超过 `exchange_mm_limit`。
- **影响**：交接文档 §13 要求「对平仓/降风险操作提供独立通道，避免 fail-closed 变成『无法减仓』」，现在有两处违背：
  1. 接口不可用时，force-reduce 生成的纯买回目标也被拒（复现 [2]）；
  2. 闸门不通过时，没有「只执行降风险部分」的回退，减仓腿和开仓腿一起被拒。

  两者都会在最需要去风险的时候停住。
- **建议修法**
  1. 对按 P2-1 新规则判定为纯降风险的目标，交易所 MM 取不到时放行，只记告警。
  2. 闸门拒绝整体目标时，构造一个只保留确实降低压力的腿（A 腿买回短腿，以及降低压力的 perp 调整）的子目标，再过一次闸门后执行，状态记 partial。
  3. `simulate_portfolio` 失败时做有限次重试。
- **证据**：附录 A.1 的 [2]。

### P2-3 闸门对新增风险只按紧急线兜底，不按 new_risk 校验

> **修复状态（2026-12-15）**：已修，目标压力高于当前压力时上限取 new_risk，否则取 max(new_risk, emergency)，见交接文档 §0.29。

- **位置**：`run_trade/margin_gate.py:141`（`stress_limit = mc.effective_mm_cap_for(regime)`）；`models/margin.py:118-125`（取 max(new_risk, emergency)，默认即 0.75）。
- **触发条件**：策略层定仓出错或状态漂移（例如 strategy 里腿的 quote / IV 过期，lots 与 perp 不一致），目标压力比当前高，并落在 new_risk（calm 0.35 / volatile 0.20）和 0.75 之间。
- **影响**：正常情况下 `size_short_leg` 保证「超过 new_risk 之后只允许不增加压力的腿」，兜底与策略口径一致时不会触发。但在兜底这一层，一个比当前压力更高、介于 20% 和 75% 之间的目标可以直接通过；volatile 下兜底比策略宽 3.75 倍（0.75 / 0.20）。
- **建议修法**：闸门同时计算当前压力。目标压力高于当前压力（风险增加）时，上限取 `max_mm_pct_for(regime)`（即 new_risk）；否则取 emergency。规则与 `size_short_leg` 逐字对齐，并记入 ADR `docs/design/live-execution-path.md` D-5。

### P2-4 `--monitor` 自身失败时退出码为 1、不发 webhook

- **位置**
  - `run_trade/monitor.py:255-298`：读取账户、仓位、指数价、挂单的过程没有任何 try。
  - `run_trade/cli.py:224-225, 242-244`：异常被 `main` 统一吞成退出码 1。
  - `run_trade/monitor.py:292-295`：webhook 只在 `report.alerts` 非空时发送。
- **触发条件**：API key 被吊销或权限被改、Deribit 维护或接口报错、网络中断、时钟漂移导致签名被拒、状态文件读取异常等。
- **影响**：模块约定「有告警时退出码 2」，README 和上线清单的 cron 示例也按 2 报警。上面这些情况都是巡检看不到账户，恰恰最需要人介入，结果却是退出码 1 且不发 webhook。上线清单 §5 要求调度器另按非零退出码走第二条告警通道，但代码本身没有兜底，每个部署都得自己配对。
- **建议修法**：`run_monitor` 把取数阶段包进 try，失败时构造 `MonitorReport(alerts=["巡检无法取得账户状态: …"])`，照常发 webhook 并返回 2；`main` 中 `--monitor` 分支的其它未预期异常也转为 2 并尝试发送。在 `tests/test_live_ops_guards.py` 补用例。
- **证据**：附录 A.4。无凭据时 private 接口在本地就抛 AuthError，结果退出码 1，webhook 调用 0 次。

### P2-5 实盘权利金池每次 commit 只由期权成交重建，丢弃到期结算现金流

- **位置**：`execution/strategy_state.py:317`（`st.premium = PremiumPool()`）和 `:348`（`apply_fills_to_premium(st.premium, effective_fills, …)`）。对照研究路径：`strategy/wheel_lifecycle.py:83`（短腿 ITM 结算 `force_debit`）、`strategy/tail_engine/lifecycle.py:71`（翼 ITM 结算 `credit`）。
- **触发条件**：任一短腿 ITM 到期（下跌时 Put 被行权、上涨时 Call 被行权），或保护翼 ITM 到期。
- **影响**
  - 研究和回测里，权利金池会被结算亏损借记，可能降到 0 或负数；在 `max_negative_premium_btc: 0` 下，非强制的尾部保护就停买了。实盘则在每次 commit 时整池重建，只保留期权成交：结算借记只在决策当天生效，第二天就被抹掉。翼的结算收益同样从不入池。
  - 尾部预算 = 池余额 × `premium_pct_to_tail`，所以实盘和回测的尾部预算口径系统性分叉：被行权之后，实盘比回测更敢买翼；翼赔付之后，实盘比回测预算更少。回测结果和 `docs/param-sensitivity-analysis.md` 的结论都不能直接代表实盘行为。
  - C5 交叉校验的两边都来自 fills，发现不了这个差异。
  - 交接文档 §0.10 的遗留项写了「funding/delivery 事件进 live ledger」没做，但没写出它对尾部预算的这个后果。
- **建议修法**：二选一，并写 ADR。
  1. 在实盘状态里加一份结算事件账本：committed strategy 推进时，把 OPTION_SETTLEMENT / TAIL_SETTLEMENT 的现金流按 `settlement_event_id` 去重写入；重建池子时同时回放 fills 和结算事件。
  2. 明确实盘池只计权利金、不计盈亏，并把回测改成同一口径，然后重跑敏感性分析。
- **证据**：附录 A.2 的 [A]。propose 之后池余额为 −0.018 BTC（含当天 ITM 结算借记），commit 之后变成 +0.012 BTC，ledger 只剩成交条目。

### P2-6 下单到落盘之间崩溃，本轮成交永久漏记

- **位置**：`run_trade/executor.py:372-538`（整轮结束时才落盘一次，partial 或 confirmed）；`run_trade/session.py:155-199`（`adopt_live_state` 以 `fills=None` 落盘，不补录成交）。
- **触发条件**：`--execute` 已经有成交，在 `_persist_live_state` 之前进程被 SIGKILL、掉电、OOM，或在 macOS launchd 下机器休眠后进程被杀。
- **影响**：次日仓位不一致 → 拒绝执行 → 人工 `--adopt-state`。adopt 只记录仓位，不从交易所补录这一轮的成交，于是：
  - 这批期权权利金永远不进 fills，`gross_option_cashflow_btc` 和重建的权利金池同时少记，尾部预算偏低；
  - entry_mark 随 strategy 一起被清空；
  - 崩溃时如果还有挂单，adopt 会直接拒绝，需要人工撤单。
- **建议修法**
  1. 预写日志：每笔下单前后，向输出目录下的 `live/orders.jsonl` 追加 `{run_id, label, instrument, action, amount, order_id, state}`，并 `durable_fsync`。
  2. `--adopt-state`，以及启动时发现上一轮没有正常结束的情况，按预写日志里的 label / order_id 和 `private/get_user_trades_by_currency`（`start_timestamp` 取上次落盘时间）补录 fills，再做仓位对账。
  3. TLA `RunProtocol` 增加「成交之后、落盘之前崩溃」这一动作。

### P2-7 状态、cache、锁都没有环境指纹，testnet / mainnet 隔离完全依赖仓库外的包装脚本

- **位置**
  - `config/paths.py:13-14, 21, 25-26`：`OUTPUT_DIR` 默认是仓库 `output/`；`execution_state.json`、`execution.lock`、实盘 cache 都只按目录区分。
  - `execution/live_state.py:19-34`：没有 host、testnet 或账户字段。
  - `step1_data.py:282-321`：`_append_history_if_compatible` 只比较币种、`exchange` 和 `underlying`，而 `deribit/option_chain.py:135` 对 testnet 和 mainnet 都写 `"Deribit"`。
  - `config/default.yaml`：默认 `testnet: false`。
- **触发条件**：任一种运维失误。例如不经包装脚本直接运行 `python run_trade.py`；在同一个配置目录里把 `account.yaml` 从 testnet 换成 mainnet；新的 mainnet 包装脚本忘了设 `CRYPTO_OPTIONS_OUTPUT_DIR`；两个包装脚本指向同一个输出目录。
- **影响**
  - 两边都空仓时，`positions_match` 和 `strategy_book_matches` 都会通过。mainnet 会沿用 testnet 的 committed strategy、权利金池（testnet 100 BTC 账户累计的权利金）、USD lots 和 fills 账本，之后两边的成交永久混在同一个账本里，尾部预算按 testnet 的池子计算。
  - 实盘 cache 会合并另一个环境的历史快照和指数价，影响 IV rank、趋势和 regime。
  - 锁按目录区分，两个目录指向同一账户时互不排斥。
  - testnet 的包装脚本 `cot-testnet` 和将来的 mainnet 包装脚本都不在仓库里，不受版本控制和测试覆盖。
- **建议修法**
  1. `LiveExecutionState` 增加 `env = {host, testnet, currency, account_fingerprint}`，账户指纹取 `private/get_account_summary` 返回的账户 id / username 的哈希，不存 key。加载时与当前配置比对，不一致一律 fail-closed（`--execute`、`--adopt-state`、`--monitor` 都拒绝）。
  2. 实盘 cache 写入同样的 env 元数据，`_append_history_if_compatible` 比对 host 和 testnet。
  3. `deribit.testnet: false` 时要求显式设置 `CRYPTO_OPTIONS_OUTPUT_DIR`，且不得落在仓库 `output/` 下；或者在输出目录放一个 `ENVIRONMENT` 标记文件并校验。
  4. 把包装脚本模板放进仓库 `scripts/`，脚本只读环境变量，不含凭据。

### P3-1 monitor 压力损失有 strategy 时不看实际仓位；取不到指数价时静默跳过

> **修复状态（fix-p3-cleanup）** 巡检用当前指数价分别估算交易所持仓和未交割的策略账本，取较大值。即使已有 strategy 也会拉取实际持仓 ticker。指数价缺失、非正、非有限或查询失败时告警。

- **位置**：`run_trade/monitor.py:81-96`（有 strategy 时用 committed 的短腿、翼和 `st.perp_contracts`，不看 `actual`）；`run_trade/monitor.py:79-80, 270-271`（`index_price` 为 0 时直接返回，不告警）。
- **触发条件**：状态为 partial，或交易所仓位与 strategy 不一致（partial 中卖出的新短腿、人工改动、强平）；或指数接口返回空。
- **影响**：压力数字基于旧账本，可能低估；取不到指数价时压力检查整体消失，没有任何告警。仓位不一致和 partial 本身会另行告警，所以列为低。
- **建议修法**：压力损失同时按实际仓位计算（`stress_legs_from_positions` + `_fetch_position_quotes`），取两者较大值；`spot <= 0` 时追加告警「无法取得指数价，压力损失未评估」。

### P3-2 执行前只检查期权挂单，永续挂单要到 Perp 钩子才发现

> **修复状态（fix-p3-cleanup）** 期权执行器在首腿和所有 Perp 钩子前统一检查期权与指定永续挂单，发现挂单或无法确认时停止。普通执行落 partial，Perp 钩子内的二次检查保留。见 TLA+ `NoSubmitWithPending`。

- **位置**：`deribit/executor.py:492-500`（`get_open_orders` 只查 `kind=option`）；`deribit/perp.py:147-153`（永续挂单检查在 `execute_plan` 内部）。
- **触发条件**：上一轮留下了永续挂单（LATE_LANDING 或撤单失败），而本轮有 Perp 调仓。
- **影响**：A 腿已经下完，到钩子 B 才因永续挂单失败、拉下屏障、落 partial。如果本轮没有 Perp 计划，残留的永续挂单根本不会被检查，之后可能成交，使仓位漂移。结果仍是 fail-closed，所以列为低。
- **建议修法**：`_execute_live_target` 下第一笔单前统一检查期权和永续挂单，任一非空就不下单，落 partial。

### P3-3 腿级恢复只覆盖 RuntimeError；下单响应缺 order_id 时不做 label 清扫

> **修复状态（fix-p3-cleanup）** 缺少订单号及异常响应按 label 清理挂单、补记可查成交，即使全额成交也中止本轮。正常瞬时错误仍沿用原有对账逻辑。见 TLA+ `MalformedStops` 和模拟交易所故障场景。

- **位置**：`deribit/executor.py:367-375`（`except (TransientError, OrderNotConfirmed, RuntimeError)`）；`execution/orders.py:227-230`（缺 `order_id` 时抛普通 `RuntimeError`）；`deribit/executor.py:336-337`（普通 RuntimeError：reduce_only 腿记 FAILED 并继续）。
- **触发条件**：交易所或代理返回的结构异常（`result` 里缺 `order`、字段类型不对），引发 `KeyError` / `TypeError` / `AttributeError`；或者拿到一个不含 order_id 的成功响应。
- **影响**：订单可能已经落地，但这条腿既不撤单也不按 label 清扫，成交不进 fills。非 RuntimeError 还会直接跳出整个 `_execute_orders`，后面的减仓腿都不执行。轮末仓位核对和挂单检查最终会暴露问题，所以列为低。
- **建议修法**：`_run_single_leg` 对其它 `Exception` 一律按 `OrderStateUnknown` 处理（先 `reconcile_after_transient` 和 `fills_by_label`，再 ABORTED）；缺 order_id 也走这条路径。

### P3-4 限价没有相对 mark 的保护带

> **修复状态（fix-p3-cleanup，B-5 补齐 C 腿）** 期权限价按最终 tick 检查，保护带宽度取 3 个 tick 与 mark × 现有入场价差上限的较大值。B / C 用 tail，A / D 用 wheel。越界或无有效 mark 时跳过 B / C / D，B 缺失触发原屏障。A 只告警并保留买回。未调整配置值。

- **位置**：`deribit/planner.py:116-131`、`deribit/pricing.py:54-82`。买价 = 最优卖价 × 1.02，卖价 = 最优买价 × 0.98，与 mark 无关。
- **触发条件**：盘口薄或行情跳变时，最优卖价远高于 mark（B 腿保护翼、A 腿买回）。
- **影响**：成交价可能远超策略按 mark/ask 估算的尾部成本（`estimate_tail_cost`），超出的部分直接从权利金池扣除。无人值守时没有人审阅限价，Deribit 自身的价格带只拦截极端价格。
- **建议修法**：下单前校验 `limit_price` 偏离 mark 的程度。B/D 腿超过 `max(x%·mark, n 个 tick)` 时跳过，并按屏障规则处理；A 腿买回为了确保降风险可以放宽，但要记告警。

### P3-5 状态文件「存在但不可读」被当成「无状态」

> **修复状态（fix-p3-cleanup）** 仅主文件和备份都不存在时允许冷启动。不可读或仅余备份时，执行与采纳都拒绝，巡检只读备份并告警。保留两份文件，人工核对仓位、补齐成交后恢复主文件，无自动清空开关。
>
> **与复审 B-2 合并后（handoff §0.33）** `StateReadError` 只管文件本身不可用：不可读、JSON 损坏、不是状态文件、仅剩 `.bak`。确是状态文件但字段形状或取值非法时，`load()` 改抛 `StateContentError`，不回退 `.bak`。执行侧把它归为 `StateConsistencyError`，进降风险通道。status、account、adopt 和常规落盘同样拒绝，巡检告警。原 `_valid_payload` 的各项检查都保留在 `content_problems` 中，status 枚举也在其中。

- **位置**：`execution/live_state.py:36-51, 69-77`（`OSError` / `ValueError` → None）；`io_durability.py:68-72, 88-100`；`run_trade/executor.py:272-275, 308-314`。
- **触发条件**：主文件和 `.bak` 都不可读（磁盘错误、权限被改、手工编辑出错），或只有主文件损坏、`.bak` 是更早的检查点。
- **影响**：账户有仓位时会拒绝执行，这是安全的。但账户空仓时会直接冷启动，并在 commit 时覆盖原文件；`atomic_replace` 还会把损坏的主文件拷成新的 `.bak`。结果 fills 历史和权利金池静默清零。`.bak` 回退时只打一条 warning，`--monitor` 不会告警。
- **建议修法**：区分「文件不存在」和「存在但不可读」。后者在 `--execute` 下 fail-closed，必须显式传参（例如 `--reset-state`）才能继续。从 `.bak` 回退时把状态置为需要人工确认，并让 `--monitor` 告警。

### P3-6 entry_mark 均价混入同合约已平仓的旧批次

> **修复状态（fix-p3-cleanup）** 按成交账本追加顺序逐合约 FIFO 核销，只按未平批次计算均价。附录 A.5 的结果改为 0.01。

- **位置**：`execution/strategy_state.py:228-266`（`_fill_vwap_by_instrument` 把该合约历史上所有 sell 成交放在一起算均价）。止盈用 entry_mark 计算：`strategy/wheel_lifecycle.py:285-290` 经 `strategy/wheel_ops.py:67-70` 的 `_short_profit_pct`。
- **触发条件**：同一合约卖出 → 止盈买回 → 之后再次卖出（同一到期周内又选中同一个行权价）。
- **影响**：复现中依次 sell 1@0.02、buy 1@0.005、sell 1@0.01，得到 entry_mark = 0.015，而当前持仓的真实开仓价是 0.01，止盈阈值随之偏离。只影响止盈时机，不影响风控上限。
- **建议修法**：按时间顺序对 fills 做 FIFO，只对当前未平的部分计算开仓均价。
- **证据**：附录 A.5。

### P3-7 `CRYPTO_OPTIONS_CONFIG_DIR` 整体替换 default.yaml，各环境的风控参数是副本

> **修复状态（fix-p3-cleanup）** 默认值来自仓库或安装包，依次合并环境目录的 `overrides.yaml`、`account.yaml` 和凭据、通知环境变量。旧环境默认文件只提示迁移。执行记录脱敏配置，常规 confirmed / partial 状态保存 SHA256，下次执行变更时告警。

- **位置**：`config/paths.py:13, 30`（`DEFAULT_CONFIG_PATH = CONFIG_DIR / "default.yaml"`）；`config/loader.py:22-37`；`models/margin.py:176`（缺 `leg_notional_pct` 时回落为绝对 1 张）。
- **触发条件**：按 README 的说法，testnet 和 mainnet 的配置目录各放一份 default.yaml 拷贝，之后仓库里的 default.yaml 更新了。
- **影响**：各环境的风控参数与仓库默认值静默漂移；缺失的键按 `DEFAULTS` 或旧语义补齐，例如缺 `leg_notional_pct` 时每腿只卖 1 张，不再按权益缩放。testnet 演练用的参数和 mainnet 上线用的参数可能不是同一套。
- **建议修法**：改成分层加载：仓库 default.yaml → 环境目录的 `overrides.yaml` → account.yaml。`--execute` 启动时打印生效配置，并把配置哈希写进实盘状态；与上次不同时告警。

### P3-8 `--plan` 不持锁，却写实盘 cache 与因子文件

> **修复状态（fix-p3-cleanup）** 计划在内存中使用本轮行情和因子，可读取既有历史，不写共享行情、收盘价 CSV 或因子明细。

- **位置**：`run_trade/cli.py:240-241`（`--plan` 不进入 `live_execution_lock`）；`run_trade/executor.py:561`（`run_step1` 写 `LIVE_CACHE_PATH`）；`io_durability.py:63`（`.tmp` 文件名固定）；`step2_factor.py:23, 38`（因子明细写到 `OUTPUT_DIR/factor`）。
- **触发条件**：人工跑 `--plan` 时，cron 正好在跑 `--execute`。
- **影响**：两个进程写同一个 `option_chain.pkl.tmp`，可能装上一个混合或截断的 cache（读取失败时会回退到 `.bak`，也就是上一份快照）；因子文件互相覆盖。
- **建议修法**：`--plan` 也尝试取锁，拿不到就只读运行、不写 cache；或者给 `atomic_replace` 的 tmp 文件名加上 pid / uuid。

### P3-9 sim_exchange 的 `--dir` 只拒绝仓库内几个路径

> **修复状态（fix-p3-cleanup）** 模拟目录限定为仓库 `output/sim_exchange*` 或有 `.sim_marker` 的专用目录。拒绝来源无法确认的状态文件和备份。真实演练须由 `account.yaml` 显式声明测试网。模拟模式不读取账户文件。

- **位置**：`scripts/sim_exchange/__main__.py:57-66`（黑名单），`:81-87`、`:111-123`（`testnet-*` 子命令从 `CRYPTO_OPTIONS_CONFIG_DIR` 读凭据，并强制改成 `testnet: true`）。
- **触发条件**：`--dir` 或 `SIM_EXCHANGE_DIR` 指向仓库外的 mainnet 输出目录（例如 `~/cot-mainnet/output`），或 `CRYPTO_OPTIONS_CONFIG_DIR` 误指向 mainnet 配置目录。
- **影响**：testnet 演练或模拟会把 `execution_state.json` 写进 mainnet 目录，覆盖实盘状态。配置目录指错时，mainnet 的 key id 会被发到 testnet 主机（签名会失败，但 key id 已经外泄）。
- **建议修法**：改成白名单，只允许 `output/sim_exchange*` 或带 `.sim_marker` 的目录；目标目录里已有非 sim 产生的 `live/execution_state.json` 时拒绝；`testnet-*` 子命令要求 account.yaml 本身就写着 `testnet: true`，不靠代码强改。

### P3-10 账户内非策略合约对对账与闸门不可见

> **修复状态（fix-p3-cleanup）** 执行和采纳前查询全币种持仓，只允许配置币种的期权和指定永续。按 [Deribit 接口定义](https://docs.deribit.com/api-reference/account-management/private-get_positions)，传 `currency=any` 并省略 `kind`，该过滤项不接受 `any`。同一策略合约的人工调仓仍由持仓对账检查。

- **位置**：`run_trade/session.py:26-31`、`deribit/executor.py:110-128`（只读 BTC 期权和配置里的一个永续）；`deribit/portfolio_margin.py:47-56`（`add_positions: False`，只模拟目标组合）。
- **触发条件**：子账户里还有 BTC 交割期货、其它永续或手工持仓。上线清单 §2 要求专用子账户，但代码不检查。
- **影响**：`positions_match`、压力损失和交易所 MM 投影都看不到这些仓位，闸门按「只有策略仓位」估算保证金。
- **建议修法**：`--execute` 之前用 `private/get_positions`（`kind=any`）检查，发现策略外的合约就拒绝并提示。

---

## 3. 已核实成立的防线（无需改动）

- **下单顺序与降风险屏障**：执行顺序为 A → Perp 减仓 → B → Perp 加仓 → C → D。A、B 或任一钩子没有足额确认，就阻止 C、D（`deribit/executor.py:377-440`）；规划期不可执行的 A/B 腿同样阻止 C/D（`deribit/planner.py:326-372`）。
- **订单生命周期**：超时撤单；撤单竞态时复查订单状态；终态带部分成交时携带 `partial_fill`；查询失败抛 `OrderStateUnknown` 并中止本轮；提交时遇到瞬时错误，按 label 撤单并清扫成交，同时剔除本轮已记录的订单（`execution/orders.py`、`deribit/executor.py:270-365`）。
- **REST**：传输层只对 429 和连接错误重试，读超时不会重发下单；HTTP 400 按 JSON-RPC 错误码分类；响应缺 `result` 时按瞬时错误处理（`deribit/rest.py`）。
- **状态**：原子替换采用 tmp + F_FULLFSYNC + `.bak` + 目录 fsync；fills 按 order_id 去重；执行中任何异常都落 partial；committed strategy 与仓位不一致时拒绝据此决策（F4）。
- **执行前置检查**：主网须交互键入 MAINNET 或传 `--yes-mainnet`；`--execute` 无条件钉死 `dry_run=false`；时钟漂移、运行时刻过早、交割价缺失都 fail-closed；有 `flock` 进程锁。
- **巡检**：与执行重叠时把过渡态降为提示，持锁超过 30 分钟告警；webhook 日志脱敏，并带 TESTNET / MAINNET 标签。

## 4. 已知设计取舍（不计入问题清单）

- `--monitor` 只告警、不减仓；盘中超过紧急线，要等次日 09:00 UTC 的执行才会减仓（ADR D-8）。
- LATE_LANDING（提交在网关排队，客户端超时之后才进撮合）在客户端无法消除（§0.24）。
- 尾部预算只来自权利金池，`max_negative_premium_btc: 0`（§0.22 遗留，需要用户决策）。
- 所有收益结论都来自合成数据（§0.26）。

## 5. 建议修复顺序

1. **P1-1**：调度层的同日自动重跑可以先上，代码侧的 adopt-lite 与降风险通道随后跟进。
2. **P2-1 + P2-3**：在同一处改为按风险度量对比，然后修 **P2-2**。
3. **P2-4**：给 monitor 加兜底告警，改动小。
4. **P2-7**：环境指纹，上 mainnet 之前必须完成。
5. **P2-6**：预写日志加成交补录。
6. **P2-5**：先做口径决策、写 ADR，再改代码和回测。
7. P3 各项按上线清单的进度穿插处理。

按交接文档的维护约定：P1-1、P2-6 涉及跨日状态推进，P3-2、P3-3 涉及订单生命周期。修复这几项时，要同步更新 `specs/tla/` 中对应的模型，并在 `scripts/sim_exchange/scenarios.py::FAULT_SCENARIOS` 补故障场景。

---

## 附录 A 复现脚本

在仓库根目录运行。输出目录重定向到临时目录；配置目录指向只含 `config/default.yaml` 拷贝的临时目录，不读取任何凭据：

```bash
export CRYPTO_OPTIONS_OUTPUT_DIR=$(mktemp -d)
export CRYPTO_OPTIONS_CONFIG_DIR=$(mktemp -d) && cp config/default.yaml "$CRYPTO_OPTIONS_CONFIG_DIR/"
unset DERIBIT_API_KEY DERIBIT_API_SECRET
.venv/bin/python <脚本>.py
```

### A.1 闸门：净减仓豁免与交易所 MM 不可用（P2-1、P2-2）

> 本段针对修复前的代码（`83f3cba` 及更早）。修复后 `_only_reduces_risk` 已更名为 `_structurally_reduces`，且不再单独决定放行；同一场景的回归用例见 `tests/test_margin_gate_divergence.py` 的 `RiskMeasureReductionGateTest`、`ExchangeMMUnavailableGateTest`。

```python
import sys; sys.path.insert(0, ".")
from datetime import UTC, datetime
import pandas as pd
from models.instruments import PERP_COL
from models.margin import MarginConfig, ShortLegRef, estimate_portfolio_mm
from models.perp import get_perp_spec
from models.symbols import OptionQuote
from run_trade.margin_gate import _only_reduces_risk, _projected_margin_allowed

NOW, SPOT, PUT = datetime(2026, 12, 15, 9, tzinfo=UTC), 90_000.0, "BTC-25DEC26-85000-P"
q = OptionQuote(PUT, "BTC", "20261225", 85_000.0, "P", mark_price=0.01, mark_iv=0.6,
                delta=-0.2, index_price=SPOT, timestamp=NOW)
spec, mc = get_perp_spec("BTC-PERPETUAL"), MarginConfig()
cover = -85_000.0 / spec.contract_size_usd            # 空 perp = 1 张 Put 的 USD 覆盖
current, target = {PUT: -1.0, PERP_COL: cover}, {PUT: -1.0}
s_cur = estimate_portfolio_mm([ShortLegRef(q, 1.0)], spot=SPOT, perp_contracts=cover, spec=spec, mc=mc)
s_tgt = estimate_portfolio_mm([ShortLegRef(q, 1.0)], spot=SPOT, perp_contracts=0.0, spec=spec, mc=mc)

class Rest:
    def __init__(self, mm): self.mm = mm
    def private_get(self, method, params):
        if self.mm is None: raise RuntimeError("simulate_portfolio unavailable")
        return {"maintenance_margin": self.mm}
class Reb:
    def __init__(self, mm): self.rest, self.currency = Rest(mm), "BTC"
class Perp: spec = spec

equity = s_tgt / 0.80                                 # 目标压力 = 80% 权益（> 75% 紧急线）
cfg = {"margin": {}, "account": {"equity_btc": equity}}
kw = dict(execute=True, perp=Perp(), summary={"equity": equity}, current=current,
          regime="normal", strategy=None, spot=SPOT, now=pd.Timestamp(NOW))
print("[1]", _only_reduces_risk(current, target), f"{s_cur/equity:.1%} -> {s_tgt/equity:.1%}",
      _projected_margin_allowed(cfg, rebalancer=Reb(0.01), target=target, **kw))
reduce_target = {PUT: -0.5, PERP_COL: cover}          # 纯买回一半短 Put
print("[2]", _projected_margin_allowed(cfg, rebalancer=Reb(None), target=reduce_target, **kw))
```

输出：

```text
[1] True 44.0% -> 80.0% True      # 净减仓判定为真，压力 44% → 80%，闸门放行
[2] False                         # simulate_portfolio 不可用，纯减仓被拒
```

### A.2 / A.3 权利金池丢弃结算借记（P2-5）、partial 次日拒绝（P1-1）

```python
import sys; sys.path.insert(0, ".")
from datetime import UTC, datetime
from execution.live_state import LiveExecutionState
from execution.strategy_state import reconcile_strategy_to_actual, strategy_to_dict
from models.symbols import OptionQuote
from run_trade.executor import _check_strategy_basis
from strategy.wheel import ShortLeg, WheelState

NOW = datetime(2026, 12, 14, 9, tzinfo=UTC)
A, B = "BTC-18DEC26-100000-C", "BTC-25DEC26-105000-C"
qa = OptionQuote(A, "BTC", "20261218", 100_000.0, "C", mark_price=0.01, delta=0.2, timestamp=NOW)
qb = OptionQuote(B, "BTC", "20261225", 105_000.0, "C", mark_price=0.01, delta=0.2, timestamp=NOW)

st = WheelState(); st.shorts = [ShortLeg(qb, 0.012, "weekly", "C", 1.0)]
st.premium.credit(0.012, "卖 weekly C", "2026-12-14")
st.premium.force_debit(0.030, "到期结算（ITM）", "2026-12-14")      # propose 当天的结算借记
fills = [{"instrument": B, "action": "sell", "order_id": "1", "filled_amount": 1.0,
          "average_price": 0.012, "fee": 0.0}]
st2, _ = reconcile_strategy_to_actual(st, {}, {B: -1.0}, fills, decision_date="2026-12-14", all_fills=fills)
print("[A]", st.premium.balance_btc, "->", st2.premium.balance_btc)

prev = WheelState(); prev.shorts = [ShortLeg(qa, 0.01, "weekly", "C", 1.0)]
ls = LiveExecutionState(decision_date="2026-12-14", status="partial",
                        actual_positions={B: -0.6}, strategy=strategy_to_dict(prev, {}))
cfg = {"execution": {"rebalance_threshold": 0.1}}
_check_strategy_basis(cfg, live_state=ls, actual={B: -0.6}, decision_date="2026-12-14", execute=True)
print("[B] 同日重跑：放行")
_check_strategy_basis(cfg, live_state=ls, actual={B: -0.6}, decision_date="2026-12-15", execute=True)
```

输出：

```text
[A] -0.018 -> 0.012               # 结算借记 0.030 被丢弃
[B] 同日重跑：放行
RuntimeError: committed strategy（?）与交易所仓位不一致: BTC-18DEC26-100000-C: state=-1, exchange=+0; ...
```

### A.4 `--monitor` 失败时的退出码（P2-4）

```python
import sys; sys.path.insert(0, ".")
import run_trade.alerts as alerts
calls = []
alerts.requests.post = lambda *a, **k: calls.append(1)   # 记录 webhook 调用，不发网络请求
import run_trade.cli as cli
sys.argv = ["run_trade.py", "--monitor"]
print(cli.main(), len(calls))     # 另设 COT_ALERT_WEBHOOK_URL=https://example.invalid/hook
```

输出：`1 0`（AuthError「Deribit 私有接口需要 api_key / api_secret」→ 退出码 1，webhook 0 次调用）。

### A.5 entry_mark 均价（P3-6）

```python
from execution.strategy_state import _fill_vwap_by_instrument
S = "BTC-18DEC26-100000-C"
print(_fill_vwap_by_instrument([
    {"instrument": S, "action": "sell", "filled_amount": 1, "average_price": 0.02},
    {"instrument": S, "action": "buy",  "filled_amount": 1, "average_price": 0.005},
    {"instrument": S, "action": "sell", "filled_amount": 1, "average_price": 0.01},
])[S])                                # 0.015；当前持仓的真实开仓价是 0.01
```
