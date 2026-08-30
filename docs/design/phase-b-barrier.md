# ADR：deribit/executor.py 的 Phase B 屏障 —— mandatory hedge 未确认不得开短腿

## Status

accepted

## Context

一次 rebalance 把 `current_positions` 推向 `target_positions`，期间会同时存在
性质完全相反的订单：买保护（long put wing）、卖短腿（short put/call）、平旧仓。
如果执行顺序和失败语义不对，**保护腿失败后短腿照常成交**，把一个「价差组合」
变成「裸卖」——这正是交接文档 §6 P0-3 用 fake REST 复现出的真实行为：

```text
result_executed=False
tail_position=0.0          # 保护买单失败
short_position=-1.0        # 短腿照样成交了
orders_attempted=BTC-25SEP26-60000-P,BTC-24JUL26-90000-P
```

事后把状态标成 `partial` 不能撤销已经产生的裸风险。为此 `executor.py` 把订单
循环拆成四个 phase，并用两道互补的屏障封堵「保护缺失 + 短腿在场」的组合。

```
Phase A  平已有短腿 / 降风险（reduce_only buy）      无屏障，失败 continue
Phase B  买所有 mandatory hedge（新开/加仓 long）    ← 本 ADR 的屏障
Phase C  卖不再需要的旧 long hedge（reduce_only sell） 受 B 屏障约束
Phase D  开新短腿 / 新增方向风险                      受 B 屏障约束
```

屏障有两道，覆盖失败可能被发现的两个时刻：

1. **计划期屏障**（`_apply_hedge_dependency_gate`）：mandatory hedge 因
   `min_order_value` / 无报价 / 数量 < 最小张数而**根本进不了订单列表**时，
   直接把 Phase D dependent shorts 从计划里移除（`unexecutable_instruments` /
   `blocked_dependents`）；
2. **执行期屏障**（`_execute_orders` 的 `hedge_barrier_ok`）：hedge 订单已提交
   但失败 / 部分成交 / 未确认时，运行时阻止后续 Phase C/D 腿。

## Decision

### D-1：mandatory hedge 失败必须阻止后续短腿（Phase B 屏障）

`_execute_orders` 以 `hedge_barrier_ok = True` 起步；任何 Phase B 订单
遇到以下三种结局之一就置 False，此后所有 C/D 腿只登记 `blocked_dependents`
并计失败，**不再发单**：

- `TransientError`：提交侧瞬时错误，订单可能已落地但未拿到确认——先
  `reconcile_after_transient` 按 label 取消可能落地的挂单，再翻屏障；
- `OrderNotConfirmed`：限价超时/轮询失败后已干净取消——契约满足，但保护
  没到手，同样翻屏障；
- `RuntimeError`：硬失败。翻屏障，并且因为 open 腿 break（见 D-3）。

对抗推理：攻击者的问题是「Phase B 只成交了 40%，短腿按 40% 缩量开不行吗？」
——理论上可行，但要求执行器对「每张短腿对应哪几张保护」有精确到张的依赖图
（`depends_on`），而当前订单模型只有 phase 标签。在依赖图落地之前，**按已确认
保护数量等比缩放短腿**和**全开短腿**之间没有保守的中间态：任何放行都要靠
运行时重查仓位来验证，而验证失败的窗口里裸短腿已经成交。所以首版规则取最严：
部分成交 = 未确认 = 阻止全部 dependent shorts（`partial_hedge: True` 记录在
案，供 partial 状态与人工复盘）。

这与 P0-3 修改要求的 barrier 规则一致：「Phase B 任一 mandatory hedge 失败、
被取消、低于最小下单额、部分成交不足或状态不确定，必须阻止 Phase C/D」。

### D-2：部分成交视为未确认

`filled_amount + 1e-9 < order.amount` 即翻屏障；成交回报**缺 `filled_amount`
字段按 0.0 处理**，绝不默认成请求全量。

对抗推理：这是审计第八轮 A5（Critical）的教训。Deribit 的 order 对象并不
保证携带 `filled_amount`；旧代码把「字段缺失」当「全部成交」，于是：

- 屏障以为保护到位 → `hedge_barrier_ok` 保持 True；
- dependent shorts 照常开出；
- 事后 `positions_match` 才发现仓位不齐，但裸短腿已经在场。

「字段缺失」与「字段为零」在信息论上等价：都是**没有证据表明保护已到位**。
在 fail-closed 语义下二者必须同样对待。`+1e-9` 的容差只吸收浮点序列化残渣
（与 P0-2 的 `round(amount, 8)` 序列化呼应），不给「少成交 0.001 张也算
确认」留口子。

### D-3：减仓腿失败 `continue`、开新仓腿失败 `break`

`RuntimeError` 分支按 `order.reduce_only` 分流：

```python
if order.reduce_only:
    continue    # 其余减仓腿照常尝试
break           # 开新仓腿失败，中止本轮后续订单
```

对抗推理（审计 P1-6）：旧代码对一切 `RuntimeError` 一律 break，攻击者构造
「三条减仓腿，第一条 ApiError」的场景：

- 减仓腿之间**互相独立**——平 A 腿不依赖 B 腿的结果；
- 每条都在降风险——break 掉的 C、D 两条腿原本能把组合风险降下来；
- 结果账户停在比「继续执行」更高的风险状态，且没有自动恢复机制。

break 的正当性论证只对**开新仓腿**成立：后续新仓可能建立在失败订单的隐含
前提上（例如 lot 的 perp 已建立、期权腿失败 → Call 开出即裸卖）。前提损坏时
继续开仓是错上加错；前提损坏时继续**平仓**只是少赚一次减少风险的机会。
所以语义按「这一腿的失败破坏了什么」划分，而不是按异常类型一刀切。

注意 `TransientError` / `OrderNotConfirmed` 仍然 `continue`（含 Phase B 翻屏障
逻辑）：这两类异常已经满足「成交或取消」契约——订单的终态是确定的（没成交），
不破坏后续腿的前提，只是该腿本身缺失。只有状态未知的 `RuntimeError` 才触发
break 分流。

### D-4：计划期就排除不可执行的保护（pre-flight gate）

`_apply_hedge_dependency_gate` 在**下单之前**运行：`_required_phase_b_instruments`
算出所有需要新开/加仓 long 的合约，与计划里实际的 Phase B 订单集合求差，
差集即 `unexecutable`。任何 unexecutable 存在时，全部 Phase D 订单被移出计划。

对抗推理：便宜的保护腿（深度 OTM put，名义 < `min_order_value` 配置门槛）
是「静默失败」的高发区——不报错、不下单、消息里只有一行 skip。如果这个
判断推迟到执行期，屏障虽然也能挡住短腿，但会浪费一轮「先平后不开」的
半程调仓；更糟的是消息容易被当作噪声略过。计划期就把「mandatory hedge
不可执行」升级为 `planning_errors`，`RebalanceResult` 显式携带
`unexecutable_instruments` / `blocked_dependents`，调用方（与运维）在
下单前就能看到「这轮短腿被挡是因为保护腿进不了场」。

### 历史 bug：P1-6 的对抗推理

**编号 P1-6（Medium，47919ba 修复）**。场景回放：

- 目标：把两条 short put（-0.5 与 -0.3）都平到 0（两条 reduce_only buy，
  均为 Phase A）；
- 注入：第一条 buy 抛 `ApiError(code=10001 rejected)`；
- 旧行为：`except RuntimeError → failures+=1 → break`，第二条 buy 直接跳过；
- 后果：账户只平了一半，剩余 -0.3 张裸 put 留在场内。此时策略层认为目标
  已推进（desired=0），下一轮 `positions_match` 才会报不一致——中间隔着一
  整个决策周期，期间行情下跌则风险敞口完整暴露。

对抗的关键一步是区分「异常的确定性」与「异常的可恢复性」：break 的隐含假设
是「订单提交通道坏了，后续提交也会失败」。但 ApiError(rejected) 是**单腿**
被拒（价格、保证金、reduce_only 冲突），不是通道级故障——同轮第二条腿完全
可能成功。通道级故障（AuthError / 连续 5xx）会自然地在后续腿重复抛出，
continue 不会把坏通道变成好结果，只会多试一次降风险的单。**不对称收益**：
continue 的最坏情形是多一次注定失败的请求；break 的最坏情形是漏掉一次
本可成功的降风险。修复后 `ReduceLegsContinueOnApiErrorTest` /
`test_p1_6_reduce_legs_continue_on_api_error` 钉死「两条减仓腿都必须被尝试」。

## Consequences

正向：

- 「保护缺失 + 短腿在场」组合在计划期与执行期两道屏障下都不可达；
- 减仓路径具备尽力而为语义：单腿被拒不连累其余减仓；
- `RebalanceResult.planning_errors` / `unexecutable_instruments` /
  `blocked_dependents` 让「为什么短腿没开」在任何一轮都可解释。

代价与已知限制：

- 部分 hedge 成交时短腿**全部**被阻止（而非按比例缩量）——保守但可能错过
  当轮全部权利金收入；精确缩量需要 per-order `depends_on` 依赖图（P0-3 的
  完整形态，未落地）；
- 屏障只覆盖 Phase B→C/D 方向；Phase A 失败不阻止 Phase B（买保护永远安全，
  这是特性不是缺陷：多付权利金优于裸奔）；
- C/D 腿被屏障阻止后计入 `failures`，`execute_rebalance` 返回 `executed=False`，
  `run_trade` 落 partial 状态并 `return 1`——不会静默把半成品当成功。

## Alternatives considered

1. **按已确认保护数量缩放短腿**（40% hedge → 40% short）：被否（首版）：
   需要订单级依赖图与运行时重查验证；验证窗口内裸短腿可能已成交。留作
   P0-3 完整执行依赖图的后续演进。
2. **部分成交的 hedge 事后补单**：被否：补单本身可能再次部分成交，递归无
   终止保证；且补单窗口内短腿已被屏障阻止，交给下一轮决策统一处理更可控。
3. **`filled_amount` 缺失时重查一次 order state 再判定**：被否：轮询已含
   重试；终态响应仍缺字段时同样无信息。0 处理 + 屏障是最小确定语义。
4. **对一切 RuntimeError 一律 continue**（与旧代码的「一律 break」对称的
   另一个极端）：被否：开新仓腿的前提可能已被破坏（见 D-3 的 lot/Call
   例子），continue 会把错误前提扩散到更多腿。
5. **依赖 `positions_match` 终检兜底**（不设运行时屏障）：被否：终检只能
   **发现**裸短腿，不能**阻止**；发现时风险已经产生。屏障的意义就是把
   检查前移到不可逆动作之前。

## Links

- `0d423a1` / `685962c` — phase 0–4：引入 A/B/C/D phase、`hedge_barrier_ok`、
  部分成交视为未确认、计划期依赖门控
- `680b3fc` — A5：缺 `filled_amount` 按 0 处理（屏障失效根因修复）
- `323aec8` — D4：取消前部分成交进 confirmed_orders（屏障记录面补全）
- `47919ba` — P1-6：reduce_only 腿 continue / open 腿 break
- `0197481` — 删除测试注入用 ghost 属性；`_execute_orders` 可独立测试
- 相关 ADR：`live-execution-path.md`（fail-closed 总纲、期权先于 Perp）、
  `deep-crash-margin-floor.md`
- 回归测试：`tests/test_execution_dependencies.py`（P0-3 屏障三态：
  TransientError / min_order_value / 部分成交）、`tests/test_p1_execution_path.py`
  （P1-6；原复核文件 test_p1_second_pass.py 已删——严格重复，见审计 #17）
