# 模拟交易所（scripts/sim_exchange）

在不碰真实账户的前提下，端到端运行实盘执行代码（`run_trade` CLI 与 `_execute_live_target`）。

- **行情来源**
  - 默认取自 Deribit testnet 的 public 接口（真实合约、盘口、指数）。
  - `--offline` 改用固定行情（6 个 7 天后到期的 BTC Put 加永续），不连网，CI 用的就是这种模式。
- **账户**：private 接口（账户、仓位、下单、撤单、订单历史）全部在本地模拟，从不发往交易所。
  - 下单时按盘口逐档吃单，限价单不越过限价。
  - 吃不完的限价单挂着，之后不再撮合，由执行器超时撤单处理；市价单的剩余部分直接撤销。
  - 期权权利金计入 `balance`。永续只记仓位（USD），不算盈亏。
  - 维持保证金是粗略估算：空期权每张 0.1 BTC，永续按名义的 1%。
- **订单历史**：语义与 2026-12-08 在 testnet 上确认的一致。只含已结束的订单，零成交的默认不返回，按新到旧排序。
- **隔离**
  - 所有输出写在 `--dir`（默认 `output/sim_exchange/`），包括模拟账户 `exchange_state.json`、`live/execution_state.json`、行情 cache 和日志，不碰 `output/live/`。
  - 仅可使用仓库的 `output/sim_exchange*` 或预先创建空文件 `.sim_marker` 的专用目录，目录内不得含符号链接。工具将主状态与备份的摘要写入标记。已有状态没有匹配的摘要时，所有命令（含 `reset`）都拒绝运行。旧目录或中断后遇到摘要不匹配时，请保留原目录核对，另用空目录。
  - 模拟模式不加载 `account.yaml`，禁用 webhook。两个 `testnet-*` 演练命令要求 `account.yaml` 本身声明 `deribit.testnet: true`，即使凭据来自环境变量也要声明。

## 命令

在仓库根目录运行：

```bash
# 在模拟账户上跑 run_trade CLI（账户状态在多次调用之间延续）
uv run python -m scripts.sim_exchange run --plan
uv run python -m scripts.sim_exchange run --ignore-time --execute   # 跳过 09:00 UTC 运行时刻守卫
uv run python -m scripts.sim_exchange run --monitor
uv run python -m scripts.sim_exchange run --adopt-state

# 给接下来第 N 笔下单挂一次性故障（1 = 下一笔），再跑 run --execute 观察
uv run python -m scripts.sim_exchange fault lost_response 1

# 全部场景：12 个故障注入 + 下单顺序 + 降风险屏障 + 部分成交；全部通过时退出码 0
uv run python -m scripts.sim_exchange scenarios             # 行情取自 testnet（部分成交场景要等满限价超时，比离线慢）
uv run python -m scripts.sim_exchange scenarios --offline   # 离线，约 1 秒

# 真实 testnet 账户上的下单顺序、屏障与部分成交（需要 DERIBIT_API_KEY / DERIBIT_API_SECRET，账户须空仓）
uv run python -m scripts.sim_exchange testnet-ordering

uv run python -m scripts.sim_exchange reset                 # 清空 --dir
```

## 故障

| 故障 | 含义 |
|------|------|
| `lost_response` | 订单照常撮合，但响应丢失（客户端收到 `TransientError`） |
| `lost_response_unlanded` | 客户端收到 `TransientError`，订单没有落地 |
| `missing_id` / `malformed` | 订单撮合后，响应缺少订单号或订单对象类型错误 |
| `partial_only` | 最多成交一半，剩余挂着（市价单则撤销） |
| `cancel_race` | 订单若挂着，撤单时先全部成交，再报 `not_open_order` |

## 场景（`scenarios.py`）

每个故障场景都从空账户开始，先建好起始仓位，再注入故障执行一轮，然后核对四件事：

1. 本轮每笔有成交的订单，都按相同数量记在 `execution_state.json` 的 `fills` 里，没有重复。
2. 落盘的 `actual_positions` 与交易所仓位一致。
3. 返回码符合预期，状态为 confirmed 或 partial。
4. 被屏障阻止的腿，一笔订单都没有提交。

| 场景 | 覆盖 |
|------|------|
| 永续残单 | P3-2，未计划永续调仓也拦截 A 腿 |
| A 或 Perp 缺订单号、B 部分成交且响应异常 | P3-3，清理挂单、补记成交、停止后续步骤 |
| D 响应丢失但已成交 | F5：按 label 清扫成交，记为 FILLED |
| A 未落地 | F1：屏障拉下，D 不提交 |
| 同量反转同 label | 377eb0c：B 不得借用 A 的成交 |
| B 部分成交 | D4 / F1：记录部分成交量，C、D 不提交 |
| D 部分成交后遇撤单竞态 | 按全量记 FILLED |
| Perp 响应丢失但已成交 | d6c56da：Perp 清扫并记账 |
| Perp 反转开仓未落地 | e7b2af8 / b676d08：同轮补偿，补偿单入账 |
| Perp 市价单部分成交 | d6c56da：部分成交量随异常落入 partial |
| partial 次日自动收敛 | 审查 P1-1：滚仓日 A 买回成交、D 只成交一半 → partial 带 `pending_strategy`；次日 `converge_live_state` 收敛出的账本等于交易所仓位，新腿保留 exit policy / 止盈，entry_mark = 成交均价（`partial_next_day_convergence`，只在模拟交易所上跑） |
| 下单顺序 | F3：A → Perp 平仓 → B → Perp 开仓 → C → D |
| 降风险屏障 | F1 / F3：Perp 加仓 hook 失败后，C、D 不提交 |
| 部分成交 | 买入量 = 执行器限价内的卖盘总量 + 0.5 张：先吃到的成交记账，剩余超时撤单，落 partial，不留挂单。按订单历史核对账本，所以真实 testnet 上也能跑 |

`tests/test_sim_exchange.py` 有两部分：

- 在进程内测试撮合语义。
- 在子进程里跑 `scenarios --offline`，输出写到临时目录。

CI 每次都会跑这两部分。改动下单顺序、订单生命周期或 `deribit/perp.py` 时：

- 测试必须保持通过。
- 新的失败路径要在 `FAULT_SCENARIOS` 里补一个场景。
- 同时按 `docs/AI_AGENT_HANDOFF.md` 的约定，同步更新 `specs/tla/`。

## 局限

- 模拟交易所只覆盖本项目用到的接口和字段，不模拟手续费结构、保证金规则、MMP 或 post-only。
- 挂着的订单不会被后续行情撮合。
- 场景里的时间是真实时钟，不能跨日推进。所以跨日结算和交割路径仍要靠单元测试和 `specs/tla/RunProtocol.tla` 覆盖。
- `testnet-ordering` 是唯一会向真实交易所下单的命令，只连 testnet，`base_url` 不对就拒绝运行。
