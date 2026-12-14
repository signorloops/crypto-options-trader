# Deribit Testnet 部分成交与超时撤单演练方案及实测记录

> 演练日期：2026-12-14（UTC `11:05–11:07`）  
> 目标环境：**严格仅限 Deribit Testnet**（`https://test.deribit.com/api/v2`），绝不触碰主网或 `output/live/` / `output/testnet/live/`。

---

## 1. 演练背景与历史痛点

实盘执行链路中的两条异常分支此前仅在离线模拟交易所（`scripts/sim_exchange/`）验证过：
1. **零成交超时撤单**：限价单在 `fill_timeout_seconds` 内零成交 → `wait_for_order_fill` 调 `_try_cancel` 撤单 → 抛 `OrderNotConfirmed(partial_fill=0)` → 执行器干净跳过、不留挂单、落 `partial`。
2. **部分成交 → 超时撤单 → 账本记录与 Phase B 屏障**：限价单部分成交后剩余挂单超时 → `_try_cancel` 撤掉剩余量 → `_capture_partial_fill` 读取实际成交量 → 抛 `OrderNotConfirmed(partial_fill>0)` → `OptionsRebalancer._handle_not_confirmed` 写入 `confirmed_orders`（标 `partial_cancelled=True` 并经 `private/get_user_trades_by_order` 拉取真实手续费）→ 若该腿属 Phase B（mandatory hedge），拉下降风险屏障、阻止后续 Phase C/D 腿提交 → `_execute_live_target` 落 `partial` 状态且无孤儿挂单。

2026-12-13 在 testnet 跑旧版 `scenarios.partial_fill` 时未能逼出真实部分成交，原因有两点：
- 旧场景强制要求空账户起步（当前 testnet 账户持有 `101.7` 张 `BTC-18DEC26-50000-C` 空头）；
- 旧场景采用默认 `limit_offset_pct=0.02` 与 `fill_timeout_seconds=15.0`，超出量仅 `+0.5` 张——价格上抬 2% 会直接吃穿多层卖盘，且 15 秒窗口内 testnet 做市机器人迅速补满 `0.5` 张导致全成。

---

## 2. 演练方案设计（`scripts/sim_exchange/`）

在 `scripts/sim_exchange/scenarios.py` 新增 `pick_partial_fill_candidates` / `restore_to_baseline` / `partial_fill_drill`，并在 `scripts/sim_exchange/__main__.py` 暴露子命令 `testnet-partial-drill`。

### 2.1 安全与隔离不变量

| 安全项 | 强制保障 |
|--------|---------|
| 仅限 Testnet | 强制设置 `deribit.testnet=True` 且硬断言 `rest.base_url == "https://test.deribit.com/api/v2"`，否则退出 |
| 凭据零触碰 | 经 `CRYPTO_OPTIONS_CONFIG_DIR` 由既有 `config/loader.py` 读取，不读取、不修改、不打印 `account.yaml` |
| 状态目录隔离 | 禁止将 `--dir` 指向 `output/`、`output/live/`、`output/testnet/` 或 `output/testnet/live/`；演练状态写入 `output/testnet/drill/...` |
| 基线仓位保护 | 演练前快照 `baseline = ctx.actual()`，选腿排除全部基线合约；每次 `run_target` 均原样保留基线目标（`delta=0` 零下单） |
| 自动恢复与核验 | 每个阶段在 `finally:` 中调用 `restore_to_baseline` 撤掉非基线挂单并平掉非基线仓位，核验最终仓位 `== baseline` 且非基线挂单为 `0` |

### 2.2 两阶段演练设计

1. **阶段 1 — 零成交超时撤单（`timeout-zero-fill`）**：
   - 选取非基线廉价 OTM 合约，临时设 `limit_offset_pct = -0.40`（买价低于最优卖价 40%，远低于买一价）、`fill_timeout_seconds = 3.0`，下单 1.0 张（满足 `min_order_value = 0.001 BTC`）。
   - 验证：挂单 3 秒超时 → 自动撤单 → `filled == 0`、`rc == 1`、`status == "partial"`、交易所无挂单、无幽灵成交记录。
2. **阶段 2 — 阶梯盘口部分成交 → 超时撤单 → Phase B 屏障（`partial-attempt-N`）**：
   - 扫描实时 testnet 深度（`public/get_order_book(depth=5)`），挑选满足以下条件的「阶梯断层」廉价合约（`0.0015 <= ask0 <= 0.03`）：
     - `ask0` 挂单量小（`0.2 <= ask0_size <= 15.0`），且存在严格断层（无 `ask1` 或 `ask1_price > ask0_price`）；
     - 买盘深度 `total_bid >= ask0_size + excess`，保证最坏全成时也可低成本一键平回。
   - 临时设 `limit_offset_pct = 0.0`（使 `build_limit_price` 精确生成 `limit_price == ask0_price`，绝不跨档吃 `ask1`）与 `fill_timeout_seconds = 3.0`。
   - 同时下达两腿目标：
     - **Phase B**：买入 `ask0_size + excess`（`excess` 最高 10.0 张，远大于旧版 0.5 张，降低被做市 3 秒内补满概率）；
     - **Phase D**：卖出小额独立非基线合约 `dep_short`（验证 Phase B 部分成交后降风险屏障立即阻断 D 腿提交）。
   - 验证：`0 < filled < ordered`、`rc == 1`、`status == "partial"`、`confirmed_orders` 含 `partial_cancelled=True` 与真实手续费、交易所订单历史与本地 `fills` 逐笔一致、D 腿零提交且列入 `blocked_dependents`、无剩余挂单。

---

## 3. 2026-12-14 Testnet 实测记录

### 3.1 运行命令

```bash
env -u DERIBIT_API_KEY -u DERIBIT_API_SECRET \
  CRYPTO_OPTIONS_CONFIG_DIR="$HOME/.config/crypto-options-trader/testnet" \
  .venv/bin/python -m scripts.sim_exchange \
  --dir output/testnet/drill/partial_fill_20261214 \
  testnet-partial-drill --timeout 3.0 --attempts 2
```

### 3.2 演练结果明细

| 阶段 | 目标合约 | 盘口快照 | 限价 / 数量 | 交易所订单号 | 成交结果 | 返回码 / 状态 | 关键路径验证 |
|------|---------|---------|------------|------------|---------|--------------|-------------|
| 阶段 1：零成交超时撤单 | `BTC-1JAN27-60000-C`（Phase B 买） | `ask0=0.0025` | `0.0015` / `1.0` | `131105372964` | `0.0 / 1.0`（3s 超时撤单） | `rc=1` / `partial` | 超时撤单干净、零挂单、无幽灵 fill |
| 阶段 2：部分成交超时撤单 + 屏障 | B: `BTC-1JAN27-60000-C`（买）<br>D: `BTC-29JAN27-92000-C`（卖 `1.1`） | `ask0=0.0025 × 0.6`<br>`ask1=0.0026` | `0.0025` / `10.6` | B: `131105389672`<br>D: **未提交** | **真实部分成交 `0.6 / 10.6` @ `0.0025`**，剩余 `10.0` 在 3s 超时撤单 | `rc=1` / `partial` | `partial_cancelled=True`，真实手续费 `0.00018 BTC`（`fee_source=actual`），D 腿被屏障阻断零提交，账本与交易所历史一致 |
| 自动恢复（`restore`） | `BTC-1JAN27-60000-C`（Phase C `reduce_only` 卖） | `bid0=0.0023` | 市价可成交限价 / `0.6` | `131105401936` | 全成 `0.6 / 0.6` @ `0.0023`，真实手续费 `0.0001725 BTC`（触发 12.5% cap） | `rc=0` / `confirmed` | 仓位精确回到基线，无额外仓位或挂单 |

### 3.3 演练前后账户与状态核对

| 核对项 | 演练前 | 演练后 | 结论 |
|--------|--------|--------|------|
| 期权持仓 | `空 101.7 张 BTC-18DEC26-50000-C` | `空 101.7 张 BTC-18DEC26-50000-C` | 完全一致（零订单触碰） |
| 永续持仓 | `0 张 BTC-PERPETUAL` | `0 张 BTC-PERPETUAL` | 完全一致 |
| 交易所挂单 | `0` | `0` | 无遗留挂单 |
| Testnet `balance` | `102.780211 BTC` | `102.779738 BTC` | 差额 `-0.000473 BTC`，与账本净现金流 `-0.0004725 BTC`（价差 `-0.00012` + 双边真实手续费 `-0.0003525`）精确吻合 |
| `output/testnet/live/execution_state.json` SHA-256 | `0e48cca37764095d9ddc4a55150f32eb28c2e4e0b5f81b5e1436949cb7e4a3ad` | `0e48cca37764095d9ddc4a55150f32eb28c2e4e0b5f81b5e1436949cb7e4a3ad` | 逐字节未改动 |
| `cot-testnet --monitor` | 正常（exit 0） | 正常（exit 0，MM 7.9% / 压力损失 29.8%） | 通过 |

---

## 4. 离线回归测试覆盖

`tests/test_sim_exchange.py::SimExchangeScenariosTest::test_partial_fill_drill_preserves_baseline_and_blocks_phase_d` 在离线固定盘口上预置 `-101.7` 基线空头仓位，端到端验证：
- 两阶段演练（零成交超时撤单 + 部分成交超时撤单与 Phase B 屏障）均返回零 `problems`；
- 基线空头仓位全过程零下单且演练后精确保持 `-101.7`。
