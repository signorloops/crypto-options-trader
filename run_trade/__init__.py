"""实盘入口包 — Wheel + Perp + Calendar。

拆分自原单文件 run_trade.py（736 行四职责混杂）：
- cli.py        CLI 展示（show_status / show_account / show_chain）与 main
- live_state.py live state 持久化（_persist_live_state）与交易所实盘状态采集
- margin_gate.py 保证金投影闸门（_projected_margin_allowed）
- executor.py   执行编排（run_strategy / _execute_live_target / 目标解析）

薄入口仍是仓库根目录的 run_trade.py（python run_trade.py --plan 等用法不变）。
"""
