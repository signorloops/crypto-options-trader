"""CLI 展示与入口调度。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import argparse
import json
import logging

from config.loader import load_config
from config.logging_setup import log_setup
from config.paths import LIVE_LOG_PATH, WHEEL_JOURNAL_PATH, ensure_output_dirs
from deribit.executor import OptionsRebalancer
from deribit.option_chain import fetch_deribit_option_chain
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import portfolio_mm_btc
from deribit.rest import DeribitRest
from execution.live_state import LiveExecutionState
from execution.lock import live_execution_lock
from models.instruments import PERP_COL
from models.margin import margin_config_from_dict
from models.perp import btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from run_trade.executor import run_strategy
from run_trade.live_state import adopt_live_state

logger = logging.getLogger(__name__)


def show_status(cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    # 实盘部署的主数据源是 execution_state.json（含真实成交/持仓/committed
    # 策略），离线研究 journal 只在无实盘状态时作回退（P2-28）。
    live_state = LiveExecutionState.load()
    if live_state is not None:
        logger.info(f"实盘状态: {live_state.status} ({live_state.updated_at})")
        logger.info(f"阶段: {live_state.phase}")
        logger.info(f"regime: {live_state.regime}")
        actual = live_state.actual_positions
        if actual:
            logger.info("实盘持仓:")
            for sym, qty in actual.items():
                if sym == PERP_COL:
                    logger.info(f"  Perp {abs(qty):.0f} 张 {'多' if qty > 0 else '空'}")
                else:
                    side = "卖" if qty < 0 else "买"
                    logger.info(f"  {side} {abs(qty):.1f} 张 {sym}")
        return

    if not WHEEL_JOURNAL_PATH.exists():
        logger.info("尚无 Wheel 日志，请先运行 run_all.py 或 run_trade.py --plan")
        return
    journal = json.loads(WHEEL_JOURNAL_PATH.read_text(encoding="utf-8"))
    if not journal:
        logger.info("Wheel 日志为空")
        return
    last = journal[-1]
    logger.info(f"日期: {last['date']}")
    logger.info(f"阶段: {last['phase']}")
    logger.info(f"IV rank: {last.get('iv_rank', 0):.1%}")
    logger.info(f"现货: {last.get('spot', 0):,.0f}")
    actions = list(last.get("wheel_actions", [])) + list(last.get("tail_actions", []))
    if actions:
        logger.info("最近动作:")
        for a in actions:
            logger.info(f"  · {a}")
    pos = last.get("positions", {})
    if pos:
        logger.info("持仓:")
        for sym, qty in pos.items():
            if sym == PERP_COL:
                spot = last.get("spot", 0)
                btc_eq = btc_exposure_from_contracts(qty, spot, spec)
                side = "多" if qty > 0 else "空"
                logger.info(
                    f"  {side} {spec.symbol} {abs(qty):.0f} 张 "
                    f"(≈{abs(btc_eq):.4f} BTC, inverse)"
                )
            else:
                side = "卖" if qty < 0 else "买"
                logger.info(f"  {side} {abs(qty):.1f} 张 {sym}")


def show_account(cfg: dict) -> None:
    rebalancer = OptionsRebalancer(cfg)
    rest = rebalancer.rest
    perp = PerpExecutor(rest, get_perp_symbol(cfg), cfg)
    perp.spec = perp.fetch_spec_from_api()
    summary = rebalancer.get_account_summary()
    positions = rebalancer.get_positions()
    contracts = perp.get_position()
    logger.info(f"账户币种: {rebalancer.currency}")
    equity = summary.get("equity", 0)
    mm = summary.get("maintenance_margin", 0)
    for k, v in summary.items():
        logger.info(f"  {k}: {v:.6f} BTC")
    if equity > 0 and mm > 0:
        logger.info(f"  mm_pct: {mm / equity:.2%} (维持保证金 / 权益)")

    live_state = LiveExecutionState.load()
    if live_state is not None:
        last_pos = live_state.desired_positions
    elif WHEEL_JOURNAL_PATH.exists():
        journal = json.loads(WHEEL_JOURNAL_PATH.read_text(encoding="utf-8"))
        last_pos = journal[-1].get("positions", {}) if journal else {}
    else:
        last_pos = {}
    if last_pos:
        # 离线模型 vs Deribit API 交叉校验（P1-14）：偏差超 pm_divergence_tolerance
        # 时取保守上界并明确标注，不再让 divergence 防线空转。show_account 无
        # 本地 cache，spot 用 perp mark 近似即可（仅作 divergence 相对比较）。
        mc = margin_config_from_dict(cfg)
        try:
            spot_hint = float(perp._limit_price("buy", 0.0) or 0.0)
        except Exception:
            spot_hint = 0.0
        mm_btc, mm_source = portfolio_mm_btc(
            [],
            last_pos,
            spot=spot_hint,
            mc=mc,
            rest=rebalancer.rest,
            currency=rebalancer.currency,
            spec=perp.spec,
        )
        logger.info(f"  portfolio MM ({mm_source}): {mm_btc:.6f} BTC")
    logger.info("期权持仓:")
    if positions.empty:
        logger.info("  (无)")
    else:
        for sym, qty in positions.items():
            logger.info(f"  {'空' if qty < 0 else '多'} {abs(qty):.1f} 张 {sym}")
    logger.info(f"永续 (inverse): {contracts:.0f} 张 {perp.symbol} (${perp.spec.contract_size_usd}/张)")


def show_chain(cfg: dict) -> None:
    rest = DeribitRest(host=cfg["deribit"]["host"], testnet=cfg["deribit"].get("testnet", False))
    snap = fetch_deribit_option_chain(rest, currency=cfg["deribit"].get("currency", "BTC"))
    logger.info(f"合约数: {len(snap.quotes)}")
    expiries = sorted({q.expiry_str for q in snap.quotes})
    if expiries:
        logger.info(f"到期日: {expiries[0]} ~ {expiries[-1]} ({len(expiries)} 个)")
    else:
        logger.info("到期日: 无有效期权")


def main() -> int:
    ensure_output_dirs()
    log_setup(log_file=LIVE_LOG_PATH)
    parser = argparse.ArgumentParser(description="Wheel + Perp + Calendar")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true")
    g.add_argument("--execute", action="store_true")
    g.add_argument("--account", action="store_true")
    g.add_argument("--chain", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--adopt-state", action="store_true")
    args = parser.parse_args()
    cfg = load_config()
    try:
        if args.status:
            show_status(cfg)
        elif args.account:
            show_account(cfg)
        elif args.chain:
            show_chain(cfg)
        elif args.adopt_state:
            with live_execution_lock():
                return adopt_live_state(cfg)
        elif args.execute:
            dcfg = cfg.get("deribit", {})
            if not dcfg.get("testnet", False):
                logger.warning("=" * 60)
                logger.warning("*** MAINNET — 真实资金 ***")
                logger.warning(f"    host={dcfg.get('host', 'https://www.deribit.com')}")
                logger.warning("    即将按目标组合下单，不可撤销")
                logger.warning("=" * 60)
            with live_execution_lock():
                return run_strategy(cfg, execute=True)
        else:
            return run_strategy(cfg, execute=False)
    except Exception as exc:
        logger.error(f"错误: {exc}")
        return 1
    return 0
