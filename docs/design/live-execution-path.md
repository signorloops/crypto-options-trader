# ADR：run_trade.py 实盘执行路径 —— fail-closed、期权先于 Perp、成交确认与状态持久化

## Status

accepted

## Context

`run_trade.py` 是整个系统唯一触碰真金白银的入口：`--execute` 把策略目标持仓
（`strategy/tail_engine/` 提案 + committed strategy 推进）变成 Deribit 上的真实订单。
路径上每个环节都要回答同一个问题：**当外部世界（交易所、本地磁盘、时钟）给不出
确定性答案时，代码应该继续还是停？**

这个问题在 2026-07–08 的多轮对抗式审计中被反复逼问（A/B/C/D 系列 + P0/P1 批），
催生了以下四条核心决策。本 ADR 把对抗推理沉淀下来，防止后人「优化」掉这些防线。

关键链路（`run_strategy` → `_execute_live_target`）：

```
live_execution_lock                       # 进程互斥（flock 非阻塞）
_prepare_live_context(execute=True)       # 时钟/规格/权益/持仓查询，任一失败即停
confirm_mainnet                           # 主网：键入 MAINNET 或 --yes-mainnet（D-8）
decision_time_check                       # 早于决策时刻（08:00 交割之后）即停（D-6）
_resolve_strategy_target                  # 本地状态 vs 交易所仓位对账，不一致即停；
                                          # 无 committed strategy → 由实际仓位重建（D-7）
_projected_margin_allowed                 # 压力损失预算 + 交易所 MM 双闸门（D-5）
rebalancer.execute_rebalance(...)         # 先期权（Phase A→B→C→D 屏障）
perp.execute_plan(...)                    # 后 Perp
positions_match(target, confirmed)        # 最终核对；失败落 partial 状态
LiveExecutionState.save()                 # fsync + .bak 原子落盘
```

## Decision

### D-1：`--execute` fail-closed —— 任一前置查询失败立即终止，不做部分执行

`_prepare_live_context(execute=True)` 里，时钟校验（`assert_clock_synced`）、
永续规格（`fetch_spec_from_api`）、账户摘要、实际持仓的**任何一个** `RuntimeError`
都会上抛，`run_strategy` 捕获后 `return 1`，不生成任何订单。

对抗推理：这是一条「无信息即不可行动」的路径。设想三个攻击者：

1. **时钟漂移攻击**：签名因时间戳偏差被 Deribit 拒绝 → 订单 100% 失败，
   但失败发生在半路上：第一腿已提交、后续腿全部被拒 → 账户停在「保护腿未开、
   短腿已开」的最坏中间态。提前 `assert_clock_synced` 把这类失败移到第一笔
   订单之前（审计 P1-8：server time 不可解析也 fail-closed）。
2. **陈旧 equity 攻击**：读不到账户摘要时用配置里的 `equity_btc` 兜底继续 →
   sizing 以错误权益定仓，保证金门控的分母全错；仓位已开，之后才发现超限。
   `equity <= 0` 直接 raise（`无法读取真实账户状态`）。
3. **规格漂移攻击**：本地以为 `contract_size_usd=10`，交易所改成了别的值 →
   所有张数换算错一个乘数。`fetch_spec_from_api` 失败在 execute 下必须 raise。

注意 `--plan` 路径刻意保留 fallback（`allow_fallback=not execute`）：dry-run
计划可以用模拟净值生成无持仓基准计划，因为不下单，错误不会被放大成仓位。

`wait_for_order_fill` 的轮询失败策略同构：`get_order_state` 瞬时失败重试若干次，
持续失败则**主动取消**（我们持有 order_id）以满足「成交或取消」契约，再以
`OrderNotConfirmed` 上抛——宁可少开一腿，不留下状态未知的活单。

### D-2：期权先于 Perp —— 保护腿屏障必须先于方向风险

`_execute_live_target` 固定顺序：先 `rebalancer.execute_rebalance(option_target)`，
期权 `executed=True` 之后才 `perp.execute_plan(perp_plan)`。

对抗推理（审计 B2）：旧逻辑在「perp 风险增加」时先开 Perp 后调期权，理由是
Perp 流动性最好、成交最快。但攻击者只问一句：**如果保护性期权腿（远期 Put wing）
随后失败了呢？** 失败面并不小：

- 便宜保护腿名义 < `min_order_value` 被计划层跳过；
- Phase B mandatory hedge 部分成交 / 超时取消 / 瞬时错误；
- 报价缺失（`无有效报价`）。

任何一种都留下**裸方向 Perp 敞口**挂到下次决策日。反向顺序下，同样的失败
只留下「少了保护/短腿的期权组合」——期权残缺是组合层面的次优，Perp 裸奔是
杠杆层面的灾难。风险不对称决定了顺序不对称。

测试 `test_live_execution_opens_options_before_perp_when_exposure_increases`
钉死 `calls == ["options", "perp"]`；`test_live_execution_skips_risk_increasing_perp_when_options_fail`
钉死期权失败时 Perp 不被触碰。

### D-3：限价单必须 `filled` 才继续 —— 「已提交」不等于「已成交」

`wait_for_order_fill` 轮询 `get_order_state` 直到 `filled`；超时则取消；
取消失败（`订单自动取消失败`）则 raise 普通 `RuntimeError` 终止整轮。
成交回报缺 `filled_amount` 字段按 **0** 处理，绝不默认成请求全量。

对抗推理：这个契约堵三个洞——

1. **A5（审计第八轮，Critical）**：Deribit order 对象缺 `filled_amount` 时
   旧代码当全部成交 → mandatory hedge 实际 0 成交、Phase B 屏障完全失效、
   dependent shorts 照常开出。缺字段 = 无信息 = 0，`hedge_barrier_ok` 立即置 False。
2. **非幂等重试**：读超时（订单可能已落地）时盲目重发 `private/buy` 会重复
   下单 → 重复成交 / 孤儿挂单。所以 REST 层对读超时 `_RETRY read=0`
   （3920810），执行层用 `reconcile_after_transient` 按 deterministic label
   扫挂单取消，先满足「成交或取消」再谈下一腿。
3. **取消失败 = 状态未知**：挂单可能还活着，继续下后续腿会产生两腿同时成交
   的竞态。只有普通 `RuntimeError`（不可恢复）会 break/abort，
   `OrderNotConfirmed`（已干净取消）才允许 continue 到下一腿。

### D-4：`execution_state.json` 用 fsync + `.bak` 轮转 + 目录 fsync 落盘

`LiveExecutionState.save()`：写 `.tmp` → `fsync(file)` → `copy2` 旧主文件到
`.bak` → `replace` 覆盖主文件 → `fsync(dir)`。`load()` 主文件解析失败
（`OSError`/`ValueError`）回退 `.bak`，双败返回 `None`。

对抗推理（审计 P0-4）：掉电/崩溃发生在任何非原子写入点，都会留下空/截断的主
状态文件。掉电后真正致命的不是丢一次状态，而是**恢复通道本身被锁死**：旧
`load()` 裸 `json.loads`，`JSONDecodeError` 是 `ValueError` 子类，逃过
`run_trade` 所有 `except RuntimeError` → `--execute` / `--status` /
`--adopt-state` 每次运行全部硬失败，只能手工删文件，fills 与权利金现金流
历史永久丢失。修复的层次：

- **fsync 数据块先于 rename**：否则掉电时 rename 元数据先落盘、数据没落盘，
  留下空主文件且 `.tmp` 已被消耗；
- **`.bak` 保留上一版完好状态**：主文件损坏时最多丢最后一次 save 的增量；
  fills 按 order_id 去重（空 order_id 用复合键），positions 对账
  （`positions_match`）会暴露任何残差；
- **目录 fsync**：保证 rename 本身持久化（不支持目录 fsync 的文件系统静默跳过，
  文件级 fsync 已兜底）。

### D-5（2026-12 硬伤审查 #1）：闸门分别校验「压力损失」与「交易所维持保证金」

旧闸门把本地模型与 `simulate_portfolio` 按「|api−local|/max > `pm_divergence_tolerance`
取 max」合成一个数，再与 `new_risk_limit` 比较。两个数字量纲不同——本地是持有期
崩盘压力损失，交易所是维持保证金——前者常是后者数倍，分歧恒超容差，交易所
数字从未参与决策；合成值与 new_risk 比较语义也错。现 `PortfolioRisk` 分别给出
`stress_btc` 与 `exchange_mm_btc`：前者对压力上限 × 权益，后者对 `exchange_mm_limit`
× 权益（保证金可行性）。D5 的 `<=0` fail-closed 保留。

**2026-12-15 修订（opus 深审 P2-1 / P2-2 / P2-3，HANDOFF §0.29）**：

- **压力上限按风险方向取值，与 `size_short_leg` 逐字对齐（P2-3）**：目标压力高于
  当前压力（新增风险）→ `new_risk_limit`（`max_mm_pct_for(regime)`）；不增加压力 →
  `max(new_risk, emergency)`（`effective_mm_cap_for`）。旧闸门一律取后者，空仓新开或
  加仓到 20%–75% 之间也能通过，volatile 下兜底比策略宽 3.75 倍。当前仓位未知
  （`current=None`）按新增风险处理。
- **超限放行按风险度量判定，不再逐腿看符号（P2-1）**：只有「目标压力 ≤ 当前压力、
  目标交易所 MM ≤ 当前交易所 MM」才算降风险。旧的逐腿规则（无新合约、不加仓、不
  反手、不拆多头保护翼、至少一腿在减）降为**必要条件**（`_structurally_reduces`）。
  旧实现把「减空 perp」一律当降风险，而 BTC 本位下空 perp 是短 Put 的 USD 覆盖：
  {短 Put −1，空 perp 覆盖} → {短 Put −1，perp 0} 压力 44% → 80% 仍被放行。
- **方向判断的口径**：当前、目标两侧都由仓位构造腿（`stress_legs_from_positions`），
  同一合约共用目标 strategy 里的行情，只出现在一侧的合约回落到 BS 合成估值。
  与上限比较的绝对值仍按原口径（有 strategy 用其腿）。
- **度量缺失（P2-2 第 1 点）**：执行前必须取得账户摘要，权益与 spot 均须为有限正数。
  当前组合 MM 取不到时只比较压力。目标组合 MM 取不到（含非空组合 `<=0`）时仍 fail-closed，唯一例外
  是目标已按压力与结构前提判定为纯降风险——放行并告警，避免 fail-closed 变成
  「无法减仓」。`simulate_portfolio_mm` 对 `TransientError` 有限重试（3 次，线性退避），
  业务错误不重试（P2-2 第 3 点）。
- **未做**：闸门拒绝整体目标时「只执行降风险子目标」的回退（P2-2 第 2 点）——涉及
  执行器与 partial 状态推进，留作后续。加 perp 对冲、新买保护翼这类「加仓式降风险」
  仍不享受豁免（结构前提拦下），与修订前一致。

### D-6（2026-12 硬伤审查 #6）：运行时刻守卫 + 逐腿交易所交割价

策略把「决策日 + `wheel.decision_hour_utc`」当作决策时刻、当日到期腿视为已在
08:00 UTC 交割。cron 早于交割运行时，仍在交易的腿被移出状态、按 spot 估结算额，
同日再开新腿——状态与交易所永久分叉。`decision_time_check` 在 `--execute` 下拒绝
早于决策时刻的运行（`--plan` 告警）。

结算价：旧实盘路径从不传 `delivery_price`，到期腿一律按决策时 spot 结算；漏跑
数日后补结算时所有腿还共用「当日」价。现 step1 拉 `public/get_delivery_prices`，
`delivery_price` 可为 `{到期日: 交割价}` 映射，`resolve_settlement_price` 按**各腿
自己的到期日**取价；已到期腿缺价时 `--execute` fail-closed。

### D-7（2026-12 硬伤审查 #8）：冷启动 = 以真实仓位为起点的单日决策

旧冷启动对整段 cache 做 mark 重放、取「假想历史终态」作目标：空账户首次
`--execute` 会建出一组历史上某天开的仓位；`--adopt-state` 之后的账户会被 diff
调向与其真实仓位无关的目标。现 `_resolve_cold_start`：空仓 → `WheelState()`；
有仓位 → `strategy_from_positions` 重建（空头期权 → ShortLeg，entry_mark 取当前
mark；多头期权 → 同向 wing；多头 perp → perp + 合成敞口 lot），然后与 committed
路径共用 `_propose_single_day`。无法表示的仓位（空头 perp、同向两条多头期权、
链外合约）直接拒绝——否则策略不认识的仓位会在 diff 中被静默平掉。执行路径已
不再 import `run_step3`。

### D-8（2026-12 硬伤审查 #10）：主网显式确认 + 只读巡检

主网 `--execute` 旧行为是打印横幅后直接下单。现 `confirm_mainnet`：交互终端须键入
`MAINNET`；非交互（cron）须显式 `--yes-mainnet`，否则拒绝。testnet 不需确认。

`--monitor`（`run_trade/monitor.py`）不下单，读账户与本地状态，以下任一即退出码 2：
交易所 MM 超 `exchange_mm_limit`、按当前指数价重算的压力损失超 emergency 线、
状态与交易所不一致、上次 `partial`、残留挂单、决策时刻 +1h 后今日仍未成功决策。
告警后的处置留给人：自动减仓需与日频决策共享锁与状态推进，误触发代价高。

### 历史 bug 的对抗推理（D 系列 + P1 系列）

| 编号 | 攻击场景 | 为什么现有防线接不住 | 修复 |
|------|----------|---------------------|------|
| **D1**（Med） | `_persist_live_state` 把 fills 截到 `[-1000:]`，但 `gross_option_cashflow_btc` 无界累加 | 这是 C4 修复（reconcile 从 all_fills 重建 premium）**自己引入的回归**——对抗审计的 round13-fixes-regression 维度专查「修好的东西有没有改坏」。截断 fills 后 rebuild 路径与独立累加器路径口径分裂，committed premium 系统性低估、尾部对冲预算被压低 | 移除截断：premium ledger 本就无界增长，截 fills 只造成口径不一致（323aec8） |
| **D2**（Med） | buy 限价 offset 后跨 tick 分档（BTC 期权 >=0.005 用 0.0005 粗档），按 mid 选的细 tick 取整出非 grid 价 | Deribit 10043(price_wrong_tick) 拒单 → RuntimeError → **break 中止整轮**，包括还没下的保护腿。选档基准必须是**最终限价**而非 mid；取整后可能落入新档，重选档再取整至自洽（档随价格单调，≤2 次收敛） | `_select_tick(info, price)` 按最终价选档 + 自洽循环（323aec8） |
| **D4**（High） | 限价 OTM 期权（Wheel 核心产品）部分成交 + 超时取消是常见路径 | 旧 `OrderNotConfirmed` 只 continue，取消前已成交的 0.6 张从 confirmed_orders 丢失——但交易所持仓已变 → 权利金与 entry_mark **永久**偏离（不是本次错，是每次 reconcile 都错） | `OrderNotConfirmed.partial_fill` 携带取消后终态，handler 记录部分成交并标 `partial_cancelled`（323aec8） |
| **D5**（Med） | 非空目标组合却从 `simulate_portfolio` 得 `<=0`（rate-limit 截断 / simulated_positions 未识别 / 接口 bug） | 旧闸门 `projected_pct = 0 <= limit` 直接放行——真实高 MM 组合越过上限被**静默执行**。`<=0` 对非空组合不是「便宜」，是「测量失败」 | 非空组合 projected_mm<=0 → fail-closed：execute 拒绝 / plan 告警（323aec8） |
| **P1-6**（Med） | 减仓腿（reduce_only close）ApiError 后旧代码 break，其余减仓腿被跳过 | 攻击者问：break 的语义是「后续订单可能建立在错误前提上」，但减仓腿之间**互相独立**且都在降风险——break 只会让账户停在更高风险状态。开新仓腿 break 依然正确（前提确实坏了），减仓腿必须 continue | `if order.reduce_only: continue` else break（47919ba；详见 phase-b-barrier.md） |
| **P1-7**（Med） | Perp 两步反转（先平旧仓 reduce_only，再开新仓）第二步失败 | 账户停在「对冲归零」状态：第一步已把旧仓平掉，第二步没开 → 到下次决策前账户完全裸奔。瞬时错误是否伴随落地挂单不可知，但**定量补偿**是可行的：同轮朝目标方向重试一次 | `_recover_reversal`：补偿前重读真实仓位（读取失败只报告不动——仓位未知时任何定量补偿都可能超调），下单朝 target 推一把，补偿失败如实上抛「需人工介入」（47919ba） |
| **P1-9**（Med） | 用户以为 `dry_run=false` 就进了实盘；或配置里 `execution.dry_run: true` 把 `--execute` 静默降级成模拟 | 两个方向的误解都致命：前者在 testnet 反复验证一个从未接触真钱的配置；后者在 MAINNET 上「执行成功」但一单未下。CLI 意图与配置文件打架时，**CLI 意图必须赢**，且不允许静默 | `run_strategy` 显式钉死：`execute=True → dry_run=False`，`plan → dry_run=True`；非 testnet 打印 MAINNET 真金横幅（47919ba） |

## Consequences

正向：

- `--execute` 在任何外部依赖异常时的最坏结果是「不交易 + 落 partial 状态」，
  不会出现「半执行且状态未知」；
- partial 状态（`status="partial"`）+ 下次运行前的 `positions_match` 对账，
  使任何残差在下一轮开头就被发现，而不是在平仓时才发现账本不平；
- MAINNET 显式确认（D-8）+ dry_run 钉死消除了一整类运维事故；
- `--monitor` 让两次日频运行之间的风险状态可观测（D-8）。

代价与已知限制：

- fail-closed 意味着 Deribit API 抖动会直接放弃当日调仓（宁可错过，不可做错）；
- `.bak` 只有一代：连续两次 save 之间损坏会丢一个增量（fills 去重 + 对账兜底）；
- `_execute_live_target` 异常分支里 `_actual_positions` 再失败时回退到入场前
  的 `actual`，partial 状态可能漏记本轮已成交订单（审计已知项 L3，未修）；
- 完整的 OrderIntent/Fill/Settlement event-sourcing 仍是 open item
  （P0-5 只做了 committed strategy MVP）。

## Alternatives considered

1. **fail-open + 重试到底**：任何查询失败都重试直至成功。被否：非幂等订单接口
   上重试 = 重复成交；且「重试到底」在交易所故障期间是死循环，占用执行锁。
2. **先 Perp 后期权**（旧 B2 顺序）：Perp 成交快、流动性好。被否：见 D-2——
   失败面不对称，保护腿缺失的期权组合 ≤ 裸杠杆 Perp。
3. **市价单跳过成交确认**：`filled` 立即返回。被否：市价单同样缺
   `filled_amount`（A5），且滑点不可控；限价 + offset 已保证可成交性
   （3920810：限价参考 ask/bid-or-mark 而非 mid，宽价差 OTM 腿不再挂进簿内）。
4. **直接覆盖写 `execution_state.json`**（无 tmp/fsync/.bak）：简单。被否：
   掉电窗口内损坏后恢复通道被锁死（P0-4 的核心教训：**恢复工具自己不能是
   单点故障**）。
5. **截断 fills 控制文件体积**：被否（D1）：口径一致性 > 磁盘占用；正式长跑
   应改独立成交事件账本 + 定期压缩，而不是在持久化层偷工。
6. **fills 按 order_id 去重但空 id 跳过**：被否（A11 的修复）：`get_order_state`
   可能不返回 id，用（instrument, action, amount, price）复合键，否则无 id
   成交每次持久化都被重复 append、重复计入现金流。

## Links

- `0d423a1` / `685962c` — phase 0–4：执行依赖屏障（A/B/C/D phase）、场景风险进场
- `3920810` — 关闭 7 个 fail-open 缺口：读超时不重试、add_positions=False、
  限价参考价改 ask/bid-or-mark
- `680b3fc` — A5：缺 `filled_amount` 按 0 处理
- `38bee9b` — B2：期权先于 Perp；P0-5 committed strategy MVP
- `323aec8` — D1/D2/D3/D4/D5 本体（runs on master；孪生提交 `d29ff3d`）
- `47919ba` — P1-6/P1-7/P1-9、P0-2（张数步长量化）、P0-3（真实费用）、P0-4（fsync/.bak）
- 2026-12 硬伤审查（HANDOFF §0.22）— D-5 双闸门、D-6 时刻守卫 + 逐腿交割价、
  D-7 冷启动重建、D-8 主网确认 + 巡检；另：HTTP 400 JSON-RPC 错误码分类、
  撤单/成交竞态复查（`execution/orders.py::_try_cancel`）
- `0197481` — 删除测试注入用的 ghost 复数属性；executor 只保留单数配置名
- 相关 ADR：`phase-b-barrier.md`（Phase B 屏障细节）、`deep-crash-margin-floor.md`
  （MM 闸门背后的保证金模型）
- 回归测试：`tests/test_live_execution.py`、`tests/test_executor_settlement_paths.py（按行为拆分）`、
  `tests/test_live_state_durability.py`、`tests/test_p1_execution_path.py`
  （原 test_p1_second_pass.py 已删——严格重复，见审计 #17）
