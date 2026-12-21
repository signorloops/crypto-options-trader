# Mainnet 上线前检查清单

> 编写日期：2026-12-14（第三十轮，见交接文档 §0.27）
> 适用范围：BTC 本位 Wheel + 远期翼套保（`run_trade` / `cot`）从 Deribit testnet 切换到 mainnet。
> **本文件只是清单。** 编写时没有执行任何上线动作：没有改配置，没有碰凭据或 `account.yaml`，没有连接主网，也没有下单。每一项都由运营者本人核验、勾选、签字。

---

## 0. 使用方法

- 每项都写了「通过标准」，标准应当能用证据核验，比如命令输出、截图、日志路径或提交号。任何一项不满足就**不上线**，除非在 §8 签字栏写明「接受风险」和理由。
- §1 是 Go / No-Go 门槛，§2–§6 是上线前必须就绪的配置与预案，§7 是上线后的放量节奏。
- 除 §1.8 于 2026-12-21 更新外，状态栏保留 2026-12-14 的快照（依据 `docs/AI_AGENT_HANDOFF.md` §0.24–§0.27）。核验时要按当时的 master 重新确认。

---

## 1. 前置条件（Go / No-Go 门槛）

| # | 检查项 | 通过标准 / 证据 | 状态 |
|---|--------|----------------|-----------------|
| 1.1 | 本地测试与静态检查 | `.venv/bin/ruff check .`、`.venv/bin/python scripts/check_docs_test_refs.py`、`.venv/bin/python -m pytest -q --cov=. --cov-fail-under=86` 全部通过 | ✅ 1100 passed + 355 subtests / 94.49%（4d7ed6c，2026-12-22） |
| 1.2 | CI 全绿 | 上线提交在 GitHub Actions 的 `test`（含 wheel smoke）和 `tla` 两个 job 都通过 | ❌ 本地 master 未 push，§0.25 之后的提交从没在 CI 跑过 |
| 1.3 | TLA+ 模型实跑 | `specs/tla/run_tlc.sh` 在真实 JDK 上 32/32 符合期望 | ❌ 本机没有 JDK，只用 mock 验证过退出码逻辑（§0.25）|
| 1.4 | 真实数据回测 | 用真实 Tardis 期权链 bundle（manifest 里 `data_provenance: tardis`）跑严格交割价（`allow_delivery_price_proxy: false`）walk-forward，复核 `docs/param-sensitivity-analysis.md` 的参数区间 | ❌ 所有收益和参数区间结论都来自合成数据（smoke），不是收益证据 |
| 1.5 | testnet 无人值守连跑 | launchd 每日 `--execute` 加每 15 分钟 `--monitor`，连续运行足够长且没有人工干预。建议至少 3 周，覆盖 ≥ 2 次周五周权交割、≥ 1 次 volatile 日权、≥ 1 次 partial 次日自动收敛（`--status` 的 `audit_log` 有 `auto_converge` 记录） | ❌ 每日连跑 2026-12-14 才开始；partial 次日自动收敛路径 2026-12-15 才实现（深度审查 P1-1，分支 `fix-partial-convergence`），真实 testnet 尚未触发过 |
| 1.6 | 关键路径已在真实 testnet 跑过 | 下单顺序与降风险屏障 ✅（§0.24）；真实部分成交 → 超时撤单 → partial ✅（§0.26）；OTM 跨日交割 ✅（§0.24）；**ITM 交割后的币 ⇄ USD 轮转（Perp 调整）跨日路径** ❌；**strict 紧急减仓（压力损失超 `emergency_reduce_limit` 后强制买回）** ❌（交接文档中没有真实 testnet 触发记录）；`--adopt-state` 崩溃恢复：模拟交易所已覆盖，真实 testnet 未完整演练 | 部分满足 |
| 1.7 | 已知未关闭项逐条处置 | 下列每条要么修复，要么在 §8 签字接受：A6 sizing 层与交易所粒度统一（另一半）；A10–A13（低优先审计项）；`LATE_LANDING` 客户端无法消除，只能靠轮末挂单检查和 `--monitor`；`--monitor` 只告警、不自动减仓；导入的 `--delivery-csv` / `--funding-csv` 无法判定来源 | ❌ 待处置 |
| 1.8 | 应急停机能力 | 已有 `--cancel-open-orders` 按本策略 label 前缀撤挂单。停调度和平仓仍需人工操作，§6.3 的 testnet 计时演练尚未完成 | 部分满足 |

---

## 2. 资金

- [ ] **专用子账户**：mainnet 使用独立的 Deribit 子账户，里面只放本策略的资金和仓位。策略遇到无法表示的仓位（多头 perp、同向多条多头期权、期权链里找不到的合约）会直接拒绝执行，和其他持仓混用会导致 fail-closed 停摆，或者让 `--adopt-state` 收敛失败、退回清空策略状态。
- [ ] **起始仓位为空**：上线前子账户内期权、perp 仓位和挂单都为 0。如果不为空，必须先 `--adopt-state`，再用 `--plan` 审阅。
- [ ] **计价口径确认**：策略按 BTC 本位记账，权益以 BTC 计。Call 由持有的币覆盖，Put 由持有的 USD（空 perp）覆盖。运营者要理解：USD 计价的净值会随币价波动，`docs/param-sensitivity-analysis.md` 里的收益是 BTC 计价。
- [ ] **首阶段资金额度**：取能完全承受归零的金额，同时满足最小可交易粒度。
  - 期权数量以交易所 `min_trade_amount` 为准（BTC 期权通常为 0.1 张），另有 `margin.min_contracts = 0.1`、`execution.min_order_value = 0.001 BTC`，perp 每张 10 USD。
  - 在该权益下用 `--plan` 确认能生成目标仓位，**而且保护翼真的能买到**。小账户的溢价池可能长期低于 `tail.min_premium_btc = 0.005`，尾部覆盖率会明显低于回测。
- [ ] **准备金**：账户外留出补充保证金的资金，并确认入金路径和到账时间。不依赖 API 入金。
- [ ] **出入金纪律**：只在没有执行进行时出入金。出入金之后、下一次 `--execute` 之前，先跑 `--account` 和 `--monitor` 核对；sizing 跟随真实权益，下一轮仓位会随之变化。
- [ ] **费率核对**：确认账户费率等级与 `backtest.option_trade_fee_btc` / `option_trade_fee_cap_pct` / `option_delivery_rate` 等回测假设一致或更优。实盘手续费读取的是交易所实际值。
- [ ] **对账基线**：上线当天记录余额与仓位，建立日对账：交易所余额变化 = 账本期权净现金流 + 手续费 + perp 盈亏与 funding + 交割。testnet 演练能对到约 1e-6 BTC（`docs/testnet-partial-fill-drill.md` §3.3），mainnet 上任何无法解释的差异都算异常。

---

## 3. 凭据与环境隔离

> 以下都是上线时由运营者执行的动作，本清单编写过程中一项都没有做。

- [ ] **配置目录分离**：testnet 用 `~/.config/crypto-options-trader/testnet/`，mainnet 用另一个独立目录，通过 `CRYPTO_OPTIONS_CONFIG_DIR` 指定。两边 `account.yaml` 权限都是 600，不入库，不放进仓库目录。
- [ ] **默认值指向主网，要警惕**：`config/default.yaml` 默认 `deribit.testnet: false`、`host: https://www.deribit.com`。没有覆盖 testnet 的调用都会指向主网。testnet 包装脚本（`cot-testnet`）和 mainnet 包装脚本都要显式指定配置目录和输出目录。
- [ ] **输出目录分离**：mainnet 通过 `CRYPTO_OPTIONS_OUTPUT_DIR` 指向独立目录，不能和 `output/testnet/`、drill 目录或 `output/sim_exchange/` 共用。`execution.lock`、`execution_state.json`、`option_chain.pkl` 都在这个目录下。
- [ ] **API key 最小权限**：只开账户读取和交易权限，**关闭钱包 / 提现权限**，并绑定 IP 白名单。key 只存放在 mainnet 配置目录；包装脚本里清掉 `DERIBIT_API_KEY` / `DERIBIT_API_SECRET` 环境变量，做法与 `cot-testnet` 一致。
- [ ] **只读阶段单独用只读 key**：§7 阶段 0 只跑 `--account` / `--plan` / `--monitor`。如果某个命令因为权限不足失败，记下它需要的最小 scope，再决定交易 key 的权限范围。
- [ ] **主机**：常开、不休眠（检查 macOS 电源设置）、NTP 时间同步（运行时刻守卫依赖 UTC 时钟）、磁盘空间充足、网络稳定。launchd 在唤醒后会补跑错过的任务，晚于 09:00 UTC 补跑的 `--execute` 会用更晚的行情做决策，偏离回测口径。
- [ ] **代码版本冻结**：上线用打了 tag 的提交，`uv sync --locked`，记录 commit hash 和 `uv.lock` 哈希。上线期间不改代码；任何改动都要重新过 §1.1–§1.3。
- [ ] **第一次 `--execute` 由人在场**：交互式键入 `MAINNET` 确认，不传 `--yes-mainnet`，盯完整一轮（下单、成交、状态 confirmed、`--monitor` 退出码 0）之后，才把定时任务改成 `--yes-mainnet`。

---

## 4. 风控参数

> 建议区间与红线来自 `docs/param-sensitivity-analysis.md`，**只基于合成数据**。真实数据复核（§1.4）之前不放宽任何参数，也不靠放宽参数来放量。mainnet 配置只覆盖凭据和必要的连接键；风控参数要改就改在显式、可审阅的配置文件里。上线前导出 `load_config()` 的生效配置，与下表逐项比对后存档。

| 参数 | 出厂默认 | 建议区间 | 红线 / 硬约束 | 核验 |
|------|---------|---------|--------------|------|
| `risk.strict` | `true` | — | 必须为 `true`，否则不会紧急减仓 | [ ] |
| `wheel.allow_naked_puts` | `false` | — | 必须为 `false`：BTC 本位下裸 Put 的亏损 (K−S)/S 无界 | [ ] |
| `tail.enabled` | `true` | — | 不得关闭 | [ ] |
| `margin.new_risk_limit_calm` | `0.35` | `[0.25, 0.45]` | 不超过 `0.50` | [ ] |
| `margin.new_risk_limit_volatile` | `0.20` | `[0.15, 0.25]` | 不高于 calm | [ ] |
| `margin.emergency_reduce_limit` | `0.75` | `[0.65, 0.90]` | 至少比 `new_risk_limit_calm` 高 `0.30` | [ ] |
| `margin.exchange_mm_limit` | `0.50` | — | 不放宽 | [ ] |
| `margin.stress_sigmas` | `5.0` | `[4.5, 6.0]` | 不低于 `4.0` | [ ] |
| `margin.leg_notional_pct` | `1.0` | 放量旋钮（§7） | 首阶段可以下调，不上调 | [ ] |
| `tail.premium_pct_to_tail` | `0.50` | `[0.30, 0.55]` | 不低于 `0.30` | [ ] |
| `tail.call_delta / put_delta` | `0.12` | `[0.08, 0.18]` | 不高于 `0.25`（翼太贵会断档） | [ ] |
| `wheel.sell_mode` | `premium` | — | `premium` 模式下 `wheel.call_delta / put_delta` 不生效 | [ ] |
| `wheel.max_sell_delta` | `0.35` | `[0.25, 0.40]` | — | [ ] |
| `wheel.min_sell_premium_btc` | `0.010` | `[0.008, 0.015]` | — | [ ] |
| `factor.iv_rank_min` | `0.30` | `[0.20, 0.45]` | 不设为 `0` | [ ] |
| `wheel.decision_hour_utc` | `9` | — | 必须晚于 08:00 UTC 交割 | [ ] |
| `execution.one_decision_per_day` | `true` | — | 必须为 `true` | [ ] |
| `execution.limit_offset_pct` / `fill_timeout_seconds` / `min_order_value` | `0.02` / `15` / `0.001` | — | 与 testnet 实测一致，不随意修改 | [ ] |

- [ ] 用 mainnet 只读 key 跑 `--plan`，核对 regime 判定、选腿、张数、保护翼与 testnet 同日计划在逻辑上一致（价格不同属于正常）。

---

## 5. 监控告警

- [ ] **巡检调度**：`--monitor` 每 15 分钟运行一次（launchd 或 cron）。以下任一情况退出码为 2：
  - 交易所 MM 超过 `exchange_mm_limit`；
  - 按当前指数价重算的压力损失超过 `emergency_reduce_limit`；
  - 本地状态与交易所仓位不一致；
  - 上次执行停在 `partial`；
  - 有残留挂单；
  - 决策时刻 1 小时后当天仍未成功决策；
  - `--execute` 持锁超过 30 分钟。
- [ ] **主 webhook 实测送达**。在 mainnet 配置目录中设置 `monitor.webhook_url`（飞书 / Telegram / 通用），或用 `COT_ALERT_WEBHOOK_URL` 等环境变量注入。经代理或自定义域名时显式设置 `monitor.webhook_format`（或 `COT_ALERT_WEBHOOK_FORMAT`）。单独运行 `.venv/bin/python run_trade.py --monitor --test-alert`，确认值守人收到标题和正文均含 `[TEST]` 的消息。该命令只测试主通道，不写心跳，不要加入 `wrap --verify-heartbeat` 巡检任务。token 不入库、不进日志。
- [ ] **双通道**。按 [README 定时示例](../README.zh.md) 用 `.venv/bin/python scripts/check_monitor_heartbeat.py wrap --verify-heartbeat --expected-network mainnet -- .venv/bin/python run_trade.py --monitor` 包装巡检。非零退出转发并保留退出码，返回 0 时核对本次心跳。为 `wrap` 和 `check` 分别注入独立于主通道的 `COT_FALLBACK_WEBHOOK_URL` 或 `COT_FALLBACK_ALERT_CMD`。
- [ ] **二级通道自检**。在以下两个任务环境中各运行一次对应命令。主通道 `--test-alert` 不能替代本项。
  - 交易主机的 `wrap` 任务环境中运行 `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label wrap-host`。
  - 独立调度器的 `check` 任务环境中运行 `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label check-host`。
  - 两条命令都要在任务实际使用的 PATH 和环境变量来源下运行：可以用同一调度器临时排一次，或用 `env -i` 加最小 PATH、只加载任务的环境来源。交互终端通过不算。`COT_FALLBACK_ALERT_CMD` 和钩子内调用的程序都写绝对路径。
  - 钩子收到的自检消息带有 `exit_code=0` 和 `source=test`。不要按 `exit_code` 或 `source` 过滤自检消息，否则钩子可能未转发就返回 0，导致自检误报成功。
  - 两端均返回 0（各自配置的通道全部返回成功），且值守人确认收到标题分别含 `[WRAP-HOST]` 和 `[CHECK-HOST]` 的两条 `[TEST]` 消息，才算验收通过。未配置通道、任一发送失败或使用 `--dry-run-alerts` 返回 1，参数错误返回 2。可加 `--json` 查看各通道结果。
  - 标题显示 `[cot][***]`：标签与 webhook 路径段或凭据重合，换一个标签重跑，并按新标签核对。标题和正文为「webhook URL 异常，详情已隐藏」时，说明某个已配置的 webhook URL 无法解析。`test` 返回 0 时是主 URL（`COT_ALERT_WEBHOOK_URL` 或配置目录中的 `monitor.webhook_url`）。返回 1 时主 URL 和 `COT_FALLBACK_WEBHOOK_URL` 都要查，可加 `--json` 看 `webhook_sent`。两种情况都判为不通过，修正后重跑。传了 `--fallback-webhook-url` 时，发送改用该值，但环境中残留的 `COT_FALLBACK_WEBHOOK_URL` 若无法解析，即使 `test` 返回 0 也会出现这一标题和正文。
- [ ] **每日执行结果告警**。用 `wrap` 包装 `--execute`，按最长运行时间留足 `--command-timeout` 余量，非零退出立即告警。超时会终止子进程，收到 124 后先核对挂单和仓位。`scripts/run_testnet_daily.sh` 会在非零退出后同日重试（`COT_EXECUTE_RETRIES` 默认 2 次，间隔 `COT_EXECUTE_RETRY_DELAY` 默认 300 秒），告警应以最后一次的结果为准，同时保留每次尝试的日志。
- [ ] **独立心跳检查**。在交易主机停机后仍能运行的调度器上，每 15 分钟执行 `.venv/bin/python scripts/check_monitor_heartbeat.py check --skip-delivered-exit-alerts --heartbeat-file /mnt/live/monitor_heartbeat.json --expected-network mainnet --max-age-seconds 2400`。
  - `check` 主机必须用 `--heartbeat-file` 或任务环境变量 `COT_MONITOR_HEARTBEAT_FILE` 显式指定交易主机 `live/monitor_heartbeat.json` 的只读映射。使用环境变量时不要传入优先级更高的 `--output-dir`。不得依赖本机默认路径，尤其是同机曾在 testnet 上运行过 `--monitor` 时。
  - 该调度器需要一份与交易主机同版本的仓库检出和 `.venv`，命令在仓库根目录运行。心跳缺失、格式错误、环境不符、从未完成评估或距上次完整评估超过 40 分钟时，核验二级告警能送达（`check` 返回 2）。巡检非零退出时，仅当心跳明确记录 `webhook_sent: true` 才跳过退出码告警，否则 `check` 也会补报。退出码 1（巡检自身失败）同样会被跳过，但它不推进 `last_completed_at`，所以连续失败时，上次完整评估超过 40 分钟后仍会按心跳陈旧告警。仅检查存活的 `--freshness-only` 依赖交易主机上 `wrap` 的二级转发，交易主机发不出任何告警时，`check` 不会补报风险告警。
- [ ] **首次部署验收**。无本地状态且无实盘历史（无实盘锁记录、执行意图日志及降风险日志）时，漏跑豁免没有期限，仅预绑定也不会解除。人工核对首次定时 `--execute` 成功、`decision_date` 为 UTC 当日，并确认随后 `--monitor` 心跳的 `last_completed_at` 已推进且 `check` 返回 0。首轮未启动时直接排查调度，不能等漏跑告警。
- [ ] **日志**：`--execute` / `--monitor` 的输出与 `live.log` 都按 mainnet 输出目录落盘，并配置轮转和磁盘告警。
- [ ] **值守安排**：指定告警接收人和确认时限（例如 15 分钟内确认）。加密市场 24/7 运行，要覆盖夜间和周末，尤其是周五 08:00 UTC 周权交割前后。
- [ ] **认清处置边界**：`--monitor` 只告警，不减仓。盘中压力损失超过紧急线时，要等下一次 09:00 UTC `--execute` 才会自动强制买回，在那之前只能按 §6 人工处置。`--execute` 因状态不一致等原因拒绝决策时，会按实际仓位走紧急减仓通道（`run_trade/emergency.py`）：压力损失超过 `emergency_reduce_limit` 才动作，而且只买回空头期权（reduce-only），不动 perp、不改 strategy，之后仍然拒绝，直到状态收敛或人工 `--adopt-state`。
- [ ] **外部信息源**：订阅 Deribit 平台状态与维护公告，异常交割价或停机期间暂停执行。

---

## 6. 应急停机

### 6.1 触发条件（满足任一即启动）

- `--monitor` 告警在约定时限内无法解释；
- 压力损失超过 `emergency_reduce_limit`，或交易所 MM 超过 `exchange_mm_limit`；
- 本地状态与交易所仓位不一致，且同日重跑无法收敛；连续两次 partial；
- 余额对账出现无法解释的差异；
- Deribit 维护、交割价异常、API 大面积报错；
- 怀疑凭据泄露或主机被入侵。

### 6.2 处置步骤（按顺序）

1. **停止新决策**：禁用 `--execute` 的定时任务（launchd 卸载对应 plist，或注释 cron 行），**保留 `--monitor`**。按 §5 核对独立 `check` 主机通过 `--heartbeat-file` 或 `COT_MONITOR_HEARTBEAT_FILE` 指定的路径，确认仍能读取交易主机的心跳。
2. **确认没有执行在进行**：检查 mainnet 输出目录下的 `execution.lock` 和相关进程。正常执行几分钟内就会结束，应该等它结束；不要在下单中途强杀。如果已经杀掉，主状态**不会**自动变成 partial：它停在上一次成功保存的检查点（可能是旧 confirmed，甚至没有文件），这段成交只在交易所。先核对交易所真实成交、挂单与本地最后成功保存时间（`execution_state.json` 的 `updated_at`），不要依赖 partial 标志；未闭合的执行意图（`execution_state.intents.jsonl`）会拦截后续自动执行，`--adopt-state` 会按 label 前缀清扫成交缺口，有缺口时拒绝并逐笔列出，须先补录 fills（见 PROJECT_GUIDE §17.6）。然后按第 5 步对账。
3. **撤挂单**。先按第 1、2 步停掉 `--execute` 调度并确认执行已结束。撤单命令本身不停调度、不平仓。
   1. 运行 `.venv/bin/python run_trade.py --cancel-open-orders --dry-run`，逐笔核对订单 ID、合约和 label。范围仅限本币种期权和本币种永续挂单，两者的 label 都必须以 `execution.order_label_prefix` 的前 24 个字符加 `-` 开头（默认 `cot-`）。预览不撤单，返回 0 也可能列出挂单。
   2. 核对无误后运行 `.venv/bin/python run_trade.py --cancel-open-orders`。主网须核对终端显示的网络、主机、币种、账户指纹和前缀，在交互终端键入 `MAINNET`。撤单命令不接受 `--yes-mainnet`。实撤会重新查询挂单，只逐笔撤销实撤首次快照中的匹配挂单，复查时不追撤新单。
   3. 实撤返回 0 表示范围内干净（无匹配挂单，或全部确认撤销且复查干净）。预览或实撤返回 1 时须人工核对，尤其要检查无法归类的挂单、撤销未确认、复查残单或复查失败。实撤审计见状态目录下的 `emergency_cancel.jsonl`，已成交部分按第 5 步对账。命令不可用或无法交互确认时，改用 Deribit 网页端逐笔核对并撤单。
4. **降风险（如需要）**：顺序与执行器的降风险屏障一致。
   1. 先买回短期权（短 Put / 短 Call），**确认成交**后再处理 perp；
   2. **不要先平空头 perp**：空 perp 就是持有的 USD，是短 Put 的覆盖，先平掉等于裸卖 Put，BTC 本位下跌时亏损无界；
   3. 保护翼放到最后处理，也可以留到到期。
5. **恢复前对账**：依次跑 `--status`、`--account`、`--monitor`。人工改过仓位之后，本地状态一定和交易所不一致，`--execute` 会拒绝执行（F4）。先用 `--adopt-state` 重建基线：strategy 与仓位不一致时它先尝试收敛（仍持有的腿保留 entry_mark / 止盈策略，lots 按交易所 perp 调整，结果和依据写进 `audit_log`），收敛不了才清空 strategy。然后用 `--plan` 审阅，确认无误后才恢复定时任务。
6. **凭据泄露**：立刻在 Deribit 网页端禁用或删除 API key，检查账户的订单、成交和出入金记录，然后轮换 key 并更新 mainnet 配置目录。

### 6.3 演练

- [ ] 上线前在 testnet 上完整走一遍 6.2 的第 1–5 步：带仓位停机、撤单、按顺序降风险、`--adopt-state` 恢复。记录每一步的用时和遇到的问题。
- [ ] 把 Deribit 网页端撤单和平仓的操作路径写进值守手册，确保值守人能在手机上完成。

---

## 7. 逐步放量

| 阶段 | 规模 | 最短时长 | 进入条件 | 回滚条件 |
|------|------|---------|---------|---------|
| 0. 只读 | 0（只读 key，不下单） | 1–2 周 | §1–§6 全部通过或签字接受 | — |
| 1. 最小规模 | 满足最小粒度、且能买到保护翼的最小资金（或下调 `leg_notional_pct`） | ≥ 4 周 | 阶段 0 期间 `--plan` 稳定、告警送达、交割价 / DVOL 回填正常 | 触发 §6.1 任一条件 |
| 2. 扩大 | 阶段 1 资金的 2–3 倍 | ≥ 4 周 | 满足下方升级条件 | 同上，回到阶段 1 规模 |
| 3. 目标规模 | 计划资金 | 持续 | 满足下方升级条件，且 §1.4 已用真实数据复核 | 同上，回到阶段 2 规模 |

**阶段 0 要确认的事**：运行时刻守卫在 09:00 UTC 前拒绝 `--execute`（只读阶段不会走到下单）。`--plan` 每天都能生成计划，`data.history_backfill_days` 的交割价与 DVOL 回填正常。`--monitor` 在 mainnet 只读运行时没有误报。

**升级条件（每个阶段结束时逐条确认）**：

- [ ] 每日对账没有无法解释的差异；
- [ ] 没有未处理的告警；出现过的 partial 都在同日重跑或次日自动收敛；
- [ ] 实际手续费与滑点不高于回测假设（`backtest.option_slippage_pct`、`option_slippage_ticks`、费率表）；
- [ ] 压力损失峰值低于 calm 预算，从未触及紧急线；
- [ ] 本阶段内至少经历过一次 ITM 交割后的币 ⇄ USD 轮转，并核对无误（阶段 1 结束时必须满足）；
- [ ] 实盘结果与同期 `--plan` 和回测的偏差都能解释。

**放量方式**：优先通过增加子账户资金放量，sizing 会跟随真实权益。不通过放宽 §4 的风控参数来放量。每次放量都记录日期、资金额和 commit hash。

**首次下单的时机**：避开周五 08:00 UTC 交割前后、重大宏观事件和 Deribit 维护窗口；第一次 `--execute` 按 §3 最后一条由人在场完成。

---

## 8. 签字

| 章节 | 结论（通过 / 接受风险及理由） | 负责人 | 日期 |
|------|------------------------------|--------|------|
| §1 前置条件 | | | |
| §2 资金 | | | |
| §3 凭据与环境隔离 | | | |
| §4 风控参数 | | | |
| §5 监控告警 | | | |
| §6 应急停机（含演练记录） | | | |
| §7 放量计划 | | | |
| **最终 Go / No-Go** | | | |
