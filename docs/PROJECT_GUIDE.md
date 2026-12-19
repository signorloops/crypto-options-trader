# Crypto Options Trader — 完整项目指南

> 版本：与当前代码库同步（2026-08-30，第二十三轮审计修复后）
> 受众：需要自己维护、扩展或实盘部署的开发者

---

## 目录

1. [项目是什么](#1-项目是什么)
2. [策略思想](#2-策略思想)
3. [系统架构](#3-系统架构)
4. [目录与模块地图](#4-目录与模块地图)
5. [流水线 Step 1：数据](#5-流水线-step-1数据)
6. [流水线 Step 2：因子](#6-流水线-step-2因子)
7. [流水线 Step 3：策略](#7-流水线-step-3策略)
8. [流水线 Step 4：回测](#8-流水线-step-4回测)
9. [Wheel 引擎详解](#9-wheel-引擎详解)
10. [尾部套保与溢价池](#10-尾部套保与溢价池)
11. [保证金模型](#11-保证金模型)
12. [子策略模块（笔记落地）](#12-子策略模块笔记落地)
13. [Deribit 接入层](#13-deribit-接入层)
14. [实盘执行](#14-实盘执行)
15. [配置参考](#15-配置参考)
16. [输出产物](#16-输出产物)
17. [运行手册](#17-运行手册)
18. [与 us_equity_trader 的关系](#18-与-us_equity_trader-的关系)
19. [术语表](#19-术语表)
20. [已知限制与扩展建议](#20-已知限制与扩展建议)

---

## 1. 项目是什么

**Crypto Options Trader** 是面向 **Deribit BTC inverse options + 币本位永续（BTC-PERPETUAL）** 的量化交易系统。产品定位是：

> **BTC 本位 Wheel**：以 BTC 为计价、抵押与结算单位的短波动组合——在账户的两种「现金」之间轮转：**币**覆盖卖出的 Call，**USD**（用空头 inverse perp 持有）覆盖卖出的 Put；Call 行权 = 以 K 卖币换 USD，Put 行权 = 用 USD 以 K 买回币；用更远期限、按风险侧匹配的 Put/Call wings 限制尾部风险。

这不是美股式 Wheel 的照搬。旧实现（卖裸 Put → 行权后开**多头** perp「接货」→ 不低于接货价卖 Call）以 BTC 计每一步都在放大风险：inverse 裸 Put 每张亏 `(K−S)/S` BTC、S→0 时无界；全币账户再加多头 perp 是 2 倍杠杆；接货价下限是沉没成本规则（理论审查 #2，ADR `docs/design/btc-base-wheel.md`）。Deribit BTC 期权是**现金结算**的反向期权；现金结算 + 开/平 `c·K` USD 空 perp 精确复制实物交割。

兼容层仍保留 `strategy/wheel.py` / `WheelState` 等历史命名；新文档与日志优先使用：`USD lot`、`short premium leg`、`protective wing`、`settlement event`。

项目采用 **「数据 → 因子 → 策略 → 执行/回测」** 四步流水线；工程结构与 `us_equity_trader` 相似，Deribit REST 由本项目自行封装。

### 1.1 设计目标

| 目标 | 实现方式 |
|------|----------|
| 离线可研究 | 合成期权链 + 日历日模拟，`python run_all.py` 无需 API；结果标为 **smoke test** |
| 实盘可部署 | `run_trade.py` 拉真链、算目标持仓、Deribit 调仓（`--plan` 干跑 / `--execute` 实盘） |
| 贴合个人交易习惯 | 权利金门槛；平时周权；波动期日权+双边；日权止盈随腿持久 |
| 保证金可控 | MM = max(span_lite, scenario_shock, delivery_risk_floor)；volatile 更低开仓限额 |
| 数量守恒 | Call 行权开 `c·K` USD 空 perp、Put 行权平 `c·K_p` USD；Call ≤ 余币、Put 的 `Σc·K` ≤ 持有 USD（裸 Put 默认禁止）；wing 按该侧风险名义匹配 |

### 1.2 技术栈

- Python 3.12+
- `numpy`, `pandas`, `pyyaml`, `requests`
- 无数据库；状态与产物均为 **CSV / JSON / Pickle 文件**

---

## 2. 策略思想

### 2.1 BTC 本位 Wheel（币 ⇄ USD）

经济循环（现金结算语义）：

```
CASH（全币）──卖周 Call（余币覆盖）──► SHORT_CALL
  ▲                                         │ Call 到期 ITM：现金结算 + 开 c·K USD 空 perp
  │                                         ▼   （= 以 K 卖出 c BTC）
SHORT_PUT ◄──卖周 Put（USD 覆盖）── HOLD_USD（币 + USD）
  │ Put 到期 ITM：现金结算 + 平 c·K_p USD 空 perp（= 用 USD 以 K_p 买回 c BTC）
  └──► USD 用完回到 CASH，否则留在 HOLD_USD
```

相位每天由持仓推导（`sync_phase`）：perp < 0 → 有周 Put 为 `SHORT_PUT`、否则 `HOLD_USD`；否则有周 Call 为 `SHORT_CALL`、否则 `CASH`。

**关键术语**：

- **Short premium leg**：短期限卖出期权，收取权利金。
- **覆盖**：Call 可卖张数 = 权益 − 空 perp USD / spot − 已卖 Call；Put 可卖 USD = 空 perp USD − Σ 已卖 Put 张数 × 行权价。由持仓现场推导，无分配状态（`strategy/lots.py`）。
- **USD lot**：一次「以 K 卖币换 USD」的来源记录（Call 行权或冷启动接管），只记卖出价与剩余 USD，**不约束** Call 行权价。
- **裸 Put**：超出 USD 覆盖的 Put；默认禁止（`wheel.allow_naked_puts: false`），到期 ITM 只现金结算、绝不开多头 perp。
- **Protective wing**：在按 BTC 计会亏的一侧买的远端保护期权（§10.2）。
- **Settlement**：交易所交割事件；不要写成 assignment / 接货。

**波动期双边卖权**：`volatile` 时在覆盖范围内同时卖 Put + Call（日权 + 周权）。

### 2.2 为什么用 Inverse Perp 持有 USD

- 期权以 BTC 现金结算；ITM 期权只产生 BTC 损益。
- **空头** BTC-PERPETUAL（$10/张）N USD 名义在 BTC 计价下锁定 N USD 价值：`contracts = −usd / 10`。
- 空头 PnL（BTC）：`N × (1/P₁ − 1/P₀)`——暴涨中亏损有界（≤ N/P₀），暴跌中盈利发散，恰好抵消同名义 Put 的 `(K−S)/S`。
- USD 敞口不随 spot 漂移，账本按 USD 记（旧「多头 perp 合成 BTC lot」按 BTC 记，rally 后产生幽灵 cover）。

### 2.3 双引擎：短端收租 + 尾部保护

```
┌─────────────────────────────────────────┐
│  短端卖权 → 权利金进入 PremiumPool       │
└──────────────────┬──────────────────────┘
                   │ premium_pct_to_tail（严格预算）
                   ▼
┌─────────────────────────────────────────┐
│  买远期 Put/Call wing（可双边）           │
│  · 对冲尾部 · 压 Portfolio Margin         │
└─────────────────────────────────────────┘
```

### 2.4 平时 vs 急剧波动

| 维度 | 平时 (`normal`) | 急剧波动 (`volatile`) |
|------|-----------------|----------------------|
| 卖什么 | 持币卖周 Call、持 USD 卖周 Put | 覆盖内 Put + Call，日权 ≤3D + 周权 |
| 开仓风险 | new_risk_limit 较高 | 更低 new_risk_limit |
| 平仓 | 持有至到期；ITM 结算做币 ⇄ USD 转换 | 日权止盈按腿上持久阈值 |
| 额外逻辑 | — | 趋势减逆风腿、捡尸体、IV 档位加仓 |

**趋势与代码一致**：上涨平/不开逆风 **Call**（主周 Call 保留）；下跌平/不开逆风 **Put**（主周 Put 保留；下跌分批卖 Put 同样受趋势过滤，避免同日先平后卖的来回交易，理论审查 #4）。

---

## 3. 系统架构

### 3.1 总览图

```mermaid
flowchart TB
    subgraph research [研究路径 run_all.py]
        S1[step1_data.py] --> S2[step2_factor.py]
        S2 --> S3[strategy/tail_engine/]
        S3 --> S4[step4_backtest.py]
    end

    subgraph live [实盘路径 run_trade/ 包]
        S1L[step1 deribit] --> S2L[step2]
        S2L --> S3L[step3]
        S3L --> MG[run_trade/margin_gate.py]
        MG --> EX[deribit/executor.py]
        MG --> PP[deribit/perp.py]
        EX --> LS[run_trade/session.py 落状态]
    end

    S3 --> O3[(positions.csv)]
    S3 --> J[(wheel_journal.json)]
    S3 --> SL[(strategy_ledger.csv)]
    O3 --> S4
    S4 --> PNL[(pnl.csv)]
    S4 --> LEDGER[(ledger.csv)]
    O3 --> EX
```

### 3.2 职责分层

| 层 | 回答的问题 | 主要文件 |
|----|------------|----------|
| **数据** | 今天标的价格多少？期权链长什么样？ | `step1_data.py`, `deribit/option_chain.py` |
| **因子** | 今天 IV 贵不贵？市场乱不乱？ | `step2_factor.py`, `strategy/regime.py` |
| **策略** | 该持有哪些合约？Wheel 处于哪一阶段？ | `strategy/tail_engine/`, `strategy/wheel.py`, `strategy/wheel_lifecycle.py`, `strategy/actions.py` |
| **会计 / 账本** | 发生了哪些交易、现金流、MTM、NAV？ | `accounting/ledger.py`, `accounting/portfolio.py` |
| **回测** | 历史持仓赚了多少？ | `step4_backtest.py`, `backtest/engine.py` |
| **意图 / 风控 / 模拟成交** | 策略目标如何变成可审计 fill？ | `strategy/intents.py`, `risk/limits.py`, `strategy/tail_engine/paper.py` |
| **实盘执行** | 如何把目标持仓变成已确认成交的 Deribit 仓位？ | `run_trade/cli.py` → `run_trade/executor.py`, `run_trade/margin_gate.py`, `run_trade/session.py`, `deribit/executor.py`, `execution/live_state.py`, `execution/strategy_state.py`, `execution/lock.py` |

因子 **不预测涨跌方向**，只做 **卖权环境门控** 与 **交易模式切换**。

---

## 4. 目录与模块地图

```
crypto_options_trader/
├── run_all.py              # 离线一键：Step1→4
├── run_trade.py            # 实盘薄壳入口（实现拆分在 run_trade/ 包）
├── run_walk_forward.py     # walk-forward 离线入口
├── io_durability.py        # 原子写 + .bak 回退（data/cache、execution/live_state 共享）
├── config/
│   ├── default.yaml        # 主配置
│   ├── schema.py           # SCHEMA/DEFAULTS + 严格校验（未知键拒绝）
│   ├── paths.py            # 输出/配置路径常量（审计 #33 自 common.py 拆出）
│   ├── loader.py           # load_config（default+account+env 合并）
│   ├── logging_setup.py    # 根日志器配置
│   └── account.example.yaml # API 凭证模板 → 复制为 account.yaml
├── step1_data.py           # 数据
├── step2_factor.py         # 因子（纯函数在 data/factors.py）
├── step4_backtest.py       # 回测（引擎包装在 backtest/research/backtest.py）
├── data/
│   ├── factors.py          # IV Rank / regime 因子帧（审计 #5 自 backtest/research 迁出）
│   ├── cache.py            # step1 产物缓存（原子写 pickle + .bak 回退）
│   ├── historical.py       # 历史数据包（snapshots.pkl 落盘/读取）
│   └── deribit_history.py  # Deribit 历史链增量拉取
├── run_trade/              # 实盘执行包（85557f1 自 run_trade.py 拆出）
│   ├── __main__.py         # python -m run_trade 入口
│   ├── cli.py              # 子命令展示 + main（status/plan/execute/account/chain）
│   ├── executor.py         # 实盘编排：目标解析 → 下单 → 对账 → 落状态
│   ├── session.py          # _prepare_fill_state / _persist_live_state / adopt（审计 #16 改名）
│   └── margin_gate.py      # 实盘下单前 MM 闸门
├── accounting/
│   ├── ledger.py           # 事件账本：交易、MTM、NAV
│   ├── premium.py          # 从事件账本推导溢价池视图
│   └── portfolio.py        # 持仓视图
├── backtest/
│   ├── engine.py           # 事件驱动回测引擎
│   ├── metrics.py          # 双计价 NAV / CAGR / smoke 标签
│   ├── walk_forward.py     # walk-forward 折叠与跨折复利
│   └── research/           # 研究层（不 import 顶层脚本）
│       └── backtest.py     # mark 矩阵 + wheel 回测包装
├── execution/             # 纯实盘基础设施（审计 #1 后）
│   ├── orders.py           # 实盘订单成交确认与超时取消
│   ├── fills.py            # 期权成交净现金流唯一实现（option_fill_cashflow）
│   ├── live_state.py       # LiveExecutionState 持久化（原子写 + .bak）
│   ├── strategy_state.py   # WheelState 序列化 + 成交对账（C5 交叉校验）
│   └── lock.py             # execute/adopt-state 非阻塞进程锁
├── models/
│   ├── symbols.py          # OptionQuote, OptionChainSnapshot
│   ├── option_math.py      # DTE, payoff, Black-Scholes, delta fallback
│   ├── instruments.py      # PERP_COL 等品种常量
│   ├── margin.py           # 离线 MM（span_lite + scenario_shock + delivery floor）、张数定仓
│   ├── fees.py             # Deribit 费率（trade/delivery/funding，带生效日）
│   └── perp.py             # 币本位永续公式（张数/PnL 换算）
├── strategy/
│   ├── wheel.py            # ★ Wheel 主引擎（阶段状态机 + 开平仓）
│   ├── wheel_lifecycle.py  # 到期腿结算 / 日内止盈（从 wheel.py 拆出）
│   ├── wheel_ops.py        # 腿操作纯函数（_remove_leg/_quote_from_snap 等）
│   ├── tail_engine/        # 策略编排 + 尾部套保引擎（原 step3_substrat.py）
│   │   ├── cli.py          # step3 CLI：读 cache、跑模拟、落盘研究产物
│   │   ├── helpers.py      # 纯函数：配置映射、定价、premium 事件
│   │   ├── state.py        # WheelState / wings / lots 快照与尾部持仓合并
│   │   ├── lifecycle.py    # wing 结算 / 滚动 / 买卖 / 拒单回滚
│   │   ├── manager.py      # 保证金门控、tail 原子决策、执行目标会计
│   │   └── orchestrator.py # 单日编排（wheel + tail + margin + 执行）与研究主循环
│   ├── actions.py          # 策略动作事件：开仓、平仓、尾部、Perp 切换
│   ├── intents.py          # 目标仓位差分 → TradeIntent
│   ├── calendar.py         # 选合约
│   ├── lots.py             # UsdLot 记账 + 币/USD 覆盖容量（现场推导）
│   ├── tail.py             # 尾部选型
│   ├── premium.py          # 溢价池账本（force_debit_capped 透支封顶）
│   ├── regime.py           # normal / volatile
│   ├── iv_sizing.py        # IV 档位张数
│   ├── trend.py            # 单边趋势
│   ├── vol_attribute.py    # 日权 vs 周权偏好
│   ├── carcass.py          # 捡尸体
│   ├── drawdown_puts.py    # 下跌分批
│   └── rollover.py         # 尾部滚动三判断
├── risk/
│   └── limits.py           # RiskDecision / RiskManager
├── deribit/
│   ├── rest.py             # JSON-RPC HTTP
│   ├── option_chain.py     # 拉链解析
│   ├── portfolio_margin.py # simulate_portfolio API（实盘 MM）
│   ├── executor.py         # 期权调仓
│   ├── perp.py             # 永续调仓（PerpExecutor）
│   ├── pricing.py          # 限价构建 + tick 取整原语（executor/perp 共享）
│   └── orders_common.py    # 订单字段共享（label/类型归一）
├── output/                 # 运行时产物（可删后重跑）
└── docs/
    ├── PROJECT_GUIDE.md    # 本文档
    ├── AI_AGENT_HANDOFF.md # 轮次进度账（维护约定见其文件头）
    ├── coverage-baseline.md
    ├── audits/             # 历史审计工作流脚本归档
    └── design/             # ADR（deep-crash-margin-floor.md 等）
```

---

## 5. 流水线 Step 1：数据

**文件**：`step1_data.py`
**入口**：`run_step1(cfg)`

### 5.1 两种数据源

配置项：`data.source`

| 值 | 场景 | 行为 |
|----|------|------|
| `synthetic`（默认） | 离线研究 | 生成 90 个交易日标的序列 + 每日全链快照 |
| `deribit` | 实盘 / 真链研究 | REST 拉当前期权链 + index 价 |

### 5.2 合成数据细节（理论审查 #1）

- 标的：GARCH(1,1)（α=0.10、β=0.87，长期日波动 3%）+ 截尾标准化 Student-t(3) 新息 + Poisson 负跳跃；漂移逐日精确补偿（截尾 t 的数值 MGF + 跳跃解析 MGF），价格是鞅；初始价 BTC ≈ 95,000，结束日固定 `SYNTHETIC_END_DATE = 2026-01-01`（不随运行日期漂移）
- IV：期限 T 的 ATM IV = √(365 × GARCH 预测的未来 T 内平均日方差 + 跳跃方差) × (1 + `vrp`)——IV 是模型自身的条件预测，`vrp = 0` 时 ATM 方差对未来实现方差无偏（`tests/test_theory_review_fixes.py`），`vrp`（默认 0.10）是唯一显式的卖方 edge。旧版「常波动 + IV = 过去实现波动 EWMA」让高 IV 必然回落，白送卖方优势
- 微笑：`iv = atm × (1 + smile·x² − skew·x)`；**未**按生成过程校准，价外翼的定价 edge 未知
- 时间：快照 09:00 UTC（决策时刻），到期 08:00 UTC，期限按精确小时数
- 盘口：全价差 = max(4% × mark, 2 tick)（Deribit tick：<0.005 BTC 为 0.0001，否则 0.0005）
- 到期 DTE：`1,2,3,7,10,14,21,30,45,60,90`；行权价按到期分档步长（≤3 天 1000、≤30 天 2500、更远 5000），覆盖 ±3σ√T

### 5.3 真链数据

1. `public/get_instruments` — 合约元数据
2. `public/get_book_summary_by_currency` — mark、bid/ask、OI
3. `public/get_index_price` — BTC index

### 5.4 落盘

| 文件 | 内容 |
|------|------|
| `output/cache/option_chain.pkl` | `{underlying_close, snapshots}` |
| `output/cache/underlying_close.csv` | 标的收盘价序列 |

### 5.5 核心数据结构

**`OptionQuote`**（`models/symbols.py`）：

- `raw_symbol`：如 `BTC-28JUN26-100000-C`
- `strike`, `option_type` (C/P), `expiry_str` (YYYYMMDD)
- `mark_price`, `mark_iv`, `delta`, `bid_price`, `ask_price`
- 属性 `dte`：距到期天数

**`OptionChainSnapshot`**：某一时刻的全链 `quotes` 列表。

---

## 6. 流水线 Step 2：因子

**文件**：`step2_factor.py`
**入口**：`run_step2(cfg)`
**输入**：Step 1 的 cache
**输出**：`output/factor/`

### 6.1 计算的因子

| 列名 | 计算方式 | 策略用途 |
|------|----------|----------|
| `atm_iv` | 30 天常数期限 ATM IV（相邻到期按总方差 σ²T 插值，`factor.iv_tenor_days`；0 = 旧「最近到期」口径） | IV 档位乘数 (`iv_sizing`) |
| `iv_rank` | rank 序列在 60 日滚动窗口（`factor.iv_rank_window`）的分位数（至少 20 个点，否则 NaN → 不开卖）；rank 序列 = DVOL（实盘 cache 有覆盖最新日的 DVOL 回填时，`factor.iv_rank_source: auto`）否则快照 ATM IV——整条序列只用一个来源 | **卖单门控**：≥ 30% 才开新卖单 |
| `sell_gate` | `iv_rank >= iv_rank_min` → 0/1 | 信号摘要 |
| `regime` | `normal` 或 `volatile` | 卖周权 vs 双边日权；MM 上限 |

### 6.2 Regime 判定（`strategy/regime.py`）

满足 **任一** 条件 → `volatile`：

- `iv_rank >= 0.95`（`factor.volatile_iv_rank`，60 日窗口的极端高位）
- IV 单日涨幅 ≥ 12%
- 标的单日涨跌 ≥ 2.5 × 此前 20 日日波动（`factor.volatile_move_sigmas`；σ 只用前一日为止的数据）
- 5 日实现波动率 ≥ 20 日均值的 1.5 倍

理论审查 #3：旧阈值 `iv_rank ≥ 0.65` 按构造就有 ~35% 天数触发（分位排名近似均匀），`|日收益| ≥ 3%` 在 BTC 上约 1σ，两者合起来 34–40% 天数是「急剧波动」；20 日窗口只反映 IV 的短期动量。新规则在合成路径上约 18–21%（`tests/test_default_operating_point.py` 断言 < 30%）。legacy 键 `factor.volatile_daily_move`（绝对阈值）显式配置时仍并入判定，并告警。

### 6.3 为什么单独一层因子

1. **卖权需要时机**：IV 相对历史偏低时权利金薄，不宜盲目卖。
2. **同一 Wheel 两种节奏**：平静收周租 vs 波动激进收租。
3. **可审计**：`factor_detail.csv` 可单独检查门控是否合理，无需重跑 Wheel。

---

## 7. 流水线 Step 3：策略

**文件**：`strategy/tail_engine/`（`cli.py` 入口、`orchestrator.py` 主循环；原 `step3_substrat.py` 已按 P3 重构拆分为 `helpers` / `state` / `lifecycle` / `manager` / `orchestrator` / `cli` 六个子模块）
**入口**：`run_step3(cfg)`（`strategy/tail_engine/cli.py`）

### 7.1 主循环 `simulate_wheel_with_tail`

对每个交易日 `date`：

1. 取当日 `snap`、现货 `spot`、`iv_rank`、`regime`、`atm_iv`
2. 调用 **`run_wheel_day()`** — Wheel 状态机推进一步
3. **尾部逻辑**：
   - DTE < 14 时尝试滚动（`rollover.should_roll_tail` 三判断）
   - `should_buy_tail` → 从溢价池拨款买远期 Put
4. 合并尾部目标持仓，计算当日 MM
5. strict 风控下若 MM 超限，先强制买回 short option 降风险
6. 写入 `StrategyAction`，再执行 `positions diff → TradeIntent → RiskDecision → PaperFill`
7. 将 strategy action、premium cashflow、intent、risk decision、fill 写入 `strategy_ledger.csv`
8. 从 `strategy_ledger.csv` 的 `premium_cashflow` 事件回推溢价池视图，写入 `journal`

### 7.2 状态对象

**`WheelState`**：

```python
phase: WheelPhase          # cash | short_call | hold_usd | short_put（由持仓推导）
shorts: list[ShortLeg]     # 当前卖出的期权腿（可多条：周权+日权）
perp_contracts: float      # Inverse Perp 张数；BTC 本位下 ≤ 0（空 perp = 持有的 USD）
basis_strike: float          # open USD lot 的加权卖出价（仅展示，不约束行权价）
lots: list[UsdLot]           # 「以 K 卖币换 USD」的来源记录
premium: PremiumPool         # 策略内暂存；每日由 strategy ledger 的 premium view 同步
```

**`ShortLeg`**：记录 `quote`、`entry_mark`、`tenor`（daily/weekly）、`contracts`。

### 7.3 输出

| 文件 | 内容 |
|------|------|
| `output/substrat/positions.csv` | 每日各合约净持仓（卖为负）+ `__PERP_CONTRACTS__` 列 |
| `output/substrat/wheel_journal.json` | 每日 phase、动作日志、MM、溢价池、regime |
| `output/substrat/strategy_ledger.csv` | Step3 事件账本：strategy action、premium cashflow、trade intent、risk decision、paper fill |

`strategy_action` 是策略状态机输出的审计事件，本身不改变账本现金。Step3 的真实现金流只由 `premium_cashflow` 表达；`paper_fill` 是成交审计事件，`cashflow_btc=0`，原本的成交经济金额保存在 metadata 的 `economic_cashflow_btc`，避免和溢价池现金流重复汇总。`TradeIntent`、`RiskDecision`、`PaperFill` 会继承相关动作的 metadata，便于从成交反查到 Wheel 或尾部套保的原始决策。

**实盘目标持仓** = `positions.csv` **最后一行**（`latest_target_positions()`）。

---

## 8. 流水线 Step 4：回测

**文件**：`step4_backtest.py`
**入口**：`run_step4()`
**核心引擎**：`backtest/engine.py`

### 8.1 PnL 计算

- **期权**：`models/fees.py` 按生效日计 trade fee（`MIN(flat, cap×price)×amount`）与滑点（冲击 = max(`option_slippage_pct` × mark, `option_slippage_ticks` × Deribit tick)，便宜期权的价差由 tick 主导，理论审查 #5）；到期走独立 settlement 账本，非 daily 另扣 delivery fee
- **Perp**：variation PnL + trade fee（bps×名义）+ funding（`rate_8h/8 × hours` 连续计提；旧 `perp_funding_rate_daily` 按 `/3` 换算）。快照缺口日（两行收盘间隔多日）按 (prev, current] 逐日用各日自己的费率计提，`HistoricalMarketBundle.slice` 按起止日期保留缺口日费率；确实缺费率的日子回退到区间末日费率（无序列时用配置档位），并在 ledger 元数据 `funding_fallback_days` / `funding_rate_source` 中标出（审计 B-18）
- **策略收益率**：`daily_pnl / 昨日账户权益`
- **双计价 NAV**：BTC NAV = 现金 + 期权 mark；USD NAV = BTC NAV × spot（见 `backtest/metrics.py`）

### 8.2 输出指标

- BTC/USD：累计收益、CAGR、最大回撤、日收益 VaR 5%（`tail_loss_*`）、**ES 5%/1%**、**最差单日**、**偏度**、Calmar、Sharpe；以及 BTC buy-and-hold 对照（理论审查 #7：卖波动收益负偏，VaR 与 Sharpe 低估尾部，先看 ES/最差日/回撤）
- `data.source=synthetic` 时日志与报告标为 **smoke_test**，不得当作收益结论
- `output/backtest/pnl.csv`（含 `equity_usd` 等）
- `output/backtest/ledger.csv`：option trade/settlement/MTM、perp MTM/funding/rebalance、NAV snapshot

### 8.3 局限

- synthetic 链无真实 funding/深度；正式 research 需历史 chain + funding 序列。funding 默认 0：BTC 本位策略只持空 perp，常态正 funding 是收入，0 是保守假设
- historical 包的 `underlying_close` 必须是决策时刻指数价（08:00 交割价），加载时与快照 `index_price` 比对（`data/historical.py::validate_spot_alignment`，偏差中位数 > 1% 或任一日 > 8% 拒绝），防日 K 收盘价带来的 15 小时前视（理论审查 #6）
- 期权日频 MTM；交割价默认要求显式 delivery（或 smoke 开启 proxy）
- 双边 wing 已支持（可同时持有 Put+Call，见 §0.14 修复后的 `strategy/tail.py`）

---

## 9. Wheel 引擎详解

**文件**：`strategy/wheel.py`
**核心函数**：`run_wheel_day(st, date, snap, spot, iv_rank, cfg, regime, ...)`

### 9.1 单日处理顺序

```
1. 检测捡尸体模式 (carcass)
2. 检测趋势 (trend)、波动属性偏好 (tenor_bias)
3. 到期期权现金结算，周 Put/Call 的 ITM 结算做币 ⇄ USD 转换（先 Put 用旧 USD 买回币，再 Call 卖币换新 USD）
4. 日权止盈检查 (_check_daily_take_profit)     ← 按腿上持久 exit policy（不随 regime 失效）
5. 趋势平逆风腿 (_trim_wind_legs)              ← volatile + 单边
6. 同步 phase (_sync_phase)
7. iv_rank 门控通过 → 卖权开仓 + 下跌分批卖 Put
8. 再次同步 phase
```

### 9.2 到期结算规则

| 事件 | 条件 | 动作 |
|------|------|------|
| 周 Call 到期 ITM | 交割价 > strike | BTC 现金结算 short call payoff，开 `c·K` USD 空 perp + `UsdLot`（= 以 K 卖出 c BTC） |
| 周 Put 到期 ITM | 交割价 < strike | BTC 现金结算 short put payoff，平 `min(c·K_p, 结算前持有 USD)` 的空 perp（= 用 USD 以 K_p 买回币）；无 USD 的部分（仅 `allow_naked_puts`）只现金结算，**绝不开多头 perp** |
| 日权或非主腿到期 | `date >= expiry` | BTC 现金结算 payoff 后移除该腿 |

`assignment_buffer` 已移除：欧式期权按到期日现金结算，不再用价格穿越提前触发，配置 schema 也不再含该键。

### 9.3 卖单候选 `_sell_candidates(phase, regime, trend)`

**平时 (`normal`)**：

| Phase | 可卖 |
|-------|------|
| CASH | 周 Call（余币覆盖） |
| HOLD_USD | 周 Put（USD 覆盖） |
| SHORT_CALL / SHORT_PUT | 无新开（等到期结算） |

**波动 (`volatile`)**：

| Phase | 可卖 |
|-------|------|
| CASH | 周 Call、周 Put、日 Call、日 Put |
| SHORT_CALL | 日 Call、周 Put、日 Put |
| HOLD_USD | 周 Put、日 Put、周 Call、日 Call |
| SHORT_PUT | 日 Put、周 Call、日 Call |

所有候选再经覆盖约束：Call 张数 ≤ 剩余余币，Put 张数 ≤ 剩余 USD / K（无覆盖时日志「无剩余余币/USD 覆盖」）。

**趋势过滤**（与代码一致）：

- `up`：去掉所有 **Call** 候选（保留 Put）；同时 `_trim_wind_legs` 平逆风 Call
- `down`：去掉所有 **Put** 候选（保留 Call）；同时平逆风 Put；下跌分批卖 Put 同样被过滤

### 9.4 选合约 `strategy/calendar.py`

`pick_sell_leg(quotes, option_type, tenor=..., mode="premium", ...)`：

1. **日权**：DTE ≤ `daily_max_dte`（默认 3），从最短 DTE 试起
2. **周权**：目标 DTE ≈ 7，备选 10、14
3. 过滤：`mark_price >= min_sell_premium_btc`（默认 0.01 BTC）
4. 过滤：`|delta| <= max_sell_delta`（默认 0.35）
5. 在合格池中选最接近 `put_delta` / `call_delta`（默认 0.25）的合约

旧「备兑 Call 行权价 ≥ `basis_strike`」规则已删除（沉没成本谬误：下跌后 Call 卖不出去、仓位无退出路径）。

### 9.5 张数 `size_short_leg`（`models/margin.py`）

```
target = leg_target_contracts() × iv_multiplier
       = 定仓权益 × leg_notional_pct × iv_multiplier   （leg_notional_pct=0 时 = contracts_per_leg × iv_multiplier）
上限 L = new_risk 预算（当前压力 ≤ 预算时）
      = 当前压力（当前在预算与紧急线之间：只允许不增加最坏损失的腿，如 USD 覆盖的 Put）
      = 0（已超紧急线，交给 force-reduce）
size = 满足「开仓后组合压力 ≤ L」的最大张数（压力对新增张数凸 → 二分即精确解）
```

定仓权益：实盘 = API 实时 equity；研究 = `NavTracker` 给出的当日决策前 NAV
（`MarginConfig.dynamic_equity_btc`，与 step4 回放同一套账，`tests/test_nav_tracker.py`）。

`iv_multiplier` 来自 `iv_sizing.iv_contract_multiplier`：

| IV（%） | 乘数 |
|---------|------|
| < 30 | 0.25× |
| 30–50 | 0.5× |
| 50–80 | 1.0× |
| ≥ 80 | 1.5× |
| 捡尸体 / ≥250% | 最高 3.0× |

若 `size < min_contracts` → 跳过该腿，日志记录 MM 超限。

### 9.6 日权止盈

仅在 `volatile`：

```
profit_pct = (entry_mark - current_mark) / entry_mark
if profit_pct >= 80% → 买回平仓，记入溢价池支出
```

捡尸体模式下阈值降至 65%。

---

## 10. 尾部套保与溢价池

### 10.1 PremiumPool（`strategy/premium_pool.py`）

- `credit(amount)`：卖权收权利金
- `debit(amount)`：买回平仓、买尾部（余额不足时 `debit` 失败）
- `allocate(max_amount, pct)`：单次拨款上限 = `balance × premium_pct_to_tail`（默认 50%）
- Step3 会把 `PremiumPool.ledger` 增量转换成 `premium_cashflow` 事件；最终展示的 `premium_pool / earned / spent` 由 `accounting/premium.py` 从事件账本回推。

### 10.2 尾部选型（`strategy/tail.py`）

按「以 BTC 计会亏在哪一侧」选择（`choose_tail_side`）：

| 持仓 | 尾部 | 原因 |
|------|------|------|
| 裸 Put / 多 perp + 卖 Call / 持 USD | Put+Call | 两侧都会亏 |
| 裸 Put（超出 USD 覆盖）/ 多 perp | Put | 币本位下跌亏损无界 |
| 卖 Call（币覆盖）/ 持 USD（空 perp） | Call | 上涨按 BTC 计亏损（有界） |
| 有 USD 覆盖的 Put | — | 空 perp 的崩盘盈利抵消，有界 |
| 全币空仓 | 无 | 不买尾部 |

张数（`_wing_quantity_for_side`）：Call 翼 = Call 张数 + 空 perp USD / spot；Put 翼 = 裸 Put 张数 + 多 perp BTC 敞口；都为 0 时回退配置张数。选合约：`pick_tail_leg` → DTE ≈ `far_dte`（60），Delta ≈ `put_delta` / `call_delta`（0.12）。

### 10.3 建仓条件 `should_buy_tail`

1. **强制套保**：有无界下跌风险（裸 Put / 多 perp）且 `force_hedge_on_short_put=true`（键名沿用） → 溢价池不足时可透支建仓，但透支额受 `tail.max_negative_premium_btc` 封顶（默认 0.0 = 严格预算不透支；超额时按实际扣款比例缩减 wing 张数或拒单，见 `strategy/premium_pool.py` 的 `force_debit_capped`）
2. **常规**：溢价池 ≥ `min_premium_btc`（0.005 BTC）且存在需套保敞口
3. **扣款**：一旦买入完整尾部仓位，溢价池按完整估算成本扣款；`premium_pct_to_tail` 只用于预算判断，不会只扣部分成本却记录完整仓位。

### 10.4 滚动（`strategy/rollover.py`）

当尾部 DTE < `rollover_dte`（14）时，候选新腿需通过：

1. **盘口**：spread ≤ 12%
2. **定价**：新腿 mark 不超过旧腿 2.5 倍
3. **资金**：滚动成本 ≤ 溢价池余额

---

## 11. 保证金模型

### 11.1 两层实现

| 场景 | 模块 | 方法 |
|------|------|------|
| 离线回测 / 策略内 sizing | `models/margin.py` | `span_lite` 压力情景近似 |
| 实盘查询 | `deribit/portfolio_margin.py` | Deribit `private/simulate_portfolio` |

### 11.2 span_lite 要点

对每条短腿计算压力 mark（价格冲击 + Vega 抬升 + contingency），求和：

- ~~ITM 卖 Put：MM × `itm_put_mm_factor`（0.45）~~ 已删除（理论审查 #7：价内 Put 风险更大，折扣方向反了；键保留为 legacy，配置了会告警并忽略）
- **有远期长 Put 套保**：OTM 卖 Put 的 MM × `(1 - tail_mm_offset)`，默认减 35%
- **Perp**：`|contracts| × 10 / spot × perp_mm_rate`

场景损失与 delivery floor 都计入 perp 盈亏（floor 减去 perp 在 S_min 的盈亏、夹在 ≥ 0）：USD 覆盖的 Put 不按裸 Put 计。

组合 MM = **max(span_lite, scenario_shock, delivery_risk_floor)** 三分量
（`models/margin.py` 的 `estimate_portfolio_mm`；深度崩盘交付下限的完整论证见
`docs/design/deep-crash-margin-floor.md`）。

> 历史：曾有 `covered_put_spread_factor`（价差备兑打折）一项，因两个 short put
> 同为 +delta 不互为对冲、会把保证金低估约 18x 而废弃移除。

### 11.3 风险预算（压力损失 / 权益，ADR D-6）

本地「MM」的语义是**持有期崩盘情景下的压力损失**，不是交易所维持保证金：
崩盘深度 = `clamp(1 − exp(−k·σ·√T), crash_min_shock, crash_max_shock)`，
`k = stress_sigmas`（5）、`σ = max(stress_vol_floor 80%, 腿 mark_iv)`、
`T` = 短腿剩余期限（无短期权时用 `stress_horizon_days` 7 天）。7 天周权 ≈ −42.5%，
30 天 ≈ −67%，上限 −90%。场景网格与 delivery floor 都在这个深度上计价；
floor 的未覆盖腿按真实负债 `(K − S_min)/S_min`（旧 `K/S_min` 恒多计 1 BTC/张）。

```python
normal   → new_risk_limit_calm     = 35%   # 新开风险预算
volatile → new_risk_limit_volatile = 20%
emergency_reduce_limit             = 75%   # strict：只买回真正降压的短腿，不够再缩减 perp，缩减后买回失去 USD 覆盖的 Put
exchange_mm_limit                  = 50%   # 实盘闸门：Deribit simulate MM / 权益（另一道独立检查）
```

开仓前估算加仓后压力损失；超预算则缩张数或跳过。`max_mm_pct_calm/volatile`、
`pm_divergence_tolerance` 为 legacy 键。复现旧固定 −90% 口径：
`crash_min_shock = crash_max_shock = 0.9`。

---

## 12. 子策略模块（笔记落地）

对应 Obsidian `options-trading-2024` 笔记，按 P0–P3 优先级接入。

| 优先级 | 模块 | 功能 | 触发条件 |
|--------|------|------|----------|
| P0 | `portfolio_margin.py` + `margin.py` | 实盘 simulate + 离线 MM | 每次 sizing |
| P1 | `iv_sizing.py` | IV 档位调节张数 | 每次开仓 |
| P1 | `trend.py` | 波动单边减逆风腿 | volatile + up/down |
| P2 | `vol_attribute.py` | 短 RV 高→偏日权 | 每次选 tenor |
| P2 | `carcass.py` | 高 IV + 宽 spread 捡尸体 | volatile + IV≥100% + spread≥8% |
| P3 | `rollover.py` | 尾部滚动三判断 | 尾部 DTE < 14 |
| P3 | `drawdown_puts.py` | 下跌分批卖 Put | 回撤 > 3% |

### 12.1 下跌分批（`drawdown_puts.py`）

相对近 60 日高点跌幅：

| 回撤 | 追加卖 Put DTE |
|------|----------------|
| > 3% | 7D, 3D |
| > 8% | 2D, 3D |
| > 12% | 1D |

张数乘数 ×0.8（比常规定仓更保守）。

### 12.2 捡尸体（`carcass.py`）

- ATM IV ≥ 100%
- 近 ATM 周 Put spread ≥ 8%
- 效果：放宽最低权利金（×0.5）、`premium_only` 选最贵腿、IV 乘数最高 3×、日权止盈 65%

---

## 13. Deribit 接入层

### 13.1 `DeribitRest`（`deribit/rest.py`）

- JSON-RPC over HTTP，`/api/v2/{method}`
- `testnet: true` → `https://test.deribit.com`
- 私有接口：HMAC-SHA256 签名

### 13.2 主要 API 调用

| 用途 | Method |
|------|--------|
| 期权链 | `public/get_instruments`, `public/get_book_summary_by_currency` |
| 行情 | `public/ticker` |
| 账户 | `private/get_account_summary` |
| 持仓 | `private/get_positions` |
| 下单 | `private/buy`, `private/sell` |
| MM 模拟 | `private/simulate_portfolio` |

### 13.3 Inverse Perp 公式（`models/perp.py`）

```python
# 目标 1 BTC 敞口所需张数
contracts = btc_amount * spot / contract_size_usd   # BTC: 10

# 多头单日 PnL（BTC）
pnl = contracts * contract_size_usd * (1/P_prev - 1/P_curr)
```

---

## 14. 实盘执行

**入口**：`run_trade.py`（21 行薄壳）/ `python -m run_trade` / wheel 安装后 `cot`——实现拆分在 `run_trade/` 包：`cli.py`（子命令+main）、`executor.py`（`run_strategy` 编排）、`live_state.py`（状态采集/持久化/adopt）、`margin_gate.py`（下单前 MM 闸门）。

### 14.1 子命令

| 命令 | 作用 |
|------|------|
| `--status` | 读 `wheel_journal.json` 最后一笔，打印阶段与持仓 |
| `--account` | Deribit 账户摘要 + 已提交目标的压力损失与交易所 MM（分列，不合成） |
| `--chain` | 期权链合约数、到期范围 |
| `--plan` | Step1(deribit)→2→3，生成调仓计划（不下单） |
| `--execute` | 真实权益 sizing、目标双闸门预检、逐腿成交确认与最终仓位核对；主网须键入 `MAINNET` 或传 `--yes-mainnet` |
| `--adopt-state` | 首次接管已有账户仓位，写入本地实盘状态基线；strategy 与仓位不一致时先尝试收敛，失败才清空 |
| `--monitor` | 只读风控巡检（`run_trade/monitor.py`）：有告警退出码 2，供 cron 每 15 分钟运行 |

### 14.2 执行流程 `run_strategy`

1. 获取 `output/live/execution.lock` 非阻塞进程锁；已有实盘进程时立即停止
2. 查询永续合约规格、账户权益、期权与永续实际持仓；失败时真实执行直接停止
3. 将真实 `equity` 注入配置，再执行 Step1(deribit，写独立的 `output/live/option_chain.pkl`，并回填交割价 + DVOL 历史) → Step2
4. 运行时刻守卫：早于「决策日 + `wheel.decision_hour_utc`」（默认 09:00 UTC，08:00 交割之后）`--execute` 拒绝执行
5. 核对 `output/live/execution_state.json`；已有仓位但无状态时要求先 `--adopt-state`。有 committed strategy → 单日 propose；无 → 以交易所实际仓位重建策略状态（`strategy_from_positions`）后单日 propose（不做历史重放）。已到期腿按其自身到期日的 Deribit 交割价结算，缺价时 `--execute` fail-closed。上一轮停在 partial 且是前一天及更早时，先自动收敛（`run_trade/convergence.py`，规则见 `execution/strategy_state.py::converge_partial_strategy`）：以 committed strategy 与 partial 时保存的 `pending_strategy` 为元数据来源，按交易所实际仓位重建 strategy，`--execute` 写回并记 `audit_log`，`--plan` 只在内存中使用。committed strategy 与交易所仍不一致（F4）时拒绝决策；拒绝时按实际仓位走紧急减仓通道（`run_trade/emergency.py`），压力损失超过 `emergency_reduce_limit` 只买回空头期权。**只有状态一致性 / 自动收敛类失败（`run_trade/state_errors.py::StateConsistencyError`）进该通道**——含本地状态内容非法（确是状态文件、合法 JSON、字段损坏：`load()` 抛 `StateContentError`，`LiveExecutionState.content_problems` + `strategy_problems` 试解析，复审 B-2）与冷启动时交易所仓位无法表示（`UnrepresentablePositionsError`，与收敛同口径，复审 B-1）；状态文件本身不可用（不可读 / JSON 损坏 / 不是状态文件 / 只剩 `.bak`，`execution/live_state.py::StateReadError`，深审 P3-5）拒绝执行、不冷启动、也不进该通道，须人工恢复；propose 阶段的行情 / 快照 / 交割价 / 策略内部异常，以及收敛所需的行情取不到（`MarketDataUnavailable`），照旧拒绝本轮但不下任何单（复审 B1）
6. 下单前双闸门（`run_trade/margin_gate.py`）：目标压力损失 ≤ 上限 × 权益（目标压力高于当前压力时上限为 new_risk，否则为 max(new_risk, emergency)，与 `size_short_leg` 一致），且 `simulate_portfolio(add_positions=false)` 维持保证金 ≤ `exchange_mm_limit` × 权益；任一不过，仅当目标压力 ≤ 当前、交易所 MM ≤ 当前、且结构上只减不加（无新合约）时放行；目标 MM 取不到时只放行纯降风险目标（ADR live-execution-path D-5 2026-12-15 修订）。降风险豁免另有独立覆盖约束：短 Put 的 USD 覆盖不得减少，除非目标仍满足配置下限（`wheel.allow_naked_puts=false` 时须满覆盖，审计 B-10）。账户权益、spot、交易所 MM 或压力估算非有限时一律按不可用 fail-closed（审计 B-09）。**已知限制（审计 B-11）**：闸门按整个目标判定，目标里旧短腿的买回与新腿同在一个被拒目标时，买回也不执行，且不进紧急通道；此时单列 ERROR 告警「整体拒绝了本轮目标，其中包含可独立执行的旧短腿买回」，同一输入重试结果相同，须人工评估是否手动买回（不把闸门失败改成自动买回）
7. 按降风险屏障顺序成交：A 买回短腿 → Perp 减仓 → B 买保护腿 → Perp 加仓 → C 卖旧长腿 → D 开新短腿（F3，`specs/tla/RebalanceOrdering.tla`）。A、B 或 Perp 任一未足额确认即拉下屏障，之后只继续 A/B；Perp 反转拆成「平到 0」与「开新仓」两段
8. 每笔限价单轮询 `get_order_state` 至 `filled`，超时尝试取消；撤单失败先复查订单状态（成交竞态按成交入账），仍挂着才判定为未完成
9. 最后重新查询完整仓位，保存 confirmed/partial 状态、成交明细与累计期权成交现金流；默认同一 UTC 日期不重复生成目标

### 14.3 OptionsRebalancer

- 对比交易所 `current` vs `target`，生成买卖订单
- 限价单：mid ± `limit_offset_pct`（默认 2%）
- 按交易所 `min_trade_amount` 与 tick size 校验数量、对齐价格
- 顺序：平短仓（A）、买保护腿（B）、卖旧长腿（C）、开新短仓（D）；Perp 由 `phase_hooks` 插在 B 之前（减仓）与 C 之前（加仓）；多空反转拆成平仓与开仓两笔
- 相关挂单存在时停止；下单响应必须确认 `filled`，提交成功不等于调仓成功
- 干跑/实盘由 CLI 决定：`--plan` 钉死 `dry_run=True`、`--execute` 钉死 `dry_run=False`（`execution.dry_run` 配置值在这两条路径不生效——防误降级设计）
- 真实执行失败后保存 partial 实际状态，下次运行先做状态核对。

### 14.4 凭证配置

```bash
cp config/account.example.yaml config/account.yaml
# 填入 api_key / api_secret，建议 testnet: true
```

`common.load_config()` 自动 deep-merge `account.yaml` 覆盖 `default.yaml`。
安装为 wheel 时可通过 `CRYPTO_OPTIONS_CONFIG_DIR` 和 `CRYPTO_OPTIONS_OUTPUT_DIR` 覆盖配置、输出目录；源代码运行默认仍使用项目内 `config/`、`output/`。

### 14.5 模拟交易所

`scripts/sim_exchange/`（说明见该目录 `README.md`）：行情取自 testnet public 接口（或 `--offline` 固定行情），账户与下单在本地模拟，可注入一次性故障（响应丢失、未落地、部分成交、撤单竞态）。

- `python -m scripts.sim_exchange run --execute` 在模拟账户上跑真实 CLI；
- `python -m scripts.sim_exchange scenarios --offline` 跑 8 个故障场景 + 下单顺序 + 降风险屏障，逐笔核对 fills 与落盘仓位；`tests/test_sim_exchange.py` 在 CI 中运行它；
- `python -m scripts.sim_exchange testnet-ordering` 在真实 testnet 账户上核对下单顺序、屏障，以及真实盘口上的部分成交 → 超时撤单 → partial。

输出写在 `output/sim_exchange/`，不碰 `output/live/`。

---

## 15. 配置参考

完整默认见 `config/default.yaml`。关键项：

### 15.1 账户与保证金

```yaml
account:
  equity_btc: 1.0              # 回测权益；实盘读 API

margin:
  new_risk_limit_calm: 0.35     # 平时新开风险的压力损失预算（§11.3）
  new_risk_limit_volatile: 0.20 # 波动时（更紧）
  emergency_reduce_limit: 0.75  # strict：超此线强制买回短腿 / 缩减 perp
  exchange_mm_limit: 0.50       # 实盘闸门：交易所维持保证金 / 权益
  leg_notional_pct: 1.0         # 每腿目标名义 = 权益 × 此值
  contracts_per_leg: 1.0        # leg_notional_pct=0 时的绝对张数
  min_contracts: 0.1            # 支持 0.25x / 0.5x IV sizing
  tail_mm_offset: 0.35         # 有远期 Put 时卖 Put MM 折扣
  # itm_put_mm_factor 已删除（legacy，配置会告警并忽略）

risk:
  strict: true                  # 超预算时阻止新增卖权；超紧急线强制买回短腿、再缩减 perp
```

### 15.2 因子

```yaml
factor:
  iv_rank_window: 60
  iv_rank_min: 0.30            # 卖单门控
  volatile_iv_rank: 0.95
  volatile_iv_jump: 0.12
  volatile_move_sigmas: 2.5    # legacy 绝对阈值 volatile_daily_move 仍可显式配置
```

### 15.3 Wheel

```yaml
wheel:
  min_sell_premium_btc: 0.01
  weekly_dte: 7
  daily_max_dte: 3
  volatile_daily_take_profit_pct: 0.80
  put_delta: 0.25
  call_delta: 0.25
  allow_naked_puts: false      # BTC 本位：Put 只能在持有 USD 覆盖内卖出
```

### 15.4 尾部

```yaml
tail:
  enabled: true
  put_delta: 0.12
  far_dte: 60
  rollover_dte: 14
  min_premium_btc: 0.005
  premium_pct_to_tail: 0.50
  force_hedge_on_short_put: true
```

### 15.5 执行

```yaml
execution:
  order_type: limit
  limit_offset_pct: 0.02
  perp_order_type: market
  perp_limit_offset_pct: 0.002
  min_order_value: 0.001
  rebalance_threshold: 0.10
  fill_timeout_seconds: 15
  fill_poll_interval_seconds: 0.5
  order_label_prefix: "cot"
  one_decision_per_day: true
```

> `execution.dry_run` 已在 default.yaml 移除：干跑/实盘由 CLI 钉死
> （`--plan` → True、`--execute` → False），配置值不生效。
> `execution.rebalance_threshold` 为触发调仓与持仓对账失配的张数门槛（整数档比较，保留 `1e-9` 绝对浮点容差）；
> 设为 `0` 时任意 `> 1e-9` 的差额都会判失配并进入调仓规划，但实际产出订单仍需按合约步长向下量化后达到交易所 `min_trade_amount` 及 `min_order_value`。

### 15.6 回测成本

```yaml
backtest:
  option_trade_fee_btc: 0.0003
  option_trade_fee_cap_pct: 0.125
  option_slippage_pct: 0.02
  option_slippage_ticks: 1.0            # 成交价至少差 mark 1 个 Deribit tick
  option_delivery_rate: 0.00015
  option_delivery_cap_pct: 0.125
  perp_trade_fee_bps: 5.0
  perp_funding_rate_8h: 0.0             # 只持空 perp：0 是保守假设
  allow_delivery_price_proxy: false     # 审计 DC2 默认 fail-closed；synthetic smoke 由入口显式开启
```

### 15.7 数据与 walk-forward

```yaml
data:
  spot_alignment_median_tol: 0.01       # historical 包 spot 与快照 index_price 偏差中位数容差
  spot_alignment_max_tol: 0.08          # 单日最大偏差容差（防日 K 收盘价前视）

walk_forward:
  train_days: 60
  test_days: 20
  step_days: 20
  param_grid: {}                        # {"wheel.call_delta": [0.15, 0.25]}：每折 train 段按 objective 选参
  objective: sharpe_btc                 # sharpe_btc | cagr_btc | total_return_btc | calmar_btc
```

`param_grid` 为空时沿用配置参数——OOS 只防「整段一把梭」，不防「看过历史再定参数」；非空时 test 段的绩效才是真正的样本外（理论审查 #8）。每折选中的参数写入 `folds.csv` 的 `params` 列。

> Legacy 键（schema 兼容注册，**不在 default.yaml**）：`backtest.option_fee_btc_per_contract`
> （→ `option_trade_fee_btc`）、`backtest.perp_funding_rate_daily`（→ `8h = daily/3`）、
> `backtest.decision_hour_utc`（→ 唯一事实源 `wheel.decision_hour_utc`）。新配置勿用。

---

## 16. 输出产物

| 路径 | 说明 |
|------|------|
| `output/cache/option_chain.pkl` | Step1 研究缓存（synthetic / historical） |
| `output/live/option_chain.pkl` | 实盘（deribit 源）缓存：快照 + 交割价 + DVOL 历史，与研究缓存分离 |
| `output/cache/underlying_close.csv` | 标的收盘价 |
| `output/factor/factor_detail.csv` | atm_iv, iv_rank, regime（默认不落盘；需人工检查时设 `factor.write_detail_csv: true`） |
| `output/substrat/positions.csv` | 每日目标持仓矩阵 |
| `output/substrat/wheel_journal.json` | 结构化交易日志 |
| `output/substrat/strategy_ledger.csv` | 策略事件账本：strategy action、premium cashflow、intent、risk decision、paper fill |
| `output/live/execution_state.json` | 实盘目标、确认实际仓位、成交明细、累计期权成交现金流、待人工核对标志与 confirmed/partial 状态 |
| `output/live/execution_state.emergency.jsonl` | 紧急买回的下单意图、执行结果、持久化失败时的成交证据与核对确认记录 |
| `output/live/execution.lock` | `--execute` / `--adopt-state` 进程互斥锁文件；锁随进程退出自动释放 |
| `output/backtest/pnl.csv` | 回测 PnL 序列 |
| `output/backtest/ledger.csv` | 事件账本：交易、MTM、funding、NAV snapshot |

**journal 单条记录字段**：`date`, `phase`, `spot`, `iv_rank`, `regime`, `maintenance_margin_btc`, `mm_pct`, `premium_pool`, `strategy_action_count`, `intent_count`, `fill_count`, `rejected_count`, `wheel_actions`, `tail_actions`, `positions`。

---

## 17. 运行手册

### 17.1 环境

```bash
cd <repo 根目录>
# 推荐：uv（CI 同款，uv.lock 为唯一版本事实源；dev group 默认随 sync 安装）
uv sync
uv run python -m pytest
uv run ruff check .
# 或 pip（requirements*.txt 为兜底镜像，事实源在 pyproject）：
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

### 17.2 离线全流程

```bash
python run_all.py
```

预期：四步打印完成，`output/` 下生成全部产物。

### 17.3 分步调试

```bash
python step1_data.py
python step2_factor.py
python -m strategy.tail_engine.cli
python step4_backtest.py
```

### 17.4 查看 Wheel 状态

```bash
python run_trade.py --status
```

### 17.5 实盘计划（需 API）

```bash
python run_trade.py --plan
python run_trade.py --account   # 查看真实 MM 与压力损失
# 确认无误后：
python run_trade.py --execute   # 主网须键入 MAINNET；--execute 钉死 dry_run=False
python run_trade.py --monitor   # 只读巡检，告警退出码 2
```

cron（UTC）：每日 `5 9 * * *` 跑 `--execute --yes-mainnet`，每 15 分钟跑 `--monitor`
并按非零退出码告警——完整示例见 README「Live safety workflow / 实盘安全流程」。

### 17.6 待人工核对锁与成交证据修复

主状态 `manual_review_required=True` 或独立日志有待核对事件时，`--execute` 停止正常策略决策，
`--monitor` 告警。若状态一致性检查失败，系统仍可评估紧急风险，超线时仅允许 `reduce_only` 买回期权短腿。
修复前暂停自动调度，确认没有执行进程，另存主文件、`.bak` 和 `execution_state.emergency.jsonl` 原件。

**紧急下单与中断恢复**

每次紧急执行前先持久化一条 `emergency_reduce_intent`，其中有唯一的 `intent_id`、决策日和
`audit.orders` 计划。意图写失败会发出 CRITICAL 告警并停止下单，此时敞口可能仍在，须立即人工检查并处置。
即便执行成功，意图和同号 `emergency_reduce` 结果也会保留到人工采纳。主状态重读或保存失败时，
系统尝试在结果行记录 `persist_error` 和原始成交。主文件和日志在同一目录，磁盘故障可能同时影响两者。

- 若成交后两处都写失败，系统会发出含意图编号和可用成交证据的 CRITICAL 告警。磁盘上的意图仍会阻止自动开仓。
  外部告警也可能受磁盘故障影响，不能据此推定成交量。恢复存储后，先核对订单标签、挂单、逐笔成交、费用与持仓。
- 如果只有意图，保留意图原行，在日志末尾补一条结果。沿用意图的 `version`、`decision_date`、`intent_id`，
  设 `kind="emergency_reduce"`、`manual_review_required=true`，`at` 填补录时间，`audit.outcome` 写核对依据，
  `fills` 和 `option_cashflow_btc` 填核实后的完整成交与期权净额。仅在确认零成交后才填空列表和 0。
  已有结果时修复原结果，避免重复补录。编号缺失、重复、跨决策日或结果早于意图均无法采纳。
  不要自行添加确认行，也不要仅恢复 `.bak`。

**成交证据与余额核对**

1. 日志有 `valuation_error` 或非空 `raw_fills` 时，逐笔修正后并入该行已有的 `fills`，全部处理后再删除
   `raw_fills` 和 `valuation_error`。正成交的均价为空或两个价格字段都缺失时须查证价格。
   `option_cashflow_btc` 按该行全部期权成交的 `±数量×均价−|fee|` 求和，买为负、卖为正，永续不计入。
2. 主状态最近一次采纳后的 `audit_log` 中若有原始证据，每笔须与主文件或日志中唯一的修正成交匹配。
   正整数编号与对应字符串相同，空值、空白、`"None"`、`"null"` 均视为缺号。核对合约、正成交量和已知下单方向。
   同号成交的合约、方向、数量、价格或费用冲突时，先按交易所记录纠正账本与日志。
3. 缺号、同号冲突或经核实未成交的证据，先确保每笔真实成交已且仅已入账一次，再逐笔在 `audit_log` 末尾追加
   `{"kind":"unverified_fill_evidence_resolved","audit_index":3,"fill_index":1,"note":"核对依据与处理结果"}`。
   两个下标均从 0 开始，此例仅核销 `audit_log[3].raw_fills[1]`。说明必须非空，不能提前核销未来记录。
   旧式无下标说明仅兼容此前共一笔且无同号冲突的证据，多笔须逐笔指定，主状态说明无法代替独立日志修复。
4. 手工补主文件成交时同步更新 `gross_option_cashflow_btc`。采纳时将旧余额加日志去重增量与全部合并成交重算值比较，
   绝对差额超过 1e-9 BTC 即拒绝采纳并保留锁。日志各行净额也使用同一容差。
   确认账户无挂单后运行 `--adopt-state`。有待确认日志时，系统写入主状态、回读核对成交和余额，再确认这批事件。
   若确认失败，保留日志，核对后重新采纳，避免重复手工入账。

回归见 `tests/test_emergency_intents.py`、`tests/test_options_n1n2.py`。

**常规执行的下单意图日志（审计 B-07）**

常规 `--execute` 的成交先在内存，整轮结束才写主状态。每轮提交任何订单前先向
`execution_state.intents.jsonl` 追加一条 `execution_intent`（`intent_id`、决策日、逐条订单的合约 / 方向 /
数量 / 确定性 label、涉及合约、`submitted_after_ms`）；主状态（confirmed 或 partial）保存成功后再追加同号
`execution_result`。意图写不进去则本轮不下单。进程在下单与落盘之间被强杀时，主文件只剩上一次成功保存的
旧检查点（可能是旧 confirmed，甚至没有文件），**不会**自动变成 partial；此时意图没有结果行：

- `--execute` 按状态一致性失败拒绝策略决策（降风险通道仍按交易所仓位评估），`--monitor` 告警；
- `--adopt-state` 按意图涉及的合约与 `execution.order_label_prefix` 前缀清扫 `submitted_after_ms`（减 60 秒偏差）
  之后的交易所订单历史。本地 fills（含已合并的独立降风险日志）未记录或数量不符的成交逐笔列出并拒绝采纳；
  清扫失败或历史回包装满却未覆盖到意图时刻同样拒绝。按交易所记录把这些成交（同 `order_id`）补入主状态
  `fills` 并同步 `gross_option_cashflow_btc` 后重跑；清扫无缺口时采纳落盘并追加 `execution_intent_acknowledged` 行。
  - **首次运行尚无 `execution_state.json` 即在成交后被强杀（审计 N-07）**：先手工新建最小合法 v2
    `status="partial"` 主状态文件填入已成交 `fills` 与对应 `gross_option_cashflow_btc`，再运行
    `--adopt-state`（切勿在未入账 `fills` 前手工追加 `execution_intent_acknowledged`，否则会以空 `fills`
    采纳丢失首轮权利金）：
    ```json
    {
      "version": 2,
      "decision_date": "<YYYY-MM-DD>",
      "status": "partial",
      "desired_positions": {},
      "actual_positions": {},
      "fills": [
        {"instrument": "<合约>", "action": "sell", "order_id": "<order_id>", "filled_amount": 0.1, "average_price": 0.02, "fee": 0.00003}
      ],
      "gross_option_cashflow_btc": 0.00197,
      "phase": "adopted",
      "regime": "normal",
      "strategy": null,
      "manual_review_required": false
    }
    ```
- 清扫无法完成（订单历史查询失败、已到期合约查不到、回包截断）时，人工逐笔核对交易所成交并确认已全部入账后，
  可在日志末尾手工追加一行确认：`{"version":1,"kind":"execution_intent_acknowledged","at":"<UTC ISO 时间>",
  "intent_ids":["<intent_id>"],"note":"核对依据"}`，再运行 `--adopt-state`。
- 日志损坏（JSON、版本、编号重复或无法配对）一律拒绝执行与采纳，须人工修复；不要删除意图行。

回归见 `tests/test_audit_b05_b08.py`。

**旧版本升级**：主状态缺少 `manual_review_required` 键时，如果历史中有紧急执行记录、之后又没有采纳审计，
升级后会自动加锁（fail-closed）。旧版采纳在仓位一致、策略为空或收敛失败时不写审计，
因此即使当时已经人工采纳，升级后也可能需要再运行一次 `--adopt-state`。

---

## 18. 与 us_equity_trader 的关系

| 项目 | 关系 |
|------|------|
| **us_equity_trader** | 兄弟项目，结构相似（step1–4 + common.py）；美股 IBKR vs 本系统 Deribit |
| **crypto_options_trader** | 独立的 BTC inverse short-vol 实现，不依赖兄弟项目运行 |

```
四步流水线 ──► us_equity_trader（美股现货）
             └──► crypto_options_trader（BTC inverse short-vol）
```

---

## 19. 术语表

| 术语 | 含义 |
|------|------|
| Synthetic short-vol | 本策略产品名：短端卖权 + 合成 Perp + wing |
| Wheel（兼容名） | 历史状态机文件名；经济含义见 short-vol，非美股接货 Wheel |
| Synthetic exposure lot | 到期 Put 对应开出的 Perp 批次 |
| Short premium leg | 收取权利金的短期卖出期权 |
| Protective wing | 与短腿匹配的远端保护期权 |
| Settlement | 交易所现金交割事件（非 assignment） |
| IV Rank / percentile | 近窗分位数；勿与经典 (cur-low)/(high-low) 混用 |
| Regime | 市场状态：normal / volatile |
| 日权 / 周权 | DTE ≤3 / ~7 天的卖单 |
| 溢价池 | PremiumPool，累计权利金按预算买尾部 |
| 捡尸体 | 极高 IV + 薄盘口时激进卖贵权 |
| MM | max(span_lite, scenario_shock, delivery_risk_floor) 维持保证金近似 |
| Inverse Perp | 币本位永续，盈亏以 BTC 结算 |
| smoke test | synthetic 回测标签；非收益结论 |

---

## 20. 已知限制与扩展建议

### 20.1 当前限制

1. **回测**：费率表已落地，但正式 research 仍缺完整历史 chain/funding；synthetic 仅 smoke。
2. **合成数据**：回撤偏浅，下跌分批 / 捡尸体日志可能很少。
3. **单标的**：默认仅 BTC；ETH 需扩展 universe 与 perp 配置。
4. **Wing 双边**：可同时持有 Put+Call wing（§0.14 修复后）。
5. **Greeks**：Deribit 链缺 Delta 时用 mark IV 和 Black-Scholes 近似。
6. **实盘**：干跑/实盘由 CLI 决定（`--plan` / `--execute`），`execution.dry_run` 配置值不生效；上线前须 testnet 端到端验证。
7. **回测口径变更（复审 R8 / C5）**：强制减仓联动量化同样作用于回测。`simulate_wheel_with_tail` 调用的也是
   `propose_live_day`，因此永续向 0 取整到整张，买回量按 `max(min_contracts, rebalance_threshold)` 网格向上取整。
   配置数值没有变化，但 R8 之前与之后的历史回测结果，在强制减仓日会有细微差异。

### 20.2 扩展建议

| 方向 | 建议落点 |
|------|----------|
| 接实时 index | `step1_data.fetch_deribit_chain` 内已封装 `public/get_index_price`，扩展时复用 |
| 手续费 | 将固定费率升级为按 Deribit fee schedule / maker-taker 档位动态计算 |
| 多账户 | `account.yaml` 多 profile + `load_config` 参数化 |
| 定时日终 | cron 09:05 UTC 调 `--execute --yes-mainnet`（或 `--plan` + 人工确认），另每 15 分钟 `--monitor` |
| 告警 | 参考 `us_equity_trader/utils/feishu.py` 推送 journal |
| 更真回测 | Deribit 历史 tick 或 Tardis 数据替换 synthetic |

---

## 附录 A：单日决策数据流（示例）

```
underlying_close[date] = 92,000
iv_rank = 0.42, regime = normal, phase = CASH

→ iv_rank >= 0.30 ✓
→ _sell_candidates → [("P", "weekly")]
→ pick_sell_leg → BTC-7D-90000-P, mark=0.012 BTC
→ size_short_leg → 1 张（MM 未超限）
→ credit 0.012 BTC 到 PremiumPool
→ phase → SHORT_PUT

若同日 tail 逻辑触发且 force_hedge：
→ pick_tail_leg → BTC-60D-75000-P
→ debit 溢价池买 1 张远期 Put
→ 卖 Put MM 估算 ×0.65
```

---

## 附录 B：`run_wheel_day` 与配置键对照

| 配置键 | 代码变量 | 作用 |
|--------|----------|------|
| `factor.iv_rank_min` | `WheelConfig.iv_rank_min` | 卖单门控 |
| `wheel.min_sell_premium_btc` | `min_sell_premium_btc` | 最低权利金 |
| `wheel.weekly_dte` | `weekly_dte` | 周权目标 DTE |
| `wheel.daily_max_dte` | `daily_max_dte` | 日权上限 DTE |
| `wheel.volatile_daily_take_profit_pct` | 日权止盈线 |
| `margin.new_risk_limit_*` | `MarginConfig` | 新开风险的压力损失预算（`max_mm_pct_*` 为 legacy 默认值来源） |
| `margin.leg_notional_pct` | `MarginConfig.leg_target_contracts()` | 每腿目标名义随权益缩放 |
| `margin.stress_*` / `crash_*_shock` | `models.margin.crash_shock_pct` | 持有期崩盘深度 |
| `tail.*` | `TailConfig` | 尾部套保 |

---

*文档结束。问题或变更请同步更新本文件与 `README.md`。*
