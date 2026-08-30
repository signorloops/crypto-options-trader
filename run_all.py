#!/usr/bin/env python3
"""一键跑通研究流水线（离线模式，无需 Deribit API）。"""

import logging

from config.logging_setup import log_setup
from step1_data import run_step1
from step2_factor import run_step2
from step4_backtest import run_step4
from strategy.tail_engine.cli import run_step3

logger = logging.getLogger(__name__)


def main() -> None:
    log_setup()
    logger.info("=" * 55)
    logger.info("Crypto Options Trader — 研究流水线")
    logger.info("=" * 55)

    run_step1()
    logger.info("")
    run_step2()
    logger.info("")
    run_step3()
    logger.info("")
    run_step4()
    logger.info("")
    logger.info("完成！下一步：")
    logger.info("  python run_trade.py --status   # 查看 Wheel 阶段（wheel 安装后用 cot --status）")
    logger.info("  python run_trade.py --plan     # Deribit 调仓计划")


if __name__ == "__main__":
    main()
