# ADR：models/margin.py 的深崩保证金下限 —— delivery-risk floor 与 1/S 发散

## Status

accepted

## Context

组合保证金估算 `estimate_portfolio_mm = max(span_lite, scenario_shock_loss,
delivery_risk_floor)` 三个分量各堵一类低估：

- `span_lite`：mark × 压力乘数的标记近似（不看到期 payoff）；
- `scenario_shock_loss_btc`：有限 spot 场景网格（`DEFAULT_SPOT_SHOCKS`）上的
  到期 BTC 冲击损失；
- `delivery_risk_floor_btc`：本 ADR 的主角——闭式补上网格截断不到的
  S→0 发散尾部。

sizing（`size_short_leg`）与实盘门控（`run_trade._projected_margin_allowed`）
都消费这个 max，所以任何一分量被低估都直接放大可开张数。审计（2026-08，
P0-1 及其对抗复审）发现前两个分量在深崩里同时失守。

## Decision

### D-1：正视 inverse 短 Put 的 BTC 负债按 1/S 发散

Deribit BTC 期权是 inverse 现金结算：到期 ITM Put 的 BTC 负债是
`(K − S)/S`（USD 价差除以结算价），不是 USD 视角的 `K − S`。当 `S → 0`：

```text
裸 short put：      (K − S)/S → ∞
put spread (K, L)： (K − L)/S → ∞     （USD 损失被 width 封顶，BTC 负债仍发散）
```

「spread 限定了最大 USD 损失，所以账户里的 BTC 足以 cash-secure」——这个
直觉在 USD 计价下成立、在 BTC 计价下**不成立**（交接文档 §6 P0-1 的核心）。
抵押品本身（BTC）在崩盘里同步贬值，负债（BTC 数量）同步膨胀，二者相向而行。

### D-2：场景网格加深（−0.75/−0.90）但不追到 S→0

`DEFAULT_SPOT_SHOCKS` 从最深 −0.60 扩到 −0.75/−0.90。修复前：spot 100k、
short 90k + long 50k tail，−60% 网格估算 1.0 BTC，而 −75% 真实净负债 1.6、
−80% 达 2.0——深崩 MM 低估 ≥2 倍，定仓与 force-reduce 门控全部超配。

对抗推理：为什么不停在 −0.90、或者继续加 −0.95、−0.99……直到「足够深」？
因为**有限网格永远输给无穷发散**：任何 `S_min > 0` 都截断 `1/S` 的上确界，
`qty·K/S_min` 随网格加深单调增长但永不收敛——想要不发散就必须把网格推到
S=0 本身，而 S=0 处 payoff 表达式奇异（除零）。网格密度是连续谱，没有
「足够」的停机点；把正确性押在网格选择上就是把正确性押在一个无法论证的
常数上。所以网格加深只作为**场景分辨率**的改进（让 −80% 这类「深但不奇点」
的区域有采样），正确性交给 D-3 的闭式下限兜底。

### D-3：闭式 delivery-risk floor 独立于场景网格

`delivery_risk_floor_btc` 完全不看 `spot_shocks` 采样点，直接算深崩上界的
闭式表达（与 Deribit PM 的 Minimum Delivery Risk 同构——它同样独立于
场景网格存在）：

- **无覆盖 short put**：`sup_{S→0} K/S` 无界，按该腿自身在场景最深点
  `S_min = spot×(1+min(shocks))` 的发散负债 `qty×K/S_min` 计入；
- **被更低行权价 long put 覆盖的部分**：净负债
  `covered×(K_s−S)/S − covered×(K_l−S)/S = covered×(K_s−K_l)/S` 关于 S
  递减，上确界在 S_min 取得，即 `covered×width/S_min`；
- 覆盖判定与 scenario 路径一致：long 须不早于 short 到期（`expiry_date`
  守卫），更高行权价的 long put 不构成覆盖。

关键子决策——**uncovered 腿不加 equity 截断**：截断会让「已超仓组合」与
「贴边组合」算出同一个封顶 floor，`force-reduce` 靠边际差分（减一张降多少
MM）决定减哪条腿，封顶后差分为零 → **仓位减不下去**。裸腿就该按发散负债
计入；equity 量级的约束由 headroom/cap 侧的 `mm_headroom_btc` 承担，
两层职责不混。

对抗推理：为什么 floor 必须是独立函数而不是「在 scenario 循环里多加一个
S→0 特殊场景」？三个理由：

1. **奇点不可采样**：scenario 循环的 payoff 函数在 S=0 处除零，加场景要么
   破坏所有腿的通用计算路径，要么在循环里长出特判——那就是把独立函数内联
   进循环，可读性与可测性都更差；
2. **语义不同**：scenario_shock 是「在给定冲击下组合损失多少」的**测量**，
   floor 是「该结构在 S→0 时的负债上确界」的**解析界**。测量可以随网格加密
   改变，解析界不能——把它藏进测量会让人误以为加密网格就能逼近它（不能，
   见 D-2）；
3. **对账需要**：`test_estimate_portfolio_mm_returns_floor_when_floor_dominates`
   构造 floor 严格主导的组合（K=10.5k 贴近 S_min：shock 仅 0.05，floor 1.05），
   钉死 `estimate_portfolio_mm` 的 max 确实含 floor 分量——独立函数让「三者
   各自多少、max 取了谁」可独立断言。

### D-4：覆盖配对按 width 降序贪心

`delivery_risk_floor_btc` 把 short/long put 按 (strike, expiry) 聚合后，
枚举所有合法配对（long 更低行权价 + 不早到期），按 `width = K_s − K_l`
**降序**排序，贪心分配覆盖额度：`covered = min(s_rem, l_rem)`，
`floor += covered×width/S_min`。

对抗推理：cover 对 short 是**无差别的 1:1 张数抵扣**——1 张 long put 抵 1 张
short put 的 1 张负债，但抵掉多少 BTC 负债取决于配对 width
（`covered×width/S_min`）。攻击者问：贪心按 width 降序会不会把 long 额度
错配给「看起来宽但组合上不划算」的配对？

推导：floor 是各配对项之和，每项 `covered×width/S_min` 线性于
`(covered, width)` 二元组。long 额度 L 固定，把它用在 width 更大的配对上，
每张抵扣产生更大的 floor 增量。所以「下界最紧（最保守）的合法分配」恰好是
把有限额度用在 width 最大的配对上——贪心在这里不只是启发式，而是
exchange argument 下可证的精确解：若最优解把某张 long 配给窄配对 w1 而
存在更宽的可行配对 w2 > w1，交换二者后 floor 只增不减，仍合法。取保守
方向（floor 越大 → headroom 越小 → sizing 越紧），贪心给出的是所有合法
覆盖分配中 floor 的**最大值**，正是风险度量想要的那个。

（span 路径的 `available_tail_contracts` 顺序分配是另一处 cover 匹配，
在 `estimate_span_lite_mm` 内按 leg 顺序消耗 tail 额度——两处语义不同：
span 是逐腿计价，floor 是全局配对。）

### D-5：sizing 必须跨过 cover 耗尽的 kink（P0-1 对抗复审回归）

**历史 bug：P0-1 cover-exhaustion kink 回归**。`delivery_risk_floor_btc`
落地后，对抗复审发现 `size_short_leg` 的新回归：

- 场景：wing 0.1 张（tail_contracts=0.1）+ short 95k 目标 1.0 张；
- floor 关于 short 张数 `q` 是**分段线性**：`q ≤ 0.1` 落在 covered 段
  （斜率 `width/S_min`），`q > 0.1` 后 cover 耗尽、进入 uncovered 段
  （斜率 `K/S_min`，陡得多）——**kink 在 cover 耗尽处**；
- 旧采样：`unit_shock` 按 `min_contracts`（0.1 张）粒度采样平均斜率，
  `[0, 0.1]` 区间恰好全落在 covered 段 → 只测到平缓斜率 → 放行 0.2 张；
- 实际：0.2 张里 0.1 张走 covered 斜率、0.1 张走 uncovered 斜率，组合真实
  MM 超出 new_risk 上限 **10 倍**。

修复是三层递进：

1. **平均斜率以目标张数为探测点**：`probe = max(target, min_contracts)`，
   斜率取「当前 → 目标张数」区间上的平均，而不是 min_contracts 粒度的
   局部斜率——kink 若在区间内，平均斜率至少部分反映陡段；
2. **凸性二分收缩**：max/shock/floor 含 `max(·, 0)` 截断与分段线性，斜率沿
   加仓路径**递增**，平均斜率仍可能高估可开数量。二分搜索「开仓后总 MM ≤
   cap」的最大可行张数（64 轮，精度对齐 min_contracts 的 1%——过粗的
   步进会把「恰好可行」的 size 截到 0）；
3. **门控承诺由不等式保证**：回归测试
   `test_sizing_respects_cover_exhaustion_kink` 断言「开仓后总 MM ≤ 上限」
   本身，而非断言某个 size 数值——钉住的是不变量而不是实现细节。

对抗推理的普适教训：**给凸风险度量定价时，任何固定粒度的采样点都可能
恰好落在拐点的一侧**。采样点选择（min_contracts vs target）本身就是一条
隐藏的风险假设，必须显式化为「以目标为探测点 + 事后收缩验证」的双保险。
另一个方向的回归（`test_sizing_does_not_starve_adequately_covered_leg`）
钉住 cover 充足时定仓不被 floor 饿死——保守化不能滑向全拒绝。

顺带钉死 `estimate_portfolio_mm` 的接线（`test_sizing_gate_blocks_oversized_short`：
10% 上限下无 tail 的 90k short put 定仓 ≤ 0.35 张），防止未来重构让 floor
从 max 里掉队。

## Consequences

正向：

- inverse 短 Put 的 1/S 发散在 sizing、实盘 MM 闸门（D5 的 fail-closed 下界，
  见 live-execution-path.md）、force-reduce 边际差分三条路径上都被封住；
- 网格深度不再是正确性参数——网格只管场景分辨率，正确性由闭式 floor 兜底；
- 覆盖贪心有可证的最优性（保守方向的精确解），不是拍脑袋的启发式。

代价与已知限制：

- floor 按 `K/S_min` 计价在「spot 已深崩后的再决策」场景会给出极大的
  MM——这是特性（负债真的发散）但会让 force-reduce 倾向于优先砍 put 腿；
- 贪心配对假设 long put 之间可互换（同 (strike, expiry) 聚合），跨 expiry
  的组合配对由到期守卫保证合法性，但未对「保留更远到期 long 应对后续
  rollover」做组合优化；
- `span_lite` 对多头腿已不计 MM（审计 C1），但 floor 只覆盖 put 侧的
  delivery 风险；call 侧深崩（S→∞）在 inverse 计价下不发散（USD 损失
  有限、BTC 计价反而缩小），无需对称 floor——这是 inverse 结构的数学
  事实，不是遗漏。

## Alternatives considered

1. **无限加深场景网格**（−0.95/−0.99/…）：被否（D-2）：有限网格对 1/S
   发散没有停机点；每加一档都只是把低估倍数从 N 降到 N−ε。
2. **对 uncovered 腿 floor 加 equity 截断**：被否（D-3）：封顶后已超仓与
   贴边组合同值，force-reduce 边际差分失效；equity 约束交给 headroom 侧。
3. **floor 内联进 scenario 循环（S→0 特殊场景）**：被否（D-3）：奇点不可
   采样，且混淆「测量」与「解析界」两种语义。
4. **覆盖配对按 short 行权价降序 / long 剩余量降序等其他贪心**：被否（D-4）：
   exchange argument 下 width 降序才最大化 floor（最保守合法下界），
   其他序会系统性给出偏松的下界。
5. **sizing 用 min_contracts 粒度采样 + 安全系数放大**：被否（D-5）：安全
   系数是另一个拍脑袋常数，且 kink 位置随 tail 张数变化，固定系数无法
   覆盖所有配置；「目标探测点 + 二分收缩」对任意 kink 位置都成立。
6. **`covered_put_spread_factor` 打折（旧方案）**：已废弃：两个 short put
   同为 +delta、不互为对冲，「价差备兑」打折会把保证金低估约 18 倍；
   字段仅为 account.yaml 向后兼容保留。

## Links

- `0d423a1` / `685962c` — phase 0–4：scenario_shock_loss_btc 进场、
  DEFAULT_SPOT_SHOCKS 初版
- `38bee9b` — C1：多头期权不计 MM（资产误计为负债的修正）
- `47919ba` — P0-1 本体：DEFAULT_SPOT_SHOCKS 扩到 −0.75/−0.90、
  `delivery_risk_floor_btc` 闭式下限、`estimate_portfolio_mm` 三分量 max、
  `size_short_leg` 目标探测点 + 凸性二分收缩（cover-exhaustion kink 回归修复）
- `323aec8` — D5：实盘 MM 闸门对非空组合 `<=0` fail-closed（floor 的下游
  消费者）
- `2369580` / `a603f6c` — span 压力乘数分母改 |δ|（put/call 对称），
  floor 之外的另一条低估修复
- 相关 ADR：`live-execution-path.md`（MM 闸门 fail-closed）、
  `phase-b-barrier.md`
- 回归测试：`tests/test_theory_fixes.py`（DeepCrashMarginFloorTest 9 例 +
  kink 2 例）、`tests/test_wheel_strategy.py`（floor 进入定仓）、
  `tests/test_executor_settlement_paths.py（按行为拆分）`（MM 闸门下界）
