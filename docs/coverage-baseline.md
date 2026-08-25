# Coverage Baseline

> 基线日期：2026-08-26。命令：`.venv/bin/python -m pytest --cov=. --cov-report=term-missing --cov-report=html`
> 总体：**9065 stmts / 1197 miss = 87%**（含 tests/ 自身）。HTML 报告：`htmlcov/index.html`。
> 规则：本文件是**只降不升的 ratchet 基线**——任何 PR 使下列数字变差即为回归；
> 提升后应更新对应行。低于 80% 的模块标 ⚠️，附一行原因与去向。

## 核心交易路径（不可回退区）

| 模块 | 覆盖率 | 备注 |
|------|--------|------|
| accounting/ledger.py | 100% | |
| accounting/portfolio.py | 100% | |
| accounting/premium.py | 96% | |
| backtest/engine.py | 97% | |
| deribit/executor.py | 90% | 剩余 42 行主要是 REST 异常分支 |
| execution/live_state.py | 93% | |
| execution/lock.py | 100% | |
| execution/paper.py | 100% | |
| execution/strategy_state.py | 90% | |
| models/margin.py | 95% | |
| models/option_math.py | 90% | |
| models/symbols.py | 99% | |
| risk/limits.py | 100% | |
| strategy/intents.py | 100% | |
| strategy/iv_sizing.py | 100% | |
| strategy/premium.py | 100% | |
| strategy/wheel.py | 94% | `_build_order`/`_sell_regular_candidates` 拆分后新增 helper 已被 tests/test_build_order_decomposed.py 与 tests/test_sell_candidates_decomposed.py 覆盖 |
| strategy/wheel_lifecycle.py | 98% | |

## 二级模块（80% 区）

| 模块 | 覆盖率 | 备注 |
|------|--------|------|
| backtest/metrics.py | 85% | |
| backtest/walk_forward.py | 84% | |
| data/cache.py | 88% | |
| data/historical.py | 98% | |
| deribit/perp.py | 78% | ⚠️ REST 细节分支，见下 |
| deribit/portfolio_margin.py | 77% | ⚠️ 同上 |
| deribit/rest.py | 72% | ⚠️ 同上 |
| execution/orders.py | 79% | ⚠️ |
| models/fees.py | 80% | |
| strategy/calendar.py | 89% | |
| strategy/carcass.py | 83% | |
| strategy/drawdown_puts.py | 90% | |
| strategy/lots.py | 87% | |
| strategy/tail.py | 82% | |
| strategy/tail_engine/manager.py | 94% | |
| strategy/tail_engine/orchestrator.py | 95% | |
| strategy/tail_engine/state.py | 84% | |
| strategy/trend.py | 93% | |
| strategy/wheel_ops.py | 94% | |

## 低于 80% 的模块与原因

| 模块 | 覆盖率 | 原因 / 去向 |
|------|--------|-------------|
| data/deribit_history.py | 0% | 独立抓取脚本，计划纳入 smoke 测试 |
| deribit/option_chain.py | 35% | 依赖真实 API 响应形状；用 recorded fixture 补 |
| deribit/rest.py | 72% | 网络客户端；用 mock transport 补齐错误分支 |
| deribit/perp.py | 78% | 同上 |
| deribit/portfolio_margin.py | 77% | simulate_portfolio 分支，fixture 补 |
| execution/orders.py | 79% | 撤单/改单失败分支 |
| run_trade/executor.py | 56% | 实盘入口，需 dry-run harness |
| run_trade/live_state.py | 71% | 同上 |
| run_trade/margin_gate.py | 74% | 同上 |
| strategy/tail_engine/cli.py | 21% | CLI 参数解析，用 CliRunner 补 |
| strategy/tail_engine/helpers.py | 68% | 回测工具函数 |
| strategy/tail_engine/lifecycle.py | 66% | 尾部对冲生命周期，配 fixture |
| strategy/vol_attribute.py | 41% | 归因分析，优先级低 |
| common.py | 60% | 杂项工具 |
| step1_data.py / step2_factor.py / step4_backtest.py | 41% / 25% / 0% | 离线研究脚本，非交易路径 |
| run_all.py / run_walk_forward.py / run_trade/cli.py 等 | 0% | 脚本入口 `if __name__` 块 |

## 复现

```bash
.venv/bin/python -m pytest --cov=. --cov-report=term-missing --cov-report=html
# 快速查看（不含 tests/）：
.venv/bin/python -m coverage report | grep -v '^tests/'
```

依赖（已加入 `pyproject.toml` dev 组与 `requirements-dev.txt`）：
`pytest-cov>=5.0`、`coverage`。
