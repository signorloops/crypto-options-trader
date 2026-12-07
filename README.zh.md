# Crypto Options Trader — Wheel 收租 + 远期 Put 套保

[English](README.md) | [简体中文](README.zh.md)

> **Wheel 刷现金流** → 溢价池拨款 → **买远期 OTM Put 压保证金、防尾部**

📖 **完整项目文档**：[docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md)（架构、流水线、Wheel 状态机、保证金、配置、实盘手册）

## 策略架构（双引擎）

```
┌─────────────────────────────────────────────────────────┐
│  引擎 A：Wheel 收租（中间分布）                           │
│  卖近月 Put → Perp 接管 → 卖 Covered Call → 平仓 → 循环   │
│  权利金 → PremiumPool                                   │
└────────────────────────┬────────────────────────────────┘
                         │ 拨款
                         ▼
┌─────────────────────────────────────────────────────────┐
│  引擎 B：尾部套保                                         │
│  买远期深 OTM Put（默认）                                 │
│  目的：压卖 Put 保证金 + 对冲 Perp/尾部暴跌                │
└─────────────────────────────────────────────────────────┘
```

## 尾部 Call vs Put 怎么选？

默认且优先买 **Put**：远期长 Put 既对冲下行，**又能折扣卖 Put 保证金**（`tail_mm_offset`）；双边都卖时 Put/Call 双翼齐买，只有纯裸卖 Call、无 Perp 时才单买 Call（本系统少见）。逐持仓的完整选型表见 [docs/PROJECT_GUIDE.md § 10.2](docs/PROJECT_GUIDE.md#102-尾部选型strategytailpy)。

## Wheel 四阶段

1. `CASH` → IV rank ≥ 30% → 卖 Put 收租（权利金 ≥ 0.01 BTC）
2. `SHORT_PUT` → 周期 Put 到期 ITM 现金结算 → 多 Inverse Perp
3. `LONG_PERP` → 卖 Covered Call
4. `SHORT_CALL` → 周期 Call 到期 ITM 现金结算 → 平 Perp → 回 `CASH`

## 仓位与风险预算

| 参数 | 默认 | 含义 |
|------|------|------|
| `account.equity_btc` | 1.0 | 账户权益（回测起点）；实盘读 Deribit API；研究定仓跟随模拟 NAV |
| `margin.leg_notional_pct` | 1.0 | 每腿目标名义 = 权益 × 此值（BTC，1 张 = 1 BTC）；`0` = 用绝对张数 `contracts_per_leg` |
| `margin.new_risk_limit_calm` | **35%** | 平时新开风险的压力损失预算 |
| `margin.new_risk_limit_volatile` | **20%** | 急剧波动时新开风险预算（更紧） |
| `margin.emergency_reduce_limit` | **75%** | 超此线 strict 模式先买回短腿、不够再缩减 perp |
| `margin.exchange_mm_limit` | **50%** | 实盘闸门：Deribit `simulate_portfolio` 维持保证金 / 权益 上限 |

**预算量的是什么。** 本地风险数字是**压力损失**：组合在一个与持有期挂钩的崩盘情景下会亏多少 BTC——深度 `1 − exp(−k·σ·√T)`，`k=5`、`σ = max(80%, 该腿 IV)`、`T` = 短腿剩余期限，夹在 `[30%, 90%]`。7 天周权按 ≈ −42.5% 计价（约等于 2020-03 / 2021-05 的周度最大跌幅），30 天按 ≈ −67%。所以 `new_risk_limit_calm: 0.35` 读作「持仓期内一次 5σ 级崩盘最多亏 35% 权益」。这是风险偏好旋钮，**不是**交易所保证金率；保证金可行性另用 Deribit 自己的数字校验（`exchange_mm_limit`）。想复现旧「固定 −90%」口径：`crash_min_shock = crash_max_shock = 0.9`（届时策略几乎不开仓——这正是 2026-12 硬伤 #1）。详见 `docs/design/deep-crash-margin-floor.md`（D-6/D-7）。

> `max_mm_pct_calm/volatile`、`pm_divergence_tolerance` 为 legacy 键。
> 压力损失 = max(span_lite, scenario_shock, delivery_risk_floor)。

- **远期长 Put** 套保 → 卖 Put 的 MM 按 `tail_mm_offset` 折扣（默认 35%）
- 实盘 `python run_trade.py --account` 并列展示交易所 `maintenance_margin` 与已提交目标的压力损失

> 回测里期权 `mark_price` 统一按 BTC 计价。实盘下单前以 Deribit instrument 的 `contract_size`、最小下单量和当前 `mark_price` 为准。

## 卖单选合约（你的习惯）

| 市场状态 | 卖什么 | 权利金 | 平仓 |
|----------|--------|--------|------|
| **平时** | 周期权 ~7 天 | ≥ 0.01 BTC | 持有至到期；ITM 到期后现金结算并切换 Wheel 阶段 |
| **急剧波动** | **Put + Call 双边**，日权 ≤3D + 周期权 | ≥ 0.01 BTC | 日权盈利 **≥80%** 止盈；周期权走 Wheel |

急剧波动时双边收租（Short Strangle），Vega 抬升时日权权利金厚，赚到 80% 即可止盈。

## 笔记落地功能（options-trading-2024）

七个子策略模块按 P0–P3 优先级接入——实盘 PM simulate（P0）、IV 档位定仓与逆风减腿（P1）、tenor 偏好与捡尸体（P2）、尾部滚动与下跌分批（P3）。权威的模块/触发条件表见 [docs/PROJECT_GUIDE.md § 12](docs/PROJECT_GUIDE.md#12-子策略模块笔记落地)。

## 尾部规则

- 目标：~60 DTE、~12Δ 远期 Put
- 溢价池 ≥ `min_premium_btc` 时拨款购买
- **有卖 Put 时强制套保**（`force_hedge_on_short_put`），透支不超过 `tail.max_negative_premium_btc`（默认 0=严格预算；超额时缩量或拒单）
- 剩余 DTE < 14 天滚动

## 配置

```yaml
account:
  equity_btc: 1.0

margin:
  new_risk_limit_calm: 0.35      # 压力损失预算，见「仓位与风险预算」
  new_risk_limit_volatile: 0.20
  emergency_reduce_limit: 0.75
  exchange_mm_limit: 0.50
  leg_notional_pct: 1.0
  min_contracts: 0.1

risk:
  strict: true

factor:
  volatile_iv_rank: 0.65      # 高于此 → 急剧波动
  volatile_iv_jump: 0.12
  volatile_daily_move: 0.03

wheel:
  sell_mode: premium
  min_sell_premium_btc: 0.01
  weekly_dte: 7
  daily_max_dte: 3
  volatile_daily_take_profit_pct: 0.80
  put_delta: 0.25
  max_sell_delta: 0.35

tail:
  put_delta: 0.12
  far_dte: 60
  min_premium_btc: 0.005
  premium_pct_to_tail: 0.50
  force_hedge_on_short_put: true

execution:
  order_type: limit
  perp_order_type: market

backtest:
  option_trade_fee_btc: 0.0003
  option_slippage_pct: 0.02
  perp_funding_rate_8h: 0.0
```

## 运行

```bash
python run_all.py
python run_trade.py --status
python -m pytest
ruff check .
```

### 实盘安全流程

```bash
python run_trade.py --plan          # 查询真实权益并生成计划，不下单
python run_trade.py --adopt-state   # 仅首次接管已有账户仓位时使用
python run_trade.py --execute       # 主网需键入 MAINNET 确认（或传 --yes-mainnet）
python run_trade.py --monitor       # 只读风控巡检；有告警退出码 2
```

`--execute` 采用 fail-closed：账户/持仓/挂单/合约规格/目标组合 PM 任一查询失败都会停止。早于 `wheel.decision_hour_utc`（默认 09:00 UTC，Deribit 08:00 交割之后）拒绝执行；已到期腿缺少**其自身到期日**的 Deribit 交割价时拒绝结算。下单前闸门分别校验两个数：目标组合压力损失 vs 风险预算、Deribit 模拟维持保证金 vs `exchange_mm_limit`。期权执行顺序为平空头、买保护腿、卖旧长腿、开新空头；限价单必须达到 `filled`，超时会尝试取消（撤单输给成交的竞态会复查订单状态按成交入账），取消失败会明确进入 partial 状态。实际持仓、目标、成交均价、订单号和累计期权成交现金流保存在 `output/live/execution_state.json`；实盘行情写独立 cache（`output/live/option_chain.pkl`），不再覆盖研究 cache。默认同一 UTC 日期只生成一次策略目标；进程锁阻止同一输出目录下并发执行或并发采纳状态。

**首次运行。** 没有 committed strategy 时，以账户**真实仓位**为起点（空仓 → 空状态；`--adopt-state` 之后 → 仓位重建为策略短腿/翼/perp）做单日决策，不再重放历史取终态。策略无法表示的仓位（空头 perp、同向多条多头期权、期权链里找不到的合约）直接拒绝，而不是被 diff 静默平掉。

**历史数据。** deribit 源的 step1 回填 `data.history_backfill_days`（默认 120）天的交割价（价格历史 + 结算价）与 DVOL 指数（IV rank 历史），首次实盘即可计算 IV rank 与趋势。

**定时运行（cron，UTC）：**

```cron
# 每日决策：09:00 UTC 决策时刻之后几分钟
5 9 * * *    cd /path/to/repo && .venv/bin/python run_trade.py --execute --yes-mainnet >> output/live/cron.log 2>&1
# 每 15 分钟巡检；非零退出 → 告警（MAILTO 或自备的通知包装脚本）
*/15 * * * * cd /path/to/repo && .venv/bin/python run_trade.py --monitor >> output/live/monitor.log 2>&1 || echo "crypto-options monitor alert"
```

`--monitor` 从不下单。以下任一情况退出码 2：交易所 MM 超 `exchange_mm_limit`、按当前指数价重算的压力损失超 `emergency_reduce_limit`、本地状态与交易所仓位不一致、上次执行停在 `partial`、有残留挂单、决策时刻 1 小时后今天仍未成功决策。告警后如何处置留给人。

安装为 wheel 后，可用 `CRYPTO_OPTIONS_CONFIG_DIR` 指向包含 `default.yaml`/`account.yaml` 的配置目录，用 `CRYPTO_OPTIONS_OUTPUT_DIR` 指向可写输出目录。wheel 提供 `cot` 控制台入口（`run_trade.py` 本身不进 wheel——与 `run_trade/` 包同名冲突）；`python -m run_trade` 同样可用。

策略阶段输出 `output/substrat/strategy_ledger.csv`，记录 strategy action、premium cashflow、trade intent、risk decision 和 paper fill；Step3 现金汇总以 `premium_cashflow` 为准，`paper_fill` 只做成交审计。strict 风控下若压力损失超 `emergency_reduce_limit`，先强制买回 short option，仍不够则把多头 perp 缩减到线内（止损）。研究定仓跟随模拟 NAV（`NavTracker` 与策略同步记账），亏损之后的仓位会像实盘一样缩小。回测输出包括 `output/backtest/pnl.csv` 和可审计事件账本 `output/backtest/ledger.csv`；账本记录 option trade、option MTM、perp MTM、perp funding、perp rebalance 与 NAV snapshot。

> **关于结果。** 合成数据（`data.source: synthetic`）只是 smoke test：肥尾 + 跳跃收益、显式的波动率风险溢价参数（`vrp`，默认 10%）、Put 偏斜、类 Deribit 行权价网格。它显示的任何 edge 都是生成器的输入，不是证据。唯一能支撑收益结论的是 Deribit 历史期权链（如 Tardis.dev `options_chain` 导出后转成 `data.historical_path` 数据包），经 `run_walk_forward.py --bundle` 样本外评估。

## Inverse Perp

仅 `BTC-PERPETUAL`（币本位）。内部张数 = `btc × spot / 10`；PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC。Deribit API 边界使用 `contracts` 下单；API 返回的 USD `size` 会除以 `contract_size` 后再转回内部张数。
