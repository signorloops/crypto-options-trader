# BTC Inverse Synthetic Short-Vol：AI Agent 交接文档

> 交接日期：2026-07-18（Asia/Hong_Kong）<br>
> 项目目录：`/Users/linus/Documents/crypto-options-trader`（历史小节中的 `/home/linus/Documents/crypto_options_trader` 为原 Linux 检出路径，已失效，以本行为准）<br>
> 当前任务性质：理论审查、架构纠偏与后续实施交接<br>
> 目标策略：**BTC inverse synthetic short-vol**<br>
> 当前状态：Phase 0–6 + 审计优先批（A1–A5/A7/A8）+ 历史数据包 / walk-forward + **B1/B2 + P0-5 MVP（§0.9–§0.10）+ 第十三～十七轮 + 第十八轮审查（§0.16）+ 第十九轮修复 R18-1/R18-2 + A7 文档对齐（§0.17）+ 第二十轮补记：理论修复 2369580（E1 force-reduce 时序半边已修）+ P0–P3 四轮修复（47919ba 深崩保证金下限/张数步长/真实费用/状态持久化/walk-forward 去重/执行加固；0d7e408 ruff/日志持久化/数据健壮性/清理；978ce3e step3 拆分 tail_engine/层级反转修复；dba042b 分层/文档/死代码/打包——详见 §0.18，各轮 205 passed / ruff clean）** 已落地；A6（sizing 层统一半边；executor 量化已由 47919ba 落地）/A10–A13 与完整 event-sourcing 仍开；E1 的 force-reduce 时序半边**已修**（`reduce_wings` 参数接线，见 §0.18）；backtest-engine-deep 维度已跑（0 新发现，视为已覆盖）；A7 已修（代码早先接线，§0.17 对齐文档）+ **第二十一轮（2026-08-27，§0.19）：全项目冗余审计 7 维度 58 条（50 confirmed）并修复死代码/断链/依赖漂移/配置死键/重复逻辑/文档失实，341 passed / ruff clean（基线 commit cba2d63）** + **第二十三轮（2026-08-30，§0.20）：重构审计 6 维度 40 条（38 confirmed / 2 refuted）+ 第一批修复 5 项（wheel 打包/文档断链/coverage 基线/重复测试）+ 第二批不变量收口 7 项（结算谓词/快照 resolver/预计算 plan/premium 净额/MM divergence 门/依赖/DEFAULTS 层）+ 第三批结构性 7 项（paper 迁出/因子层迁移/common 归位/微模块合并/同名改名/Rebalancer 拆分/测试行为重组）——40 项发现全部处置，359 passed / ruff clean** + 第二十四轮（2026-10-17，§0.21）实盘执行路径 4 项 + **第二十五轮（2026-12-07，§0.22）：全项目硬伤审查 10 项全部修复（风险模型致策略空转→持有期压力预算 + perp 紧急缩减；默认运行点端到端测试；合成数据/walk-forward warm-up；HTTP 400 错误码分类；撤单-成交竞态；运行时刻守卫 + 逐腿交割价；30 天常数期限 IV + DVOL/交割价回填 + 实盘 cache 分离；冷启动改真实仓位单日决策；研究定仓跟随 NAV；主网确认 + --monitor），429 passed / coverage 89.25% / ruff clean，commit 1df3dce（PR #1）** + **第二十六轮（2026-12-08，§0.23）：理论/数学审查 8 项全部修复——策略改为 BTC 本位 Wheel（币 ⇄ USD 轮转，取代「裸 Put → 多头 perp → 备兑 Call」，ADR `docs/design/btc-base-wheel.md`）、GARCH 合成生成器零 edge、regime 阈值、同日来回交易、tick 滑点、historical spot 时刻校验、ES/最差日/偏度、walk-forward 训练段选参，458 passed / coverage 89.09% / ruff clean，未 commit**。 + **第二十七轮（2026-12-08，§0.24）：TLA+ 形式化分析实盘执行与状态推进（`specs/tla/` 4 个模型），F1–F7 七类反例全部修复（A 腿屏障 / 规划期门控含 Phase C / Perp 移到期权腿之间 / 陈旧 strategy 拒绝 / `OrderStateUnknown` / 按 label 清扫成交 / macOS F_FULLFSYNC）+ 代码审查 8 条修复 + 模拟交易所故障注入发现的 Perp 补偿漏记，511 passed / coverage 89.78% / ruff clean；模拟交易所入库 `scripts/sim_exchange/`，PR #2** + **第二十八轮（2026-12-13，§0.25）：修复 `--monitor` 压力损失未过滤已交割短腿与保护翼（`run_trade/monitor.py`）、`specs/tla/run_tlc.sh` 逐项断言并接入 CI（`.github/workflows/ci.yml` `tla` job，固定校验 `tla2tools.jar v1.7.4`）、完成真实历史期权链数据方案调研（`docs/design/historical-options-data.md`），513 passed / coverage 89.80% / ruff clean（本地 master，未 push）** + **第二十九轮（2026-12-13 晚 – 12-14，§0.26）：回测管线端到端验证（Tardis `options_chain` 流式导入 + Deribit 免费交割价/funding 辅助数据 + 每日公开行情归档；修复缺口日交割价截断 / 逐腿交割价映射 / 合约创建日覆写）、141 组参数敏感性分析（`docs/param-sensitivity-analysis.md`，仅合成数据，默认值均在建议区间内）、真实 testnet 部分成交 0.6 / 10.6 → 超时撤单 → Phase B 屏障阻断 D 腿（`docs/testnet-partial-fill-drill.md`，基线仓位零触碰）、`--monitor` webhook 告警、adopt-state 当天按实际仓位估算压力损失，548 passed / coverage 90.65% / ruff clean（本地 master，未 push）** + **第三十轮（2026-12-14，§0.27）：补记 §0.26；修复合成 smoke bundle 误标为 `tardis_options_chain`（写入端逐行打来源标记，导入端自动标注 `synthetic` / `tardis_options_chain` 并在 manifest 记 `data_provenance`，混合输入或合成冒充真实一律 `DataProvenanceError`，smoke 判定集中到 `backtest/metrics.is_smoke_source`），556 passed / coverage 90.84% / ruff clean（本地 master，未 push）** + **第三十一轮（2026-12-15，§0.28）：实盘路径深度代码审查（只审查不改代码），18 条（P1×1 / P2×7 / P3×10，无 P0），报告 `docs/opus-deep-review.md`** + **第三十二轮（2026-12-15，§0.29）：修复 P1-1——partial 落盘 `pending_strategy`、次日自动收敛（保留 entry_mark / exit policy / 止盈 / USD lots）、`--adopt-state` 先收敛、拒绝时紧急减仓通道（只买回空头期权）、调度同日重试，TLA `RunProtocol` 加 `CONVERGE` / `NoStaleRefusal`，585 passed / coverage 91.24% / ruff clean（分支 `fix-partial-convergence`，已合并本地 master，未 push）** + **第三十三轮（2026-12-15，§0.30）：修复深审 P2-1 / P2-3 及 P2-2 第 1、3 点——实盘闸门按风险度量判定降风险，新增风险按 new_risk 校验，578 passed / coverage 91.03% / ruff clean（分支 `fix-margin-gate-p2`，已合并本地 master，未 push）** + **第三十四轮（2026-12-15，§0.31）：复审 P1 的 B1 / B2 / B4——降风险通道只对状态 / 收敛类失败开放（`StateConsistencyError`；propose 异常与行情不可用不进通道）、`specs/tla/README.md` 标注 `NoStaleRefusal` 的前提（自动收敛可失败）、补真实 planner（sim_exchange）的紧急通道用例，615 passed / ruff clean（分支 `fix-emergency-scope`，基线 master `9d871ce`，只 commit 不 push）** + **第三十五轮（2026-12-15，§0.32）：复审 B-1 / B-2 / B-3——冷启动「交易所仓位无法表示」与本地状态内容非法（合法 JSON、字段损坏）归入 `StateConsistencyError`（进降风险通道，与收敛 / JSON 损坏同口径），`specs/tla` 更正「重做结算缺交割价」为 propose 阶段失败（不进通道），631 passed / ruff clean（分支 `fix-emergency-bfollowup`，基线 master `74881dc`，只 commit 不 push；TLC 仍未实跑）**。工作区可能有未提交改动，必须保留。`dry_run: true` 未改。
> **维护约定（长期有效）**：本项目任何逻辑、架构、配置或审计变动都必须**同步更新本文件**——新增「第 N 轮」小节记录本轮做了什么/验证证据/遗留项，或修订受影响的 §1–§19。不得让本文件与代码漂移。改动下单顺序、订单生命周期、跨日状态推进或原子落盘时，还须同步更新 `specs/tla/` 对应模型并重跑 `specs/tla/run_tlc.sh`；新的失败路径在 `scripts/sim_exchange/scenarios.py::FAULT_SCENARIOS` 补场景（详见 §0.24）。
>
> **历史小节锚点注意（2026-08-27）**：§0.5–§0.17 中的行号引用会随后续重构漂移（如 `strategy/wheel.py:363` 实际已移至 `:182`；`run_trade.py:211` 的 `_persist_live_state` 已迁 `run_trade/session.py`），脚本路径 `.claude_audit_*.js` 已归档至 `docs/audits/`（round18 工作流脚本未保留、不可重放）。执行历史指令前先以「函数名+模块路径」重新定位；最新状态以 §0.18/§0.19 为准。

---

## 0. 进度交接（2026-07-17 第七轮：Phase 6 回测与文档）

> 本节为实施进度更新，供下一位接手 Agent 优先阅读；下文 §1–§18 为原始审查结论，仍然有效。

### 0.1 已完成

**Phase 0–5**：结算、lot 守恒、执行依赖、场景 MM、双边 wing / 严格 premium / 持久 exit（见前几轮）。

**Phase 6（回测与文档重建 — 本轮）**：

- `models/fees.py`：带生效日的 option trade（price cap）、daily/非 daily delivery、perp trade bps、8h funding 连续计提；旧扁平字段兼容。
- `backtest/engine.py`：接线 FeeSchedule（trade/delivery/funding/perp fee）。
- `backtest/metrics.py` + `step4_backtest.py`：双计价 NAV、CAGR/回撤/尾部损失、buy-and-hold；`synthetic` → `smoke_test` 标签。
- `config/default.yaml` / `schema.py`：费率字段。
- `docs/PROJECT_GUIDE.md`：产品叙事改为 inverse synthetic short-vol；趋势说明与代码对齐。

### 0.2 本轮验证证据

```text
.venv/bin/python -m pytest        # 103 passed
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

### 0.3 关键决策（后续不要回退）

- synthetic 回测只标 smoke test，不作收益结论。
- delivery fee 区分 daily（启发式：非周五）与非 daily；正式回测应读 instrument kind。
- funding 用 8h rate 连续计提；`perp_funding_rate_daily / 3` 仅作旧配置桥接。
- 文档不再使用 cash-secured / assignment / 实物接货表述。

### 0.4 下一步（可选深化）

- 接入真·历史期权链（Tardis/自建落盘）填满 `HistoricalMarketBundle`；正式 research 关闭 `allow_delivery_price_proxy`。
- 多 wing 并行账本；implied vs realized edge。
- 审计 backlog：A6、A10–A13（低优先）。
- 保持 `dry_run: true`，不连主网。

### 0.5 仍未解决的风险

- 真历史链仍依赖外部落盘；当前 `data.source: historical` 是 **文件 bundle 适配器**，不是 Tardis 级自动抓取。
- IV 信号仍偏 mark/近月。
- 场景集以 spot 为主；vol/time/skew 联合重估可继续加深。
- `dry_run: true` 未改；未连接主网。

### 0.9 第十一轮（2026-07-18）：修复 B1 / B2

> 接手 Agent 验证 §0.8 复现表后实施；工作区在修前已有 `docs/AI_AGENT_HANDOFF.md` 与 `.claude_audit_workflow.js` 未提交改动，本轮增量编辑，未覆盖用户文件。

**B1（High）— `models/margin.py`**：移除 `__post_init__` 的 volatile 哨兵分支（保留 calm 兼容同步）。`margin_config_from_dict` 默认 `min(ceiling, 0.05)` 与魔数 `0.05` 哨兵冲突导致的静默抬门控已消除。

**B2（Medium）— `run_trade.py::_execute_live_target`**：无论 Perp 是否风险增加，一律先跑期权 rebalance，确认后再执行 Perp；期权未达标则不触碰 Perp。

**测试**：

- `tests/test_short_vol_risk_invariants.py::test_volatile_new_risk_gate_survives_ceiling_change`（B1：改 ceiling=0.25/0.40 后 gate 仍 0.05、定仓仍 0）
- `tests/test_live_execution.py`：顺序断言改为 `["options", "perp"]`；新增期权失败时跳过 Perp
- `tests/test_quantity_conservation.py`：显式设 `new_risk_limit_volatile=100.0`（不再依赖被删的 volatile 同步）

**验证证据**：

```text
.venv/bin/python -m pytest        # 119 passed
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

B1 红绿：临时恢复旧 volatile 哨兵 → `nrl_v=0.4 size=0.32`（断言会红）；恢复修复后全绿。

**建议下一步**：P0-5（见 §0.10，已完成 MVP）→ 补完剩余 7 维度对抗审计 → A6 / A10–A13。

### 0.10 第十二轮（2026-07-18）：P0-5 实盘策略状态消费真实成交（MVP）

快照式 canonical strategy state（非完整事件溯源）：

- 新增 [`execution/strategy_state.py`](execution/strategy_state.py)：`WheelState` / wings / lots / premium 序列化；`reconcile_strategy_to_actual`（按 actual 裁剪张数、fill VWAP 写 `entry_mark`、premium 以 previous+fills 推进、perp≈0 时 `close_lots_when_perp_flat`）。
- [`LiveExecutionState`](execution/live_state.py)：`strategy` + `strategy_committed_at`，`version=2`。
- [`tail_engine.propose_live_day`](strategy/tail_engine/orchestrator.py)：从循环体抽出单日决策；研究路径 `run_step3`（`strategy/tail_engine/cli.py`）仍全历史模拟。（原 `step3_substrat.propose_live_day`，P3 重构已迁移）
- [`run_trade._resolve_strategy_target`](run_trade.py)：有 `strategy` → 单日 propose（禁止 mark 重放）；无则冷启动 mark-replay + warning；`--plan` 不 commit。
- 仅 `status=confirmed` 且对账成功后 commit；`partial` / adopt 保留旧 blob（adopt 仍 `strategy=None`，不自动猜 lot）。

> **§0.11 修订（2026-07-19）**：本节上述三处实现细节已被第十三轮修复改进——
> ① `reconcile_strategy_to_actual` 的 premium 不再「以 previous+fills 推进」，改为**从全量 `all_fills` 重建**（C4：修复 partial 期间成交权利金永久丢失）；
> ② reconcile 在 Call 腿被 actual 缩减/丢弃时**按 delta 调 `release_call_cover`**（L2：修复备兑 Call 容量泄漏）；
> ③ `_resolve_strategy_target` 的 `reuse_daily_target` **额外要求 `status == "confirmed"`**（C3：修复 partial 同日 retry 复用陈旧 strategy 导致当日新开腿被丢弃）。
> expected_cashflow 校验改为**总余额交叉校验**（C5）。详见 §0.11。

**测试**（`tests/test_live_state_reconciliation.py`）：重启保 lot、partial 张数、fill 进 premium（非 mark）、plan/fail 不 commit、冷启动仍走 `run_step3`。

**验证证据**：

```text
.venv/bin/python -m pytest        # 125 passed
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**遗留（本轮明确不做）**：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot。

**建议下一步**：补完剩余 7 维度对抗审计 → A6 / A10–A13 → 可选深化 event-sourcing。

### 0.11 第十三轮（2026-07-19）：对抗式深审第三轮 — 发现并修复 C1–C5 / F1 / L1 / L2

> 接手 Agent 续跑 9 维度对抗式审计工作流（`.claude_audit_workflow.js`，本轮新增 `committed-strategy-state` 维度专审 P0-5 对账代码）。账户级 429 再次打断（37 agents，17 完成 / 20 error），综合阶段存活 3 条；finder 已产出但 verifier 未达 ≥2 票的另有 5 条，由主 Agent 用已加载上下文 **solo trace 全部确认成立并修复**。工作区在修前已含第十二轮未提交改动，本轮增量编辑，未覆盖用户文件。

**本轮新发现并修复（C 系列 + F1/L1/L2，排除已知 A1–A13/B1/B2）**：

| 编号 | 严重度 | 位置 | 一句话 | 修复 |
|------|--------|------|--------|------|
| L1 | 🔴 High | `strategy/lots.py:107-114` | `call_cover_capacity_btc` with-lots 分支 `min(unmatched, perp_btc)` 未从 perp_btc 扣减已 matched 的 Call；inverse perp BTC 敞口随 spot 上涨缩小但 lot.matched 固定 → rally 后新增卖 Call 越过实际对冲量变裸 Call（实测 NAKED=0.5 BTC） | with-lots 改 `max(0, min(unmatched, perp_btc - matched))`，与无 lot 分支对称 |
| C3 | 🔴 High | `run_trade.py:394-399` | `reuse_daily_target` 只判 decision_date、不检查 status；partial 同日 retry 复用陈旧 strategy(S_{N-1}) 当 proposed，reconcile 只遍历 S_{N-1}.shorts → 当日新开腿被静默丢弃（含止盈元数据 + 权利金） | reuse 加 `status == "confirmed"`；partial 落到 `_resolve_from_committed_strategy` 重决策 |
| C1 | 🟠 Medium | `models/margin.py:230-236` + `_long_option_mm` | 多头 tail/call-wing 的 mark 以正号累加进维持保证金（资产误计为负债）；Deribit 对净多头期权 MM=0，equity 已含其 MTM → headroom 缩水、short-put 定仓被砍 5–30%（高 IV 捡尸体档位最严重） | 删除 `_long_option_mm` 累加（多头贬值已由 scenario_shock 用 payoff 正确扣减）；移除死函数 |
| F1 | 🟠 Medium | `models/fees.py:113-118` | `option_delivery_fee_btc` 在 cap=0（OTM 作废）时回退 raw，对作废周权收 0.00015 BTC/张，费用随 payoff 非单调（OTM 比 slightly-ITM 收更多），系统性拖低回测 P&L | 改 `min(raw, cap)`（cap=0 → fee=0） |
| C2 | 🟠 Medium | `strategy/tail_engine/lifecycle.py`（`_settle_expired_wings` / `_wings_excluding_settled`；原 `step3_substrat.py:932-939`，行号已迁移） | tail 拒单整盘回滚 `wings = wings_snapshot` 复活当日已结算的到期 wing；`_expiry_dte` 对过期后每天恒 0 且无幂等守卫 → 次日重复结算同一笔交割（污染研究/回测会计；live 被 reconcile 安全网拦住） | 新增 `_wings_excluding_settled`，回滚时排除当日到期 wing（结算不复活） |
| C4 | 🟠 Medium | `execution/strategy_state.py::reconcile` + `run_trade.py:549-567` | reconcile 以 `previous.strategy.premium` 为底叠加 `new_fills`，但 partial 把成交写入 `previous.fills` 不写入 premium → 下次 commit 该成交被 `_new_unique_fills` 去重后永久丢失（实测 Day1 + partial B + Day3 少 0.05 BTC） | 新增 `all_fills` 参数，从全量成交重建 premium；run_trade 传 `existing + new` |
| C5 | 🟡 Low-Med | `execution/strategy_state.py` cashflow 校验 | `expected_cashflow` 与 `net` 同公式同输入（`_option_cashflow(new_fills)` vs `apply_fills_to_premium(new_fills)`）恒等 → 一致性校验永不告警（虚假安全感） | 改总余额交叉校验：rebuild 余额 vs `previous.gross + 本轮增量`（两条独立路径） |
| L2 | 🟢 Low | `execution/strategy_state.py::reconcile` shorts 循环 | reconcile 用 actual 改 Call contracts / 丢平仓腿却不调 `release_call_cover`、不重缩 `lot.matched` → 备兑 Call 容量永久泄漏（保守型，侵蚀权利金收入能力） | Call 腿丢弃/缩减时按 delta 调 `release_call_cover` |

**审计覆盖**：9 维度 finder（lot-conservation / premium-tail-budget / margin-model / settlement-expiry / execution-barriers / backtest-accounting / strategy-rules / live-state-targets / committed-strategy-state）。其中 5 维度 finder 因 429 中断无产出（premium-tail / execution-barriers / backtest-accounting / strategy-rules / live-state-targets），仍为下轮 backlog。存活的 margin / settlement / committed-strategy-state 三维度 + solo 复核的 lot-conservation 共产出上述 8 条（finder 已产出但 verifier 被 429 掐断的 lot-conservation「capacity rally」、committed-strategy-state「partial 丢权利金 / reconcile 漏释放 cover / expected_cashflow 恒等」均由主 Agent 独立 trace 确认）。

**测试**（`tests/test_wing_settlement.py 等（按行为拆分，见 §0.20.3）`，10 用例，纪律：现状能过、修完即红）：C1 多头不计 MM；F1 OTM 交割费=0；L1 rally capacity 扣 matched；C2 `_wings_excluding_settled` 排除到期 wing；C3 confirmed 复用 / partial 不复用陈旧；C4 全量重建 premium；C5 分歧告警；L2 partial / 平仓释放 cover。

**验证证据**：

```text
.venv/bin/python -m pytest        # 135 passed（+10 本轮）
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**仍未解决 / 已知（非本轮新发现）**：

- A6 / A10–A13 仍开（已知低）。
- §0.10 遗留：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot（L2 缓解了 reconcile 释放 cover，但未做 actual→lot 的反向重建）。
- 5 个审计维度因账户 429 未跑（速率重置后可 `Workflow({scriptPath: "docs/audits/claude_audit_workflow.js"})` 重跑；脚本本轮已更新：基线 117→125→135、CONTEXT 加入 B1/B2/P0-5 新代码、新增第 9 维度 `committed-strategy-state`。脚本已归档至 `docs/audits/`，缓存 runId `wf_0d274435-ad9` 已过期，重跑会从头执行）。
- `_settle_expired_wings` 仍按「日」幂等（C2 修了 snapshot 复活路径，但未加跨日持久化 settled-set；当前 reconcile 安全网 + 本修复已封堵已知复活路径）。

**建议下一步**：速率重置后补完 5 个未跑维度 → A6 / A10–A13 → 可选 orphan lot 反向重建 / 完整 event-sourcing。

### 0.12 第十四轮（2026-07-19）：对抗式深审第四轮 — 补审 5 维度 + 回归复核，发现并修复 D1–D5

> 续跑专项工作流 `.claude_audit_round14.js`（5 个上轮 429 未跑维度 + 第 6 维「round13-fixes 回归对抗」）。账户 429 在 verify 后半段再次出现（34 agents，18 完成 / 16 error），综合阶段存活 4 条 finding（合 3 cluster）；finder 已产出但 verifier 未达 ≥2 票的另有 4 条，由主 Agent **solo trace 全部确认**，其中 2 条本轮修复、2 条记为残留。工作区增量编辑。

**本轮新发现并修复（D 系列，排除已修 A1–A13/B1/B2/C1–C5/F1/L1/L2）**：

| 编号 | 严重度 | 位置 | 一句话 | 修复 |
|------|--------|------|--------|------|
| D1 | 🟠 Med | `run_trade/session.py` 的 `_persist_live_state`（原 `run_trade.py:211`，run_trade 拆包后迁移） | `_persist_live_state` 把 fills 截到 `[-1000:]`，但 `gross_option_cashflow_btc` 无界累加；C4 让 reconcile 从 all_fills 重建 premium → 二者永久偏离、committed premium 系统性低估、尾部预算被压低（**C4 修复引入的回归**） | 移除截断（premium.ledger 本就无界，截 fills 只造口径不一致）；更新 `test_live_execution` 旧断言 |
| D2 | 🟠 Med | `deribit/executor.py:253,211` | `_instrument_rules(symbol, mid)` 按 mid 选 tick，但 `_round_price` 作用在 offset 后的限价；buy 跨 tick 档（真实 BTC 期权 >=0.005 用 0.0005）时生成非 grid 价被 Deribit 10043 拒单 → break 中止整轮 | 拆 `_instrument_rules` 返回原始 info + `_select_tick(info,price)`；按最终限价重选档并自洽取整（≤2 次收敛） |
| D3 | 🟢 Low | `execution/strategy_state.py:288` | reconcile 的 entry_mark 只从 `new_fills` 取 VWAP；C3 让 partial→retry 保留当日腿，但该腿成交在 partial 期间已落 all_fills（本轮 new_fills 空）→ entry_mark 残留 paper snap mark（**C3/C4 兄弟回归**） | vwaps 改用 `effective_fills`（与 premium 同源） |
| D4 | 🔴 High | `execution/orders.py` + `deribit/executor.py:556` | `wait_for_order_fill` 超时取消后 raise `OrderNotConfirmed` 不返回部分成交；handler 只 continue → 取消前已部分成交（限价 OTM 期权常见路径）从 confirmed_orders 丢失 → 权利金与 entry_mark 永久偏离 | `OrderNotConfirmed` 携带 `partial_fill`；`_capture_partial_fill` 取消后取终态；handler 记录部分成交 |
| D5 | 🟠 Med | `run_trade.py:_projected_margin_allowed` | 实盘 MM 闸门直接用 `simulate_portfolio_mm` 原始返回，非空组合却得 <=0（API 异常：rate-limit 截断/simulated_positions 未识别）时 `projected_pct=0<=limit` 直接放行；带 divergence 容差的 `portfolio_mm_btc` 生产零调用（死代码） | 非空组合 projected_mm<=0 → fail-closed（execute 拒绝 / plan 告警） |

**审计覆盖**：6 维度（premium-tail / execution-barriers / backtest-accounting / strategy-rules / live-state-targets / round13-fixes-regression）。其中 premium-tail、strategy-rules 两维度 finder 仍因 429 无产出，留待下轮。

**solo 复核确认但本轮记为残留（未改代码，根因清晰、优先级低于 live 路径）**：

| 编号 | 严重度 | 位置 | 一句话 | 为何暂不修 |
|------|--------|------|--------|-----------|
| R1 | 🟠 Med | `backtest/walk_forward.py:177` | OOS 聚合把各折（每折 equity 从 initial 重置）pd.concat 当连续曲线算 CAGR/最大回撤；守卫 `"nav_btc" in columns` 是死代码（实际列是 `equity_btc`），折边界 1.10→1.0 跳变被当真实回撤、total_return 只取末折 | **已在 §0.13 修复** |
| R2 | 🟡 Low-Med | `backtest/engine.py:233` | `_settle_expired_options` 无「已结算 symbol」去重守卫；若 target 跨到期日仍给该 symbol 非零目标 → 结算(归零)→rebalance 重开→次日再结算，无限循环累积 phantom payoff | **已在 §0.13 修复** |

**测试**（`tests/test_executor_settlement_paths.py（按行为拆分）`，5 用例，现状能过-修完即红）：D1 不截断 fills、D2 buy 跨档重选 tick、D3 entry_mark 全量、D4 部分成交取消后记录、D5 非空 MM<=0 fail-closed。另更新 `tests/test_live_execution.py` 旧截断断言为不截断。

**验证证据**：

```text
.venv/bin/python -m pytest        # 140 passed（+5 本轮）
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**仍未解决 / 已知**：

- A6 / A10–A13 仍开（已知低）。
- R1 / R2 已在 §0.13 修复。
- 2 个审计维度（premium-tail、strategy-rules）finder 因 429 无产出；下轮速率重置后 `Workflow({scriptPath: "docs/audits/claude_audit_round14.js"})` 重跑（脚本已归档至 `docs/audits/`，历史缓存 runId 已过期，重跑会从头执行）。
- 综合阶段 missed_areas（7 条，下轮深挖）：C1 删除多头 MM 后 shock/unit_mm 是否失真、F1 `min(raw,cap)` 边界、L1 多 lot/matched 跨 lot 边界、C2 `_wings_excluding_settled` 到期日当天 vs 次日边界、reconcile 每次重建 premium 销毁 ledger 历史 reason/date、release_call_cover 与 close_lots_when_perp_flat 顺序、perp 执行器是否存在同类 grid 选档缺陷。

**建议下一步**：补完 2 个未跑维度 → A6/A10–A13 → 可选深化 live event-sourcing。

### 0.13 第十五轮（2026-07-19）：修复 §0.12 残留 R1 / R2

> 接手 Agent 独立复现确认 §0.12 残留 R1/R2 成立后实施；D1–D5 已在 `aa85c98` 落地，本轮不重做。

**R1（Medium）— `backtest/walk_forward.py`**：`"nav_btc" in columns` 守卫为死代码（引擎列名是 `equity_btc`）。各折从 `initial` 重置后裸 `pd.concat` → 折边界假回撤、`total_return` 只取末折。新增 `_link_oos_equity`：按各折 `strategy_return` 跨折复利链接并重算 `equity_btc` / `daily_pnl` / `cumulative_*`。

**R2（Low-Med）— `backtest/engine.py`**：`_settle_expired_options` 无 settled-set；target 跨到期日仍非零时实测结算 2 次、phantom payoff 翻倍。引入持久 `settled_ids`；rebalance 对已到期/已结算合约强制 `desired=0`（禁止 reopen）。

**复现（修前）**：

| 项 | 修前 | 修后 |
|----|------|------|
| R1 两折 +10% / +5% 裸 concat `max_dd` | ≈ −8.2%（假） | ≥ 0 |
| R1 `total_return` | 0.05（末折） | 0.155（复利） |
| R2 跨到期非零 target 结算次数 | 2 | 1 |

**测试**（`tests/test_walk_forward_overlap.py + test_engine_pipeline.py`，2 用例）：R1 跨折复利；R2 不重复结算且到期后仓位归零。

**验证证据**：

```text
.venv/bin/python -m pytest        # 142 passed（+2 本轮）
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**仍未解决 / 已知**：A6 / A10–A13；premium-tail / strategy-rules 两维度未跑；完整 event-sourcing。

**建议下一步**：补完 2 个未跑审计维度 → A6/A10–A13。

### 0.14 第十六轮（2026-07-19）：对抗深审 — 补跑 premium-tail/strategy-rules + 6 新维度（仅审查，未改代码）

> 续跑两轮工作流：`.claude_audit_round15.js`（premium-tail + strategy-rules 两维度，补第十四轮 429 未跑）与 `.claude_audit_round16.js`（6 新维度：perp-executor / wheel-settlement-deep / margin-scenario-deep / backtest-engine-deep / data-config-io / recent-fixes-regression）。两轮 verify 阶段均被账户 429 部分打断；finder 已产出但 verifier 未达 ≥2 票的，由主 Agent **solo trace 全部确认**。本轮按指示**只审查、不改代码**，finding 汇总如下待修复决策。

**发现（排除已修 A1–A13/B1/B2/C1–C5/F1/L1/L2/D1–D5/R1/R2）**：

| 编号 | 严重度 | 位置 | 一句话 | 来源 |
|------|--------|------|--------|------|
| **E4/F1** | 🔴 High | `strategy/wheel.py:648,499` + `strategy/lots.py:113` | perp=0 阶段（volatile CASH/SHORT_PUT）可卖裸 Call（capacity 门控 `if perp_contracts>0` 跳过）；该 Call 因 `_open_short` 的 `and st.lots` 守卫永不进 `lot.matched` → 后续 Put ITM 接管建 lot 后，`call_cover_capacity_btc`（L1 的 with-lots 分支只用 lot.matched）看不见它 → **绕过第十三轮 L1**、capacity 高估、新卖 Call 使合计 > perp 对冲量 → 累积裸 Call（实测 1.0 BTC 裸） | round15 solo + round16 2/3 |
| **F2** | 🔴 High | `models/margin.py:250,265` | `scenario_shock_loss_btc` 无条件扣减 tail/extra_longs 翼 payoff，**缺 span 路径强制的到期守卫**（`expiry_date(tail)>=expiry_date(short)`）→ 保护翼先于短腿到期（已结算、无法覆盖）时仍全额扣减 → 崩盘损失低估 ~40%（实测 0.075 vs 真实 0.125）、绕过 new_risk 门控与 force-reduce | round16 3/3 |
| **D3-回归** | 🔴 High | `execution/strategy_state.py`（entry_mark VWAP） | 第十四轮 D3 把 entry_mark VWAP 改用 `all_fills`，但 `_fill_vwap_by_instrument` **不分成交方向**（buy/sell 都按 abs(qty) 混算）→ 同 symbol 反向成交（先平后重开）混入 VWAP → entry_mark 错、止盈阈值（take_profit_pct）失真；D3 的 all_fills 放大此混算 | round16 finder + solo |
| bundle-cache | 🟠 Med | `data/historical.py:159` + `run_walk_forward.py:63` | `bundle_from_cache` 只从**参数**取 `funding_8h/delivery_prices`（默认 None→空），**不从 cache 读**；而 `cache_from_bundle`/step1 把它们写进 cache → `run_walk_forward` 的 cache 回退路径静默丢 funding/delivery（回测不计 perp funding、delivery 退 spot proxy） | round16 finder + solo |
| E1 | 🟠 Med | `strategy/tail_engine/manager.py`（`_atomic_tail_decisions` / `_apply_margin_controls`；原 `step3_substrat.py:643,916`，行号已迁移） | `_atomic_tail_decisions` 全局拒单（任一 sell_tail 拒 → 全部 buy_tail 拒）错杀未配对的强制 P-wing；`_apply_margin_controls`（含 force_reduce）在 `_execute_strategy_target` 回滚之前已用「含对冲 MM」判定 → 真实无对冲 MM 超 emergency 时强平漏触发 | round15 3/3 |
| E2 | 🟢 Low | `strategy/wheel.py:376` | `_trim_wind_legs` 遇快照缺腿直接 `continue`，与同文件 `_check_daily_take_profit`（回退 leg.quote.mark）不对称 → REST 缺口 + 上涨趋势时漏平裸/亏 Call | round15 2/2 |
| E3 | 🟢 Low | `strategy/premium_pool.py:46` | 回滚只还原 `balance`：`total_earned/total_spent` 经 credit/force_debit 反向冲销双计、`overdraft_btc` 无任何递减路径单向永久累加 | round15 3/3 |
| F3 | 🟢 Low | `deribit/perp.py:38,166` + `run_trade.py:147` | `float(NaN)` 不抛 → 绕过 `get_position` 的 fail-closed 与 `execute_plan`/`_actual_positions` 的 `abs(x)>=1` 后置校验（inf 不可利用，仅 NaN）；已被 `positions_match` 兜底，低危 | round16 2/2 |
| DC1 | 🟢 Low | `models/margin.py:54-65` | `__post_init__` calm 侧保留 B1 同型哨兵（`new_risk_limit_calm==0.10` 当「未设」）→ 直接构造 `MarginConfig(max_mm_pct_calm=0.20, new_risk_limit_calm=0.10)` 时被覆盖为 0.20；config 路径（`margin_config_from_dict` 默认=calm）安全 | round16 finder |
| DC2 | 🟢 Low | `config/default.yaml` | `backtest.allow_delivery_price_proxy=true` 默认值与自身 fail-closed docstring 矛盾，实盘回测静默用 spot 替代 delivery TWAP | round16 finder |

**两条回归（由第十三/十四轮修复引入，优先处理）**：E4/F1 绕过 L1（capacity 门控 + lot.matched 记账两处都假设「Call 必在 lot 之后开出」）；D3-回归（all_fills VWAP 不分方向）。

**审计覆盖**：premium-tail / strategy-rules（补跑）+ perp-executor / wheel-settlement-deep / margin-scenario-deep / data-config-io / recent-fixes-regression（新）。`backtest-engine-deep` finder 因 429 无产出，仍为下轮 backlog（R2 已于 §0.13 修了结算幂等，引擎其余会计深审未做）。

**本轮验证**（仅审查，无代码改动；基线沿用 §0.13 的 142 passed）：

```text
.venv/bin/ruff check .            # All checks passed!（未改代码）
```

**建议下一步**：见 §0.15（本轮 finding 已批量修复）。

### 0.15 第十七轮（2026-07-19）：修复 §0.14 对抗深审 finding

> 接手 Agent 独立复现确认 §0.14 各条后实施；工作区增量编辑，未覆盖用户文件。

**核实结论**（全部成立）：

| 编号 | 复现要点 |
|------|----------|
| E4/F1 | Day0 volatile+SHORT_PUT、perp=0 卖出 weekly Call；Day7 Put ITM 建 lot 后再卖 daily Call → 合计 2.0 > perp 1.0（裸 1.0） |
| F2 | 翼到期早于短 Put 时 shock@-50% 记 0.20，真实无翼应为 0.80 |
| D3-回归 | sell@0.10 + buy@0.02 + sell@0.08 → 混算 VWAP=0.0667（应为 sell 侧 0.09） |
| bundle-cache | `cache_from_bundle` 写入 funding/delivery 后 `bundle_from_cache(cache)` 二者皆空 |
| E1/E2/E3/F3/DC1/DC2 | 代码路径与描述一致 |

**本轮修复**：

| 编号 | 修复 |
|------|------|
| E4/F1 | 卖 Call 在 `perp<=0` 时拒绝；`call_cover_capacity` with-lots 用 `max(lot.matched, aggregate short Call)`；Put takeover 建 lot 后对已有 Call `allocate_call_cover` |
| F2 | `scenario_shock_loss_btc` 仅扣减不早于同向短腿到期的 long wing |
| D3-回归 | `_fill_vwap_by_instrument` 按净仓方向分 buy/sell VWAP |
| bundle-cache | `bundle_from_cache` 缺省从 cache 读 funding/delivery |
| E1 | `_atomic_tail_decisions` 仅拒同 side 的 buy_tail（强制 P-wing 不再被 Call 滚仓牵连） |
| E2 | `_trim_wind_legs` 快照缺腿回退 `leg.quote.mark` |
| E3 | `PremiumPool.reverse_credit/reverse_debit`；rollback 改用二者 |
| F3 | `get_position` 对 NaN size fail-closed |
| DC1 | 移除 `__post_init__` calm 哨兵；测试显式设 `new_risk_limit_calm` |
| DC2 | `default.yaml` proxy 默认 `false`；synthetic smoke 在 step4/walk_forward 入口显式开启 |

**未修（本轮明确留下）**：~~E1 后半——`_apply_margin_controls` 在 execute/rollback 前用含对冲 MM 判定 force-reduce（需重排 propose 日循环）~~（→ 已修：`2369580` 的 `reduce_wings` 接线，见 §0.18）；A6/A10–A13；backtest-engine-deep。

**测试**（`tests/test_call_cover_capacity.py 等（按行为拆分）`，9 用例）：E4/F1、F2、D3 VWAP/reconcile、bundle-cache、E1 side-scope、E2 trim、E3 reverse、DC1。

**验证证据**：

```text
.venv/bin/python -m pytest        # 151 passed（+9 本轮）
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**建议下一步**：E1 force-reduce 时序 → A6/A10–A13 → backtest-engine-deep → 可选 event-sourcing。

### 0.16 第十八轮（2026-07-19）：对抗深审 + solo 补审 — 发现 R18-1 / R18-2（仅审查，未改代码）

> 第十八轮对抗式审计工作流（10 维度 × 双视角对抗验证，pipeline 模式规避 verify 阶段被 429 整段掐断）。账户 5h 速率上限（**2026-07-19 18:58:33 重置**）在 finder 阶段再次打断：**5 维度 finder 成功跑完但均返回 0 条新发现**（backtest-engine-deep / lot-conservation / strategy-rules-consistency / numerics-data-io / engineering-persistence——这些区域经 17 轮后已干净，本身是有价值的负结果，尤以**从未跑过的 backtest-engine-deep 维度 0 新发现**为最）；**5 维度 finder 被 429 中断无产出**（strategy-state-reconcile / math-theory / premium-tail-budget / margin-risk-model / live-execution-safety）；验证阶段因主 Agent 误用 `parallel(items, mapper)`（`parallel` 只接受 thunk 数组，非 (items, mapper) 形式）而未生效；synthesis agent 也 429。**主 Agent 用已加载的全量代码上下文（已精读 engine / strategy_state / margin / option_math / perp / fees / lots / premium / ledger / portfolio / step3_substrat〔P3 重构后为 strategy/tail_engine/〕 / wheel / run_trade / executor / orders / live_state / accounting.premium / risk.limits / intents / actions / step2_factor / iv_sizing）solo 补审被中断的 5 维度**，发现并（对 R18-2）实证 2 条新缺陷。本轮**只审查、不改代码**，工作区增量未动。

**本轮新发现（排除已修 A1–A13/B1/B2/C1–C5/D1–D5/E1–E4/F1–F3/L1/L2/R1/R2/bundle-cache/DC1/DC2）**：

| 编号 | 严重度 | 位置 | 一句话 | 来源 |
|------|--------|------|--------|------|
| **R18-2** | 🟠 Med-High | `accounting/premium.py:60-61` + `strategy/premium_pool.py:62-75` | E3 新增的 `reverse_debit` 在池里是 `balance += amount`（正向），但 `premium_events_from_pool_entries` 只把 `type=="credit"` 当正、其余一律 `-amount` → reverse_debit 被记成 `-amount`；rejected buy_tail 回滚时 ledger 回放余额比真实低 `2×cost`，`sync_pool_from_summary` 不仅告警还**覆写**正确的内存池余额为错误值（实证 0.10 → −0.02）→ premium 池/尾部预算系统性压低 | solo 实证（脚本复现） |
| **R18-1** | 🟡 Med | `strategy/tail_engine/orchestrator.py`（`propose_live_day` wings 回滚，原 `step3_substrat.py:981-983`）+ `strategy/tail_engine/manager.py`（`_rollback_rejected_opens`，原 `:692-741`；行号均已迁移） | `propose_live_day` 在任一 tail 动作被拒时把 `wings` 整盘回滚到 `_manage_tail` 前快照，但 `_rollback_rejected_opens` 只回滚**被拒**动作的 premium；因 `buy_tail` 永不开仓风险（`intents.py:33`）、`sell_tail` 是开仓风险（`:36`），「X 侧滚仓被拒 + Y 侧新买批准」现实可达 → Y 的 wing 被快照抹掉、premium 借记保留、target 仍含它 → live 次日 `positions_match` 误报孤儿 wing 直接 halt | solo trace + 可达性证明 |

---

**🔧 修复交接规格（给修复 Agent）——本轮只审查未改代码，以下是可直接执行的修复清单。**

> 接手 Agent：本轮发现已完整定位到行 + 给出确切修复代码与回归测试。按下面顺序执行，**每步独立、先加 characterization 测试（断言正确行为）再改实现**，每步跑 `.venv/bin/python -m pytest -q` + `.venv/bin/ruff check .` + `git diff --check`。

**执行顺序**：

1. **R18-2**（Med-High，先做，机械低风险）：改 1 个函数 + 新增 `tests/test_premium_pool.py + test_tail_engine_rollback.py`。详见下「R18-2 修复规格」。
2. **R18-1**（Med）：抽 1 个 helper + 改 `propose_live_day` 2 行 + 新增测试。详见下「R18-1 修复规格」。
3. **A7 文档对齐**（零代码，5 分钟）：把 §19.3 表格 A7 行的「`reduce_mm_pct_for`/`emergency_reduce_limit` 定义但从不调用」与 §0.4 backlog 「A6 / A10–A13（低优先）」中的 A7 表述改为**已修**——证据：`strategy/wheel.py` 的 `portfolio_margin_btc`（`limit_kind=="reduce"` 分支调 `mc.reduce_mm_pct_for`；本轮 grep 时位于 :182）、`strategy/tail_engine/manager.py`（`_force_reduce_margin` 用 reduce 档、`_apply_margin_controls` gate 用 new_risk / force-reduce 用 reduce_limit；原 `step3_substrat.py` 的 `196,232,616-633` 行，行号已迁移，以函数名定位）。
4. （可选）速率重置 **2026-07-19 18:58:33** 后：脚本 verify 阶段 `parallel()` bug **本轮已修**，原计划 `Workflow({scriptPath: ".../round18-adversarial-audit-wf_90ea70a0-432.js", resumeFromRunId: "wf_90ea70a0-432"})` 重放缓存补完对抗验证。**脚本未保留、不可重放（历史记录）**——该脚本从未入仓（`docs/audits/` 无此文件），缓存目录也已删除；如需补完 round18 对抗验证，须基于归档脚本（`docs/audits/claude_audit_round16.js` 为最新一份）重写等价脚本。

**纪律澄清**：本项目 characterization 测试一律**断言正确行为**——现状因 bug 失败（红），修复后通过（绿）。原文档多处「现状能过、修完即红」口号语义有歧义，**一律以本句为准**。

**工作区约束**：接手前先 `git status --short` / `git diff --stat` / `git diff --check`；严禁 `git reset`/`git checkout --` 覆盖既有未提交改动（见 §3.2）；保持 `dry_run: true`，不连主网；改重叠文件时在现有 diff 上**增量编辑**。

---

**R18-2（Med-High）— `accounting/premium.py::premium_events_from_pool_entries` 把 `reverse_debit` 记反号（E3 回归）**

根因：E3 修复（§0.15）在 `PremiumPool` 引入 `reverse_debit`（`strategy/premium_pool.py:62-75`，`balance += amount`，正向）与 `reverse_credit`（`balance -= amount`，负向）。但 `premium_events_from_pool_entries`（`accounting/premium.py:54-69`）的符号判定是 `cashflow = amount if entry_type == "credit" else -amount`——只认 `credit` 为正，`debit`/`reverse_credit`/`reverse_debit` 一律 `-amount`。`reverse_credit` 池效应恰好也是 `-amount`（巧合正确），唯独 `reverse_debit` 池效应是 `+amount` 却被记成 `-amount`。

触发路径（常见）：`_execute_strategy_target`（`strategy/tail_engine/manager.py`，原 `step3_substrat.py:744`，行号已迁移）→ 风控 `risk.approve` 在 strict + MM 超限时拒绝 `sell_tail`（opening-risk）→ `_atomic_tail_decisions` 原子拒绝同侧 `buy_tail` → `_rollback_rejected_opens`（同文件）对该 `buy_tail` 调 `pool.reverse_debit(cost)`。随后 `_record_new_premium_events`（`strategy/tail_engine/helpers.py`）把新池条目（含 `debit` + `reverse_debit`）转成 `PREMIUM_CASHFLOW` 事件写账本，`PremiumSummary.from_ledger` 回放得错误余额，`sync_pool_from_summary`（`accounting/premium.py`）**先告警再覆写** `pool.balance/earned/spent`。每条被拒 tail 滚仓都会触发，volatile + strict 高 MM 场景高发。

实证（修前，`.venv/bin/python`）：

```text
pool: credit 0.10 → force_debit 0.06 → reverse_debit 0.06   真实 balance=0.10
账本回放 summary.balance = -0.02   （应 0.10；低 0.12 = 2×0.06）
sync_pool_from_summary 告警「0.10 vs -0.02 不一致」后覆写 pool.balance = -0.02   ❌
```

影响：premium 池被系统性压低（可至负数）→ 次日 `premium.allocate(cost, pct)=balance*pct` 低估尾部预算 → 漏买/少买保护腿；`_journal_record` 的 `premium_pool` 字段（`strategy/tail_engine/orchestrator.py`，原 `step3_substrat.py:857`，行号已迁移）与研究产物 `strategy_ledger.csv` 污染；live commit 的 committed premium 同样错。属「会计正确性 + 尾部对冲」类缺陷。

**R18-2 修复规格**：

- 根因行：`accounting/premium.py:60-61`，`cashflow = amount if entry_type == "credit" else -amount`。
- 改为（显式四类符号；`reverse_debit` 池效应为正、`reverse_credit` 为负）：

```python
entry_type = str(entry.get("type", ""))
# 审计 R18-2：reverse_debit 在池里是 balance += amount（正向）。旧「非 credit 一律
# -amount」会把它记反号 → rejected buy_tail 回滚后账本回放余额低 2×cost，
# sync_pool_from_summary 再把正确余额覆写成错误值。
sign = +1.0 if entry_type in {"credit", "reverse_debit"} else -1.0
cashflow = sign * amount
```

- 新测试 `tests/test_premium_pool.py + test_tail_engine_rollback.py`（断言正确行为，**现状红、修后绿**）：

```python
"""第十八轮（§0.16）回归：R18-2 reverse_debit 记号、R18-1 wings 精细回滚。"""
import unittest
from dataclasses import dataclass
import pandas as pd
from accounting.ledger import Ledger
from accounting.premium import (
    PremiumSummary, premium_events_from_pool_entries, sync_pool_from_summary,
)
from models.symbols import OptionQuote
from strategy.intents import IntentAction, TradeIntent
from strategy.premium import PremiumPool


def _q(symbol, exp, strike, otype):
    return OptionQuote(symbol, "BTC", exp, strike, otype, mark_price=0.02, delta=0.25)


class ReverseDebitSignTest(unittest.TestCase):
    def test_reverse_debit_is_positive_in_replay(self):
        pool = PremiumPool()
        pool.credit(0.10, "sell premium", "2026-07-10")
        pool.force_debit(0.06, "buy tail", "2026-07-10")
        pool.reverse_debit(0.06, "rollback rejected buy_tail", "2026-07-10")
        self.assertAlmostEqual(pool.balance_btc, 0.10)            # 池真实值
        ledger = Ledger(initial_equity_btc=0.0)
        for ev in premium_events_from_pool_entries(list(pool.ledger)):
            ledger.record(ev)
        # 修前 -0.02（reverse_debit 记反号）；修后 0.10
        self.assertAlmostEqual(PremiumSummary.from_ledger(ledger).balance_btc, 0.10)
        sync_pool_from_summary(pool, PremiumSummary.from_ledger(ledger))
        self.assertAlmostEqual(pool.balance_btc, 0.10)            # 修前被覆写为 -0.02


if __name__ == "__main__":
    unittest.main()
```

- 验证：`.venv/bin/python -m pytest tests/test_premium_pool.py + test_tail_engine_rollback.py::ReverseDebitSignTest -q`（修前该用例红、修后绿）；全量应 **152 passed**。

---

**R18-1（Med）— `propose_live_day` tail 拒单的 wings 回滚过粗，抹掉异侧已批准 buy_tail**

根因：`propose_live_day`（`strategy/tail_engine/orchestrator.py`，原 `step3_substrat.py:981-983`，行号已迁移）在 `_tail_action_rejected(execution.decisions)` 为真时执行 `wings = _wings_excluding_settled(wings_snapshot, date)`——把 wings 整盘恢复到 `_manage_tail` 之前的快照（仅排除当日已结算 wing）。但 `_rollback_rejected_opens`（`strategy/tail_engine/manager.py`）只对**被拒**动作（`rejected` 集合）回滚 premium/释放 cover，**已批准**的 `buy_tail` 的 premium 借记不在其中。两者粒度不一致。

可达性证明（`strategy/intents.py:31-44`）：`buy_tail` 的 `is_opening_risk` 恒为 `False`（永不因 MM 被拒），`sell_tail` 为 `True`（strict + MM 超限即拒）。故「X 侧滚仓（sell_tail(X) 拒 + buy_tail(X) 原子拒）+ Y 侧新买 buy_tail（批准）」在同日完全可达——`_tail_action_rejected=True` 触发整盘回滚，Y 侧新买的 wing（不在快照内）被抹掉，但 Y 的 premium 借记（`_buy_required_tail:535` force_debit）保留、`target_positions`（来自 `exec_book`）仍含 Y。

影响：
- **live 路径**：Y 被发送并执行（`run_trade._execute_live_target:519`），但 committed strategy 的 wings 不含 Y；`reconcile_strategy_to_actual` 只遍历策略 wings（`execution/strategy_state.py:352-358`）→ Y 成孤儿；**次日** `_resolve_from_committed_strategy` 用无 Y 的 committed 状态 re-seed exec_book（`:368`），target 不含 Y，而交易所 actual 含 Y → `positions_match` 判定不一致（`run_trade.py:390-397`）→ `raise RuntimeError` **直接 halt**（fail-stop，需人工 `--adopt-state` 或手平 Y）+ committed premium 多记 Y 的借记。
- **研究路径**（`simulate_wheel_with_tail`）：exec_book 跨日保留 Y，次日 target 归零 Y → `_sell_tail` 平掉刚买的 wing（虚假 1 日 wing + 权利金 round-trip），污染回测尾部会计。

属「状态分裂 + 执行安全」类缺陷。live 侧 fail-stop（非静默亏损）是其缓解因素。

**R18-1 修复规格**：

- 根因行：`strategy/tail_engine/orchestrator.py` 的 `propose_live_day`（原 `step3_substrat.py:981-983`，行号已迁移），`wings = _wings_excluding_settled(wings_snapshot, date)` 整盘回滚。
- 推荐：抽一个按-side 精细回滚的 helper，替换整盘回滚（C2 settled 排除仍生效；同时修正原整盘回滚会误恢复「已批准 sell_tail 卖掉的 wing」的同类问题）：

```python
def _rollback_wings_for_rejected_tail(
    wings_post: dict[str, tuple[OptionQuote, float]],
    wings_snapshot: dict[str, tuple[OptionQuote, float]],
    decisions: list,
    date: pd.Timestamp,
) -> dict[str, tuple[OptionQuote, float]]:
    """仅回滚「有被拒 tail 动作的 side」到 manage 前（恢复旧 wing / 撤销新买，
    排除当日已结算）；异侧已批准 buy_tail 的新 wing 保留（审计 R18-1）。"""
    rejected_sides = {
        _tail_side_from_decision(d)
        for d in decisions
        if (not d.approved)
        and d.intent.metadata.get("strategy_action_type") in {"sell_tail", "buy_tail"}
    }
    rejected_sides.discard(None)
    snapshot = _wings_excluding_settled(wings_snapshot, date)
    out = dict(wings_post)
    for side in rejected_sides:
        if side in snapshot:
            out[side] = snapshot[side]   # 被拒 sell_tail：恢复旧 wing（未真卖）
        else:
            out.pop(side, None)          # 被拒 buy_tail：撤销新买（无旧 wing 可恢复）
    return out
```

  `propose_live_day`（`strategy/tail_engine/orchestrator.py`，原 `step3_substrat.py:981-983`，行号已迁移）把：

```python
    if _tail_action_rejected(execution.decisions):
        # 仅回滚未到期 wing；当日已结算（到期）的 wing 不得复活（审计 C2）
        wings = _wings_excluding_settled(wings_snapshot, date)
```

  改为：

```python
    if _tail_action_rejected(execution.decisions):
        wings = _rollback_wings_for_rejected_tail(
            tail_result.wings, wings_snapshot, execution.decisions, date,
        )
```

  （`tail_result`、`wings_snapshot`、`execution`、`date` 均为 `propose_live_day` 内既有局部变量；`_tail_side_from_decision`/`_wings_excluding_settled` 同模块已定义。）

- 新增测试类（加进同一 `tests/test_premium_pool.py + test_tail_engine_rollback.py`，import 已在上方给出；**现状红、修后绿**）：

```python
@dataclass
class _Dec:
    intent: TradeIntent
    approved: bool
    reason: str = ""


class WingsSurgicalRollbackTest(unittest.TestCase):
    def test_approved_buy_tail_on_other_side_survives(self):
        """R18-1：X 侧滚仓被拒 → 仅回滚 X；异侧 Y 已批准 buy_tail 保留。"""
        from strategy.tail_engine.lifecycle import _rollback_wings_for_rejected_tail  # R18-1 修复才存在；局部 import 让本用例与 R18-2 用例各自独立可跑
        old_p = _q("BTC-260918-80000-P", "20260918", 80000, "P")
        new_c = _q("BTC-260918-120000-C", "20260918", 120000, "C")
        decisions = [
            _Dec(TradeIntent("d", "BTC-260724-80000-P", IntentAction.SELL_OPTION, -1, 0,
                             metadata={"strategy_action_type": "sell_tail", "side": "P"}), False),
            _Dec(TradeIntent("d", "BTC-260918-70000-P", IntentAction.BUY_OPTION, 1, 1,
                             metadata={"strategy_action_type": "buy_tail", "side": "P"}), False),
            _Dec(TradeIntent("d", "BTC-260918-120000-C", IntentAction.BUY_OPTION, 1, 1,
                             metadata={"strategy_action_type": "buy_tail", "side": "C"}), True),
        ]
        out = _rollback_wings_for_rejected_tail(
            wings_post={"C": (new_c, 1.0)},        # manage 中 sell_tail 已删 P
            wings_snapshot={"P": (old_p, 1.0)},    # manage 前持有旧 P
            decisions=decisions,
            date=pd.Timestamp("2026-07-10"),
        )
        self.assertIn("C", out)                     # R18-1 核心：异侧已批准 buy_tail 保留
        self.assertIs(out["C"][0], new_c)
        self.assertIn("P", out)                     # 被拒 sell_tail 侧恢复旧 wing
        self.assertIs(out["P"][0], old_p)
```

  旧整盘回滚在此场景返回 `{"P": old_p}`（C 被抹掉）→ `assertIn("C")` 红；修后绿。

- 验证：`.venv/bin/python -m pytest tests/test_premium_pool.py + test_tail_engine_rollback.py -q`（两个用例修前红、修后绿）；全量应 **153 passed**。
- 可选加固：在 `tests/test_live_state_reconciliation.py` 补一个端到端 `propose_live_day` mixed-tail-day 用例（构造 strict + 高 MM 使一侧 sell_tail 拒、另一侧 buy_tail 批准），断言返回 `wings` 与 `target_positions` 一致、次日不触发 `positions_match` 误报。helper 级单测已足够锁定回归，端到端用例视精力而定。

---

**负结果（5 维度 finder 成功跑完，0 新发现，价值在「已干净」结论）**：

- **backtest-engine-deep**（此前从未跑过，本轮最高优先）：事件序 settlement→option_mtm→perp_mtm→funding→rebalance 无双计/漏计；`_record_option_mtm` 只记 `pnl_btc` 不动 cash、`NAV=cash+option_value(mark)` 经新开仓/持仓/结算三情形逐日 trace 自洽（MTM 经 option_value 单次反映，不重复）；settled_ids 幂等 + `_option_past_settlement` 禁 reopen（R2 修复有效）；`_resolve_delivery_price` 顺序与 is_proxy 标注、`_link_oos_equity` 跨折复利（R1）、metrics 双计价 NAV 退化路径均核过。**该维度可视为已覆盖**。
- **lot-conservation**：`call_cover_capacity_btc` 的 `matched=max(lot_matched, short_call_btc)`、allocate(FIFO)/release(LIFO)/reduce_lots 守恒、E4/F1 孤儿 Call 路径均复核无新缺陷。
- **strategy-rules-consistency**：exit policy regime 解耦（P1-4 已修）、_trim_wind_legs/_check_daily_take_profit 缺腿回退对称（E2 已修）、`_atomic_tail_decisions` side-scope（E1 已修）核过；无 cooldown/同日 close-reopen 守卫（grep 确认）——属已知设计选择（P1-4 backlog），非新缺陷。
- **numerics-data-io**：bundle-cache 往返、config 严格校验、浮点 eps、A13 pickle（研究原型边界）核过，无新缺陷。
- **engineering-persistence**：`LiveExecutionState.save` 原子写（tmp+replace，`live_state.py:45-47`）、`load` 字段过滤迁移、`execution/lock.py` flock、executor/deribit content-addressed label 作事实 rebalance id 均接线。

**已知项状态修正（非新发现，仅供文档对齐）**：

- **A7 实际已修复**：`portfolio_margin_btc(limit_kind="reduce")` 确调用 `mc.reduce_mm_pct_for(regime)`（`strategy/wheel.py` 的 `portfolio_margin_btc`；本轮 grep 时位于 :182），`_force_reduce_margin` 用 reduce 档、`_apply_margin_controls` force-reduce 用 `reduce_limit`、gate 用 `new_risk_limit`（`strategy/tail_engine/manager.py`；原 `step3_substrat.py` 的 `196,232,616-633` 行，行号已迁移，以函数名定位）。§19.3「A7 仍开（reduce_mm_pct_for 零调用）」与 §0.4 backlog 已**过时**，应改为已修。
- ~~**E1 force-reduce 时序半边仍开**（确认）~~ → **已修**（`2369580` 接线 `reduce_wings`，见 §0.18）：~~`_apply_margin_controls` 用「含对冲 MM」（primary/extra_longs wing 都计入）判定 force-reduce，真实「无对冲 MM」超 emergency 时仍可能漏触发~~（`strategy/tail_engine/manager.py` 的 `_apply_margin_controls`；原 `step3_substrat.py:616-626`，行号已迁移）。
- **A6 分数张期权仍开**（**executor 半边已由 `47919ba` 修复**：`_order_plan` 按逐合约 `amount_step`/`quantity_increment` 向下量化，见 §0.18.2；剩 sizing 层 `min_contracts` 与整张约束统一）：`deribit/executor.py:197` `amount=abs(order_delta)` 未取整（**P0 后该行已量化**），IV 档位（0.25/0.5×）产生的分数张目标在实盘会被 Deribit 拒/错配；dry_run 不暴露。
- **F3 / D4 / D5 / R1 / R2 / C-系列**：抽样复核均按 §0.11–§0.15 描述落地，无回归。

**审计覆盖 / 未覆盖**：

- 已覆盖（finder 成功或 solo 补审）：backtest-engine-deep、lot-conservation、strategy-rules-consistency、numerics-data-io、engineering-persistence、strategy-state-reconcile（solo，出 R18-1）、math-theory（solo，结论「数学正确，无新缺陷」——inverse BS 定价 `price_btc=(S·N(d1)−K·N(d2))/S` 正确、delta 一致用于 stress、`years_to_expiry` 整数 DTE 为已知轻微近似）、premium-tail-budget（solo，出 R18-2）、margin-risk-model（solo，E1 半边 + A7 已修）、live-execution-safety（solo，E1 半边/A6 仍开，D4/D5/F3 已修）。
- 未覆盖（finder 429 + 主 Agent 未深挖的子项）：上述各维度的 verify 阶段未跑（`parallel` 用法 bug + 429）；速率重置后原计划用 `Workflow({scriptPath: ".../round18-adversarial-audit-wf_90ea70a0-432.js", resumeFromRunId: "wf_90ea70a0-432"})` 重放缓存补完，**并须先修脚本的 verify 阶段**（见下）——**脚本未保留、不可重放（历史记录）**，该路径仅存在于当时会话，仓库与 `docs/audits/` 均无此文件。

**工作流脚本已知 bug（下次重跑前必须修）**：verify 阶段内层误用 `parallel([lens...], (l) => agent(...))`；`parallel` 只接受 thunk 数组，应改为 `parallel(lenses.map((l) => () => agent(l.prompt, {...})))`。finder 阶段（pipeline stage1）不受影响、缓存有效。

**本轮验证**（仅审查，无代码改动；基线沿用 §0.15 的 151 passed）：

```text
.venv/bin/ruff check .            # All checks passed!（未改代码）
# R18-2 实证脚本输出（见上）：真实 0.10 → 回放 -0.02 → 覆写 -0.02
# R18-1：代码 trace + intents.py 可达性证明（buy_tail 永不开仓风险 / sell_tail 开仓风险）
```

**建议下一步（优先级）**：

1. ~~**R18-2**~~ → **已在 §0.17 修复**。
2. ~~**R18-1**~~ → **已在 §0.17 修复**。
3. ~~**A7 文档对齐**~~ → **已在 §0.17 完成**。
4. 速率重置后：重跑补对抗验证 → ~~E1 force-reduce 时序半边~~（已修，§0.18）→ A6 → 可选 event-sourcing。

### 0.17 第十九轮（2026-07-19）：修复 §0.16 R18-1 / R18-2 + A7 文档对齐

> 接手 Agent 独立核实 §0.16 两条 finding 成立后实施；工作区仅有本文件未提交增量（§0.16 审查稿），本轮在其上追加修复记录与代码改动。

**核实结论**：

| 编号 | 成立？ | 证据 |
|------|--------|------|
| R18-2 | ✅ | `premium_events_from_pool_entries` 仅认 `credit` 为正；实证 credit0.10→debit0.06→reverse_debit0.06 后池=0.10、账本回放=-0.02、`sync_pool_from_summary` 覆写为 -0.02 |
| R18-1 | ✅ | `propose_live_day` 任一 tail 拒 → 整盘 `_wings_excluding_settled(snapshot)`；`buy_tail` 永不开仓风险、`sell_tail` 开仓风险 →「X 侧滚仓拒 + Y 侧 buy_tail 批」可达；异侧 wing 被抹、premium/target 保留 |
| A7 | ✅ 早已接线 | `portfolio_margin_btc(limit_kind="reduce")`→`reduce_mm_pct_for`；`_force_reduce_margin` / `_apply_margin_controls` 用 reduce 档。§19.3「零调用」过时 |

**本轮修复**：

| 编号 | 修复 |
|------|------|
| R18-2 | `premium_events_from_pool_entries`：`credit`/`reverse_debit` → +amount，其余 → -amount |
| R18-1 | 新增 `_rollback_wings_for_rejected_tail`（按被拒 side 精细回滚）；`propose_live_day` 改用之 |
| A7 | 文档对齐：§19.3 / §0.6 表标为已修；无代码改动 |

**测试**（`tests/test_premium_pool.py + test_tail_engine_rollback.py`，2 用例）：R18-2 回放余额与 sync 后池一致；R18-1 异侧已批准 buy_tail 保留、被拒侧恢复旧 wing。

**验证证据**：

```text
.venv/bin/python -m pytest        # 153 passed（+2 本轮）
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**仍未解决 / 已知**：A6 / A10–A13；完整 event-sourcing。~~E1 force-reduce 时序半边~~ → **已修**（`2369580` 接线 `reduce_wings`，见 §0.18）。

**建议下一步**：~~E1 force-reduce 时序~~ → A6 → A10–A13 → 可选 event-sourcing。

### 0.18 第二十轮（2026-08-23，补记）：理论修复 + P0–P3 四轮落地

> 补记性质：本节为**文档同步**（遵守 §8 行维护约定），把第十九轮之后已合入 master 的 5 个 commit 记入进度账。其中 47919ba/0d7e408/978ce3e/dba042b 四轮在提交时漏更新本文件（即本节要修的漂移）；2369580 的 E1 接线修复此前同样未被任何「第 N 轮」小节记录。本轮**未改任何业务代码**（工作区未提交改动保持原样，见 §3）。

#### 0.18.1 理论修复（`2369580`，2026-07-21）：保证金方向 / ITM Call cover / wing 张数 + E1 force-reduce 时序半边

| 修复 | 内容 |
|------|------|
| 保证金压力乘数方向 | `models/margin.py`：span 压力乘数分母改为 \|δ\|（put/call 对称）；旧 put 分支用 `1−\|δ\|` 方向算反，远 OTM short put 的 MM 被低估 4–40 倍 |
| ITM Call 平仓保留 cover | `strategy/wheel.py`：ITM 周 Call 结算平 perp 时为其余未到期 short Call 保留 cover，避免 rally 后 perp 全平导致残余 Call 变裸卖 |
| wing 按 perp 敞口匹配 | `step3_substrat.py`（P3 后为 `strategy/tail_engine/`）：仅持 perp 多头时 P wing 张数按实际 perp BTC 敞口匹配，不再回退固定 `contracts_per_leg`（欠套保） |
| **E1 force-reduce 时序半边（已修）** | `_apply_margin_controls` 新增 `reduce_wings` 参数（`strategy/tail_engine/manager.py:95-122`）：**force-reduce 判定改用 manage 前已持翼**（propose 在 `_manage_tail` 之前 snapshot），**新开仓门控仍用含计划翼的 projected wings**；`strategy/tail_engine/orchestrator.py:192` 以 `reduce_wings=wings_snapshot` 接线（注释引审计 E1）。裸仓真实无翼时不再因「计划买翼」压低 MM 而漏触发。§0.14 表 E1 行的「后半仍未修」自此失效 |

回归测试：`tests/test_theory_fixes.py`（7 例）。

#### 0.18.2 P0+P1（`47919ba`）：深崩保证金下限 / 张数步长 / 真实费用 / 状态持久化 / walk-forward 去重 / 执行加固

**P0（资金/正确性）**：
- `models/margin.py`：`DEFAULT_SPOT_SHOCKS` 扩到 −0.75/−0.90；`delivery_risk_floor_btc` 封住 inverse short-put 的 1/S 发散（uncovered 腿按 `qty·K/S_min` 无 equity 上限计价、covered 腿按 `width/S_min`）；`estimate_portfolio_mm = max(span, shock, floor)`；`size_short_leg` unit_shock 改用目标张数平均斜率 + 凸性二分收缩（修对抗审查发现的 cover-耗尽 kink 回归：0.1 张 wing + 1.0 目标 short 以 0.2 入场而真实 MM 超新风险上限 10 倍）。
- `deribit/executor.py`：订单数量按 `amount_step`/`quantity_increment`（Deribit 0.1 张步长）量化，保证金定仓的分数张不再被拒；`confirmed_orders` 携带 `get_user_trades_by_order` 的真实费用（order 对象无 fee 字段），`FeeSchedule` 估算兜底。**注：§19.3 A6（分数张期权）的 executor 量化半边由此落地；sizing 层 `min_contracts` 与整张约束统一（A6 后半）仍开。**
- `execution/live_state.py`：`save()` fsync 文件与目录、replace 前轮转 `.bak`；`load()` 捕获 `(OSError, ValueError)` 回退 `.bak`，双败返回 None（fail-closed）——`--adopt-state` 不再被损坏 JSON 锁死。
- `backtest/walk_forward.py`：`_link_oos_equity` 在复利循环内对日期去重（`step_days < test_days` 不再对同一交易日重复复利）；链接后重算 `equity_usd`/`cumulative_return_usd`；`backtest/metrics.py` `_cagr` 对 `DatetimeIndex` 改用日历跨度。

**P1（风险/对齐/基建）**：reduce_only（close）腿 `ApiError` 继续循环而非 break（open 腿仍 break）；`deribit/perp.py` 两步 reversal 开腿失败同轮回补目标（先重读真实仓位，无静默 0.0 兜底）；`rest.py` 时钟校验 fail-closed、auth 错误按 JSON-RPC code（10000/11042/13004/13006/13009/13021）分类（10009/10028/10029 不再误判 AuthError）；`run_trade.py --execute` 主网真金横幅 + 钉死 `dry_run=False`、`_projected_margin_allowed` 放行净减险 rebalance、`show_account` 交叉验证 MM；`portfolio_margin.py` 优先 `maintenance_margin`；`MarginConfig.dynamic_equity_btc` 动态 NAV；结算 `delivery_price` 全链路（propose/simulate/run_step3/walk_forward）；`TailConfig.roll_max_spread_pct/rollover_expensive_mult`；`pyproject.toml` 打包修复。

回归测试：`test_theory_fixes`（P0-1 kink）、`test_wheel_strategy`、`test_live_execution_fees`、`test_live_state_durability`、`test_walk_forward_overlap`、`test_p1_execution_path`、`test_p1_alignment`、`test_p1_settlement_alignment`（`test_live_execution_amount_step` 已整删、镜像用例由 decomposed 层承接；`test_p1_second_pass` 已于第二十三轮删除——与 `test_p1_execution_path` 严格重复，见 §0.20）。

#### 0.18.3 P2（`0d7e408`）：ruff 规则 / 日志持久化 / 数据健壮性 / 清理

- **Infra**：`pyproject.toml` ruff select E,F,I,UP,B,SIM,RUF（忽略 RUF001/2/3 中文注释歧义噪声）；`run_trade.py` 落盘 `output/live/trade.log`；`common.py` 支持 `DERIBIT_API_KEY/SECRET` 环境变量、`account.yaml` chmod 0600。
- **数据/回测**：无前快照的决策日跳过（首个未来快照不再引入 look-ahead）；`is_daily_option_expiry_by_creation` 用「创建-到期间隔 ≤2 天」先于周五启发式（周五到期的 daily 不再被误收交割费，`creation_date` 自 instrument metadata 透传）；step1 cache 原子写（tmp+fsync+replace）。
- **清理**：`docs/audits/` 归档 4 个 `.claude_audit_*.js`；测试文件按主题重命名（`test_audit_r13_*` 等）；`PROJECT_GUIDE.md` 三处对齐代码。
- **遗留**：`.github/workflows/ci.yml` 已写就但**未提交**（gh OAuth token 缺 `workflow` scope），需 `gh auth refresh -s workflow` 后手动提交。

#### 0.18.4 P3（`978ce3e`）+ P3 follow-up（`dba042b`）：架构拆分与分层反转修复

- **P3（978ce3e）**：`step3_substrat.py`（1260 行）拆为 `strategy/tail_engine/`（`helpers.py` 纯函数/`state.py` 不可变快照/`lifecycle.py` 尾翼结算-滚仓-买卖-回滚/`manager.py` 保证金门控-原子尾翼决策-执行目标记账/`orchestrator.py` 单日编排/`cli.py` step3 CLI）；`strategy/wheel.py`（877 行）拆出 `wheel_lifecycle.py`（245 行，`_settle_expired_legs`/`_check_daily_take_profit`）；`executor.execute_rebalance` 拆出 `_execute_orders`（Phase B 屏障/部分成交/异常恢复可独立测试）；**分层反转修复**——`backtest/` 不再 import 顶层脚本（纯因子函数迁 `backtest/research/factors.py`、`build_mark_matrix`/`run_wheel_backtest` 迁 `backtest/research/backtest.py`）；`step3_substrat.py` 删除，全部调用方改 import `strategy/tail_engine/`。
- **P3 follow-up（dba042b）**：`data/cache.py` 抽出 `load_cache/save_cache`（顶层脚本不再被包 import）；`strategy/wheel_ops.py` 抽出 `_remove_leg`/`_quote_from_snap`/`_short_profit_pct`（消除 lazy import 与重复副本）；**`_sell_tail` 自 `state.py` 迁至 `lifecycle.py:21`**（state.py 只余不可变快照）；`__init__.py` 重导出公共 API；`PROJECT_GUIDE.md` 目录图/分层表更新、25 处 `step3_substrat.py` 陈旧引用替换；死代码清除（重复 `atm_iv_from_snapshot`、`run_wheel_backtest` 隐式 `load_config()` 磁盘读）。

#### 0.18.5 验证证据（各轮提交时 + 本轮补记复核）

```text
# 各轮提交时（commit message 记录）：
#   47919ba / 0d7e408 / 978ce3e / dba042b：.venv/bin/python -m pytest → 205 passed；ruff clean
#   2369580：新增 tests/test_theory_fixes.py 7 例（较 §0.17 基线 153 passed 增 7）
# 本轮补记（仅改本文件，2026-08-24 复核，含工作区未提交增量）：
.venv/bin/python -m pytest        # 227 passed, 8 subtests passed
.venv/bin/ruff check .            # All checks passed!
git diff --check                  # 无输出，退出码 0
```

**仍未解决 / 已知**：A6 后半（sizing 层 `min_contracts` 与整张约束统一；executor 量化半边已由 47919ba 落地）；A10–A13（低）；完整 live event-sourcing；~~`.github/workflows/ci.yml` 待手动提交（P2 遗留）~~ 已由 `3c90920` 提交。

**建议下一步**：A6 后半 → A10–A13 → 可选 live event-sourcing。

### 0.19 第二十一轮（2026-08-27）：全项目冗余审计 + 修复

> 本轮覆盖此前四轮漏记的架构重构（`85557f1`/`e7a7938`/`36399fc`/`3c90920`），并执行一次 7 维度冗余审计（死代码/重复逻辑/依赖漂移/文档/测试/配置，每维度独立 finder + adversarial verifier；58 条发现，50 confirmed / 7 partial / 0 refuted）。

#### 0.19.1 漏记的四轮（摘要）

- `85557f1`：实盘执行拆为 `run_trade/` 包（cli/executor/live_state/margin_gate），`run_trade.py` 变 21 行薄壳；`36399fc`：force-hedge 透支封顶 `max_negative_premium_btc`（`premium.force_debit_capped`）；`e7a7938`：coverage 基线 + `_build_order`/`_sell_regular_candidates` 拆分 + property 测试；`3c90920`：CI workflow（pytest + ruff）。

#### 0.19.2 冗余审计修复（本轮主体，按批次）

- **死代码删除**：`open_synthetic_btc`/`_merge_tail`/`TailDayResult.tail|.contracts`/`_pool_by_dte(max_dte)`/`should_buy_tail(date_str)`/`wheel_backtest()` 薄包装/engine write-only 属性×2/`PortfolioExposure.perp_contracts`。
- **creation_date 断链修复**：`option_chain.py` OptionQuote 构造补 `creation_date=meta.creation_date`（P2 daily 判定接线此前从未生效）；synthetic 链同步补。
- **依赖**：删幽灵依赖 pyarrow（P2-26 parquet 迁移从未落地）与零消费者 radon；CI 改 `uv sync --locked --extra dev` 消费 uv.lock；加 `[project.scripts] cot`；`rm -rf build/`（陈旧构件会泄漏已删模块进 wheel）；`.gitignore` 补 `.coverage/.hypothesis//htmlcov/`。
- **配置**：`covered_put_spread_factor`+`strangle_extra_put_factor` 死链整条删除（yaml/schema/字段/工厂）；schema 补 `tail.max_negative_premium_btc`（此前写入即 ConfigError）；`data.deribit_currency` 删除（币种唯一事实源 `deribit.currency`）；`backtest.decision_hour_utc` 退出 default.yaml（engine 回退 wheel 段 + schema 跨段一致性校验）；`universe` 校验收紧为单元素；3 个隐藏 MM 参数（`price_shock`/`vol_shock_up`/`perp_mm_rate`）显式入 default.yaml。
- **测试**：恒真测试修复（`_fail_next_sell` 钩子改拦 `private/buy`——平空单走 buy，原钩子永不触发）；`FillsTruncationTest` 删除（live_execution 版为严格超集）；鉴权码表合并取并集（10029 并入 execution_path）。
- **重复逻辑收口**：期权净现金流唯一化 `execution/fills.py`（原 live_state 与 strategy_state 两份公式过滤条件已分叉）；`_prepare_fill_state` 收口状态推进（executor 不再复制 `_persist_live_state` 前半段、消除二次 load+重算）；实盘快照兜底 fail-closed（无已发生快照时 raise，不再静默 `snapshots[0]`——对齐回测 P2-24 防前视语义）。
- **文档**：README×2/PROJECT_GUIDE 保证金上限改 `new_risk_limit_*`（volatile 5% 而非 30%）、MM 三分量补 `delivery_risk_floor`、force-hedge 透支语义更新、`fetch_index_price` 失效引用替换。

#### 0.19.3 验证证据（2026-08-27）

```text
.venv/bin/python -m pytest        # 341 passed（344 基线 − 删除的 3 例重复/恒真 + 新增钩子语义不变）
.venv/bin/ruff check .            # All checks passed!
uv lock && uv sync --extra dev    # 移除 pyarrow/radon/mando/colorama
uv build --wheel                  # 含 cot 入口；无 step3/旧 run_trade.py 泄漏
```

#### 0.19.4 第二十二轮（2026-08-28）：剩余确认项收口（6 worker 并行，commit 1781f95）

第一轮修复后剩余的中低优先项由 6 个文件域隔离 worker 并行完成（5 源/文档 + 1 测试收尾；测试数量 341→337，净 −4：删 amount_step 三层镜像 5 例中的 4 例+特有回退并入新锚、删 PMSemanticsTest 子集 1 例、新增 plan_rebalance 端到端锚 2 例）：

- **deribit 执行层**：新建 `deribit/pricing.py`（select_tick/round_to_tick/build_limit_price）+ `deribit/orders_common.py`（make_order_label 锁死 16hex+64 截断契约 + slices 共享切分树）；executor/perp 双份取整与 label 收口，perp 限价模式 instrument 信息改实例缓存（每腿一次 API 调用降为一次）。label 逐字节、限价逐值、D2 跨档重选档全部 pin 验证通过。
- **IO 耐久性**：新建 `io_durability.py`（atomic_replace + load_with_bak），execution/live_state 与 data/cache 协议骨架唯一化；`LiveExecutionState.version` 真正用于 v1→v2 键迁移；walk_forward 的 USD 三列内联公式收口到 `metrics.attach_usd_nav_from_columns`。
- **strategy/models**：`_expiry_dte`→`dte_at`、fees`_as_date`→`coerce_date`（coerce_date 补齐 ISO 字符串分支）；报价刷新孪生体收口到 `wheel_ops._refresh_option_quote`；`tail_engine/__init__` 改 lazy `__getattr__`（import 包不再拉起 backtest.research.factors 重链）。
- **配置**：`execution.dry_run` 退出 default.yaml；margin 三 legacy 别名读时弃用告警（模块级去重）；`signal.csv` 死链删；`factor_detail.csv` 改 `factor.write_detail_csv` 开关（默认关）。
- **测试基建**：新建 `tests/conftest.py`（`make_rebalancer` 工厂 + `FakeDeribitRest` 六槽位共享桩 + `put_quote`/`on_grid`/`ZERO_COST_CFG`），收敛 20 处裸构造与高频 FakeRest；`test_live_execution_amount_step.py` 整删（镜像用例由 decomposed 层承接）；`TickTierCrossGridTest` 缩为最小接线版（红线：保留 get_instrument→_instrument_rules→plan_rebalance 的端到端 tick_size_steps 接线断言）。
- **文档**：README×2 的 Tail 选择表与 P0-P3 模块表收敛为一句概述+指向 PROJECT_GUIDE §10.2/§12 的链接（GUIDE 为唯一事实源，§10.2 补缺失的「双边 short → Put+Call 双翼」行）；HANDOFF 失效 scriptPath/行号锚点修复（脚本归档路径、round18 标注不可重放、裸行号改函数名+模块）。

```text
.venv/bin/python -m pytest        # 337 passed
.venv/bin/ruff check .            # All checks passed!
run_all.py / run_walk_forward.py  # 冒烟 exit=0
```

**仍未解决 / 已知**：A6 后半（sizing 层 `min_contracts` 与整张约束统一）；A10–A13（低）；完整 live event-sourcing。

### 0.20 第二十三轮（2026-08-30）：重构审计 6 维度 + 第一批修复

> 完整报告（40 项发现全文 + 逐条对抗验证证据 + 修复建议）：`docs/audits/round23-refactor-audit-report.md`。方法：6 维度 finder（架构/重复/巨文件/碎片化/测试文档/配置打包）→ 每维度 1 个对抗验证 agent；40 条发现 38 confirmed / 2 refuted（验证还修正了 5 处虚高严重度与多处事实错误）。workflow runId `wf_bb9c006b-eeb`。

#### 0.20.1 本轮已修复（第一批：小改动，5 项）

- **wheel 打包（报告 #3/#4，高）**：`io_durability` 补入 `pyproject.toml` py-modules——此前 wheel 缺该模块，pip install 后 `cot` 入口在 `execution/live_state.py:12` 直接 ModuleNotFoundError（验证 agent 干净 venv 端到端复现）；CI 加「build wheel + 干净 venv 安装 + `cot --help`/import 冒烟」步骤（`uv sync` 是 editable 安装，永远看不见此断裂）。
- **文档断链（#18，中）**：本文件 6 处 `test_audit_roundN.py` 引用改为第 21 轮后的实际文件名（`:399` 的可运行 pytest 命令此前 file-not-found）；`:604` 回归清单删除两个已不存在的文件；3 个 ADR 同步；新增 `scripts/check_docs_test_refs.py` + CI 步骤守卫（docs/ 引用的 tests/test_*.py 必须存在；docs/audits/ 历史报告豁免）。
- **PROJECT_GUIDE（#20/#39，中低）**：§15.5 修复 `cb960f3` 弄破的 yaml 围栏并补全 9 个执行键（含 `rebalance_threshold`）；§15.6 与 default.yaml 对齐——`allow_delivery_price_proxy` 从错误的 `true` 改回 `false`（审计 DC2 fail-closed 默认，照抄原文会翻转安全默认），legacy 键移入专门注释；头部 `/home/linus/...` 过期路径删除；§4 模块图补 pricing/orders_common/io_durability。
- **coverage 基线（#19，中）**：基线表重建为 2026-08-30 实测值（修正 margin 95→93 等 6 处漂移；补 r22 新模块）；CI pytest 加 `--cov-fail-under=86`（实测 87.22%），ratchet 从纯文档声明变为强制门；新增 `tests/test_cli_smoke.py`（`run_trade/cli.py` 0%→33%——145 条语句的 argparse 分发此前完全未测，原文档误称"入口块"）。
- **重复测试（#17 部分）**：`test_p1_second_pass.py` 整删——唯一用例与 `test_p1_execution_path.py::ReduceLegsContinueOnApiErrorTest` 严格重复（同场景同断言）。

```text
.venv/bin/python -m pytest -q --cov=. --cov-fail-under=86   # 338 passed（336+2 CLI 冒烟）, 87.22%
.venv/bin/ruff check .                                       # All checks passed!
uv build --wheel && 干净 venv cot --help                      # 修后通过（修前 ModuleNotFoundError）
.venv/bin/python scripts/check_docs_test_refs.py             # docs/ 中的测试文件引用全部有效
```

#### 0.20.2 第二批修复（2026-08-30 同日，不变量收口，7 项）

- **#8 结算谓词统一 `is_settled`**（`1796bfd`）：三处 scanner 各写各的（wheel/backtest 用 timestamp 规则、tail 用 date-only `dte!=0`），`decision_hour_utc ∈ [0,8)` 时同一天会「结算删除到期 wing、保留同到期 ITM short」。收口到 `models/option_math.is_settled`（接受时间戳或到期字符串，统一 08:00 UTC 交割语义）；tail 侧判定补 decision_hour；新测试锁边界/等价/早决策不分叉。
- **#6/#10 快照 resolver 收口**（`c901e84`）：`run_trade/_snapshot_for_decision` 与 `simulate_wheel_with_tail` 逐行重复的 as-of 防前视算法合并为 `resolve_decision_snapshot(..., on_missing='raise'|'skip')`；`DEFAULT_DECISION_HOUR_UTC` 常量放 models/option_math（backtest 引 strategy 会造新耦合），四处硬编码 9 收口；跨包私有 `_restamp_snapshot` 导入消除。
- **#7 预计算 plan 直通**（`5173558`）：`execute_rebalance` 加可选 plan 参数——此前 --execute 规划两次（双倍行情 fan-out，审阅 plan≠执行 plan）；`run_strategy` 把日志展示的 plan 传入执行。
- **#11 premium pool 净额口径**（`6674197`，政策项=研究改净）：`WheelConfig.fees` 接线 `FeeSchedule`，开仓 credit/买回 debit 按估算费净额，与实盘 `option_fill_cashflow` 同公式（parity 测试逐位断言）；ledger 事件仍记毛额、引擎单列费用——不双计。**注意：完整配置路径的回测数字会略降（此前被高估）**；`fees=None` 保持毛额（旧测试兼容）。
- **#9 MM divergence 门接进执行路径**（`ece0490`，政策项=接线）：`_projected_margin_allowed` 加 strategy/spot 参数，有上下文时路由 `portfolio_mm_btc`——本地模型 vs 交易所 API 分歧超 `pm_divergence_tolerance` 时 fail-closed 取保守上界（此前该防线只在 --account 展示路径生效）。
- **#21 依赖收口**（`944f212`）：删已漂移的 `[project.optional-dependencies].dev`（缺 coverage/pytest-cov，`pip install .[dev]` 跑不了 coverage）；dev 唯一事实源 `[dependency-groups].dev`，CI 改 `uv sync --locked`。
- **#22 DEFAULTS 层 + parity**（`bd53a36`）：`config/schema.DEFAULTS` 与 SCHEMA 同文件；四断言 parity 测试（keys 三处一致、值逐值一致）。**首跑即抓到真实漏配**：`tail.call_delta` SCHEMA 注册、consumer 有默认、yaml 漏配——补齐。`engine.option_slippage_pct` 回退 0.0→0.02（读 DEFAULTS；测试均显式传键，行为保持）。

```text
.venv/bin/python -m pytest -q --cov=. --cov-fail-under=86   # 359 passed（355+4 parity）, 87%+
.venv/bin/ruff check .                                       # All checks passed!
uv lock && uv sync --locked                                  # 通过（--extra dev 已删除）
```

#### 0.20.3 第三批修复（2026-08-30/31，结构性，7 项）

- **#1 paper.py 迁出 execution/**（`8c3569f`）：断开 strategy⇄execution 包级环。execution/__init__ 曾 re-export PaperBroker，import 任何 execution.* 都拉起 risk→strategy 全图。迁至 strategy/tail_engine/paper.py（唯一生产消费者旁）；实测 `import deribit.executor`（真金路径）从含整个 strategy 域降为 **0 个 strategy/risk/paper 模块**。
- **#5 因子层迁 data/factors.py**（`731ed41`）：断开 strategy⇄backtest 环（tail_engine/cli 依赖 backtest.research.factors、walk_forward 反向依赖 strategy.tail_engine）。`import strategy.tail_engine` 现在 0 个 backtest 模块进图；tail_engine/__init__ 的 lazy `__getattr__` 缓解注释更新。
- **#33 common.py 拆进 config/**（`44a0587`）：paths.py（13 路径常量）+ loader.py（load_config）+ logging_setup.py；15 导入方更新，common.py 删除；顺带清掉泄漏已删模块的 build/lib/ 陈旧构件（.gitignore 补 build/）。
- **#14 strategy 微模块合并**（`543da41`）：trend/vol_attribute/carcass/drawdown_puts/iv_sizing → signals.py；rollover → tail.py（roll 配置本就在 TailConfig）。15 模块收敛为 9；删与共享版撞名的本地 quote_spread_pct。**顺带发现历史测试造假**：test_strategy_modules::IVSizingTest 自 0197481 创建起断言即与实现矛盾、从未通过过（worktree 隔离复跑证实）——此前会话的「全绿」报告失实，已修断言并在文件内注明。
- **#16 同名模块改名**（`33f2fb4`）：strategy/premium.py → premium_pool.py（写模型）；run_trade/live_state.py → session.py（应用服务层）；accounting/premium.py docstring 注明读/写模型分工。executor/perp 两对保留（churn 不成比）。
- **#2 OptionsRebalancer 拆分**（前置 `59cc51b` + 主体 `8744742`）：前置——__init__ 加 rest 注入参数，conftest 走真实构造，删 5 处 getattr 防御默认；主体——deribit/planner.py（404 行 RebalancePlanner 规划域：量化/排序/对冲门）+ executor.py 846→438 行（执行域），OrderPlan/RebalanceResult 下沉 orders_common.py 消循环导入，方法名全保留（测试零改动）。
- **#17 测试文件按行为重组**（`be8f560`）：9 个轮次命名文件（52 用例）归入 11 个行为域文件（test_wing_settlement / test_call_cover_capacity / test_premium_pool / test_tail_engine_rollback / test_executor_settlement_paths / test_margin_model_invariants 等）；断言与 docstring 逐字保留，源文件删除；docs 守卫当场抓住 12 处断链并同步。

```text
.venv/bin/python -m pytest -q --cov=. --cov-fail-under=86   # 359 passed, 87.60%
.venv/bin/ruff check .                                       # All checks passed!
.venv/bin/python scripts/check_docs_test_refs.py             # 通过
uv build --wheel + 干净 venv cot --help                       # 通过
import deribit.executor → 0 个 strategy/risk/paper 模块       # #1 验证
import strategy.tail_engine → 0 个 backtest 模块              # #5 验证
```

审计 40 项发现至此全部处置完毕（38 confirmed 修复或归档；2 refuted 结案）。

- 编号说明：第二十二轮已被 §0.19.4 占用（2026-08-28 收口），本轮顺延为第二十三轮；报告文件名已同步（round23-refactor-audit-report.md）。

### 0.8 第十轮（2026-07-18）：对抗式深度审计第二轮 — 发现 B1/B2，确认 A1–A9 修复成立

> **本轮只做审查、不改代码。** 8 维度对抗式审计工作流（`.claude_audit_workflow.js`——当时在仓库根，现归档为 `docs/audits/claude_audit_workflow.js`；每条 finding 3 视角 adversarial verifier + 综合阶段）。因账户 5 小时速率上限（**2026-07-18 19:28:56 重置**），只有 `margin-model` 维度跑完全流程；其余 7 维度的 finder/verifier 多数在 429 处失败，由主 Agent 用已加载上下文 **solo 补审 + 可达性 trace**。B1/B2 已在 §0.9 修复。

**审查范围**：lot 守恒、premium/tail 预算与回滚会计、保证金模型、到期/交割时序、执行依赖屏障、回测会计、策略规则一致性、实盘状态对账——重点质疑 A1–A9 修复代码本身是否引入回归。

**新发现（B 系列，排除已知 A1–A13）**：

| 编号 | 严重度 | 位置 | 一句话 |
|------|--------|------|--------|
| B1 | 🔴 High | `models/margin.py:60-69` + `:84` | `__post_init__` volatile 分支用 `new_risk_limit_volatile==0.05` 当哨兵，但 `margin_config_from_dict` 默认 `min(volatile,0.05)` 恒为 0.05 → 只要 `max_mm_pct_volatile!=0.30` 就把 volatile 新风险门控静默改成 ceiling（连显式 `nrl_v:0.05` 都被覆盖；「调低 ceiling 到 0.25」反而把 gate 从 0.05 抬到 0.25）。波及回测定仓 **和** 实盘 `run_trade._projected_margin_allowed:346` 下单前 MM 闸门。 |
| B2 | 🟠 Medium | `run_trade.py:391-422` | `_execute_live_target` 在 `perp_risk_increasing` 时**先**开 Perp、**后**跑期权 rebalance——与 A/B/C/D「先保护后开风险」相反。若同轮保护性期权腿（远期 Put wing）因 `min_order_value` 跳过/Phase B 部分成交/瞬时错误未成交，裸方向 Perp 挂到下次决策。 |

**B1 实跑复现**（`.venv/bin/python`，同一张 90k short put @ spot 100k, volatile regime, equity 1.0）：

| 配置 | ceiling | `new_risk_limit_volatile` 实际 | volatile 定仓 |
|------|---------|------------------------------|--------------|
| 默认 | 0.30 | 0.050 ✅ | 0.0000 张（正确挡住）|
| 改 ceiling=0.40（显式 nrl_v=0.05）| 0.40 | **0.400** ❌ | 0.3200 张（8×）|
| 改 ceiling=0.25（想更保守）| 0.25 | **0.250** ❌ | 0.2000 张（5×，方向反直觉）|
| 改 ceiling=0.40（省略 nrl_v）| 0.40 | **0.400** ❌ | 0.3200 张 |

修复方向：移除 `__post_init__` 的 volatile 分支，或用 `None` 显式哨兵替代魔数 0.05；并加「改 ceiling 后 gate 仍 ≤ 设计值」的回归测试（现状能过、修完即红）。

**关键负结果（A1–A9 修复经对抗 trace 后成立，勿重复调研）**：

- **lot 守恒**：`_has_leg(st,"P","weekly")` 保证同时 ≤1 个周 Put → `put_takeovers ≤1` → `basis_strike` 不会被多 lot 覆盖；新 lot 开仓要求 `pre_perp≤0` → 必先触发 `close_lots_when_perp_flat` → 同时仅 1 个 open lot → `matched>remaining` 无法持久。两个看似真实的 lot 假阳性（basis 覆盖、matched>remaining）均被守卫排除。
- **结算时序**：`OptionQuote.expiration_utc`（`symbols.py:72-74`）永远回退到期日 08:00 UTC；A4 的 `_restamp_snapshot` + 09:00 决策使 settlement 在到期日当天正确触发，不提前/推迟。
- **tail 原子性**：`_atomic_tail_decisions` 只处理 sell→buy 单向是对的——`is_opening_risk` 把 `buy_tail` 归为非 risk-increasing，risk manager 永不因 MM 单独拒绝 buy_tail，「buy 拒 sell 过」另一半本就不会发生。
- **funding/会计**：`fees.perp_funding_btc` 的 `(rate_8h/8)*hours = rate_8h*3*elapsed_days` 正确，多头正费率付费符号对；回测 MTM（不计 cash）与 settlement（计 cash）无双重计入，NAV 会计自洽。

**仍未解决 / 已知（非本轮新发现）**：

- **P0-5**：MVP 已在 §0.10 落地（快照 committed strategy）；完整 event-sourcing / funding·settlement 入账仍开。
- L3（low）：`_execute_live_target` 异常分支 `_actual_positions` 再失败时回退到陈旧 `actual`，partial 状态可能漏记已成交订单。
- A6 / A10–A13 仍开（已知低）。

**审计 backlog（速率重置后补完）**：7 个维度未完成对抗验证，可用 `Workflow({scriptPath: "docs/audits/claude_audit_workflow.js", resumeFromRunId: "wf_0d274435-ad9"})` 尝试重放缓存、只重跑失败部分（脚本已归档至 `docs/audits/`；`wf_0d274435-ad9` 的缓存目录已不存在——须在原会话内续跑才有效，否则会从头执行全部 agent）。重点待覆盖：premium-tail 回滚会计（`_rollback_rejected_opens` 对称性更深查）、execution 屏障（`break on RuntimeError` 留下未对账订单）、strategy-rules（`_trim_wind_legs` + `_sell_drawdown_candidates` 同日 close/reopen，P1-4 是否仍存）、回测会计更深、settlement 双账本资金流。

**建议实施顺序**（B1/B2/P0-5 MVP 已完成；E1 force-reduce 时序半边已在 `2369580` 修复，见 §0.18）：补完剩余 7 维度对抗审计 → A6 / A10–A13。

### 0.7 第九轮（2026-07-18）：历史数据包 + walk-forward

已落地（工作区未提交，接手时先看 `git status`）：

- `data/historical.py`：`HistoricalMarketBundle` + `save_bundle` / `load_bundle` / cache 互转。
- `data/deribit_history.py`：可选 `fetch_funding_rate_history`。
- `backtest/walk_forward.py` + `run_walk_forward.py`：滚动 OOS；合成数据仅 smoke。
- `step1_data.py`：`data.source: historical`；`step4_backtest.py` / `backtest/engine.py`：接线 `funding_rates_8h`。
- `config/default.yaml`：`data.historical_path`、`walk_forward.{train,test,step}_days`。

用法：

```text
.venv/bin/python run_walk_forward.py --from-synthetic --trading-days 90
.venv/bin/python run_walk_forward.py --bundle /path/to/bundle
# step1：config data.source=historical + historical_path=<bundle>
```

验证证据（本轮）：

```text
.venv/bin/python -m pytest        # 117 passed
.venv/bin/ruff check .            # All checks passed!
```

### 0.6 第八轮（2026-07-17）：对抗式深度审计 — 发现 Phase 6 后残留缺陷（未改代码）

> **本轮只做审查、不改代码。** 工作区在写入本节前后均保持 clean（`git diff --stat` 无输出）。下一位接手 Agent **优先阅读本节与 §19**。

Phase 0–6 的脚手架（lot 模型、Phase A/B/C/D 执行依赖、expiration_timestamp、双计价 NAV、费率表）已落地，但用一条 7 维度对抗式审计工作流（每条 finding 3 个 adversarial verifier）+ 2 个专项 agent（会计账本、测试覆盖）+ 全量源码 trace + Deribit 官方文档校验，发现 **13 条残留缺陷**——它们全部在现有 103 个测试下静默通过（不变量零覆盖）。

验证基线（审查时）：

```text
.venv/bin/python -m pytest     # 103 passed
.venv/bin/ruff check .         # All checks passed!
git diff --stat                # (empty)
```

严重度摘要（详见 §19）：

| 编号 | 严重度 | 位置 | 一句话 |
|------|--------|------|--------|
| A1 | 🔴 Critical | `strategy/lots.py` + `wheel.py:261-283` | rally 中备兑 Call ITM 结算后留「幽灵 lot」→ 静默裸卖 Call |
| A2 | 🟠 High | `strategy/tail_engine/manager.py`（`_force_reduce_margin`；原 `step3_substrat.py:204`，行号已迁移） | `_force_reduce_margin` 强平备兑 Call 不释放 lot allocation |
| A3 | 🟠 High | `strategy/tail_engine/manager.py`（`_rollback_rejected_opens`；原 `step3_substrat.py:620`，行号已迁移） | 被拒 SELL_TAIL/BUY_TAIL 不回滚 → 幽灵权利金 + 状态分裂 |
| A4 | 🟠 High | `strategy/tail_engine/orchestrator.py`（快照回退 + `_restamp_snapshot`；原 `step3_substrat.py:783-790`，行号已迁移） | 缺当日快照回退旧快照不重打 timestamp → DTE/hours_to_expiry 错算 |
| A5 | 🟠 High | `deribit/executor.py:472` | Phase B 成交回报缺 `filled_amount` 被当全部成交 → 屏障失效 |
| A6 | 🟡 Medium | `deribit/executor.py:188` | 实盘发送分数张期权数量（perp 取整、option 不取整） |
| A7 | 🟡 Medium | `models/margin.py:50-52` | ~~`reduce_mm_pct_for`/`emergency_reduce_limit` 定义但从不调用~~ → **已修**（见 §0.17；`limit_kind="reduce"` 已接线） |
| A8 | 🟡 Medium | `deribit/rest.py:197` | 无 result 的 200 JSON 返回 None → TypeError 逃过所有 `except RuntimeError` |
| A9 | 🟡 Medium | `strategy/tail_engine/manager.py`（`_execute_strategy_target` 的 cursor/summary 冻结时序；原 `step3_substrat.py:653-679`，行号已迁移） | cursor/summary 在 rollback 之前冻结 → 当日 journal 高估被拒权利金（末日永久） |
| A10 | 🟢 Low | `deribit/perp.py:152` | market 单 + 读超时：秒成单扫不到 → 成功成交误报 partial |
| A11 | 🟢 Low | `run_trade.py:147-153` | 空 order_id 复合键去重撞键 → 丢真实成交、现金流少计 |
| A12 | 🟢 Low | `deribit/rest.py:109` | 时钟阈值 60s == Deribit 拒绝窗口 → 边界漂移过预检但签名被拒 |
| A13 | 🟢 Low | `step1_data.py:144` | `pickle.load` 本地 cache，文件被篡改时 RCE |

**建议实施顺序**：A1（lot 守恒，防裸空）→ A3+A9（`_execute_strategy_target` 回滚前置 + 扩展到 tail，一次改三条）→ A2 → A5 → A6 → A7 → A4 → low。每条配「现状能过、修完即红」的回归测试。

**已驳回的怀疑**（验证机制有效，勿重复调研，见 §19.5）：perp 仓位「读小 10×」（Deribit inverse `size` 本就是 USD/base）；perp 用 `contracts` 而非 `amount`（二者官方可互换）；premium_cursor 越界（ledger 只追加）；回测 MTM 双计（逐日 trace 一致）。第十轮追加驳回（见 §0.8）：多 lot `basis_strike` 覆盖（`_has_leg` 限单周 Put）；`matched>remaining` 持久违反（`pre_perp≤0`+`close_lots_when_perp_flat` 限单 open lot）；结算时序提前/推迟（`expiration_utc` 恒 08:00 UTC）；tail 原子性另一半（buy_tail 不被 MM 拒）；funding 8h×天数语义（`(rate_8h/8)*hours` 正确）。

---

## 1. 给接手 Agent 的一句话任务

把当前名为 “Wheel” 的实现改造成一个经济含义自洽、数量守恒、可安全执行、可正确回测的 **BTC 反向期权短波动系统**：短端卖出期权收取权利金，用 BTC inverse Perpetual 表达由到期 Put 触发的合成方向敞口，用足量远端 Put/Call 保护尾部；所有状态以交易所确认的成交和结算事件为准，并同时用 BTC 与 USD 两个计价维度控制风险。

## 2. 已确认的产品定位

### 2.1 应当怎样描述这个策略

> **2026-12-08 更新（§0.23 / ADR `docs/design/btc-base-wheel.md`）**：本节「用 inverse
> Perpetual 延续由到期 Put 触发的方向敞口」的叙事已被取代。现在的策略是 **BTC 本位
> Wheel**：币覆盖卖 Call，USD（空头 inverse perp）覆盖卖 Put；Call 行权 = 以 K 卖币换
> USD（开空 perp），Put 行权 = 用 USD 以 K 买回币（平空 perp）。策略**不再持有多头 perp**，
> `synthetic exposure lot` 被 `UsdLot` 取代，裸 Put 默认禁止。下文作为历史保留。

这个项目不是传统意义上的美股 Wheel，也不是“卖 Put 后实物接货，再卖 Covered Call”。Deribit BTC inverse options 是现金结算的反向期权；到期 ITM Put 的经济损益以 BTC 支付，不会交割 BTC 现货。项目中的 Perpetual 是到期结算之后另行建立的杠杆衍生品头寸。

因此，建议统一使用以下描述：

> 一个以 BTC 为抵押品和结算单位的短波动组合：卖出短期限期权获取 carry，使用 inverse Perpetual 管理或延续方向敞口，并使用更远期限、足量匹配的 Put/Call wings 限制尾部风险。

### 2.2 暂时保留的兼容层

可以先保留 `strategy/wheel.py`、`WheelState` 等历史文件名和公开接口，避免一次重构破坏所有调用方；但新数据模型、注释、文档和日志应使用：

- `short_vol`：短波动策略本体；
- `synthetic exposure lot`：由某笔到期 Put 对应并建立的 Perp 合成头寸批次；
- `short premium leg`：收取权利金的短期期权；
- `protective wing`：与风险腿数量、方向和期限匹配的保护期权；
- `settlement event`：交易所交割事件，而不是“assignment”。

### 2.3 明确的非目标

- 不把 inverse Put 称为 BTC 意义上的 “cash secured put”。
- 不把 inverse Perpetual 称为已经拥有的 BTC 现货。
- 不允许用固定数量的远端 Put 假装保护任意数量的双边短期权。
- 不允许测试通过就声称策略经济逻辑正确；现有测试没有覆盖最重要的数量、结算和尾部不变量。
- 不在修复完成前运行主网实盘；保留 `dry_run: true`。

## 3. 当前仓库与工作区状态

### 3.1 基线提交

审查时的最新提交：

```text
8a56e40 fix(audit): tail-roll atomicity, premium reconcile, expiry fee, locale parse, docs (T3)
```

### 3.2 必须保留的已有未提交修改

接手时工作区已有以下 tracked files 被修改。这些修改不是本次交接文档创建过程中产生的，不得覆盖、丢弃或用破坏性 Git 命令恢复：

```text
backtest/engine.py
deribit/executor.py
deribit/rest.py
models/symbols.py
run_trade.py
step2_factor.py
strategy/carcass.py
strategy/drawdown_puts.py
strategy/iv_sizing.py
strategy/rollover.py
strategy/wheel.py
tests/test_live_execution.py
```

接手后的第一步必须是：

```bash
git status --short
git diff --stat
git diff --check
git diff -- <准备修改的文件>
```

不要使用 `git reset --hard`、`git checkout -- <file>` 或其他会丢失用户修改的命令。修改重叠文件时，应在现有 diff 上增量编辑。

### 3.3 已有修改的大致意图

接手 Agent 应通过 `git diff` 自行核对，不能只依赖本段摘要：

- `backtest/engine.py`：将 gross exposure 的计算移到 rebalance/current marks 之后；
- `models/symbols.py`：加入共享的 `quote_spread_pct`；
- `step2_factor.py`：处理 flat-IV percentile；
- `strategy/carcass.py`、`strategy/iv_sizing.py`、`strategy/rollover.py`：归一化 IV，并复用 spread 逻辑；
- `strategy/drawdown_puts.py`：lookback 从 60 改为 252；
- `strategy/wheel.py`：加入 late-expiry warning；
- `deribit/rest.py`：限制 HTTP 429 retry，并加入时钟同步；
- `run_trade.py`：成交去重和时钟同步；
- `deribit/executor.py`：当 `min_order_value` 跳过 tail 时发出 warning；
- `tests/test_live_execution.py`：与上述实盘执行改动配套的测试。

### 3.4 审查时已通过的命令

项目依赖安装在 `.venv`；系统 Python 缺少依赖。审查时结果为：

```bash
.venv/bin/python -m pytest
# 69 passed in 1.01s

.venv/bin/ruff check .
# All checks passed!

git diff --check
# 无输出，退出码 0
```

这些结果只代表现有测试和静态检查通过，不代表下面列出的经济不变量已经满足。

## 4. 已确认正确、不要误改的基础公式

### 4.1 Inverse option 到期收益

以 BTC 为结算单位、`S` 为到期交割价、`K` 为行权价：

```text
Call payoff in BTC = max(S - K, 0) / S
Put payoff in BTC  = max(K - S, 0) / S
```

项目中的 `option_payoff_btc` 使用了这一结构，理论上正确。

### 4.2 Inverse Perpetual 损益

若合约美元面值为 `contract_size`，合约数为 `N`，开仓价和当前价为 `P0`、`P1`：

```text
PnL in BTC = N * contract_size * (1 / P0 - 1 / P1)
```

项目中的 inverse Perp PnL 公式方向正确。

### 4.3 Deribit 下单参数

Deribit private buy/sell API 支持以 `contracts` 作为 `amount` 的替代参数。不要把项目使用 `contracts` 本身误判为 API bug；真正的问题是业务层数量是否守恒，以及合约面值换算是否一致。

## 5. 必须建立的核心不变量

以下不变量应同时体现在数据模型、运行时断言、单元测试和集成测试中。

### 5.1 数量守恒

对于到期 Put 触发的 synthetic exposure lot：

```text
synthetic_takeover_btc
    = expired_put_contracts * option_contract_size_btc
```

Perp 下单需要再换算为 Deribit inverse Perp 的美元合约数，不能直接把一个固定的 `perp_size_btc` 套到每次到期事件上。

对于与某个 Perp lot 配对的短 Call：

```text
aggregate_unwinged_short_call_btc <= open_synthetic_perp_lot_btc
```

若短 Call 超过匹配的 Perp lot，超出部分必须有数量匹配的 long Call wing；否则禁止生成目标仓位。

短 Put 同理：每一笔需要尾部保护的短 Put，都必须能映射到足量 Put wing。wing 不能只按“是否存在”判断，必须比较方向、数量、期限和有效性。

### 5.2 先保护、后开风险

执行层必须满足：

```text
mandatory hedge confirmed
    before
dependent short exposure may open
```

“已提交保护腿订单”不等于“已有保护”。只有交易所复查后的实际持仓或确认成交，才能解除后续短腿的阻塞。

### 5.3 到期是显式账本事件

到期不能通过“目标仓位中不再出现该 symbol”隐式处理。每一笔期权到期都必须产生带有以下字段的 settlement event：

- instrument/symbol；
- expiration timestamp；
- delivery price；
- settled contracts；
- BTC payoff；
- delivery fee；
- 数据来源或明确标记的 proxy；
- event id，用于幂等处理。

### 5.4 实盘状态以成交为准

策略账本中的数量、开仓均价、手续费和 realized premium 必须来自交易所确认事件。模型 mark 只能用于估值，不能替代实际成交成本。

### 5.5 双计价风险

至少同时维护：

```text
NAV_BTC
NAV_USD = NAV_BTC * BTC_index_price
PnL_BTC
PnL_USD
shock_loss_BTC
shock_loss_USD
```

只看 BTC NAV 会掩盖 BTC 价格暴跌时的美元损失；只看 USD NAV 又会掩盖抵押品数量的侵蚀。

## 6. P0：会破坏经济正确性或实盘安全的问题

### P0-1：产品语义与风险叙事错误

#### 现状

历史文档和命名把策略描述成 Wheel、cash-secured Put、assignment 和 covered Call。但 Deribit BTC inverse options 是现金结算；到期 ITM Put 不会交割 BTC 现货。之后开启 Perp 是一笔新的杠杆和 funding 风险。

更关键的是，short inverse Put 的 BTC 负债：

```text
(K - S) / S
```

在 `S -> 0` 时趋于无穷。即便买入较低行权价 `L` 的 Put，spread 的最大 USD 损失可被限制，但 BTC 负债：

```text
(K - L) / S
```

仍随 BTC 下跌而放大。因此“账户里有若干 BTC，所以 Put 已 cash secured”在 BTC 计价下并不成立。

#### 修改要求

- 全部风险说明改成 inverse cash-settled short-vol；
- Perp 单独计入杠杆、funding、强平和流动性风险；
- 风险限制同时作用于 BTC/USD 两个维度；
- 日志中将 `assigned` 等词替换或映射为 `settled_itm`、`synthetic_lot_opened`。

### P0-2：期权、Perp 与 Call 的数量不守恒

#### 涉及位置

- `strategy/wheel.py::_settle_expired_legs`
- `strategy/wheel.py` 中 `LONG_PERP` 状态下的日/周 Call 生成逻辑
- Perp 开平仓 action 到 executor 的换算路径

#### 已复现行为

到期 short Put 的数量为 `0.300` contracts 时，当前代码仍按固定配置打开约 `1.000 BTC` 的 Perp 等价敞口：

```text
expired_short_put_contracts=0.300
opened_perp_btc_equivalent=1.000
```

在 volatile regime 下，同一份约 `1.000 BTC` Perp takeover 可以同时生成 daily 与 weekly Calls；各腿又独立乘以 IV sizing，最终出现：

```text
perp_takeover_btc=1.000
aggregate_short_call_contracts=3.000
```

这不是 covered Call，而是额外裸空 Call。

#### 修改要求

- 删除用固定 `cfg.perp_size_btc` 代表每笔 Put 到期量的逻辑；
- 建立逐批次 `SyntheticExposureLot`；
- 每个 lot 保存来源 Put 数量、合约面值、Perp reference price 和剩余未覆盖数量；
- 所有 Call 分配到具体 lot；多个 Call 的合计不得超过 lot 剩余量；
- Call 事件只能作用于它所分配的 lot 数量，不能无条件关闭整个 Perp：ITM Call 最终结算或显式的 takeover 退出事件，才关闭对应比例的 Perp；OTM Call 到期只释放该 Call allocation，Perp lot 本身继续存在；
- IV multiplier 只能在风险预算允许的可分配量内缩小头寸，不能把 covered 数量放大成裸空数量。

### P0-3：保护腿失败后，executor 仍继续开短腿

#### 涉及位置

- `deribit/executor.py` 的订单循环及异常处理
- target plan 排序和 `min_order_value` 过滤逻辑
- live target 的 preflight / PM simulation

#### 已复现行为

当前 plan 会把保护腿 buy 排在 short sell 前面，但订单循环捕获 `TransientError` 或 `OrderNotConfirmed` 后继续下一笔订单。fake REST 复现结果：

```text
result_executed=False
tail_position=0.0
short_position=-1.0
orders_attempted=BTC-25SEP26-60000-P,BTC-24JUL26-90000-P
```

也就是说，远端 Put 买单失败后，短 Put 仍然成交。最终把执行状态标成 `partial` 不能撤销已经产生的裸风险。

此外，`min_order_value` 可能跳过便宜的保护腿，却保留短腿；等到最后检查 mismatch 时风险已经打开。

#### 修改要求：执行依赖图

把一次 rebalance 拆成有明确 barrier 的阶段：

```text
Phase A 关闭已有短腿或降低风险
   ↓ re-query positions/open orders
Phase B 买入所有 mandatory hedges
   ↓ 等待确认；re-query；校验实际保护数量；PM checkpoint
Phase C 在安全条件下卖出不再需要的旧 long hedges
   ↓ re-query
Phase D 开启新的 short premium legs / 新增方向风险
   ↓ re-query；最终 reconciliation
```

规则：

- Phase B 任一 mandatory hedge 失败、被取消、低于最小下单额、部分成交不足或状态不确定，必须阻止 Phase C/D；
- target 在进入 PM simulation 和 execution 前必须先通过 instrument existence、tick/amount step、min order value 和资金可用性校验；
- 每个 order intent 带 `depends_on` 或 phase id；
- 不能只相信本地订单返回值，每个 barrier 后重新查询 positions 和 open orders；
- execution result 应包含 `planning_errors`、`unexecutable_instruments`、`blocked_dependents`；
- 重试必须幂等，避免同一保护腿或短腿重复下单。

### P0-4：到期时间、周末和交割入账错误

#### 涉及位置

- `models/symbols.py::OptionQuote.dte`
- `strategy/calendar.py`
- `strategy/wheel.py::_settle_expired_legs`
- `backtest/engine.py` 的 expiry/drop/mark 流程
- synthetic data/calendar 生成逻辑

#### 现状

- `OptionQuote.dte` 只比较日期，没有精确到时间；
- daily selector 接受 `dte <= 3` 并优先最短，可能选到 `dte == 0`；
- settlement pass 在开仓前执行，且 `_settle_expired_legs` 使用 date-only `dte_at <= 0`；
- 在到期日 08:00 UTC 之前，旧腿可能被提前视为到期，随后又开一笔同日到期腿，直到下一次运行才处理；
- synthetic 使用 `pandas.bdate_range`，但 BTC/Deribit 是 7×24；
- backtest 遇到周末或延迟到期数据时，可能把到期后理论 mark 设为 0 并移除目标仓位，却没有支付到期 payoff。

Deribit 标准交割时间为 08:00 UTC；交割价来自 07:30–08:00 UTC 的指数 TWAP。必须以精确 timestamp 和 delivery event 建模。

#### 已复现的回测漏记

```text
engine_cumulative_pnl=0.010000000
economic_pnl_if_70000_settlement=-0.275714286
omitted_payoff=0.285714286
```

#### 修改要求

- 给 `SymbolMeta` / `OptionQuote` 增加 timezone-aware `expiration_timestamp`；
- 从 Deribit instrument metadata 读取 `expiration_timestamp`，不要只从 symbol 字符串推日期；
- 决策使用 quote/current UTC timestamp，而不是 normalized date；
- daily/weekly 选择器加入可配置 `minimum_hours_to_expiry` 和开仓 cutoff；
- 交易日历改为自然日 365 天；日频年化使用 `sqrt(365)`；
- 回测引擎独立扫描所有仍持有但已到期的 position，先产生 settlement ledger，再进行 target rebalance；
- 使用历史 delivery price；若确实缺失，只能使用明确记录的 proxy，并在结果中披露，绝不能将 payoff 当作 0；
- settlement event 必须幂等，迟到行情不能造成重复结算。

### P0-5：策略状态不消费真实成交

#### 涉及位置

- `run_trade.py::_resolve_strategy_target`
- `LiveExecutionState`
- `strategy/wheel.py::ShortLeg`
- PremiumPool / tail budget 相关代码

#### 现状

`LiveExecutionState` 已记录 `fills` 和 `gross_option_cashflow_btc`，但策略状态没有真正消费这些字段。`run_trade._resolve_strategy_target` 会从 cached history 重跑 Step2/Step3；`ShortLeg.entry_mark` 和 PremiumPool 使用模型 mark，而不是实际成交价和手续费。

结果是：

- 实际收取的权利金与策略账本不一致；
- 部分成交后，策略可能仍认为完整数量已开；
- tail budget 基于虚构 premium；
- 重启后由 marks 重建状态，丢失真实 lot 关系；
- 风险检查拒绝目标时，若策略对象已经先行 mutation，可能出现“订单没下，状态已前进”。

#### 修改要求

- 建立唯一的 canonical live strategy state；
- 用 exchange-confirmed fills、fees、settlements 和 funding events 推进状态；
- target generation 必须是对当前 state 的纯函数或可回滚事务；
- 只有 execution reconciliation 成功后才 commit 新状态；
- partial fill 按真实数量生成/更新 lot；
- mark 仅用于 unrealized valuation；
- 重启时先从 exchange positions + 持久化 event ledger reconcile，再生成目标。

## 7. P1：风险模型、因子和策略规则问题

### P1-1：高波动时反而扩大新风险

当前配置大致为：

```text
max_mm_pct_calm = 0.10
max_mm_pct_volatile = 0.30
IV sizing multiplier up to 3x
```

carcass mode 又由高 IV + 宽 spread 触发并倾向 `premium_only`。这会在流动性更差、gap 更大、保证金更不稳定时提高新 short gamma 风险。

应拆成两个互不混用的上限：

- `new_risk_limit`：控制新开风险；volatile 状态下降低或冻结；
- `emergency_reduce_limit`：只用于容许降低风险的订单穿过正常门槛，避免“因为已超限所以不能减仓”。

高 IV 本身不是 edge。开仓信号至少应考虑：

- implied volatility 相对 forecast realized volatility 的溢价；
- skew / term carry；
- executable bid，而不是 mark；
- spread、深度、手续费和预期滑点；
- shock loss、IM/MM、available funds；
- 组合中已有的 short gamma / vega / delta。

### P1-2：`span_lite` 不是可靠尾部风险上限

`models/margin.py` 当前主要通过 option mark multiplier 近似压力，不是对全组合在 spot/vol/time 场景下重新定价。

已复现示例：spot 100k、90k short Put、mark 0.01、delta -0.25：

```text
span_lite_mm=0.046119 BTC
payoff_at_50pct_crash=0.800000 BTC
payoff_to_mm_multiple=17.3x
```

因此该指标不能作为尾部损失上界，固定 `tail_mm_offset=35%` 也不能可靠抵扣真实组合风险。

修改方向：

- 对整个 portfolio 做 spot × vol × time × skew 的联合场景重估；
- 对 inverse payoff、Perp PnL、期权 mark、funding 和 collateral translation 一致计价；
- 单独限制 projected IM、projected MM、available funds、shock loss BTC、shock loss USD；
- 使用 Deribit `private/simulate_portfolio` 校准本地模型，但不要假设本地估算与交易所完全相同；
- 保存本地场景与 exchange simulation 的偏差，超出容忍度时禁止加风险。

### P1-3：双边卖出，却只有单边 tail

`choose_tail_side` 在同时有 short Puts 和 short Calls 时优先选择 Put，因此 Call side 可能完全无保护；tail 数量又固定为 `contracts_per_leg`，与聚合短腿/Perp 数量无关。

目标规则：

- 默认禁止 uncovered short Calls；
- 有 Perp matched lot 时，Call 可在 lot 剩余量内视为 covered；
- 超出部分必须有 matched long Call wing；
- 每个 short Put 必须有 matched long Put wing，或策略明确在一个严格更小的无保护风险预算内运行；建议首版直接要求全量匹配；
- tail sizing 按 aggregate risk quantity 和 scenario loss 动态计算，不按固定 leg count。

### P1-4：同日平仓又重开，以及 exit policy 随 regime 丢失

下跌趋势中，`_trim_wind_legs` 会先关闭 daily Put，随后 `_sell_drawdown_candidates` 又能在同一天开新的 short Put。已有运行输出曾在 2026-03-19 和 2026-06-05 出现这种 close/reopen。

`drawdown_puts` 还具有“跌得越深、期限越短”的 martingale 倾向。应改成事件/批次状态机：

- 一次 drawdown event 只触发一个受限 tranche；
- 设置 cooldown；
- 限制累计 delta、gamma 和 shock loss；
- 同 symbol/同方向当日关闭后禁止重开；
- 更深回撤优先降风险，而不是机械加仓。

另一个问题是 daily take-profit 只在当前 regime 仍是 volatile 时执行。已复现：

```text
normal: remaining_legs=1, close_actions=0
volatile: remaining_legs=0, close_actions=1
```

exit policy 应在开仓时写入每个 leg，之后无论当前 regime 如何都继续执行，除非有显式 policy migration。

### P1-5：PremiumPool tail budget 可被绕过

`strategy/tail_engine/lifecycle.py`（`_buy_required_tail`；原 `step3_substrat.py`，已迁移）中存在类似逻辑：

```python
can_afford = budget >= cost or balance >= cost
```

这使 `premium_pct_to_tail` 不再是真正上限。已复现：

```text
allocated_budget=0.500
tail_cost=0.800
tail_bought=True
pool_after=0.200
```

正常预算应严格满足：

```text
tail_cost <= max(0, realized_premium_balance) * premium_pct_to_tail
```

若保护是为了修复已存在的危险裸仓，可定义 `forced_risk_hedge` 绕过 premium budget；但它仍必须检查真实 available funds，并且该例外不能反过来授权开新短腿。

### P1-6：IV 因子定义和可交易性不足

`step2_factor.atm_iv_from_snapshot` 使用最近到期的 ATM Call，容易被 0D/1D 噪声支配。建议改成：

- forward-based ATM，而不是简单用 index spot 选 strike；
- constant-maturity IV，例如插值得到 30D；或直接使用合适的 DVOL/期限指标；
- 明确区分 empirical percentile 与传统 `(current-low)/(high-low)` IV Rank；当前 20-day percentile 不应含糊地叫 IV Rank；
- 信号使用 executable bid/ask、depth 和预估滑点，而不是 mark-only premium；
- volatility edge 使用 implied vs forecast realized，而不是绝对 IV 高低。

`docs/PROJECT_GUIDE.md` 的趋势说明也与当前代码相反：文档称上涨移除 Put、下跌移除 Call，而 `strategy/wheel.py` 当前行为是上涨移除 Call、下跌移除 Put。必须先决定经济意图，再统一代码、测试和文档，不能只改其中一处。

### P1-7：回测目前只能当 smoke test

synthetic backtest 的主要限制：

- 约 90 天、单一 GBM seed；
- 没有 jump、stochastic volatility、真实 skew、funding 和流动性冲击；
- 使用 business days；
- strike 网格太浅，所谓 60D 12-delta tail 实际可能只能找到约 28-delta；
- 同一 K/expiry 对 Put 人工加固定 IV，破坏 call-put parity；
- 缺失 symbol 的 repricing 有时沿用 entry IV，而 Step4 infer 使用当前 nearest IV，决策与 PnL 模型不一致；
- `gross_exposure_btc` 实际是 option gross market value，不是 notional、delta 或 shock exposure；
- option trade fee、delivery fee、Perp trading fee、funding 和滑点不完整。

修复后的有效性要求：

- 使用真实历史 chain/orderbook、funding、delivery price；
- 7×24 自然日和精确 UTC timestamp；
- walk-forward / out-of-sample；
- 多个市场阶段，包括快速 crash、反弹、持续上涨、高 vol 横盘；
- 同时报 BTC 和 USD NAV；
- 与 BTC buy-and-hold、无策略 BTC collateral、简单 delta-hedged short-vol benchmark 比较；
- 披露容量、成交假设、缺失数据 proxy 和 survivorship/look-ahead 风险。

## 8. 建议的数据模型

字段名可以调整，但语义不能丢失。

### 8.1 `SyntheticExposureLot`

```python
@dataclass(frozen=True)
class SyntheticExposureLot:
    lot_id: str
    source_put_symbol: str
    source_settlement_event_id: str
    option_contracts: Decimal
    option_contract_size_btc: Decimal
    synthetic_btc: Decimal
    perp_instrument: str
    perp_contracts_opened: Decimal
    perp_reference_price: Decimal
    basis_strike_usd: Decimal
    opened_at: datetime
    remaining_synthetic_btc: Decimal
    matched_short_call_btc: Decimal
    status: Literal["open", "partially_closed", "closed"]
```

关键关系：

```text
0 <= matched_short_call_btc <= remaining_synthetic_btc
sum(call allocations for lot) == matched_short_call_btc
```

### 8.2 `LiveOptionLeg`

```python
@dataclass(frozen=True)
class LiveOptionLeg:
    leg_id: str
    symbol: str
    option_type: Literal["C", "P"]
    side: Literal["long", "short"]
    role: Literal[
        "short_premium",
        "put_wing",
        "call_wing",
        "legacy_tail",
    ]
    contracts: Decimal
    actual_avg_price_btc: Decimal
    fees_btc: Decimal
    opened_at: datetime
    expiration_timestamp: datetime
    settlement_period_start: datetime | None
    paired_lot_id: str | None
    paired_leg_ids: tuple[str, ...]
    exit_policy_id: str
    status: Literal["open", "closing", "expired", "closed"]
```

### 8.3 事件账本

至少包含：

- `OrderIntentCreated`
- `OrderSubmitted`
- `FillConfirmed`
- `FeeCharged`
- `OptionSettled`
- `PerpFundingPaid`
- `PositionReconciled`
- `StrategyStateCommitted`

每个事件必须有稳定 event id 和 exchange id，重放必须幂等。状态应由事件归约得到，不能由当前 marks 猜测历史。

### 8.4 Target 与 committed state 分离

建议 API 形态：

```text
current committed state
    + market snapshot
    + risk limits
    -> proposed target + order dependency graph

proposed target
    + preflight
    + PM simulation
    -> approved execution plan

approved plan
    + confirmed exchange events
    -> reconciled committed state
```

任何一步失败都不应把 proposed state 当成 committed state。

## 9. 推荐实施顺序

不要试图一次重写所有模块。按下面阶段推进，每阶段先增加 characterization/regression tests，再做实现；每阶段结束都运行全套验证。

### Phase 0：冻结行为并增加失败测试

目标：把本交接文档列出的最小复现转成自动化测试，确认修复前会失败。

建议新增测试文件：

```text
tests/test_quantity_conservation.py
tests/test_execution_dependencies.py
tests/test_expiry_settlement.py
tests/test_live_state_reconciliation.py
tests/test_short_vol_risk_invariants.py
```

优先用现有 fixtures 和 fake REST，不要依赖真实网络。

### Phase 1：精确时间与 settlement ledger

修改范围可能包括：

- `models/symbols.py`
- Deribit instrument parsing / REST adapter
- `strategy/calendar.py`
- `strategy/wheel.py`
- `backtest/engine.py`

验收：

- 到期日 07:59:59 UTC 不会提前结算；
- 08:00:00 UTC 后会且只会结算一次；
- 周六/周日到期正常处理；
- target row 缺失或迟到仍会入账 payoff；
- delivery price 缺失时明确报错或使用标记 proxy，不会静默记 0；
- daily selector 不会开低于 cutoff 的腿。

### Phase 2：lot 模型与数量守恒

主要修改：

- 为 Put settlement → Perp 创建 `SyntheticExposureLot`；
- 所有 Call target 分配具体 lot；
- Perp 部分关闭与 Call 数量一一对应；
- tail/wing 按聚合风险量匹配。

验收：

- `0.3` Put contracts 只产生对应 `0.3 * contract_size` 的 synthetic BTC，而不是固定 1 BTC；
- daily + weekly Calls 合计不能超过 matched lot；
- IV multiplier 不会突破 covered/winged 上限；
- partial fill 后所有不变量仍成立；
- 多个 Put 到期批次不会被合并成无法追踪的单一 Perp 数字。

### Phase 3：依赖式执行与真实成交状态

主要修改：

- `deribit/executor.py`
- `run_trade.py`
- live persistence/state modules

验收：

- mandatory hedge reject/cancel/timeout/min-value skip 会阻止所有 dependent shorts；
- hedge 部分成交时，short 最多只能按已确认保护数量执行，首版也可选择全部阻止；
- 每个 phase 后重新查询实际仓位；
- retry 不重复下单；
- actual fill、fee、settlement、funding 能重放为同一 committed state；
- risk rejection 不改变 committed strategy state。

### Phase 4：组合场景风险与 PM 校准

主要修改：

- `models/margin.py`
- target risk gate
- Deribit `simulate_portfolio` adapter
- reports/metrics

最小场景集建议覆盖：

```text
spot: -60%, -40%, -25%, -15%, 0, +15%, +30%, +60%
vol:  -20 vol pts, unchanged, +20, +50, +100 vol pts
time: now, +1 day, expiry boundary
skew: put wing richening, call wing richening
```

验收：

- 全组合统一 repricing；
- Put crash payoff 不再被小额 mark multiplier 掩盖；
- 新风险使用较低 `new_risk_limit`；
- 纯减仓订单不会因为超过 new-risk limit 被错误阻止；
- 本地 risk 与 exchange simulation 偏差超限时 fail closed。

### Phase 5：策略信号和预算规则

修改：

- constant-maturity/forward-based IV；
- implied vs forecast realized edge；
- executable price/liquidity filters；
- 每腿持久化 exit policy；
- drawdown event/cooldown；
- strict PremiumPool budget；
- 默认禁用 uncovered Calls；
- volatile regime 降低或冻结新风险。

验收：

- regime 从 volatile 切回 normal 后，旧腿 take-profit 仍工作；
- 同日不会 close/reopen 同方向风险；
- 普通 tail 买入不能越过分配预算；
- forced hedge 例外不能成为新增 short 的资金通行证；
- mark 很高但 executable bid 很差时不会虚构 edge。

### Phase 6：回测与文档重建

修改：

- 历史数据 adapter；
- fees/funding/slippage；
- 365 日历；
- 双计价 NAV；
- benchmark 和 walk-forward；
- 更新 `docs/PROJECT_GUIDE.md`，统一趋势、结算和产品叙事。

验收：

- trade fee 使用当时有效费率及价格 cap；
- delivery fee 能区分 daily 与非 daily expiry；
- Perp trade fee，以及基于 8 小时 funding rate、按交易所实际时间序列连续计提的 funding 入账；
- 所有到期 payoff 可与独立账本核对；
- 结果同时报告 CAGR/回撤/尾部损失的 BTC 与 USD 版本；
- synthetic 数据结果只标为 smoke test，不作为收益结论。

## 10. 必须保留或新增的回归测试

### 10.1 数量测试

- Put contracts 为 `0.3`、`1.0`、`2.7` 时，Perp equivalent 分别精确匹配；
- option contract size 非 1 时仍正确换算；
- daily 与 weekly Call 同时存在时进行 aggregate allocation；
- Call partial close 只释放对应 allocation；若它代表一次已成交的 synthetic takeover 退出，则也只能关闭对应比例的 Perp，普通 OTM 到期不得误关 Perp；
- wing 到期早于 short leg 时，target 不能被视为已保护。

### 10.2 执行测试

- protection buy 抛 `TransientError`；
- protection buy `OrderNotConfirmed`；
- protection 因 `min_order_value` 被跳过；
- protection 只成交 40%；
- position re-query 与本地回报不一致；
- 进程在 Phase B 后重启；
- 重复调用相同 rebalance id；
- 旧 hedge 卖出失败时不应影响已经存在的保护；但不得提前打开依赖的新短腿。

### 10.3 时间与结算测试

- expiry day 07:29、07:30、07:59:59、08:00、08:00:01 UTC；
- 周末和跨年到期；
- timezone-naive 输入应被拒绝或显式归一化；
- delivery row 迟到；
- backtest 没有同日 target row；
- settlement 重放两次仍只计一次；
- daily option delivery fee 为 0，其他期限按规则计费并受 cap 约束。

### 10.4 状态测试

- 实际成交价与 mark 不同；
- 分批成交产生正确 weighted average；
- fee 与 premium balance 对账；
- process restart 后事件重放一致；
- exchange 有孤儿仓位时进入 reconciliation/error 状态，不自动猜配对；
- risk check reject 后 state hash 不变。

### 10.5 风险测试

- spot 下跌 50% 时，short inverse Put 的真实 payoff 进入 shock loss；
- 双边 short 时 Put/Call wings 分别存在且足量；
- collateral BTC 下跌时 USD NAV 同步受损；
- volatile regime 不扩大 `new_risk_limit`；
- `simulate_portfolio` 超限或不可用时，新风险 fail closed，减仓仍可执行。

## 11. 手工复现证据清单

接手 Agent 应把以下已观察结果变成测试，而不是只把数字写进日志：

```text
# 固定 Perp 数量 bug
expired_short_put_contracts=0.300
opened_perp_btc_equivalent=1.000

# 多重 Call 超过 synthetic lot
perp_takeover_btc=1.000
aggregate_short_call_contracts=3.000

# 保护失败仍开 short
result_executed=False
tail_position=0.0
short_position=-1.0
orders_attempted=BTC-25SEP26-60000-P,BTC-24JUL26-90000-P

# 延迟/周末到期漏记 payoff
engine_cumulative_pnl=0.010000000
economic_pnl_if_70000_settlement=-0.275714286
omitted_payoff=0.285714286

# span-lite 严重低估 crash payoff
span_lite_mm=0.046119
payoff_at_50pct_crash=0.800000
payoff_to_mm_multiple=17.3x

# exit policy 被当前 regime 门控
normal: remaining_legs=1, close_actions=0
volatile: remaining_legs=0, close_actions=1

# tail budget 被 balance 分支绕过
allocated_budget=0.500
tail_cost=0.800
tail_bought=True
pool_after=0.200
```

## 12. 费用、funding 与交易摩擦

不能继续使用单一固定费率覆盖全部事件。

截至本交接审查所依据的官方说明：

- BTC option trading fee：`MIN(0.0003 BTC, 12.5% × option price) × amount`；
- daily options 的 delivery fee 为 0；
- 其他 BTC/ETH options delivery fee 为 0.015%，并受 option value cap 约束；
- inverse Perpetual funding 根据 perpetual 与 index 的关系形成 8 小时 funding rate；交易所连续计算并计入 realized PnL，随后在 08:00 UTC 日结时转入 cash balance，不能在模型中固定为 0，也不应粗略理解为每 8 小时才产生一笔损益。

实现时不要把本交接文档里的费率永久硬编码为“永远正确”。费率应带 effective date 或由配置/交易所 metadata 提供；历史回测按事件日期选择规则。

特别注意：截至 2026-07-17，官方 Fees 页面已经公告 **2026-08-01 起启用新的自动费率等级**。标准账户 options 仍显示 3/3 bps 和 12.5% premium cap，但 futures/perpetual、VIP 条件、maker/taker 档位及 liquidation fee 等均有调整。接手 Agent 必须按交易日期和账户实际 fee tier 取费率，不能只复制当前常量。

回测和风险至少计入：

- option maker/taker fee 与 price cap；
- delivery fee；
- Perp trading fee；
- Perp funding；
- bid/ask spread；
- size-dependent slippage；
- 部分成交和未成交风险。

## 13. 运维与安全边界

- 修复期保持 `dry_run: true`；
- 不连接主网执行写操作；
- 单元/集成测试优先使用 fake REST；
- 若需要交易所验证，先用 Deribit testnet，并由用户明确授权凭据和操作范围；
- 日志不得输出 API secret；
- 所有 live mutation 需要 idempotency/rebalance id；
- exchange time drift 必须在决策前同步/校验；
- 无法确认 protection、positions、PM 或 available funds 时，对新增风险 fail closed；
- 对平仓/降风险操作提供独立通道，避免 fail-closed 变成“无法减仓”。

## 14. 每阶段统一验证命令

优先使用项目虚拟环境：

```bash
.venv/bin/python -m pytest
.venv/bin/ruff check .
git diff --check
git status --short
```

修改具体模块后先跑窄测试，再跑全套。例如：

```bash
.venv/bin/python -m pytest tests/test_live_execution.py -q
.venv/bin/python -m pytest tests/test_expiry_settlement.py -q
.venv/bin/python -m pytest tests/test_quantity_conservation.py -q
```

若新文件尚未创建，先添加对应测试，不要把“不存在”误报为通过。

每次声称完成一个 Phase 时，报告：

- 实际运行的命令；
- 退出码与测试数量；
- 仍未解决的风险；
- 当前 `git status --short`；
- 哪些 diff 是接手前已有、哪些是本阶段新增。

## 15. 需要用户最终确认但不阻塞 P0 测试建设的决策

以下建议可先作为默认假设写进测试；若产品负责人另有决定，再显式修改配置和文档：

1. 产品继续使用 Deribit BTC inverse options 与 BTC inverse Perpetual。
2. 策略目标同时优化和限制 BTC NAV、USD NAV，不只选一个 numeraire。
3. 默认禁止任何 uncovered short Call。
4. 首版要求所有新 short Put 按数量有有效 long Put wing；不依赖固定百分比 offset。
5. volatile regime 冻结或降低新增 short gamma 风险，而不是扩大至 3×。
6. 先保留 legacy `wheel` 文件/API 名称，内部语义和文档立即改正，之后单独做 rename migration。
7. 历史 delivery price 缺失时默认停止该段正式回测；只有 smoke test 可使用显式标注 proxy。

如果某个选择会显著改变策略风险或产生主网操作，必须停下来向用户确认，不能自行扩大授权。

## 16. 官方资料

实施过程中应重新查阅最新官方文档，确认费率和接口是否变化：

- Deribit Inverse Options：<https://support.deribit.com/hc/en-us/articles/31424939096093-Inverse-Options>
- Deribit Settlement：<https://support.deribit.com/hc/en-us/articles/29734325712413-Settlement>
- Deribit Portfolio Margin：<https://support.deribit.com/hc/en-us/articles/25944756247837-Portfolio-Margin>
- Deribit `private/simulate_portfolio`：<https://docs.deribit.com/api-reference/account-management/private-simulate_portfolio>
- Deribit Fees：<https://support.deribit.com/hc/en-us/articles/25944746248989-Fees>
- Deribit Inverse Perpetual：<https://support.deribit.com/hc/en-us/articles/31424954847133-Inverse-Perpetual>

## 17. 可直接复制给下一位 Agent 的执行提示

```text
你正在接手 /home/linus/Documents/crypto_options_trader。

先完整阅读 docs/AI_AGENT_HANDOFF.md：§0 是进度。Phase 0–6、审计优先批、历史数据包 / walk-forward、
§0.9–§0.16、§0.17 第十九轮（R18-1/R18-2 修复 + A7 文档对齐）、§0.18 P0–P3 四轮修复（47919ba/0d7e408/978ce3e/dba042b）已落地。
§19 中 A6、A10–A13 仍为 backlog；A7 已修；E1 force-reduce 时序半边已修（§0.18）；
backtest-engine-deep 维度已跑（0 新发现，已覆盖）。
再执行 git status --short、git diff --stat、git diff --check。严禁 reset/checkout 覆盖用户修改。

优先：A6/A10–A13 → 可选 live event-sourcing。
不要连接主网，保持 `dry_run: true`。不要把 synthetic / smoke walk-forward 当作收益结论。
每阶段跑全量 pytest、ruff、git diff --check。
```

## 18. 最终完成定义

只有同时满足以下条件，才可以声称这次架构纠偏完成：

- 产品叙事不再把 cash-settled inverse options 当成实物 Wheel；
- Put → Perp → Call 全链路按实际合约数量守恒；
- 所有 short exposure 都有可验证的 matched cover/wing；
- mandatory hedge 的失败不会留下新裸仓；
- 08:00 UTC、周末、迟到数据和重启情况下均正确且幂等结算；
- live state 来自真实 fill/fee/settlement/funding event；
- 风险检查使用组合场景重估，并校验 IM、MM、available funds 和双计价 shock loss；
- volatile regime 不再机械放大新增风险；
- fees、funding、spread、slippage 和 partial fill 进入回测；
- historical walk-forward 结果与 BTC/USD benchmark 一起报告；
- 全套自动测试与 lint 通过，且没有破坏接手前的用户修改。

在这些条件满足前，项目可以继续作为研究和 dry-run 原型，但不应被描述为已验证、可安全主网运行的交易系统。

---

## 19. 第八轮深度审计残留缺陷（2026-07-17，未改代码）

> 本节是 §0.6 的完整证据版。**本轮只审查、不改代码**，工作区保持 clean。下一位 Agent 修复时请遵循 §9 的阶段纪律：先加 characterization/regression 测试（现状能过、修完即红），再改实现，每阶段跑全量 `pytest` + `ruff` + `git diff --check`。

**方法**：7 维度对抗式审计工作流（financial-math / state-machine-conservation / live-execution-safety / accounting-ledger / edge-numerics-data / api-config-io / test-coverage-gaps），每条 finding 由 3 个独立 verifier 带不同视角（correctness / conservation-blast-radius / reproduction）尝试反驳；保留非多数反驳者，并区分 confirmed / plausible。工作流中途被账户级 429 限流打断，已从 journal 恢复 22 个 agent 结果；另起 2 个专项 agent（会计账本、测试覆盖）补全被掐断的维度。所有 High/Critical 均由「工作流 verifier + 专项 agent + 主审独立 trace」三方交叉确认，Critical/部分 High 已用脚本跑出实数复现。

**与 §6/§7 的关系**：§6 的 P0-2（数量守恒）、P0-3（执行依赖）、P0-4（到期时间）、P0-5（真实成交状态）在 Phase 0–6 已落地脚手架（lot 模型、Phase A/B/C/D barrier、`expiration_timestamp`、双计价）。下面 A1–A13 是**这些已实现系统里的残留边界缺陷**，不是新需求。

### 19.1 Critical

#### A1：备兑 Call 在 rally 中 ITM 结算后留下「幽灵 lot」→ 静默裸卖 Call

**涉及位置**

- `strategy/lots.py:81-104`（`open_synthetic_btc` / `call_cover_capacity_btc`：只要有非 closed lot 就 `sum(lot.remaining/unmatched)`，**完全忽略 `perp_contracts`**）
- `strategy/wheel.py:261-283`（`_settle_expired_legs` 的 `call_close_btc > 0 and pre_perp > 0` 分支）
- 根因：`models/perp.py:48-59` 的 `contracts_for_btc_exposure` / `btc_exposure_from_contracts` 均 `∝ spot`，而 lot 以**固定 BTC** 记账。

**已复现行为**（agent 脚本跑出）

```text
# Put 在 90k 结算 ITM（1 contract）
perp_contracts=9000   lot1.remaining_synthetic_btc=1.0   matched=0
# 开备兑 Call；BTC 涨到 130k，Call 结算 ITM
open_btc = btc_exposure_from_contracts(9000, 130000) = 0.6923   # inverse perp BTC 敞口随 spot 上涨而缩小
close_btc = min(call_close_btc=1.0, open_btc=0.6923) = 0.6923
reduce_lots_on_itm_call(lots, 0.6923) → lot1.remaining = 0.3077, status="partially_closed"
perp_delta = -contracts_for_btc_exposure(130000, 0.6923) = -9000
st.perp_contracts = max(0, 9000 - 9000) = 0.0   # perp 已全平！
# 但 lot1 仍 open，remaining=0.3077
call_cover_capacity_btc(...) = sum(lot.unmatched_btc) = 0.3077   # 忽略 perp=0
```

后果：再开一笔 Put takeover → 新 lot2 + perp2；下次卖备兑 Call 时 capacity = `lot1.remaining(0.31) + lot2`，**真实 perp 只够 lot2** → 多卖的 0.31 BTC Call 无现货背书 = 裸空。Put/Call 结算之间 BTC 上涨在真实周级战役里极常见。

**修改要求**

- `reduce_lots_on_itm_call` 后若 `st.perp_contracts <= eps`，把所有 open lot 强制 `closed`（`remaining/matched=0`）；或
- lot 改为按 **contracts** 记账、随 spot 重算 BTC 等价；或
- `call_cover_capacity_btc` / `open_synthetic_btc` 即使有 lot 也必须与 `btc_exposure_from_contracts(perp_contracts, spot)` 取 `min`（以实际 perp 为硬上限）。

### 19.2 High

#### A2：`_force_reduce_margin` 强平备兑 Call 时不释放 lot allocation

**涉及位置**：`strategy/tail_engine/manager.py` 的 `_force_reduce_margin`（原 `step3_substrat.py:204`，行号已迁移；`st.shorts = [s for s in st.shorts if s is not leg]` 直接重赋值）；对比 `strategy/wheel.py:177-181`（`_remove_leg` 对 C 腿调 `release_call_cover`）。

**已复现行为**：`_trim_wind_legs`(381) / `_check_daily_take_profit`(446) / `_rollback_rejected_opens`(630) 关 Call 都正确走 `_remove_leg`/`release_call_cover`；唯独强平路径直接重赋值，**不释放 `matched_short_call_btc`**。结果该 lot 的 `unmatched_btc` 永久偏小 → 未来备兑 Call 容量被永久卡死（并掩盖 A1）。strict 模式下 MM 越过开仓限额且持备兑 Call 时即可触发。

**修改要求**：强平路径改调 `_remove_leg(st, leg)`（或对 C 腿补 `release_call_cover(st.lots, leg.contracts * OPTION_CONTRACT_SIZE_BTC)`），与其它关仓路径对称。

#### A3：被拒绝的 SELL_TAIL / BUY_TAIL 不回滚 → 幽灵权利金 + 策略/exec 状态分裂

**涉及位置**（原 `step3_substrat.py` 行号已迁移，P3 重构后各函数分布如下）：`strategy/tail_engine/manager.py` 的 `_rollback_rejected_opens`（原 `:619-621`，仅处理 `SELL_TO_OPEN_OPTION`）与 `_atomic_tail_decisions`（原 `:592-597`，只翻 flag，不回滚 premium）；`strategy/tail_engine/lifecycle.py:21` 的 `_sell_tail`（原 `:274-275`，在风控前 `credit`；dba042b 起从 `state.py` 迁至 `lifecycle.py`）；`strategy/tail_engine/lifecycle.py` 的 `_buy_required_tail`（原 `:465-468`，在风控前 `debit/force_debit`）；`strategy/intents.py:35-36`（`sell_tail` 被判为 opening-risk）。

**已复现行为**（会计 agent 端到端脚本）

```text
# 持旧尾 BTC-260720-70000-P，pool=0.05；近到期 roll 触发
_manage_tail: sell_tail credit +0.004, buy_tail debit -0.003 → pool=0.051, 策略 tail=新腿 BTC-260918-60000-P
# _execute_strategy_target, strict, mm_pct=0.99 > mm_limit=0.10
  sell_tail(旧腿)   → rejected_mm_limit
  buy_tail(新腿)    → rejected_tail_roll_not_atomic
# rollback 后：
  pool = 0.051   （应回 0.05；sell_tail/buy_tail 的 premium 变动均未回滚）
  exec_book = {'BTC-260720-70000-P': 1.0}   （旧尾仍在）
  策略认为 tail = BTC-260918-60000-P        （未买到的新尾）
```

后果：premium 池被系统性错记（净额 = `old_value − cost`，一般非零；衰减近到期腿滚成新鲜 60 日腿时 `cost ≫ old_value` → 池被低估），且策略状态与持仓账本分裂、次日 cascading。

**修改要求**：把 tail 的 premium/状态变动**延后到风控通过后**再 apply；或扩展 `_rollback_rejected_opens` 覆盖 `SELL_TAIL`/`BUY_TAIL`（回滚 credit/debit + 恢复 tail 状态）。

#### A4：缺当日快照回退旧快照，但不重打 timestamp → DTE / hours_to_expiry 错算

**涉及位置**：`strategy/tail_engine/orchestrator.py`（`simulate_wheel_with_tail` 的快照回退，原 `step3_substrat.py:783-790`，行号已迁移；`snap = prior[-1] if prior else snapshots[0]`，复用旧 `OptionChainSnapshot` 对象，修复后经 `_restamp_snapshot` 重打时间戳）；`models/symbols.py:77-99`（`OptionQuote.dte` / `hours_to_expiry` 从 `self.timestamp` 计算）；`strategy/calendar.py:67-76`（`_drop_near_expiry` 用 `hours_to_expiry`）。

**已复现行为**：某日 D 缺快照 → 回退到 D-3 快照，quotes 的 `timestamp` 仍是 D-3。`_drop_near_expiry` 与 tenor 选择按 D-3 评估到期距离：实际距交割 ≤ cutoff 的合约被判为「还有时间」→ **可能开进已进入交割窗口/已到期的合约**；DTE 选择也会选错期限。（reachability：主要 deribit `append_history` 研究/回测路径；live 单日有当日快照不触发。）

**修改要求**：fallback 时对复用快照的 quotes 用当日 decision timestamp 重新打戳（`replace(timestamp=...)` 并重算 `expiration_timestamp` 语义），或在选合约时显式传入当日 valuation date、不依赖 quote 自带 timestamp。

#### A5：Phase B 强制套保成交回报缺 `filled_amount` 时被当成全部成交 → 屏障失效

**涉及位置**：`deribit/executor.py:472`（`filled_amount = float(filled.get("filled_amount", order.amount) or 0.0)`）；屏障判定 `:474`（`if order.phase == "B" and filled_amount + 1e-9 < order.amount`）。

**已复现行为**：Deribit 成交回报若省略 `filled_amount`，默认取**请求数量** `order.amount` → `order.amount + 1e-9 < order.amount` 为 False → 部分成交屏障不触发 → dependent 短腿在**未足量套保**下放行。安全屏障的默认方向反了。

**修改要求**：缺失 `filled_amount` 时默认 `0.0`（视为未成交 → 阻断），而非 `order.amount`；或显式区分「字段缺失」与「字段为 0」并对前者 fail-closed。

### 19.3 Medium

#### A6：实盘发送分数张期权数量（perp 取整、option 不取整）— **executor 半边已修**（`47919ba`，见 §0.18.2）

**涉及位置**：~~`deribit/executor.py:188`（`amount = abs(order_delta)`，无取整）~~ → **已量化**：`_order_plan` 按逐合约 `amount_step`/`quantity_increment` 向下取整（`deribit/executor.py:262-284`，`_instrument_rules`/`_round_amount_down`，P0 回归测试现位于 `tests/test_build_order_decomposed.py` 的 QuantizeAmountTest + AmountStepEndToEndTest）。对比 `deribit/perp.py:62-63`（perp `round`）。IV 档位（0.25/0.5×）、下跌分批（0.8×）会产生 0.5 张目标（`tests/test_wheel_strategy.py::test_iv_sizing_allows_fractional_contract_target` 断言 0.5）。**剩余半边**：sizing 层把 `min_contracts`（`models/margin.py:40`，默认 0.1）与交易所整张/步长约束统一，避免目标本身带不可成交粒度。

#### A7：`reduce_mm_pct_for` / `emergency_reduce_limit` — **已修**（§0.17 文档对齐）

> 原第八轮描述「定义但从不调用」已过时。代码现状：`portfolio_margin_btc(limit_kind="reduce")` 调用 `mc.reduce_mm_pct_for(regime)`（`strategy/wheel.py` 的 `portfolio_margin_btc`；本轮 grep 时位于 :182）；`_force_reduce_margin` 与 `_apply_margin_controls` 的强平判定用 reduce 档、开仓门控仍用 `new_risk`（`strategy/tail_engine/manager.py`；原 `step3_substrat.py` 的 `193-196,231-233,616-633` 行，行号已迁移，以函数名定位）。`emergency_reduce_limit` 旋钮生效。保留本节仅作历史记录。

~~**涉及位置**：`models/margin.py:50-52`（`reduce_mm_pct_for` 定义）、`:30`/`config/schema.py:63`（`emergency_reduce_limit` 默认 1.0）；`strategy/tail_engine/manager.py` 的 `_force_reduce_margin`（原 `step3_substrat.py:192`，行号已迁移；当时用 `portfolio_margin_btc` → `max_mm_pct_for`，即开仓限额）。grep 确认 `reduce_mm_pct_for` 在非测试代码**零调用**。后果：strict 模式下 MM 一越过开仓限额（calm 10% / volatile 5%）就强平，**无视更宽的 `emergency_reduce_limit` 容忍带** → 波动期过早止损变现 + 透支 premium 池；用户调 `emergency_reduce_limit` 完全不生效。**修改要求**：force-reduce 判定改用 `reduce_mm_pct_for`（或在 `_force_reduce_margin` 与开仓门控间明确两段阈值）。~~

#### A8：`rest._call` 对「无 result 的 200 JSON」返回 None → TypeError 逃过所有 `except RuntimeError`

**涉及位置**：`deribit/rest.py:186-197`（`return payload.get("result")` 可为 None）；`deribit/executor.py:87-98`（`get_positions` 迭代 None）、`:74-85`（`get_account_summary` 点取 None）。代理/captive portal 返回 `{"status":"ok"}` 时，迭代/点取 None 抛 `TypeError`/`AttributeError`，**不是 `RuntimeError`**，绕过 executor/live 路径所有 `except RuntimeError` 的 fail-closed 处理，直接崩到顶层 `except Exception`。**修改要求**：`_call` 在 `result` 为 None 且无 `error` 时显式 `raise TransientError`（或 `ApiError`），让既有处理统一接管。

#### A9：`_execute_strategy_target` 里 cursor/summary 在 rollback **之前**冻结 → 当日 journal 高估被拒权利金

**涉及位置**：`strategy/tail_engine/manager.py` 的 `_execute_strategy_target`（原 `step3_substrat.py:653-679`，行号已迁移；当时的顺序为 cursor 推进 → summary 冻结 → `sync_pool_from_summary` → `_rollback_rejected_opens` 的 `force_debit` 在**之后**，修复后已前置回滚）；`accounting/premium.py:42-49`（`sync_pool_from_summary` warn-then-overwrite，每天只跑一次）。

**已复现行为**（会计 agent 脚本）：拒掉一笔 0.016 的 `sell_to_open` 后，`state.premium.balance_btc == 0.0`（内存池正确，现有测试就断言到这），但 `result.premium_summary.balance_btc == 0.016`、`PremiumSummary.from_ledger(ledger) == 0.016`、journal 记 `premium_pool = 0.016`。回滚的 `force_debit` 正好追加在 cursor 索引上，当天不回放进主账本、也不计入返回 summary，要等次日 `_record_new_premium_events` 补；`sync_pool_from_summary` 当天不再重跑故告警不响。次日自愈——**除非这是最后一个模拟日**，则 `strategy_ledger.csv` / `wheel_journal.json` 永久高估。比 A3 更广：**连正常回滚的 `SELL_TO_OPEN_OPTION` 也受影响**。

**修改要求**：把 `_rollback_rejected_opens` 移到 cursor 推进 + `sync_pool_from_summary` **之前**（先回滚、再快照）。此改与 A3 同源，可一并修。

### 19.4 Low

- **A10** `deribit/perp.py:152`：默认 `perp_order_type: market` 单 + 读超时，`reconcile_after_transient` 扫 open-order 簿找不到秒成的 market 单 → 把成功成交误报成 partial。建议 market 单超时后改用 `get_position` 对账而非 open-order 扫描。
- **A11** `run_trade.py:140-163`：空 `order_id` 时用复合键 `(instrument, action, filled_amount, average_price)` 去重；两笔同合约/同向/同量/同价的真实成交（`get_order_state` 未返回 id 的场景）会被合并 → `_option_cashflow` 少计。建议复合键加入日期/seq，或对空 id 强制要求补查。
- **A12** `deribit/rest.py:109`：`max_drift_seconds=60.0` 恰等于 Deribit 签名 60s 拒绝窗口；漂移在 `(60−RTT, 60]` 会过预检但首笔签名被拒。建议阈值收紧到 `< 60`（如 30s）留出 RTT 余量。
- **A13** `step1_data.py:144`：`pickle.load(CACHE_PATH)` 对本地 cache 反序列化；文件被篡改/同步进程写入恶意 pickle 时 RCE（本地信任边界）。研究原型可接受，正式部署建议改 JSON 或加签名校验。

### 19.5 已驳回的怀疑（验证机制有效，勿重复调研）

- **「perp 仓位被读小 10×」**：`deribit/perp.py:38-39` 的 `contracts_from_usd_size(size, spec)` 正确。Deribit inverse 永续 `private/get_position` 的 `size` 本就是 USD/base 单位，`/contract_size_usd` 得张数无误（2 个 verifier + 官方文档确认）。
- **「perp 用错参数名 `contracts`」**：Deribit `private/buy|sell` 的 `amount` 与 `contracts` **官方可互换**（至少给一个；见 <https://docs.deribit.com/api-reference/trading/private-buy>）。options 用 `amount`、perp 用 `contracts` 都对。
- **「premium_cursor 越界/漏记」**：`PremiumPool.ledger` 只追加、从不收缩/clear，cursor 单调，排除。
- **「回测 MTM + rebalance NAV 双计」**：`backtest/engine.py` 事件序（settle→option MTM→perp MTM→funding→rebalance）正确；settle 先清零使 MTM 跳过；`NAV = cash + option_value`（perp 价值全经每日 MTM/funding 落进 cash）逐日 trace 一致，排除。`_is_expiry` 费率豁免（`engine.py:380`）在默认 `decision_hour_utc=9 ≥ 08:00` 下是死代码，仅 `decision_hour_utc < 8` 误配时触发（边界估值/费率问题，非双计）。

### 19.6 根因主题（5 条）

1. **inverse perp 的 BTC↔张数漂移破坏 lot 守恒**——lot 固定 BTC、perp 是张数，spot 一动就脱钩（A1，最深）。
2. **风控前就改状态，但回滚只覆盖一种 action**——所有「先 mutate 后审批」路径里，只有 `SELL_TO_OPEN_OPTION` 有回滚（A2、A3）。
3. **premium 快照在 mutation/rollback 之前冻结**——cursor/summary 早于回滚（A9），与主题 2 同源。
4. **实盘安全路径用乐观默认**——`filled_amount→满`、分数张不取整（A5、A6）。
5. **把 timestamp 当正确性输入，却复用陈旧快照**（A4）。

### 19.7 本轮回归测试清单（现状零覆盖，修完即红）

- **A1**：Put 在 spot₁ 结算 ITM → 开备兑 Call → spot₂ > spot₁ 时 Call 结算 ITM → 断言 `perp_contracts == 0` 当且仅当所有 lot `status == "closed"`；`call_cover_capacity_btc == 0`。
- **A2**：strict + MM 超限 + 持备兑 Call（lot.matched>0）→ 触发 `_force_reduce_margin` → 断言该 lot `matched_short_call_btc == 0`、`call_cover_capacity_btc` 恢复。
- **A3**：tail 近到期 roll + strict + MM 超限 → 断言 pool 回到 roll 前、`exec_book` 与策略 `tail` 一致（均持旧尾）。
- **A4**：构造缺当日快照的 cache → 断言 `_drop_near_expiry` / tenor 选择按**当日** decision timestamp 评估。
- **A5**：Phase B 成交回报省略 `filled_amount` → 断言 `hedge_barrier_ok == False`、dependent short 被阻断、`blocked_dependents` 记录。
- **A6**：目标 0.5 张 option → 断言 executor 发送的 `amount` 为整张（或被 min_amount 拒绝）。
- **A7**：构造 MM 介于 `new_risk_limit` 与 `emergency_reduce_limit` 之间 → 断言 strict 模式**不**强平；并把 `emergency_reduce_limit` 调小后断言强平触发（证明旋钮生效）。
- **A8**：fake REST 返回 `{"status":"ok"}`（无 result/error）→ 断言 `get_positions` 抛 `TransientError/ApiError`（RuntimeError 子类），而非裸 `TypeError`。
- **A9**：拒掉 `sell_to_open` 后 → 断言 `result.premium_summary.balance_btc == st.premium.balance_btc == PremiumSummary.from_ledger(ledger).balance_btc`（三者一致）；末日持久化产物同。

### 0.21 第二十四轮（2026-10-17）：实盘执行路径 4 项缺陷修复（红-绿回归）

> 4 项均先写回归测试在旧代码上复现（红）再修（绿）；未触碰 `config/default.yaml` 数值，未 commit。异常类型契约保持：`OrderNotConfirmed` / `PerpExecutionError` 均为 `RuntimeError` 子类，旧 `except RuntimeError` 调用方不受影响。

- **缺陷 1（高）保证金闸门"净减仓放行"可被绕过**（`run_trade/margin_gate.py::_projected_margin_allowed`）：`reduces_risk` 改为遍历 `set(current) | set(target)`——目标新开的合约（不在 current 中）目标必须为 0；同号且 `|target|≤|current|` 才算不增风险，跨零反手不算；多头期权（`current>0` 且非 `PERP_COL`）的减少不算降风险（拆保护翼、MM 上升），Perp 多空减仓仍放行；纯减短腿/减 Perp 的既有放行行为保留。
  新增测试（`tests/test_margin_gate_divergence.py::ReduceOnlyMarginGateTest`）：`test_new_symbol_in_target_blocks_reduction_bypass`、`test_long_option_reduction_is_not_risk_reduction`、`test_zero_crossing_reversal_is_not_reduction`、`test_perp_reduction_still_allowed_over_limit`、`test_unchanged_long_wing_does_not_block_short_reduction`。
- **缺陷 2（高）成交后异常导致状态完全不落盘**（`run_trade/executor.py::_execute_live_target`）：下单阶段 try 改为 `except Exception`（KeyboardInterrupt/SystemExit 是 BaseException 不吞），任何异常都落 partial（含已收集 fills）后返回 1，日志写异常类型；match 通过后 reconcile/commit 阶段包进第二个 try，异常时仍以 `status="partial"`、`commit_strategy=False` 落盘 fills 与 confirmed 仓位（`_persist_live_state` 内部 `_prepare_fill_state` 按 order_id 去重，重复传同一批 fills 安全）。
  新增测试（`tests/test_live_state_reconciliation.py::ExecutionExceptionDurabilityTest`，LiveExecutionState.load/save 重定向到 tmp 目录做真实磁盘 round-trip）：`test_order_phase_keyerror_still_persists_partial`、`test_order_phase_keyerror_keeps_collected_fills`、`test_reconcile_failure_after_match_still_persists_fills`、`test_mid_rebalance_exception_recovers_fills_from_plan`（复核补漏：`execute_rebalance` 中途抛出时，已成交腿从原地写入的 `option_plan.confirmed_orders` 取回落盘）。
- **缺陷 3（中）订单直接 cancelled/rejected 时丢失部分成交**（`execution/orders.py::wait_for_order_fill`）：初始响应与轮询两处终态判定统一走 `_terminal_failure`——`filled_amount>0` 抛 `OrderNotConfirmed(partial_fill={order_id, order_state, filled_amount, average_price})`（字段格式与 `_capture_partial_fill` 一致），由 `deribit/executor.py::_handle_not_confirmed` 记录部分成交并 SKIP（Phase B 仍拉下屏障）；零成交维持普通 RuntimeError。
  新增测试：`tests/test_deribit_execution.py::DeribitExecutionTest` 的 `test_immediate_cancel_with_partial_fill_raises_not_confirmed`、`test_immediate_cancel_zero_fill_keeps_plain_runtime_error`、`test_poll_cancel_with_partial_fill_raises_not_confirmed`；`tests/test_executor_settlement_paths.py::PartialFillOnDirectCancelTest::test_cancelled_with_partial_fill_recorded_and_hedge_barrier_pulled`。
- **缺陷 4（中）Perp 多步调仓失败丢失前序步骤成交**（`deribit/perp.py`）：新增 `PerpExecutionError(RuntimeError)`（属性 `confirmed_orders: list[dict]`）；`execute_plan` 失败路径（反转补偿、已取消挂单、裸 re-raise、成交后仓位不一致）全部携带已成交订单；`_execute_live_target` 异常分支把这些订单经 `_perp_fill_records` 并入 fills/order_ids 再落 partial。
  新增测试：`tests/test_p1_execution_path.py::PerpFailureCarriesConfirmedOrdersTest` 的 `test_reversal_failure_carries_prior_step_orders`、`test_non_recovery_failure_carries_prior_step_orders`、`test_position_mismatch_carries_all_orders`；`tests/test_live_execution.py::LiveExecutionTest::test_live_perp_step_failure_keeps_prior_step_fills`。

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 376 passed（基线 359 + 新增 17）, 87.95%
```

### 0.22 第二十五轮（2026-12-07）：全项目硬伤审查 10 项修复

> 起因：用户要求「看看整个项目有什么硬伤」→ 报告 10 项 → 「请全部都修复」。每项先定位根因再改；行为变更均配回归测试，测试改写处保留旧语义的复现开关（如 `crash_min_shock = crash_max_shock = 0.9`）。**改动了 `config/default.yaml` 的风险预算数值**（见 #1），未 commit。

- **#1（致命）风险模型使策略在默认配置下零交易**（`models/margin.py`）：固定 −90% 计价点 + 未覆盖 floor `K/S_min` 让 1 张 7 天 25Δ 裸卖 Put 计 ~9.4 BTC，对 10% 预算永远开不出仓（90 天合成回测 0 笔）。改为**持有期崩盘深度** `clamp(1−exp(−k·σ·√T), 0.30, 0.90)`（`k=5`、`σ=max(80%, 腿 IV)`、`T`=短腿剩余期限；7 天 ≈ −42.5%），新增 `crash_shock_pct` / `rally_shock_pct` / `stress_spot_shocks` / `crash_floor_spot`，删除 `DEFAULT_SPOT_SHOCKS`；floor 未覆盖腿改真实负债 `(K−S_min)/S_min`；`leg_notional_pct`（每腿名义 = 权益 × 1.0）取代绝对张数；预算改为**压力损失预算** calm 0.35 / volatile 0.20 / emergency 0.75。实盘闸门（`run_trade/margin_gate.py`）拆成两道独立检查：压力损失 ≤ max(new_risk, emergency)，交易所 `simulate_portfolio` MM ≤ 新键 `exchange_mm_limit`（0.50）；`portfolio_mm_btc` 被 `portfolio_risk_btc → PortfolioRisk(stress_btc, exchange_mm_btc)` 取代（旧版按分歧取 max 合成两个不同量纲的数，交易所数字从未参与决策），`pm_divergence_tolerance` 降为 legacy（parity 测试 INTENTIONALLY_ABSENT）。ADR：`docs/design/deep-crash-margin-floor.md` D-6、`live-execution-path.md` D-5。
  测试：`tests/test_theory_fixes.py::DeepCrashMarginFloorTest`（重写：深度随期限/IV 单调、旧口径可复现、kink 定仓为最大可行张数、floor 接线）、`tests/test_margin_floor_decomposed.py`（真实负债、OTM 计价点为 0）、`tests/test_margin_gate_divergence.py::MarginGateTwoChecksTest`、`tests/test_margin_model_invariants.py::PMSemanticsTest`。
- **#2 测试从不覆盖默认运行点**：新增 `tests/test_default_operating_point.py`——不覆盖任何风控参数，3 条合成路径上断言卖出短腿、买入尾部、收到权利金、每日压力 ≤ 紧急线、定仓权益随 NAV 变化。该测试**发现了新缺陷**：Put 行权后的裸 perp 在续跌中压力升到 ~100% 权益，而 force-reduce 只会买回短期权。修复：`strategy/tail_engine/manager.py::_force_reduce_perp`（strict 下短腿买光仍超线 → 二分保留张数，只平超出部分，lot 同步缩减；`PERP_REBALANCE` 非开仓风险）。ADR D-7。测试：`tests/test_short_vol_risk_invariants.py::ForceReducePerpTest`；`tests/test_call_cover_capacity.py::AuditResidualA2Test` 断言改为「容量 == 剩余 perp 全部敞口」（1% 紧急线下 perp 也会被缩减）。
- **#3 无 edge 证据**：合成生成器（`step1_data.py`）改 Student-t + 负跳跃（漂移补偿为鞅）、显式 `vrp` 参数、Put 偏斜 + 期限结构、按到期分档的 ±3σ√T 行权价网格（seed 42 平均 198 → 568 合约/日）；walk-forward（`backtest/walk_forward.py`）用 train+test 历史算因子与趋势回看、只在 test 段决策（`simulate_wheel_with_tail(price_history=...)`）；README 明确合成结果是 smoke test、收益结论只能来自历史期权链数据包。测试：`tests/test_historical_and_walk_forward.py::WalkForwardTest::test_fold_factors_are_warmed_up_by_train_window`。
- **#4 REST 错误分类是死代码**（`deribit/rest.py`）：实测 Deribit 对 JSON-RPC 业务错误返回 HTTP 400 + body，旧代码只看状态码 → 鉴权/限流/资金不足全部丢成 "HTTP 400"。新增 `_rpc_error_from_response` / `_rpc_exception`，4xx 先解析 body 错误码；10028/10040/10041/10047 归 `TransientError`。测试：`tests/test_p1_execution_path.py::Http400RpcErrorTest`。
- **#5 撤单-成交竞态丢成交**（`execution/orders.py`）：超时撤单恰逢成交时 cancel 报错，旧代码按硬失败抛出、成交不入账。`_try_cancel` 撤单失败先 `get_order_state` 复查，终态按成交/终态处理。测试：`tests/test_deribit_execution.py::CancelFillRaceTest`。
- **#6 无运行时刻守卫 + 实盘按 spot 结算**（`run_trade/executor.py`）：`decision_time_check` 让早于「决策日 + decision_hour_utc」的 `--execute` 拒绝执行；step1 拉 `public/get_delivery_prices`，`models/option_math.py::resolve_settlement_price` 支持 `{到期日: 交割价}` 映射并**逐腿按自身到期日**取价（wheel 短腿与 tail 翼）；已到期腿缺价时 `--execute` fail-closed。测试：`tests/test_live_state_reconciliation.py::DecisionTimeAndDeliveryTest`。ADR D-6。
- **#7 IV 噪声 / 历史不足 / cache 共用**：`data/factors.py::atm_iv_from_snapshot` 改 30 天常数期限（总方差插值，`factor.iv_tenor_days`）；deribit 源回填 `data.history_backfill_days`（120）天交割价（价格历史）与 DVOL（`data/deribit_history.py::fetch_dvol_history`），`factor.iv_rank_source: auto` 时整条 rank 序列用 DVOL（不拼接两种口径）；实盘 cache 改 `config/paths.py::LIVE_CACHE_PATH`（`cache_path_for(cfg)`）。公共接口响应形状 2026-12 实测。测试：`tests/test_iv_history.py`。
- **#8 冷启动执行假想历史终态**：`_resolve_cold_start` 以交易所实际仓位为起点（空仓 → 空状态；adopt 后 → `execution/strategy_state.py::strategy_from_positions` 重建），与 committed 路径共用 `_propose_single_day`；不可表示的仓位直接拒绝；执行路径不再 import `run_step3`。测试：`tests/test_live_state_reconciliation.py` 的 `test_cold_start_*`。ADR D-7。
- **#9 `dynamic_equity_btc` 从未写入**：`backtest/engine.py::NavTracker` 复用引擎四阶段与 step3 同步记账，`simulate_wheel_with_tail(track_nav=True)` 每日把决策前 NAV 作为 `propose_live_day(sizing_equity_btc=...)`；mark 计算抽为 `backtest/research/backtest.py::snapshot_marks` 两遍共用。测试：`tests/test_nav_tracker.py`（step3 定仓权益与 step4 调仓前 NAV 逐日一致到 1e-9）。
- **#10 实盘无监控、主网无确认**：`run_trade/cli.py::confirm_mainnet`（交互须键入 MAINNET，非交互须 `--yes-mainnet`）；`--monitor`（`run_trade/monitor.py::evaluate_monitor` 纯函数 + `run_monitor`），告警退出码 2；README 给出 cron 示例。测试：`tests/test_live_ops_guards.py`。ADR D-8。

默认配置合成 smoke（`run_all.py`，输出重定向到临时目录，未动 `output/`）：修复前 0 笔交易；修复后有卖 Put、买尾部、行权转 perp 全流程。seed 42 / 90 天路径 BTC 95,000 → 83,563（−12.0%），策略累计 BTC 计 −3.58%、USD 计 −15.18%，最大回撤 BTC −6.92%（买入持有 USD CAGR −40.9% 为年化值）——仅为 smoke，不作收益结论。

遗留 / 有意未做：
- 告警后自动减仓（`--monitor` 只告警，处置留给人，理由见 live-execution-path.md D-8）；
- `stress_sigmas` / `stress_vol_floor` 是有历史锚点的风险偏好常数而非被证明的数字，需在真实历史期权链上做敏感性分析；
- 收益结论仍缺真实数据：需 Deribit 历史期权链（如 Tardis.dev 导出）→ `data.historical_path` → `run_walk_forward.py --bundle`；
- 尾部预算仍只来自权利金池（`tail.max_negative_premium_btc: 0.0`）——被行权后保护常因池为负而断档，现由 D-7 止损兜底而非保护兜底，是否允许有限透支需用户决策。

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 429 passed（基线 376 + 新增/改写 53）, 89.25%
```

### 0.23 第二十六轮（2026-12-08）：理论/数学审查 8 项修复——BTC 本位 Wheel

> 起因：用户问「整个项目的理论，算法，数学有没问题？」→ 报告 8 组问题 → 「策略都是以 BTC 本位的，全部修复」。改动横跨策略、风险模型、生成器、因子、回测、实盘状态与配置；**改动了 `config/default.yaml` 的 regime 阈值与新增键**（见 #3/#5/#6/#8），未 commit。

- **#1 合成生成器白送卖方 edge**（`step1_data.py`）：旧版收益是常波动 i.i.d.、IV = 过去实现波动 EWMA——IV 对未来波动零预测力（corr ≈ 0.007），高 IV 必然回落，「IV rank 高才卖」在合成世界里必赚，docstring「vrp=0 即无 edge」是错的。改为 GARCH(1,1)（α=0.10、β=0.87）+ 截尾标准化 t(3) 新息 + Poisson 负跳跃，漂移逐日精确补偿（截尾 t 的数值 MGF 表 + 跳跃解析 MGF，`_t_innovation_law`）；IV = √(365 × GARCH 预测的期限内平均方差 + 跳跃方差) × (1+vrp)（`simulate_garch_returns` / `expected_mean_variance`）；快照 09:00 UTC、期限按精确小时；盘口 = max(4%·mark, 2 tick)；结束日固定 `SYNTHETIC_END_DATE = 2026-01-01`。验证（1500 seed × 400 天、按 seed 聚类的标准误）：各 IV 分位档方差溢价都在误差内 ≈ 0，E[eʳ] = 0.99991 ± 0.00004。截尾 t 在 ±10 截断会丢 ~13% 方差（伪造溢价），已用大样本均值/方差重新标准化。t(3)+跳跃下池化残差约方差的 3%（重尾估计量噪声量级），测试以 5% 守门。**中间一度看到「高分位档 +0.037」的残差，是统计口径错误**（按 seed 先平均再平均，等权了观测数不同的 seed），改成池化均值 + 聚类 SE 后消失。微笑参数**未**按生成器校准（价外 edge 未知，已写入 docstring/README）。测试：`tests/test_theory_review_fixes.py::SyntheticGeneratorZeroEdgeTest`。
- **#2（核心）USD 式 Wheel 移植到 BTC 本位账户，风险结构反了**：裸 inverse Put 每张亏 `(K−S)/S` BTC（无界），行权后开多头 perp 是 2× BTC 杠杆，`basis_strike` 卖价下限是沉没成本规则、perp 多头无退出路径。改为 **BTC 本位 Wheel**（ADR `docs/design/btc-base-wheel.md` D-1–D-8）：
  - `strategy/lots.py` 重写：`UsdLot`（USD 计账，不随 spot 漂移）、`call_cover_capacity_btc`（权益 − USD/spot − 已卖 Call）、`put_cover_capacity_usd`、`uncovered_put_contracts`、`reduce_lots_usd`、`weighted_basis_usd`；删除 `SyntheticExposureLot` / `allocate_call_cover` / `release_call_cover` / `reduce_lots_on_itm_call` / `open_synthetic_lot`——覆盖由持仓现场推导，旧 allocate/release 守恒 bug 类在结构上消失；
  - `strategy/wheel.py`：相位 `CASH / SHORT_CALL / HOLD_USD / SHORT_PUT`（删 `LONG_PERP`），`sync_phase` 由持仓推导；候选按相位选侧，所有候选过 `_contracts_within_cover`；新增 `wheel.allow_naked_puts`（默认 false）；删 `_covered_call_below_basis`；
  - `strategy/wheel_lifecycle.py`：Call ITM → `_sell_btc_for_usd`（开 c·K USD 空 perp + lot），Put ITM → `_buy_back_btc_with_usd`（只花结算前持有的 USD，绝不开多头 perp）；先 Put 后 Call，结果与腿顺序无关。现金结算 + perp 转换 ≡ 实物交割（`PhysicalDeliveryEquivalenceTest` 按任意后续价格校验恒等式）；
  - `strategy/tail.py` / `tail_engine/*`：尾部按「以 BTC 计亏在哪侧」选——上涨风险（卖 Call、持 USD）→ C 翼，无界下跌（裸 Put、多 perp）→ P 翼；`force_hedge_on_short_put` 键名沿用、语义改为「有无界下跌风险」；
  - `models/margin.py`：delivery floor 计入 perp 在 S_min 的盈亏（与场景同一深度）；`size_short_leg` 改为对组合总压力精确二分（压力凸 → 可行集为区间），超 new_risk 但未超紧急线时上限 = 当前压力（只允许不增加最坏损失的腿——否则 USD 阶段空 perp 占满预算，有覆盖的 Put 卖不出去，Wheel 卡死）；删死代码 `_tail_contracts_used`；
  - `strategy/tail_engine/manager.py`：force-reduce 只买回「移除后压力确实下降」的腿；perp 缩减两种符号通用（空 perp 按 USD FIFO 消耗 lot）；**缩减空 perp 后买回失去 USD 覆盖的 Put**（`_buy_back_uncovered_puts`，部分买回，最低行权价起）——在写默认运行点不变量测试时推理出的漏洞；
  - `execution/strategy_state.py`：序列化 `UsdLot`；旧合成 BTC lot 记录丢弃并告警，相位由 `sync_phase` 重推（旧 `long_perp`）；冷启动 adopt 空 perp → USD + lot，多头 perp 拒绝；对账不再 release cover。
  测试：重写 `tests/test_wheel_settlement_phases.py`、`tests/test_call_cover_capacity.py`、`tests/test_quantity_conservation.py`，以及 `test_theory_fixes` / `test_short_vol_risk_invariants` / `test_live_state_reconciliation` / `test_sell_candidates_decomposed` / `test_wheel_strategy` / `test_expiry_settlement` / `test_wing_settlement` / `test_premium_pool*` / `test_walk_forward_overlap` 中依赖旧语义的用例（全币账户首腿改为备兑 Call）；`tests/test_default_operating_point.py` 新增出厂参数下的逐日不变量：从不持多头 perp、Put 全部有 USD 覆盖、Call ≤ 余币。
- **#3 regime 34–40% 天数是「急剧波动」**（`strategy/regime.py`、`data/factors.py`）：`iv_rank ≥ 0.65` 按构造 ~35% 触发，`|ret| ≥ 3%` 在 BTC 上约 1σ，20 日 rank 窗口只反映短期动量。改：`iv_rank_window` 60（min_periods = min(window, 20)）、`volatile_iv_rank` 0.95、新键 `volatile_move_sigmas` 2.5（|ret| ≥ 2.5 × 此前 20 日日波动，σ shift(1)）；`volatile_daily_move` 降为 legacy（显式配置时并入并告警，parity INTENTIONALLY_ABSENT）。合成路径实测 18–21%。测试：`RegimeSigmaRuleTest`、`DefaultOperatingPointTest::test_volatile_regime_is_a_minority_state`。
- **#4 同日来回交易**（seed 2026 / 2026-10-04：`_trim_wind_legs` 买回 Put 后 `_sell_drawdown_candidates` 又卖新 Put）：下跌分批卖 Put 先过 `_filter_by_trend`，被趋势挡住即不卖。
- **#5 成本偏乐观**：`backtest/engine.py::_trade_price` 冲击 = max(`option_slippage_pct` × mark, `option_slippage_ticks` × tick)（新键默认 1.0；tick 规则移到 `models/fees.py::option_tick_btc`，生成器共用）。funding 维持默认 0，文档注明对只持空 perp 的策略是保守假设。零成本测试配置补 `option_slippage_ticks: 0`。测试：`TickAwareSlippageTest`。
- **#6 historical 包 spot 时刻未定义（可前视）**：`data/historical.py::validate_spot_alignment`（偏差中位数 > `data.spot_alignment_median_tol` 1% 或任一日 > `spot_alignment_max_tol` 8% → `SpotAlignmentError`），step1 historical 加载与 `run_walk_forward.py` 入口调用；bundle 目录约定写明 `underlying_close` = 决策时刻指数价（08:00 交割价），不得用日 K 收盘（+15 小时）。测试：`SpotAlignmentTest`。
- **#7 细节**：`itm_put_mm_factor` 0.45 方向反了（价内风险更大却打折）→ 删除（schema 保留为 legacy，配置会告警，parity INTENTIONALLY_ABSENT）；`tail_loss_*` 实为 VaR → 字段注释改名口径，新增 `es_5_btc` / `es_1_btc` / `es_5_usd` / `worst_day_btc` / `skew_btc` / `calmar_btc`（`backtest/metrics.py`，step4 日志同步）；Student-t 无 MGF → 数值 MGF 表（#1）；合成 T 按整天 → 精确小时（#1）；`end=today` → 固定结束日（#1）。测试：`TailMetricsTest`。
- **#8 walk-forward 没有参数拟合**：`walk_forward.param_grid`（`{"section.key": [值...]}`，新 schema kind `grid`：只接受数值键、非空列表、逐值校验）+ `objective`（sharpe_btc / cagr_btc / total_return_btc / calmar_btc）；每折在 train 段逐组合跑、选最优再跑 test 段，`selected_params` 写入 metadata 与 `folds.csv` 的 `params` 列；网格为空时行为不变。测试：`WalkForwardParamGridTest`。

文档：新增 ADR `docs/design/btc-base-wheel.md`；`deep-crash-margin-floor.md` 标注 D-5 被取代、D-7 扩展、floor 计入 perp；README.md / README.zh.md / `docs/PROJECT_GUIDE.md`（§1–2、5.2、6、7.2、8、9、10.2–10.3、11、15）改为 BTC 本位叙事；本文件 §2.1 加取代说明。

默认配置合成 smoke（输出重定向到临时目录，未动 `output/`）：seed 42 / 90 天，累计收益 BTC +1.83% / USD +0.50%，最大回撤 BTC −3.45%，日收益 ES(5%) −0.86%、最差日 −3.26%、偏度 −6.81（负偏，正是卖波动该有的形状）；walk-forward（合成 140 天、4 折）跑通、spot 对齐校验通过。3 个 seed × 90 天里币 → USD 转换 0–1 次，Put 侧主要靠单元与不变量测试覆盖——仅为 smoke，不作收益结论。

遗留 / 有意未做：
- 收益结论仍缺真实数据：Deribit 历史期权链 → `data.historical_path` → `run_walk_forward.py --bundle`（可配 `param_grid`）；
- 生成器的微笑（skew/smile）未按 GARCH+跳跃过程校准，价外翼的定价偏差未知；
- 空 perp 的历史 funding 未接入（默认 0 = 对本策略保守，但极端负 funding 时期是成本）；
- USD 阶段以 BTC 计跑输上涨是 Wheel 的本质代价，未做额外对冲；
- 实盘若交易所已有旧设计遗留的**多头 perp**，冷启动会拒绝——需要人工先平仓或按新语义处理。

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 458 passed（429 + 新增/改写）, 89.09%
```

### 0.24 第二十七轮（2026-12-08）：TLA+ 形式化分析实盘执行与状态推进——F1–F7 修复

> 起因：用户要求「用 TLA+ 分析整个项目」。在 `specs/tla/` 建 4 个 TLC 模型，对现状代码穷举出 7 类反例（F1–F7），逐项修复并以 `FIX = TRUE` 变体穷举通过。中文报告（反例轨迹、修复规则、抽象边界、剩余风险）见 `specs/tla/README.md`。分支 `fix/tla-findings`（PR #2，叠在 PR #1 `fix/live-exec-safety` 之上；PR #1 合并后需把 PR #2 的 base 改为 `master`）。

模型：

| 模型 | 覆盖 | 关键性质 |
|------|------|----------|
| `RebalanceOrdering` | 单轮 A/B/C/D 下单顺序、降风险屏障、Perp 位置；旧 Wheel 与 BTC 本位 Wheel 两种风险度量 | `AtRestRiskBounded` / `TransientRiskBounded`（风险 ≤ max(起点, 目标)）、`HappyPathReachesTarget` |
| `OrderLifecycle` | 单腿订单 vs 异步交易所（成交 / 撤单竞态 / 响应丢失 / 迟到落地） | `NoOrphanOnReturn`、`FillsAccounted`、`FilledIsTrue` |
| `RunProtocol` | partial / 崩溃 / `--adopt-state` 下的跨日 strategy 推进 | `SoundBasis` |
| `AtomicSave` | `live_state.json` 原子替换在掉电下的耐久性 | `NeverLost`、`NoRollback` |

修复（每项一个提交，按依赖顺序）：

- **F2**（`e4e18ce`）规划期对冲依赖门同时移除 Phase C：尾部滚动时新保护不可执行，不得卖旧保护（`deribit/planner.py::_apply_hedge_dependency_gate`）。
- **F1**（`4c27bd0`）买回短腿（Phase A）失败 / 部分成交（新结果 `PARTIAL_BUYBACK`）/ 规划期被丢弃时同样拉下屏障，阻止 C、D；买回腿不受 `min_order_value` 约束（`deribit/executor.py::_execute_orders`）。
- **F3**（`19213b1`）Perp 改在期权腿之间执行：A → Perp 减仓 → B → Perp 加仓 → C → D（`execute_rebalance(phase_hooks=...)`，`run_trade/executor.py` 把 Perp 计划按 reduce_only 切成两个子计划）。
- **F4**（`b1e60dc`）committed strategy 与交易所仓位不一致时 execute 拒绝据以决策（同日 partial 重跑除外）；`adopt_live_state` 不一致则清空 strategy（`run_trade/session.py::strategy_book_matches`）。
- **F6**（`dbf1c14`）查挂单 / 撤单失败不再当作「无挂单」：新增 `execution/orders.py::OrderStateUnknown`（`RuntimeError` 子类），期权执行器一律 ABORTED（含 reduce_only 腿），Perp 执行器上抛、不做反转补偿。
- **F5**（`11fda01`）成交漏记：`_capture_partial_fill` 查询失败抛 `OrderStateUnknown`；提交超时后按 label + 时间窗（提交时刻 − 60 s）用 `fills_by_label` 清扫成交（`private/get_order_history_by_instrument`）。
- **F7**（`6e3ec0a`）macOS 上 `io_durability.durable_fsync` 用 `fcntl(F_FULLFSYNC)`，失败回退 `os.fsync`；`.bak` 也落盘。

testnet 确认（2026-12-08，`54bb88c`）：`fills_by_label` 依赖的订单历史字段在默认参数（count=20）下齐全——全部成交、部分成交后撤单都返回且清扫量与交易所一致；零成交撤单默认不返回（不影响清扫）；新到旧排序；提交后 0.2 秒内可见。代码无需改动。

代码审查（`/code-review high`，8 条，逐条核实后全部修复，每项一个提交）：

- `377eb0c` 按 label 清扫成交时剔除本轮已记录的订单：同量反转（-1 → +1）时 A 买回与 B 买入同 label，B 提交超时会把 A 的成交算成自己的 → 屏障不拉下、A 记两次；
- `e7b2af8` Perp 反转拆成两个子计划后，加仓子计划带 `reversal_open` 标记，开新仓失败仍走 `_recover_reversal` 同轮补偿（F3 拆分让 P1-7 补偿失效）；
- `d6c56da` Perp 步骤失败时把已落地的成交（撤单前部分成交 / 撤单竞态中成交 / 提交响应丢失但已成交）并入 `confirmed_orders`（`PerpExecutor._landed_fills`，与期权同一清扫机制）；清扫时间窗常数移到 `execution/orders.py::LABEL_SWEEP_SKEW_MS`，注释改正为时钟容差 30 s；
- `5f9ee57` 零成交的 cancelled 终态（MMP、撤单竞态中已被撤）改为不带成交的 `OrderNotConfirmed` → 跳过该腿，不再让开仓腿中止整轮；rejected 仍是硬失败（既有问题）；
- `40d28cc` 冷启动起点剔除已交割的期权：无凭据 `--plan` 以 adopt 记录的仓位为起点时不再报「不在当前期权链快照中」；
- `a3be247` 期权无单可下但 Perp 阶段失败时不再报「无需调仓」；
- `fba782b` `--monitor` 与 `--execute` 重叠：`execution.lock.live_execution_lock_age` 只探测锁，执行进行中把挂单 / 仓位不一致降为提示，持锁超 30 分钟告警（PR #1 的代码，在本分支修）。

模拟交易所端到端测试（2026-12-08，等待 testnet key 期间）：行情、合约、指数取自 testnet public 接口，private 接口（账户 / 下单 / 撤单 / 订单历史）本地模拟并持久化，按真实盘口逐档撮合，可注入一次性故障。已整理进仓库 `scripts/sim_exchange/`（见其 README、`docs/PROJECT_GUIDE.md` §14.5），离线模式由 `tests/test_sim_exchange.py` 在 CI 中运行（把 b676d08 / 377eb0c 的修复临时退回，对应场景报 BAD）。结果：
- CLI 全流程：`--execute`（空仓卖 8 张备兑日权 Call）→ `--status` → `--monitor` → 同日重跑（复用目标、不重复下单）均正常；
- 同日 partial 重跑：D 腿提交超时未落地 → partial、`--monitor` 退出码 2 → 重跑收敛为 confirmed，fills 只有一笔；
- 崩溃恢复：交易所多一笔未记录仓位 → `--execute` 拒绝、`--monitor` 告警 → `--adopt-state` 清空不一致的 strategy → `--execute` / `--monitor` 正常；
- 下单顺序脚本：交易所订单创建顺序为 A → Perp 平仓 → B → Perp 开仓 → C → D；Perp 加仓 hook 失败时 C/D 零提交、落 partial；
- 故障注入 8 个场景（期权 / Perp 响应丢失但已成交、未落地、部分成交、撤单竞态、同 label 反转、Perp 反转补偿）：每个场景核对 fills 与交易所订单逐笔一致、落盘仓位与交易所一致。首轮 7/8，发现 **Perp 反转补偿单的成交未记入 fills**（P1-7 原有缺陷，`e7b2af8` 重新启用补偿后暴露），`b676d08` 修复后 8/8。

观察（未改）：`--adopt-state` 把决策日写成当天、状态 confirmed，当天再 `--execute` 走「复用同日目标」，不做新决策（偏保守，避免崩溃当天重复下单）；这一天 strategy 为空，保证金闸门与 `--monitor` 的压力损失算不出（日志显示 0），只剩交易所 MM 检查。次日按实际仓位冷启动重建后恢复。（→ **已在 §0.26 修复**：`91f5f9e` 按实际仓位估算压力损失）

模型无需改动：各腿结果在 `RebalanceOrdering` 中本就非确定地取 skipped / hardfail，Perp 补偿后仍按失败处理；同轮 label 冲突超出单订单模型，已写进 `specs/tla/README.md` §5。修复后 `run_tlc.sh` 结果与修复前逐行一致。

验证证据：

```text
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 511 passed, 89.78%（审查修复前 492）
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # 通过
JAVA=... TLA2TOOLS=... specs/tla/run_tlc.sh                  # current 行为 F1–F6 全 FAIL、fixed 全 PASS；
                                                             # fixed/late landing FAIL、AtomicSave macOS FAIL（均为预期）
```

真实 testnet 端到端（2026-12-08，合并 PR #2 之后的 master 75e7764）：凭据只放在仓库外的 `~/.config/crypto-options-trader/testnet/`（`account.yaml` 权限 600，`testnet: true`），一律经包装脚本 `cot-testnet` 运行。包装脚本把配置目录指向那里、输出目录指向 `output/testnet/`，并清掉 `DERIBIT_API_KEY` / `SECRET` 环境变量，不碰 `output/live/`。
- `--account`、`--plan`、`--monitor` 在无本地状态时运行正常：有仓位但无状态 → 退出码 2，提示 `--adopt-state`；`--plan` 冷启动剔除当日已交割的期权；早于 09:00 UTC 时给出运行时刻警告。
- `drill`（`scripts.sim_exchange testnet-ordering`，真实下单）2/2 通过：交易所订单创建顺序为 A → Perp 平仓 → B → Perp 开仓 → C → D；Perp 加仓 hook 注入失败后，C、D 零提交，落 partial。跑完自动平仓，账户回到空仓。
- 09:01 UTC `--execute`：空仓冷启动，regime volatile，卖 84.8 张 `BTC-10DEC26-49000-C`（日权，DTE 2）限价 0.0115。6 秒内分 3 笔全部成交，状态 confirmed。`fills` 只有 1 条订单，84.8 张，VWAP 0.01195991，与交易所 `get_user_trades_by_instrument` 逐笔汇总一致。`actual_positions` 与交易所一致，strategy 的 `entry_mark` 取成交均价。
- `--status`：confirmed，阶段 `cash`。这是正确的，因为 `sync_phase` 只认周 Call，日权 Call 不改变阶段。`--monitor`：交易所 MM 7.4%、压力损失 20.0%，结论“正常”。
- 同日重跑 `--execute`：复用 12-08 已持久化的目标，没有下新单，`fills` 仍为 1 条。目标原始数量 84.87 张，量化后 84.8 张，与已有仓位相等，所以不补 0.1 张。
- 为了在真实盘口上覆盖部分成交，`scripts/sim_exchange/scenarios.py::partial_fill` 新增一个场景：买入量 = 执行器限价内卖盘总量 + 0.5 张，要求能吃到的部分成交、剩余超时撤单、落 partial、不留挂单。账本按交易所订单历史核对，所以模拟交易所和真实 testnet 通用。`drill` 在顺序和屏障通过后会接着跑这个场景；离线场景集现在是 11/11。另外 `pyproject.toml` 增加了 `pythonpath = ["."]`：PR #2 之后用 `uv run pytest` 入口跑时，`tests/test_sim_exchange.py` 导入 `scripts` 会失败，CI 用 `python -m pytest`，没有暴露这个问题。
- 2026-12-13 跨日闭环补测（12:14–12:19 UTC，已过 12-10 08:00 UTC 交割与当日 09:00 UTC 运行时刻守卫）：
  - `check` 确认账户已自然交割回空仓（BTC 权益 101.8248，非零仓位 0，挂单 0）；12-10 Deribit 交割价 48492.64 < 49000，`BTC-10DEC26-49000-C` OTM 作废。
  - 跨日前 `--monitor` 退出码 2（仅报「今日（2026-12-13）尚无成功决策：最近一次 2026-12-08」，`positions_match` 正确忽略已到期腿，交易所 MM 0.0%）；**观察（未改）**：`evaluate_monitor` 计算压力损失时直接遍历 `live_state.strategy.shorts`，未过滤已过交割时刻的腿，账户已空仓时仍显示压力损失 19.6%。
  - 空仓下连跑两轮 `cot-testnet drill` 均 3/3 通过并自动清回空仓（下单顺序 A → Perp 平仓 → B → Perp 开仓 → C → D、降风险屏障 C/D 零提交落 partial）：首轮 `partial_fill` 因 4 个候选合约当时卖盘深度 > 50 张而跳过；次轮选中 `BTC-16DEC26-46500-P` 下买单 50.4 张（`order_id 130982288850`），15 秒等待期内被 testnet 做市补满全成（`rc=0` / `confirmed`，`check_books_by_history` 账本与订单历史一致，平仓 `order_id 130982296830` 回到空仓），记 note「等待期间盘口被补满，全部成交，未形成部分成交」。
  - 12:18 UTC `--plan` / `--execute`：走 committed strategy 单日决策（P0-5），按 12-10 交割价 48492.64 结算旧腿，regime `normal`，卖 101.7 张 `BTC-18DEC26-50000-C`（周权，DTE 5，量化自 101.74 张）限价 0.0100，约 1.4 秒全成（`order_id 130982385736`，1 笔 101.7 张，VWAP 0.01050000，手续费 0.03051000，与交易所 `get_user_trades_by_instrument` 一致）。`execution_state.json` 状态 `confirmed`，阶段切为 `short_call`（周 Call），`fills` 累计 2 条，`gross_option_cashflow_btc` 与 `strategy.premium.balance_btc` 均为 2.026100368，`entry_mark` 记成交均价 0.0105。
  - `--status` 正常、`--monitor` 退出码 0（交易所 MM 8.7%、压力损失 34.3%，“正常”）；同日重跑 `--execute` 复用 12-13 目标、无新单、`fills` 仍为 2 条。
- 仍未在真实 testnet 触发：真实盘口上的「部分成交 → 超时撤单 → partial」（`+0.5` 张超出量在 15 秒窗口内被 testnet 做市补满；该路径在离线 / 模拟交易所 11/11 场景已覆盖）；以及 ITM 行权转空头 Perp 的真实跨日路径（12-10 合约 OTM 到期）。（→ 部分成交路径**已在 §0.26 真实触发**：`5cee40d` `testnet-partial-drill`，成交 0.6 / 10.6 后超时撤单）

遗留 / 有意未做：
- `LATE_LANDING`（提交请求在网关排队、客户端超时后才进撮合）客户端对账无法消除（label 不是幂等键），依赖轮末挂单检查与 `--monitor`；
- `run_tlc.sh` 未接入 CI（需要 Java 与 tla2tools.jar）。（→ **已在 §0.25 接入 `.github/workflows/ci.yml`**）

**维护约定（新增，长期有效）**：改动下单顺序 / 降风险屏障（`deribit/executor.py`、`deribit/planner.py`、`run_trade/executor.py` 的 Perp 阶段）、订单生命周期（`execution/orders.py`、`deribit/perp.py`）、跨日状态推进（`run_trade/session.py`、`execution/strategy_state.py` 的 commit / adopt 路径）或原子落盘（`io_durability.py`）时，必须同步更新 `specs/tla/` 中对应模型的 action（注释里标了对应函数名），并重跑 `specs/tla/run_tlc.sh`，确认 `fixed` 行仍全部 PASS；执行路径上新的失败方式要在 `scripts/sim_exchange/scenarios.py::FAULT_SCENARIOS` 补一个故障场景（`tests/test_sim_exchange.py` 在 CI 中跑）。

### 0.25 第二十八轮（2026-12-13）：Monitor 交割腿过滤、TLA+ 接入 CI 与历史期权链调研

> 全程不碰主网、未 push 远端，全部提交在本地 `master`。

1. **修复 `--monitor` 压力损失未过滤已交割腿**（`7b2ebee`）：
   - 位置：`run_trade/monitor.py::evaluate_monitor`。此前直接将 `live_state.strategy` 反序列化得到的 `st.shorts` 与 `wings` 传给 `estimate_portfolio_mm`，导致 §0.24 跨日实测中账户已交割回空仓时仍显示 19.6% 压力损失（甚至可能误报紧急减仓线）。
   - 修复：按项目统一交割谓词 `models/option_math.py::is_settled(quote.expiration_utc, now)` 过滤掉已过交割时刻（08:00 UTC）的短腿与保护翼后再计算压力损失。
   - 回归测试：`tests/test_live_ops_guards.py` 新增 `test_settled_shorts_excluded_from_stress_loss`（覆盖交割前 07:59、交割时刻 08:00、跨日空仓）与 `test_settled_wing_does_not_offset_active_short_stress`（已交割翼不抵扣活跃短腿压力）。
2. **`specs/tla/run_tlc.sh` 接入 CI**（`3de2d7d`）：
   - `specs/tla/run_tlc.sh`：为全部 32 项模型检验补充期望结果断言（`PASS`/`FAIL`）及可用 Java 运行时检查；任一项偏离期望或输出 `ERROR` 时以退出码 1 结束（原脚本无论结果总是退出 0），并消除 `$RANDOM` 元数据目录碰撞。
   - `.github/workflows/ci.yml`：新增与 `test` 并行的 `tla` job（`actions/setup-java@v4` Temurin Java 21 + `actions/cache@v4`），固定下载不可变正式版 `tla2tools.jar` **`v1.7.4`**（TLC 2.19；避开持续覆盖重建的滚动预发布 `v1.8.0`）并以 `sha256sum -c` 校验固定哈希 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`。同步更新 `specs/tla/README.md` §4。
   - 本地验证：`bash -n` 语法通过、`shellcheck` 无新告警、`ci.yml` YAML 结构校验通过、以临时 mock `java` 跑通 4 个退出码场景（缺 jar=2、缺 Java=2、32/32 符合期望=0、结果偏离=1）。**本机未安装 Java 运行时**，真实 TLC 跑全量模型待推送至 GitHub Actions 或本机安装 JDK 11+ 后实测确认。
3. **真实历史期权链数据方案调研**（只调研不购买不注册）：
   - 完整报告见 [`docs/design/historical-options-data.md`](design/historical-options-data.md)。
   - 对比 Tardis.dev（`options_chain`）、Deribit 官方历史 API（`history.deribit.com` + 公共 REST）、CoinAPI Flat Files（`T-QUOTES` + `Metrics V2`）、Kaiko/Amberdata、Laevitas、社区数据集与自建日频快照采集。
   - 结论：立即零成本双轨启动（每日 09:00 UTC 公共只读快照自采 + 用 Tardis 每月 1 日免费样本开发 `import_tardis_bundle.py` 并复用 Deribit 免费交割价/funding）；正式多周期回测首选 **Tardis.dev Solo（季付 $3,600 / 12 个月）**，预算敏感替代为核验后的 **CoinAPI Flat Files（单月 Committed 64/256 只拉 08–09 UTC 分区）**。

验证证据：

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 513 passed, 89.80%
bash -n specs/tla/run_tlc.sh                                 # 通过（本机无 JDK，mock java 验证退出码逻辑通过）
```

### 0.26 第二十九轮（2026-12-13 晚 – 12-14）：回测管线端到端验证、141 组参数敏感性分析与真实 testnet 部分成交演练

> 全程不碰主网、未 push 远端，全部提交在本地 `master`（`b2992ec`..`87e2665`，共 9 个提交）。各提交当时未同步更新本文件，本节由第三十轮补记，内容以提交 diff、新增测试与两份报告为准。

1. **回测管线端到端验证**（`57db149` → `44d1ae1`）：
   - 前置数据工具（按 §0.25 调研结论落地，均只读公开接口、不传凭据）：
     - `540369a`：`data/deribit_history.py` 的 funding 按 30 天分窗拉取。单次请求最多返回 744 条小时样本，超长跨度会被截成尾部 1 个月，所以要分窗后按毫秒时间戳去重。交割价也改为分页取全。新增 `scripts/fetch_deribit_aux_history.py`，导出与 `load_bundle` 兼容的 `delivery_prices.csv` / `funding_8h.csv`。
     - `5008f58`：新增 `scripts/archive_deribit_snapshot.py`，每日把公开期权链归档为 `daily/YYYY-MM-DD.pkl` 并增量合并成 bundle。同日重跑会覆盖当日快照；空链直接失败（fail-closed）。配套的 `scripts/run_public_archive_daily.sh` 供 launchd 调用，运行前清掉 `DERIBIT_API_KEY` / `SECRET` 环境变量。
   - `57db149` 新增 `scripts/import_tardis_bundle.py`，把 Tardis `options_chain` 每日 CSV(.gz) 导入为 `HistoricalMarketBundle`：
     - 流式读取，截取 09:00 UTC 横截面，越过截止时刻加 60 秒容差后停止扫描；
     - 只保留币本位 `BTC-*` 未交割合约，剔除 `BTC_USDC-*` 和其他币种；
     - IV 百分数 `/100`，缺 delta 时用 BS 补算；
     - 决策时刻 spot 取最近到期合约 `underlying_price` 的中位数，避开远月基差；
     - 可用 `--delivery-csv` / `--funding-csv` 并入 Deribit 免费辅助数据，落盘前跑 `validate_spot_alignment`；
     - `--dates` 在线流式下载，匿名额度用尽（HTTP 429）时抛 `TardisDownloadError`。
   - 端到端链路：把合成链经 `write_tardis_csv_gz_from_snapshot` 写成与 Tardis 同构的 24 列 `.csv.gz`（含已交割、非 BTC、线性合约和截帧后的噪声行），然后走「导入 → bundle → 严格交割价（`allow_delivery_price_proxy=false`）walk-forward」全链路（`tests/test_import_tardis_bundle.py`）。本地另外导出了一个 80 天的 Tardis 格式 smoke bundle `output/historical/tardis_smoke_bundle/`（2025-10-14..2026-01-01，原始文件在 `output/historical/tardis_smoke_raw/`）。合成 walk-forward（6 折，train/test/step = 60/20/20）也已跑通，`aggregate.json` 标为 `smoke_test`。
   - 验证中发现并修复 3 个回测缺陷（`44d1ae1`）：
     - **缺口日交割价被截断**：`HistoricalMarketBundle.slice` 和导入脚本都用 `reindex(close.index)` 对齐交割价。如果某天快照缺失（单日断流），而这一天恰好是到期日，它的交割价会被丢掉，次日补结算时严格模式报 `DeliveryPriceMissingError`。改为按起止日期切片，保留区间内全部交割价（`data/historical.py`、`scripts/import_tardis_bundle.py`）。
     - **逐腿交割价映射**：`simulate_wheel_with_tail` 原来只往下传当日交割价（单个 float），缺口日之后补结算的腿会取错价。改为传截至当日的因果映射 `{到期日: 交割价}`，只含 `<= date` 的条目，没有前视，与 `BacktestEngine` 和实盘口径一致（`strategy/tail_engine/orchestrator.py`）。
     - **合约创建日被覆写**：`BacktestEngine._collect_creation_dates` 让后面日期的快照覆盖 `creation_date`，导致周权被误判为日权，交割费按日权口径计。改为保留最早值（`backtest/engine.py`）。
   - 回归测试：`tests/test_historical_and_walk_forward.py` 新增 `test_slice_preserves_gap_day_delivery_prices_for_strict_walk_forward`、`test_simulate_wheel_uses_per_expiry_delivery_price_on_gap_day`、`test_collect_creation_dates_keeps_earliest_date`；`tests/test_import_tardis_bundle.py` 新增 `test_import_preserves_gap_day_delivery_prices`。
   - **遗留（→ 已在 §0.27 修复）**：导入脚本的 `source_label` 默认恒为 `tardis_options_chain`。上面由合成数据转成的 smoke bundle 因此被标成真实 Tardis 数据，`backtest/metrics.py` 会把它判为 `research` 而不是 `smoke_test`。

2. **参数敏感性分析**（`87e2665`，报告见 [`docs/param-sensitivity-analysis.md`](param-sensitivity-analysis.md)，只分析，不改 `config/default.yaml` 的任何默认值）：
   - 评估引擎是全链路回测：`build_factor_frame` → `simulate_wheel_with_tail`（含 `NavTracker` 动态定仓）→ `BacktestEngine`（含 tick 滑点、Deribit 费率与 cap、交割费、8h funding）。每条路径 180 个自然日，前 60 天做 warm-up，后 120 天连续评估。
   - 三套合成情景，共 **141 组参数配置**：`base_vrp10`（10 个种子）、`stress_vrp0`（6 个种子，`vrp=0`）、`stress_crash`（6 个种子，`daily_vol=0.045`、`jump_prob=0.025`、`jump_mean=-0.12`）。主看尾部指标（ES 5%、最差单日、MDD 最差种子），Sharpe 次之。
   - 结论：出厂默认值都落在建议区间内。四个脆弱点及操作红线：
     - **A**：`new_risk_limit_calm ≥ 0.50` 叠加 `tail` 关闭或 `premium_pct_to_tail ≤ 0.15`，最差单日可达 -20% ~ -32%。红线：`calm ≤ 0.50`，`premium_pct_to_tail ≥ 0.30`，不关 `tail.enabled`。
     - **B**：`emergency_reduce_limit` 离 `new_risk_limit_calm` 太近（0.40 对 0.35）会反复触发强平。红线：两者之差 `≥ 0.30`。
     - **C**：`max_sell_delta ≤ 0.15` 或 `min_sell_premium_btc ≥ 0.025` 时策略空转，尾部保护也跟着断档。另外，默认 `sell_mode: premium` 下 `wheel.call_delta / put_delta` 不生效，放进 `walk_forward.param_grid` 只会空扫。
     - **D**：`iv_rank_min = 0` 时 MDD 均值恶化约 50%，Calmar 减半。建议区间 `[0.20, 0.45]`。
   - 口径限制（报告已注明）：全部是合成数据。GARCH 生成器的价外微笑没有按跳跃过程校准，`vrp=0` 时 OTM 卖方仍有残余溢价。所以绝对收益只能用来横向比较参数，**不是收益结论**，接入真实 Tardis 链后必须复核这些区间。**扫描脚本没有入库**，结果暂时无法一键复现。

3. **真实 testnet 部分成交演练**（`5cee40d`，报告见 [`docs/testnet-partial-fill-drill.md`](testnet-partial-fill-drill.md)）：
   - 背景：§0.24 两次在 testnet 上都没逼出真实部分成交。原因有三：旧场景要求空账户起步；`limit_offset_pct=0.02` 会吃穿多档卖盘；`+0.5` 张超出量在 15 秒内被做市补满。
   - 新增 `scripts/sim_exchange/scenarios.py::partial_fill_drill`（配套 `pick_partial_fill_candidates` / `restore_to_baseline`）和子命令 `python -m scripts.sim_exchange testnet-partial-drill --timeout 3.0 --attempts 2`。安全措施：
     - 硬断言 `deribit.testnet=true` 且 `base_url` 是 `test.deribit.com`；
     - `--dir` 不能指向 `output/`、`output/live/`、`output/testnet/`、`output/testnet/live/`；
     - 演练前快照基线仓位，选腿时排除基线合约，每轮目标原样保留基线（零下单）；
     - 每个阶段在 `finally` 里撤掉非基线挂单、平掉非基线仓位，并核对最终仓位等于基线。
   - 2026-12-14 11:05–11:07 UTC 实测（账户保留基线空头 101.7 张 `BTC-18DEC26-50000-C`）：
     - **阶段 1，零成交超时撤单**：买 1.0 张 `BTC-1JAN27-60000-C`，限价 0.0015，比最优卖价低 40%。3 秒后超时撤单，`rc=1` / `partial`，无挂单，无幽灵成交。
     - **阶段 2，真实部分成交**：利用 `ask0=0.0025 × 0.6` 张、`ask1=0.0026` 的盘口断层，按 `limit_offset_pct=0` 买 10.6 张。成交 **0.6 / 10.6**，剩余 10.0 张 3 秒后撤单。`confirmed_orders` 记 `partial_cancelled=True`，真实手续费 0.00018 BTC（`fee_source=actual`）。Phase B 部分成交拉下了屏障，Phase D 腿（卖 1.1 张 `BTC-29JAN27-92000-C`）零提交。本地账本与交易所订单历史一致。
     - **恢复**：`reduce_only` 卖出 0.6 张全部成交。仓位回到基线，挂单为 0。余额差 -0.000473 BTC，与账本净现金流 -0.0004725 BTC 吻合。`output/testnet/live/execution_state.json` 的 SHA-256 演练前后一致，`cot-testnet --monitor` 退出码 0。
   - 离线回归：`tests/test_sim_exchange.py::SimExchangeScenariosTest::test_partial_fill_drill_preserves_baseline_and_blocks_phase_d`（固定盘口，预置 -101.7 基线空头）。
   - §0.24 的「仍未在真实 testnet 触发：部分成交 → 超时撤单 → partial」**已在本轮真实触发**。ITM 行权转空头 Perp 的真实跨日路径仍未覆盖。

4. **同轮配套提交**（12-13 晚）：
   - `b2992ec` `--monitor` 接入 webhook 告警（`run_trade/alerts.py`，支持通用 / 飞书签名 / Telegram，`auto` 按 host 识别格式）。配置键在 `config/default.yaml::monitor`，也可以用环境变量 `COT_ALERT_WEBHOOK_URL` / `COT_ALERT_WEBHOOK_FORMAT` / `COT_TELEGRAM_CHAT_ID` / `COT_FEISHU_WEBHOOK_SECRET` 覆盖。未配置 URL 时不发请求；URL 写日志前脱敏，只留 scheme + host；发送失败不改变 `--monitor` 退出码 2。测试类：`tests/test_live_ops_guards.py::MonitorWebhookAlertTest`（8 例）。
   - `91f5f9e` 修复 §0.24 的观察项：`--adopt-state` 当天 strategy 为空时，下单前闸门和 `--monitor` 的压力损失原来算不出（显示 0）。新增 `models/margin.py::stress_legs_from_positions`，按实际仓位解析合约、用 `stress_vol_floor` 做 BS 保守估值来估算压力损失，已交割期权会被过滤。接入 `run_trade/margin_gate.py::_target_risk`、`run_trade/monitor.py`、`run_trade/cli.py --account`。测试在 `tests/test_live_ops_guards.py` 和 `tests/test_margin_gate_divergence.py`，共 6 例。
   - `b3e6f36` `scripts/run_testnet_daily.sh`：供 launchd 调用的 testnet 每日连跑，只通过 `cot-testnet` 入口运行。先 `--execute`，不管成败都接着跑 `--monitor`。

验证证据（第三十轮补记时在 `87e2665` 上复跑）：

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 548 passed, 90.65%
```

遗留：
- 敏感性分析的扫描脚本没有入库，141 组结果暂时无法一键复现。下次重跑时应把脚本和种子表一起入库。
- 全部回测结论仍建立在合成数据上。真实 Tardis 链（§0.25 建议 Solo 计划）到位后，要先重跑严格交割价 walk-forward，再复核 §2 的参数区间。
- 真实 testnet 仍未覆盖 ITM 行权转空头 Perp 的跨日路径。

### 0.27 第三十轮（2026-12-14）：§0.26 补记、Tardis 导入来源如实标注与 mainnet 上线前检查清单

> 全程只在本地工作：不碰主网，不碰凭据和 `account.yaml`，不下单，不 push。每项一个提交，提交在本地 `master`。

1. **交接文档补记 §0.26**（`11a8986`）：回顾 `b2992ec`..`87e2665` 九个提交。另外在 §0.24 两处观察项后补了指针，分别指向已修复的 adopt-state 压力损失和已真实触发的部分成交。

2. **修复合成 smoke bundle 被误标为 `tardis_options_chain`**：
   - 问题：`scripts/import_tardis_bundle.py` 的 `source_label` 默认恒为 `tardis_options_chain`。合成链经 `write_tardis_csv_gz_from_snapshot` 转写后再导入，bundle 也会被标成真实 Tardis 数据，`backtest/metrics.py` 随之把回测判为 `research` 而不是 `smoke_test`，合成结果就可能被当成研究结论。如果合成样本和真实 Tardis 文件放进同一目录，导入时也分辨不出来。本地 `output/historical/tardis_smoke_bundle/` 就是这种误标的实例。
   - 修复：
     - **按行标记来源**：写入端每行 `exchange` 列写 `SYNTHETIC_EXCHANGE_TAG = "synthetic"`。真实 Tardis 导出的这一列恒为 `deribit`。标记跟着每一行走，文件改名或挪进真实数据目录后，导入时仍能识别。
     - **导入端判定**：`extract_snapshot_from_stream` 统计 `synthetic_rows`，同一文件里两种行混在一起就抛 `DataProvenanceError`。`resolve_source_label` 汇总全部输入后：
       - 真实文件和合成文件混在一起时拒绝，并且在落盘之前拒绝，不留半成品；
       - 未指定标签时，真实数据标 `tardis_options_chain`，合成样本标 `synthetic`；
       - 合成样本只能用 smoke 标签；
       - 真实数据允许自定义标签。
     - **manifest 新增字段**：`data_provenance`（`tardis` / `synthetic`）、`input_format`、`n_input_files`。`--source-label` 默认改为空，即自动标注。
     - **统一 `--dates` 路径**：在线下载路径和本地文件路径改为共用 `_save_extracted_bundle`。原先 `--dates` 自行组装 bundle，不做来源判定，metadata 也更少。
     - **smoke 判定集中**：原先 `backtest/metrics.py`、`step4_backtest.py`、`run_walk_forward.py` 三处各写一份 `{"synthetic", "smoke", "smoke_test"}`，现在集中为 `backtest/metrics.SMOKE_DATA_SOURCES` / `is_smoke_source()`，导入脚本也用这一份。
   - 测试（`tests/test_import_tardis_bundle.py`）：原端到端用例的断言由 `source == "tardis_options_chain"` 改为 `synthetic`，并新增断言 walk-forward 的 `aggregate.mode == "smoke_test"`。新增 `TardisProvenanceTest` 共 8 例：写入端逐行打标、合成默认标 `synthetic`、真实默认标 `tardis_options_chain`、跨文件混合在落盘前拒绝、合成显式标成真实数据被拒（函数入口和 CLI 两条路径）、单文件混合拒绝、`--dates` 路径标注、`resolve_source_label` 规则表。变异检查：把写入端改回 `deribit` 后有 5 例失败。
   - 本地产物处理（`output/` 不入库，修改前已备份到 `/tmp/tardis_smoke_backup_20261214.tgz`）：
     - `output/historical/tardis_smoke_raw/`：80 个文件、45408 行的 `exchange` 列改为 `synthetic`。用新代码重新导入得到 `source=synthetic`；显式标 `tardis_options_chain` 会被拒绝。
     - `output/historical/tardis_smoke_bundle/manifest.yaml`：`source` 改为 `synthetic`，补上 `data_provenance` / `input_format` 和 `relabel_note`，数据文件没动。`load_bundle` 读出的报告 mode 现在是 `smoke_test`。
   - 仍有限制：`--delivery-csv` / `--funding-csv` 是只有 date 和数值两列的 CSV，没有来源字段，无法判定真假。真实链配合成交割价（例如 `tardis_smoke_raw/_smoke_delivery_prices.csv`）这种组合仍需人工把关。

验证证据（第 2 项提交时）：

```text
uv run ruff check .                                          # All checks passed!
uv run python scripts/check_docs_test_refs.py                # docs/ 中的测试文件引用全部有效
uv run python -m pytest -q --cov=. --cov-fail-under=86       # 556 passed, 90.84%（基线 548，新增 8 例）
```

### 0.28 第三十一轮（2026-12-15）：实盘路径深度代码审查（只审查，未改代码）

> 全程只读审查：不碰主网，不碰凭据和 `account.yaml`，不下单，不 push。复现脚本只调用纯函数与假 REST 桩，输出目录重定向到 `/tmp`。完整报告（位置、触发条件、影响、修法、复现脚本）见 [`docs/opus-deep-review.md`](opus-deep-review.md)。

范围：实盘执行路径的 fail-closed、订单生命周期与部分成交、风控闸门（压力损失 / 交易所 MM）、状态持久化与崩溃恢复、testnet/mainnet 隔离。共 18 条，无 P0：

- **P1-1**：partial 改变了仓位后，次日 `_check_strategy_basis` 拒绝执行，在 `propose_live_day` 之前就退出，force-reduce 也一起停摆，直到人工 `--adopt-state`（会清空 strategy）。上线清单 §1.5「partial 次日自动收敛」按现状无法达成。
- **P2**：① `_only_reduces_risk` 把减空 perp 当降风险，复现中压力 44% → 80% 的目标被放行；② `simulate_portfolio` 不可用时纯减仓也被拦，闸门不通过时整单拒绝、没有降风险子集回退；③ 闸门对新增风险只按紧急线 0.75 兜底；④ `--monitor` 自身失败时退出码 1、不发 webhook；⑤ 实盘权利金池每次 commit 只由成交重建，丢弃到期结算现金流，尾部预算与回测分叉；⑥ 成交后、落盘前崩溃会永久漏记成交，adopt 不补录；⑦ 状态、cache、锁都没有环境指纹，隔离只靠仓库外的包装脚本。
- **P3**：10 条，见报告 §2。

验证证据：

```text
.venv/bin/python -m pytest（CRYPTO_OPTIONS_OUTPUT_DIR 指向临时目录）   # 556 passed
报告附录 A 的 4 段脚本逐段实跑，输出与文中一致
```

建议修复顺序见报告 §5。P1-1、P2-6 涉及跨日状态推进，P3-2、P3-3 涉及订单生命周期，修复时须同步 `specs/tla/` 并补 `FAULT_SCENARIOS`。

### 0.29 第三十二轮（2026-12-15）：修复深度审查 P1-1——partial 次日自动收敛、adopt 收敛、紧急减仓通道

> 分支 `fix-partial-convergence`（基线 master `83f3cba`），只 commit 不 push。全程没连主网、没下单、没碰凭据和 `account.yaml`；测试与 sim 的输出目录都指向 `/tmp`。

问题（`docs/opus-deep-review.md` P1-1）：partial 改变了仓位后，次日 committed strategy 仍是前一天的起点账本，`_check_strategy_basis` 永久拒绝；拒绝发生在 propose 之前，force-reduce 一起停摆；唯一出路 `--adopt-state` 会清空 lots / entry_mark / exit policy。

改动：
1. **partial 落盘带 `pending_strategy`**（`execution/live_state.py` 新字段 `pending_strategy`、`audit_log`；`run_trade/session.py::_persist_live_state`）。pending 只在 status=partial 时保留；confirmed / adopt / 收敛后清空。旧状态文件没有这两个字段，按 None / [] 读入。
2. **次日自动收敛**（`execution/strategy_state.py::converge_partial_strategy`、`run_trade/convergence.py`、`run_trade/executor.py::_converge_partial_basis`）。条件：status=partial、`decision_date < 今天`、`actual_positions` 与交易所一致（不一致仍按旧规则拒绝）。位置：`_resolve_strategy_target` 中复用同日目标之后、`_check_strategy_basis` 之前。规则：
   - 按 perp 选基准：交易所 perp ≈ S1（pending）→ 以 S1 为基准，partial 轮的结算已执行，不重做；≈ S0（committed）→ 以 S0 为基准，S0 中 partial 轮之前到期的腿留给本次 propose 重做结算（相当于推迟一天的 C3 重跑）；都不像 → 以 S1（否则 S0）为基准，按交易所 perp 调整 lots（`reduce_lots_usd` FIFO 缩减 / 按 spot 补一笔 `converged` lot / 归零）。
   - 仍持有的腿：数量取交易所，元数据（tenor / exit_policy_id / take_profit_pct）按 S1 → S0 → 快照重建的顺序取；重建按 DTE ≤ `daily_max_dte` 判日权，日权用 `daily_take_profit` 与 `volatile_daily_take_profit_pct`。entry_mark 取全部成交里的卖出 VWAP，没有就用原值或快照 mark。
   - partial 结束时还持有、之后已到期的腿：只有交易所 perp ≈ 记录 perp（结算还没发生）时才保留给结算，避免双重结算（F4 反例 A）。
   - 权利金池从全部成交重建（与 commit 口径一致，P2-5 的口径问题没动）；翼按交易所多头期权取。无法表示的仓位抛错，照旧拒绝。
   - `--execute` 先落盘收敛结果（只换 strategy，status / decision_date / actual_positions / fills 不变），并在 `audit_log` 记 `auto_converge`；`--plan` 只在内存里用，不落盘。
3. **`--adopt-state` 先收敛**（`run_trade/session.py::adopt_live_state` / `_converge_for_adopt`）：strategy 与仓位不一致时，以 strategy 为 S0、本地记录仓位为 P_rec 尝试收敛，spot 取 `public/get_index_price`，成功则保留并记 `adopt_converge`，任何异常才退回旧行为（清空 strategy）。崩溃后 adopt 的反例 A（D2 已执行的接管在 D3 重做）由上面「已到期腿的 perp 参照」规则堵住（`test_adopt_after_crash_does_not_redo_settlement`）。
4. **紧急减仓通道**（`run_trade/emergency.py`）：`run_strategy` 中 `_resolve_strategy_target` 抛错（状态不一致、收敛失败等）时，按实际仓位（`stress_legs_from_positions` + `estimate_portfolio_mm`，口径同 `--monitor`）算压力损失；超过 `margin.emergency_reduce_limit` 才动作，按「先日权、再按价值」贪心买回空头期权，直到压力回到线下。计划里只允许 Phase A 的 reduce-only 买单，否则中止。不动 perp（空 perp 是短 Put 的 USD 覆盖），不过保证金闸门（纯减仓），不改 strategy；成交只追加到 fills 并记 `emergency_reduce`。之后仍然拒绝，退出码 1，直到状态收敛或人工 adopt。plan 模式只打印。
5. **调度同日重试**（`scripts/run_testnet_daily.sh`）：`--execute` 非零退出时同日重试 `COT_EXECUTE_RETRIES`（默认 2）次，间隔 `COT_EXECUTE_RETRY_DELAY`（默认 300 秒），非法值退出码 2；monitor 只在最后跑一次。
6. `--status` 显示 pending_strategy 和最近 3 条 audit_log。
7. **TLA+**：`RunProtocol.tla` 增加常量 `CONVERGE`、字段 `hasPend/pend`、不变式 `NoStaleRefusal`；`run_tlc.sh` 增加 `F4 only` 两行（`SoundBasis` PASS、`NoStaleRefusal` FAIL）。本机没有 Java，**TLC 没跑**，用逐 action 对照的 Python BFS 复刻穷举（不入库）：复刻在旧模型上精确复现 78,768 / 20,736 个状态；新模型 `FIX = CONVERGE = TRUE` 下 `SoundBasis + NoStaleRefusal` 通过（112,360 个状态）。详见 `specs/tla/README.md` F4 一节。
8. **sim_exchange** 新增场景「partial 次日自动收敛（P1-1）」：滚仓日 D 腿只成交一部分 → partial → 次日收敛，旧腿剔除、新腿数量取交易所、exit policy 保留、entry_mark 为成交 VWAP。

验证证据：

```text
.venv/bin/python -m pytest --cov=. --cov-fail-under=86（CRYPTO_OPTIONS_OUTPUT_DIR 指向临时目录）  # 585 passed / 91.24%
ruff check .                                   # All checks passed
python scripts/check_docs_test_refs.py         # 全部有效
python -m scripts.sim_exchange scenarios --offline（SIM_EXCHANGE_DIR 指向临时目录）  # 12/12 通过
```

新增测试：`tests/test_partial_convergence.py`（26 例：收敛规则、附录 A.3 原场景、真实 `propose_live_day` 上的补做 / 不重做结算、pending 落盘、紧急减仓规划与通道、拒绝时 `run_strategy` 的行为）；`test_live_state_reconciliation.py::StaleStrategyBasisTest` 中「partial 次日拒绝」「adopt 清空不一致 strategy」两例按新行为改写，另加 plan 模式不落盘、adopt 收敛失败退回清空、adopt 保留仍持有腿的策略等用例。附录 A.3 原场景在 `83f3cba` 上次日 RuntimeError，在本分支上收敛放行。

遗留：
- TLC 本地没跑，以 CI `tla` job 为准；布尔账本模型表达不了 perp 数量，双重结算靠单元测试覆盖。
- 紧急减仓通道不动 perp，也不处理多头期权；只在 `--execute` 时触发，盘中仍只有 `--monitor` 告警。
- 收敛重建的权利金池同样丢弃结算现金流（P2-5 未修）；成交后、落盘前崩溃仍需要人工 adopt（P2-6 未修）；P2-2 第 1、3 点已由第三十三轮（§0.30）修复，第 2 点（降风险子目标回退）仍未修；紧急通道不经过保证金闸门。
- 重做结算的腿需要其到期日的交割价，缺价时照旧 fail-closed。
- `audit_log` 没有上限，长期运行会持续增长。
- 调度重试对任何非零退出都重试（包括非 partial 的失败），重试之间没有判断状态。

### 0.30 第三十三轮（2026-12-15）：实盘闸门按风险度量判定降风险（深审 P2-1 / P2-3 / P2-2 部分）

> 全程只在本地工作：不碰主网，不碰凭据和 `account.yaml`，不下单，不 push。测试输出目录重定向到临时目录。分支 `fix-margin-gate-p2`（基线 master `83f3cba`）。设计见 ADR `docs/design/live-execution-path.md` D-5「2026-12-15 修订」。

1. **P2-1：超限放行改按风险度量判定**（`run_trade/margin_gate.py`）
   - 旧 `_only_reduces_risk` 逐腿看符号，把「减空 perp」一律当降风险。BTC 本位下空 perp 是短 Put 的 USD 覆盖，{短 Put −1，空 perp 覆盖} → {短 Put −1，perp 0} 压力 44% → 80% 仍被放行（深审附录 A.1 [1]）。
   - 现在超限时只有「目标压力 ≤ 当前压力」且「目标交易所 MM ≤ 当前交易所 MM」才放行。逐腿规则更名 `_structurally_reduces`，降为必要条件：无新合约、无加仓 / 反手、不拆多头保护翼、至少一腿在减。
   - 方向判断两侧同口径：当前、目标都由仓位构造腿（`stress_legs_from_positions`），同一合约共用目标 strategy 的行情。与预算比较的绝对值仍按原口径。
   - 当前组合 MM 只在「超限且结构前提成立」时才多查一次 `simulate_portfolio`，正常路径不增加 API 调用。
2. **P2-3：新增风险按 new_risk 校验**：目标压力高于当前压力时上限取 `max_mm_pct_for(regime)`，否则取 `effective_mm_cap_for(regime)`，与 `size_short_leg` 一致。`current=None`（仓位未知）按新增风险处理。原测试 `test_stress_gate_uses_strategy_cap_not_new_risk_alone` 断言的正是这个缺陷（空仓新开、压力在 new_risk 与紧急线之间也放行），已删除，由 `NewRiskDirectionGateTest` 取代。
3. **P2-2 第 1 点**：目标组合 MM 取不到（API 不可用，或非空组合返回 `<=0`）时，若目标按压力与结构前提判定为纯降风险，放行并告警；否则照旧 fail-closed。缺 spot 且缺 MM 时没有可比较的度量，不豁免。
4. **P2-2 第 3 点**（`deribit/portfolio_margin.py`）：`simulate_portfolio_mm` 对 `TransientError` 有限重试（共 3 次，退避 0.5s / 1.0s），`ApiError` / `AuthError` 等业务错误不重试。

测试：`tests/test_margin_gate_divergence.py` 新增 `RiskMeasureReductionGateTest`（6 例，含「减空 perp、保留短 Put」，有 / 无 strategy 两条路径）、`NewRiskDirectionGateTest`（9 例）、`ExchangeMMUnavailableGateTest`（6 例）；`tests/test_deribit_execution.py` 新增重试 2 例。红绿检查：把闸门换回修复前实现，新增用例中 12 项失败（其余是锁定「不该变」行为的护栏用例）。

验证证据：

```text
.venv/bin/ruff check .                                                    # All checks passed!
.venv/bin/python scripts/check_docs_test_refs.py                          # docs/ 中的测试文件引用全部有效
.venv/bin/python -m pytest -q --cov=. --cov-fail-under=86（输出目录在 /tmp）  # 578 passed, 91.03%（基线 556，+22）
```

遗留：

- **P2-2 第 2 点未做**：闸门拒绝整体目标时，没有「只执行降风险子目标、状态记 partial」的回退。涉及执行器和 partial 状态推进，按维护约定需同步 `specs/tla/` 与 `FAULT_SCENARIOS`，单独一轮处理。
- **加仓式降风险不享受豁免**：加空 perp 去覆盖裸 Put、新买保护翼，度量上是降风险，但结构前提会拦下，与修复前一致。是否放开需要产品决策。
- **策略层与新闸门的一处交互**：`_force_reduce_perp` 在「perp 全平仍超线」时直接 `kept = 0`。`allow_naked_puts: true` 时随后不会买回失覆盖的 Put，目标压力可能高于当前，新闸门会拒绝（旧闸门放行）。默认 `allow_naked_puts: false`，失覆盖 Put 会全部买回，不受影响。建议后续让 `_force_reduce_perp` 取压力最小的保留量。
- **口径差异**：方向判断用仓位口径，绝对值用 strategy 口径。只出现在一侧的合约用 BS 合成估值（vol 取 `stress_vol_floor`），换腿时（平 A 开 B，B 的 IV 高于 `stress_vol_floor`）可能把同强度的换腿判为「新增风险」；只有当前压力已超 new_risk 时才会因此被拦（偏保守，fail-closed）。

### 0.31 第三十四轮（2026-12-15）：复审 P1 的 B1 / B2 / B4——收窄降风险通道、TLA 前提标注、真实 planner 用例

> 全程只在本地工作：不碰主网 / testnet，不下单，不碰凭据和 `account.yaml`，不改 `dry_run`，不 push。测试输出目录指向 `/tmp`。分支 `fix-emergency-scope`（基线 master `9d871ce`，已含 P1 `ec8fda0` + P2 `8bb123c`）。复审报告：`/tmp/m4_options_p1_review_report.txt`（B1 / B2 / B4）、`/tmp/m4_options_p2_review_report.txt`（B-1 ~ B-5，本轮只记录，不改闸门逻辑）。

1. **B1：紧急减仓通道只对「状态一致性 / 收敛」类失败开放**
   - 新增 `run_trade/state_errors.py`：`StateConsistencyError`（本地状态 / committed strategy 与交易所不一致，或自动收敛失败）与 `MarketDataUnavailable`（收敛所需的实盘 cache / 当日快照 / spot 取不到），都是 `RuntimeError` 子类，旧调用方行为不变。
   - `run_trade/executor.py`：无本地状态但账户有仓位、`positions_match` 不符、`_check_strategy_basis` 拒绝 → 改抛 `StateConsistencyError`；`_converge_partial_basis` 把 `converge_live_state` 的失败包成 `StateConsistencyError`（`MarketDataUnavailable` 原样上抛）。
   - `run_trade/convergence.py`：`LazyMarket` 的 cache / 快照 / spot 读取失败改抛 `MarketDataUnavailable`（行情故障不是状态不一致）。
   - `run_strategy` 的捕获从 `except Exception` 收窄为两段：`StateConsistencyError` → 照旧跑降风险通道（退出码 1，审计与降风险单调性不变）；其余异常（propose 阶段的行情 / 快照 / 交割价 / 策略内部异常，以及落盘 IO）→ 记 traceback、退出码 1、**不进通道**。一次瞬时 API 或数据故障不再可能变成真实买回。
   - 测试：原 `RunStrategyRefusalTest::test_unexpected_error_also_runs_emergency_channel`（钉住旧行为）改为 `test_propose_error_does_not_run_emergency_channel`；新增 `test_state_consistency_error_runs_emergency_channel`、`test_market_data_unavailable_does_not_run_emergency_channel`，以及 `ResolveTargetErrorScopeTest`（真实 `_resolve_strategy_target`：仓位不一致 / 无状态 / 收敛失败 → `StateConsistencyError`；收敛缺行情 → `MarketDataUnavailable`）。
2. **B2：`NoStaleRefusal` 的前提写进文档**（不改模型断言）
   - `specs/tla/README.md` F4 一节新增「`NoStaleRefusal` 的前提」：模型假设自动收敛总能成功，实现更弱——收敛失败（多头 perp、同向两条多头期权、未知实时合约、行情不可用、重做结算缺交割价、收敛结果仍不一致）时照旧拒绝；并写明拒绝后的行为（状态 / 收敛类进降风险通道，行情不可用与 propose 异常不进）。
   - `specs/tla/RunProtocol.tla` 只加注释说明同一前提，`NoStaleRefusal` 与 `run_tlc.sh` 的期望断言未动。**TLC 本轮仍未实跑**（本机无 Java），以 CI `tla` job 为准。
3. **B4：紧急通道走真实 `OptionsRebalancer` / planner 的用例**
   - `tests/test_partial_convergence.py::EmergencyChannelRealPlannerTest`（3 例）：`scripts/sim_exchange` 离线撮合 + 真实 `deribit/planner.py` / `deribit/executor.py`，账户预置一条空头期权与一条**未选中**的多头期权。
   - 钉死：通道实际使用的计划只有 `(空头, Phase A, buy, reduce_only)` 一条订单，目标含未选中多头时不产出任何 C/D 订单；反向对照（目标把多头也清掉时真实 planner 会产出 C 腿）证明结构闸门不是空转；执行后模拟交易所只剩多头、perp 不动，本地状态只追加 fills 与 `emergency_reduce` 审计。
4. **P2 复审 B-1 ~ B-5 记入遗留**（本轮不改 `run_trade/margin_gate.py`）：见下方「遗留」。

验证证据：

```text
CRYPTO_OPTIONS_OUTPUT_DIR=/tmp/options_bfix_out .venv/bin/python -m pytest -p no:cacheprovider   # 615 passed, 4 subtests passed（基线 607，+8）
.venv/bin/ruff check .                                                                          # All checks passed
.venv/bin/python scripts/check_docs_test_refs.py                                                # docs/ 中的测试文件引用全部有效
```

新增 / 改写测试：`tests/test_partial_convergence.py`（26 → 34 例）。

遗留：

- **B3 仍未做**：TLC 从未实跑（本机无 Java、仓库无 `tla2tools.jar`），本轮只加注释与文档；上线清单 §1.3 保持未完成，直到 CI `tla` job 实跑通过。
- **B1 的边界**：状态 / 收敛类失败仍会进降风险通道（这是设计意图：账户超紧急线时策略内的 force-reduce 已停摆）。行情不可用（`MarketDataUnavailable`）现在**不进**通道——若账户此时确实超紧急线，只能靠 `--monitor` 告警与人工处置。
- **P2 复审 B-1**：本地压力模型对 perp 覆盖比例是 V 形（覆盖倍数 ≈0.6 处取极小值），「覆盖从 1.0 减到 0.6、保留短 Put」会被判为降风险并豁免，此时 Put 已部分失去 USD 覆盖；第二道防线是交易所 MM 对比。建议在 ADR D-5 记录拐点，或对「只减 perp、期权腿不变」的目标额外要求压力严格下降且当前 MM 可得。
- **P2 复审 B-2**：MM 接口不可得时只凭本地压力 + 结构放行，B-1 的缺口会失去第二道防线。建议 MM 不可得时对「期权腿数量不变、只减 perp」的目标不豁免，并在放行日志里打印被放行的 perp 变动量。
- **P2 复审 B-3**：方向判定用仓位口径、与上限比较的绝对值仍用 strategy 口径，账本漂移时 new_risk 上限仍可能被绕过（修复前同样存在）。建议 `adds_risk` 时用 `max(strategy 口径, 仓位口径)` 与 new_risk 比较。
- **P2 复审 B-4 / B-5**：见 §0.30 遗留（「加仓式降风险不享受豁免」「P2-2 第 2 点未做」）；B-5 另需注意闸门拒绝是确定性失败，调度重试只会把告警推迟约 10 分钟。
- P1 侧其余 C 级（`audit_log` 无上限、调度重试语义、状态文件 version 未升版等）见 §0.29 遗留，未处理。

### 0.32 第三十五轮（2026-12-15）：复审 B-1 / B-2 / B-3——冷启动与本地状态损坏的失败分类、TLA 前提更正

> 全程只在本地工作：不碰主网 / testnet，不下单，不碰凭据和 `account.yaml`，不改 `dry_run` 与 `config/`，不 push。测试输出目录指向 `/tmp`。分支 `fix-emergency-bfollowup`（基线 master `74881dc`，已含 §0.31 的 `fix-emergency-scope`）。复审报告：`/tmp/m4_options_bfix_review_report.txt`（无 S / A；B-1 / B-2 / B-3 本轮处理，C-1 ~ C-4 只记录）。B1 的核心原则不变：行情不可用 / propose 异常不进通道；通道只下 Phase A reduce-only 买回、且须超紧急线。`run_trade/margin_gate.py` 未改。

1. **B-1：冷启动「仓位无法表示」归入状态类**（与收敛路径同口径）
   - `execution/strategy_state.py`：新增 `UnrepresentablePositionsError(RuntimeError)`，`strategy_from_positions` 的「无法由实际仓位重建策略状态」（多头 perp / 同向多条多头期权 / 快照外合约）改抛它。仍是 `RuntimeError` 子类，旧调用方不变。
   - `run_trade/executor.py::_resolve_cold_start`：**只**捕获 `UnrepresentablePositionsError` 并包成 `StateConsistencyError`（`__cause__` 保留）。取 cache / 快照 / spot 失败、重建过程中的其他异常、其后的 propose 异常都不包——不重蹈 C-1 的宽口径。
   - 可达路径：`--adopt-state` 收敛不了时写出 `strategy = None`，下一轮 `--execute` 经 `positions_match` 后进冷启动。
2. **B-2：本地状态「合法 JSON、字段非法」归入状态类**（与 JSON 损坏同口径；合并深审 P3-5 后 JSON 损坏改归 `StateReadError`、不进通道，见 §0.33）
   - `execution/live_state.py`：`_FIELD_SHAPES` 登记每个持久化字段的形状（str / 仓位表 / list / dict 列表 / 有限数 / 可空 dict / int），`LiveExecutionState.content_problems()` 逐字段核对。仓位表要求 `{str: 有限数}`（拒绝字符串、bool、NaN / inf——`save()` 从不写出它们）。新增字段漏登记时抛 `KeyError`（fail-closed），并由测试钉住「每个 dataclass 字段都已登记」。
   - `run_trade/executor.py::_check_local_state_content`：`_resolve_strategy_target` 在 `LiveExecutionState.load()` 之后、任何决策之前调用：形状核对 + `strategy` / `pending_strategy` 用真实反序列化器 `strategy_from_dict` 试解析（只捕获 `LookupError / TypeError / ValueError / AttributeError / ArithmeticError`，try 内只有这个纯反序列化器）。有问题即抛 `StateConsistencyError("本地状态内容非法（合法 JSON、字段损坏）: …")`。plan 模式同样分类（通道只评估不下单）。
   - 通过之后，下游 `positions_match` / `strategy_book_matches` / `_resolve_from_committed_strategy` / 同日复用路径传给保证金闸门的 strategy blob 都不会再因本地内容抛普通异常。（复审 B-R1：说法过头——`strategy_from_dict` 对嵌套字段宽松，如 `premium.ledger` 混入非 dict 仍会到 propose 才抛错、不进通道；代码未改，见 §0.33 遗留。）
3. **B-3：更正「重做结算缺交割价」的归类**（只改注释 / 文档）
   - `specs/tla/README.md`「`NoStaleRefusal` 的前提」：收敛失败拆成状态类（进通道）与行情类（不进）；「缺交割价」移出收敛失败，写明它发生在收敛成功之后的 propose 阶段（`_propose_single_day` → `_missing_settlement_prices`），按 B1 不进通道；模型的 `Refuse` 只刻画状态核对拒绝，这不是 `NoStaleRefusal` 的反例。顺带更正「两种情况都直到人工 `--adopt-state`」：行情 / propose 类在数据恢复后下一轮自动重试。
   - `specs/tla/RunProtocol.tla`：只改 `NoStaleRefusal` 上方的 `(* … *)` 注释，定义与 `run_tlc.sh` / `*.cfg` 未动。
4. 文档：`run_trade/state_errors.py` 模块说明、`docs/PROJECT_GUIDE.md` §14.2 第 5 步同步通道入口范围。

失败分类边界（`_resolve_strategy_target` → `run_strategy`）：

| 失败 | 位置 | 异常 | 降风险通道 |
|---|---|---|---|
| 账户有仓位但无本地状态（含 JSON 损坏且 .bak 也坏；**合并 P3-5 后只剩「两份都不存在」，JSON 损坏见 §0.33**） | `_resolve_strategy_target` | `StateConsistencyError` | 进 |
| **本地状态内容非法（合法 JSON、字段损坏）**（B-2） | `_check_local_state_content` | `StateConsistencyError` | 进 |
| 本地记录仓位与交易所不一致 | `positions_match` | `StateConsistencyError` | 进 |
| committed strategy 与交易所不一致 | `_check_strategy_basis` | `StateConsistencyError` | 进 |
| partial 次日收敛：仓位无法表示 / 收敛后仍不一致 | `_converge_partial_basis` | `StateConsistencyError` | 进 |
| **冷启动：仓位无法表示（多头 perp / 同向两条多头 / 快照外合约）**（B-1） | `_resolve_cold_start` | `StateConsistencyError`（cause `UnrepresentablePositionsError`） | 进 |
| partial 次日收敛：cache / 快照 / spot 取不到 | `LazyMarket` | `MarketDataUnavailable` | 不进 |
| 冷启动：cache / 快照 / spot 取不到 | `_resolve_cold_start` | 普通异常 | 不进 |
| 冷启动重建中的其他异常（代码缺陷 / 数据形状） | `strategy_from_positions` | 原样上抛 | 不进 |
| propose 阶段：因子 / 快照 / **缺交割价**（B-3 更正） / 策略内部 | `_propose_single_day` | 普通异常 | 不进 |
| 收敛结果落盘失败（IO） | `persist_converged_strategy` | 普通异常 | 不进 |

进通道后：execute 下超紧急线才下单，且只下 Phase A reduce-only 买回；plan 下只评估。所有分支退出码都是 1。

验证证据：

```text
CRYPTO_OPTIONS_OUTPUT_DIR=/tmp/options_bfollowup_out uv run pytest -p no:cacheprovider   # 631 passed, 27 subtests passed（基线 615 passed, 4 subtests）
uv run ruff check .                                                                      # All checks passed
uv run python scripts/check_docs_test_refs.py                                            # docs/ 中的测试文件引用全部有效
```

新增测试（`tests/test_partial_convergence.py`，34 → 50 例）：`ColdStartErrorScopeTest`（5）、`LocalStateContentScopeTest`（8）、`RunStrategyRealResolveScopeTest`（3，`run_strategy` + 真实 `_resolve_strategy_target`，证明进 / 不进通道）。红绿：只把 `run_trade/executor.py` 还原到 `74881dc`（新异常类型与 `content_problems` 保留，旧分类逻辑）跑该文件 → 21 项失败（18 SUBFAILED + 3 FAILED）；其中「partial 的 pending_strategy 损坏」修复前已是 `StateConsistencyError`（经收敛包装），只是报错文案不同，其余 20 项是分类本身变红。

遗留：

- **B3 仍未做**：TLC 从未实跑（本机 `/usr/bin/java` 只是系统占位、无 JRE；仓库无 `tla2tools.jar`）。本轮 `.tla` 只改注释；上线清单 §1.3 保持未完成，以 CI `tla` job 实跑为准。
- **B-2 的边界：单条 fill 记录内部字段不核对。** `fills` 只核对「是 dict 列表」；某条 fill 的 `filled_amount` 是字符串之类会在落盘（下单之后）才暴露，与修复前相同。
- **记账字段损坏现在会进通道，通道成交可能记不上账。** 只有 `fills` / `audit_log` / `gross_option_cashflow_btc` 损坏时，修复前 resolve 照常通过、走完整策略下单、落盘时抛错；现在 resolve 即拒绝并进通道（下单范围收窄为「超线才 reduce-only 买回」），但若通道真的下单，`persist_emergency_fills` 会因同一损坏抛错（`run_strategy` 捕获并记日志），本地不留这笔成交，以交易所成交历史为准。下一轮仍因内容非法进通道，按交易所实际仓位（已买回）评估，不会重复买回同一腿。
- **`--adopt-state` 不能自愈 strategy / fills 损坏**（修复前即如此）：离线探针（mock 交易所）显示 `actual_positions` 损坏时 adopt 正常覆盖；`strategy` 短腿缺 quote → `KeyError`，`fills` 混入非 dict → `AttributeError`。拒绝文案因此提示「人工修复状态文件（可对照 .bak）后再 --adopt-state」。
- **`load()` 不对「内容非法」回退 .bak**（只对 JSON 损坏回退）。若要回退，需要让 `_read_payload` 拒收内容非法的 payload——会改变 adopt / status / 落盘等全部调用方的语义（含「无状态时新建文件」会覆盖旧 fills 历史的风险），本轮不做。（合并 P3-5 后：JSON 损坏也不再自动回退，只剩 .bak 一律 `StateReadError`；`_read_payload` 已删除。见 §0.33。）
- 行为变化（有意）：仓位表里的数字字符串（如 `"-1"`）现在算内容非法（修复前 `float()` 能吃下）；plan 模式遇到内容非法的状态文件现在退出码 1（修复前若只是记账字段损坏，plan 照常出结果）。旧版 lot 的「忽略旧版合成 BTC lot」告警会因试解析多打一次。
- 复审 C-1 ~ C-4 未处理：`_converge_partial_basis` 的 `except Exception` 兜底仍偏宽（C-1）；非通道分支仍只写日志不写 `audit_log`（C-2）；`--plan` 下 propose 异常不再跑一次通道压力评估（C-3）；B4 用例恒定超线、对基线不红（C-4）。
- §0.31 遗留的 P2 复审 B-1 ~ B-5（`margin_gate.py`）仍未处理。

### 0.33 第三十六轮（2026-12-15）：合并 master（§0.32 B-followup）进 `fix-p3-cleanup`，调和 P3-5 与 B-2 的状态失败分类

> 全程只在本地工作：不碰主网 / testnet，不下单，不访问真实账户，不改风控参数与 `config/`，不 push。分支 `fix-p3-cleanup`（`f9dd34a`，深审 P3-1 ~ P3-10，复审 `/tmp/opus_p3_review_report.txt` 无 S / A）合入 master `829aef3`（§0.32 `fix-emergency-bfollowup` `9ad8d96`，复审 `/tmp/opus_options_bfollowup_review_report.txt` 无 S / A）。两边单独全绿，合并后有语义冲突：P3 的 `_valid_payload` 在 `load()` 阶段以 `StateReadError` 拒绝了一部分 B-2 情形（`actual_positions` 是 list、`fills` 混非 dict、现金流是字符串、`strategy` 是 list……），这些状态于是不再进降风险通道，B-2 的用例因此失败。

**分类边界（最终实现）**：`LiveExecutionState.load()` 分两层，两类异常互不继承。

| 情形 | `load()` | `--execute` / `--plan`（`_resolve_strategy_target`） | 降风险通道 |
|---|---|---|---|
| 主文件与 `.bak` 都不存在 | 返回 None | 账户有仓位 → `StateConsistencyError`；空仓 → 冷启动 | 有仓位时进 |
| 不可读 / JSON 损坏 / 不是 JSON 对象 / 不是状态文件（无状态签名键），且无合法 `.bak` | `StateReadError` | 原样上抛，拒绝 | **不进**（P3-5） |
| 主文件缺失或不可用、只剩合法 `.bak` | `StateReadError`（`allow_backup=True` 时返回 `.bak`，只读） | 原样上抛，拒绝 | **不进**（P3-5） |
| 确是状态文件，字段形状 / 取值非法，或 strategy / pending_strategy 无法反序列化 | `StateContentError(path, problems, state)`；**不回退 `.bak`** | 取 `exc.state` 交 `_check_local_state_content` → `StateConsistencyError("本地状态内容非法…")` | **进**（B-2） |

- `execution/live_state.py`：`_valid_payload` 拆开。文件身份判断改名为 `_looks_like_state`，签名键规则不变，仍归 `StateReadError`。字段检查全部移进 `content_problems`：仓位表 `{str: 有限数}`、现金流、fills / audit_log、strategy / pending_strategy，以及 status 只能是 confirmed / partial（新 `"status"` 形状）。`_FIELD_SHAPES` 补登 `config_hash: str` 与 `recovered_from_backup: bool`（后者 `init=False`、不落盘，`_shape_problem` 新增 `bool`）。strategy 试解析从 executor 移到 `LiveExecutionState.strategy_problems()`，`load()` 与 `_check_local_state_content` 共用同一套核对。master 的 `_read_payload` 已被 P3 的 `load()` 取代、无调用方，删除。
- `run_trade/executor.py::_resolve_strategy_target`：`load()` 之后先做内容检查（`StateContentError` 取出原对象，再交 `_check_local_state_content`），后做 P3 的 `config_hash` 变更 warning，两者都保留。`StateReadError` 不捕获，仍走 `run_strategy` 的非通道拒绝分支。
- 其余 `load()` 调用方一律 fail-closed，拿不到字段非法的对象：
  - `--status` / `--account` / `--adopt-state`：`StateContentError` 上抛，cli 打印带字段名的错误，退出 1。adopt 不自愈，与 P3 一致；master 下 adopt 能覆盖 `actual_positions` 损坏，现在要先人工修复，与 executor 的拒绝文案一致。
  - `--monitor`：`StateReadError` 与 `StateContentError` 都告警（「本地状态不可用: …」，退出 2）。压力损失退回只按交易所仓位估算，不报成「账户有仓位但无本地状态」，也不会因 strategy 损坏在 `_record_stress_loss` 崩溃。
  - 常规落盘（`_persist_live_state`）：内容非法时抛错，不覆盖原文件。
  - 降风险通道记账（`persist_emergency_fills` → `_prepare_fill_state(tolerate_bad_content=True)`）：通道正是因内容非法而运行，照原样追加 fills 与审计，非法字段不修不改，下一轮仍拒绝。记账字段本身损坏时仍失败（§0.32 遗留，不变）。
- 行为变化：status 非法从 `StateReadError`（不进通道）改为内容非法（进通道），这是边界规定的有意变化。仓位张数为 bool 时，P3 放行，B-2 拒绝，合并后取更严的 B-2。strategy 试解析现在每次 `load()` 都跑，旧版 lot 的「忽略旧版合成 BTC lot」告警会多打几次。
- 测试替身：P3-8 给 `run_step2` / `_resolve_*` 加了 `cache` 参数，`run_strategy` 改用 `run_step1` 的返回值。`ColdStartErrorScopeTest` 的 step2 替身改为接受关键字参数。`RunStrategyRealResolveScopeTest` 改为让 `run_step1` 返回 `_d2_cache()`，并让 `load_cache` 一旦被调用就失败，锁定复用内存快照。生产签名未改。

验证证据：

```text
uv run pytest -p no:cacheprovider            # 667 passed, 69 subtests passed（P3 单独 638；master 单独 631 + 27 subtests）
uv run ruff check .                          # All checks passed
uv run python scripts/check_docs_test_refs.py
```

新增 / 调整的测试：
- `tests/test_live_state_durability.py`：`test_invalid_payload_does_not_look_like_empty_account` 只保留非状态文件的情形，改断言 `StateReadError`。与 B-2 重叠的 4 条移到新用例 `test_state_file_with_illegal_fields_is_content_error_not_read_error`，改断言 `StateContentError` 且不是 `StateReadError`，并补 status 非法、strategy 是 list 两条。另加 `test_illegal_fields_do_not_fall_back_to_bak`。
- `tests/test_partial_convergence.py`：`_CORRUPT_FIELDS` 补 status 非法与 config_hash 非字符串。新增以下用例：
  - `test_unusable_file_is_state_read_error_not_state_consistency_error`
  - `test_load_reports_content_error_with_the_raw_state`
  - `test_emergency_fills_are_booked_on_corrupt_state_without_repairing_it`
  - `test_normal_persist_refuses_corrupt_state`
  - `test_unusable_state_file_refuses_without_emergency_channel`（`run_strategy` 端到端：P3-5 情形退出 1、不进通道、不冷启动、不改文件）
- `tests/test_live_environment_guards.py`：新增 `test_monitor_alerts_on_corrupt_state_without_crash_or_empty_account` 与 `test_status_and_adopt_refuse_corrupt_state_with_named_fields`。

红绿：在独立副本里做了 10 个变异，每个都有用例变红。变异包括：内容非法改回 `StateReadError`（即 P3 原行为，B-2 用例全红）、`load()` 不查内容（即 master 原行为，monitor / status / adopt 用例变红）、executor 不接 `StateContentError`、通道记账不容忍、monitor 不接、`StateContentError` 继承 `StateReadError`、status 不查枚举、去掉状态签名检查、`load()` 不试解析 strategy、内容非法改为回退 `.bak`。另外只读加载了真实 testnet 状态文件：LOAD_OK，内容无问题，文件哈希不变。

遗留（本轮不处理）：
- P3 复审 B-1：有策略外持仓时，`assert_strategy_positions` 同时关闭只减仓的降风险通道，`--monitor` 也不报出原因。
- P3 复审 B-2：环境目录里旧的 `default.yaml` 被无条件忽略，只打 warning；与仓库默认不同时 `--execute` 不停。
- §0.32 复审 B-R1：`strategy_from_dict` 对嵌套字段宽松，如 `premium.ledger` 混入非 dict，试解析能通过，到 propose 才抛普通异常、不进通道。本轮只更正了 executor docstring 与 §0.32 中过头的说法，代码未改。
- 其余 C 级项照各自复审报告。
