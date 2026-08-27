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

| 持仓 | 买 | 原因 |
|------|-----|------|
| 卖 Put（Wheel） | **Put** | 对冲下行；**长 Put 降低卖 Put 保证金** |
| 多 Perp | **Put** | 对冲崩盘 |
| Perp + 卖 Call | **Put** | 上行被 Call 封顶，仍防下行 |
| 纯裸卖 Call、无 Perp | Call | 防无限上行（本系统少见） |

**你的场景**：卖 Put 时用**远期 Put 套保压保证金** → 默认且优先买 **Put**。

## Wheel 四阶段

1. `CASH` → IV rank ≥ 30% → 卖 Put 收租（权利金 ≥ 0.01 BTC）
2. `SHORT_PUT` → 周期 Put 到期 ITM 现金结算 → 多 Inverse Perp
3. `LONG_PERP` → 卖 Covered Call
4. `SHORT_CALL` → 周期 Call 到期 ITM 现金结算 → 平 Perp → 回 `CASH`

## 仓位与保证金

| 参数 | 默认 | 含义 |
|------|------|------|
| `account.equity_btc` | 1.0 | 账户权益（回测）；实盘读 Deribit API |
| `margin.contracts_per_leg` | 1.0 | 每腿**目标**张数 |
| `margin.new_risk_limit_calm` | **10%** | 平时新开仓 MM / 权益 上限 |
| `margin.new_risk_limit_volatile` | **5%** | 急剧波动时新开仓上限（更紧） |

> `max_mm_pct_calm/volatile` 为 legacy 键：运行时门控走 `new_risk_limit_*`
> （仅在 `new_risk_limit_*` 缺省时充当默认值来源）。
> MM = max(span_lite, scenario_shock, delivery_risk_floor)——见 `docs/design/deep-crash-margin-floor.md`。

开仓前估算 Portfolio Margin（PM 近似）。若加仓后 MM% 超过当前 regime 的上限，自动缩减张数或跳过该腿。

- **远期长 Put** 套保 → 卖 Put 的 MM 按 `tail_mm_offset` 折扣（默认 35%）
- 实盘 `python run_trade.py --account` 可看 API 返回的真实 `maintenance_margin`

> 回测里期权 `mark_price` 统一按 BTC 计价；`contracts_per_leg` 是每腿数量乘数。实盘下单前以 Deribit instrument 的 `contract_size`、最小下单量和当前 `mark_price` 为准。

## 卖单选合约（你的习惯）

| 市场状态 | 卖什么 | 权利金 | 平仓 |
|----------|--------|--------|------|
| **平时** | 周期权 ~7 天 | ≥ 0.01 BTC | 持有至到期；ITM 到期后现金结算并切换 Wheel 阶段 |
| **急剧波动** | **Put + Call 双边**，日权 ≤3D + 周期权 | ≥ 0.01 BTC | 日权盈利 **≥80%** 止盈；周期权走 Wheel |

急剧波动时双边收租（Short Strangle），Vega 抬升时日权权利金厚，赚到 80% 即可止盈。

## 笔记落地功能（options-trading-2024）

| 优先级 | 模块 | 作用 |
|--------|------|------|
| P0 | `deribit/portfolio_margin.py` | 实盘 `simulate_portfolio`；离线 ITM Put≈-F 备兑 MM |
| P1 | `strategy/iv_sizing.py` | IV 30/50/80/250% 档位调节张数 |
| P1 | `strategy/trend.py` | 波动单边时平逆风 Put/Call |
| P2 | `strategy/vol_attribute.py` | 短 RV 高→偏日权，低→偏周期权 |
| P2 | `strategy/carcass.py` | 高 IV + 薄盘口 → 捡尸体模式 |
| P3 | `strategy/rollover.py` | 尾部滚动：盘口/定价/资金三判断 |
| P3 | `strategy/drawdown_puts.py` | 下跌分批卖 Put：7→3→2→1 天 |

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
  new_risk_limit_calm: 0.10
  new_risk_limit_volatile: 0.05
  contracts_per_leg: 1.0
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
python run_trade.py --execute       # PM 预检、逐腿确认成交、最终仓位核对
```

`--execute` 采用 fail-closed：账户/持仓/挂单/合约规格/目标组合 PM 任一查询失败都会停止。期权执行顺序为平空头、买保护腿、卖旧长腿、开新空头；限价单必须达到 `filled`，超时会尝试取消，取消失败会明确进入 partial 状态。实际持仓、目标、成交均价、订单号和不受成交审计条数截断影响的累计期权成交现金流保存在 `output/live/execution_state.json`，默认同一 UTC 日期只生成一次策略目标；进程锁阻止同一输出目录下并发执行或并发采纳状态。

安装为 wheel 后，可用 `CRYPTO_OPTIONS_CONFIG_DIR` 指向包含 `default.yaml`/`account.yaml` 的配置目录，用 `CRYPTO_OPTIONS_OUTPUT_DIR` 指向可写输出目录。wheel 提供 `cot` 控制台入口（`run_trade.py` 本身不进 wheel——与 `run_trade/` 包同名冲突）；`python -m run_trade` 同样可用。

策略阶段输出 `output/substrat/strategy_ledger.csv`，记录 strategy action、premium cashflow、trade intent、risk decision 和 paper fill；Step3 现金汇总以 `premium_cashflow` 为准，`paper_fill` 只做成交审计。strict 风控下若 MM 超限，会强制买回 short option 降风险。回测输出包括 `output/backtest/pnl.csv` 和可审计事件账本 `output/backtest/ledger.csv`；账本记录 option trade、option MTM、perp MTM、perp funding、perp rebalance 与 NAV snapshot。

## Inverse Perp

仅 `BTC-PERPETUAL`（币本位）。内部张数 = `btc × spot / 10`；PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC。Deribit API 边界使用 `contracts` 下单；API 返回的 USD `size` 会除以 `contract_size` 后再转回内部张数。
