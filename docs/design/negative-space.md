# Negative Space

> 本页回答「什么时候不该用这个系统」。正面能力见 `docs/PROJECT_GUIDE.md`；
> 这里只写边界：不适合的场景、会失效的假设、以及移植要动的地方。
> 定位一句话：**Deribit BTC inverse 期权 + 币本位永续、日频决策、单标的、
> 单交易所的短波动收租系统**——离开这个组合体，下面的每一节都在告诉你
> 哪里会坏。

## What this system is not

| 不适合的场景 | 为什么（对应代码事实） |
|--------------|------------------------|
| **高频 / 日内择时** | 决策节奏被硬编码为「每 UTC 日一次」：`wheel.decision_hour_utc: 9`（08:00 UTC 交割之后）、`execution.one_decision_per_day: true`、`execution.lock` 进程互斥。回测是日线 bar；下单是 REST 限价单 + 15s 超时轮询（`fill_timeout_seconds: 15`），无 WebSocket 行情、无盘中重报价。任何分钟级以下的机会捕获都超出系统设计。 |
| **多标的组合** | `universe` 虽是列表，但 `run_step1` 只取 `cfg["universe"][0]`；PremiumPool、MM headroom、perp 张数、`execution_state.json` 全部按单一结算币记账。Deribit PM 按 currency 分账户，跨币种抵押/对冲（BTC 账户卖 ETH 期权）不支持。做 BTC+ETH 轮动或指数化卖权需要重构状态与账本层，不是改配置。 |
| **跨交易所套利** | 全部数据与执行路径只封装 Deribit（`deribit/rest.py` 一个客户端）。没有第二交易所的行情镜像、价差检测、资金划转或库存平衡逻辑；`positions_match` 终检也只在单一交易所语义下成立。Deribit vs CME/OKX 的期权价差、资金费率套利，这套系统既看不到也执行不了。 |
| **做市商对冲** | 本系统是 principal short-vol 收租：单边被动挂限价单（mid ± `limit_offset_pct` 2%），不双边报价、不管理 queue、不做 tick 级 inventory 对冲。Delta 对冲走 inverse perp，且只在每日决策点再平衡（`rebalance_threshold: 0.10`）。把它当 MM 的对冲引擎用，会在第一秒暴露：无逐 tick Greeks 更新、无自动 requote、无大流量订单拆分。 |

顺带排除的误解：它也不是「美股 Wheel」——Deribit 是现金结算欧式 inverse 期权，
ITM Put 到期付 BTC 损益、不接现货（`docs/PROJECT_GUIDE.md` §1）。

## Assumptions that will break

系统对三样外部事物做了会过期的假设。失效方式都是「静默变错」优先于「报错」，
必须有人盯着：

1. **Deribit API 语义**（`deribit/rest.py`、`option_chain.py`、`portfolio_margin.py`、`orders.py`）
   - 字段契约：order 缺 `filled_amount` 按 0 处理（A5 修复）；`get_position.size`
     是 USD 单位须除以 `contract_size`；`book_summary` 的 `mark_price`/`underlying_price`
     字段名；`simulate_portfolio` 的 `maintenance_margin` 与 `projected_maintenance_margin`
     语义差（P1-12）与 `add_positions=False` 语义。Deribit 改字段或改语义时，
     硬错误会 fail-closed 停机，但**语义漂移**（字段还在、含义变了）只表现为
     MM 闸门误判或对账失败——`pm_divergence_tolerance: 0.50` 的 50% 容差很宽。
   - 规格契约：`contract_size`（BTC perp $10/张）、tick 分档（`price_wrong_tick`
     10043 的取整逻辑）、08:00 UTC 交割时刻（`DERIBIT_SETTLEMENT_HOUR_UTC`）、
     label 去重规则。任一变更会触发规格比对 raise（`fetch_spec_from_api`）或整轮拒单。
2. **BTC 波动率结构**（`factor:` / `margin:` 参数、`strategy/iv_sizing.py`、`carcass.py`）
   - regime 阈值锚定当前 BTC 波动环境：`iv_rank_min 0.30`、`volatile_iv_rank 0.65`、
     `iv_jump 0.12`、`daily_move 0.03`；IV 档位 30/50/80、捡尸体 IV≥100%。
     若 BTC 波动中枢结构性下移（ETF 化）或上移，卖权门控会长期关闭或长期
     误开 carcass。这些是校准值，不是定律。
   - 离线 MM 的压力参数（`price_shock 0.175`、`vol_shock_up 0.45`、
     `DEFAULT_SPOT_SHOCKS` 到 −0.90、`itm_put_mm_factor 0.45`、`tail_mm_offset 0.35`）
     是对 Deribit PM 在当前波动曲面上行为的近似；skew 结构漂移（深 OTM put
     IV 长期贴水/升水）会拉大 `estimate_portfolio_mm` 与真实 MM 的偏差。
   - 定价锚：`tail.put_delta 0.12 @ 60DTE`、`min_sell_premium_btc 0.01`
     都以当前权利金水平为「够贵/够便宜」的隐含标准。
3. **保证金规则**（`models/margin.py`、`models/fees.py`、`deribit/portfolio_margin.py`）
   - Deribit 定期修订 PM 风险数组与 MM schedule。离线三分量
     `max(span_lite, scenario_shock, delivery_floor)` 里，`itm_put_mm_factor`
     对应 Deribit 对 ITM 卖 Put 的 ≈−F 处理、delivery floor 对应其 Minimum
     Delivery Risk——交易所改规则后这些镜像参数全部失真；实盘路径靠
     simulate_portfolio + 偏差取保守上界兜底，但 sizing/回测口径会系统性偏。
   - 费率表带 `effective_from` 生效日（`models/fees.py`），但档位本身是快照；
     Deribit 调 maker/taker 或 delivery 费率后，回测成本与实盘对账即刻漂移。
   - `max_mm_pct_calm 0.10 / volatile 0.30` 是本账户的风险偏好，但它成立的前提
     是当前 PM 下 10% MM 对应的尾部损失仍然「可承受」——规则变了，同一个
     百分比对应的风险量级也变。

## Porting to ETH

Deribit 的 ETH 与 BTC 同为 inverse 现金结算结构，移植成本低但**不是零**。
最先要改的三处：

1. **universe / 币种配置**（`config/default.yaml` + `config/schema.py`）
   `universe: [ETH]`、`deribit.currency: ETH`、`deribit.perp_symbol: ETH-PERPETUAL`、
   `data.deribit_currency: ETH`。注意 `run_step1` 只读 `universe[0]`，保持单元素。
   真正的坑是**以币计价的参数不能照抄数字**：`equity_btc`、`min_sell_premium_btc`
   （0.01 BTC ≈ $950 vs 0.01 ETH ≈ $35，门槛语义完全不同）、`min_premium_btc`、
   `contingency_btc`、`option_trade_fee_btc`——全部按 ETH 权利金水平重标定。
2. **perp 规格**（`models/perp.py` + `perp:` section）
   `perp.contract_size_usd: 1`（ETH perp 每张 $1，BTC 是 $10）、`settle_ccy: ETH`。
   `DEFAULT_SPECS` 已内置 `ETH-PERPETUAL`；`PerpExecutor.fetch_spec_from_api`
   会在下单前与交易所规格比对，不一致即停。`btc_exposure_from_contracts` /
   `perp_pnl_btc` 等函数名带 `btc` 但数学是通用的 inverse 公式，改名可选。
   funding 基差水平与 BTC 不同，回测需接入 ETH funding 序列。
3. **期权链解析**（`deribit/option_chain.py` + `step1_data.py` 合成链）
   `parse_deribit_instrument` 的 `"-".join(parts[:-3])` 前缀拼接已兼容多段
   symbol；`settle_ccy` 取 `quote_currency` 的 fallback 默认值要从 "BTC" 改
   掉或确认交易所必回字段。合成侧 `_strike_grid`（spot>20000 用 2500 步长
   否则 100）与初始价 3500 已按价位分支，可直接跑；`index_map` 已含 `eth_usd`。
   注意 Deribit 同时挂 USDC 线性 ETH 期权——本系统只支持 inverse 语义，
   currency 必须限定 `ETH`，不要顺手接 `ETH_USDC`。

改完这三处能跑通，但**策略参数仍是 BTC 校准的**：regime 阈值、IV 档位、
delta/premium 门槛、MM 压力参数都要按 ETH 的波动水平重新过一遍——移植 ≠ 复用。

## Porting to equity options

这不是移植，是换骨架。经济概念（短端收租 + 尾部保护 + 溢价池 + regime 门控）
可保留，以下模块按「重写」计：

1. **结算方式**：`strategy/wheel_lifecycle.py`、`models/option_math.py`、回测结算路径。
   inverse payoff `(K−S)/S`（BTC 计价、按 1/S 发散）→ 线性 USD payoff；
   欧式现金结算 08:00 UTC → 美式实物交割/指派（美股 Wheel 的「接货」是真实
   持股）；7×24 自然日历（`step1_data` 用 `date_range` 自然日，周末到期可建模）
   → 交易日历 + 交易时段 + 熔断停牌；交割价 TWAP → OCC 结算价。
   「ITM Put 结算 → 开 perp lot」这条状态机主干在美股语境下变成
   「被指派 → 持 100 股 → 备兑 Call」，`wheel_lifecycle` 的结算语义全部推翻。
2. **保证金模型**：`models/margin.py` 整体 + `deribit/portfolio_margin.py`。
   现有三分量（span_lite / scenario shock / delivery floor）全部利用 inverse
   的 1/S 发散（见 `deep-crash-margin-floor.md`）——美股是线性 USD，短 Put
   最大损失 `K × 100 × 张数` 有界可现金担保，delivery floor 那套数学不存在。
   需重写为 Reg-T / PM（TIMS）口径；`simulate_portfolio` API 换成券商
   what-if 接口。`MarginConfig` 里除上限百分比外的字段几乎全部失效。
3. **合约规格**：`models/perp.py`（美股无 inverse perp——「合成敞口 lot」
   引擎需换持股/单一股票期货/期货期权，`models/instruments.py` 的 `PERP_COL`
   与 `strategy/lots.py` 的 `OPTION_CONTRACT_SIZE_BTC = 1` → 100 股乘数）、
   `deribit/rest.py` / `executor.py` / `perp.py`（订单 API、tick 分档、label
   → 券商订单协议）、`models/fees.py`（Deribit 费率表 → 按张佣金 +
   交易所/清算规费）、数据层（OPRA 行情 schema）、`strategy/calendar.py`
   （日/周到期 → 标准到期周期）。执行层 ADR 的 fail-closed、Phase B 屏障、
   逐腿确认等**原则**可带走，但实现是对 Deribit 订单模型写的。

## Synthetic data limitations

`step1_data.py::generate_synthetic_option_chain` 是离线 smoke 的合成数据，
`backtest/metrics.py` 强制标 `smoke_test`、不作收益结论。结构性缺失：

1. **无跳空**：标的走几何布朗运动，日收益 iid ~N(0.0002, 0.025)——没有跳空、
   没有闪崩、没有盘中路径（只有收盘价），盘中追保/强平的时序风险完全不可见；
   perp funding 默认 0（`perp_funding_rate_8h: 0.0`）。
2. **无极端 IV 结构**：每日单一 `base_iv`（≈0.45 + 正弦 + 噪声）覆盖全部
   DTE——**期限结构恒为平的**，无倒挂/陡峭化；skew 固定为
   `0.05×|moneyness| + 0.03`（put 侧倾斜），无 call 翼贵过 put 翼的倒挂、
   无崩盘前 IV 爆发（仅前日 |ret|>2.5% 时 +15% 一档）；IV 是输入不是从价格
   解出的，无 no-arb 微笑一致性。
3. **无合约规格突变**：到期菜单固定 `[1,2,3,7,10,14,21,30,45,60,90]`，行权价
   恒为 ATM±4 档且全部 active——无下架、无新上市、tick/contract_size 恒定、
   盘口恒双边（spread = max(2%×mark, 1e-4)）、volume/OI 是与压力无关的随机数。
   后果：流动性门控（`max_entry_spread_pct`、carcass spread、roll spread）
   从未见过真正坏掉的簿；行权价覆盖截断了 wing——60D put 最深只到 ~0.28Δ，
   `tail.put_delta: 0.12` 在合成数据里不可达（PROJECT_GUIDE §5.2 已记）；
   交割价 = 当日收盘（synthetic 模式 `delivery_prices = underlying_close`），
   交割价基差为零。

正式 research 必须走 `data.source: historical`（Tardis/自建落盘的完整 chain +
funding + delivery 序列），并关闭 `allow_delivery_price_proxy`。
