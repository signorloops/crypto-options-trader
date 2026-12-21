# Crypto Options Trader — BTC 本位 Wheel 收租 + 远期翼套保

[English](README.md) | [简体中文](README.zh.md)

> **BTC 本位 Wheel 刷现金流**（币 ⇄ USD 轮转）→ 溢价池拨款 → **在按 BTC 计会亏的那一侧买远期 OTM 翼**

📖 **完整项目文档**：[docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md)（架构、流水线、Wheel 状态机、保证金、配置、实盘手册）

## 策略架构（双引擎）

```
┌─────────────────────────────────────────────────────────┐
│  引擎 A：BTC 本位 Wheel（币 ⇄ USD）                       │
│  余币覆盖卖 Call → ITM：以 K 卖币（空 perp = 持 USD）      │
│  → USD 覆盖卖 Put → ITM：以 K 买回币 → 循环               │
│  权利金 → PremiumPool                                   │
└────────────────────────┬────────────────────────────────┘
                         │ 拨款
                         ▼
┌─────────────────────────────────────────────────────────┐
│  引擎 B：尾部套保                                         │
│  在按 BTC 计会亏的一侧买远期深 OTM 翼                     │
│  卖 Call / 持 USD → Call 翼；裸 Put（默认禁止）→ Put 翼     │
└─────────────────────────────────────────────────────────┘
```

## 为什么是 BTC 本位

账户以 BTC 计价、以 BTC 结算，业绩是 BTC 数量。照搬美股 Wheel（卖裸 Put → 以多头 perp「接货」→ 卖备兑 Call）在这里形状是错的：inverse 短 Put 每张亏 `(K−S)/S` BTC，S→0 时无界；全币账户再加多头 perp 是 2 倍 BTC 杠杆。BTC 本位 Wheel 在账户的两种「现金」之间轮转：**币**覆盖卖出的 Call，**USD**（用空 inverse perp 持有）覆盖卖出的 Put。现金结算 + perp 转换精确复制实物交割。设计记录：[docs/design/btc-base-wheel.md](docs/design/btc-base-wheel.md)。

## 尾部 Call vs Put 怎么选？

翼买在组合按 BTC 计会亏的那一侧：卖出的 Call 与持有的 USD 在上涨中亏 BTC → **Call 翼**（张数 = Call 张数 + USD/spot）；裸 Put 或多头 perp 在崩盘中亏损无界 → **Put 翼**。有 USD 覆盖的 Put 不需要 Put 翼：空 perp 的崩盘盈利抵消了它。完整选型表见 [docs/PROJECT_GUIDE.md § 10.2](docs/PROJECT_GUIDE.md#102-尾部选型strategytailpy)。

## Wheel 四阶段

1. `CASH`（全币）→ IV rank ≥ 30% → 用余币覆盖卖周 Call（权利金 ≥ 0.01 BTC）
2. `SHORT_CALL` → 周 Call 到期 ITM 现金结算 → 以 K 卖出 `c` BTC = 开 `c·K` USD 空 perp
3. `HOLD_USD` → 用 USD 覆盖卖周 Put（一张 K 的 Put 需 K USD）
4. `SHORT_PUT` → 周 Put 到期 ITM 现金结算 → 以 K 买回 `c` BTC = 平 `c·K` USD 空 perp

裸 Put 默认禁止（`wheel.allow_naked_puts: false`）；相位每天由持仓推导。

## 仓位与风险预算

| 参数 | 默认 | 含义 |
|------|------|------|
| `account.equity_btc` | 1.0 | 账户权益（回测起点）；实盘读 Deribit API；研究定仓跟随模拟 NAV |
| `margin.leg_notional_pct` | 1.0 | 每腿目标名义 = 权益 × 此值（BTC，1 张 = 1 BTC）；`0` = 用绝对张数 `contracts_per_leg` |
| `margin.new_risk_limit_calm` | **35%** | 平时新开风险的压力损失预算 |
| `margin.new_risk_limit_volatile` | **20%** | 急剧波动时新开风险预算（更紧） |
| `margin.emergency_reduce_limit` | **75%** | 超此线 strict 模式先买回真正降压的短腿、不够再缩减 perp（并买回失去 USD 覆盖的 Put） |
| `margin.exchange_mm_limit` | **50%** | 实盘闸门：Deribit `simulate_portfolio` 维持保证金 / 权益 上限 |

**预算量的是什么。** 本地风险数字是**压力损失**：组合在一个与持有期挂钩的崩盘情景下会亏多少 BTC——深度 `1 − exp(−k·σ·√T)`，`k=5`、`σ = max(80%, 该腿 IV)`、`T` = 短腿剩余期限，夹在 `[30%, 90%]`。7 天周权按 ≈ −42.5% 计价（约等于 2020-03 / 2021-05 的周度最大跌幅），30 天按 ≈ −67%。所以 `new_risk_limit_calm: 0.35` 读作「持仓期内一次 5σ 级崩盘最多亏 35% 权益」。这是风险偏好旋钮，**不是**交易所保证金率；保证金可行性另用 Deribit 自己的数字校验（`exchange_mm_limit`）。想复现旧「固定 −90%」口径：`crash_min_shock = crash_max_shock = 0.9`（届时策略几乎不开仓——这正是 2026-12 硬伤 #1）。详见 `docs/design/deep-crash-margin-floor.md`（D-6/D-7）。

> `max_mm_pct_calm/volatile`、`pm_divergence_tolerance` 为 legacy 键。
> 压力损失 = max(span_lite, scenario_shock, delivery_risk_floor)。

- **远期长 Put** 套保 → 卖 Put 的 MM 按 `tail_mm_offset` 折扣（默认 35%）
- 场景与 delivery floor 计入 perp 盈亏：有 USD 覆盖的 Put 不按裸 Put 计价
- 定仓对组合总压力直接二分（压力对新增张数是凸函数）；处于新开预算与紧急线之间时只允许不增加最坏损失的腿
- 实盘 `python run_trade.py --account` 并列展示交易所 `maintenance_margin` 与已提交目标的压力损失

> 回测里期权 `mark_price` 统一按 BTC 计价。实盘下单前以 Deribit instrument 的 `contract_size`、最小下单量和当前 `mark_price` 为准。

## 卖单选合约（你的习惯）

| 市场状态 | 卖什么 | 权利金 | 平仓 |
|----------|--------|--------|------|
| **平时** | 当前相位那一侧的周期权 ~7 天（持币卖 Call、持 USD 卖 Put） | ≥ 0.01 BTC | 持有至到期；ITM 到期后现金结算并做币 ⇄ USD 转换 |
| **急剧波动** | **覆盖范围内双边**，日权 ≤3D + 周期权 | ≥ 0.01 BTC | 日权盈利 **≥80%** 止盈；周期权走 Wheel |

急剧波动时在有覆盖的范围内双边收租，Vega 抬升时日权权利金厚，赚到 80% 即可止盈。「急剧波动」是少数状态：IV 处于 60 天窗口的 95% 分位、IV 单日跳升 ≥ 12%、涨跌 ≥ 2.5 × 此前 20 日日波动，或实现波动飙升（旧的 rank 0.65 / 涨跌 3% 规则有三分之一的天数触发）。

## 笔记落地功能（options-trading-2024）

七个子策略模块按 P0–P3 优先级接入——实盘 PM simulate（P0）、IV 档位定仓与逆风减腿（P1）、tenor 偏好与捡尸体（P2）、尾部滚动与下跌分批（P3）。权威的模块/触发条件表见 [docs/PROJECT_GUIDE.md § 12](docs/PROJECT_GUIDE.md#12-子策略模块笔记落地)。

## 尾部规则

- 目标：~60 DTE、~12Δ，方向按上文选择
- 溢价池 ≥ `min_premium_btc` 时拨款购买
- **有无界下跌风险时强制套保**（裸 Put / 多头 perp；键名 `force_hedge_on_short_put` 沿用），透支不超过 `tail.max_negative_premium_btc`（默认 0=严格预算；超额时缩量或拒单）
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
  iv_rank_window: 60
  volatile_iv_rank: 0.95      # 60 天窗口的极端高位 → 急剧波动
  volatile_iv_jump: 0.12
  volatile_move_sigmas: 2.5   # 涨跌 ≥ 2.5 × 此前 20 日日波动

wheel:
  sell_mode: premium
  min_sell_premium_btc: 0.01
  weekly_dte: 7
  daily_max_dte: 3
  volatile_daily_take_profit_pct: 0.80
  put_delta: 0.25
  max_sell_delta: 0.35
  allow_naked_puts: false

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
  option_slippage_ticks: 1.0  # 成交价至少差 mark 1 个 Deribit tick
  perp_funding_rate_8h: 0.0   # 策略只持空 perp：0 是保守假设

walk_forward:
  param_grid: {}              # 如 {"wheel.call_delta": [0.15, 0.25]}：train 段选参、test 段评估
  objective: sharpe_btc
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

`--execute` 采用 fail-closed：账户/持仓/挂单/合约规格/目标组合 PM 任一查询失败都会停止。早于 `wheel.decision_hour_utc`（默认 09:00 UTC，Deribit 08:00 交割之后）拒绝执行；已到期腿缺少**其自身到期日**的 Deribit 交割价时拒绝结算。下单前闸门分别校验两个数：目标组合压力损失 vs 风险预算、Deribit 模拟维持保证金 vs `exchange_mm_limit`。执行顺序为平空头 → Perp 减仓 → 买保护腿 → Perp 加仓 → 卖旧长腿 → 开新空头，前面任一降风险步骤未足额确认，后面的卖腿就不执行；限价单必须达到 `filled`，超时会尝试取消（撤单输给成交的竞态会复查订单状态按成交入账），取消失败会明确进入 partial 状态。实际持仓、目标、成交均价、订单号和累计期权成交现金流保存在 `output/live/execution_state.json`；实盘行情写独立 cache（`output/live/option_chain.pkl`），不再覆盖研究 cache。默认同一 UTC 日期只生成一次策略目标；进程锁阻止同一输出目录下并发执行或并发采纳状态。

**首次运行。** 没有 committed strategy 时，以账户**真实仓位**为起点（空仓 → 空状态；`--adopt-state` 之后 → 仓位重建为策略短腿/翼/perp）做单日决策，不再重放历史取终态。空头 perp 按持有的 USD 接管（附一个以当前 spot 为卖出价的 lot）。策略无法表示的仓位（多头 perp、同向多条多头期权、期权链里找不到的合约）直接拒绝，而不是被 diff 静默平掉。

**历史数据。** deribit 源的 step1 回填 `data.history_backfill_days`（默认 120）天的交割价（价格历史 + 结算价）与 DVOL 指数（IV rank 历史），首次实盘即可计算 IV rank 与趋势。

**应急撤单**。先停掉 `--execute` 调度，等待正在执行的任务结束。运行 `.venv/bin/python run_trade.py --cancel-open-orders --dry-run` 核对挂单，确认无误后再运行 `.venv/bin/python run_trade.py --cancel-open-orders`。主网实撤须在交互终端键入 `MAINNET`，不接受 `--yes-mainnet`。预览和实撤各自取快照，只处理带本策略 label 前缀的本币种期权和永续挂单。复查发现新单时留给人工核对，不追撤。命令不平仓、不停调度。见[上线清单 §6.2](docs/mainnet-launch-checklist.md#62-处置步骤按顺序)。

**主通道自检**。单独运行 `.venv/bin/python run_trade.py --monitor --test-alert`，确认值守人收到标题和正文均含 `[TEST]` 的消息。该命令只测试主 webhook，不采集账户、不写心跳。不要加到定时巡检的 `wrap --verify-heartbeat` 命令中，否则心跳核验会失败。

**二级通道自检**。在以下两个任务环境中各运行一次对应命令。命令发送固定的 `[TEST]` 消息，不检查心跳。可加 `--json` 查看各通道结果。

- 交易主机的 `wrap` 任务环境中运行 `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label wrap-host`。
- 独立调度器的 `check` 任务环境中运行 `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label check-host`。

这里的任务环境指调度器实际使用的 PATH 和环境变量来源，不是交互终端。cron 默认 PATH 只有 `/usr/bin:/bin`，launchd 默认只有 `/usr/bin:/bin:/usr/sbin:/sbin`，所以交互终端里通过不能说明定时任务也能发出。`COT_FALLBACK_ALERT_CMD` 的第一个词必须写绝对路径，钩子脚本内调用的程序也要写绝对路径。可以用同一个调度器临时排一次 `test`，或者用 `env -i` 加最小 PATH、只加载该任务的环境变量来源后运行。

钩子收到的自检消息带有 `exit_code=0` 和 `source=test`。不要按 `exit_code` 或 `source` 过滤自检消息，否则钩子可能未转发就返回 0，导致自检误报成功。两端均返回 0，且值守人确认收到标题分别含 `[WRAP-HOST]` 和 `[CHECK-HOST]` 的两条 `[TEST]` 消息，才算验收通过。

标题显示 `[cot][***]` 时，说明标签与某个 webhook 路径段或凭据重合，请换一个标签重跑，并按新标签核对。标题和正文为「webhook URL 异常，详情已隐藏」时，说明某个已配置的 webhook URL 无法解析。`test` 返回 0 时是主 URL（`COT_ALERT_WEBHOOK_URL` 或配置目录中的 `monitor.webhook_url`）。返回 1 时主 URL 和 `COT_FALLBACK_WEBHOOK_URL` 都要查，可加 `--json` 看 `webhook_sent`。两种情况都判为不通过，修正后重跑。传了 `--fallback-webhook-url` 时，发送改用该值，但环境中残留的 `COT_FALLBACK_WEBHOOK_URL` 若无法解析，即使 `test` 返回 0 也会出现这一标题和正文。

**定时运行（cron，UTC）：**

在任务环境中设置 `CRYPTO_OPTIONS_CONFIG_DIR` 和 `CRYPTO_OPTIONS_OUTPUT_DIR`，预先创建输出目录下的 `live/`。给包装脚本和独立看门狗都配置 `COT_FALLBACK_WEBHOOK_URL` 或 `COT_FALLBACK_ALERT_CMD`，使用独立于主 webhook 的接收渠道。不要把密钥写进 crontab。

```cron
5 9 * * *    cd /path/to/repo && .venv/bin/python scripts/check_monitor_heartbeat.py wrap --command-timeout 3600 -- .venv/bin/python run_trade.py --execute --yes-mainnet >> "$CRYPTO_OPTIONS_OUTPUT_DIR/live/cron.log" 2>&1
*/15 * * * * cd /path/to/repo && .venv/bin/python scripts/check_monitor_heartbeat.py wrap --verify-heartbeat --expected-network mainnet -- .venv/bin/python run_trade.py --monitor >> "$CRYPTO_OPTIONS_OUTPUT_DIR/live/monitor.log" 2>&1
```

`wrap` 将非零退出转发给二级通道并保留退出码。巡检返回 0 时，`--verify-heartbeat` 还会核验本次巡检写入的心跳。执行超时应长于预计最长运行时间（示例为 3600 秒）。超时会终止子进程并返回 124，重试前须核对挂单和仓位。

为巡检设置 `wrap --command-timeout`（默认 300 秒）时，要为采集和主 webhook 重试留足时间。巡检在发送告警后才写心跳。若单次请求超时设为 T 秒，最多 3 次尝试加上 1 秒和 2 秒的等待，可能耗时约 3T + 3 秒或更久。发送期间若被 `wrap` 超时终止，本次心跳不会更新。

二级 webhook 同样最多尝试 3 次，重试前分别等待 1 秒和 2 秒。`wrap` 在子进程结束后才转发，耗时不计入 `--command-timeout`。若同时配置二级命令钩子，钩子会在 webhook 尝试结束后执行一次。单次请求超时为 T 秒（`COT_FALLBACK_WEBHOOK_TIMEOUT` 或 `--webhook-timeout`，默认 10 秒）时，webhook 不通会让钩子推迟约 3T + 3 秒（默认约 33 秒）或更久。主、二级 webhook 的请求如果已经送达、只是响应丢失，也会重试，所以接收端可能收到 2～3 份相同消息。

在独立调度器上每 15 分钟运行一次 `check --skip-delivered-exit-alerts`，确保交易主机停机时仍能检查心跳。独立调度器需要一份与交易主机同版本的仓库检出和 `.venv`，命令要在仓库根目录运行。

`check` 主机必须显式传入 `--heartbeat-file`，或在调度任务中设置 `COT_MONITOR_HEARTBEAT_FILE`，指向交易主机 `live/monitor_heartbeat.json` 的只读挂载路径。使用环境变量时不要传入优先级更高的 `--output-dir`。不得依赖本机默认路径，尤其是同机曾在 testnet 上运行过 `--monitor` 时。保留 `--expected-network mainnet`，它会拒绝 testnet 心跳。加 `--json` 时，`heartbeat_path` 字段显示实际读取的文件。

`check` 检查心跳缺失、无效或陈旧（默认指距上次完整评估超过 40 分钟）等问题。可用 `--max-age-seconds` 或 `COT_HEARTBEAT_MAX_AGE_SECONDS` 调整阈值，示例为 2400。巡检非零退出时，只有心跳明确记录 `webhook_sent: true`，`check` 才跳过退出码告警。

`generic` 主通道跟随重定向后，最终 HTTP 状态码低于 400（或为 600 及以上的非标准状态码）即记为送达，不检查响应体中的业务错误。URL 要填最终地址，遇到 301、302、303 跳转时，客户端会改用不带正文的 GET 重发。接收端丢弃消息或处理失败时必须返回 4xx 或 5xx。否则值守人可能收不到消息，`check` 也会跳过补报。`telegram` 和 `feishu` 还检查 JSON 响应中的业务状态。即使 HTTP 返回 200，`telegram` 的 `ok: false` 或 `feishu` 的 `code`、`StatusCode` 任一非零都表示失败。响应体不是 JSON 对象或缺少这些字段时，按送达处理。通道由 `monitor.webhook_format`（或 `COT_ALERT_WEBHOOK_FORMAT`）决定。默认 `auto` 下，`telegram.org` 的子域名判为 `telegram`，以 `feishu.cn` 或 `larksuite.com` 结尾的域名判为 `feishu`，其余都是 `generic`。经代理或自定义域名的 Telegram / 飞书须显式设置格式。二级 webhook 规则相同，格式用 `COT_FALLBACK_WEBHOOK_FORMAT` 或 `--fallback-webhook-format` 指定。

退出码 1（巡检自身失败）也适用上述跳过规则。巡检失败不会推进 `last_completed_at`，所以连续失败时，上次完整评估超过 40 分钟后，下一次 `check` 会按心跳陈旧告警。若心跳未记录 `webhook_sent: true`，即使 `wrap` 已转发，`check` 也会从独立主机补报。若输出目录已有实盘文件但缺少绑定标记，`--monitor` 在成功完成评估后追加绑定告警并返回 2。此时若评估本身失败，则改为按巡检失败返回 1。绑定不一致或绑定标记无法读取时，也按巡检失败返回 1。以上三种情况下，`--monitor` 仅在已配置 `monitor.webhook_url`（或 `COT_ALERT_WEBHOOK_URL`）时尝试发送告警。无论是否配置，都不写心跳。`check` 继续按上述规则检查旧心跳：旧心跳缺失或陈旧时告警；旧心跳若记录了非零退出且未记录 `webhook_sent: true`，会立即告警，但补报的是旧心跳里的那次结果，不是本次。`wrap` 仍会转发非零退出，但告警中的心跳元数据（`exit`、`updated_at` 和主 webhook 状态）同样来自旧心跳，不是本次运行。

若只关心心跳存活，可用 `--freshness-only`。该模式依赖交易主机上 `wrap` 的二级转发，交易主机发不出任何告警时，`check` 不会补报风险告警。

```bash
.venv/bin/python scripts/check_monitor_heartbeat.py check --skip-delivered-exit-alerts --heartbeat-file /mnt/live/monitor_heartbeat.json --expected-network mainnet --max-age-seconds 2400
```

**首次部署提醒。** 无本地状态且无实盘历史时，漏跑豁免不会自动到期。仅有 `--bind-environment` 预绑定锁也享受豁免。人工确认首次定时 `--execute` 成功、决策日期为 UTC 当日，再核对下一次巡检的 `last_completed_at` 已推进。见[上线清单 §5](docs/mainnet-launch-checklist.md#5-监控告警)。

上线前可以先在模拟交易所上演练（`python -m scripts.sim_exchange`，行情取自 testnet、账户本地模拟、可注入故障，见 `scripts/sim_exchange/README.md`）。

`--monitor` 从不下单。以下任一情况退出码 2：交易所 MM 超 `exchange_mm_limit`、按当前指数价重算的压力损失超 `emergency_reduce_limit`、本地状态与交易所仓位不一致、上次执行停在 `partial`、有残留挂单、决策时刻 1 小时后今天仍未成功决策（仅有当日 `--adopt-state` 采纳记录不算决策；此前跑过实盘——有实盘历史的锁文件或执行/降风险日志存在——却没有本地状态也按漏跑告警，只有首次部署豁免）。当日到期期权按 08:00 UTC 交割时刻精确比较：08:00 前记录有、交易所没有即为仓差。`--execute` 持有实盘锁期间，挂单与仓位差异视为执行途中的过渡态，只提示不告警；持锁超过 30 分钟本身就告警。巡检自身采集失败（账户、仓位、挂单或状态读取抛异常）时退出码 1，并向已配置的 webhook 发送脱敏的「巡检自身失败」告警；配置都加载不了或进程没启动，须靠外部心跳发现。告警后如何处置留给人。

**主要命令退出码**

两个入口的参数解析错误均返回 2，包括 `--cancel-open-orders --yes-mainnet` 等非法组合。参数合法时按下表解读。拒绝执行与运行异常都可能返回 1，具体原因见日志。

| 命令 | 0 | 1 | 其他退出码 |
|---|---|---|---|
| `--status`、`--account`、`--chain`、`--plan` | 查询或预览完成 | 拒绝或失败 | — |
| `--bind-environment` | 目录已绑定 | 未确认或绑定失败 | — |
| `--adopt-state` | 已采纳仓位并记录实盘历史 | 拒绝（如仍有挂单、成交证据有缺口）或失败 | — |
| `--execute` | 执行已确认，仓位核对完成 | 拒绝、部分执行或失败，重试前核对成交 | — |
| `--monitor` | 评估完成，无告警 | 巡检自身失败 | 2 表示风险告警，与 webhook 是否送达无关 |
| `--monitor --test-alert` | 主 webhook 返回成功 | 未配置或发送失败 | — |
| `--cancel-open-orders --dry-run` | 预览完成，可能有匹配挂单，未撤单 | 挂单无法归类或预览失败，须人工核对 | — |
| `--cancel-open-orders` | 无匹配挂单，或全部确认撤销且复查干净 | 拒绝、挂单无法归类、撤销未确认、复查有残单或出错，须人工核对 | — |
| `check_monitor_heartbeat.py test` | 已配置的二级通道全部返回成功 | 未配置通道、任一失败或使用 `--dry-run-alerts` | 2 表示参数错误 |
| `check --skip-delivered-exit-alerts` | 心跳有效且新鲜，非零退出时心跳记录了 `webhook_sent: true` | 配置错误 | 2 表示心跳或退出码告警，与二级通道是否送达无关 |
| `wrap` | 子命令成功，已启用的核验通过 | 子命令返回 1 或包装器配置错误 | 保留子命令退出码。心跳核验失败也返回 2，超时返回 124，无法启动返回 127 |

`CRYPTO_OPTIONS_CONFIG_DIR` 指向环境配置目录。加载顺序为仓库或安装包内的 `config/default.yaml`、环境目录的 `overrides.yaml`、`account.yaml`，最后应用凭据和通知环境变量。环境目录中旧的 `default.yaml` 副本会被忽略，请将有意覆盖的键迁到 `overrides.yaml`，核对 `account.yaml` 的网络选择。旧副本里仍有与生效配置不同的值时，`--execute` 与 `--adopt-state` 拒绝运行并列出差异键（凭据与通知类取值脱敏）；迁移后删除或重命名旧副本。`--execute` 会记录脱敏后的生效配置及其 SHA256，配置变化时告警。用 `CRYPTO_OPTIONS_OUTPUT_DIR` 指定可写输出目录。输出目录的 `live/environment.json` 记录该目录绑定的网络、主机、币种和账户指纹（API client id 的 SHA-256 前 16 位，不含凭据）。全新目录在第一次 `--execute` / `--adopt-state` 时自动绑定。之后配置与绑定不一致时，`--execute`、`--adopt-state`、`--plan`、`--status`、`--account` 拒绝运行，`--monitor` 按巡检失败告警（退出码 1，不写心跳）。已有实盘文件但未绑定的旧目录（本功能上线前创建）须先运行 `--bind-environment` 显式迁移，迁移会同时给实盘 cache 打上网络标签，未迁移前执行与采纳被拒绝，只读命令只告警，巡检在成功完成评估后追加绑定告警（退出码 2；评估本身失败时返回 1），两种情况都不写心跳。同一网络下轮换 API key 也用 `--bind-environment` 改绑；跨网络、主机或币种的目录不能改绑，请换用独立输出目录。同一账户另有一把账户级锁，位于 `~/.crypto-options-trader/locks`（可用 `CRYPTO_OPTIONS_LOCK_DIR` 改），两个输出目录指向同一账户时互斥。安装 wheel 后可用 `cot` 或 `python -m run_trade`。

`--plan` 在内存计算，不写行情缓存或因子文件。执行和采纳状态前会检查所有币种的合约持仓，仅接受配置币种的期权和指定永续。期权或永续残单会阻止调仓。巡检按真实仓位和策略账本分别计算压力损失，取较大值，缺指数价时告警。主状态损坏或仅剩 `.bak` 时，执行和采纳均停止。备份仅供巡检和人工核对，请保留两份文件，核实仓位和缺失成交后再恢复主文件。状态文件能解析但字段非法（如 `actual_positions` 是列表、`status` 不是 `confirmed` / `partial`、committed strategy 无法反序列化）则归为状态一致性失败：`--execute` 拒绝按策略下单，只跑 reduce-only 降风险检查；`--status`、`--account`、`--adopt-state` 拒绝并指出字段；`--monitor` 告警。请对照 `.bak` 手工修复。

策略阶段输出 `output/substrat/strategy_ledger.csv`，记录 strategy action、premium cashflow、trade intent、risk decision 和 paper fill；Step3 现金汇总以 `premium_cashflow` 为准，`paper_fill` 只做成交审计。strict 风控下若压力损失超 `emergency_reduce_limit`，先强制买回 short option，仍不够则把 perp 缩减到线内，并买回因此失去 USD 覆盖的 Put。研究定仓跟随模拟 NAV（`NavTracker` 与策略同步记账），亏损之后的仓位会像实盘一样缩小。回测输出包括 `output/backtest/pnl.csv` 和可审计事件账本 `output/backtest/ledger.csv`；账本记录 option trade、option MTM、perp MTM、perp funding、perp rebalance 与 NAV snapshot。

> **关于结果。** 合成数据（`data.source: synthetic`）只是 smoke test：GARCH(1,1) 波动聚集 + 肥尾冲击 + 跳跃（精确鞅），IV 取模型自身的条件方差预测——`vrp = 0` 即无 edge；显式的波动率风险溢价参数（`vrp`，默认 10%）、Put 偏斜、按 tick 的盘口价差、类 Deribit 行权价网格。微笑未按生成器校准，价外定价的 edge 未知。它显示的任何 edge 都是生成器的输入，不是证据。报告在 Sharpe 旁给出 ES 5%/1%、最差日与偏度：卖波动策略先看尾部数字。历史数据包的 `underlying_close` 必须是决策时刻的指数价（08:00 交割价），不能用日 K 收盘价；加载时与快照 `index_price` 比对校验。唯一能支撑收益结论的是 Deribit 历史期权链（如 Tardis.dev `options_chain` 导出后转成 `data.historical_path` 数据包），经 `run_walk_forward.py --bundle` 样本外评估。

## Inverse Perp

仅 `BTC-PERPETUAL`（币本位）。内部张数 = `btc × spot / 10`；PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC。Deribit API 边界使用 `contracts` 下单；API 返回的 USD `size` 会除以 `contract_size` 后再转回内部张数。
