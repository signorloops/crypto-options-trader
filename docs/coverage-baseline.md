# Coverage Baseline

> 基线日期：2026-08-30（第二十三轮审计 #19 重建）。命令：`.venv/bin/python -m pytest --cov=. --cov-report=term-missing --cov-report=html`
> 总体：**8773 stmts / 1121 miss = 87%**（含 tests/ 自身；cli 冒烟测试后）。HTML 报告：`htmlcov/index.html`（本地产物，不入库）。
> 规则：本文件是**只降不升的 ratchet 基线**——任何 PR 使下列数字变差即为回归；
> 提升后应更新对应行。低于 80% 的模块标 ⚠️，附一行原因与去向。
> 强制：CI（`.github/workflows/ci.yml`）带 `--cov-fail-under` 跑 pytest，跌破即红。

## 核心交易路径（不可回退区）

| 模块 | 覆盖率 | 备注 |
|------|--------|------|
| accounting/ledger.py | 100% | |
| accounting/portfolio.py | 100% | |
| accounting/premium.py | 96% | |
| backtest/engine.py | 98% | |
| deribit/executor.py | 89% | 剩余 42 行主要是 REST 异常分支 |
| deribit/pricing.py | 100% | 第 22 轮拆出的限价/tick 原语 |
| execution/live_state.py | 96% | |
| execution/lock.py | 100% | |
| execution/paper.py | 100% | |
| execution/strategy_state.py | 90% | |
| io_durability.py | 89% | 原子写 + .bak 回退 |
| models/margin.py | 93% | |
| models/option_math.py | 92% | |
| models/symbols.py | 99% | |
| risk/limits.py | 100% | |
| strategy/intents.py | 100% | |
| strategy/iv_sizing.py | 100% | |
| strategy/premium.py | 97% | |
| strategy/wheel.py | 94% | `_build_order`/`_sell_regular_candidates` 拆分后新增 helper 已被 tests/test_build_order_decomposed.py 与 tests/test_sell_candidates_decomposed.py 覆盖 |
| strategy/wheel_lifecycle.py | 98% | |

## 二级模块（80% 区）

| 模块 | 覆盖率 | 备注 |
|------|--------|------|
| backtest/metrics.py | 81% | |
| backtest/research/backtest.py | 84% | |
| backtest/research/factors.py | 82% | |
| backtest/walk_forward.py | 84% | |
| config/schema.py | 80% | |
| data/cache.py | 91% | |
| data/historical.py | 98% | |
| deribit/orders_common.py | 95% | |
| deribit/perp.py | 78% | ⚠️ REST 细节分支，见下 |
| deribit/portfolio_margin.py | 77% | ⚠️ 同上 |
| deribit/rest.py | 72% | ⚠️ 同上 |
| execution/fills.py | 90% | |
| execution/orders.py | 79% | ⚠️ |
| models/fees.py | 84% | |
| models/perp.py | 91% | |
| strategy/actions.py | 100% | |
| strategy/calendar.py | 95% | |
| strategy/carcass.py | 81% | |
| strategy/drawdown_puts.py | 90% | |
| strategy/lots.py | 93% | |
| strategy/regime.py | 100% | |
| strategy/rollover.py | 83% | |
| strategy/tail.py | 82% | |
| strategy/tail_engine/manager.py | 94% | |
| strategy/tail_engine/orchestrator.py | 95% | |
| strategy/tail_engine/state.py | 91% | |
| strategy/trend.py | 93% | |
| strategy/wheel_ops.py | 96% | |

## 低于 80% 的模块与原因

| 模块 | 覆盖率 | 原因 / 去向 |
|------|--------|-------------|
| common.py | 59% | 杂项工具（load_config 主路径已覆盖，log_setup/merge 分支未） |
| data/deribit_history.py | 0% | 独立抓取脚本，计划纳入 smoke 测试 |
| deribit/option_chain.py | 35% | 依赖真实 API 响应形状；用 recorded fixture 补 |
| deribit/rest.py | 72% | 网络客户端；用 mock transport 补齐错误分支 |
| deribit/perp.py | 78% | 同上 |
| deribit/portfolio_margin.py | 77% | simulate_portfolio 分支，fixture 补 |
| execution/orders.py | 79% | 撤单/改单失败分支 |
| run_trade/cli.py | 33% | ⚠️ 部分缺口：argparse 分发与错误处理已由 tests/test_cli_smoke.py 冒烟；--account/--chain 渲染仍未测 |
| run_trade/executor.py | 57% | 实盘入口，需 dry-run harness |
| run_trade/live_state.py | 71% | 同上 |
| run_trade/margin_gate.py | 74% | 同上 |
| strategy/tail_engine/__init__.py | 67% | lazy `__getattr__` 分支 |
| strategy/tail_engine/cli.py | 21% | CLI 参数解析，用 CliRunner 补 |
| strategy/tail_engine/helpers.py | 70% | 回测工具函数 |
| strategy/tail_engine/lifecycle.py | 62% | 尾部对冲生命周期，配 fixture |
| strategy/vol_attribute.py | 41% | 归因分析，优先级低 |
| step1_data.py / step2_factor.py / step4_backtest.py | 41% / 27% / 0% | 离线研究脚本，非交易路径 |
| run_all.py / run_walk_forward.py / run_trade.py | 0% | 纯编排入口（`__main__` 块 + 薄委托） |

## 复现

```bash
.venv/bin/python -m pytest --cov=. --cov-report=term-missing --cov-report=html
# 快速查看（不含 tests/）：
.venv/bin/python -m coverage report | grep -v '^tests/'
```

依赖（已加入 `pyproject.toml` dev 组与 `requirements-dev.txt`）：
`pytest-cov>=5.0`、`coverage`。
