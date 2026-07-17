# BTC Inverse Synthetic Short-Vol：AI Agent 交接文档

> 交接日期：2026-07-17（Asia/Hong_Kong）<br>
> 项目目录：`/home/linus/Documents/crypto_options_trader`<br>
> 当前任务性质：理论审查、架构纠偏与后续实施交接<br>
> 目标策略：**BTC inverse synthetic short-vol**<br>
> 当前状态：Phase 0–4 已完成；下一步为 Phase 5（策略信号和预算规则）。工作区原本已有未提交修改，必须保留。

---

## 0. 进度交接（2026-07-17 第五轮：Phase 0–4 已完成）

> 本节为实施进度更新，供下一位接手 Agent 优先阅读；下文 §1–§18 为原始审查结论，仍然有效。

### 0.1 已完成

**Phase 0–3**：见前几轮（失败测试、精确结算、lot 数量守恒、依赖式执行/风控回滚/fee 净入账）。

**Phase 4（组合场景风险与 PM 校准）**：

- `models/margin.py`：
  - `scenario_shock_loss_btc`：对 spot 场景集（±15/25/40/60% 等）重估短腿 inverse payoff、长翼抵扣、Perp PnL；
  - `estimate_portfolio_mm = max(span_lite, scenario_shock)`，崩盘 BTC 负债进入 MM；
  - `new_risk_limit_calm/volatile` 与 `emergency_reduce_limit` 分离；volatile 默认新风险 5%（低于 calm）；
  - `estimate_span_lite_mm` 保留旧 mark 压力，供回归与诊断。
- `deribit/portfolio_margin.py`：本地与 `simulate_portfolio` 相对偏差超 `pm_divergence_tolerance` 时 fail closed（取 max）。
- `config/default.yaml` / `schema.py`：接入上述新字段。

### 0.2 本轮验证证据

```text
.venv/bin/python -m pytest        # 93 passed, 3 xfailed
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

### 0.3 关键决策（后续 Phase 不要回退）

- 日频决策时刻统一为 09:00 UTC（交割后）；tz-naive 时间戳一律按 UTC 显式归一化。
- 到期是显式账本事件；交割价不得静默记 0。
- Put → Perp → Call 按 lot 数量守恒；wing 按聚合短腿匹配。
- mandatory hedge 未确认必须阻止 dependent shorts；风控拒绝须回滚 committed state。
- 组合 MM 必须覆盖场景冲击损失；volatile 使用更低 `new_risk_limit`；PM 偏差超限取保守上界。

### 0.4 下一步（Phase 5：策略信号和预算规则）

按 §9 Phase 5 实施，验收即剩余 3 个 xfail：
- `test_two_sided_shorts_require_two_sided_wings`（P1-3）
- `test_tail_budget_strictly_limits_normal_buys`（P1-5）
- `test_exit_policy_survives_regime_change`（P1-4）

以及 constant-maturity IV、implied vs realized edge、drawdown cooldown 等。不要跨 Phase；修复后移除 xfail。

### 0.5 仍未解决的风险

- §7 P1-3/P1-4/P1-5 及信号/预算细则未修（3 个 xfail）。
- 场景集目前主要覆盖 spot；vol/time/skew 联合重估可继续加深。
- wheel 迟到结算仍用运行日 spot 近似；`dry_run: true` 未改。

---

## 1. 给接手 Agent 的一句话任务

把当前名为 “Wheel” 的实现改造成一个经济含义自洽、数量守恒、可安全执行、可正确回测的 **BTC 反向期权短波动系统**：短端卖出期权收取权利金，用 BTC inverse Perpetual 表达由到期 Put 触发的合成方向敞口，用足量远端 Put/Call 保护尾部；所有状态以交易所确认的成交和结算事件为准，并同时用 BTC 与 USD 两个计价维度控制风险。

## 2. 已确认的产品定位

### 2.1 应当怎样描述这个策略

这个项目不是传统意义上的美股 Wheel，也不是“卖 Put 后实物接货，再卖 Covered Call”。Deribit BTC inverse options 是现金结算的反向期权；到期 ITM Put 的经济损益以 BTC 支付，不会交割 BTC 现货。项目中的 Perpetual 是到期结算之后另行建立的杠杆衍生品头寸。

因此，建议统一使用以下描述：

> 一个以 BTC 为抵押品和结算单位的短波动组合：卖出短期限期权获取 carry，使用 inverse Perpetual 管理或延续方向敞口，并使用更远期限、足量匹配的 Put/Call wings 限制尾部风险。

### 2.2 暂时保留的兼容层

可以先保留 `strategy/wheel.py`、`WheelState` 等历史文件名和公开接口，避免一次重构破坏所有调用方；但新数据模型、注释、文档和日志应使用：

- `short_vol`：短波动策略本体；
- `synthetic exposure lot`：由某笔到期 Put 对应并建立的 Perp 合成头寸批次；
- `short premium leg`：收取权利金的短期期权；
- `protective wing`：与风险腿数量、方向和期限匹配的保护期权；
- `settlement event`：交易所交割事件，而不是“assignment”。

### 2.3 明确的非目标

- 不把 inverse Put 称为 BTC 意义上的 “cash secured put”。
- 不把 inverse Perpetual 称为已经拥有的 BTC 现货。
- 不允许用固定数量的远端 Put 假装保护任意数量的双边短期权。
- 不允许测试通过就声称策略经济逻辑正确；现有测试没有覆盖最重要的数量、结算和尾部不变量。
- 不在修复完成前运行主网实盘；保留 `dry_run: true`。

## 3. 当前仓库与工作区状态

### 3.1 基线提交

审查时的最新提交：

```text
8a56e40 fix(audit): tail-roll atomicity, premium reconcile, expiry fee, locale parse, docs (T3)
```

### 3.2 必须保留的已有未提交修改

接手时工作区已有以下 tracked files 被修改。这些修改不是本次交接文档创建过程中产生的，不得覆盖、丢弃或用破坏性 Git 命令恢复：

```text
backtest/engine.py
deribit/executor.py
deribit/rest.py
models/symbols.py
run_trade.py
step2_factor.py
strategy/carcass.py
strategy/drawdown_puts.py
strategy/iv_sizing.py
strategy/rollover.py
strategy/wheel.py
tests/test_live_execution.py
```

接手后的第一步必须是：

```bash
git status --short
git diff --stat
git diff --check
git diff -- <准备修改的文件>
```

不要使用 `git reset --hard`、`git checkout -- <file>` 或其他会丢失用户修改的命令。修改重叠文件时，应在现有 diff 上增量编辑。

### 3.3 已有修改的大致意图

接手 Agent 应通过 `git diff` 自行核对，不能只依赖本段摘要：

- `backtest/engine.py`：将 gross exposure 的计算移到 rebalance/current marks 之后；
- `models/symbols.py`：加入共享的 `quote_spread_pct`；
- `step2_factor.py`：处理 flat-IV percentile；
- `strategy/carcass.py`、`strategy/iv_sizing.py`、`strategy/rollover.py`：归一化 IV，并复用 spread 逻辑；
- `strategy/drawdown_puts.py`：lookback 从 60 改为 252；
- `strategy/wheel.py`：加入 late-expiry warning；
- `deribit/rest.py`：限制 HTTP 429 retry，并加入时钟同步；
- `run_trade.py`：成交去重和时钟同步；
- `deribit/executor.py`：当 `min_order_value` 跳过 tail 时发出 warning；
- `tests/test_live_execution.py`：与上述实盘执行改动配套的测试。

### 3.4 审查时已通过的命令

项目依赖安装在 `.venv`；系统 Python 缺少依赖。审查时结果为：

```bash
.venv/bin/python -m pytest
# 69 passed in 1.01s

.venv/bin/ruff check .
# All checks passed!

git diff --check
# 无输出，退出码 0
```

这些结果只代表现有测试和静态检查通过，不代表下面列出的经济不变量已经满足。

## 4. 已确认正确、不要误改的基础公式

### 4.1 Inverse option 到期收益

以 BTC 为结算单位、`S` 为到期交割价、`K` 为行权价：

```text
Call payoff in BTC = max(S - K, 0) / S
Put payoff in BTC  = max(K - S, 0) / S
```

项目中的 `option_payoff_btc` 使用了这一结构，理论上正确。

### 4.2 Inverse Perpetual 损益

若合约美元面值为 `contract_size`，合约数为 `N`，开仓价和当前价为 `P0`、`P1`：

```text
PnL in BTC = N * contract_size * (1 / P0 - 1 / P1)
```

项目中的 inverse Perp PnL 公式方向正确。

### 4.3 Deribit 下单参数

Deribit private buy/sell API 支持以 `contracts` 作为 `amount` 的替代参数。不要把项目使用 `contracts` 本身误判为 API bug；真正的问题是业务层数量是否守恒，以及合约面值换算是否一致。

## 5. 必须建立的核心不变量

以下不变量应同时体现在数据模型、运行时断言、单元测试和集成测试中。

### 5.1 数量守恒

对于到期 Put 触发的 synthetic exposure lot：

```text
synthetic_takeover_btc
    = expired_put_contracts * option_contract_size_btc
```

Perp 下单需要再换算为 Deribit inverse Perp 的美元合约数，不能直接把一个固定的 `perp_size_btc` 套到每次到期事件上。

对于与某个 Perp lot 配对的短 Call：

```text
aggregate_unwinged_short_call_btc <= open_synthetic_perp_lot_btc
```

若短 Call 超过匹配的 Perp lot，超出部分必须有数量匹配的 long Call wing；否则禁止生成目标仓位。

短 Put 同理：每一笔需要尾部保护的短 Put，都必须能映射到足量 Put wing。wing 不能只按“是否存在”判断，必须比较方向、数量、期限和有效性。

### 5.2 先保护、后开风险

执行层必须满足：

```text
mandatory hedge confirmed
    before
dependent short exposure may open
```

“已提交保护腿订单”不等于“已有保护”。只有交易所复查后的实际持仓或确认成交，才能解除后续短腿的阻塞。

### 5.3 到期是显式账本事件

到期不能通过“目标仓位中不再出现该 symbol”隐式处理。每一笔期权到期都必须产生带有以下字段的 settlement event：

- instrument/symbol；
- expiration timestamp；
- delivery price；
- settled contracts；
- BTC payoff；
- delivery fee；
- 数据来源或明确标记的 proxy；
- event id，用于幂等处理。

### 5.4 实盘状态以成交为准

策略账本中的数量、开仓均价、手续费和 realized premium 必须来自交易所确认事件。模型 mark 只能用于估值，不能替代实际成交成本。

### 5.5 双计价风险

至少同时维护：

```text
NAV_BTC
NAV_USD = NAV_BTC * BTC_index_price
PnL_BTC
PnL_USD
shock_loss_BTC
shock_loss_USD
```

只看 BTC NAV 会掩盖 BTC 价格暴跌时的美元损失；只看 USD NAV 又会掩盖抵押品数量的侵蚀。

## 6. P0：会破坏经济正确性或实盘安全的问题

### P0-1：产品语义与风险叙事错误

#### 现状

历史文档和命名把策略描述成 Wheel、cash-secured Put、assignment 和 covered Call。但 Deribit BTC inverse options 是现金结算；到期 ITM Put 不会交割 BTC 现货。之后开启 Perp 是一笔新的杠杆和 funding 风险。

更关键的是，short inverse Put 的 BTC 负债：

```text
(K - S) / S
```

在 `S -> 0` 时趋于无穷。即便买入较低行权价 `L` 的 Put，spread 的最大 USD 损失可被限制，但 BTC 负债：

```text
(K - L) / S
```

仍随 BTC 下跌而放大。因此“账户里有若干 BTC，所以 Put 已 cash secured”在 BTC 计价下并不成立。

#### 修改要求

- 全部风险说明改成 inverse cash-settled short-vol；
- Perp 单独计入杠杆、funding、强平和流动性风险；
- 风险限制同时作用于 BTC/USD 两个维度；
- 日志中将 `assigned` 等词替换或映射为 `settled_itm`、`synthetic_lot_opened`。

### P0-2：期权、Perp 与 Call 的数量不守恒

#### 涉及位置

- `strategy/wheel.py::_settle_expired_legs`
- `strategy/wheel.py` 中 `LONG_PERP` 状态下的日/周 Call 生成逻辑
- Perp 开平仓 action 到 executor 的换算路径

#### 已复现行为

到期 short Put 的数量为 `0.300` contracts 时，当前代码仍按固定配置打开约 `1.000 BTC` 的 Perp 等价敞口：

```text
expired_short_put_contracts=0.300
opened_perp_btc_equivalent=1.000
```

在 volatile regime 下，同一份约 `1.000 BTC` Perp takeover 可以同时生成 daily 与 weekly Calls；各腿又独立乘以 IV sizing，最终出现：

```text
perp_takeover_btc=1.000
aggregate_short_call_contracts=3.000
```

这不是 covered Call，而是额外裸空 Call。

#### 修改要求

- 删除用固定 `cfg.perp_size_btc` 代表每笔 Put 到期量的逻辑；
- 建立逐批次 `SyntheticExposureLot`；
- 每个 lot 保存来源 Put 数量、合约面值、Perp reference price 和剩余未覆盖数量；
- 所有 Call 分配到具体 lot；多个 Call 的合计不得超过 lot 剩余量；
- Call 事件只能作用于它所分配的 lot 数量，不能无条件关闭整个 Perp：ITM Call 最终结算或显式的 takeover 退出事件，才关闭对应比例的 Perp；OTM Call 到期只释放该 Call allocation，Perp lot 本身继续存在；
- IV multiplier 只能在风险预算允许的可分配量内缩小头寸，不能把 covered 数量放大成裸空数量。

### P0-3：保护腿失败后，executor 仍继续开短腿

#### 涉及位置

- `deribit/executor.py` 的订单循环及异常处理
- target plan 排序和 `min_order_value` 过滤逻辑
- live target 的 preflight / PM simulation

#### 已复现行为

当前 plan 会把保护腿 buy 排在 short sell 前面，但订单循环捕获 `TransientError` 或 `OrderNotConfirmed` 后继续下一笔订单。fake REST 复现结果：

```text
result_executed=False
tail_position=0.0
short_position=-1.0
orders_attempted=BTC-25SEP26-60000-P,BTC-24JUL26-90000-P
```

也就是说，远端 Put 买单失败后，短 Put 仍然成交。最终把执行状态标成 `partial` 不能撤销已经产生的裸风险。

此外，`min_order_value` 可能跳过便宜的保护腿，却保留短腿；等到最后检查 mismatch 时风险已经打开。

#### 修改要求：执行依赖图

把一次 rebalance 拆成有明确 barrier 的阶段：

```text
Phase A 关闭已有短腿或降低风险
   ↓ re-query positions/open orders
Phase B 买入所有 mandatory hedges
   ↓ 等待确认；re-query；校验实际保护数量；PM checkpoint
Phase C 在安全条件下卖出不再需要的旧 long hedges
   ↓ re-query
Phase D 开启新的 short premium legs / 新增方向风险
   ↓ re-query；最终 reconciliation
```

规则：

- Phase B 任一 mandatory hedge 失败、被取消、低于最小下单额、部分成交不足或状态不确定，必须阻止 Phase C/D；
- target 在进入 PM simulation 和 execution 前必须先通过 instrument existence、tick/amount step、min order value 和资金可用性校验；
- 每个 order intent 带 `depends_on` 或 phase id；
- 不能只相信本地订单返回值，每个 barrier 后重新查询 positions 和 open orders；
- execution result 应包含 `planning_errors`、`unexecutable_instruments`、`blocked_dependents`；
- 重试必须幂等，避免同一保护腿或短腿重复下单。

### P0-4：到期时间、周末和交割入账错误

#### 涉及位置

- `models/symbols.py::OptionQuote.dte`
- `strategy/calendar.py`
- `strategy/wheel.py::_settle_expired_legs`
- `backtest/engine.py` 的 expiry/drop/mark 流程
- synthetic data/calendar 生成逻辑

#### 现状

- `OptionQuote.dte` 只比较日期，没有精确到时间；
- daily selector 接受 `dte <= 3` 并优先最短，可能选到 `dte == 0`；
- settlement pass 在开仓前执行，且 `_settle_expired_legs` 使用 date-only `dte_at <= 0`；
- 在到期日 08:00 UTC 之前，旧腿可能被提前视为到期，随后又开一笔同日到期腿，直到下一次运行才处理；
- synthetic 使用 `pandas.bdate_range`，但 BTC/Deribit 是 7×24；
- backtest 遇到周末或延迟到期数据时，可能把到期后理论 mark 设为 0 并移除目标仓位，却没有支付到期 payoff。

Deribit 标准交割时间为 08:00 UTC；交割价来自 07:30–08:00 UTC 的指数 TWAP。必须以精确 timestamp 和 delivery event 建模。

#### 已复现的回测漏记

```text
engine_cumulative_pnl=0.010000000
economic_pnl_if_70000_settlement=-0.275714286
omitted_payoff=0.285714286
```

#### 修改要求

- 给 `SymbolMeta` / `OptionQuote` 增加 timezone-aware `expiration_timestamp`；
- 从 Deribit instrument metadata 读取 `expiration_timestamp`，不要只从 symbol 字符串推日期；
- 决策使用 quote/current UTC timestamp，而不是 normalized date；
- daily/weekly 选择器加入可配置 `minimum_hours_to_expiry` 和开仓 cutoff；
- 交易日历改为自然日 365 天；日频年化使用 `sqrt(365)`；
- 回测引擎独立扫描所有仍持有但已到期的 position，先产生 settlement ledger，再进行 target rebalance；
- 使用历史 delivery price；若确实缺失，只能使用明确记录的 proxy，并在结果中披露，绝不能将 payoff 当作 0；
- settlement event 必须幂等，迟到行情不能造成重复结算。

### P0-5：策略状态不消费真实成交

#### 涉及位置

- `run_trade.py::_resolve_strategy_target`
- `LiveExecutionState`
- `strategy/wheel.py::ShortLeg`
- PremiumPool / tail budget 相关代码

#### 现状

`LiveExecutionState` 已记录 `fills` 和 `gross_option_cashflow_btc`，但策略状态没有真正消费这些字段。`run_trade._resolve_strategy_target` 会从 cached history 重跑 Step2/Step3；`ShortLeg.entry_mark` 和 PremiumPool 使用模型 mark，而不是实际成交价和手续费。

结果是：

- 实际收取的权利金与策略账本不一致；
- 部分成交后，策略可能仍认为完整数量已开；
- tail budget 基于虚构 premium；
- 重启后由 marks 重建状态，丢失真实 lot 关系；
- 风险检查拒绝目标时，若策略对象已经先行 mutation，可能出现“订单没下，状态已前进”。

#### 修改要求

- 建立唯一的 canonical live strategy state；
- 用 exchange-confirmed fills、fees、settlements 和 funding events 推进状态；
- target generation 必须是对当前 state 的纯函数或可回滚事务；
- 只有 execution reconciliation 成功后才 commit 新状态；
- partial fill 按真实数量生成/更新 lot；
- mark 仅用于 unrealized valuation；
- 重启时先从 exchange positions + 持久化 event ledger reconcile，再生成目标。

## 7. P1：风险模型、因子和策略规则问题

### P1-1：高波动时反而扩大新风险

当前配置大致为：

```text
max_mm_pct_calm = 0.10
max_mm_pct_volatile = 0.30
IV sizing multiplier up to 3x
```

carcass mode 又由高 IV + 宽 spread 触发并倾向 `premium_only`。这会在流动性更差、gap 更大、保证金更不稳定时提高新 short gamma 风险。

应拆成两个互不混用的上限：

- `new_risk_limit`：控制新开风险；volatile 状态下降低或冻结；
- `emergency_reduce_limit`：只用于容许降低风险的订单穿过正常门槛，避免“因为已超限所以不能减仓”。

高 IV 本身不是 edge。开仓信号至少应考虑：

- implied volatility 相对 forecast realized volatility 的溢价；
- skew / term carry；
- executable bid，而不是 mark；
- spread、深度、手续费和预期滑点；
- shock loss、IM/MM、available funds；
- 组合中已有的 short gamma / vega / delta。

### P1-2：`span_lite` 不是可靠尾部风险上限

`models/margin.py` 当前主要通过 option mark multiplier 近似压力，不是对全组合在 spot/vol/time 场景下重新定价。

已复现示例：spot 100k、90k short Put、mark 0.01、delta -0.25：

```text
span_lite_mm=0.046119 BTC
payoff_at_50pct_crash=0.800000 BTC
payoff_to_mm_multiple=17.3x
```

因此该指标不能作为尾部损失上界，固定 `tail_mm_offset=35%` 也不能可靠抵扣真实组合风险。

修改方向：

- 对整个 portfolio 做 spot × vol × time × skew 的联合场景重估；
- 对 inverse payoff、Perp PnL、期权 mark、funding 和 collateral translation 一致计价；
- 单独限制 projected IM、projected MM、available funds、shock loss BTC、shock loss USD；
- 使用 Deribit `private/simulate_portfolio` 校准本地模型，但不要假设本地估算与交易所完全相同；
- 保存本地场景与 exchange simulation 的偏差，超出容忍度时禁止加风险。

### P1-3：双边卖出，却只有单边 tail

`choose_tail_side` 在同时有 short Puts 和 short Calls 时优先选择 Put，因此 Call side 可能完全无保护；tail 数量又固定为 `contracts_per_leg`，与聚合短腿/Perp 数量无关。

目标规则：

- 默认禁止 uncovered short Calls；
- 有 Perp matched lot 时，Call 可在 lot 剩余量内视为 covered；
- 超出部分必须有 matched long Call wing；
- 每个 short Put 必须有 matched long Put wing，或策略明确在一个严格更小的无保护风险预算内运行；建议首版直接要求全量匹配；
- tail sizing 按 aggregate risk quantity 和 scenario loss 动态计算，不按固定 leg count。

### P1-4：同日平仓又重开，以及 exit policy 随 regime 丢失

下跌趋势中，`_trim_wind_legs` 会先关闭 daily Put，随后 `_sell_drawdown_candidates` 又能在同一天开新的 short Put。已有运行输出曾在 2026-03-19 和 2026-06-05 出现这种 close/reopen。

`drawdown_puts` 还具有“跌得越深、期限越短”的 martingale 倾向。应改成事件/批次状态机：

- 一次 drawdown event 只触发一个受限 tranche；
- 设置 cooldown；
- 限制累计 delta、gamma 和 shock loss；
- 同 symbol/同方向当日关闭后禁止重开；
- 更深回撤优先降风险，而不是机械加仓。

另一个问题是 daily take-profit 只在当前 regime 仍是 volatile 时执行。已复现：

```text
normal: remaining_legs=1, close_actions=0
volatile: remaining_legs=0, close_actions=1
```

exit policy 应在开仓时写入每个 leg，之后无论当前 regime 如何都继续执行，除非有显式 policy migration。

### P1-5：PremiumPool tail budget 可被绕过

`step3_substrat.py` 中存在类似逻辑：

```python
can_afford = budget >= cost or balance >= cost
```

这使 `premium_pct_to_tail` 不再是真正上限。已复现：

```text
allocated_budget=0.500
tail_cost=0.800
tail_bought=True
pool_after=0.200
```

正常预算应严格满足：

```text
tail_cost <= max(0, realized_premium_balance) * premium_pct_to_tail
```

若保护是为了修复已存在的危险裸仓，可定义 `forced_risk_hedge` 绕过 premium budget；但它仍必须检查真实 available funds，并且该例外不能反过来授权开新短腿。

### P1-6：IV 因子定义和可交易性不足

`step2_factor.atm_iv_from_snapshot` 使用最近到期的 ATM Call，容易被 0D/1D 噪声支配。建议改成：

- forward-based ATM，而不是简单用 index spot 选 strike；
- constant-maturity IV，例如插值得到 30D；或直接使用合适的 DVOL/期限指标；
- 明确区分 empirical percentile 与传统 `(current-low)/(high-low)` IV Rank；当前 20-day percentile 不应含糊地叫 IV Rank；
- 信号使用 executable bid/ask、depth 和预估滑点，而不是 mark-only premium；
- volatility edge 使用 implied vs forecast realized，而不是绝对 IV 高低。

`docs/PROJECT_GUIDE.md` 的趋势说明也与当前代码相反：文档称上涨移除 Put、下跌移除 Call，而 `strategy/wheel.py` 当前行为是上涨移除 Call、下跌移除 Put。必须先决定经济意图，再统一代码、测试和文档，不能只改其中一处。

### P1-7：回测目前只能当 smoke test

synthetic backtest 的主要限制：

- 约 90 天、单一 GBM seed；
- 没有 jump、stochastic volatility、真实 skew、funding 和流动性冲击；
- 使用 business days；
- strike 网格太浅，所谓 60D 12-delta tail 实际可能只能找到约 28-delta；
- 同一 K/expiry 对 Put 人工加固定 IV，破坏 call-put parity；
- 缺失 symbol 的 repricing 有时沿用 entry IV，而 Step4 infer 使用当前 nearest IV，决策与 PnL 模型不一致；
- `gross_exposure_btc` 实际是 option gross market value，不是 notional、delta 或 shock exposure；
- option trade fee、delivery fee、Perp trading fee、funding 和滑点不完整。

修复后的有效性要求：

- 使用真实历史 chain/orderbook、funding、delivery price；
- 7×24 自然日和精确 UTC timestamp；
- walk-forward / out-of-sample；
- 多个市场阶段，包括快速 crash、反弹、持续上涨、高 vol 横盘；
- 同时报 BTC 和 USD NAV；
- 与 BTC buy-and-hold、无策略 BTC collateral、简单 delta-hedged short-vol benchmark 比较；
- 披露容量、成交假设、缺失数据 proxy 和 survivorship/look-ahead 风险。

## 8. 建议的数据模型

字段名可以调整，但语义不能丢失。

### 8.1 `SyntheticExposureLot`

```python
@dataclass(frozen=True)
class SyntheticExposureLot:
    lot_id: str
    source_put_symbol: str
    source_settlement_event_id: str
    option_contracts: Decimal
    option_contract_size_btc: Decimal
    synthetic_btc: Decimal
    perp_instrument: str
    perp_contracts_opened: Decimal
    perp_reference_price: Decimal
    basis_strike_usd: Decimal
    opened_at: datetime
    remaining_synthetic_btc: Decimal
    matched_short_call_btc: Decimal
    status: Literal["open", "partially_closed", "closed"]
```

关键关系：

```text
0 <= matched_short_call_btc <= remaining_synthetic_btc
sum(call allocations for lot) == matched_short_call_btc
```

### 8.2 `LiveOptionLeg`

```python
@dataclass(frozen=True)
class LiveOptionLeg:
    leg_id: str
    symbol: str
    option_type: Literal["C", "P"]
    side: Literal["long", "short"]
    role: Literal[
        "short_premium",
        "put_wing",
        "call_wing",
        "legacy_tail",
    ]
    contracts: Decimal
    actual_avg_price_btc: Decimal
    fees_btc: Decimal
    opened_at: datetime
    expiration_timestamp: datetime
    settlement_period_start: datetime | None
    paired_lot_id: str | None
    paired_leg_ids: tuple[str, ...]
    exit_policy_id: str
    status: Literal["open", "closing", "expired", "closed"]
```

### 8.3 事件账本

至少包含：

- `OrderIntentCreated`
- `OrderSubmitted`
- `FillConfirmed`
- `FeeCharged`
- `OptionSettled`
- `PerpFundingPaid`
- `PositionReconciled`
- `StrategyStateCommitted`

每个事件必须有稳定 event id 和 exchange id，重放必须幂等。状态应由事件归约得到，不能由当前 marks 猜测历史。

### 8.4 Target 与 committed state 分离

建议 API 形态：

```text
current committed state
    + market snapshot
    + risk limits
    -> proposed target + order dependency graph

proposed target
    + preflight
    + PM simulation
    -> approved execution plan

approved plan
    + confirmed exchange events
    -> reconciled committed state
```

任何一步失败都不应把 proposed state 当成 committed state。

## 9. 推荐实施顺序

不要试图一次重写所有模块。按下面阶段推进，每阶段先增加 characterization/regression tests，再做实现；每阶段结束都运行全套验证。

### Phase 0：冻结行为并增加失败测试

目标：把本交接文档列出的最小复现转成自动化测试，确认修复前会失败。

建议新增测试文件：

```text
tests/test_quantity_conservation.py
tests/test_execution_dependencies.py
tests/test_expiry_settlement.py
tests/test_live_state_reconciliation.py
tests/test_short_vol_risk_invariants.py
```

优先用现有 fixtures 和 fake REST，不要依赖真实网络。

### Phase 1：精确时间与 settlement ledger

修改范围可能包括：

- `models/symbols.py`
- Deribit instrument parsing / REST adapter
- `strategy/calendar.py`
- `strategy/wheel.py`
- `backtest/engine.py`

验收：

- 到期日 07:59:59 UTC 不会提前结算；
- 08:00:00 UTC 后会且只会结算一次；
- 周六/周日到期正常处理；
- target row 缺失或迟到仍会入账 payoff；
- delivery price 缺失时明确报错或使用标记 proxy，不会静默记 0；
- daily selector 不会开低于 cutoff 的腿。

### Phase 2：lot 模型与数量守恒

主要修改：

- 为 Put settlement → Perp 创建 `SyntheticExposureLot`；
- 所有 Call target 分配具体 lot；
- Perp 部分关闭与 Call 数量一一对应；
- tail/wing 按聚合风险量匹配。

验收：

- `0.3` Put contracts 只产生对应 `0.3 * contract_size` 的 synthetic BTC，而不是固定 1 BTC；
- daily + weekly Calls 合计不能超过 matched lot；
- IV multiplier 不会突破 covered/winged 上限；
- partial fill 后所有不变量仍成立；
- 多个 Put 到期批次不会被合并成无法追踪的单一 Perp 数字。

### Phase 3：依赖式执行与真实成交状态

主要修改：

- `deribit/executor.py`
- `run_trade.py`
- live persistence/state modules

验收：

- mandatory hedge reject/cancel/timeout/min-value skip 会阻止所有 dependent shorts；
- hedge 部分成交时，short 最多只能按已确认保护数量执行，首版也可选择全部阻止；
- 每个 phase 后重新查询实际仓位；
- retry 不重复下单；
- actual fill、fee、settlement、funding 能重放为同一 committed state；
- risk rejection 不改变 committed strategy state。

### Phase 4：组合场景风险与 PM 校准

主要修改：

- `models/margin.py`
- target risk gate
- Deribit `simulate_portfolio` adapter
- reports/metrics

最小场景集建议覆盖：

```text
spot: -60%, -40%, -25%, -15%, 0, +15%, +30%, +60%
vol:  -20 vol pts, unchanged, +20, +50, +100 vol pts
time: now, +1 day, expiry boundary
skew: put wing richening, call wing richening
```

验收：

- 全组合统一 repricing；
- Put crash payoff 不再被小额 mark multiplier 掩盖；
- 新风险使用较低 `new_risk_limit`；
- 纯减仓订单不会因为超过 new-risk limit 被错误阻止；
- 本地 risk 与 exchange simulation 偏差超限时 fail closed。

### Phase 5：策略信号和预算规则

修改：

- constant-maturity/forward-based IV；
- implied vs forecast realized edge；
- executable price/liquidity filters；
- 每腿持久化 exit policy；
- drawdown event/cooldown；
- strict PremiumPool budget；
- 默认禁用 uncovered Calls；
- volatile regime 降低或冻结新风险。

验收：

- regime 从 volatile 切回 normal 后，旧腿 take-profit 仍工作；
- 同日不会 close/reopen 同方向风险；
- 普通 tail 买入不能越过分配预算；
- forced hedge 例外不能成为新增 short 的资金通行证；
- mark 很高但 executable bid 很差时不会虚构 edge。

### Phase 6：回测与文档重建

修改：

- 历史数据 adapter；
- fees/funding/slippage；
- 365 日历；
- 双计价 NAV；
- benchmark 和 walk-forward；
- 更新 `docs/PROJECT_GUIDE.md`，统一趋势、结算和产品叙事。

验收：

- trade fee 使用当时有效费率及价格 cap；
- delivery fee 能区分 daily 与非 daily expiry；
- Perp trade fee，以及基于 8 小时 funding rate、按交易所实际时间序列连续计提的 funding 入账；
- 所有到期 payoff 可与独立账本核对；
- 结果同时报告 CAGR/回撤/尾部损失的 BTC 与 USD 版本；
- synthetic 数据结果只标为 smoke test，不作为收益结论。

## 10. 必须保留或新增的回归测试

### 10.1 数量测试

- Put contracts 为 `0.3`、`1.0`、`2.7` 时，Perp equivalent 分别精确匹配；
- option contract size 非 1 时仍正确换算；
- daily 与 weekly Call 同时存在时进行 aggregate allocation；
- Call partial close 只释放对应 allocation；若它代表一次已成交的 synthetic takeover 退出，则也只能关闭对应比例的 Perp，普通 OTM 到期不得误关 Perp；
- wing 到期早于 short leg 时，target 不能被视为已保护。

### 10.2 执行测试

- protection buy 抛 `TransientError`；
- protection buy `OrderNotConfirmed`；
- protection 因 `min_order_value` 被跳过；
- protection 只成交 40%；
- position re-query 与本地回报不一致；
- 进程在 Phase B 后重启；
- 重复调用相同 rebalance id；
- 旧 hedge 卖出失败时不应影响已经存在的保护；但不得提前打开依赖的新短腿。

### 10.3 时间与结算测试

- expiry day 07:29、07:30、07:59:59、08:00、08:00:01 UTC；
- 周末和跨年到期；
- timezone-naive 输入应被拒绝或显式归一化；
- delivery row 迟到；
- backtest 没有同日 target row；
- settlement 重放两次仍只计一次；
- daily option delivery fee 为 0，其他期限按规则计费并受 cap 约束。

### 10.4 状态测试

- 实际成交价与 mark 不同；
- 分批成交产生正确 weighted average；
- fee 与 premium balance 对账；
- process restart 后事件重放一致；
- exchange 有孤儿仓位时进入 reconciliation/error 状态，不自动猜配对；
- risk check reject 后 state hash 不变。

### 10.5 风险测试

- spot 下跌 50% 时，short inverse Put 的真实 payoff 进入 shock loss；
- 双边 short 时 Put/Call wings 分别存在且足量；
- collateral BTC 下跌时 USD NAV 同步受损；
- volatile regime 不扩大 `new_risk_limit`；
- `simulate_portfolio` 超限或不可用时，新风险 fail closed，减仓仍可执行。

## 11. 手工复现证据清单

接手 Agent 应把以下已观察结果变成测试，而不是只把数字写进日志：

```text
# 固定 Perp 数量 bug
expired_short_put_contracts=0.300
opened_perp_btc_equivalent=1.000

# 多重 Call 超过 synthetic lot
perp_takeover_btc=1.000
aggregate_short_call_contracts=3.000

# 保护失败仍开 short
result_executed=False
tail_position=0.0
short_position=-1.0
orders_attempted=BTC-25SEP26-60000-P,BTC-24JUL26-90000-P

# 延迟/周末到期漏记 payoff
engine_cumulative_pnl=0.010000000
economic_pnl_if_70000_settlement=-0.275714286
omitted_payoff=0.285714286

# span-lite 严重低估 crash payoff
span_lite_mm=0.046119
payoff_at_50pct_crash=0.800000
payoff_to_mm_multiple=17.3x

# exit policy 被当前 regime 门控
normal: remaining_legs=1, close_actions=0
volatile: remaining_legs=0, close_actions=1

# tail budget 被 balance 分支绕过
allocated_budget=0.500
tail_cost=0.800
tail_bought=True
pool_after=0.200
```

## 12. 费用、funding 与交易摩擦

不能继续使用单一固定费率覆盖全部事件。

截至本交接审查所依据的官方说明：

- BTC option trading fee：`MIN(0.0003 BTC, 12.5% × option price) × amount`；
- daily options 的 delivery fee 为 0；
- 其他 BTC/ETH options delivery fee 为 0.015%，并受 option value cap 约束；
- inverse Perpetual funding 根据 perpetual 与 index 的关系形成 8 小时 funding rate；交易所连续计算并计入 realized PnL，随后在 08:00 UTC 日结时转入 cash balance，不能在模型中固定为 0，也不应粗略理解为每 8 小时才产生一笔损益。

实现时不要把本交接文档里的费率永久硬编码为“永远正确”。费率应带 effective date 或由配置/交易所 metadata 提供；历史回测按事件日期选择规则。

特别注意：截至 2026-07-17，官方 Fees 页面已经公告 **2026-08-01 起启用新的自动费率等级**。标准账户 options 仍显示 3/3 bps 和 12.5% premium cap，但 futures/perpetual、VIP 条件、maker/taker 档位及 liquidation fee 等均有调整。接手 Agent 必须按交易日期和账户实际 fee tier 取费率，不能只复制当前常量。

回测和风险至少计入：

- option maker/taker fee 与 price cap；
- delivery fee；
- Perp trading fee；
- Perp funding；
- bid/ask spread；
- size-dependent slippage；
- 部分成交和未成交风险。

## 13. 运维与安全边界

- 修复期保持 `dry_run: true`；
- 不连接主网执行写操作；
- 单元/集成测试优先使用 fake REST；
- 若需要交易所验证，先用 Deribit testnet，并由用户明确授权凭据和操作范围；
- 日志不得输出 API secret；
- 所有 live mutation 需要 idempotency/rebalance id；
- exchange time drift 必须在决策前同步/校验；
- 无法确认 protection、positions、PM 或 available funds 时，对新增风险 fail closed；
- 对平仓/降风险操作提供独立通道，避免 fail-closed 变成“无法减仓”。

## 14. 每阶段统一验证命令

优先使用项目虚拟环境：

```bash
.venv/bin/python -m pytest
.venv/bin/ruff check .
git diff --check
git status --short
```

修改具体模块后先跑窄测试，再跑全套。例如：

```bash
.venv/bin/python -m pytest tests/test_live_execution.py -q
.venv/bin/python -m pytest tests/test_expiry_settlement.py -q
.venv/bin/python -m pytest tests/test_quantity_conservation.py -q
```

若新文件尚未创建，先添加对应测试，不要把“不存在”误报为通过。

每次声称完成一个 Phase 时，报告：

- 实际运行的命令；
- 退出码与测试数量；
- 仍未解决的风险；
- 当前 `git status --short`；
- 哪些 diff 是接手前已有、哪些是本阶段新增。

## 15. 需要用户最终确认但不阻塞 P0 测试建设的决策

以下建议可先作为默认假设写进测试；若产品负责人另有决定，再显式修改配置和文档：

1. 产品继续使用 Deribit BTC inverse options 与 BTC inverse Perpetual。
2. 策略目标同时优化和限制 BTC NAV、USD NAV，不只选一个 numeraire。
3. 默认禁止任何 uncovered short Call。
4. 首版要求所有新 short Put 按数量有有效 long Put wing；不依赖固定百分比 offset。
5. volatile regime 冻结或降低新增 short gamma 风险，而不是扩大至 3×。
6. 先保留 legacy `wheel` 文件/API 名称，内部语义和文档立即改正，之后单独做 rename migration。
7. 历史 delivery price 缺失时默认停止该段正式回测；只有 smoke test 可使用显式标注 proxy。

如果某个选择会显著改变策略风险或产生主网操作，必须停下来向用户确认，不能自行扩大授权。

## 16. 官方资料

实施过程中应重新查阅最新官方文档，确认费率和接口是否变化：

- Deribit Inverse Options：<https://support.deribit.com/hc/en-us/articles/31424939096093-Inverse-Options>
- Deribit Settlement：<https://support.deribit.com/hc/en-us/articles/29734325712413-Settlement>
- Deribit Portfolio Margin：<https://support.deribit.com/hc/en-us/articles/25944756247837-Portfolio-Margin>
- Deribit `private/simulate_portfolio`：<https://docs.deribit.com/api-reference/account-management/private-simulate_portfolio>
- Deribit Fees：<https://support.deribit.com/hc/en-us/articles/25944746248989-Fees>
- Deribit Inverse Perpetual：<https://support.deribit.com/hc/en-us/articles/31424954847133-Inverse-Perpetual>

## 17. 可直接复制给下一位 Agent 的执行提示

```text
你正在接手 /home/linus/Documents/crypto_options_trader。

先完整阅读 docs/AI_AGENT_HANDOFF.md（特别是 §0 进度交接：Phase 0–4 已完成），
再执行 git status --short、git diff --stat、git diff --check，并逐个检查准备修改文件的
现有 diff。当前工作区已有用户的未提交修改，严禁 reset、checkout 或覆盖它们。

目标不是传统 Wheel，而是 BTC inverse synthetic short-vol。Phase 0–4 已完成；从 Phase 5
（策略信号和预算规则：双边 wing、严格 premium 预算、持久 exit policy 等）开始，
不要一次跨多个 Phase，不要连接主网，不要把 synthetic backtest 当作策略有效性证明。

tests/ 下仍有 3 个 xfail(strict=True) 测试刻画 Phase 5 的已知缺陷：完成对应 Phase 后
移除 marker 并确认通过。每完成一个阶段，运行窄测试、全量 pytest、ruff 和
git diff --check；报告命令输出、新增 diff、保留的原有 diff，以及尚未解决的经济风险。
任何 mandatory hedge 未确认时，必须阻止 dependent short；任何 Put/Perp/Call 数量关系
都必须按 lot 守恒；任何到期头寸都必须产生一次且仅一次、带 delivery price 的
settlement ledger event。
```

## 18. 最终完成定义

只有同时满足以下条件，才可以声称这次架构纠偏完成：

- 产品叙事不再把 cash-settled inverse options 当成实物 Wheel；
- Put → Perp → Call 全链路按实际合约数量守恒；
- 所有 short exposure 都有可验证的 matched cover/wing；
- mandatory hedge 的失败不会留下新裸仓；
- 08:00 UTC、周末、迟到数据和重启情况下均正确且幂等结算；
- live state 来自真实 fill/fee/settlement/funding event；
- 风险检查使用组合场景重估，并校验 IM、MM、available funds 和双计价 shock loss；
- volatile regime 不再机械放大新增风险；
- fees、funding、spread、slippage 和 partial fill 进入回测；
- historical walk-forward 结果与 BTC/USD benchmark 一起报告；
- 全套自动测试与 lint 通过，且没有破坏接手前的用户修改。

在这些条件满足前，项目可以继续作为研究和 dry-run 原型，但不应被描述为已验证、可安全主网运行的交易系统。
