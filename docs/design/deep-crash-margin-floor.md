# ADR：models/margin.py 的深崩保证金下限 —— delivery-risk floor 与 1/S 发散

## Status

accepted；2026-12 由 D-6（持有期崩盘深度 + 预算语义）与 D-7（perp 紧急缩减）修订；
2026-12 理论审查 #2 后 D-5 的定仓算法被 `btc-base-wheel.md` D-6（对组合总压力精确二分）
取代，floor 计入 perp 盈亏，D-7 扩展为两种 perp 符号 + 缩减后买回失覆盖 Put。
D-2/D-3 中「固定 −90% 网格 `DEFAULT_SPOT_SHOCKS`」与「未覆盖腿 `qty×K/S_min`」两处
已被取代（`DEFAULT_SPOT_SHOCKS` 已删除），其余推理（1/S 发散、floor 独立于网格、
width 降序贪心、kink 二分）不变。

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
3. **对账需要**：`test_estimate_portfolio_mm_wires_delivery_floor`（把 floor
   替换成远大于 span/shock 的值，返回值必须等于它）与
   `test_floor_dominates_when_long_put_cannot_pair`（更高行权价 long put：场景网格
   按净 payoff 给满额对冲、floor 只认低行权价 1:1 配对 → floor 主导）钉死
   `estimate_portfolio_mm` 的 max 确实含 floor 分量——独立函数让「三者各自多少、
   max 取了谁」可独立断言。（2026-12 前的版本构造 K=10.5k 贴近固定 −90% 的 S_min；
   D-6 之后 S_min 随期限变化，改为上述两个不依赖具体深度的构造。）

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

> **2026-12 已被取代**：`size_short_leg` 现对组合总压力直接二分（压力对新增张数凸 →
> 可行集为含 0 的区间 → 二分是精确解），见 `btc-base-wheel.md` D-6。下文保留作为
> kink 回归的历史推理；`test_sizing_respects_cover_exhaustion_kink` 仍钉住不变量。

**历史 bug：P0-1 cover-exhaustion kink 回归**。`delivery_risk_floor_btc`
落地后，对抗复审发现 `size_short_leg` 的新回归：

- 场景：wing 0.1 张（tail_contracts=0.1）+ short 95k 目标 1.0 张；
- floor 关于 short 张数 `q` 是**分段线性**：`q ≤ 0.1` 落在 covered 段
  （斜率 `width/S_min`），`q > 0.1` 后 cover 耗尽、进入 uncovered 段
  （斜率 `(K−S_min)/S_min`〔D-6 前为 `K/S_min`〕，陡得多）——**kink 在 cover 耗尽处**；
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
默认 35% 压力预算下无 tail 的 21 天 90k short put 定仓 ≤ 0.35 张；D-6 之后 kink
用例断言「越过 cover 拐点、开仓后 ≤ 上限、再加一档即越界」），防止未来重构让
floor 从 max 里掉队。

### D-6（2026-12 硬伤审查 #1）：崩盘深度按持有期缩放，本地风险数字是「压力损失预算」

**问题。** 固定 −90% 计价点对任何期限一视同仁：7 天 25Δ 周 Put（K≈0.93S）按
`K/S_min` 计 ~9.4 BTC/张，而 `new_risk_limit_calm` 只有 0.10 × 1 BTC。90 天合成
回测 0 笔交易；尾部只能用权利金池买、而没有尾部就卖不出 Put——鸡生蛋死锁。
系统在默认配置下是惰性的，而全部测试都把预算覆盖成 ≥1.0，从未发现。

**决策。**

1. **深度 = 持有期 k-sigma 下跌**：`d = clamp(1 − exp(−k·σ·√T), crash_min_shock,
   crash_max_shock)`，`k = stress_sigmas = 5`、`σ = max(stress_vol_floor = 80%, 腿 mark_iv)`、
   `T` = 该短腿剩余期限（≥1 天）；组合取各腿最深者（所有腿在同一 spot 情景下
   联合计价）。7 天 ≈ −42.5%（≈ 2020-03 / 2021-05 的周度最大跌幅）、30 天 ≈ −67%、
   1–3 天落在 −30% 跳空下限、长期限封顶 −90%。无短期权（纯 perp / 纯 wing）时
   按 `stress_horizon_days = 7`。场景网格 `stress_spot_shocks` 以 `(−d, −0.75d,
   −0.5d, −0.25d, 0, +0.25r, +0.5r, +r)` 生成，最深点与 floor 的 `S_min` 对齐。
2. **floor 未覆盖腿按真实负债** `qty×(K − S_min)/S_min`：旧 `K/S_min` 恒多 1 BTC/张；
   −90% 时只高估 ~11%，持有期深度（−30%~−60%）下高估 100%~200%。D-3 的「不加
   equity 截断」与「force-reduce 边际差分」论证不变。
3. **预算是风险偏好，不是保证金率**：`new_risk_limit_calm 0.35` /
   `volatile 0.20` / `emergency_reduce_limit 0.75` 读作「持仓期内一次 5σ 级崩盘
   最多亏 X% 权益」。交易所保证金可行性**另行**校验：实盘闸门用 Deribit
   `simulate_portfolio` 的维持保证金对 `exchange_mm_limit = 0.50`（见
   live-execution-path.md D-5）。旧闸门把两者按「分歧 > `pm_divergence_tolerance`
   取 max」合成一个数——量纲不同，分歧恒超容差，交易所数字从未参与决策；
   该键降为 legacy。
4. **每腿目标名义随权益缩放**：`leg_notional_pct`（default.yaml 1.0）× 定仓权益；
   旧绝对 `contracts_per_leg` 让 100 BTC 账户也只卖 1 张。定仓权益在研究路径
   由 NavTracker 写入 `dynamic_equity_btc`（硬伤 #9）。

**对抗推理。** 「深度变浅 = 放松风控」？不是：旧 −90% 对 7 天腿是把 1 年一遇的
尾部压在 1 周的持仓上，结果不是「更安全」而是「不交易」，风控在这里退化成
关机开关；而真正的尾部仍由三处兜住——(a) 30 天以上的腿/翼自动加深到 −67%~−90%；
(b) 高 IV（σ>80%）时深度随 IV 加深；(c) emergency 线 + D-7 的止损在持仓期内
价格继续走坏时把压力拉回线内。想回到旧口径：`crash_min_shock = crash_max_shock = 0.9`
（`tests/test_theory_fixes.py::DeepCrashMarginFloorTest::test_legacy_fixed_depth_is_reproducible`）。

### D-7（2026-12 硬伤审查 #2）：perp-only 组合超紧急线时缩减 perp

> **2026-12 理论审查 #2 更新**：BTC 本位下 perp 是空头（持 USD），本节的「Put 行权
> 转多头 perp」路径已删除；缩减逻辑对两种符号通用，lot 按 USD FIFO 消耗，缩减空
> perp 后买回失去 USD 覆盖的 Put（`btc-base-wheel.md` D-7）。

默认运行点端到端测试（`tests/test_default_operating_point.py`）发现：Put 被行权
转为多头 perp 后，小额尾部翼到期、溢价池为负无法滚动，裸 perp 在续跌中压力
损失升到 ~100% 权益；而 force-reduce 只会买回短期权，对 perp-only 组合什么都
不做——`emergency_reduce_limit` 形同虚设。

决策：strict 模式下短腿全部买回后若仍超紧急线，`_force_reduce_perp` 二分出
「保留张数上限」、只平超出部分（不一刀清仓），lot 合成敞口按 BTC 名义同步缩减
（复用 ITM Call 平 perp 的 `reduce_lots_on_itm_call` 口径），perp 归零时关闭全部 lot。
动作为 `PERP_REBALANCE`（`is_opening_risk = False`，RiskManager 放行）。这是止损：
它在下跌中兑现亏损——代价已知，但不兑现意味着风险预算对 Wheel 被行权后的
主要风险（多头 BTC 敞口）不设上限。

## Consequences

正向：

- inverse 短 Put 的 1/S 发散在 sizing、实盘 MM 闸门（D5 的 fail-closed 下界，
  见 live-execution-path.md）、force-reduce 边际差分三条路径上都被封住；
- 网格深度不再是正确性参数——网格只管场景分辨率，正确性由闭式 floor 兜底；
- 覆盖贪心有可证的最优性（保守方向的精确解），不是拍脑袋的启发式。

代价与已知限制：

- floor 在「spot 已深崩后的再决策」场景仍会给出很大的压力损失——这是特性
  （负债真的随 1/S 放大）但会让 force-reduce 倾向于优先砍 put 腿；
- 持有期深度（D-6）依赖 `stress_sigmas` / `stress_vol_floor` 两个风险偏好常数：
  它们不是「被证明正确」的数字，而是显式、可调、有历史锚点（BTC 周度最大
  跌幅）的选择；D-7 的 perp 止损在趋势性下跌中会兑现亏损；
- 贪心配对假设 long put 之间可互换（同 (strike, expiry) 聚合），跨 expiry
  的组合配对由到期守卫保证合法性，但未对「保留更远到期 long 应对后续
  rollover」做组合优化；
- floor 计入 perp 在 S_min 处的盈亏（`perp_contracts` / `spec` 参数，与场景网格
  同一深度）：空 perp（持 USD）覆盖的 Put 不再按裸 Put 计 floor（btc-base-wheel D-6）；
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
- 2026-12 硬伤审查 #1/#2（HANDOFF §0.22）：D-6 持有期崩盘深度 / 真实负债 floor /
  预算语义 / 权益缩放定仓，D-7 perp 紧急缩减
- 相关 ADR：`live-execution-path.md`（MM 闸门 fail-closed）、
  `phase-b-barrier.md`
- 回归测试：`tests/test_theory_fixes.py`（DeepCrashMarginFloorTest 9 例 +
  kink 2 例）、`tests/test_wheel_strategy.py`（floor 进入定仓）、
  `tests/test_executor_settlement_paths.py（按行为拆分）`（MM 闸门下界）
