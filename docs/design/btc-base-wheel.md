# ADR：BTC 本位 Wheel —— 币 ⇄ USD 轮转（取代「卖裸 Put → 多头 perp → 备兑 Call」）

## Status

accepted（2026-12，理论审查 #2，HANDOFF §0.23）。取代 HANDOFF §2.1 中「卖 Put 被
行权后用 inverse Perpetual 延续方向敞口」的产品叙事；`strategy/lots.py` 的
`SyntheticExposureLot`（多头 perp 合成 BTC lot）整体删除。

## Context

账户以 BTC 计价、以 BTC 结算（Deribit inverse 期权与 inverse perp），业绩口径是
**BTC 数量**。旧实现把 USD 计价的美股 Wheel 原样搬进来：

1. 全币账户卖 inverse Put（无任何覆盖）；
2. Put 到期 ITM → 开 K USD 名义的**多头** perp（模拟「接货」）；
3. 持多头 perp 时以 perp 敞口为 cover 卖 Call，且行权价不得低于 `basis_strike`。

以 BTC 计，这个结构每一步都把风险放大而不是收租：

- **裸 Put 是币本位里唯一的无界负债**：每张到期亏 `(K−S)/S` BTC，S→0 时发散
  （deep-crash-margin-floor.md D-1）。在 USD 账户里「cash-secured put」由现金覆盖；
  BTC 账户没有现金，这个 Put 是裸的。
- **多头 perp 是二倍杠杆**：账户本身已经 100% 持币，再加 1 BTC 多头 perp = 2× BTC
  敞口——美股 Wheel「接货后持股」在这里变成加杠杆。
- **`basis_strike` 卖价下限是沉没成本谬误**：「不得低于接货价卖 Call」在下跌后
  让 Call 卖不出去（或只能卖极远 OTM），perp 多头无退出路径，风险只由 D-7 止损兜底。
- 尾部翼按「有短 Put」买 P 翼，但 BTC 计价下真正需要对冲的一侧由持仓决定，
  不是由期权类型决定。

## Decision

### D-1：Wheel 在 BTC 与 USD 之间轮转，两种「现金」各自覆盖一侧

BTC 本位账户的「另一种资产」是 USD，用**空头** inverse perp 持有（N USD 名义的
空 perp 在 BTC 计价下锁定 N USD 价值）。轮转：

| 阶段 | 持有 | 卖出 | 覆盖 |
|---|---|---|---|
| `CASH` | 全币 | 周 Call | 手上的币（每张 Call 最多亏 `(S−K)/S < 1` BTC） |
| `SHORT_CALL` | 全币 + 短 Call | — | 同上 |
| Call ITM | 以 K 卖出 c BTC → c·K USD | — | 开 c·K USD 空 perp + `UsdLot` |
| `HOLD_USD` | 币 + USD | 周 Put | 持有的 USD（一张 K_p Put 需 K_p USD） |
| `SHORT_PUT` | 币 + USD + 短 Put | — | 同上 |
| Put ITM | 用 c·K_p USD 买回 c BTC | — | 平 c·K_p USD 空 perp |

相位由持仓推导（`strategy/wheel.py::sync_phase`）：perp < 0 → 有周 Put 为
`SHORT_PUT`、否则 `HOLD_USD`；否则有周 Call 为 `SHORT_CALL`、否则 `CASH`。旧
`long_perp` 相位删除，旧状态读入时由 `sync_phase` 重推。

### D-2：现金结算 + perp 转换精确复制实物交割

Call ITM：现金结算付出 `c·(S_T−K)/S_T` BTC，再开 c·K USD 空 perp（入场价 S_T）。
之后任一价格 S 下的 BTC 权益 = `E − c·(S_T−K)/S_T + c·K·(1/S − 1/S_T)·…`，化简后
等于「交出 c BTC、持有 c·K USD」：`E − c + c·K/S`。Put ITM 对称（用 USD 以 K_p
买回）。这是 `tests/test_wheel_settlement_phases.py::PhysicalDeliveryEquivalenceTest`
钉住的恒等式——BTC 本位 Wheel 不是近似，而是 Deribit 现金结算下的精确实现。

### D-3：覆盖由持仓现场推导，不维护分配状态

- Call 可卖张数 = `权益 − 空 perp USD / spot − Σ 已卖 Call 张数`
  （`strategy/lots.py::call_cover_capacity_btc`）；
- Put 可卖 USD = `空 perp USD − Σ 已卖 Put 张数 × 行权价`
  （`put_cover_capacity_usd`），新 Put 张数 = 该值 / K；
- 裸 Put 张数 = 超出 USD 覆盖的部分，USD 先覆盖高行权价（`uncovered_put_contracts`）。

inverse perp 每张固定 10 USD 名义，USD 敞口不随 spot 漂移，账本直接按 USD 记。
旧设计按 BTC 记 lot 的 `matched_short_call_btc`，rally 后 perp 的 BTC 敞口缩水而
分配不变，需要一整套 allocate/release 守恒（审计 L1/L2/A1/A2/E4/F1 的病灶）；现在
容量是纯函数，移除腿即释放，这一类 bug 在结构上不再可能。`UsdLot` 只记录来源
与卖出价（展示用的加权 `basis_strike`），**不约束 Call 行权价**——沉没成本规则删除。

### D-4：裸 Put 默认禁止（`wheel.allow_naked_puts: false`）

Put 只能在 USD 覆盖内卖出。显式打开时裸 Put 只受压力预算约束；到期 ITM 只做
现金结算，**绝不开多头 perp**（`_buy_back_btc_with_usd` 只花结算前已持有的 USD）。
默认运行点测试逐日断言：不持多头 perp、Put 全部有 USD 覆盖、Call 不超过余币
（`tests/test_default_operating_point.py`）。

### D-5：尾部方向按「以 BTC 计亏在哪一侧」选择

`strategy/tail.py::choose_tail_side`：

- 上涨风险（卖出的 Call、持有的 USD）→ Call 翼，张数 = Call 张数 + USD/spot；
- 无界下跌风险（裸 Put、多头 perp）→ Put 翼，张数 = 裸 Put 张数 + 多 perp BTC 敞口；
- 有 USD 覆盖的 Put：崩盘时空 perp 的盈利 `N/S − N/S₀` 抵消 Put 的 `(K−S)/S`，
  亏损有界 → 不需要 Put 翼。

`tail.force_hedge_on_short_put` 保留键名，语义改为「有无界下跌风险时强制建 Put 翼」。

### D-6：风险模型计入 perp，定仓按总压力精确二分

- `delivery_risk_floor_btc` 减去 perp 在 S_min 处的盈亏（与场景网格同一深度），
  夹在 ≥ 0——USD 覆盖的 Put 不再按裸 Put 计 floor；
- `size_short_leg` 改为对组合总压力直接二分（压力对新增张数是凸函数，可行集
  是含 0 的区间，二分即精确解），上限：当前 ≤ new_risk → new_risk；当前在 new_risk
  与紧急线之间 → 当前值（只允许不增加最坏损失的腿——USD 阶段空 perp 的上涨
  情景常已占满预算，有覆盖的 Put 不增加最坏损失，必须能卖出，否则 Wheel 卡在
  USD 阶段换不回币）；超紧急线 → 0。取代 deep-crash-margin-floor.md D-5 的
  「目标探测点平均斜率 + 二分收缩」（旧近似对 span 分量按单腿相加，会把对冲腿
  误判为占预算）；D-5 的 kink 回归测试仍然有效。

### D-7：紧急减仓只做真正降压的动作，且不制造裸 Put

- 买回短腿前先算「移除该腿后的压力」，只买回确实降压的腿（USD 阶段的压力来自
  上涨情景，买回 OTM Put 不降压、白付权利金）；
- 短腿无法再降压时，perp 向 0 二分缩减（两种符号通用；空 perp 缩减 = 提前用 USD
  买回币，lot 按 USD FIFO 消耗）；
- 缩减空 perp 后若有 Put 失去 USD 覆盖，按最低行权价起**部分买回**超额张数
  （`strategy/tail_engine/manager.py::_buy_back_uncovered_puts`），保持 D-4 不变量。

### D-8：实盘冷启动与状态兼容

- `strategy_from_positions`：交易所空 perp → `perp_contracts` + 一个以当前 spot 为
  卖出价的 `UsdLot`；多头 perp 直接拒绝（BTC 本位策略从不持有，diff 会静默平掉）；
- `strategy_from_dict`：旧版合成 BTC lot 记录被丢弃并告警，相位由 `sync_phase` 重推。

## Consequences

正向：

- 无界负债只在显式 `allow_naked_puts` 下存在；默认组合在 S→0 与 S→∞ 两端的 BTC
  亏损都有界（Call ≤ 张数，空 perp ≤ USD/S₀，覆盖 Put 被空 perp 抵消）；
- 被行权后的状态有明确退出路径（对侧期权行权即换回），不再依赖止损；
- 覆盖账本从「有状态守恒」变成纯函数，删除了一整类分配泄漏 bug。

代价与已知限制：

- **USD 阶段以 BTC 计会跑输上涨**：持有 USD 期间 BTC 上涨，账户 BTC 数量相对全币
  持有减少——这是 Wheel 的本质（卖 Call 就是放弃上涨），由 C 翼与权利金部分补偿；
- 空 perp 支付/收取 funding：正 funding（常态）是收入，回测默认 0 是保守假设，
  极端负 funding 时期是成本，需接历史 funding 评估；
- inverse perp 的 BTC 计价 PnL 非线性：空 perp 在暴涨中亏损有界（≤ N/S₀）但
  在暴跌中盈利发散——这正是它能覆盖 Put 的原因，也意味着 USD 阶段对暴跌是净多头
  BTC 价值的（以 USD 计），两种口径的回撤需要分开看（metrics 双计价）；
- 默认参数下 Call 行权后才进入 USD 阶段，合成 90 天路径上换仓次数很少（0–1 次），
  Put 侧逻辑主要由单元与不变量测试覆盖，真实频率需在历史数据上确认。

## Alternatives considered

1. **保留旧 Wheel，只给裸 Put 加更厚的保护翼**：被否。保护翼是额外成本，而且
   多头 perp 的 2× 敞口与沉没成本卖价规则仍在；问题在结构，不在保护力度。
2. **只卖 Call（covered call only）**：被否。Call 行权后账户卖出了币，若不把 USD
   换回来，账户会逐步变成 USD 本位；对侧的 Put 就是币本位下的「接回」机制。
3. **USD 用稳定币现货持有**：被否。Deribit BTC 子账户内无法同时以 USDC 现货覆盖
   inverse Put 的 BTC 负债；空 inverse perp 在同一保证金池内对冲，且与期权同币种结算。
4. **按 BTC 记 USD lot（沿用旧 lot 结构）**：被否（D-3）：BTC 计的 lot 随 spot 漂移，
   需要分配与释放守恒；USD 计账在 inverse perp 上是精确且不漂移的。

## Links

- HANDOFF §0.23（理论/数学审查 #1–#8 全部修复）；
- `strategy/lots.py`、`strategy/wheel.py`、`strategy/wheel_lifecycle.py`、
  `strategy/tail.py`、`strategy/tail_engine/{lifecycle,manager,state}.py`、
  `models/margin.py`、`execution/strategy_state.py`；
- 相关 ADR：`deep-crash-margin-floor.md`（D-5 被本 ADR D-6 取代，D-7 被本 ADR D-7 扩展）；
- 回归测试：`tests/test_wheel_settlement_phases.py`、`tests/test_call_cover_capacity.py`、
  `tests/test_quantity_conservation.py`、`tests/test_default_operating_point.py`、
  `tests/test_short_vol_risk_invariants.py`、`tests/test_live_state_reconciliation.py`。
