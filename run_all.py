#!/usr/bin/env python3
"""一键跑通研究流水线（离线模式，无需 Deribit API）。"""

from step1_data import run_step1
from step2_factor import run_step2
from step3_substrat import run_step3
from step4_backtest import run_step4


def main() -> None:
    print("=" * 55)
    print("Crypto Options Trader — 研究流水线")
    print("=" * 55)

    run_step1()
    print()
    run_step2()
    print()
    run_step3()
    print()
    run_step4()
    print()
    print("完成！下一步：")
    print("  python run_trade.py --status   # 查看 Wheel 阶段")
    print("  python run_trade.py --plan     # Deribit 调仓计划")


if __name__ == "__main__":
    main()
