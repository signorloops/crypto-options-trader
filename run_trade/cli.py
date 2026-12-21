"""CLI 展示与入口调度。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import pandas as pd

from config.environment import LiveEnvironment, live_environment
from config.loader import legacy_config_drift, load_config
from config.logging_setup import log_setup
from config.paths import LIVE_LOG_PATH, WHEEL_JOURNAL_PATH, ensure_output_dirs
from deribit.executor import OptionsRebalancer
from deribit.option_chain import fetch_deribit_option_chain
from deribit.perp import PerpExecutor
from deribit.portfolio_margin import finite_float, portfolio_risk_btc
from deribit.rest import DeribitRest
from execution.emergency_cancel import cancel_open_orders, effective_cancel_prefix
from execution.environment import (
    LiveEnvironmentUnbound,
    bind_live_environment,
    check_live_environment,
    emergency_cancel_journal_path,
    live_artifacts,
    live_command_locks,
)
from execution.live_state import (
    LiveExecutionState,
    emergency_journal_path,
    event_requires_manual_review,
    resolve_state_path,
    unacknowledged_emergency_events,
)
from execution.lock import mark_live_lock_history
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.margin import ShortLegRef, margin_config_from_dict, stress_legs_from_positions
from models.perp import btc_exposure_from_contracts, get_perp_spec, get_perp_symbol
from run_trade.executor import run_strategy
from run_trade.monitor import MonitorReport, run_monitor
from run_trade.session import adopt_live_state
from strategy.tail_engine.state import _primary_wing

logger = logging.getLogger(__name__)


def show_status(cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    spec = get_perp_spec(get_perp_symbol(cfg), cfg)
    # 实盘部署的主数据源是 execution_state.json（含真实成交/持仓/committed
    # 策略），离线研究 journal 只在无实盘状态时作回退（P2-28）。
    live_state = LiveExecutionState.load()
    source_path = resolve_state_path(live_state=live_state)
    if live_state is not None:
        logger.info(f"实盘状态: {live_state.status} ({live_state.updated_at})")
        logger.info(f"阶段: {live_state.phase}")
        logger.info(f"regime: {live_state.regime}")
        if live_state.manual_review_required:
            logger.warning("待人工核对: 是（降风险通道已触发紧急买回，核对后需运行 --adopt-state 解除）")
        pending_emergency = [
            ev for ev in unacknowledged_emergency_events(source_path)
            if event_requires_manual_review(ev)
        ]
        if pending_emergency:
            logger.warning(f"独立降风险事件待核对: {len(pending_emergency)} 条（核对后需运行 --adopt-state）")
        if live_state.status == "partial":
            logger.info(
                f"partial 决策日 {live_state.decision_date}："
                + ("已保存本轮策略状态，次日 --execute 自动收敛" if live_state.pending_strategy
                   else "无本轮策略状态，次日 --execute 按两份账本 / 快照收敛")
            )
        for record in live_state.audit_log[-3:]:
            logger.info(
                f"审计 {record.get('at', '?')} {record.get('kind', '?')}："
                + ", ".join(f"{key}={record[key]}" for key in ("base", "lots", "redo_settlement",
                                                               "buybacks", "outcome") if record.get(key))
            )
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

    # 复审 R1：无主文件与 .bak 但存在独立降风险日志时显式告警待核对状态与历史检查点缺口。
    if emergency_journal_path(source_path).exists():
        pending_emergency = [
            ev for ev in unacknowledged_emergency_events(source_path)
            if event_requires_manual_review(ev)
        ]
        logger.warning(
            "未找到实盘主状态文件与 .bak 检查点，但检测到独立降风险事件日志（待核对 %d 条）；"
            "请核对账户持仓与历史缺口后运行 --adopt-state",
            len(pending_emergency),
        )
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
    mm = summary.get("maintenance_margin")
    for k, v in summary.items():
        logger.info(f"  {k}: {v:.6f} BTC" if v is not None else f"  {k}: 不可用（缺失或非有限）")
    if mm is None:
        logger.warning("  交易所维持保证金不可用（缺失或非有限），mm_pct 未评估")
    elif equity > 0 and mm > 0:
        logger.info(f"  mm_pct: {mm / equity:.2%} (维持保证金 / 权益)")

    live_state = LiveExecutionState.load()
    account_source_path = resolve_state_path(live_state=live_state)
    if live_state is None and emergency_journal_path(account_source_path).exists():
        pending_em = [
            ev for ev in unacknowledged_emergency_events(account_source_path)
            if event_requires_manual_review(ev)
        ]
        logger.warning(
            "未找到实盘主状态检查点，但存在独立降风险事件日志（待核对 %d 条，需运行 --adopt-state）",
            len(pending_em),
        )
    if live_state is not None:
        last_pos = live_state.desired_positions
    elif WHEEL_JOURNAL_PATH.exists():
        journal = json.loads(WHEEL_JOURNAL_PATH.read_text(encoding="utf-8"))
        last_pos = journal[-1].get("positions", {}) if journal else {}
    else:
        last_pos = {}
    if last_pos:
        # 已提交目标组合的两类风险数字分别展示（量纲不同，不合成，见 PortfolioRisk）。
        # 无 strategy 上下文（如 --adopt-state 当天）时由目标仓位估算压力损失。
        mc = margin_config_from_dict(cfg)
        try:
            spot_hint = finite_float(perp._limit_price("buy", 0.0)) or 0.0
        except Exception:
            spot_hint = 0.0
        if spot_hint <= 0:
            logger.info("  目标组合压力损失 不可用（缺有效价格）")
        shorts, tail, tail_qty, extra = [], None, 0.0, []
        if live_state is not None and live_state.strategy:
            st, wings = strategy_from_dict(live_state.strategy)
            shorts = [ShortLegRef(leg.quote, leg.contracts) for leg in st.shorts]
            tail, tail_qty, extra = _primary_wing(wings)
        elif spot_hint > 0:
            shorts, _, tail, tail_qty, extra = stress_legs_from_positions(
                last_pos, spot=spot_hint, now=pd.Timestamp.now(tz="UTC"), mc=mc,
            )
        risk = portfolio_risk_btc(
            shorts, last_pos, spot=spot_hint,
            tail=tail, tail_contracts=tail_qty, extra_longs=extra,
            mc=mc, rest=rebalancer.rest, currency=rebalancer.currency, spec=perp.spec,
        )
        if equity > 0 and spot_hint > 0:
            logger.info(
                f"  目标组合压力损失: {risk.stress_btc:.6f} BTC "
                f"({risk.stress_btc / equity:.1%} / 预算 {mc.new_risk_limit_calm:.0%})"
            )
        if equity > 0 and risk.exchange_mm_btc is not None:
            logger.info(
                f"  目标组合交易所 MM: {risk.exchange_mm_btc:.6f} BTC "
                f"({risk.exchange_mm_btc / equity:.1%} / 上限 {mc.exchange_mm_limit:.0%})"
            )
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


MAINNET_CONFIRM_WORD = "MAINNET"


def confirm_mainnet(dcfg: dict, *, assume_yes: bool, stdin=None, cancel_target: tuple[LiveEnvironment, str] | None = None) -> bool:
    """主网真金下单前的显式确认（硬伤审查 #10）。

    此前 --execute 打完一段 WARNING 就直接下单：配置里把 testnet 误写成 false、
    或在错误的终端里回车，都会立即动用真实资金。现要求二选一：
    - 交互终端：键入 MAINNET 确认；
    - 无人值守（cron）：显式传 --yes-mainnet。
    非交互且未传 --yes-mainnet → 拒绝。应急撤单只接受交互确认。testnet 不需要确认。
    """
    if dcfg.get("testnet", False) is True:
        return True
    logger.warning("=" * 60)
    logger.warning("*** MAINNET — 真实资金 ***")
    cancel = cancel_target is not None
    if cancel_target is not None:
        env, prefix = cancel_target
        logger.warning("    network=%s host=%s currency=%s account=%s prefix=%r", env.network, env.host, env.currency, env.account, prefix)
    else:
        logger.warning(f"    host={dcfg.get('host', 'https://www.deribit.com')}")
    logger.warning("    即将按策略标签撤挂单，不发平仓单" if cancel else "    即将按目标组合下单，不可撤销")
    logger.warning("=" * 60)
    if assume_yes and not cancel:
        logger.warning("已通过 --yes-mainnet 确认主网执行")
        return True
    stdin = stdin if stdin is not None else sys.stdin
    if not stdin.isatty():
        if cancel:
            logger.error("主网撤单须在交互终端键入 MAINNET")
            return False
        logger.error("主网 --execute 在非交互环境运行：必须显式传 --yes-mainnet（cron 用法见 README）")
        return False
    action = "撤挂单" if cancel else "下单"
    print(f"输入 {MAINNET_CONFIRM_WORD} 确认在主网{action}（其他任意输入取消）: ", end="", flush=True)
    answer = stdin.readline().strip()
    if answer != MAINNET_CONFIRM_WORD:
        logger.error("未确认，已取消")
        return False
    return True


def _bind_environment(cfg: dict, *, assume_yes: bool) -> int:
    """--bind-environment（审计 B-14）：持锁把输出目录显式绑定到当前环境。主网须与 --execute 同样确认。"""
    env = live_environment(cfg)
    logger.warning(f"即将把输出目录绑定到 {env.describe()}；现有实盘文件: {[p.name for p in live_artifacts()] or '无'}")
    logger.warning("请确认这些文件（状态、fills、权利金池、执行日志、cache）确实属于该网络与账户")
    if not confirm_mainnet(cfg.get("deribit", {}), assume_yes=assume_yes):
        return 1
    cancel_journal = emergency_cancel_journal_path()
    has_trading_artifacts = any(path != cancel_journal for path in live_artifacts())
    with live_command_locks(cfg, record_history=has_trading_artifacts):
        env, previous = bind_live_environment(cfg)
    if previous:
        logger.warning(f"已改绑：原账户指纹 {previous.get('account')} → {env.account}")
    logger.info(f"输出目录已绑定 {env.describe()}")
    return 0


def main() -> int:
    ensure_output_dirs()
    log_setup(log_file=LIVE_LOG_PATH)
    parser = argparse.ArgumentParser(description="Wheel + Perp + Calendar")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true")
    g.add_argument("--execute", action="store_true")
    g.add_argument(
        "--cancel-open-orders", action="store_true",
        help="仅撤本策略标签前缀（前 24 字符加连字符）的期权和永续挂单，按快照逐笔撤销并复查，不平仓。请先停调度，主网须交互确认",
    )
    parser.add_argument("--dry-run", action="store_true", help="与 --cancel-open-orders 同用，仅列出匹配挂单")
    g.add_argument("--account", action="store_true")
    g.add_argument("--chain", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--adopt-state", action="store_true")
    g.add_argument(
        "--monitor", action="store_true",
        help="只读风控巡检：有告警时退出码 2（供 cron 每 15 分钟运行并按退出码报警）",
    )
    parser.add_argument(
        "--test-alert", action="store_true",
        help="仅与 --monitor 同用，向主 webhook 发送测试消息，不采集账户或写心跳。送达返回 0，未配置或失败返回 1",
    )
    g.add_argument(
        "--bind-environment", action="store_true",
        help="把输出目录显式绑定到当前网络 / 主机 / 币种 / 账户（升级前的旧目录迁移、同账户 API key 轮换）",
    )
    parser.add_argument(
        "--yes-mainnet", action="store_true",
        help="无人值守确认主网 --execute（cron 必需；交互终端可改为键入 MAINNET）",
    )
    args = parser.parse_args()
    if args.test_alert and not args.monitor:
        parser.error("--test-alert 仅适用于 --monitor")
    if args.dry_run and not args.cancel_open_orders:
        parser.error("--dry-run 仅适用于 --cancel-open-orders")
    if args.cancel_open_orders and args.yes_mainnet:
        parser.error("--cancel-open-orders 不接受 --yes-mainnet")
    cfg = load_config()
    if args.execute or args.adopt_state or args.bind_environment or args.cancel_open_orders:
        # 审计 B-15：旧环境 default.yaml 被忽略后合并结果改用包内默认值；有效差异未迁移时拒绝
        # 会下单 / 改写状态的入口。撤单预览与正式撤单共用同一配置门槛。
        drift = legacy_config_drift(cfg)
        if drift:
            logger.error(
                "环境目录存在旧版 default.yaml，其中 %d 项与生效配置不同且未迁移，拒绝执行: %s。"
                "请把有意覆盖的键迁到 overrides.yaml / account.yaml，迁移后删除或重命名旧文件",
                len(drift), "; ".join(drift),
            )
            return 1
    try:
        if args.test_alert:
            from run_trade.alerts import send_monitor_alert

            report = MonitorReport(alerts=["[TEST] 测试告警，未执行风险巡检"])
            if not send_monitor_alert(cfg, report, now=pd.Timestamp.now(tz="UTC"), title_prefix="[TEST] "):
                logger.error("[monitor] 测试告警未发送，请检查主 webhook 配置和发送日志")
                return 1
            return 0
        if args.monitor:
            return run_monitor(cfg)  # 环境核对在巡检采集内（失败走 B-16 巡检失败告警）
        if args.chain:
            show_chain(cfg)
            return 0
        if args.bind_environment:
            return _bind_environment(cfg, assume_yes=args.yes_mainnet)
        if args.cancel_open_orders:
            prefix = effective_cancel_prefix(cfg)
            env = check_live_environment(cfg)
            if args.dry_run:
                return cancel_open_orders(cfg, dry_run=True)
            if not confirm_mainnet(cfg.get("deribit", {}), assume_yes=False, cancel_target=(env, prefix)):
                return 1
            with live_command_locks(cfg, record_history=False):
                check_live_environment(cfg, bind=True)
                return cancel_open_orders(cfg, dry_run=False)
        if args.adopt_state or args.execute:
            if args.execute and not confirm_mainnet(cfg.get("deribit", {}), assume_yes=args.yes_mainnet):
                return 1
            # 审计 B-14 / R-02：目录锁 + 账户级锁；初始不覆盖预绑定标签，
            # 待环境核对与前置校验通过后再由执行/采纳路径（或成功返回）晋升为实盘历史
            with live_command_locks(cfg, record_history=False):
                check_live_environment(cfg, bind=True)
                rc = adopt_live_state(cfg) if args.adopt_state else run_strategy(cfg, execute=True)
                if rc == 0:
                    mark_live_lock_history()
                return rc
        # 只读命令（--status / --account / --plan）：绑定冲突拒绝；旧目录未绑定只告警
        try:
            check_live_environment(cfg)
        except LiveEnvironmentUnbound as exc:
            logger.warning(f"{exc}（只读命令继续）")
        if args.status:
            show_status(cfg)
        elif args.account:
            show_account(cfg)
        else:
            return run_strategy(cfg, execute=False)
    except Exception as exc:
        logger.error(f"错误: {exc}")
        return 1
    return 0
