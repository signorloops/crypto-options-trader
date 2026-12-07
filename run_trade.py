#!/usr/bin/env python3
"""
实盘入口（薄壳）— Wheel + Perp + Calendar

用法：
  python run_trade.py --plan       # 生成调仓计划
  python run_trade.py --execute    # 真实下单（主网需键入 MAINNET 或 --yes-mainnet）
  python run_trade.py --monitor    # 只读风控巡检（告警退出码 2）
  python run_trade.py --account    # 查看账户
  python run_trade.py --chain      # 期权链摘要
  python run_trade.py --status     # Wheel 当前阶段

实现拆分在 run_trade/ 包：cli（展示+main）/ live_state（持久化）/
margin_gate（保证金闸门）/ executor（执行编排）。本文件仅保留入口，
保证 `python run_trade.py` 与 `from run_trade import ...` 两条路径都可用。
"""

from run_trade.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
