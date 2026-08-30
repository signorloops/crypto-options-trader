# 第二十三轮审计报告：全项目重构审计（6 维度 + 对抗验证）

> 生成于 2026-08-30。Workflow runId: `wf_bb9c006b-eeb`（scriptPath + resumeFromRunId 可重放）。
> 方法：6 个维度 finder 并行审查 → 每维度 1 个对抗验证 agent 逐条尝试反驳（默认怀疑、逐条独立读码核验）。
> 结果：**40 项发现 — 38 项 CONFIRMED、2 项 REFUTED**。验证阶段共修正 5 处虚高严重度、推翻 2 项发现，并纠正了原发现中多处事实性错误（详见各条「验证证据」）。
> 执行说明：首跑中 config-packaging 的 finder 撞 429 限流，按失败续跑规则用 resumeFromRunId 补齐（5 个 finder 缓存命中 0 token；验证 agent 因 prompt 含 finder 输出未能全部命中缓存）；续跑中 tests-docs 的验证 agent 再次撞 429，该维度沿用首跑已完成的验证结论。

## 总览

| 维度 | 发现数 | CONFIRMED | REFUTED |
|---|---|---|---|
| 架构与分层 | 8 | 8 | 0 |
| 重复逻辑与不变量漂移 | 7 | 6 | 1 |
| 巨型文件与函数 | 6 | 6 | 0 |
| 过度碎片化与命名 | 8 | 8 | 0 |
| 测试结构与文档失实 | 5 | 5 | 0 |
| 配置与打包 | 6 | 5 | 1 |
| **合计** | **40** | **38** | **2** |

修正后严重度分布：**高 4 / 中 18 / 低 18**。

### 跨维度交叉印证与验证分歧

- **同一问题被两个维度独立发现**（互为交叉验证）：#3（碎片化维度）与 #4（打包维度）是同一缺陷——wheel 缺 `io_durability`、安装后 `cot` 崩溃；两个维度的验证 agent 分别独立复现了完整失败链。
- **两次验证分歧**：#27 首跑验证判 CONFIRMED、续跑验证判 REFUTED。采纳 REFUTED（论据更完整：tick 取整已通过 `round_to_tick` 共享；fallback 差异是 `pricing.py:64` 文档化的调用方契约而非漂移；测试 pin 现有方法名）。保留在报告中供追溯。

## 建议实施顺序

1. **立刻（小改动）**
   - 打包修复：`io_durability` 加入 `py-modules`（#3，一行修复）
   - 文档三连修：HANDOFF 测试引用（#18）/ coverage 基线（#19）/ PROJECT_GUIDE（#20 + #39）
   - 删除 `test_p1_second_pass.py` 严格重复（#17 的一部分）
2. **第二批（不变量收口，防未来 bug）**
   - 结算谓词统一（#8）→ 快照 resolver 提取（#6 与 #10 为同一问题）→ premium 费用口径（#11）
   - MM divergence 门接进执行路径（#9）→ `execute_rebalance` 接受预计算 plan（#7）
   - 配置默认值三层收口 + 依赖四源合一（#22、#21）
3. **第三批（结构性，收益最大）**
   - `OptionsRebalancer` 拆分（#2）→ `paper.py` 迁出 `execution/`（#1）
   - 因子层搬出 `backtest/`（#5）→ `common.py` 归位（#33）
   - 同名模块改名（#16）+ 测试文件重组（#17）+ strategy 微模块合并（#14）

## 发现索引

| # | 维度 | 标题 | 严重度 | 工作量 | 裁定 |
|---|---|---|---|---|---|
| 1 | 架构与分层 | execution-package-conflates-paper-sim-and-live-infra | 高 | 中 | CONFIRMED |
| 2 | 巨型文件与函数 | deribit-executor-rebalancer-god-class | 高 | 中 | CONFIRMED |
| 3 | 过度碎片化与命名 | io_durability.py is a root py-module absent from wheel packaging — installed `cot` entry point crashes on import | 高 | 小 | CONFIRMED |
| 4 | 配置与打包 | wheel-is-broken-io_durability-missing-from-py-modules | 高 | 小 | CONFIRMED |
| 5 | 架构与分层 | strategy-backtest-package-cycle-factor-layer-lives-in-backtest | 中 | 中 | CONFIRMED |
| 6 | 架构与分层 | anti-lookahead-snapshot-selection-duplicated-on-live-path | 中 | 小 | CONFIRMED |
| 7 | 架构与分层 | execute-path-plans-twice-shown-plan-may-differ-from-executed | 中 | 小 | CONFIRMED |
| 8 | 重复逻辑与不变量漂移 | expiry predicate drifted between the three settlement scanners (timestamp vs date-only) | 中 | 中 | CONFIRMED |
| 9 | 重复逻辑与不变量漂移 | live MM gating split across two divergent gates; the local-vs-API divergence fail-closed only runs in the --account display path | 中 | 中 | CONFIRMED |
| 10 | 重复逻辑与不变量漂移 | anti-lookahead as-of snapshot + decision-timestamp logic duplicated between live executor and orchestrator | 中 | 小 | CONFIRMED |
| 11 | 重复逻辑与不变量漂移 | premium pool fee basis diverges: research credits gross mark, live reconciliation credits net of exchange fees | 中 | 中 | CONFIRMED |
| 12 | 巨型文件与函数 | run-trade-imports-root-research-scripts-and-duplicates-day-slice | 中 | 中 | CONFIRMED |
| 13 | 巨型文件与函数 | wheel-py-decomposition-stopped-halfway | 中 | 中 | CONFIRMED |
| 14 | 过度碎片化与命名 | strategy/ is over-fragmented: 7 micro-modules of 25-47 lines each with exactly one production caller | 中 | 中 | CONFIRMED |
| 15 | 过度碎片化与命名 | actions vs intents vs wheel_ops: three near-synonymous module names, and intents decodes StrategyActionType as raw strings | 中 | 中 | CONFIRMED |
| 16 | 过度碎片化与命名 | Same basename in four package pairs: two live_state, two premium, two executor, two perp | 中 | 中 | CONFIRMED |
| 17 | 测试结构与文档失实 | test-suite-regroup-audit-epoch-filenames | 中 | 中 | CONFIRMED |
| 18 | 测试结构与文档失实 | handoff-and-adr-reference-nonexistent-test-files | 中 | 小 | CONFIRMED |
| 19 | 测试结构与文档失实 | coverage-baseline-ratchet-unenforced-and-already-drifted | 中 | 小 | CONFIRMED |
| 20 | 测试结构与文档失实 | project-guide-config-section-broken-and-stale | 中 | 小 | CONFIRMED |
| 21 | 配置与打包 | four-dependency-sources-dual-dev-lists-already-drifted | 中 | 小 | CONFIRMED |
| 22 | 配置与打包 | config-defaults-triplicated-no-defaults-layer | 中 | 中 | CONFIRMED |
| 23 | 架构与分层 | prepare-fill-state-computed-twice-per-confirmed-execution | 低 | 小 | CONFIRMED |
| 24 | 架构与分层 | test-shaped-defensive-fallbacks-in-production-money-path | 低 | 中 | CONFIRMED |
| 25 | 架构与分层 | two-live-state-modules-and-misplaced-reconciliation-predicates | 低 | 小 | CONFIRMED |
| 26 | 架构与分层 | pipeline-step-taxonomy-and-live-dataflow-docs-are-residue | 低 | 小 | CONFIRMED |
| 27 | 重复逻辑与不变量漂移 | perp limit-price path bypasses the shared build_limit_price it claims to be equivalent to | 低 | 小 | REFUTED |
| 28 | 重复逻辑与不变量漂移 | flat-0.50 theoretical-mark fallback hand-duplicated in three strategy valuation helpers, diverging from the engine's IV-inferred marks | 低 | 小 | CONFIRMED |
| 29 | 重复逻辑与不变量漂移 | aggregate short-Call BTC cover computed by hand at multiple sites instead of via strategy/lots helper | 低 | 小 | CONFIRMED |
| 30 | 巨型文件与函数 | margin-py-mixes-config-measurement-and-sizing-solver | 低 | 中 | CONFIRMED |
| 31 | 巨型文件与函数 | strategy-state-codec-and-reconciliation-in-one-file | 低 | 小 | CONFIRMED |
| 32 | 巨型文件与函数 | backtest-engine-hidden-creation-dates-state | 低 | 小 | CONFIRMED |
| 33 | 过度碎片化与命名 | common.py is the config-loading module, sitting outside and fighting the config/ package | 低 | 中 | CONFIRMED |
| 34 | 过度碎片化与命名 | data/deribit_history.py is API fetching living in the data-package; data/historical.py docstring claims snapshots.parquet but code writes snapshots.pkl | 低 | 小 | CONFIRMED |
| 35 | 过度碎片化与命名 | risk/ is a one-module, 69-line package whose two classes are pipeline siblings of execution/paper.py | 低 | 小 | CONFIRMED |
| 36 | 过度碎片化与命名 | Eight package __init__ facades (incl. a lazy __getattr__ in deribit) have zero consumers — every import goes to the leaf module | 低 | 小 | CONFIRMED |
| 37 | 测试结构与文档失实 | conftest-residual-duplication-and-unittest-boilerplate | 低 | 小 | CONFIRMED |
| 38 | 配置与打包 | legacy-margin-keys-silently-feed-live-gating-defaults | 低 | 小 | REFUTED |
| 39 | 配置与打包 | project-guide-config-reference-has-broken-fence-and-stale-values | 低 | 小 | CONFIRMED |
| 40 | 配置与打包 | audit-runner-scripts-tracked-as-docs | 低 | 小 | CONFIRMED |

---

## 架构与分层（architecture）

### 1. execution-package-conflates-paper-sim-and-live-infra

**严重度**：高 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `execution/__init__.py:1-9`
- `execution/paper.py:10`
- `execution/strategy_state.py:17-24`
- `deribit/executor.py:20-21`
- `deribit/perp.py:8`
- `risk/limits.py:9`
- `strategy/tail_engine/manager.py:12`
- `docs/PROJECT_GUIDE.md:158-159`

**发现描述**：

The execution/ package holds two unrelated halves: research/simulation infrastructure (paper.py, imported by strategy/tail_engine/manager.py:12 and orchestrator.py:14) and live-order infrastructure (orders.py, live_state.py, strategy_state.py, lock.py). Because importing any execution.* submodule first executes execution/__init__.py — which does `from execution.paper import Fill, PaperBroker` (line 3) — the two halves are transitively fused. paper.py imports risk.limits (line 10), which imports strategy.intents (risk/limits.py:9), which drags in the whole strategy domain (strategy.wheel etc. via strategy_state.py:17-24 in the other direction). Verified empirically in the repo venv: `import deribit.executor` loads 818 modules vs 316 for `deribit.rest` (delta 502), including strategy.wheel, execution.paper and risk.limits; an import spy confirmed the chain deribit.executor → execution/__init__ → execution.paper → risk.limits → strategy.*. Two concrete costs: (1) the real-money path (run_trade → deribit.executor → execution.orders) cannot be imported without the entire research/strategy graph, so any future heavy or broken research-only import leaks into (or breaks) live trading; (2) strategy ⇄ execution is a package-level cycle (strategy.tail_engine → execution.paper; execution.strategy_state → strategy.wheel/lots/premium), which blocks any extraction and makes the dependency direction unenforceable. Note the guide itself (PROJECT_GUIDE.md:158-159) assigns execution/paper.py to the '意图/风控/模拟成交' layer but execution/{live_state,strategy_state,lock} to the '实盘执行' layer — one physical package spanning two of the project's own documented layers.

**验证证据**：

Every claim independently verified. execution/__init__.py:3 does `from execution.paper import Fill, PaperBroker`, so importing any execution.* submodule (e.g. deribit/executor.py:20-21 importing execution.live_state/orders) executes the package init and transitively loads paper.py → risk.limits (paper.py:10) → strategy.intents (risk/limits.py:9). Reproduced in the repo venv: `import deribit.executor` loads 502 more modules than `deribit.rest` (818 vs 316), including execution.paper, risk.limits and 15 strategy.* modules; the chain deribit.executor → execution/__init__ → execution.paper → risk.limits → strategy.* was confirmed empirically. The package-level cycle is real: strategy/tail_engine/manager.py:12 and orchestrator.py:14 import execution.paper, while execution/strategy_state.py:17-24 imports strategy.lots/premium/wheel. The guide's own layer table (PROJECT_GUIDE.md §3.2) assigns execution/paper.py to the 意图/风控/模拟成交 layer and execution/{live_state,strategy_state,lock} to the 实盘执行 layer — one physical package spanning two documented layers. One overstatement: the suggestion claims execution/ can end up 'whose only downward dependencies are models/', but strategy_state.py inherently needs strategy.wheel/lots/premium for serialization, so the post-fix direction is execution → strategy (acyclic), not models-only. This does not weaken the core finding.

**修复建议**：

Move paper.py (paper trading simulation) out of execution/ — e.g. to a simulation/ package or alongside its only consumers under strategy/ or backtest/ — and stop re-exporting it from execution/__init__.py. Then define execution/ as pure live-order infrastructure (orders, fills, live_state, strategy_state, lock) whose only downward dependencies are models/. This breaks the strategy⇄execution cycle and makes the live path's import surface (deribit + execution + models only) both small and testable. The one-module split also unlocks the deribit→execution dependency direction question (deribit/executor.py:20-21 currently pulls persistence-side helpers for positions_match/position_residuals).

---

### 5. strategy-backtest-package-cycle-factor-layer-lives-in-backtest

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/tail_engine/cli.py:8`
- `backtest/walk_forward.py:26`
- `backtest/research/factors.py:10`
- `docs/PROJECT_GUIDE.md:154-157`

**发现描述**：

strategy ⇄ backtest is a package-level cycle: strategy/tail_engine/cli.py:8 imports build_factor_frame from backtest.research.factors, while backtest/walk_forward.py:26 imports simulate_wheel_with_tail from strategy.tail_engine.orchestrator, and backtest/research/factors.py:10 imports strategy.regime. Root cause: the factor layer that the guide documents as its own layer above 策略 (PROJECT_GUIDE.md §3.2 row '因子：strategy/regime.py' plus step2) physically lives inside the backtest package (backtest/research/factors.py). Every consumer therefore either cycles back into strategy (walk_forward) or reaches across into backtest (tail_engine/cli). Consequence: neither package can be extracted, tested, or versioned independently, and the documented layer table ('因子' above '策略' above '回测') has no counterpart in the import graph — the only enforced direction is models/accounting ← everything.

**验证证据**：

All three cycle edges verified: strategy/tail_engine/cli.py:8 imports build_factor_frame from backtest.research.factors; backtest/walk_forward.py:26 imports simulate_wheel_with_tail from strategy.tail_engine.orchestrator; backtest/research/factors.py:10 imports strategy.regime. So strategy ⇄ backtest is a genuine package-level cycle. The layering mismatch is also verified: PROJECT_GUIDE §3.2 orders layers 数据 → 因子 → 策略 → … → 回测, with the 因子 row naming step2_factor.py and strategy/regime.py, while the actual factor implementation (build_factor_frame/atm_iv_from_snapshot) physically lives in backtest/research/factors.py. The codebase itself acknowledges this edge is a problem: strategy/tail_engine/__init__.py uses a lazy __getattr__ specifically because 'cli 顶部依赖 backtest.research.factors（重研究链路）' — a mitigation for the symptom, not the cycle. Move is mechanical (4 importers: step2_factor, walk_forward, backtest/research/__init__, tail_engine/cli); run_trade's live path reaches the heavy edge anyway via run_trade/executor.py:33.

**修复建议**：

Give the factor frame a home consistent with its documented layer: move build_factor_frame/atm_iv_from_snapshot out of backtest/research/factors.py into its own package (e.g. data/factors.py or a factors/ package, depending only on models + strategy.regime), then have backtest.research and strategy.tail_engine.cli both depend on it one-way. walk_forward's dependency on strategy.tail_engine.orchestrator is inherent (backtest runs the strategy) and can stay, but the inverse edge (strategy→backtest) must go.

---

### 6. anti-lookahead-snapshot-selection-duplicated-on-live-path

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/executor.py:44-71`
- `strategy/tail_engine/orchestrator.py:283-313`
- `run_trade/executor.py:34-39`

**发现描述**：

The as-of decision-snapshot rule — build snap_by_date, fall back to the latest strictly-prior snapshot, restamp with decision_ts, fail closed if no prior exists (the P2-24 anti-lookahead invariant) — is implemented twice: run_trade/executor.py:44-71 (_snapshot_for_decision) and strategy/tail_engine/orchestrator.py:298-313 (inside simulate_wheel_with_tail), including identical datetime/decision_hour_utc construction (executor.py:51-55 vs orchestrator.py:283,300-302) and an identical prior-filter list comprehension (executor.py:62-65 vs orchestrator.py:307-310). The live module also imports the private helper _restamp_snapshot across the package boundary (run_trade/executor.py:35 from strategy.tail_engine.orchestrator). This is a correctness-critical invariant (lookahead on the live path = trading on future option chains), currently kept honest only by parallel comments; any edit to one copy (e.g. tightening the fail-closed rule) will silently not apply to the other.

**验证证据**：

Verified the duplication line by line. run_trade/executor.py:51-55 and orchestrator.py:283,300-302 construct decision_hour_utc/decision_ts identically from cfg['wheel']['decision_hour_utc'] (default 9); executor.py:57-59 and orchestrator.py:285 build the same snap_by_date normalize map; executor.py:62-65 and orchestrator.py:307-310 use the identical prior-filter list comprehension (`pd.Timestamp(s.timestamp).tz_localize(None).normalize() <= date`); both call _restamp_snapshot(prior[-1], decision_ts). The private cross-package import is verified at run_trade/executor.py:35 (`from strategy.tail_engine.orchestrator import _restamp_snapshot, ...`). One imprecision: the fail-closed branch is NOT duplicated — the live copy raises RuntimeError (executor.py:66-69) while the backtest copy `continue`s (orchestrator.py:311-312), as the finding's own quote of the comment acknowledges; a shared helper would need to return None and let callers decide. The as-of selection + restamp core (~12 lines of a correctness-critical P2-24 invariant) is duplicated, which is the load-bearing claim.

**修复建议**：

Promote a single public function in strategy/tail_engine/orchestrator.py (or a small strategy/decision_snapshot.py) — e.g. resolve_decision_snapshot(snapshots, date, decision_hour_utc) -> (snap, day) — that both simulate_wheel_with_tail's loop and run_trade/_snapshot_for_decision call. Delete the duplicated body and the private _restamp_snapshot import; pin the fail-closed behavior with one shared test instead of two.

---

### 7. execute-path-plans-twice-shown-plan-may-differ-from-executed

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/executor.py:360-366`
- `deribit/executor.py:774-781`

**发现描述**：

On --execute, run_strategy calls rebalancer.plan_rebalance(opt_target) at run_trade/executor.py:360 purely for logging (lines 362-366), then _execute_live_target (line 382) calls rebalancer.execute_rebalance(...), whose first act is `plan = self.plan_rebalance(target_positions)` (deribit/executor.py:781). Each plan_rebalance re-fetches public/ticker and public/get_instrument per instrument (deribit/executor.py:144-157, 235-246), so the execute path performs the full planning REST fan-out twice and re-derives limit prices, quantized amounts, and the Phase-B dependency gate from a second, later market snapshot. The plan the operator saw approved is not guaranteed to be the plan executed — prices/amounts can differ between the two passes — and on a rate-limited private API the doubled public fan-out adds avoidable latency right before order submission.

**验证证据**：

Verified: run_trade/executor.py:360 calls rebalancer.plan_rebalance(opt_target) and uses the result only for logging (lines 362-366); the execute path then calls _execute_live_target → rebalancer.execute_rebalance (run_trade/executor.py:215), whose first act is `plan = self.plan_rebalance(target_positions)` (deribit/executor.py:781). plan_rebalance fans out per instrument to _book (public/ticker, deribit/executor.py:144-157) and _instrument_rules → _instrument_info (public/get_instrument, 235-246) with no caching anywhere, and re-runs _apply_hedge_dependency_gate (561) — so the full planning REST fan-out plus Phase-B gate runs twice on --execute, from two different market snapshots, and the logged plan is not the plan executed. One overstatement: there is no operator approval gate — run_trade/cli.py --execute launches run_strategy(execute=True) directly, so the first plan is 'logged', not 'approved'. Post-trade positions_match bounds the divergence risk, but the doubled public fan-out and shown-vs-executed inconsistency are real on the money path.

**修复建议**：

Make the seam explicit: let execute_rebalance accept an optional precomputed RebalanceResult (or a plan_rebalance result) and skip its internal re-plan when provided; run_strategy then logs and executes the same object. Alternatively drop the pre-plan on the execute path and log the orders from the result that execute_rebalance returns — but keep --plan's single-plan behavior intact.

---

### 23. prepare-fill-state-computed-twice-per-confirmed-execution

**严重度**：低（原判 中，验证修正） ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/executor.py:262-282`
- `run_trade/live_state.py:88-123`

**发现描述**：

In _execute_live_target, the state-advance pipeline (disk load → fill dedup → cashflow accumulation) runs twice per confirmed execution: run_trade/executor.py:266 calls `previous, new_fills, all_fills, expected_cf = _prepare_fill_state(fills)` for the reconcile step, and then line 282 calls _persist_live_state(...), which internally repeats the identical call — `previous, _new_fills, all_fills, option_cashflow = _prepare_fill_state(fills)` (run_trade/live_state.py:101) — including a second LiveExecutionState.load() from disk and a second dedup pass. The comment at executor.py:264-266 claims '状态推进唯一归 _prepare_fill_state … 收口后 executor 只消费返回值', but the function signature was never extended to receive the computed values, so the consumer relationship is one-way redundant: executor pays for a computation that _persist_live_state immediately discards and redoes. Beyond the wasted IO on the money path, there are now two independent `previous`/`all_fills` derivations in one code path — if one call site ever passes different fills, premium accounting and persisted state diverge silently.

**验证证据**：

Verified: run_trade/executor.py:266 computes `previous, new_fills, all_fills, expected_cf = _prepare_fill_state(fills)`, then line 282 calls _persist_live_state(..., fills=fills, ...), which at run_trade/live_state.py:101 repeats the identical call `previous, _new_fills, all_fills, option_cashflow = _prepare_fill_state(fills)` — including a second LiveExecutionState.load() disk read and second dedup pass (live_state.py:75-85). The comment at executor.py:264-266 claims the state-advance was collapsed into _prepare_fill_state with 'executor 只消费返回值', but nothing was extended to pass the computed tuple through. Downgrading to low because: today both call sites pass the exact same `fills` list with no intervening save, so results are provably identical — the divergence scenario is hypothetical; the concrete waste is one small JSON read plus a dedup over a short list, once per confirmed execution. Real but cheap-to-fix redundancy, not a medium-severity defect.

**修复建议**：

Extend _persist_live_state to accept the already-computed tuple (previous, all_fills, option_cashflow — or a small dataclass) and delete its internal _prepare_fill_state call; _execute_live_target passes through what it computed at line 266. Keep _prepare_fill_state as the single entry point, now called exactly once per execution.

---

### 24. test-shaped-defensive-fallbacks-in-production-money-path

**严重度**：低（原判 中，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `deribit/executor.py:195-201`
- `deribit/executor.py:277-289`
- `deribit/perp.py:20-31`

**发现描述**：

Live execution code carries production branches whose only stated justification is tests bypassing __init__: (1) deribit/executor.py:196 `schedule = getattr(self, '_fee_schedule', None) or FeeSchedule.from_config(None)` with comment '测试与 __new__ 构造的实例可能未走 __init__' — on the real path this masks a construction bug as a silent fee-estimate downgrade (fee_source='estimated' on fills that should use the configured schedule); (2) PerpExecutor._instrument_info is a class-level mutable default (deribit/perp.py:22) '绕过 __init__ 构造的实例（测试）也能安全惰性拉取', which also means the cache is shared across all instances created without __init__; (3) deribit/executor.py:277-289 keeps static delegates _select_tick/_round_price explicitly '仅为保留既有调用点（含测试 pin 的方法名）' — production API surface maintained for test-name stability, with tests in tests/test_build_order_decomposed.py and tests/test_property_invariants.py pinning the delegating methods rather than deribit/pricing.py where the logic actually lives. This is the residue of the 'final decomposition' commit: the seam moved to pricing.py but the object's public/tested surface did not follow, so future readers must reason about three places to know what a limit price really is.

**验证证据**：

Core facts verified: deribit/executor.py:195-196 carries the getattr(self, '_fee_schedule', None) fallback with the comment '测试与 __new__ 构造的实例可能未走 __init__'; deribit/perp.py:22 declares class-level `_instrument_info: dict | None = None` justified by '绕过 __init__ 构造的实例（测试）也能安全惰性拉取'; deribit/executor.py:277-290 keeps _select_tick/_round_price static delegates explicitly '仅为保留既有调用点（含测试 pin 的方法名）'; tests/test_build_order_decomposed.py and tests/test_property_invariants.py:117 pin those delegates, and tests/conftest.py:113 constructs via OptionsRebalancer.__new__. Two corrections: (1) the claim that the _instrument_info cache 'is shared across all instances created without __init__' is false — perp.py:288 assigns to self, creating an instance attribute that shadows the class default (verified experimentally: two instances get separate caches, class attr stays None); the class-level default is only a sentinel. (2) The 'masks a construction bug' impact is hypothetical on the real path: both production constructions go through __init__ (run_trade/cli.py:85, run_trade/live_state.py:158), and the estimated-fee branch is itself a documented P0-3 fail-safe flagged with fee_source='estimated'. Genuine architecture-cleanliness finding (production API surface shaped by test construction), but low severity.

**修复建议**：

Make tests construct executors through the real __init__ (a cfg fixture) or an explicit classmethod-for-tests, then delete the getattr(self, '_fee_schedule', ...) fallback and the class-level _instrument_info default (make it an instance attribute initialized in __init__). Repoint the _select_tick/_round_price tests at deribit.pricing functions and remove the delegating staticmethods from OptionsRebalancer.

---

### 25. two-live-state-modules-and-misplaced-reconciliation-predicates

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `execution/live_state.py:91-135`
- `run_trade/live_state.py:1-20`
- `deribit/executor.py:20`

**发现描述**：

Two modules named live_state.py exist in adjacent packages with different meanings: execution/live_state.py is the persistence domain model (LiveExecutionState dataclass + atomic save) that also hosts the pure position-comparison predicates positions_match/position_residuals (lines 91-135), while run_trade/live_state.py is the application service (state collection, _prepare_fill_state, _persist_live_state, adopt, _prepare_live_context) — header '从原 run_trade.py 原样迁出' shows the split followed the old file, not a responsibility boundary. Two concrete frictions: (1) identical module names make imports and grep navigation ambiguous (from execution.live_state import LiveExecutionState vs from run_trade.live_state import _persist_live_state appear side by side in run_trade/executor.py:16,24); (2) positions_match/position_residuals are pure reconciliation logic with no persistence coupling, yet they live in the persistence module and are consumed upward by the exchange adapter (deribit/executor.py:20 imports them for post-trade verification), so deribit/ depends on a state-persistence module for pure math.

**验证证据**：

Verified both modules and their roles: execution/live_state.py is the persistence domain model (LiveExecutionState dataclass, atomic save via io_durability, load_with_bak) that also hosts the pure predicates positions_match (91-111) and position_residuals (114-135) — these depend only on models.instruments/models.option_math and have zero persistence coupling; run_trade/live_state.py is the application service (_actual_positions, _prepare_fill_state, _persist_live_state, adopt_live_state, _prepare_live_context) with the header '从原 run_trade.py 原样迁出'. The name collision is real and visible side by side in run_trade/executor.py:16 (`from execution.live_state import LiveExecutionState, positions_match`) vs line 24 (`from run_trade.live_state import ...`). The upward dependency is verified: deribit/executor.py:20 imports both predicates from the persistence module for post-trade verification (used at 798, 815, 826). The split is purely mechanical (3 production importers + tests/test_live_execution.py:12); low severity is appropriate.

**修复建议**：

Move positions_match/position_residuals into a dedicated execution/reconciliation.py (models-only dependencies) and update the three importers (deribit/executor.py, run_trade/executor.py, execution/__init__). Optionally rename run_trade/live_state.py to something like live_state_service.py or state_service.py so the two layers stop sharing a name; the persistence-vs-service boundary is sound, it just is not expressed by the current naming.

---

### 26. pipeline-step-taxonomy-and-live-dataflow-docs-are-residue

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_all.py:7-10`
- `step2_factor.py:24-49`
- `docs/PROJECT_GUIDE.md:383`
- `docs/PROJECT_GUIDE.md:146`
- `docs/PROJECT_GUIDE.md:803`

**发现描述**：

The four-step pipeline story no longer matches the code. (1) Steps 1/2/4 are root-level script-modules (step1_data.py, step2_factor.py, step4_backtest.py, in pyproject py-modules) imported as libraries by run_trade/executor.py:31-32, while step3 lives inside strategy/tail_engine/cli.py — the numbering is historical (run_all.py:7-10 orders 1→2→3→4 across two different kinds of home). (2) step2 is a pipeline stage in name only: run_step2 writes nothing by default (factor.write_detail_csv, step2_factor.py:34-37) and the research pipeline's actual consumer recomputes the factor frame itself (strategy/tail_engine/cli.py:42 calls build_factor_frame rather than consuming run_step2's output); the only consumer of run_step2's return value is the live committed-strategy path (run_trade/executor.py:83), which re-runs the full-history factor computation per decision day. (3) The guide's live dataflow is stale: PROJECT_GUIDE.md:383 still states '实盘目标持仓 = positions.csv 最后一行' and the mermaid graph line 146 keeps an O3 --> EX edge (positions.csv → executor), but run_trade/ never reads WEIGHTS_PATH (verified by grep — the only readers are step4_backtest.py:38 and strategy/tail_engine/cli.py:63); the live path uses the committed strategy blob in execution_state.json or in-memory cold replay (run_trade/executor.py:123-176). Maintainers stepping from the guide to the code will look for a file handoff that no longer exists.

**验证证据**：

All sub-claims verified. (1) run_all.py:7-10 imports run_step1/run_step2/run_step4 from root script-modules and run_step3 from strategy.tail_engine.cli — steps 1/2/4 are root py-modules, step3 lives in a package. (2) run_step2 (step2_factor.py:24-49) writes nothing by default — config/default.yaml:24 sets `write_detail_csv: false` ('无程序化读者') — and strategy/tail_engine/cli.py:42 recomputes build_factor_frame itself rather than consuming step2's output; the only consumer of run_step2's return value is run_trade/executor.py:83, which re-runs full-history factor computation per decision day. (3) The guide is stale: PROJECT_GUIDE.md:383 states '实盘目标持仓 = positions.csv 最后一行' and the mermaid graph keeps `O3 --> EX` (line 146), but grep confirms run_trade never reads WEIGHTS_PATH — the only readers/writers are step4_backtest.py:38 (read) and strategy/tail_engine/cli.py:63 (write); the live target comes from the committed strategy blob in execution_state.json (_resolve_from_committed_strategy, run_trade/executor.py:74-120) or cold replay via run_step3(persist=False) (159-176), exactly as run_trade/cli.py:32-33 documents (P0-5/P2-28 changed the source; §7.3 and the graph were not updated). Docs + entry-surface residue, low severity is right.

**修复建议**：

Two cheap moves: (a) correct PROJECT_GUIDE.md (§7.3/§3.1) to describe the actual live target source — committed strategy in LiveExecutionState, with positions.csv feeding only step4 — and demote step2 to what it is (a gating log/audit report), or have run_step3 consume a factor frame passed in so run_all is genuinely pipelined; (b) if the step-numbering shell is kept, at least note in each root script's docstring which package owns the real implementation (step3 → strategy/tail_engine/cli), so the entry surface stops implying four symmetric root modules.

---

## 重复逻辑与不变量漂移（duplication）

### 8. expiry predicate drifted between the three settlement scanners (timestamp vs date-only)

**严重度**：中（原判 高，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/wheel_lifecycle.py:61`
- `strategy/tail_engine/lifecycle.py:61`
- `strategy/tail_engine/lifecycle.py:82-96`
- `backtest/engine.py:424-425`
- `models/option_math.py:97-98`

**发现描述**：

The same question — 'has this option settled?' — is answered by two different predicates in three hand-rolled scanners. (1) Wheel shorts: strategy/wheel_lifecycle.py:61 uses the precise timestamp rule `settlement_due(leg.quote.expiration_utc, date)` (Deribit 08:00 UTC, models/option_math.py:140-142). (2) Backtest engine: backtest/engine.py:424-425 uses the same timestamp rule via `expiry_timestamp_utc`. (3) Tail wings: strategy/tail_engine/lifecycle.py:61 uses the date-only rule `_expiry_dte(tail.expiry_str, context.date) != 0` (dte_at, models/option_math.py:97-98), and `_wings_excluding_settled` (lines 82-96) repeats the date-only rule for rollback. With the schema-legal setting `wheel.decision_hour_utc` in 0..7 (config/schema.py validates only 'nonnegative'), the same run settles and deletes an expired wing while the ITM short leg with the same expiry is kept as live — the book then mixes 'wing settled, short still open' for a full cycle, and `_rollback_wings_for_rejected_tail` resurrects by a different rule than settlement used. Each scanner also has its own idempotence mechanism (engine: `settled_ids` set of `symbol|expiry`; wheel: leg removal; tail: wing removal + `_wings_excluding_settled` patch for audit C2) — three separate patches for the same double-settlement bug class confirm the fragmentation. P1-11/R15 already had to align the settlement *price* across these paths; the time predicate is the remaining drift.

**验证证据**：

Independently verified the two predicates. wheel_lifecycle.py:61 uses the timestamp rule `settlement_due(leg.quote.expiration_utc, date)` (fallback expiry_timestamp_utc = 08:00 UTC, models/option_math.py:130-142); backtest/engine.py:424-425 and _option_past_settlement:635 use the same timestamp rule; tail_engine/lifecycle.py:61 and _wings_excluding_settled:82-96 use the date-only rule `_expiry_dte(expiry_str, date) != 0` where _expiry_dte = dte_at (helpers.py:46, clamps negative DTE to 0). config/schema.py:88 validates wheel.decision_hour_utc only as 'nonnegative', so 0..7 is schema-legal; at e.g. hour 3 propose_live_day calls run_wheel_day with date normalized+3h (orchestrator.py:154) so the wheel keeps the expired short while _manage_tail settles the same-expiry wing — the mixed book is real, and the three scanners use three different idempotence mechanisms (engine settled_ids 'symbol|expiry', wheel leg removal, tail wing del + rollback patch) as claimed. However the divergence window is only decision_hour_utc in 0..7: at the default 9 (config/default.yaml:64) and any hour >= 8 the predicates provably agree, and the 'decision must be after 08:00 UTC' requirement is documented in orchestrator.py:281-282, engine.py:89-91 and the schema cross-check comment. Drift confirmed; default-path breakage not, so high is inflated.

**修复建议**：

Extract one shared predicate in models/option_math.py, e.g. `is_settled(expiry_or_quote, decision_ts) -> bool` built on `settlement_due(expiry_timestamp_utc(...))` (accepting an optional per-instrument expiration_timestamp like OptionQuote.expiration_utc), and make wheel_lifecycle, tail_engine/lifecycle (`_settle_expired_wings` and `_wings_excluding_settled`), and backtest/engine `_settle_expired_options`/`_option_past_settlement` all call it. Keep per-scanner idempotence but derive the event id from one helper so the three formats (symbol|expiry vs settle:ds:symbol:contracts) cannot diverge silently.

---

### 9. live MM gating split across two divergent gates; the local-vs-API divergence fail-closed only runs in the --account display path

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/margin_gate.py:31-56`
- `deribit/portfolio_margin.py:73-109`
- `strategy/wheel.py:139-159`
- `run_trade/cli.py:112-126`
- `models/margin.py:52`

**发现描述**：

Two same-role implementations guard portfolio MM with different guarantee sets. (1) Execution path: run_trade/margin_gate.py `_projected_margin_allowed` calls `simulate_portfolio_mm` (API only), fail-closes on None / non-empty-portfolio-MM<=0, and compares vs `max_mm_pct_for(regime)`. Its own comment (lines 47-48) admits the stronger defense is not wired here: '带 divergence 容差的 portfolio_mm_btc 是独立防线但本调用点无 strategy shorts/tail 上下文'. (2) `deribit/portfolio_margin.portfolio_mm_btc` (lines 73-109) implements the local-model vs API divergence check with `mc.pm_divergence_tolerance` (models/margin.py:52) and fail-closed conservative selection — but its only caller is `run_trade/cli.show_account` (run_trade/cli.py:117), an informational command. So at the only moment money moves, a divergence between the local model (which sized the legs via `estimate_portfolio_mm`) and the exchange's PM is never detected; `pm_divergence_tolerance` is effectively dead config on the execute path. Compounding the confusion, the two wrappers are near-collision names with different semantics: `strategy.wheel.portfolio_margin_btc` (wheel.py:139-159, local-only, returns mm/utilization/limit) vs `deribit.portfolio_margin.portfolio_mm_btc` (local+API+divergence, returns mm/source).

**验证证据**：

Verified run_trade/margin_gate.py:31-56 calls API-only simulate_portfolio_mm, fails closed on None and on non-empty-target MM<=0, compares vs max_mm_pct_for(regime) (line 59), and its own comment (47-48) states the divergence-tolerant portfolio_mm_btc is 'an independent defense line but this call site lacks strategy shorts/tail context'. deribit/portfolio_margin.py:100-107 implements the divergence check against mc.pm_divergence_tolerance with conservative max() selection, but grep confirms its only production caller is run_trade/cli.py:117 inside show_account (the --account informational command); pm_divergence_tolerance is read nowhere else in production code. Name collision verified: strategy.wheel.portfolio_margin_btc (wheel.py:139-159, local-only, returns mm/utilization/limit) vs deribit.portfolio_margin.portfolio_mm_btc (local+API+divergence, returns mm/source). The execute path does still gate real API MM vs the limit, so this is a missing second defense rather than an absent gate — medium is the right severity, and the suggestion is feasible since run_strategy already holds proposed_strategy (executor.py:322) which could be deserialized for shorts/tail context.

**修复建议**：

Either pass the shorts/tail context (already available in run_strategy via the committed/proposed strategy and target_dict) into `_projected_margin_allowed` and route it through `portfolio_mm_btc` so divergence fail-closed applies before ordering, or delete `portfolio_mm_btc` and fold the divergence logic into the gate so only one MM gate exists. Rename the wrappers to remove the portfolio_margin_btc/portfolio_mm_btc collision.

---

### 10. anti-lookahead as-of snapshot + decision-timestamp logic duplicated between live executor and orchestrator

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/executor.py:44-71`
- `strategy/tail_engine/orchestrator.py:285-318`
- `strategy/tail_engine/orchestrator.py:139-154`
- `backtest/engine.py:92-94`
- `backtest/engine.py:275-279`

**发现描述**：

`run_trade/executor._snapshot_for_decision` (lines 44-71) and the inline block in `simulate_wheel_with_tail` (orchestrator.py:298-318) are line-for-line the same subtle algorithm: build `snap_by_date` from normalized snapshot timestamps, take the decision-day snapshot, else collect all prior snapshots, reject/continue when none exist, then `_restamp_snapshot(prior[-1], decision_ts)`. Only the failure branch differs (live raises RuntimeError, backtest `continue`s) — exactly the part most likely to be 'harmonized' wrongly by a future edit. The live copy's docstring cites the backtest-side P2-24 fix, i.e. the duplication already forced a manual cross-port once. The decision timestamp itself is constructed from `datetime(y, m, d, decision_hour_utc, tzinfo=UTC)` in three places (run_trade/executor.py:52-55, orchestrator.py:300-302, backtest/engine.py:276-279) with the default `9` re-hardcoded at four sites (run_trade/executor.py:51, orchestrator.py:139 and 283, engine.py:93) even though config/default.yaml:109 declares wheel.decision_hour_utc the single source of truth.

**验证证据**：

Verified run_trade/executor.py:44-71 (_snapshot_for_decision) and the inline block orchestrator.py:298-318 are the same algorithm: snap_by_date built from normalized snapshot timestamps, decision-day hit else collect all priors, none -> failure, else _restamp_snapshot(prior[-1], decision_ts). The only difference is the failure branch (RuntimeError vs continue), and the live docstring (executor.py:47-50) explicitly cites the backtest-side P2-24 fix — the duplication already forced one manual cross-port. Decision timestamp construction verified at executor.py:52-55, orchestrator.py:300-302 (datetime(y,m,d,decision_hour_utc, tzinfo=UTC)) and engine.py:276-279 (row_ts + Timedelta(hours=...)); the literal default 9 is re-hardcoded at executor.py:51, orchestrator.py:139, orchestrator.py:283 and engine.py:93 despite config/default.yaml declaring wheel.decision_hour_utc the single source of truth. The finding correctly preserves the intentional raise-vs-skip difference as an explicit parameter rather than harmonizing it away.

**修复建议**：

Extract one helper (e.g. `resolve_decision_snapshot(snapshots, date, decision_hour_utc, *, on_missing)`) returning (snapshot, decision_ts), with the missing-snapshot policy as an explicit parameter ('raise' for live, 'skip' for research). Add a `decision_timestamp(date, cfg)` helper in models/option_math.py or common.py owning the default-hour constant, and use it at all three construction sites.

---

### 11. premium pool fee basis diverges: research credits gross mark, live reconciliation credits net of exchange fees

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/wheel.py:239-250`
- `execution/strategy_state.py:267-280`
- `execution/fills.py:14-30`
- `accounting/premium.py:42-51`

**发现描述**：

Two paths maintain the same 'premium pool' quantity with different fee conventions. Research/simulation: `strategy/wheel._open_short` (wheel.py:239-250) credits `quote.mark * contracts` gross; trade fees never touch the pool (the step4 engine records them as separate OPTION_TRADE fee cashflows in backtest/engine.py:601-605, and `sync_pool_from_summary` re-derives the pool from PREMIUM_CASHFLOW events only, accounting/premium.py:21-35). Live: `execution/strategy_state.apply_fills_to_premium` (267-280) credits/debits via `option_fill_cashflow` (execution/fills.py:14-30), which subtracts the actual exchange fee from every fill. Consequence: `premium_pool` in wheel_journal (research) systematically overstates the live committed premium by cumulative fees, so the tail-hedge budget that research says is deployable is larger than what live will have — the exact quantity `premium_pct_to_tail` allocates from. There is also a second, related policy split: live debits with uncapped `force_debit` (strategy_state.py:279) while the strategy layer caps the same economically-identical buyback via `force_debit_capped(..., max_overdraft=max_negative_premium_btc)` (tail_engine/lifecycle.py:281-284).

**验证证据**：

Verified strategy/wheel.py:239,250 credits quote.mark * contracts gross with no fee; the backtest engine books fees only as part of OPTION_TRADE cashflow (engine.py:601-605) and accounting/premium.py:21-35 re-derives PremiumSummary from PREMIUM_CASHFLOW events exclusively, so the research pool stays gross. Live path execution/strategy_state.py:267-280 routes every fill through option_fill_cashflow (execution/fills.py:24-30, `gross - fee`), so the live committed pool is net of exchange fees. Since premium_pct_to_tail allocation (tail_engine/lifecycle.py:267) reads the pool, research systematically budgets more tail than live can fund — the same quantity with two conventions. The second split is also verified: live reconciliation debits via uncapped pool.force_debit (strategy_state.py:279) while the strategy layer caps the economically identical buyback overdraft via force_debit_capped(..., max_overdraft=max_negative_premium_btc) (tail_engine/lifecycle.py:281-284). Note uncapped reconciliation is arguably forced (the fill already happened on-exchange), which the finding's 'or document why' branch covers.

**修复建议**：

Pick one convention and centralize it: either charge the estimated `FeeSchedule.option_trade_fee_btc` to the pool at `_open_short`/buyback in the strategy layer (making research net like live), or make `apply_fills_to_premium` record fees in a separate pool field while keeping balance gross — and state the chosen convention in the PremiumPool docstring plus a parity test asserting research journal premium ≈ live premium for identical fills. Route live buyback debits through the same capped policy as the strategy layer, or document why reconciliation must be uncapped.

---

### 27. perp limit-price path bypasses the shared build_limit_price it claims to be equivalent to

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：REFUTED（不成立）

> ⚠️ 验证分歧：首跑验证 CONFIRMED，续跑验证 REFUTED，本报告采纳后者（见「验证证据」）。

**涉及文件**：

- `deribit/perp.py:235-239`
- `deribit/perp.py:249-277`
- `deribit/pricing.py:62-82`
- `deribit/executor.py:292-307`

**发现描述**：

Round 2 created `deribit/pricing.build_limit_price` as the single offset+tick-restyle primitive and its docstring (lines 67-69) says the perp can reuse it by passing `default_tick=DEFAULT_PERP_TICK`. The options side does (`deribit/executor._build_limit_price`, lines 292-307), but `PerpExecutor` still hand-composes the same pipeline: `_order_params` → `_limit_price` (perp.py:262-277, manual ask/bid selection with mark/index fallback plus `ref*(1±offset)`) → `_round_price_to_tick` (perp.py:249-260). The duplication has already drifted in the fallback convention: options fall back ask→mid / bid→mid (executor.py:302-304), perp falls back ask→mark-or-index / bid→mark-or-index (perp.py:272-277) with no documented reason for the difference. Any future fix to the offset/restyle order (e.g. the audit-D2 class of tick-boundary bugs) must now be applied twice, and the pricing.py contract comment is no longer true.

**验证证据**：

The factual observations are accurate but the drift interpretation is contradicted by the code. (1) The subtle part — direction-aware tick restyle — is already shared: PerpExecutor._round_price_to_tick (perp.py:249-260) calls deribit/pricing.round_to_tick and perp.py:265-268 documents behavioral single-pass equivalence (perps have no tick_size_steps, so select_tick always returns the base tick and build_limit_price's convergence loop is a no-op); what remains duplicated is the one-line offset multiply base*(1±offset) plus wrapper plumbing — trivial. (2) The claimed undocumented fallback drift is in fact explicitly documented as caller-owned: pricing.py:64 states '参考价由调用方选择（期权：ask/bid-or-mid；永续：ask/bid-or-mark/index）', and the options-side docstring (executor.py:296-300) explains the mid rationale; build_limit_price deliberately does not own reference selection, so the perp resolving ask/bid-or-mark/index is the designed contract, not drift. (3) The pricing.py comment ('perp 传 default_tick=DEFAULT_PERP_TICK 即可复用') states reusability as guidance, not that perp currently calls it — 'no longer true' is a misreading. (4) Deleting _round_price_to_tick would break tests that pin it directly (tests/test_deribit_execution.py:254-262 pins buy 101101.3->101101.5 / sell->101101.0; test_build_order_decomposed.py:146).

**修复建议**（REFUTED 项，建议仅供参考）：

Make `PerpExecutor._limit_price` only resolve the reference price (ask/bid, mark-or-index fallback) and delegate offset + tick restyle to `build_limit_price(action=..., ref=..., offset_pct=..., info=self._fetch_instrument_info(), default_tick=DEFAULT_PERP_TICK)`; delete `_round_price_to_tick`. Document the mid-vs-mark fallback difference in pricing.py or unify it behind a parameter.

---

### 28. flat-0.50 theoretical-mark fallback hand-duplicated in three strategy valuation helpers, diverging from the engine's IV-inferred marks

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/wheel_ops.py:48-51`
- `strategy/tail_engine/helpers.py:55-58`
- `strategy/tail_engine/helpers.py:61-67`
- `backtest/research/backtest.py:22-44`

**发现描述**：

When a snapshot lacks a quote, the strategy layer revalues legs with a flat 50% IV in three separately-written copies: `wheel_ops._refresh_option_quote` (`iv = quote.mark_iv or 0.50`, wheel_ops.py:48), `_tail_value_btc` (`iv = tail.mark_iv or 0.50`, helpers.py:57), and `_symbol_price_btc` (hard-coded `theoretical_mark_btc(symbol, spot, date, 0.50)`, helpers.py:67). Meanwhile the backtest engine marks the same instruments through `backtest/research/backtest._infer_iv` (lines 22-44), which infers IV from nearest-strike/nearest-DTE quotes on the same snapshot. So on a day where a delisted wing is missing from the chain, the wheel journal values it with flat 0.50 IV while the engine's MTM/NAV uses the inferred IV — two different valuations of the same contract in the same run, and the discrepancy scales exactly when IV is extreme (the moments this system cares about).

**验证证据**：

Verified the three copies: strategy/wheel_ops.py:48 `iv = quote.mark_iv or 0.50`, strategy/tail_engine/helpers.py:57 `iv = tail.mark_iv or 0.50`, and helpers.py:67 hard-coded `theoretical_mark_btc(symbol, spot, date, 0.50)`. The engine side is verified at backtest/research/backtest.py:22-44 (_infer_iv infers IV from same-type/same-expiry nearest-strike quotes) used by build_mark_matrix at line 68. Both layers run in the same step3->step4 pipeline, so on a missing quote (delisted wing) the strategy journal values the contract at flat 0.50 IV while engine MTM/NAV uses the inferred IV — two valuations of the same contract in one run, with the gap widening exactly at extreme IV. No existing test or comment documents an intentional reason for the divergence, and _infer_iv has no other caller that would resist the move. Low severity is appropriate: it only manifests when a quote is absent from the snapshot.

**修复建议**：

Add one shared fallback revaluation helper (e.g. in strategy/wheel_ops.py or models/option_math.py) taking (quote_or_symbol, snap, spot, date, iv_fallback) that first tries the snapshot, then infers IV from same-type/same-expiry quotes (reusing the _infer_iv logic, moved out of backtest/research), then falls back to a single named constant DEFAULT_FALLBACK_IV. Use it from _refresh_option_quote, _tail_value_btc, _symbol_price_btc and build_mark_matrix.

---

### 29. aggregate short-Call BTC cover computed by hand at multiple sites instead of via strategy/lots helper

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/wheel_lifecycle.py:127-132`
- `strategy/wheel_lifecycle.py:197-201`
- `strategy/lots.py:77-79`

**发现描述**：

The cover-conservation quantity 'sum of open short-Call notional in BTC' is re-derived inline twice inside wheel_lifecycle — `remaining_call_btc` in `_close_itm_call_perp` (lines 127-131) and `preexisting_call_btc` in `_open_put_takeover_perp` (lines 197-201) — both as the same generator `sum(leg.contracts * OPTION_CONTRACT_SIZE_BTC for leg in st.shorts if leg.option_type == "C" and leg.contracts > 0)`. The designated helper `strategy/lots.aggregate_short_contracts` (lots.py:77-79) exists but returns contracts, not BTC, which is why each site re-rolls the multiplication by OPTION_CONTRACT_SIZE_BTC (the same constant is also re-applied at the covered-call sites in wheel.py:249 and lifecycle.py:99). If contract-size semantics ever change (e.g. non-BTC settle_ccy), the cover invariant must be patched at 4+ scattered sites; a missed one silently breaks the Call-cover cap that audits E4/F1/L2 were about.

**验证证据**：

Verified the identical generator expression `sum(leg.contracts * OPTION_CONTRACT_SIZE_BTC for leg in st.shorts if leg.option_type == "C" and leg.contracts > 0)` appears twice in the same file — wheel_lifecycle.py:127-131 (remaining_call_btc in _close_itm_call_perp) and 197-201 (preexisting_call_btc in _open_put_takeover_perp) — guarding the audit E4/F1/L2 Call-cover invariant. The designated helper strategy/lots.aggregate_short_contracts (lots.py:77-79) returns contracts only, and lots.py:93 already composes exactly the missing concept (`aggregate_short_contracts(shorts, "C") * option_contract_size_btc` inside call_cover_capacity_btc), showing the BTC aggregate is a recognized reusable unit that the two lifecycle sites re-roll by hand. Single-leg multiplications at wheel.py:249, wheel_lifecycle.py:99/177 and wheel_ops.py:66 would not be subsumed by the aggregate helper (they are single-leg, not aggregates), so the '4+ sites' framing overstates slightly — but the two verbatim duplicates plus an almost-fitting helper justify a small cleanup. Low severity appropriate.

**修复建议**：

Add `aggregate_short_contracts_btc(shorts, option_type) -> float` (or a `contract_size` parameter on the existing helper) in strategy/lots.py next to OPTION_CONTRACT_SIZE_BTC, and replace the inline generator expressions in wheel_lifecycle (both sites), wheel.py:249, and lifecycle.py:99 with it.

---

## 巨型文件与函数（god-files）

### 2. deribit-executor-rebalancer-god-class

**严重度**：高 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `deribit/executor.py:88-835`
- `run_trade/executor.py:360`
- `run_trade/executor.py:215`

**发现描述**：

OptionsRebalancer (deribit/executor.py:88-835, ~750 lines, 35 methods) stacks six distinct responsibilities in one class: (1) REST read adapters (get_account_summary/get_positions/get_open_orders, L111-142) plus market-data (_book/_mid_from_book, L144-165); (2) fee accounting with its own REST call and estimation fallback (_fill_fee_btc/_with_fee, L167-214); (3) instrument grid/quantization (_instrument_rules/_instrument_info/_round_amount_down/_quantize_amount/_order_skip_reason, L216-246, 259-402); (4) planning incl. the Phase-B hedge-dependency gate (_build_order/_plan_instrument_orders/_apply_hedge_dependency_gate/plan_rebalance, L327-580); (5) order lifecycle execution with barrier orchestration (_order_params/_execute_single_order/_handle_order_exception/_handle_not_confirmed/_record_fill/_on_fill_outcome/_execute_orders, L583-772); (6) post-trade reconciliation (execute_rebalance's open-orders guard, positions_match, residual reporting, L774-835). This is not aesthetic: the class shape has an observable live-path cost. run_trade/executor.py:360 calls plan_rebalance() to log the plan, then _execute_live_target -> execute_rebalance() re-plans internally (deribit/executor.py:781) because execute_rebalance accepts no precomputed plan. Each planning pass re-fetches account summary + positions (L545) and per-instrument public/ticker + get_instrument (L428-433), so the live path pays 2x market-data latency and the plan the operator just reviewed is NOT necessarily the plan executed (book can move between passes). Additionally, production code is contorted around the test factory's __new__ construction: five getattr defensive defaults (L196, 311, 802, 819, 829) exist only because tests/conftest.py:113 builds instances via OptionsRebalancer.__new__ and setattr, so a config default (rebalance_threshold 0.1) is duplicated in prod getattr, __init__, and conftest.

**验证证据**：

Independently verified: AST count gives OptionsRebalancer 748 lines / 35 methods (deribit/executor.py L88-835) covering REST adapters (L111-142), market data (_book/_mid_from_book L144-165), fee accounting (_fill_fee_btc/_with_fee L167-214), instrument quantization (L216-275), planning + hedge gate (L327-580), execution lifecycle with Phase-B barrier (L582-749), and reconciliation (L774-835). The live-path cost is real: run_trade/executor.py:360 calls plan_rebalance(opt_target) for logging, then _execute_live_target calls execute_rebalance (run_trade/executor.py:215) which re-plans internally (deribit/executor.py:781 'plan = self.plan_rebalance(target_positions)'), re-fetching account summary + positions (_account_snapshot L404-416) and per-symbol public/ticker + get_instrument (L428-433) — 2x market-data fetch and no way to pass the reviewed plan. All five getattr test-shaped defaults verified at L196, L311, L802, L819, L829; production only constructs via __init__ (run_trade/live_state.py:158, run_trade/cli.py:85) while tests/conftest.py:113 builds via __new__ + setattr, duplicating rebalance_threshold=0.1 in getattr, __init__ (L105), and conftest (L121). Plan/execute seam split is viable; the only counterargument (re-planning gives fresher prices before execution) supports adding execute_plan(plan), not the status quo.

**修复建议**：

Split along the plan/execute seam: (a) RebalancePlanner owning _account_snapshot, _plan_instrument_orders, _build_order, _order_skip_reason, quantization/rules and the hedge gate (L327-580 plus helpers); (b) OrderExecutor owning _order_params, _execute_single_order, exception recovery, _record_fill/_on_fill_outcome and the barrier loop _execute_orders (L583-772); (c) OptionsRebalancer reduced to REST read adapters + fee recording + a facade. Add execute_plan(plan) so execute_rebalance(target) becomes a thin plan+execute_plan composition, and change run_trade/executor.py to plan once and pass the plan through (kills the double fetch and the reviewed-plan-vs-executed-plan skew). Move the pure tick/price shims (_select_tick/_round_price/_build_limit_price, L281-307) out entirely by retargeting the tests that pin them at deribit/pricing.py. Replace the five getattr(self, ...) defaults by giving conftest.make_rebalancer a minimal real cfg (or a for_testing classmethod) so production no longer carries test-shaped fallbacks.

---

### 12. run-trade-imports-root-research-scripts-and-duplicates-day-slice

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `run_trade/executor.py:31-33`
- `run_trade/executor.py:74-120`
- `run_trade/executor.py:193-297`
- `run_trade/executor.py:298-394`

**发现描述**：

The live trading path imports the pipeline's step functions from three different homes: run_trade/executor.py:31-32 imports run_step1/run_step2 from the ROOT research scripts step1_data.py/step2_factor.py, while step3 lives inside the strategy package as strategy/tail_engine/cli.py:run_step3 (imported at L33). PROJECT_GUIDE section 4 states the research layer should not depend on top-level scripts, yet the real-money path hard-depends on them; 'step3' is not a sibling of step1/step2 despite the guide's section 3.1 diagram showing S1L/S2L/S3L as peers. The split also causes logic duplication: _resolve_from_committed_strategy (run_trade/executor.py:81-98) hand-rolls exactly what the cold-start path does inside tail_engine (load cache, build/get factor frame, index iv_rank/atm_iv/regime/price-history by decision day) with its own fallback branch (day missing -> iloc[-1]); orchestrator.py already has a _series_value helper for the same job, so the committed-day and cold-start paths can drift independently. Within the same file, the two long functions mix concerns: _execute_live_target (L193-297, 105 lines) interleaves options-then-perp sequencing, fill collection, final match check, partial-state persistence (L248-258) and success-path strategy reconciliation + confirmed persistence (L262-293) — two structurally parallel _persist_live_state calls differing only in status/commit fields; run_strategy (L298-394, 97 lines) mixes dry_run pinning, step1/2 execution, target resolution, ~25 lines of inline human-readable logger.info formatting (L336-346, 362-366, 377-378) and the plan/execute branch.

**验证证据**：

Verified: run_trade/executor.py:31-32 imports run_step1/run_step2 from root scripts step1_data.py/step2_factor.py while step3 comes from strategy/tail_engine/cli.py (L33). PROJECT_GUIDE section 4 module map shows step2's pure functions already extracted to backtest/research/factors.py ('step2_factor.py # 因子（纯函数在 backtest/research/factors.py）'), and run_step2 is indeed mostly a logging shell over build_factor_frame — the executor even comments 'run_step2 内部已 build_factor_frame 并落盘，直接复用返回值' (L83), i.e. the live path consumes the packaged function via the research-script shell. Day-slice duplication verified: _resolve_from_committed_strategy (L87-99) hand-rolls iv_rank/atm_iv/regime/price_history day indexing with iloc[-1] fallback, while orchestrator.py:32-36 _series_value does the same job for the research loop (used at L315-318). Both long functions verified: _execute_live_target L193-295 with two structurally parallel _persist_live_state calls (L248 partial / L282 confirmed), run_strategy L298-394 with ~25 lines of inline logger.info formatting (L336-346, L362-366, L377-378). Minor overstatement: the guide's '不 import 顶层脚本' note is scoped to backtest/research/, not run_trade — but the structural split and duplication facts stand. Root scripts become thin shells so run_all.py/walk_forward callers are unaffected.

**修复建议**：

Move run_step1 and run_step2 bodies into data/ and backtest/research/ respectively (root scripts become thin shells, matching how step3 was already packaged), so run_trade imports package modules only. Extract a single decide_day(cfg, decision_date) helper in strategy/tail_engine (reusing _series_value) that returns (snap, spot, iv_rank, atm_iv, regime, price_history) and use it in both _resolve_from_committed_strategy and the cold-start path. Inside run_trade/executor.py, extract _run_orders(...), _reconcile_and_commit(...) and a single _persist_outcome(status=...) used by both the partial and confirmed branches; move the log-formatting blocks into a _log_targets/_log_plan helper or the CLI layer.

---

### 13. wheel-py-decomposition-stopped-halfway

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/wheel.py:162-212`
- `strategy/wheel.py:457-479`
- `strategy/wheel.py:527-568`
- `strategy/wheel.py:584-663`
- `strategy/wheel_lifecycle.py:274-309`

**发现描述**：

Lifecycle (wheel_lifecycle.py) and pure leg ops (wheel_ops.py) were properly extracted, but the sell/exit side was left behind in wheel.py with three concrete leftovers of the unfinished split. (1) Exit-policy duplication: _open_candidate_leg (wheel.py:457-479) encapsulates the daily-leg take_profit_pct/exit_policy_id mapping, yet _sell_drawdown_candidates re-inlines a character-identical copy at wheel.py:561-565 (same ternaries over cfg.volatile_daily_take_profit_pct and 'daily_take_profit'); a policy change must now be made twice. (2) The buy-to-close pattern (cost = mark*contracts -> premium.force_debit -> BUY_TO_CLOSE_OPTION action -> _remove_leg) is triplicated across modules: _trim_wind_legs call branch (wheel.py:181-195), _trim_wind_legs put branch (wheel.py:197-211), and _check_daily_take_profit loop (wheel_lifecycle.py:285-304), with subtly different metadata per copy. (3) run_wheel_day (wheel.py:584-663, the file's longest function at 82 lines) mixes signal computation (carcass/trend/tenor_bias, L610-619), orchestration of settlement/TP/trim, a 19-line _SellContext construction, and a dual-shape return: return_actions=False yields a 3-tuple, True a 4-tuple (signature union at L598-601) — yet every production caller passes True (strategy/tail_engine/orchestrator.py:164) and ~14 test call sites must each remember the flag. State-machine core, sizing and selection are separated in name (_SellContext, _candidate_size, filters) but the day-level wiring still bundles regime signals with mechanics.

**验证证据**：

All three leftovers verified. (1) The take_profit_pct/exit_policy_id ternaries at wheel.py L475-478 (_open_candidate_leg) and L562-565 (_sell_drawdown_candidates) are identical copies over cfg.volatile_daily_take_profit_pct and 'daily_take_profit'; _sell_drawdown_candidates calls _open_short directly and its only delta is the '[下跌分批 {dte}D]' suffix appended at L567, so reusing _open_candidate_leg is mechanical. (2) The buy-to-close pattern (cost = mark*contracts → premium.force_debit → StrategyAction BUY_TO_CLOSE_OPTION → _remove_leg) appears three times: wheel.py L181-195 (up/C), L197-211 (down/P), and wheel_lifecycle.py L285-304 (_check_daily_take_profit), with differing metadata/reasons — a policy or metadata change must be made in three places on the live audit trail. (3) run_wheel_day (L584-663) mixes carcass/trend/tenor_bias signal computation (L610-619), orchestration, and a 19-line _SellContext build (L639-657); the union return type at L598-601 is real and the sole production caller (strategy/tail_engine/orchestrator.py:164) passes return_actions=True, while ~14 test call sites split between 3-tuple and 4-tuple unpacking (grep: 9 use return_actions=True across 6 files, test_sell_candidates_decomposed.py alone has 5 bare 3-tuple sites). Dropping the flag touches only tests. Severity medium is fair for duplicated exit-policy logic in a real-money strategy.

**修复建议**：

Make _sell_drawdown_candidates reuse _open_candidate_leg (only delta is the '[下跌分批 {dte}D]' message suffix). Add a shared close_short_leg(st, leg, mark, reason, ds, actions, metadata) helper in wheel_ops.py and use it from _trim_wind_legs and _check_daily_take_profit. Drop the return_actions flag: always return (st, positions, logs, actions) and update the ~14 test callers once — this removes the union return type and the flag entirely. Optionally extract the signal block of run_wheel_day into a _day_signals(snap, spot, price_history, cfg, regime) -> (carcass, trend, tenor_bias) pure function so the orchestrator reads as settle -> take_profit -> trim -> sell only.

---

### 30. margin-py-mixes-config-measurement-and-sizing-solver

**严重度**：低（原判 中，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `models/margin.py:25-109`
- `models/margin.py:494-572`
- `models/margin.py:62-78`
- `models/margin.py:476-492`

**发现描述**：

models/margin.py holds four distinct abstraction levels in one 572-line file: (a) config dataclass + dict parsing with process-global legacy-key warning state (_WARNED_LEGACY_KEYS/_warn_legacy_key/margin_config_from_dict, L22-109); (b) three separate risk measurement models — span_lite mark-stress (L112-246), scenario shock loss (L248-299) and the delivery-risk-floor cluster (L302-426, which has its own ADR docs/design/deep-crash-margin-floor.md and its own internal banner comment 'D 24 拆分'); (c) the sizing solver size_short_leg (L494-572, 79 lines of probe-point + 64-iteration bisection numerics) which consumes the estimators; (d) display helpers mm_headroom_btc/mm_utilization (L476-492). Two concrete signs the seams are already strained: reduce_mm_pct_for (L68-70) and effective_mm_cap_for (L72-78) are byte-identical implementations (both max(max_mm_pct_for(regime), emergency_reduce_limit)) — two names for one value, a divergence trap in the exact area where a prior design review already found an inconsistency (comment at L73-77 references 'finding #3': allow-open-but-immediately-force-reduce); and mm_headroom_btc (L476-479) has NO production caller (grep: only tests/test_p1_alignment.py and margin.py itself reference it) — it survived the dead-code rounds because it sits mid-file among live API. The measurement functions are cohesive and small; the cost is that reviewing the sizing numerics (the code that gates real capital) requires wading past config parsing and three measurement models.

**验证证据**：

Core structural claim verified: models/margin.py (572 lines) stacks config + global-warning-state parsing (L22-109), three measurement models (span_lite L211-246, scenario L248-299, delivery floor L302-426 with its own ADR docs/design/deep-crash-margin-floor.md, which exists), the 79-line sizing solver (L494-572), and display helpers (L476-492). The byte-identical duplication is real: reduce_mm_pct_for (L70) and effective_mm_cap_for (L78) both return max(self.max_mm_pct_for(regime), self.emergency_reduce_limit), and the L73-77 comment does reference the prior 'finding #3' inconsistency. HOWEVER one of the two cited strain signs is factually wrong: mm_headroom_btc is NOT dead production code — size_short_leg calls it at models/margin.py:512 ('headroom = mm_headroom_btc(mc, current_mm, regime)'), which is the capital-gating sizing path; the suggestion to 'delete or mark test-only' would break the solver (the grep evidence itself showed margin.py referencing it). The package split with a re-export facade remains safe (wheel.py and deribit/portfolio_margin.py import names that a facade preserves), and collapsing the duplicate cap methods is feasible (wheel.py:158's limit_kind='reduce' branch can keep an alias). Confirmed but downgraded: the file is domain-cohesive with small functions, and one of two key evidence points is refuted.

**修复建议**：

Convert to a models/margin/ package with margin.py kept as a re-export facade so callers (strategy/wheel.py, deribit/portfolio_margin.py) are unchanged: config.py (MarginConfig, from_dict, legacy warnings), measure.py (span_lite + scenario + delivery floor, or split delivery_floor.py to mirror the ADR), sizing.py (size_short_leg plus mm_utilization). While moving, delete or clearly mark mm_headroom_btc as test-only, and collapse reduce_mm_pct_for/effective_mm_cap_for into one method (keep an alias only if wheel.py:158's limit_kind='reduce' branch needs the name). If a package split feels heavy, the minimum worthwhile step is separating the sizing solver from the measurement estimators.

---

### 31. strategy-state-codec-and-reconciliation-in-one-file

**严重度**：低（原判 中，验证修正） ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `execution/strategy_state.py:41-224`
- `execution/strategy_state.py:283-372`

**发现描述**：

execution/strategy_state.py bundles two concerns with different change cadences: ~200 lines of mechanical serialization (quote/premium/lot/short_leg/wings/strategy to_dict/from_dict, L41-224) and the most audit-sensitive logic on the live path (L227-372). reconcile_strategy_to_actual (L283-372, 90 lines — the longest function in the file) sequentially performs seven jobs annotated by five separate audit IDs (C3/C4/D3/L2/C5): deepcopy, VWAP derivation via _fill_vwap_by_instrument, previous-entry-mark fallback, short-leg keep/drop with two distinct call-cover release branches (L323-342), wings refresh (L345-351), perp/lots/basis reset (L353-356), premium rebuild with expected-cashflow cross-check (L358-369) and phase sync. Anyone touching the codec (e.g. adding a field to OptionQuote) must scroll past this; anyone debugging a premium mismatch must scroll past 200 lines of field copying. The docstring itself names both halves ('序列化与成交对账'), confirming the file never picked one.

**验证证据**：

All facts verified: execution/strategy_state.py L41-224 is mechanical *_to_dict/*_from_dict serialization for quote/premium/lot/short_leg/wings/strategy; L227-372 is the audit-sensitive reconciliation (apply_fills_to_premium, _fill_vwap_by_instrument with the D3 direction fix, reconcile_strategy_to_actual L283-372 = 90 lines, the file's longest). The five audit IDs check out in comments (C3/C4 at L305-306, D3 in L228 docstring, L2 at L323 and L329, C5 at L300/L360), and the two distinct call-cover release branches exist at L323-326 (full drop) and L329-336 (partial-fill release). Module docstring L1 names both concerns ('序列化与成交对账'). The split is safe: importers (run_trade/executor.py, execution/fills.py, 4 test files) can be kept working via a re-export facade. Downgraded medium→low: at 372 total lines with a clean internal seam this is a modest, small-effort reorganization, not a god-file on the scale of the 750-line executor; the change-cadence argument is valid but the cost is scrolling, not entanglement.

**修复建议**：

Split into execution/strategy_codec.py (all *_to_dict/*_from_dict pairs plus _dt_to_iso/_dt_from_iso) and keep execution/strategy_state.py for the reconciliation logic (apply_fills_to_premium, _fill_vwap_by_instrument, reconcile_strategy_to_actual). Inside reconcile_strategy_to_actual, extract _reconcile_shorts(st, actual, vwaps, prev_entry) (the L318-343 block including both release_call_cover branches) so the L2 cover-release audit fragment is unit-testable in isolation from the premium rebuild.

---

### 32. backtest-engine-hidden-creation-dates-state

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `backtest/engine.py:115`
- `backtest/engine.py:433`
- `backtest/engine.py:343-397`

**发现描述**：

Honest verdict first: backtest/engine.py does NOT need the big loop-vs-settlement split — run() (L103-144) is already a thin 40-line loop over four banner-separated stages, and the largest function (_settle_expired_options, 71 lines) is a single cohesive scan. Two warts remain. (1) Hidden per-run instance state: run() stashes self._creation_dates = ... (L115) and _settle_expired_options reads it back via getattr(self, '_creation_dates', {}) (L433). The stage therefore silently behaves differently (empty creation map -> falls back to the Friday heuristic in is_daily_option_expiry_by_creation) when invoked outside a prior run() — which tests do when pinning stages directly — and the defensive getattr exists only to make that silent, instead of the data being explicit. (2) The delivery-price resolution quartet (_resolve_delivery_price, _delivery_price_from_source, _last_value_on_day, _proxy_delivery_price_or_raise plus DeliveryPriceMissingError, L24-29 and L343-397, ~90 lines) is a self-contained concern with its own fail-closed contract that could live and be tested beside the other delivery semantics rather than inside the engine class.

**验证证据**：

Verified: run() assigns self._creation_dates = self._collect_creation_dates(snapshots) at backtest/engine.py:115, and _settle_expired_options reads it back via getattr(self, '_creation_dates', {}) at L433. The silent-behavior claim is real: tests/test_engine_pipeline.py constructs fresh BacktestEngine instances and calls engine._settle_expired(...) directly at 5 call sites (L65, L83, L97-98, L108, L372) without run(), so creation=None falls through to the Friday heuristic in models/fees.is_daily_option_expiry_by_creation (L140-161) — the defensive getattr exists precisely to make out-of-run() invocation silent rather than the data being explicit. The delivery-price cluster (_resolve_delivery_price/_delivery_price_from_source/_last_value_on_day/_proxy_delivery_price_or_raise + DeliveryPriceMissingError, L24-29 and L343-397) is verified self-contained: its only engine state is self.allow_delivery_price_proxy, which can be a parameter. The finding's honest disclaimer (run() is already a thin 40-line loop; no big split needed) matches the code. Low severity and small effort are appropriate — this is a genuine but minor hidden-state wart plus an optional extraction.

**修复建议**：

Thread creation_dates explicitly: add it to _DayContext (or pass it as a parameter to the _settle_expired stage) and delete both the self._creation_dates assignment and the getattr fallback. Optionally move the delivery-price resolution cluster to backtest/delivery.py (or models/) as free functions taking (delivery_prices, raw_spot, expiry_str, allow_proxy) — it has no engine state besides the allow_delivery_price_proxy flag, which can be a parameter.

---

## 过度碎片化与命名（fragmentation）

### 3. io_durability.py is a root py-module absent from wheel packaging — installed `cot` entry point crashes on import

**严重度**：高 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `pyproject.toml:33-43`
- `io_durability.py:1`
- `execution/live_state.py:12`
- `data/cache.py:12`
- `run_trade/cli.py:18`

**发现描述**：

io_durability.py sits at repo root next to common.py, but common.py is registered in `[tool.setuptools] py-modules` (pyproject.toml:33-40) while io_durability.py is not — and it is not a package either, so `packages.find` (pyproject.toml:42-43) never picks it up. Verified empirically: `uv build --wheel` produces a wheel containing common.py but NOT io_durability.py (egg-info/SOURCES.txt also omits it). Since execution/live_state.py:12 and data/cache.py:12 both do `from io_durability import atomic_replace, load_with_bak`, and run_trade/cli.py:18 imports execution.live_state, any `pip install` of the wheel makes the advertised `cot = run_trade.cli:main` script (pyproject.toml:30) die with ModuleNotFoundError before printing anything. The module was added at root as a py-module during audit round 674b683 but the packaging manifest was never updated. This is exactly the failure mode of root-level catch-all modules: nothing forces them into the packaging contract.

**验证证据**：

Independently reproduced the full failure chain. pyproject.toml [tool.setuptools] py-modules lists only common/run_all/run_walk_forward/step1_data/step2_factor/step4_backtest — io_durability is absent and packages.find includes only the 10 named packages, so nothing picks it up. A fresh `uv build --wheel` produced a wheel containing common.py but NOT io_durability.py (egg-info SOURCES.txt grep count: 0). Installed that wheel into a clean uv venv: `import execution.live_state` fails with ModuleNotFoundError: No module named 'io_durability' (execution/live_state.py:12 does `from io_durability import atomic_replace, load_with_bak`; data/cache.py:12 likewise), and the installed `cot` script (pyproject.toml: cot = run_trade.cli:main, cli.py:18 imports execution.live_state) crashes with the same traceback before any output. Severity high is correct: the sole advertised install entry point is dead on a wheel install while source-tree runs work, which is exactly the silent-until-production failure class.

**修复建议**：

Give the module a real package home so the existing packages.find globs pick it up — e.g. move to `execution/durability.py` is wrong (data/cache.py would then import execution, a layer inversion); the neutral home shared by data/cache.py and execution/live_state.py is a tiny top-level package or common.py. Lowest-churn correct fix: either add `"io_durability"` to py-modules (1 line), or fold its 74 lines into a package module such as `data/io_durability.py` and have execution/live_state import from there. Add a CI check that `uv build --wheel` contents cover every importable root module.

---

### 14. strategy/ is over-fragmented: 7 micro-modules of 25-47 lines each with exactly one production caller

**严重度**：中（原判 高，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/trend.py:8-25`
- `strategy/drawdown_puts.py:8-33`
- `strategy/rollover.py:13-35`
- `strategy/carcass.py:14-37`
- `strategy/vol_attribute.py:8-39`
- `strategy/iv_sizing.py:6-40`
- `strategy/regime.py:15-47`
- `strategy/wheel.py:31-46`
- `tests/test_strategy_modules.py:1`

**发现描述**：

strategy/ holds 15 modules + the tail_engine/ subpackage; 7 of them are single-concept micro-modules whose entire caller set is one module: trend.py (25 lines, detect_trend) called only by strategy/wheel.py:43,618; drawdown_puts.py (33) only by wheel.py:34,309-317; carcass.py (37) only by wheel.py:33,610-614; vol_attribute.py (39) only by wheel.py:44,619; iv_sizing.py (40) only by wheel.py:35,635 plus carcass.py:6; rollover.py (35) only by strategy/tail_engine/lifecycle.py:14,151; regime.py (47) only by backtest/research/factors.py:10. wheel.py:31-46 consequently imports 11 sibling strategy modules — a hub-and-spoke where the spokes are fragments of one decision day. The cost is not hypothetical: these modules had zero coverage until a dedicated test file had to be built for them (tests/test_strategy_modules.py:1: '六个生产模块的最小专属测试（突变测试曾证实零覆盖）'), i.e. the split multiplied test plumbing without adding a reusable boundary. Strongest single merge signal: TailConfig carries `roll_max_spread_pct` and `rollover_expensive_mult` (strategy/tail.py:30-31) whose ONLY consumer is rollover.should_roll_tail (tail_engine/lifecycle.py:151-157) — the rollover module is a fragment of tail selection whose config lives in another file. rollover.py and carcass.py even both define a private `quote_spread_pct` wrapper over models.symbols.spread_or with opposite defaults (rollover.py:8-10 default 1.0; carcass.py:9-11 default 0.0), a duplicated-name pattern born of splitting.

**验证证据**：

Every factual claim verified. wc -l: trend 25, drawdown_puts 33, rollover 35, carcass 37, vol_attribute 39, iv_sizing 40, regime 47. Grep over all production code confirms singleton callers: trend->wheel.py:43 only; drawdown_puts->wheel.py:34; carcass->wheel.py:33; vol_attribute->wheel.py:44; iv_sizing->wheel.py:35 + carcass.py:6; rollover->tail_engine/lifecycle.py:14; regime->backtest/research/factors.py:10 (plus tests/test_strategy_modules.py for all). wheel.py:31-46 imports exactly 11 sibling strategy modules. TailConfig.roll_max_spread_pct/rollover_expensive_mult (tail.py:30-31) have exactly one consumer: lifecycle.py:156-157 passing them into should_roll_tail — the config for the rollover fragment lives in tail.py. The duplicated private quote_spread_pct with opposite defaults exists (rollover.py:8-10 default 1.0; carcass.py:9-11 default 0.0). Downgraded high->medium: this is pure structure with no correctness impact; the split was a deliberate recent de-monolithification of a 690-line wheel.py, and one cited duplication signal is actually documented as intentional — models/symbols.py:142-144 states the missing-book sentinel direction is a domain choice ('捡尸体视为最紧 0.0…滚动视为最宽 1.0…用 spread_or 带上各自默认值'), contradicting 'a duplicated-name pattern born of splitting'. Real navigation/test-plumbing cost, but the proposed merges are mechanical and the current state is not a defect.

**修复建议**：

Two low-churn merges, not a re-org: (1) fold strategy/rollover.py into strategy/tail.py (~180 lines total; the roll config already lives there, tail_engine keeps importing from one place); (2) merge the five wheel-feeding signal/sizing micro-modules (trend, vol_attribute, carcass, drawdown_puts, iv_sizing) into one `strategy/signals.py` (~170 lines) — they are all pure price/vol -> decision functions consumed only by run_wheel_day. regime.py stays put or joins signals.py (its sole caller is the factor builder). Delete the duplicated `quote_spread_pct` wrappers in favor of models.symbols.spread_or with the default passed at call site. This cuts strategy/ from 15 to ~9 modules with zero behavior change.

---

### 15. actions vs intents vs wheel_ops: three near-synonymous module names, and intents decodes StrategyActionType as raw strings

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/actions.py:12-19`
- `strategy/intents.py:13,32-44`
- `strategy/wheel_ops.py:21,26`
- `strategy/tail_engine/helpers.py:21`

**发现描述**：

A maintainer cannot tell apart strategy/actions.py, strategy/intents.py and strategy/wheel_ops.py from their names: all three define 'what the strategy wants to do'. Actually actions.py holds StrategyAction+StrategyActionType (state-machine domain events, 7 enum members, actions.py:12-19); intents.py holds TradeIntent+IntentAction (target-position diffs, 3 enum members) built FROM actions by tail_engine/manager.py:245; wheel_ops.py holds private helpers (_quote_from_snap, _refresh_option_quote, _remove_leg, _short_profit_pct) extracted to break a cycle. Worse, the two 'action' taxonomies are coupled by string literals: TradeIntent.is_opening_risk (intents.py:32-44) decodes `metadata['strategy_action_type']` against hard-coded strings 'buy_tail', 'sell_tail', 'option_settlement', 'perp_rebalance', 'buy_to_close_option', 'sell_to_open_option' — the .value strings of StrategyActionType — with no import of the enum, so adding a StrategyActionType member or renaming a value silently breaks risk classification (fail direction: a new opening-risk action would be classified by the fallback heuristic). The same stringly keys are re-checked in tail_engine/manager.py:143,164,185 and lifecycle.py:111. Also, wheel_ops exports underscore-private names that are de facto public API: imported by wheel.py:46, wheel_lifecycle.py:26, and re-exported through tail_engine/helpers.py:21 with a `noqa: F401` comment.

**验证证据**：

Verified in source. strategy/actions.py:12-19 defines StrategyActionType with exactly 7 members; strategy/intents.py imports only accounting.ledger and models.instruments — no enum import — and is_opening_risk (intents.py:30-44) matches the literal strings 'buy_tail'/'option_settlement'/'perp_rebalance'/'buy_to_close_option', 'sell_tail', 'sell_to_open_option', which are exactly the .value strings of StrategyActionType written by actions.intent_metadata (actions.py:52-58). The silent-failure direction is real: a newly added opening-risk StrategyActionType member falls through to the heuristic at intents.py:39-44 and is classified by quantity sign, not by the taxonomy. Same stringly key re-checked at tail_engine/manager.py:143,152,164,185 and lifecycle.py:111 (grep-verified). wheel_ops.py holds the four underscore helpers and its consumers are wheel.py:46, wheel_lifecycle.py:26, and the re-export at tail_engine/helpers.py:21 carrying `# noqa: F401 — re-export`. intents are indeed built FROM actions in manager.py (~line 245, intents_from_target_positions(metadata_by_symbol=_action_maps(actions))). Medium severity fits: a latent rename/extend hazard with a concrete fail mode, no current wrong behavior.

**修复建议**：

Single source of truth for the taxonomy: put the canonical action-type enum in one module (actions.py) and make is_opening_risk derive from a class-level set, e.g. `TradeIntent.is_opening_risk` checks `StrategyActionType(action_type) in OPENING_RISK_ACTIONS` instead of six string literals; keep metadata keys but define them as constants imported by both sides. Rename wheel_ops.py to something honest about its role (e.g. strategy/leg_quotes.py or strategy/wheel_primitives.py) and drop the leading underscores on the three shared functions so their cross-module use stops requiring noqa/lint excuses. Document in PROJECT_GUIDE §3.2 the pipeline 'StrategyAction (state machine) -> positions diff -> TradeIntent -> RiskDecision -> PaperFill' so the module roles are stated once.

---

### 16. Same basename in four package pairs: two live_state, two premium, two executor, two perp

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `execution/live_state.py:20`
- `run_trade/live_state.py:88`
- `strategy/premium.py:9`
- `accounting/premium.py:15`
- `deribit/executor.py:1`
- `run_trade/executor.py:1`
- `deribit/perp.py:8`
- `models/perp.py:1`

**发现描述**：

Four colliding basename pairs invite wrong-import mistakes, all verified live: (1) execution/live_state.py (LiveExecutionState persistence, positions_match) vs run_trade/live_state.py (_persist_live_state, _prepare_fill_state, adopt_live_state) — the latter imports the former (run_trade/live_state.py:16), and run_trade/executor.py imports both under the same name 'live_state' (run_trade/executor.py:16,24); grep for 'live_state' returns two files with overlapping responsibilities (fill dedup/state advance lives in run_trade/, the serialized schema lives in execution/). (2) strategy/premium.py (PremiumPool, the mutable write-model with credit/force_debit/reverse_*) vs accounting/premium.py (PremiumSummary, the ledger-derived read-model) — the write/read model split is real and good, but nothing in the names says it; tail_engine/manager.py:11 imports both in one statement. (3) deribit/executor.py (OptionsRebalancer, 835 lines of order placement) vs run_trade/executor.py (run_strategy orchestration) — both named 'executor', imported together in run_trade/cli.py:13 and run_trade/executor.py:14. (4) deribit/perp.py (PerpExecutor) vs models/perp.py (pure math spec) — deribit/perp.py:9 imports models/perp.py, and run_trade/live_state.py:13-18 imports both.

**验证证据**：

All four basename pairs exist and are co-active: (1) execution/live_state.py (135 lines, serialized LiveExecutionState schema) vs run_trade/live_state.py (187 lines, _persist_live_state/_prepare_fill_state/adopt_live_state session logic) — the latter imports the former at run_trade/live_state.py:16, and run_trade/executor.py:16,24 touches both in one file. (2) strategy/premium.py (PremiumPool mutable write model, 106 lines) vs accounting/premium.py (PremiumSummary read model, 73 lines), both imported in tail_engine/manager.py:11. (3) deribit/executor.py (835 lines, OptionsRebalancer) vs run_trade/executor.py (394 lines, run_strategy), both imported in cli.py:13/23. (4) deribit/perp.py (PerpExecutor, imports models/perp.py at line 8) vs models/perp.py (pure spec). One supporting detail is technically wrong: `from execution.live_state import LiveExecutionState` (executor.py:16) binds only the class names, not the module name 'live_state', so 'imports both under the same name' is inaccurate for executor.py — but this does not change the conclusion, since both modules' contents are consumed in the same files and only the docstrings distinguish the write/read and schema/session roles (accounting/premium.py's docstring 'Premium pool view derived from ledger events' does hint at the split). Kept medium: four simultaneous collisions in a codebase where fill-dedup and state-schema responsibilities genuinely straddle the pair is a real navigational hazard, though no demonstrable import bug exists.

**修复建议**：

Rename for role, not mechanism, keeping diffs small: run_trade/live_state.py -> run_trade/session.py (it is the live session: state advance + adopt + exchange context); strategy/premium.py -> strategy/premium_pool.py and add a one-line module docstring in accounting/premium.py stating 'read-model replayed from ledger; write model is strategy/premium_pool.py'; run_trade/executor.py -> run_trade/runner.py or run_trade/session_flow.py (only 3 production import sites: cli.py, __init__ docstring, self). Leave deribit/executor.py alone (most-imported). For perp, at minimum add cross-referencing docstrings ('live executor for models/perp.py spec'); a rename to deribit/perp_executor.py is optional.

---

### 33. common.py is the config-loading module, sitting outside and fighting the config/ package

**严重度**：低（原判 中，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `common.py:1,14-28,31-80`
- `config/schema.py:1`
- `config/__init__.py:1`
- `data/cache.py:11`
- `execution/live_state.py:11`
- `run_trade/cli.py:12`

**发现描述**：

common.py (116 lines) is not a dumping ground — it has one real identity: configuration + output paths + logging bootstrap. But that identity is split from the config/ package: load_config/_deep_merge/validate_config and the 13 output-path constants (common.py:14-28) live at root, while config/ holds schema.py and default.yaml and an __init__ that says only 'Packaged default configuration files.' The most-imported module in the codebase (5 root scripts, run_trade/cli.py, tail_engine/cli.py, data/cache.py, execution/live_state.py, execution/lock.py) is named 'common', which tells a reader nothing about what it provides, and forces every consumer of `CACHE_PATH` or `load_config` to import a root py-module — which is also the packaging category that just produced the io_durability wheel break (see separate finding). validate_config is a pure passthrough to config.schema.validate (common.py:78-80), so the root module reaches INTO the config package instead of the other way around.

**验证证据**：

Core identity claim verified: common.py is 116 lines whose content is exactly configuration + output paths + logging bootstrap — 14 path constants (common.py:14-28), load_config/_deep_merge (31-75), validate_config which is a pure passthrough `schema.validate(cfg)` (78-80) reaching INTO the config package rather than config/ exposing a loader (config/__init__.py is the one-liner 'Packaged default configuration files.'), plus log_setup (83-100) and ensure_output_dirs (103-116). Import census: 10 production sites (5 root scripts, run_trade/cli.py:12, strategy/tail_engine/cli.py:9, data/cache.py:11, execution/live_state.py:11, execution/lock.py:11) plus 5 test files — the most-imported module in the repo, named 'common'. The suggested shim-or-mechanical-update fix cannot break callers since all sites are enumerable. Downgraded medium->low: zero duplication and zero failure mode; it is a naming/cohesion preference with a one-commit mechanical fix, and the only sharp edge (root py-module packaging fragility) is already priced into the separate io_durability finding.

**修复建议**：

Move the module's content to where its name says it lives: `config/paths.py` (the 13 output-path constants + ensure_output_dirs) and `config/loader.py` (load_config/_deep_merge/validate wrapper). Keep root common.py as a 6-line shim re-exporting the old names for the 15 existing import sites, marked for later removal — or update the import sites in the same commit since they are mechanical. log_setup is the one non-config resident; it can stay in common or move to a tiny runtime.py — but common must stop being the place new shared things gravitate to.

---

### 34. data/deribit_history.py is API fetching living in the data-package; data/historical.py docstring claims snapshots.parquet but code writes snapshots.pkl

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `data/deribit_history.py:10,15`
- `data/historical.py:10,92,115`
- `step1_data.py:208`

**发现描述**：

The data/ vs deribit/ boundary is otherwise clean (data/ = persisted datasets: cache.py, historical.py; deribit/ = API), but data/deribit_history.py breaks it: it is a live REST fetcher (fetch_funding_rate_history wrapping deribit.rest, line 10/39) placed among persistence modules, with exactly one caller (step1_data.py:208, a lazy import). Anyone looking for Deribit funding history looks in deribit/ first. Separately, data/historical.py's directory-convention docstring (line 10) says 'snapshots.parquet # list[OptionChainSnapshot]（P2-26 从 pickle 迁入）' but the code saves and loads `snapshots.pkl` (lines 92 and 115) — the claimed pickle->parquet migration never happened, so the module's own header misdescribes its on-disk format.

**验证证据**：

Both halves verified. data/deribit_history.py is a live REST fetcher: imports DeribitRest (line 10) and calls rest.public_get('public/get_funding_rate_history', ...) (line 39) with no persistence code; its only caller is the lazy import at step1_data.py:208 inside the data.source=='deribit' branch. It sits in a package whose other members (cache.py, historical.py) are persistence modules. data/historical.py:10 directory-convention docstring states `snapshots.parquet  # list[OptionChainSnapshot]（P2-26 从 pickle 迁入）` while save_bundle writes `root / "snapshots.pkl"` (line 92) and load_bundle reads `root / "snapshots.pkl"` (line 115); a repo-wide grep for 'parquet' returns only that docstring line, proving the promised pickle->parquet migration never happened and the module header misdescribes its on-disk format. Low severity is right: one misplaced function plus a stale docstring, both trivially fixable, no behavior impact.

**修复建议**：

Move fetch_funding_rate_history to deribit/funding_history.py (it already only depends on deribit.rest; update the single lazy import in step1_data.py). Fix the historical.py docstring to say snapshots.pkl, or actually do the parquet migration the comment promises — but do not leave the header asserting a format the reader will not find on disk.

---

### 35. risk/ is a one-module, 69-line package whose two classes are pipeline siblings of execution/paper.py

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `risk/limits.py:12-69`
- `execution/paper.py:10,45-72`
- `strategy/tail_engine/manager.py:14`
- `strategy/tail_engine/orchestrator.py:16`

**发现描述**：

risk/ contains exactly limits.py (69 lines: RiskDecision dataclass + RiskManager with one ~15-line gate) plus a 6-line __init__. Its content is not risk analytics — real margin logic lives in models/margin.py and deribit/portfolio_margin.py; RiskManager.approve is a single MM-limit gate and RiskDecision.to_event is a ledger-event adapter, the same job execution/paper.py's Fill.to_event does (paper.py:23-42). Production consumers are only execution/paper.py:10 (RiskDecision) and two tail_engine files (RiskManager) — i.e. the intent->decision->fill pipeline is smeared across three packages (strategy/intents.py 96, risk/limits.py 69, execution/paper.py 72) while none of the three depends on strategy state. The name 'risk' oversells a 69-line gate and makes the layer table in PROJECT_GUIDE §3.2 look bigger than the code.

**验证证据**：

Verified: risk/ contains exactly limits.py (69 lines) and a 6-line __init__. RiskManager.approve (limits.py:45-69) is a single MM-limit gate (`approved = not (self.strict and over_limit and risk_increasing)`); real margin analytics live elsewhere (models/margin.py, deribit/portfolio_margin.py), and RiskDecision.to_event (limits.py:22-38) is a ledger-event adapter structurally parallel to execution/paper.py Fill.to_event (paper.py:23-42). Complete consumer census: exactly 3 production imports (execution/paper.py:10 for RiskDecision; strategy/tail_engine/manager.py:14 and orchestrator.py:16 for RiskManager) plus 3 test files importing risk.limits — matching the finding's '2 production + 3 test import sites' (paper.py is the RiskDecision site). The proposed fold into execution/paper.py would require only mechanical import updates; no caller relies on the package boundary (nothing imports `from risk import ...` — see finding 8). Low severity is appropriate: the reviewer's own alternative (keep risk/ as a named pipeline stage only if a second module is imminent) is equally defensible, so this is a judgment call on a small, working boundary, not a defect.

**修复建议**：

If consolidating, fold risk/limits.py into execution/paper.py (~140 lines owning the whole decision->fill back half, both classes are ledger-event adapters) and delete the package, updating 2 production + 3 test import sites. Defensible alternative: keep risk/ as a named pipeline stage but only if a second module (e.g. real exposure limits) is expected soon — do not keep it as a permanent single-file package. Do NOT fold into models/ or accounting/: RiskManager sits between strategy and execution, and accounting already knows nothing about intents.

---

### 36. Eight package __init__ facades (incl. a lazy __getattr__ in deribit) have zero consumers — every import goes to the leaf module

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `strategy/__init__.py:1-13`
- `execution/__init__.py:1`
- `accounting/__init__.py:1`
- `models/__init__.py:1`
- `deribit/__init__.py:15-20`
- `risk/__init__.py:1`
- `data/__init__.py:1`
- `backtest/__init__.py:1`

**发现描述**：

Every package __init__ maintains a re-export facade (e.g. strategy/__init__ re-exports PremiumPool/TailConfig/WheelState/...; deribit/__init__ even implements a `__getattr__` lazy loader for OptionsRebalancer, lines 15-20, mirroring the pattern in strategy/tail_engine/__init__). A repo-wide grep shows NO module imports any package root: there are zero `from strategy import ...`, `from execution import ...`, `from accounting import ...`, `from models import ...`, `from deribit import ...`, `from risk import ...`, `from data import ...`, `from backtest import ...` statements anywhere (only common.py imports `from config import schema`, which is a submodule import). All ~200 import sites go straight to leaf modules. These facades are pure drift surface: each rename must touch the __init__ or it silently starts re-exporting a stale name, and the lazy-loaders add indirection no reader needs.

**验证证据**：

Verified with an exhaustive grep over the whole repo (production + tests + indented lazy imports) for `from <pkg> import ...` and `import <pkg>` for strategy/execution/accounting/models/deribit/risk/data/backtest: zero hits. The only package-root import anywhere is common.py:12 `from config import schema`, which is a submodule import exactly as the finding concedes. All ~13 deribit.executor consumers import the leaf directly; no `deribit.OptionsRebalancer` attribute access or dynamic import (import_module/getattr) exists anywhere, so deribit/__init__'s __getattr__ lazy shim (verified at lines 15-20) is dead machinery. All eight __init__ files confirmed to maintain re-export lists + __all__ (read in full). Notably even the facade the finding spares, strategy/tail_engine/__init__, currently has no `from strategy.tail_engine import run_step3` consumers (grep finds only its own docstring), which if anything strengthens the drift-surface claim. Pure deletion breaks nothing since nothing consumes the re-exports; low severity is correct for dead code with a maintenance-drift cost only.

**修复建议**：

Delete the unused re-exports from strategy/, execution/, accounting/, models/, risk/, data/, backtest/ __init__ files (leave one-line docstrings), and remove deribit/__init__'s __getattr__ OptionsRebalancer shim — tests and production already import deribit.executor directly (16+ sites). Keep only the two facades that earn their keep: strategy/tail_engine/__init__ (delays the heavy backtest.research.factors import, documented at lines 1-7) and config/ (packaging data). This is a pure deletion with no import updates needed since nothing consumes them.

---

## 测试结构与文档失实（tests-docs）

> （验证采用首跑结果：续跑中该维度验证 agent 撞 429，首跑验证已成功完成）

### 17. test-suite-regroup-audit-epoch-filenames

**严重度**：中（原判 高，验证修正） ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `tests/test_audit_r13_c1_f1_l1_c2_c3_c4_c5_l2.py`
- `tests/test_audit_r14_d1_d2_d3.py`
- `tests/test_audit_r15_walkforward_settlement.py`
- `tests/test_audit_r16_e4_f1_f2_d3_bundle_e1_e2_e3_dc1.py`
- `tests/test_audit_r18_reverse_debit_wings_rollback.py`
- `tests/test_audit_residuals_a1_a2_a3_a9_a5.py`
- `tests/test_audit_a4_a7_a8_wings_fillable.py`
- `tests/test_p1_alignment.py`
- `tests/test_p1_execution_path.py`
- `tests/test_p1_second_pass.py`
- `tests/test_p1_settlement_alignment.py`

**发现描述**：

11 of the 41 files in tests/ (52 of 337 tests) are named after audit rounds/finding IDs, not behavior: test_audit_r13_c1_f1_l1_c2_c3_c4_c5_l2.py, test_audit_r16_e4_f1_f2_d3_bundle_e1_e2_e3_dc1.py, test_p1_second_pass.py, etc. Actual count is 41 files (40 test + conftest), not 120. All 337 tests pass and every imported symbol exists, so none are dead — the debt is purely navigational plus three provably redundant files: (1) test_p1_second_pass.py is a 52-line file holding ONE test (P1FixRegressionTest, lines 16-48) that is a near-line-for-line duplicate of test_p1_execution_path.py:17-57 (same two short positions, same fail-first-buy hook, same 2-instrument assertion); its own header admits the merge pattern ('鉴权错误码分类已合并至 tests/test_p1_execution_path.py ... 本文件只保留 P1-6'), and phase-b-barrier.md:190-191 documents the pair as 'P1-6' + 'P1-6 复核'. (2) test_audit_r15_walkforward_settlement.py duplicates existing behavior-named coverage: R1 (lines 15-58) restates tests/test_walk_forward_overlap.py:27-40 (both drive _link_oos_equity), and R2 (lines 61-90) restates tests/test_engine_pipeline.py:89-99 + 220-231 (settled_ids idempotency, which backtest/engine.py:413 explicitly cites as '审计 R2'). (3) test_audit_r14_d1_d2_d3.py:23-25 is a tombstone comment left after round-21 deleted its D1 test as a strict subset of test_live_execution.py — the file is now 3 classes with a 'already covered elsewhere' banner. Behavior is also scattered: 'settle expired wing with delivery price' lives in test_p1_settlement_alignment.py, r13's C2 (line 119), and test_wheel_settlement_phases.py — three files, none named so you could guess. This actively hurts maintenance because this repo's development mode (per AI_AGENT_HANDOFF.md) navigates by test file name.

**验证证据**：

Independently verified every countable claim: tests/ holds 40 test files + conftest (41 files, not 120); pytest --collect-only shows 337 total tests, all passing, with the 11 named files contributing exactly 52. test_p1_second_pass.py is a 52-line file with ONE test (P1FixRegressionTest) that duplicates tests/test_p1_execution_path.py ReduceLegsContinueOnApiErrorTest (same two short positions BTC-260101-90000-P/-80000-P, same fail-first ApiError hook, same 2-instrument assertion); its docstring admits '鉴权错误码分类已合并至 tests/test_p1_execution_path.py ... 本文件只保留 P1-6', and phase-b-barrier.md:190-191 cites both files as 'P1-6' + 'P1-6 复核'. test_audit_r14_d1_d2_d3.py:23-25 tombstone verified verbatim. Caveat: the r15 sub-claim is weaker than stated — r15-R1 tests fold-boundary equity reset/drawdown that test_walk_forward_overlap.py:27-40 does not directly cover, and r15-R2 is an end-to-end engine.run() integration while test_engine_pipeline.py:89-99/220-231 are unit-level — those two are overlapping coverage, not strict restatement. The naming-debt and second_pass/r14 redundancy core is solid. Downgraded high→medium: zero runtime impact, all tests pass; this is navigational/maintenance debt even under the repo's test-name-driven handoff workflow.

**修复建议**：

Regroup into behavior-named files, merging the redundant ones away: delete test_p1_second_pass.py (keep only test_p1_execution_path.py's version); move r15-R1 into test_walk_forward_overlap.py and r15-R2 into test_engine_pipeline.py; move r14's D2 wiring anchor into test_build_order_decomposed.py (its own docstring lines 33-35 say it exists only to pin get_instrument→_instrument_rules→plan_rebalance wiring next to the sub-function tier tests at lines 219-233/320), D4 into test_executor_order_pipeline.py (which already owns partial-fill confirmation at :169), and merge r14-D5 + test_p1_alignment.ReduceOnlyMarginGateTest into a new tests/test_run_trade_margin_gate.py; group the rest by production behavior: tests/test_tail_engine_rollback.py (r13-C2 + r16-E1 + r18-WingsSurgicalRollback + residuals-A3), tests/test_premium_pool.py (r18-ReverseDebitSign + r16-E3 + test_design_fixes.ForceHedgeCap), tests/test_call_cover_capacity.py (r13-L1/L2 + r16-E4/F1 + residuals-A1/A2), tests/test_wing_settlement.py (test_p1_settlement_alignment + r13-C2). Preserve every assertion and the per-test rationale docstrings — only the file names change.

---

### 18. handoff-and-adr-reference-nonexistent-test-files

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `docs/AI_AGENT_HANDOFF.md:134`
- `docs/AI_AGENT_HANDOFF.md:176`
- `docs/AI_AGENT_HANDOFF.md:211`
- `docs/AI_AGENT_HANDOFF.md:287`
- `docs/AI_AGENT_HANDOFF.md:604`
- `docs/design/live-execution-path.md:179`
- `docs/design/phase-b-barrier.md:190`
- `docs/design/deep-crash-margin-floor.md:204`

**发现描述**：

AI_AGENT_HANDOFF.md cites test file paths that do not exist: tests/test_audit_round13.py (:134), test_audit_round14.py (:176), test_audit_round15_r1_r2.py (:211), test_audit_round16.py (:287), test_audit_round18.py (:318, :359, :399, :465, :503, :565) — actual files were renamed in round 21 to test_audit_r13_c1_f1_l1_c2_c3_c4_c5_l2.py etc. (rename documented at :610 '测试文件按主题重命名（test_audit_r13_* 等）', proving the stale refs were knowingly left behind). :604 also lists the deleted test_live_execution_amount_step as a live regression target. Line 399 gives a runnable command (`pytest tests/test_audit_round18.py::ReverseDebitSignTest -q`) that now fails with file-not-found — and this repo's stated convention (line 9: '不得让本文件与代码漂移') plus its audit-agent workflow make these exact paths load-bearing. Note the header's drift warning (:9) covers line numbers and script paths but not test filenames. Separately, three ADRs pin the CURRENT history-flavored names — live-execution-path.md:179-181, phase-b-barrier.md:142,190-191 (cites both p1_execution_path and p1_second_pass as if distinct), deep-crash-margin-floor.md:204 — so they must be updated together with any test regrouping or the docs break again.

**验证证据**：

ls confirms tests/test_audit_round13.py, test_audit_round14.py, test_audit_round15_r1_r2.py, test_audit_round16.py, test_audit_round18.py and test_live_execution_amount_step.py do not exist. AI_AGENT_HANDOFF.md cites them at exactly the cited lines (:134, :176, :211, :287, :318, :359, :399, :465, :503, :565) and :604 lists the deleted test_live_execution_amount_step as a live regression target. Line 399 gives runnable command '.venv/bin/python -m pytest tests/test_audit_round18.py::ReverseDebitSignTest -q' which fails file-not-found (the class now lives in test_audit_r18_reverse_debit_wings_rollback.py). :610 documents the rename ('测试文件按主题重命名（test_audit_r13_* 等）'), proving stale refs were knowingly left; :9 states '不得让本文件与代码漂移'; the :10 drift warning covers line numbers and script paths but NOT test filenames, so the gap is real. All three ADR citations verified: live-execution-path.md:179-181 and phase-b-barrier.md:190-191 cite both test_p1_execution_path.py and test_p1_second_pass.py as if distinct, deep-crash-margin-floor.md:204 cites test_audit_r14_d1_d2_d3.py. Severity medium is appropriate: a documented runnable command fails and the repo's own convention makes these paths load-bearing.

**修复建议**：

One doc pass: replace the five test_audit_roundN.py names with their current (or post-regroup) file names in AI_AGENT_HANDOFF.md, drop test_live_execution_amount_step from the :604 list, and update the three ADR test-reference blocks to the regrouped names. Then add a cheap guard so it stays true — e.g. a CI grep that every tests/test_*.py token appearing in docs/ exists on disk (a 10-line script), since pytest collection cannot catch referenced-but-deleted files.

---

### 19. coverage-baseline-ratchet-unenforced-and-already-drifted

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `docs/coverage-baseline.md:3`
- `docs/coverage-baseline.md:16`
- `docs/coverage-baseline.md:21`
- `docs/coverage-baseline.md:74`
- `.github/workflows/ci.yml:29`

**发现描述**：

docs/coverage-baseline.md declares itself a '只降不升的 ratchet' (line 5) but nothing enforces it: CI (.github/workflows/ci.yml) runs only ruff + pytest with no coverage step, and pyproject.toml has no [tool.coverage] fail_under. I re-ran the exact documented command and the baseline (one commit old, e7a7938) has already drifted: totals were 9065 stmts/1197 miss, now 8778/1169 (round-22 deletions never reflected); models/margin.py is claimed 95% but measures 93% (a regression the ratchet exists to catch, invisible to everyone), deribit/executor.py claimed 90% vs 89%, backtest/metrics.py claimed 85% vs 81%, strategy/tail_engine/lifecycle.py claimed 66% vs 62%, while backtest/engine.py improved to 98% (doc says 97%) and models/fees.py to 84% (doc says 80%). The three round-22 modules (deribit/pricing.py 100%, deribit/orders_common.py 95%, io_durability.py 89%) appear nowhere in the tables. Line 74 also mischaracterizes run_trade/cli.py's 0% as '脚本入口 if __name__ 块' — that module is 145 statements, ALL missed, containing the full CLI dispatch and --status/--account/--chain rendering (run_trade/cli.py:147 def main), i.e. a real live-path test gap being waved off as an entry-point artifact. Hygiene itself is verified clean: .coverage (77KB), htmlcov/ (126 entries), __pycache__/ (root + per-package), .hypothesis/, .pytest_cache/, .ruff_cache/, crypto_options_trader.egg-info/ are ALL gitignored (.gitignore:3-15) and none are tracked (git ls-files contains none) — the only problem is that htmlcov/index.html, which the baseline points to, is a local-only artifact CI never regenerates.

**验证证据**：

Re-ran the exact documented command (.venv/bin/python -m pytest --cov=. --cov-report=term-missing): TOTAL measured 8778 stmts/1169 miss vs doc's 9065/1197 — exactly as the finding states. Every per-module number matched the finding's claims precisely: models/margin.py 93% (doc 95%), deribit/executor.py 89% (doc 90%), backtest/metrics.py 81% (doc 85%), strategy/tail_engine/lifecycle.py 62% (doc 66%), backtest/engine.py 98% (doc 97%), models/fees.py 84% (doc 80%). deribit/pricing.py (100%), deribit/orders_common.py (95%), io_durability.py (89%) appear in coverage output but nowhere in the doc tables. ci.yml runs only 'ruff check .' and 'python -m pytest -q' — no coverage step; pyproject.toml has no [tool.coverage] fail_under (only the coverage>=7.15.4 dev dependency). run_trade/cli.py is 145 stmts/145 missed containing def main() at :147 with full argparse dispatch and show_status/show_account/show_chain — doc line 74's '脚本入口 if __name__ 块' characterization is false. Hygiene verified clean: .gitignore covers .coverage/.hypothesis/htmlcov/__pycache__/.pytest_cache/.ruff_cache/*.egg-info and git ls-files contains none of them. Severity medium stands: a declared-but-unenforced gate with an already-drifted baseline (margin.py 95→93 is exactly the regression the ratchet claims to catch).

**修复建议**：

Make the ratchet real: add a CI coverage step (`uv run python -m pytest --cov=. --cov-report=term --cov-fail-under=87`) or a [tool.coverage.report] fail_under in pyproject; regenerate the tables from `coverage report` (including deribit/pricing.py, deribit/orders_common.py, io_durability.py) and fix the per-module numbers to the measured values; correct line 74 to admit run_trade/cli.py is untested CLI logic, not an __main__ block; add run_trade/cli.py dispatch at least at smoke level (one test invoking main() with --status against a fixture output dir).

---

### 20. project-guide-config-section-broken-and-stale

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `docs/PROJECT_GUIDE.md:762`
- `docs/PROJECT_GUIDE.md:773`
- `docs/PROJECT_GUIDE.md:780`
- `docs/PROJECT_GUIDE.md:3`
- `docs/PROJECT_GUIDE.md:244`

**发现描述**：

PROJECT_GUIDE.md — which README.md:7 calls the 'Full project documentation' — has three concrete truths-misses left after the cleanup rounds. (1) §15.5 is structurally broken by commit cb960f3: the yaml fence opens at :762 and closes at :769, then lines 773-775 (`one_decision_per_day: true`, `perp_limit_offset_pct: 0.002`, `min_order_value: 0.001`) sit as bare indented text OUTSIDE any fence, followed by a stray closing ``` at :776 — a rendering bug. §15.5 also omits two live defaults that exist in config/default.yaml: `rebalance_threshold: 0.10` (:89) and `order_label_prefix: "cot"` (:92); `rebalance_threshold` is never mentioned anywhere in the guide (grep: zero hits) despite being the live rebalance gate. (2) §15.6 (:780-793) presents three keys as current backtest config that are NOT in default.yaml's backtest section (default.yaml:95-109): `option_fee_btc_per_contract` and `perp_funding_rate_daily` are schema-registered legacy aliases only (config/schema.py:123,131), and `decision_hour_utc` moved to the wheel section (default.yaml:64, schema.py:133-135 'legacy ... 唯一事实源是 wheel.decision_hour_utc' with a cross-section consistency check at schema.py:251-252) — a reader following the guide's backtest block sets a deprecated key. (3) Header rot: :3 states path /home/linus/Documents/crypto_options_trader/ (actual: /Users/linus/Documents/crypto-options-trader; AI_AGENT_HANDOFF.md:3 has the same wrong path) and :4 claims '同步（2026-07）' while the last code round is dated 2026-08-28 (handoff §0.19.4). The §4 module map (:241-246) also predates round 22 — deribit/pricing.py, deribit/orders_common.py and root io_durability.py are absent. For calibration: 15+ other spot-checks PASSED (module paths, run_strategy/_projected_margin_allowed/_prepare_live_context names, size_short_leg formula, IV multiplier table, new_risk_limit 0.10/0.05, PERP_COL, output paths, CLI flags), so staleness is concentrated in these spots.

**验证证据**：

All three truths-misses verified in source. (1) §15.5 fence opens at :762 and closes at :769; lines 773-775 (one_decision_per_day: true / perp_limit_offset_pct: 0.002 / min_order_value: 0.001) sit as bare indented text outside any fence with a stray ``` at :776 — structurally broken as claimed. §15.5 lists only 5 execution keys while default.yaml:80-92 has 9; rebalance_threshold: 0.10 (default.yaml:89) has zero grep hits in the entire guide; order_label_prefix: "cot" (default.yaml:92) also omitted. (2) §15.6 (:780-793) presents option_fee_btc_per_contract and perp_funding_rate_daily as current backtest config; neither exists in default.yaml's backtest section (grep exit 1) — both are schema.py:123/:131 registrations only; decision_hour_utc lives in default.yaml wheel section (:64) with schema.py declaring 'legacy ... 唯一事实源是 wheel.decision_hour_utc' and the cross-section consistency check at ~:251-252. (3) :3 path /home/linus/Documents/crypto_options_trader/ is wrong (actual /Users/linus/...), AI_AGENT_HANDOFF.md:3 has the same wrong path; :4 says 同步（2026-07） while §0.19.4 (line 661) is dated 2026-08-28; the §4 deribit/ map lists only rest/option_chain/portfolio_margin/executor/perp — pricing.py, orders_common.py and root io_durability.py (all verified to exist) are absent. Severity medium stands: concrete rendering break plus advice that steers readers to deprecated keys.

**修复建议**：

Repair §15.5's fence and list the full execution block from default.yaml (including rebalance_threshold and order_label_prefix); rewrite §15.6 to match default.yaml exactly and move the two legacy aliases into a 'legacy keys (schema 兼容, 不在 default.yaml)' note alongside the existing decision_hour_utc footnote; add the three round-22 modules to the §4 map; fix the path header (or delete it) and update the sync-date line — ideally derive the path line out entirely since it hardcodes one machine's home dir.

---

### 37. conftest-residual-duplication-and-unittest-boilerplate

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `tests/conftest.py:29`
- `tests/test_audit_r16_e4_f1_f2_d3_bundle_e1_e2_e3_dc1.py:42`
- `tests/test_audit_r18_reverse_debit_wings_rollback.py:18`
- `tests/test_audit_r13_c1_f1_l1_c2_c3_c4_c5_l2.py:39`
- `tests/test_live_state_reconciliation.py:41`
- `tests/test_theory_fixes.py:43`

**发现描述**：

conftest.py itself is good: make_rebalancer/FakeDeribitRest/put_quote/on_grid/ZERO_COST_CFG are consumed by 16 files and genuinely collapsed the old 20-construction/39-fake-REST sprawl its docstring describes. But collapse stopped one layer short. Remaining copy-paste: `InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")` is re-declared in 13 files (14 occurrences); `NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)` is re-derived in test_audit_r16:39, test_wheel_settlement_phases.py:30 and test_theory_fixes.py:43 even though conftest.py:29 exports SHARED_NOW (only test_audit_r13:14 imports it); the `_q()` OptionQuote factory exists in two gradations (test_audit_r16:42 with mark/delta/spot/ts kwargs vs test_audit_r18:18 as a 4-arg subset); `_open_lot()` SyntheticExposureLot factories are near-identical 17-line copies (test_audit_r13:39-55 vs test_live_state_reconciliation.py:41-58); and run_trade-facing FakePerp/FakeRebalancer anonymous stubs are re-written per test in test_live_execution.py (3 pairs), test_live_state_reconciliation.py:307-316 and test_audit_r14:155-161. Separately, all 40 test files are unittest.TestCase subclasses each ending with an identical `if __name__ == "__main__": unittest.main()` block (~40 dead blocks / ~120 lines) under a pytest-only runner (pyproject [tool.pytest.ini_options], CI runs pytest) — harmless but pure noise, and it blocks the idiomatic pytest-fixture home for the duplicated setup above.

**验证证据**：

Every countable claim verified exactly. InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC") literal: 14 occurrences across 13 test files. NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC) re-derived in exactly test_audit_r16:39, test_wheel_settlement_phases.py:30, test_theory_fixes.py:43, while conftest.py:29 SHARED_NOW is imported only by test_audit_r13:14. Two _q gradations confirmed: r16:42 (mark/delta/spot/ts kwargs) vs r18:18 (4-arg subset). Two near-identical _open_lot copies: test_audit_r13:39-55 vs test_live_state_reconciliation.py:41-58 (17 lines each, differing only in perp_reference_price/basis_strike 100_000 vs 90_000 and parameters — an overrides-based factory covers both). FakePerp defined 3× in test_live_execution.py (:54, :81, :116) plus FakePerp/FakeRebalancer pairs at test_live_state_reconciliation.py:307-316 and test_audit_r14:155-161. Exactly 40 files contain unittest.TestCase and exactly 40 contain 'if __name__ == "__main__": unittest.main()' under a pytest-only runner (pyproject [tool.pytest.ini_options] at :48; CI runs pytest). conftest consumed by 16 files as claimed. The suggested extension (DEFAULT_SPEC, generalized quote(), open_lot(**overrides), result stub) is additive and breaks nothing — no test imports from another test module (verified). Severity low is correct: harmless noise, pure hygiene.

**修复建议**：

Extend conftest with the four missing primitives: DEFAULT_SPEC, quote() (generalized from r16's _q), open_lot(**overrides), and a rebalance_result(executed=...) stub replacing the type("Result", (), {...}) calls; re-point the three local NOW definitions at SHARED_NOW (or import as NOW). Optionally strip the 40 unittest.main() blocks in the same pass as the file regrouping; a full unittest→pytest-style migration is not worth it on its own.

---

## 配置与打包（config-packaging）

### 4. wheel-is-broken-io_durability-missing-from-py-modules

**严重度**：高 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `pyproject.toml:32-40`
- `execution/live_state.py:12`
- `data/cache.py:12`
- `run_trade/cli.py:18`
- `README.md:143`
- `.github/workflows/ci.yml:23`

**发现描述**：

Root module io_durability.py is imported by two packaged modules (execution/live_state.py:12 `from io_durability import atomic_replace, load_with_bak`; data/cache.py:12 same) but is absent from [tool.setuptools] py-modules (pyproject.toml:33-40 lists only common, run_all, run_walk_forward, step1_data, step2_factor, step4_backtest). Reproduced end-to-end: `uv build --wheel` produces a wheel that contains no io_durability.py (confirmed via unzip -l); installing it into a fresh venv makes the documented `cot` entry point crash on every subcommand — run_trade/cli.py:18 imports execution.live_state → ModuleNotFoundError: No module named 'io_durability'; `import data.cache` fails identically. So README.md:143's claim 'The wheel installs a cot console entry point' describes a deployment path that cannot work at v0.1.0. CI (.github/workflows/ci.yml) only runs `uv sync --locked --extra dev` (editable/path install, where io_durability resolves from the repo root) plus ruff/pytest — it never builds or smoke-installs the wheel, which is why the break is invisible. Root cause is structural: the flat layout means every root script that packages import from must be hand-enumerated in py-modules, and the list has already drifted once.

**验证证据**：

Independently reproduced end-to-end: `uv build --wheel` produces crypto_options_trader-0.1.0-py3-none-any.whl whose listing contains common.py, run_all.py, execution/live_state.py, data/cache.py etc. but NO io_durability.py (pyproject.toml:33-40 py-modules omits it). Installing into a fresh venv, `cot --help` crashes with ModuleNotFoundError: No module named 'io_durability' at execution/live_state.py:12 (verified traceback); data/cache.py:12 has the identical import so `import data.cache` from site-packages fails by the same mechanism. README.md:143 documents the wheel and cot entry point as the deployment path. .github/workflows/ci.yml only runs `uv sync --locked --extra dev` + ruff + pytest — it never builds or smoke-installs the wheel, so CI cannot catch this. Suggestion (add io_durability to py-modules + wheel smoke test in CI) is correct and non-breaking.

**修复建议**：

Add "io_durability" to [tool.setuptools] py-modules. Then add a CI step that closes the blind spot permanently: `uv build --wheel` followed by installing the wheel into a throwaway venv and running `<venv>/bin/cot --help` (or `python -c "import execution.live_state, data.cache"`). Longer term, consider promoting io_durability.py and common.py into the existing packages (e.g. execution/ or a cot_common package) so packages never depend on hand-listed root modules.

---

### 21. four-dependency-sources-dual-dev-lists-already-drifted

**严重度**：中 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `pyproject.toml:19-25`
- `pyproject.toml:63-70`
- `requirements-dev.txt:1-8`
- `requirements.txt:1-5`
- `.github/workflows/ci.yml:23`
- `docs/coverage-baseline.md:81-85`

**发现描述**：

Dependency truth lives in four places: (1) [project.optional-dependencies].dev = pytest, ruff, hypothesis (pyproject.toml:20-25); (2) [dependency-groups].dev = those plus coverage and pytest-cov (pyproject.toml:63-70); (3) requirements-dev.txt, a hand-synced mirror of (2) per its own header comment 'dev 依赖的单一事实源是 [dependency-groups].dev；本文件按组内容同步维护'; (4) requirements.txt mirroring runtime deps. The two in-file dev lists have ALREADY drifted: coverage and pytest-cov exist only in dependency-groups, not in the optional extra. Consequence: `pip install .[dev]` or `uv pip install -e '.[dev]'` (the standard PEP-621 route) yields a dev env without pytest-cov/coverage, so the coverage-baseline.md commands (`.venv/bin/python -m pytest --cov=...`, docs/coverage-baseline.md:81) fail in such envs even though CI passes — CI happens to install both lists via `uv sync --locked --extra dev` (uv installs the default `dev` group AND the `dev` extra). uv.lock (23 pins) is the real version authority and CI treats it as such; the other three sources are redundancy that can only drift, not constrain.

**验证证据**：

Verified drift inside pyproject.toml itself: [project.optional-dependencies].dev (lines 20-25) = pytest/ruff/hypothesis only; [dependency-groups].dev (lines 64-70) adds coverage>=7.15.4 and pytest-cov>=5.0. requirements-dev.txt mirrors the group (coverage, pytest-cov included) with header declaring the dependency-group the source of truth; requirements.txt mirrors runtime deps; uv.lock is the version authority CI consumes via `uv sync --locked --extra dev` (which installs both group and extra). Consequence verified: coverage-baseline.md:79-81 commands (`pytest --cov`, `coverage report`) require pytest-cov/coverage, which `pip install .[dev]` does not install. Minor overstatement: the repo's documented pip route (PROJECT_GUIDE §17.1 lines 827-828) uses requirements-dev.txt which DOES include coverage/pytest-cov, so only the undocumented `.[dev]` extra route is broken — but the four-sources redundancy and the in-file drift are real.

**修复建议**：

Pick one dev-declaration mechanism. Simplest consistent story: keep [dependency-groups].dev as the single source (uv-native, consumed by uv.lock); delete [project.optional-dependencies] entirely (nothing in the repo consumes `--extra dev` semantics beyond CI, which can switch to plain `uv sync --locked`); reduce requirements.txt/requirements-dev.txt to two-line shim files (`-e .` / a comment pointing at uv sync) or delete them and update PROJECT_GUIDE §17.1 to show only the uv path. That collapses four sources to two (pyproject ranges + uv.lock pins).

---

### 22. config-defaults-triplicated-no-defaults-layer

**严重度**：中 ｜ **工作量**：中 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `config/schema.py:1-18`
- `config/schema.py:24-150`
- `strategy/wheel.py:671-686`
- `models/fees.py:52-66`
- `backtest/engine.py:88`
- `strategy/tail_engine/helpers.py:26-41`
- `run_trade/executor.py:211`

**发现描述**：

The config layer has a schema (keys/types/constraints) and a values file (config/default.yaml, 84 keys), but no defaults layer — values are re-hardcoded in ~120 `.get(key, <numeric literal>)` sites across src (verified by scanner; 84 distinct keys). schema.py's docstring claims 'Single source of truth for the valid config keys' but the value dimension has three competing sources: default.yaml, dataclass defaults (models/margin.py:40-60), and the scattered literals. A diff of every literal against default.yaml found 9 divergent site-values, including real inconsistencies: backtest/engine.py:88 falls back option_slippage_pct to 0.0 while default.yaml:99 ships 0.02; models/fees.py:56-58 fall back delivery rate / perp fee bps to 0 while default.yaml ships 0.00015 / 5.0 (intentional zero-cost-for-tests per the local comment, but undocumented as a deliberate divergence from the shipped config); and strategy/wheel.py:671-680 vs strategy/tail_engine/helpers.py:29-31 use the SAME bare key names (put_delta, call_delta, max_entry_spread_pct) with different fallback values feeding different sections (0.25/0.25/0.15 vs 0.12/0.12/0.20) — easy to 'fix' the wrong one. There is no parity test pinning default.yaml to any of this. In practice load_config always supplies every key (schema requires all 13 sections, default.yaml has all keys), so the fallbacks fire only for hand-built dicts — i.e. they are an invisible second config dialect used by tests and any programmatic caller, and nothing keeps it in sync with the file users actually edit.

**验证证据**：

Verified: 113 numeric-literal `.get(key, <literal>)` sites in src (finding claimed ~120; magnitude matches). Concrete divergences confirmed: backtest/engine.py:88 `backtest_cfg.get("option_slippage_pct", 0.0)` vs default.yaml:99 `option_slippage_pct: 0.02`; models/fees.py:56-58 fall back option_delivery_rate/perp_trade_fee_bps to 0.0 vs default.yaml 0.00015/5.0 (intentional per local comment, but a live divergence). No parity test exists — tests/test_config_and_parsing.py only tests validation errors, nothing compares default.yaml to fallback literals. Caveats: the wheel.py:671-680 vs tail_engine/helpers.py:29-31 sub-claim is weaker than presented — both fallbacks exactly match their OWN sections' default.yaml values (wheel 0.25/0.25/0.15, tail 0.12/0.12/0.20) and read different sections (w.get vs t.get), so that is per-section-correct behavior, not drift; and fallbacks fire mainly for hand-built test dicts since loaded configs carry the keys (except the 8 legacy keys, e.g. margin_config_from_dict's 0.10/0.30 fallbacks fire on every load of default.yaml). Core structural claim (three competing value sources, drifted literals, no parity test) stands.

**修复建议**：

Add a DEFAULTS dict to config/schema.py (section → key → default value, sitting next to SCHEMA so they co-evolve), have common.load_config deep-merge user yaml over it, and add one property/unit test asserting (a) SCHEMA keys == DEFAULTS keys == default.yaml keys and (b) default.yaml values == DEFAULTS values. Then delete the numeric literals from consumer .get calls (plain `cfg["wheel"]["put_delta"]`), keeping intentional test-zero-cost configs in tests/conftest.py where they are explicit. This also makes MarginConfig/TailConfig/WheelConfig factories one-line mappings.

---

### 38. legacy-margin-keys-silently-feed-live-gating-defaults

**严重度**：低（原判 中，验证修正） ｜ **工作量**：小 ｜ **裁定**：REFUTED（不成立）

**涉及文件**：

- `models/margin.py:80-98`
- `config/schema.py:50-55`
- `config/schema.py:73`
- `config/schema.py:107-110`

**发现描述**：

Eight legacy keys remain registered in SCHEMA but absent from default.yaml/account.example.yaml: margin.max_mm_pct, max_mm_pct_calm, max_mm_pct_volatile, wheel.contracts, execution.dry_run, backtest.decision_hour_utc, backtest.option_fee_btc_per_contract, backtest.perp_funding_rate_daily. The compat handling is mostly tidy (_warn_legacy_key at models/margin.py:86-91), but the margin keys are not inert: margin_config_from_dict (models/margin.py:88,96-98) uses max_mm_pct_calm as the DEFAULT FEEDER for new_risk_limit_calm, and min(max_mm_pct_volatile, 0.05) for new_risk_limit_volatile. So a pre-Phase-4 live account.yaml carrying only max_mm_pct_calm: 0.15 silently changes the actual live new-position gate to 15% while README.md:47-48 tells the operator 'max_mm_pct_calm/volatile are legacy keys: runtime gating uses new_risk_limit_*' with documented defaults 10%/5% — a silent divergence from documented behavior on the real-money gating path. The other five legacy keys (dry_run, decision_hour_utc, fee aliases) are true inert aliases consumed only as .get fallbacks.

**验证证据**：

The mechanical chain is real — models/margin.py:88 `calm = m.get("max_mm_pct_calm", m.get("max_mm_pct", 0.10))` feeds line 96 `new_risk_limit_calm=m.get("new_risk_limit_calm", calm)`, consumed by run_trade/margin_gate.py:59 — but the finding's core claim of 'silent divergence from documented behavior' is contradicted by the documentation it cites. README.md:47-48 reads in full: 'max_mm_pct_calm/volatile are legacy keys: runtime gating uses new_risk_limit_* (they only feed defaults when new_risk_limit_* is absent)' — the finding quotes this truncated, cutting off the parenthetical that documents exactly the feeder behavior it calls a divergence. config/schema.py:51-52 states the same design ('此二者仅在 new_risk_limit_* 缺省时充当默认值来源'), and margin.py:84-85 documents it. An operator whose legacy yaml sets max_mm_pct_calm: 0.15 with no new key gets their explicitly-configured value honored as the default — that is documented back-compat, not a silent divergence. The 8 legacy keys' absence from default.yaml/account.example.yaml is confirmed, and the missing deprecation warning on max_mm_pct_calm/_volatile (only max_mm_pct and wheel.contracts warn, margin.py:86-91) is a minor log-visibility nit consistent with treating those two as the current default-source rather than deprecated aliases. The suggestion to default straight to 0.10/0.05 would itself contradict the README.

**修复建议**（REFUTED 项，建议仅供参考）：

Decouple the two concerns: (a) make legacy margin keys pure aliases that warn AND require the operator to acknowledge, or stop feeding new_risk_limit_* from them entirely (default straight to 0.10/0.05 like the docs say) — the 'back-compat' value of honoring a deprecated risk limit on the live gate is negative; (b) for the five inert aliases, either drop them from SCHEMA (strict validation then errors on old yamls with a pointed message) or add a load-time warning in common.load_config listing deprecated keys seen, so legacy usage is visible in live logs rather than discovered at factory time.

---

### 39. project-guide-config-reference-has-broken-fence-and-stale-values

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `docs/PROJECT_GUIDE.md:760-776`
- `docs/PROJECT_GUIDE.md:780-793`
- `docs/PROJECT_GUIDE.md:3`

**发现描述**：

§15.5 (the execution config reference) has a torn YAML code block: the fence closes at line 769, a `>` blockquote about execution.dry_run is inserted at 771-772, and three real execution keys (`one_decision_per_day: true`, `perp_limit_offset_pct: 0.002`, `min_order_value: 0.001`) land at 773-775 OUTSIDE any code block (rendering as prose) before an orphan closing fence at 776. Additionally §15.6 (lines 780-793) presents the backtest reference with `allow_delivery_price_proxy: true  # 仅 synthetic smoke`, contradicting the shipped default.yaml:108 which is `false` ('默认关闭（审计 DC2）：正式回测缺失交割价应 fail-closed') — a reader copying the reference block flips a fail-closed safety default to open. And the guide's header (line 3) still states the repo path as `/home/linus/Documents/crypto_options_trader/` — wrong OS, wrong directory name (underscore vs hyphen) — stale from the original Linux checkout. Three cleanup rounds fixed documented doc-lies but this config-reference section, the one operators copy from, still carries these.

**验证证据**：

All three sub-claims verified by direct read. §15.5: yaml fence opens line 762 and closes at 769; the `>` blockquote about execution.dry_run occupies 771-772; lines 773-775 (`one_decision_per_day: true`, `perp_limit_offset_pct: 0.002`, `min_order_value: 0.001`) sit outside any fence with an orphan closing fence at 776 — these render as prose. §15.6 line 792: `allow_delivery_price_proxy: true  # 仅 synthetic smoke` contradicts default.yaml:108 `allow_delivery_price_proxy: false` with comment '默认关闭（审计 DC2）：正式回测缺失交割价应 fail-closed' — copying the reference flips a fail-closed default (though the smoke entry points step4_backtest.py:35 and run_walk_forward.py:84 set it programmatically, so the guide value is purely reference). Line 3 header: `> 路径：/home/linus/Documents/crypto_options_trader/` — stale Linux path with underscore vs actual /Users/linus/Documents/crypto-options-trader. Low severity appropriate for a docs fix.

**修复建议**：

Repair §15.5: merge lines 773-775 back into the yaml fence and move the dry_run note to a normal `>` paragraph after the block. In §15.6 set `allow_delivery_price_proxy: false` (with the smoke-only note retained as a comment) so the reference matches default.yaml. Fix the header path or delete it — the guide is version-controlled next to the code and needs no absolute path.

---

### 40. audit-runner-scripts-tracked-as-docs

**严重度**：低 ｜ **工作量**：小 ｜ **裁定**：CONFIRMED

**涉及文件**：

- `docs/audits/claude_audit_round14.js`
- `docs/audits/claude_audit_round15.js`
- `docs/audits/claude_audit_round16.js`
- `docs/audits/claude_audit_workflow.js`

**发现描述**：

Four .js files totalling ~104KB (claude_audit_round14/15/16/workflow.js) are git-tracked under docs/audits/. They are not audit reports — they are Claude workflow-runner scripts (agent-phase definitions with `export const meta`), i.e. tooling input, and they hardcode a stale environment (`REPO = '/home/linus/Documents/crypto_options_trader'`, 'Python 3.13' — the repo is now /Users/linus/Documents/crypto-options-trader on py3.12). Past audit ROUNDS already purged the misleading prose; these remain as executable clutter that search hits when grepping docs (e.g. a grep for 'Python 3.13' or the old path returns doc files), and they document a directory layout that no longer exists, which is exactly the class of stale-reference noise the prior rounds were removing.

**验证证据**：

`git ls-files docs/audits/` confirms all four .js files tracked (29690+13783+21966+38441 ≈ 104KB total). claude_audit_workflow.js is a workflow-runner definition (`export const meta` with phases, `const REPO = '/home/linus/Documents/crypto_options_trader'`, context string 'Python 3.13，依赖在 .venv') — tooling input, not an audit report, and it hardcodes the stale path (underscore form, /home/linus) and a Python version that does not match the repo (requires-python >=3.12, .venv is 3.12-era). They pollute greps of docs/ for current facts. Severity low is appropriate: clutter/stale-reference risk, no runtime impact.

**修复建议**：

Either move them out of the repo (they are personal workflow tooling, not project docs — e.g. ~/.claude/workflows/ or a sibling directory), or if they must stay for provenance, rename to .txt/.workflow under docs/audits/archive/ with a one-line README noting they are historical runner scripts with stale paths, so no one treats them as current documentation or executable workflow definitions.

---
