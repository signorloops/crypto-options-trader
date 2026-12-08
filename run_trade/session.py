"""live state 持久化与实盘上下文采集。

从原 run_trade.py 原样迁出（含审计注释）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pandas as pd

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from execution.fills import option_fill_cashflow
from execution.live_state import LiveExecutionState, positions_match
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.perp import get_perp_symbol
from strategy.tail_engine.state import _merge_wings
from strategy.wheel import wheel_positions

logger = logging.getLogger(__name__)


def _actual_positions(rebalancer: OptionsRebalancer, perp: PerpExecutor) -> dict[str, float]:
    positions = rebalancer.get_positions().to_dict()
    perp_contracts = perp.get_position()
    if abs(perp_contracts) >= 1.0:
        positions[PERP_COL] = perp_contracts
    return positions


def strategy_book_matches(
    strategy: dict | None,
    actual: dict[str, float],
    *,
    valuation_date: str,
    option_tolerance: float,
) -> tuple[bool, list[str]]:
    """committed strategy 账本是否就是交易所此刻的仓位（已到期期权除外）。

    specs/tla/RunProtocol.tla 的 SoundBasis：从 strategy 出发的决策必须推理真实
    仓位。partial（commit_strategy=False）与 --adopt-state 都沿用旧 strategy，
    但交易所仓位已经变了——次日照旧 strategy 决策会重做已发生的结算、平掉
    策略不认识的仓位、重开已不存在的仓位（F4）。已到期期权由下一次 propose
    结算，positions_match 本就忽略它们，因此不算不一致。
    """
    st, wings = strategy_from_dict(strategy)
    book = wheel_positions(st)
    _merge_wings(book, wings)
    return positions_match(
        book,
        actual,
        valuation_date=valuation_date,
        option_tolerance=option_tolerance,
    )


def _new_unique_fills(existing: list[dict], incoming: list[dict]) -> list[dict]:
    def _key(fill: dict):
        # order_id 优先；空 order_id（get_order_state 未返回 id）时用复合键，
        # 否则无 id 的成交每次持久化都被重复 append、重复计入现金流。
        oid = str(fill.get("order_id") or "")
        if oid:
            return ("id", oid)
        return (
            "comp",
            str(fill.get("instrument", "")),
            str(fill.get("action", "")),
            round(float(fill.get("filled_amount", 0.0) or 0.0), 8),
            round(float(fill.get("average_price", 0.0) or 0.0), 8),
        )

    known = {_key(fill) for fill in existing}
    unique: list[dict] = []
    for fill in incoming:
        key = _key(fill)
        if key in known:
            continue
        unique.append(fill)
        known.add(key)
    return unique


def _option_cashflow(fills: list[dict]) -> float:
    """期权成交净现金流（唯一实现见 execution/fills.py）。"""
    return sum(
        cf
        for cf in (option_fill_cashflow(fill) for fill in fills)
        if cf is not None
    )


def _prepare_fill_state(
    fills: list[dict] | None,
) -> tuple[LiveExecutionState | None, list[dict], list[dict], float]:
    """状态推进的唯一计算入口：读旧状态 → 去重 → 汇总现金流。

    返回 (previous, new_fills, all_fills, option_cashflow)。此前
    run_trade/executor 与本函数各持一份逐行拷贝（二次 load + 重算去重），
    任一侧改动容差/键策略即静默漂移——收口后 executor 只消费返回值。
    """
    previous = LiveExecutionState.load()
    existing_fills = list(previous.fills) if previous else []
    new_fills = _new_unique_fills(existing_fills, fills or [])
    # 不截断 fills（审计 D1/cluster 1，C4 回归根因）：reconcile 从 all_fills 重建
    # premium，gross_option_cashflow_btc 却无界累加；若 previous.fills 被 [-1000:]
    # 截断而 gross 不截，二者永久偏离 → committed premium 系统性低估、尾部预算被压低。
    # premium.ledger 本就随成交无界增长，截断 fills 只造成口径不一致。正式长跑部署应
    # 改为独立的成交事件账本 + 定期压缩，而非此处截断。
    all_fills = existing_fills + new_fills
    previous_cashflow = previous.gross_option_cashflow_btc if previous else 0.0
    return previous, new_fills, all_fills, previous_cashflow + _option_cashflow(new_fills)


def _persist_live_state(
    *,
    decision_date: str,
    status: str,
    desired: dict[str, float],
    actual: dict[str, float],
    order_ids: list[str],
    fills: list[dict] | None = None,
    phase: str,
    regime: str,
    strategy: dict | None = None,
    commit_strategy: bool = False,
) -> None:
    previous, _new_fills, all_fills, option_cashflow = _prepare_fill_state(fills)

    if commit_strategy:
        committed_strategy = strategy
        committed_at = datetime.now(UTC).isoformat()
    else:
        # plan / partial / adopt：不推进策略账本
        committed_strategy = previous.strategy if previous else None
        committed_at = previous.strategy_committed_at if previous else ""

    LiveExecutionState(
        decision_date=decision_date,
        status=status,
        desired_positions={k: float(v) for k, v in desired.items() if abs(v) > 1e-9},
        actual_positions={k: float(v) for k, v in actual.items() if abs(v) > 1e-9},
        order_ids=[order_id for order_id in order_ids if order_id],
        fills=all_fills,
        gross_option_cashflow_btc=option_cashflow,
        phase=phase,
        regime=regime,
        strategy=committed_strategy,
        strategy_committed_at=committed_at,
    ).save()


def adopt_live_state(cfg: dict) -> int:
    rebalancer, perp, _, actual = _prepare_live_context(cfg, execute=True)
    perp_sym = perp.symbol
    option_orders = rebalancer.get_open_orders()
    perp_orders = rebalancer.rest.private_get(
        "private/get_open_orders_by_instrument",
        {"instrument_name": perp_sym},
    )
    if option_orders or perp_orders:
        logger.warning("拒绝采纳状态：账户仍有未完成订单，请先成交或取消")
        return 1
    if actual is None:
        raise RuntimeError("无法读取交易所实际持仓")
    date = str(pd.Timestamp.utcnow().date())
    # strategy 与采纳的仓位不一致时清空（F4）：下一次运行走冷启动，由
    # strategy_from_positions 从真实仓位重建。一致时保留——lots / basis /
    # entry_mark 无法从仓位恢复。premium 池在 commit 时从全量 fills 重建，不受影响。
    previous = LiveExecutionState.load()
    drop_strategy = False
    if previous is not None and previous.strategy:
        consistent, mismatches = strategy_book_matches(
            previous.strategy,
            actual,
            valuation_date=date,
            option_tolerance=float(cfg["execution"].get("rebalance_threshold", 0.1)),
        )
        if not consistent:
            drop_strategy = True
            logger.warning(
                "committed strategy 与交易所仓位不一致，已清空，下次运行由实际仓位重建: "
                + "; ".join(mismatches)
            )
    _persist_live_state(
        decision_date=date,
        status="confirmed",
        desired=actual,
        actual=actual,
        order_ids=[],
        phase="adopted",
        regime="normal",
        strategy=None,
        commit_strategy=drop_strategy,
    )
    logger.info(f"已采纳交易所实际持仓，共 {len(actual)} 个非零仓位")
    return 0


def _prepare_live_context(
    cfg: dict,
    *,
    execute: bool,
) -> tuple[OptionsRebalancer, PerpExecutor, dict | None, dict[str, float] | None]:
    rebalancer = OptionsRebalancer(cfg)
    perp_sym = get_perp_symbol(cfg)
    perp = PerpExecutor(rebalancer.rest, perp_sym, cfg)
    if execute:
        # 时钟偏差过大会让私有接口签名被拒，提前失败（由 run_strategy 捕获为前置检查失败）。
        rebalancer.rest.assert_clock_synced()
    try:
        api_spec = perp.fetch_spec_from_api()
        cfg["perp"] = dict(cfg.get("perp", {}))
        cfg["perp"]["contract_size_usd"] = api_spec.contract_size_usd
        cfg["perp"]["settle_ccy"] = api_spec.settle_ccy
        perp.spec = api_spec
    except RuntimeError as exc:
        if execute:
            raise RuntimeError(f"无法校验永续合约规格: {exc}") from exc
        logger.warning(f"无法校验永续合约规格，沿用本地配置: {exc}")

    try:
        summary = rebalancer.get_account_summary()
        actual = _actual_positions(rebalancer, perp)
        equity = float(summary.get("equity", 0.0))
        if equity <= 0:
            raise RuntimeError("Deribit 账户权益必须大于 0")
        cfg["account"]["equity_btc"] = equity
        return rebalancer, perp, summary, actual
    except RuntimeError as exc:
        if execute:
            raise RuntimeError(f"无法读取真实账户状态: {exc}") from exc
        logger.warning(f"无法读取真实账户状态，仅生成无持仓基准计划: {exc}")
        return rebalancer, perp, None, None
