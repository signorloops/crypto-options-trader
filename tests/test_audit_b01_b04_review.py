"""独立复审 R1..R11 离线回归测试（全离线/内存桩，不触碰主网或私有接口、不改风控参数）。

逐项固化 /tmp/codex_options_b_review_report.txt 的离线复现样例：
- R1 [A, B-01/B-02]: 仅有 execution_state.emergency.jsonl（无主文件与 .bak）时执行/巡检/状态展示/单次采纳闭环。
- R2 [A, B-01]: 基线 2d8049a 生成的紧急全平与回到旧 confirmed 状态升级迁移后自动置 manual_review_required=True，普通旧状态不误锁。
- R3 [A, B-01/B-03]: 新成交数值非法（如负均价）导致现金流估值失败时，仍保留原始成交证据并持久化待人工核对锁。
- R4 [A, B-04]: 决策快照与规划快照持仓漂移（迟到成交）时停止本轮，量化复验统一基于规划快照重建可达组合。
- R5 [A, B-03]: 可解析期权合约名与嵌套 quote（strike / expiry / underlying / option_type / expiration_timestamp）矛盾在 load 阶段拦截，短腿与保护翼共用。
- R6 [A, B-01/B-02]: 独立降风险日志严格校验事件与确认行（版本、类型、必填字段、标志一致性、成交与现金流一致性），恢复写后回读校验成功才确认。
- R7 [B, B-02]: --adopt-state 先合并去重独立日志成交再按腿收敛，仓位匹配时同步校验/重建策略权利金池，重复采纳幂等不重复记账。
- R8 [B, B-04]: _force_reduce_margin 缩减空永续联动买回失覆盖 Put 时按整数永续与期权网格步长协同量化，消除复验重复整轮拒绝；无可执行减仓方案时超线单独告警。
- R9 [B, B-03/B-02]: 显式 version=null 拒绝（仅缺键或 version=1 按 v1 迁移），迁移与备份轮转共用关键账本字段完整性要求。
- R10 [B, B-03]: 永续成交关联已知下单步骤补齐/核验方向，方向矛盾转待核对 partial，生产端保存前自检杜绝写出不可读 confirmed。
- R11 [C, B-04]: 明确区分 QTY_EPS 数值容差、0 阈值触发调仓/判失配与达到最小可执行量产单四个区间。
"""

from __future__ import annotations

import copy
import json
import logging
import tempfile
import unittest
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from conftest import FakeDeribitRest, make_rebalancer

from deribit.executor import OptionsRebalancer
from deribit.perp import PerpExecutor
from deribit.planner import achievable_positions
from execution.live_state import (
    LiveExecutionState,
    StateContentError,
    StateReadError,
    append_emergency_event,
    load_emergency_events,
    positions_match,
    unacknowledged_emergency_events,
)
from execution.strategy_state import strategy_from_dict, strategy_to_dict
from models.instruments import PERP_COL, QTY_EPS, reaches_threshold
from models.perp import get_perp_spec
from models.symbols import OptionChainSnapshot, OptionQuote
from run_trade.cli import show_status
from run_trade.executor import _execute_live_target, _resolve_strategy_target, run_strategy
from run_trade.margin_gate import (
    _post_plan_risk_allowed,
    post_plan_coverage_problems,
)
from run_trade.monitor import ALERT_EXIT_CODE, evaluate_monitor
from run_trade.session import adopt_live_state, persist_emergency_fills
from run_trade.state_errors import StateConsistencyError
from strategy.lots import open_usd_lot
from strategy.premium_pool import PremiumPool
from strategy.wheel import ShortLeg, WheelPhase, WheelState

D1 = "2027-01-10"
D2 = "2027-01-11"
NOW_D1 = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)
NOW_D2 = datetime(2027, 1, 11, 9, 0, tzinfo=UTC)
SHORT_PUT_1 = "BTC-270129-90000-P"
SHORT_PUT_2 = "BTC-270129-95000-P"
TAIL_PUT = "BTC-270326-60000-P"
OPEN_CALL = "BTC-270118-110000-C"
EXP_CALL = "BTC-270111-110000-C"
R8_PUT = "BTC-270114-40000-P"
SPEC = get_perp_spec("BTC-PERPETUAL")


def _quote(
    symbol: str,
    *,
    mark: float = 0.03,
    bid: float | None = None,
    ask: float | None = None,
    delta: float | None = None,
    spot: float = 100_000.0,
    ts: datetime = NOW_D1,
) -> OptionQuote:
    _, day, strike, kind = symbol.split("-")
    return OptionQuote(
        symbol,
        "BTC",
        "20" + day,
        float(strike),
        kind,
        bid_price=bid,
        ask_price=ask,
        mark_price=mark,
        mark_iv=0.6,
        delta=(-0.25 if kind == "P" else 0.25) if delta is None else delta,
        index_price=spot,
        timestamp=ts,
    )


def _leg(symbol: str, contracts: float, *, entry: float = 0.03, tenor: str = "weekly") -> ShortLeg:
    q = _quote(symbol, mark=entry)
    return ShortLeg(q, entry, tenor, q.option_type, contracts)


def _fill(
    symbol: str,
    action: str,
    qty: float,
    price: float | None,
    oid: str = "o-1",
    fee: float = 0.0,
) -> dict:
    return {
        "instrument": symbol,
        "action": action,
        "order_id": oid,
        "filled_amount": qty,
        "average_price": price,
        "fee": fee,
    }


def _strategy_blob(shorts: list[ShortLeg], *, perp: float = 0.0, pool: PremiumPool | None = None) -> dict:
    st = WheelState(shorts=shorts, perp_contracts=perp)
    if pool is not None:
        st.premium = pool
    return strategy_to_dict(st, {})


def _valid_payload(**overrides) -> dict:
    pool = PremiumPool()
    pool.credit(0.02, f"live fill sell {SHORT_PUT_1}", D1)
    payload = asdict(
        LiveExecutionState(
            decision_date=D1,
            status="confirmed",
            desired_positions={SHORT_PUT_1: -1.0},
            actual_positions={SHORT_PUT_1: -1.0},
            order_ids=["o1"],
            fills=[_fill(SHORT_PUT_1, "sell", 1.0, 0.02, "o1")],
            gross_option_cashflow_btc=0.02,
            phase="short_put",
            regime="normal",
            strategy=_strategy_blob([_leg(SHORT_PUT_1, 1.0, entry=0.02)], pool=pool),
            strategy_committed_at="2027-01-10T09:05:00+00:00",
        )
    )
    del payload["recovered_from_backup"]
    payload.update(overrides)
    return payload


def _review_cfg(*, equity_btc: float = 1.0) -> dict:
    return {
        "deribit": {
            "host": "https://test.invalid",
            "testnet": True,
            "currency": "BTC",
            "perp_symbol": "BTC-PERPETUAL",
        },
        "perp": {"contract_size_usd": 10, "settle_ccy": "BTC"},
        "account": {"equity_btc": equity_btc},
        "margin": {
            "new_risk_limit_calm": 0.35,
            "new_risk_limit_volatile": 0.20,
            "emergency_reduce_limit": 0.75,
            "exchange_mm_limit": 0.50,
            "min_contracts": 0.1,
        },
        "wheel": {"decision_hour_utc": 9, "daily_max_dte": 3, "allow_naked_puts": False},
        "tail": {"enabled": True, "force_hedge_on_short_put": True},
        "execution": {"one_decision_per_day": True, "rebalance_threshold": 0.1, "min_order_value": 0.0},
        "risk": {"strict": True},
        "data": {"source": "deribit"},
    }


def _r1_market(decision_date: str = D2) -> tuple[dict, pd.DataFrame]:
    ts = pd.Timestamp(decision_date).tz_localize("UTC") + pd.Timedelta(hours=9)
    call_q = _quote(
        OPEN_CALL,
        mark=0.030,
        bid=0.029,
        ask=0.031,
        delta=0.25,
        spot=100_000.0,
        ts=ts.to_pydatetime(),
    )
    snap = OptionChainSnapshot("sim", "BTC", ts.to_pydatetime(), [call_q])
    idx = pd.DatetimeIndex([pd.Timestamp(decision_date)])
    uc = pd.DataFrame({"BTC": [100_000.0]}, index=idx)
    factor_df = pd.DataFrame({"iv_rank": [0.5], "atm_iv": [0.6], "regime": ["normal"]}, index=idx)
    return {"snapshots": [snap], "underlying_close": uc}, factor_df


class _SimMmRest(FakeDeribitRest):
    def __init__(
        self,
        *,
        mm_btc: float = 0.05,
        perp_size_usd: float = 0.0,
        spot: float = 100_000.0,
        ticker_by_sym: dict[str, dict] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._mm_btc = mm_btc
        self._perp_size_usd = perp_size_usd
        self._spot = spot
        self._ticker_by_sym = ticker_by_sym or {}

    def public_get(self, method, params):
        if method == "public/ticker":
            sym = (params or {}).get("instrument_name")
            if sym in self._ticker_by_sym:
                return dict(self._ticker_by_sym[sym])
            return {"best_bid_price": 0.029, "best_ask_price": 0.031, "mark_price": 0.030, "index_price": self._spot}
        if method == "public/get_instrument":
            sym = (params or {}).get("instrument_name", "")
            if sym == "BTC-PERPETUAL":
                return {"contract_size": 10, "settlement_currency": "BTC", "tick_size": 0.5}
            return {"min_trade_amount": 0.1, "tick_size": 0.0005}
        if method == "public/get_index_price":
            return {"index_price": self._spot}
        return super().public_get(method, params)

    def private_get(self, method, params):
        if method == "private/simulate_portfolio":
            return {"maintenance_margin": self._mm_btc, "initial_margin": self._mm_btc * 1.2}
        if method == "private/get_open_orders_by_instrument":
            return []
        if method == "private/get_position":
            return {"size": self._perp_size_usd}
        return super().private_get(method, params)


class _IsolatedStateMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = Path(self._tmp.name) / "execution_state.json"
        self.bak_path = Path(str(self.state_path) + ".bak")
        self.journal_path = self.state_path.with_suffix(".emergency.jsonl")
        self.wheel_journal_path = Path(self._tmp.name) / "wheel_journal.json"
        real_load, real_save = LiveExecutionState.load, LiveExecutionState.save
        path = self.state_path
        for name, fn in (
            ("load", lambda *_a, **kw: real_load(path, **kw)),
            ("save", lambda state, *_a, **_k: real_save(state, path)),
        ):
            p = patch.object(LiveExecutionState, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p_wj = patch("run_trade.cli.WHEEL_JOURNAL_PATH", self.wheel_journal_path)
        p_wj.start()
        self.addCleanup(p_wj.stop)

    def _run_real_strategy_probe(
        self,
        *,
        actual: dict[str, float] | None = None,
        decision_date: str = D2,
        equity: float = 1.0,
        cache: dict | None = None,
        factor_df: pd.DataFrame | None = None,
        rest: FakeDeribitRest | None = None,
        cfg_overrides: dict | None = None,
    ) -> tuple[int, list[dict]]:
        """保留真实目标生成、规划与两道风险闸门，仅桩掉账户/行情采集与最终下单入口。"""
        actual_pos = {} if actual is None else dict(actual)
        cfg = _review_cfg(equity_btc=equity)
        cfg["execution"] = {**cfg["execution"], "dry_run": False}
        if cfg_overrides:
            for k, v in cfg_overrides.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = v
        mkt_cache, mkt_factor = _r1_market(decision_date)
        use_cache = cache if cache is not None else mkt_cache
        use_factor = factor_df if factor_df is not None else mkt_factor
        perp_contracts = float(actual_pos.get(PERP_COL, 0.0))
        use_rest = rest or _SimMmRest(
            positions=[
                {"instrument_name": sym, "size": qty}
                for sym, qty in actual_pos.items()
                if sym != PERP_COL
            ],
            perp_size_usd=perp_contracts * 10.0,
            equity=equity,
        )
        reb = OptionsRebalancer(cfg, rest=use_rest)
        perp = PerpExecutor(use_rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        exec_calls: list[dict] = []

        def _spy_exec(_cfg, **kwargs):
            exec_calls.append(kwargs)
            return 0

        with (
            patch(
                "run_trade.executor._prepare_live_context",
                return_value=(reb, perp, {"equity": equity, "maintenance_margin": 0.0}, dict(actual_pos)),
            ),
            patch("run_trade.executor.run_step1", return_value=use_cache),
            patch("run_trade.executor.run_step2", return_value=use_factor),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor._execute_live_target", side_effect=_spy_exec),
        ):
            rc = run_strategy(cfg, execute=True)
        return rc, exec_calls

    def _adopt(self, positions: dict[str, float], *, now: pd.Timestamp | None = None) -> int:
        ts = pd.Timestamp(NOW_D2) if now is None else now
        perp_contracts = float(positions.get(PERP_COL, 0.0))
        rest = _SimMmRest(
            positions=[
                {"instrument_name": sym, "size": qty}
                for sym, qty in positions.items()
                if sym != PERP_COL
            ],
            perp_size_usd=perp_contracts * 10.0,
        )
        reb = OptionsRebalancer(_review_cfg(), rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", _review_cfg())
        perp.spec = SPEC
        with (
            patch(
                "run_trade.session._prepare_live_context",
                return_value=(reb, perp, None, dict(positions)),
            ),
            patch("run_trade.session.pd.Timestamp.utcnow", return_value=ts),
        ):
            return adopt_live_state(_review_cfg())


class TestR1StandaloneEmergencyJournalLock(_IsolatedStateMixin, unittest.TestCase):
    """R1 [A]: 主文件与 .bak 均缺失、仅余 execution_state.emergency.jsonl 时，所有入口闭环拦截且单次采纳完整恢复。"""

    def test_standalone_emergency_journal_blocks_execute_alerts_monitor_and_recovers_in_one_adopt(self) -> None:
        self.state_path.write_text(json.dumps(_valid_payload(status="BROKEN")), encoding="utf-8")
        buyback = _fill(SHORT_PUT_1, "buy", 1.0, 0.03, "em-r1-1")
        persist_emergency_fills(
            [buyback],
            decision_date=D2,
            audit={"kind": "emergency_reduce", "outcome": "executed"},
        )
        # 移开坏主文件（且无 .bak），仅保留完整独立日志
        self.state_path.unlink()
        self.assertFalse(self.state_path.exists())
        self.assertFalse(self.bak_path.exists())
        self.assertTrue(self.journal_path.exists())
        self.assertEqual(len(unacknowledged_emergency_events(self.state_path)), 1)

        # 1) 巡检必须告警（退出码 2）
        st = LiveExecutionState.load(allow_backup=True)
        report = evaluate_monitor(
            _review_cfg(),
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            actual={},
            live_state=st,
            spot=100_000.0,
            open_orders=0,
            now=pd.Timestamp(NOW_D2),
        )
        self.assertEqual(report.exit_code, ALERT_EXIT_CODE)
        self.assertTrue(any("降风险" in msg or "检查点" in msg for msg in report.alerts), report.alerts)

        # 2) --status 必须显式提示独立降风险事件/缺失检查点，不能只提示无 Wheel 日志
        with self.assertLogs("run_trade.cli", level=logging.INFO) as log_ctx:
            show_status(_review_cfg())
        joined_logs = "\n".join(log_ctx.output)
        self.assertIn("adopt-state", joined_logs)

        # 3) 真实策略执行必须被拦截，D 卖开 0.9 不得进入 _execute_live_target
        rc, exec_calls = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0)
        self.assertEqual(rc, 1)
        self.assertEqual(exec_calls, [], "仅余独立日志时不得冷启动卖出新短腿")

        # 4) 单次 --adopt-state 即完整恢复成交、标记历史检查点缺口并确认独立日志
        self.assertEqual(self._adopt({}), 0)
        adopted = LiveExecutionState.load()
        self.assertIsNotNone(adopted)
        self.assertFalse(adopted.manual_review_required)
        self.assertEqual([f["order_id"] for f in adopted.fills], ["em-r1-1"])
        self.assertAlmostEqual(adopted.gross_option_cashflow_btc, -0.03)
        # 5) 即使独立日志中全部事件均已确认/仅含 aborted，只要主文件与 .bak 均缺失，也须拒绝直接冷启动直到明确 --adopt-state
        self.assertEqual(unacknowledged_emergency_events(self.state_path), [])
        self.assertTrue(adopted.audit_log[-1].get("checkpoint_gap"))
        self.state_path.unlink()
        self.assertFalse(self.state_path.exists())
        rc_gap, calls_gap = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0)
        self.assertEqual(rc_gap, 1)
        self.assertEqual(calls_gap, [], "存在独立日志但检查点缺失时必须先核对历史缺口，不得直接冷启动")


class TestR2LegacyBaselineEmergencyUpgradeLock(_IsolatedStateMixin, unittest.TestCase):
    """R2 [A]: 基线 2d8049a 写出的紧急全平与回到旧 confirmed 状态升级后自动置 manual_review_required=True。"""

    def test_legacy_full_close_and_return_to_confirmed_require_review_while_ordinary_states_stay_unlocked(self) -> None:
        # 1) 基线紧急全平 v2 文件（无 manual_review_required 键）
        legacy_full_close = {
            "version": 2,
            "decision_date": D1,
            "status": "partial",
            "desired_positions": {},
            "actual_positions": {},
            "order_ids": [],
            "fills": [_fill(SHORT_PUT_1, "buy", 2.0, 0.03, "em-legacy-1")],
            "gross_option_cashflow_btc": -0.06,
            "phase": "emergency_reduce",
            "regime": "normal",
            "updated_at": "2027-01-10T09:10:00+00:00",
            "strategy": None,
            "strategy_committed_at": "",
            "pending_strategy": None,
            "audit_log": [
                {
                    "kind": "emergency_reduce",
                    "decision_date": D1,
                    "outcome": "executed",
                    "positions_after": {},
                    "at": "2027-01-10T09:10:00+00:00",
                }
            ],
            "config_hash": "",
        }
        self.state_path.write_text(json.dumps(legacy_full_close), encoding="utf-8")
        loaded_fc = LiveExecutionState.load()
        self.assertTrue(loaded_fc.manual_review_required, "基线紧急全平状态升级后必须要求人工核对")

        # 次日空仓重跑真实策略不得卖出新短腿
        rc, exec_calls = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0)
        self.assertEqual(rc, 1)
        self.assertEqual(exec_calls, [])

        # 2) 基线买回后回到旧 confirmed（含先前 phase="adopted" 或 "short_put"）
        for old_phase in ("short_put", "adopted"):
            with self.subTest(old_phase=old_phase):
                legacy_confirmed = _valid_payload(
                    phase=old_phase,
                    fills=[
                        _fill(SHORT_PUT_1, "sell", 1.0, 0.02, "o1"),
                        _fill(SHORT_PUT_2, "buy", 1.0, 0.03, "em-legacy-2"),
                    ],
                    gross_option_cashflow_btc=-0.01,
                    audit_log=[
                        {
                            "kind": "emergency_reduce",
                            "decision_date": D1,
                            "outcome": "executed",
                            "positions_after": {SHORT_PUT_1: -1.0},
                            "at": "2027-01-10T10:00:00+00:00",
                        }
                    ],
                )
                del legacy_confirmed["manual_review_required"]
                self.state_path.write_text(json.dumps(legacy_confirmed), encoding="utf-8")
                loaded_cf = LiveExecutionState.load()
                self.assertTrue(loaded_cf.manual_review_required)
                with self.assertRaises(StateConsistencyError):
                    _resolve_strategy_target(_review_cfg(), execute=True, actual={SHORT_PUT_1: -1.0}, decision_date=D2)

        # 3) 普通旧状态（无紧急执行，或仅有 aborted，或后续已有 adopt_converge）不得被误锁
        ordinary = _valid_payload()
        del ordinary["manual_review_required"]
        self.state_path.write_text(json.dumps(ordinary), encoding="utf-8")
        self.assertFalse(LiveExecutionState.load().manual_review_required)

        reviewed = _valid_payload(
            audit_log=[
                {"kind": "emergency_reduce", "outcome": "executed", "at": "2027-01-10T09:10:00+00:00"},
                {"kind": "adopt_converge", "at": "2027-01-10T09:20:00+00:00"},
            ]
        )
        del reviewed["manual_review_required"]
        self.state_path.write_text(json.dumps(reviewed), encoding="utf-8")
        self.assertFalse(LiveExecutionState.load().manual_review_required)


class TestR3InvalidFillValuationSeparatesReviewLock(_IsolatedStateMixin, unittest.TestCase):
    """R3 [A]: 新成交数值非法（如均价 -0.01）导致估值失败时，仍须落盘原始成交证据与待核对锁。"""

    def test_negative_fill_price_in_emergency_buyback_still_locks_and_records_raw_evidence(self) -> None:
        class _NegativeFillBuybackRest(_SimMmRest):
            def __init__(self):
                super().__init__(
                    positions=[{"instrument_name": SHORT_PUT_1, "size": -2.0}],
                    equity=1.0,
                    ticker_by_sym={
                        SHORT_PUT_1: {
                            "best_bid_price": 0.029,
                            "best_ask_price": 0.031,
                            "mark_price": 0.030,
                            "index_price": 100_000.0,
                        },
                        OPEN_CALL: {
                            "best_bid_price": 0.029,
                            "best_ask_price": 0.031,
                            "mark_price": 0.030,
                            "index_price": 100_000.0,
                        },
                    },
                )
                self.bought = False

            def private_get(self, method, params):
                if method == "private/buy":
                    self.bought = True
                    self.positions = []
                    return {
                        "order": {
                            "order_id": "em-neg-px",
                            "order_state": "filled",
                            "filled_amount": 2.0,
                            "average_price": -0.01,
                            "direction": "buy",
                        }
                    }
                if method == "private/get_positions" and self.bought:
                    return []
                if method == "private/get_open_orders_by_currency":
                    return []
                if method == "private/get_user_trades_by_order":
                    return [{"fee": 0.0}]
                return super().private_get(method, params)

        rest = _NegativeFillBuybackRest()
        # 首轮：无本地状态、持有 -2 张 SHORT_PUT_1 → 紧急买回成交（均价 -0.01）
        rc1, calls1 = self._run_real_strategy_probe(
            actual={SHORT_PUT_1: -2.0}, decision_date=D2, equity=1.0, rest=rest,
        )
        self.assertEqual(rc1, 1)
        self.assertEqual(calls1, [])
        self.assertTrue(rest.bought, "紧急买回应当已执行")
        self.assertTrue(
            self.state_path.exists() or self.journal_path.exists(),
            "估值失败不得造成主文件与独立日志同时缺失",
        )

        # 同日重跑（此时交易所已空仓）：必须被核对锁拦截，D 卖开 0.9 不得进入执行入口
        rc2, calls2 = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0, rest=rest)
        self.assertEqual(rc2, 1)
        self.assertEqual(calls2, [], "估值失败的紧急成交后同日重跑不得开新仓")

        # 坏主文件分支下成交估值失败：同样保留原主文件/.bak 不变，并追加待核对事件与原始证据到独立日志
        self.bak_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        self.state_path.write_text(json.dumps(_valid_payload(status="BROKEN"), indent=2), encoding="utf-8")
        main_before = self.state_path.read_text(encoding="utf-8")
        bak_before = self.bak_path.read_text(encoding="utf-8")
        persist_emergency_fills(
            [_fill(SHORT_PUT_1, "buy", 1.0, -0.01, "em-neg-corrupt")],
            decision_date=D2,
            audit={"kind": "emergency_reduce", "outcome": "executed"},
        )
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
        self.assertEqual(self.bak_path.read_text(encoding="utf-8"), bak_before)
        events = unacknowledged_emergency_events(self.state_path)
        self.assertTrue(any(ev.get("valuation_error") for ev in events), events)


class TestR4SnapshotDriftBetweenDecisionAndPlanning(_IsolatedStateMixin, unittest.TestCase):
    """R4 [A]: 决策快照与规划快照不一致（迟到成交）时停止本轮，复验统一按规划快照重建组合。"""

    def test_late_fill_between_context_and_planning_is_caught_by_drift_and_post_plan_gate(self) -> None:
        class _DriftSensitiveRest(_SimMmRest):
            def private_get(self, method, params):
                if method == "private/simulate_portfolio":
                    sim = (params or {}).get("simulated_positions") or {}
                    short_qty = float(sim.get(SHORT_PUT_1, 0.0))
                    tail_qty = float(sim.get(TAIL_PUT, 0.0))
                    mm = 0.60 if (short_qty <= -0.15 and tail_qty < 0.15) else 0.10
                    return {"maintenance_margin": mm, "initial_margin": mm * 1.2}
                return super().private_get(method, params)

        # 规划时刻已出现迟到成交 SHORT_PUT_1 = -0.1（而首轮决策 actual={}）
        rest = _DriftSensitiveRest(
            positions=[{"instrument_name": SHORT_PUT_1, "size": -0.1}],
            equity=1.0,
        )
        cfg = _review_cfg(equity_btc=1.0)
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC

        target = {TAIL_PUT: 0.19, SHORT_PUT_1: -0.2}
        option_plan = reb.plan_rebalance(target)
        # 真实规划器基于 -0.1 计算出 B 买 0.1、D 卖 0.1
        self.assertEqual(
            [(o.instrument, o.phase, round(o.amount, 6)) for o in option_plan.orders],
            [(TAIL_PUT, "B", 0.1), (SHORT_PUT_1, "D", 0.1)],
        )

        # 1) 直接调用 _post_plan_risk_allowed（传入旧 current={} 与新 option_plan）：必须拒绝
        self.assertFalse(
            _post_plan_risk_allowed(
                cfg,
                execute=True,
                rebalancer=reb,
                perp=perp,
                summary={"equity": 1.0},
                target=target,
                current={},
                option_plan=option_plan,
                perp_plan=None,
                regime="normal",
                strategy=None,
                spot=100_000.0,
                now=pd.Timestamp(NOW_D1),
            )
        )

        # 2) 按规划快照重建可达组合（+0.1 / -0.2），覆盖与模拟 MM（0.60 > 0.50）均能正确检出
        rebuilt = achievable_positions(option_plan.current_positions, option_plan)
        self.assertAlmostEqual(rebuilt[TAIL_PUT], 0.1)
        self.assertAlmostEqual(rebuilt[SHORT_PUT_1], -0.2)
        self.assertTrue(
            post_plan_coverage_problems(
                target=target,
                achievable=rebuilt,
                current=option_plan.current_positions,
                option_plan=option_plan,
                spec=SPEC,
                now=pd.Timestamp(NOW_D1),
            )
        )

        # 3) 端到端 run_strategy：首轮 actual={}、规划时持仓已变为 {SHORT_PUT_1: -0.1} → 必须停止本轮不进执行入口
        reb_live = OptionsRebalancer(cfg, rest=rest)
        snap = OptionChainSnapshot("sim", "BTC", NOW_D1, [_quote(SHORT_PUT_1), _quote(TAIL_PUT, mark=0.005)])
        cache = {
            "snapshots": [snap],
            "underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=pd.DatetimeIndex([pd.Timestamp(D1)])),
        }
        with (
            patch("run_trade.executor._prepare_live_context", return_value=(reb_live, perp, {"equity": 1.0}, {})),
            patch("run_trade.executor.run_step1", return_value=cache),
            patch("run_trade.executor.decision_time_check", return_value=None),
            patch("run_trade.executor._resolve_strategy_target", return_value=(dict(target), "short_put", "normal", None)),
            patch("run_trade.executor._projected_margin_allowed", return_value=True),
            patch("run_trade.executor._execute_live_target", side_effect=AssertionError("持仓快照漂移时不得进入执行入口")),
        ):
            rc = run_strategy(cfg, execute=True)
        self.assertEqual(rc, 1)


class TestR5SymbolAndQuoteSemanticMismatch(_IsolatedStateMixin, unittest.TestCase):
    """R5 [A]: 合约名与嵌套报价（strike / expiry / underlying / option_type）矛盾必须在 load 拦截，禁止触发错误行权转换。"""

    def test_symbol_quote_strike_mismatch_rejected_and_cannot_trigger_false_itm_perp_assignment(self) -> None:
        ts_d2 = pd.Timestamp(D2).tz_localize("UTC") + pd.Timedelta(hours=9)
        snap = OptionChainSnapshot("sim", "BTC", ts_d2.to_pydatetime(), [])
        idx = pd.DatetimeIndex([pd.Timestamp(D2)])
        cache = {
            "snapshots": [snap],
            "underlying_close": pd.DataFrame({"BTC": [100_000.0]}, index=idx),
            "delivery_prices": pd.Series({pd.Timestamp(D2): 100_000.0}),
        }
        factor_df = pd.DataFrame({"iv_rank": [0.1], "atm_iv": [0.5], "regime": ["normal"]}, index=idx)

        # 对照：诚实的 strike=110000（spot=100000 下为 OTM Call）→ 到期无转换、无订单
        honest_st = _strategy_blob([_leg(EXP_CALL, 0.2, entry=0.01, tenor="weekly")])
        honest_payload = _valid_payload(
            decision_date=D1,
            desired_positions={EXP_CALL: -0.2},
            actual_positions={EXP_CALL: -0.2},
            phase="short_call",
            strategy=honest_st,
        )
        self.state_path.write_text(json.dumps(honest_payload), encoding="utf-8")
        rc_ok, calls_ok = self._run_real_strategy_probe(
            actual={}, decision_date=D2, equity=1.0, cache=cache, factor_df=factor_df,
        )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(calls_ok[0]["target"], {})

        # 复现 R5：仅将策略内 quote.strike 篡改为 90000（与 BTC-270111-110000-C 矛盾）
        bad_strike_st = copy.deepcopy(honest_st)
        bad_strike_st["shorts"][0]["quote"]["strike"] = 90_000.0
        bad_payload = _valid_payload(
            decision_date=D1,
            desired_positions={EXP_CALL: -0.2},
            actual_positions={EXP_CALL: -0.2},
            phase="short_call",
            strategy=bad_strike_st,
        )
        self.state_path.write_text(json.dumps(bad_payload), encoding="utf-8")
        with self.assertRaises(StateContentError):
            LiveExecutionState.load()

        # 端到端：绝不能把 OTM Call 当 ITM 结算并向执行入口送出 -1800 张永续卖单
        rc_bad, calls_bad = self._run_real_strategy_probe(
            actual={}, decision_date=D2, equity=1.0, cache=cache, factor_df=factor_df,
        )
        self.assertEqual(rc_bad, 1)
        self.assertEqual(calls_bad, [], "合约名与 strike 错配不得驱动结算与永续卖开")

        # 保护翼与其余字段（expiry_str / underlying / option_type）同样共用校验
        wing_q = _quote(TAIL_PUT, mark=0.005)
        st_with_wing = strategy_to_dict(WheelState(shorts=[_leg(SHORT_PUT_1, 1.0)]), {"P": (wing_q, 1.0)})
        for mut_label, mutator in (
            ("short expiry", lambda s: s["shorts"][0]["quote"].__setitem__("expiry_str", "20270115")),
            ("short underlying", lambda s: s["shorts"][0]["quote"].__setitem__("underlying", "ETH")),
            ("wing strike", lambda s: s["wings"]["P"]["quote"].__setitem__("strike", 70_000.0)),
            ("wing expiry", lambda s: s["wings"]["P"]["quote"].__setitem__("expiry_str", "20270319")),
        ):
            with self.subTest(mut_label):
                mutated = copy.deepcopy(st_with_wing)
                mutator(mutated)
                self.state_path.write_text(json.dumps(_valid_payload(strategy=mutated)), encoding="utf-8")
                with self.assertRaises(StateContentError):
                    LiveExecutionState.load()


class TestR6EmergencyJournalDeepValidation(_IsolatedStateMixin, unittest.TestCase):
    """R6 [A]: 独立日志深度校验（缺/矛盾 manual_review_required、坏 fills、average_price=null、现金流不一致）。"""

    def _seed_flat_main(self) -> str:
        flat_payload = _valid_payload(
            decision_date=D1,
            desired_positions={},
            actual_positions={},
            phase="cash",
            strategy=strategy_to_dict(WheelState(), {}),
        )
        text = json.dumps(flat_payload, indent=2)
        self.state_path.write_text(text, encoding="utf-8")
        return text

    def test_missing_or_contradictory_flag_in_journal_still_blocks_execution(self) -> None:
        self._seed_flat_main()
        buyback = _fill(SHORT_PUT_1, "buy", 1.0, 0.03, "em-r6-1")
        for label, extra in (
            ("missing flag", {}),
            ("contradictory false flag with fills", {"manual_review_required": False}),
        ):
            with self.subTest(label):
                if self.journal_path.exists():
                    self.journal_path.unlink()
                event = {
                    "version": 1,
                    "kind": "emergency_reduce",
                    "at": "2027-01-10T10:00:00+00:00",
                    "decision_date": D1,
                    "fills": [buyback],
                    "option_cashflow_btc": -0.03,
                    "audit": {"kind": "emergency_reduce", "outcome": "executed"},
                    **extra,
                }
                append_emergency_event(event, state_path=self.state_path)
                rc, calls = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0)
                self.assertEqual(rc, 1)
                self.assertEqual(calls, [], f"{label} 不得绕过核对锁开新仓")

    def test_corrupt_fills_or_null_price_in_journal_refused_before_adopt_or_ack(self) -> None:
        bad_cases = (
            ("fills=[1]", [1], 0.0),
            ("fills='corrupt'", "corrupt", 0.0),
            (
                "average_price=null",
                [{"instrument": SHORT_PUT_1, "action": "buy", "order_id": "em-null", "filled_amount": 1.0, "average_price": None}],
                0.0,
            ),
            (
                "cashflow mismatch",
                [_fill(SHORT_PUT_1, "buy", 1.0, 0.03, "em-cf")],
                0.05,
            ),
        )
        for label, bad_fills, bad_cf in bad_cases:
            with self.subTest(label):
                main_before = self._seed_flat_main()
                if self.journal_path.exists():
                    self.journal_path.unlink()
                append_emergency_event(
                    {
                        "version": 1,
                        "kind": "emergency_reduce",
                        "at": "2027-01-10T10:00:00+00:00",
                        "decision_date": D1,
                        "fills": bad_fills,
                        "option_cashflow_btc": bad_cf,
                        "audit": {"kind": "emergency_reduce", "outcome": "executed"},
                        "manual_review_required": True,
                    },
                    state_path=self.state_path,
                )
                journal_before = self.journal_path.read_text(encoding="utf-8")
                with self.assertRaises((StateReadError, StateContentError)):
                    self._adopt({})
                # 主文件未被写坏，确认记录未追加，下一次 load 主文件仍完全可读
                self.assertEqual(self.state_path.read_text(encoding="utf-8"), main_before)
                self.assertEqual(self.journal_path.read_text(encoding="utf-8"), journal_before)
                self.assertIsNotNone(LiveExecutionState.load())

        # 确认行（ack）字段损坏或条数不符时同样拒绝解锁
        self._seed_flat_main()
        if self.journal_path.exists():
            self.journal_path.unlink()
        append_emergency_event(
            {
                "version": 1,
                "kind": "emergency_reduce",
                "at": "2027-01-10T10:00:00+00:00",
                "decision_date": D1,
                "fills": [_fill(SHORT_PUT_1, "buy", 1.0, 0.03, "em-ack-bad")],
                "option_cashflow_btc": -0.03,
                "audit": {"kind": "emergency_reduce", "outcome": "executed"},
                "manual_review_required": True,
            },
            state_path=self.state_path,
        )
        append_emergency_event(
            {
                "version": 1,
                "kind": "emergency_review_acknowledged",
                "at": "2027-01-10T10:05:00+00:00",
                "decision_date": D1,
                "acknowledged_count": 2,  # 伪造/错配的确认条数
                "note": "forged",
            },
            state_path=self.state_path,
        )
        with self.assertRaises(StateReadError):
            load_emergency_events(self.state_path)
        rc_forged, calls_forged = self._run_real_strategy_probe(actual={}, decision_date=D2, equity=1.0)
        self.assertEqual(rc_forged, 1)
        self.assertEqual(calls_forged, [])


class TestR7AdoptMergesEmergencyFillsIntoPremiumPool(_IsolatedStateMixin, unittest.TestCase):
    """R7 [B]: --adopt-state 先合并去重独立日志成交再收敛，且仓位匹配时同步核对/重建权利金池。"""

    def test_adopt_converge_includes_journal_buyback_debit_in_strategy_premium_pool(self) -> None:
        bak_payload = _valid_payload()
        self.bak_path.write_text(json.dumps(bak_payload, indent=2), encoding="utf-8")
        self.state_path.write_text(
            json.dumps(_valid_payload(status="BROKEN", fills="corrupt"), indent=2),
            encoding="utf-8",
        )
        persist_emergency_fills(
            [_fill(SHORT_PUT_1, "buy", 0.5, 0.04, "em-r7-1")],
            decision_date=D1,
            audit={"kind": "emergency_reduce", "outcome": "executed"},
        )
        # 恢复备份并以实际剩余仓位 -0.5 采纳
        self.state_path.write_text(self.bak_path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(self._adopt({SHORT_PUT_1: -0.5}, now=pd.Timestamp(NOW_D1)), 0)

        restored = LiveExecutionState.load()
        self.assertEqual(restored.audit_log[-1]["kind"], "adopt_converge")
        self.assertAlmostEqual(restored.gross_option_cashflow_btc, 0.0)
        st, _ = strategy_from_dict(restored.strategy)
        self.assertAlmostEqual(st.premium.balance_btc, 0.0, msg="策略权利金池必须扣除紧急买回支出 0.02 BTC")
        self.assertAlmostEqual(st.premium.total_earned_btc, 0.02)
        self.assertAlmostEqual(st.premium.total_spent_btc, 0.02)
        self.assertEqual(len(st.premium.ledger), 2)

        # 次日决策传入 _propose_single_day 的池余额也必须为 0.0
        seen_balances: list[float] = []

        def _spy_propose(_cfg, *, st, **_kw):
            seen_balances.append(st.premium.balance_btc)
            return {SHORT_PUT_1: -0.5}, "short_put", "normal", restored.strategy

        with patch("run_trade.executor._propose_single_day", side_effect=_spy_propose):
            _resolve_strategy_target(_review_cfg(), execute=True, actual={SHORT_PUT_1: -0.5}, decision_date=D2)
        self.assertEqual(seen_balances, [0.0])

        # 重复采纳不得重复记账
        self.assertEqual(self._adopt({SHORT_PUT_1: -0.5}, now=pd.Timestamp(NOW_D1)), 0)
        st_again, _ = strategy_from_dict(LiveExecutionState.load().strategy)
        self.assertAlmostEqual(st_again.premium.balance_btc, 0.0)
        self.assertEqual(len(st_again.premium.ledger), 2)

    def test_adopt_when_positions_match_also_syncs_strategy_premium_pool(self) -> None:
        # 主文件已记录卖出 +0.02，随后紧急买回另一短腿 -0.03 并恰好回到原记录仓位 {-1.0 SHORT_PUT_1}
        self.state_path.write_text(json.dumps(_valid_payload(), indent=2), encoding="utf-8")
        persist_emergency_fills(
            [_fill(SHORT_PUT_2, "buy", 1.0, 0.03, "em-r7-match")],
            decision_date=D1,
            audit={"kind": "emergency_reduce", "outcome": "executed"},
        )
        self.assertEqual(self._adopt({SHORT_PUT_1: -1.0}, now=pd.Timestamp(NOW_D1)), 0)
        restored = LiveExecutionState.load()
        self.assertAlmostEqual(restored.gross_option_cashflow_btc, -0.01)
        st, _ = strategy_from_dict(restored.strategy)
        self.assertAlmostEqual(st.premium.balance_btc, -0.01)
        self.assertAlmostEqual(st.premium.total_spent_btc, 0.03)


class TestR8ForceReducePerpAndPutGridQuantization(_IsolatedStateMixin, unittest.TestCase):
    """R8 [B]: 强制减空永续联动买回失覆盖 Put 时，整数永续与期权网格步长协同量化，消除整轮拒绝。"""

    def test_force_reduce_perp_and_put_grid_aligned_passes_both_gates_for_045_and_050_equity(self) -> None:
        ts = datetime(2027, 1, 11, 9, 0, tzinfo=UTC)
        put_q = OptionQuote(
            R8_PUT,
            "BTC",
            "20270114",
            40_000.0,
            "P",
            bid_price=0.0019,
            ask_price=0.0021,
            mark_price=0.0020,
            mark_iv=0.6,
            delta=-0.05,
            index_price=47_000.0,
            timestamp=ts,
        )
        snap = OptionChainSnapshot("sim", "BTC", ts, [put_q])
        idx = pd.DatetimeIndex([pd.Timestamp(D2)])
        cache = {"snapshots": [snap], "underlying_close": pd.DataFrame({"BTC": [47_000.0]}, index=idx)}
        factor_df = pd.DataFrame({"iv_rank": [0.2], "atm_iv": [0.6], "regime": ["normal"]}, index=idx)

        for equity, expected_put_target in ((0.45, -0.9), (0.50, -1.0)):
            with self.subTest(equity=equity):
                lot = open_usd_lot(
                    source_call_symbol="adopted",
                    settlement_event_id=f"adopt:{D1}",
                    option_contracts=1.0,
                    strike_usd=47_000.0,
                    perp_instrument="BTC-PERPETUAL",
                    perp_contracts=-4_700.0,
                )
                st = WheelState(
                    phase=WheelPhase.SHORT_PUT,
                    shorts=[ShortLeg(put_q, 0.002, "daily", "P", 1.1)],
                    perp_contracts=-4_700.0,
                    basis_strike=47_000.0,
                    lots=[lot],
                )
                init_pos = {R8_PUT: -1.1, PERP_COL: -4_700.0}
                LiveExecutionState(
                    decision_date=D1,
                    status="confirmed",
                    desired_positions=dict(init_pos),
                    actual_positions=dict(init_pos),
                    phase="short_put",
                    regime="normal",
                    strategy=strategy_to_dict(st, {}),
                    strategy_committed_at="2027-01-10T09:05:00+00:00",
                ).save()

                rest = _SimMmRest(
                    mm_btc=0.05,
                    positions=[{"instrument_name": R8_PUT, "size": -1.1}],
                    perp_size_usd=-47_000.0,
                    spot=47_000.0,
                    equity=equity,
                    ticker_by_sym={
                        R8_PUT: {
                            "best_bid_price": 0.0019,
                            "best_ask_price": 0.0021,
                            "mark_price": 0.0020,
                            "index_price": 47_000.0,
                        }
                    },
                )
                rc, exec_calls = self._run_real_strategy_probe(
                    actual=init_pos,
                    decision_date=D2,
                    equity=equity,
                    cache=cache,
                    factor_df=factor_df,
                    rest=rest,
                )
                self.assertEqual(rc, 0, f"equity={equity} 强制减仓应生成网格可执行组合并通过双闸门")
                self.assertEqual(len(exec_calls), 1)
                called = exec_calls[0]
                self.assertAlmostEqual(called["option_target"][R8_PUT], expected_put_target)
                self.assertIsNotNone(called["perp_plan"])
                self.assertGreater(called["perp_plan"]["target_contracts"], -4_700.0)

        # 无可执行安全减仓方案（仅余 < 0.1 最小步长的 0.05 零股短 Put 与其必需的 200 张永续覆盖，极低权益超紧急线）：
        # 不得破坏覆盖，且必须对「超紧急线且未减仓」单独告警
        odd_lot = open_usd_lot(
            source_call_symbol="adopted",
            settlement_event_id=f"adopt:{D1}",
            option_contracts=0.05,
            strike_usd=40_000.0,
            perp_instrument="BTC-PERPETUAL",
            perp_contracts=-200.0,
        )
        odd_st = WheelState(
            phase=WheelPhase.SHORT_PUT,
            shorts=[ShortLeg(put_q, 0.002, "daily", "P", 0.05)],
            perp_contracts=-200.0,
            basis_strike=40_000.0,
            lots=[odd_lot],
        )
        odd_pos = {R8_PUT: -0.05, PERP_COL: -200.0}
        LiveExecutionState(
            decision_date=D1,
            status="confirmed",
            desired_positions=dict(odd_pos),
            actual_positions=dict(odd_pos),
            phase="short_put",
            regime="normal",
            strategy=strategy_to_dict(odd_st, {}),
            strategy_committed_at="2027-01-10T09:05:00+00:00",
        ).save()
        odd_rest = _SimMmRest(
            mm_btc=0.005,
            positions=[{"instrument_name": R8_PUT, "size": -0.05}],
            perp_size_usd=-2_000.0,
            spot=47_000.0,
            equity=0.02,
            ticker_by_sym={
                R8_PUT: {
                    "best_bid_price": 0.0019,
                    "best_ask_price": 0.0021,
                    "mark_price": 0.0020,
                    "index_price": 47_000.0,
                }
            },
        )
        with self.assertLogs(level=logging.WARNING) as odd_logs:
            self._run_real_strategy_probe(
                actual=odd_pos,
                decision_date=D2,
                equity=0.02,
                cache=cache,
                factor_df=factor_df,
                rest=odd_rest,
            )
        self.assertTrue(
            any("紧急" in line and ("无可执行" in line or "未能执行安全减仓" in line) for line in odd_logs.output),
            odd_logs.output,
        )


class TestR9ExplicitNullVersionAndBackupIntegrity(_IsolatedStateMixin, unittest.TestCase):
    """R9 [B]: 显式 version=null 拒绝，且缺关键账本字段的损坏主文件不得通过校验覆盖 .bak。"""

    def test_explicit_null_version_rejected_and_missing_cashflow_preserves_valid_bak(self) -> None:
        # 1) confirmed 状态去掉 desired_positions 且显式 version=null → load 与 _is_valid_state_file 均须拒绝
        bad_null_ver = _valid_payload(version=None)
        del bad_null_ver["desired_positions"]
        self.state_path.write_text(json.dumps(bad_null_ver), encoding="utf-8")
        self.assertFalse(LiveExecutionState._is_valid_state_file(self.state_path))
        with self.assertRaises(StateContentError):
            LiveExecutionState.load()

        # 2) 完整有效 .bak + 主文件 version=null 且缺 gross_option_cashflow_btc（含卖出 +0.02 fill）
        valid_bak_text = json.dumps(_valid_payload(), indent=2)
        self.bak_path.write_text(valid_bak_text, encoding="utf-8")
        corrupt_main = _valid_payload(version=None)
        del corrupt_main["gross_option_cashflow_btc"]
        corrupt_main_text = json.dumps(corrupt_main, indent=2)
        self.state_path.write_text(corrupt_main_text, encoding="utf-8")

        persist_emergency_fills(
            [_fill(SHORT_PUT_1, "buy", 1.0, 0.02, "em-r9-1")],
            decision_date=D2,
            audit={"kind": "emergency_reduce", "outcome": "executed"},
        )
        # 主文件与有效 .bak 必须逐字节不变，事件走独立日志
        self.assertEqual(self.bak_path.read_text(encoding="utf-8"), valid_bak_text)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), corrupt_main_text)
        self.assertEqual(len(unacknowledged_emergency_events(self.state_path)), 1)

        # 3) 即使缺 version（按 v1 识别），缺少现金流键或 confirmed 必填键也同样拒绝
        missing_cf_no_ver = _valid_payload()
        del missing_cf_no_ver["version"]
        del missing_cf_no_ver["gross_option_cashflow_btc"]
        self.state_path.write_text(json.dumps(missing_cf_no_ver), encoding="utf-8")
        self.assertFalse(LiveExecutionState._is_valid_state_file(self.state_path))
        with self.assertRaises(StateContentError):
            LiveExecutionState.load()


class TestR10PerpFillDirectionRoundTripValidation(_IsolatedStateMixin, unittest.TestCase):
    """R10 [B]: 永续回包省略 direction 时关联已知步骤补齐并可读回；方向矛盾时转待核对 partial。"""

    def test_perp_fill_without_direction_associates_step_action_and_loads_cleanly(self) -> None:
        class _OmitDirectionPerpRest(_SimMmRest):
            def __init__(self):
                super().__init__(perp_size_usd=0.0)
                self.sold = False

            def private_get(self, method, params):
                if method == "private/sell":
                    self.sold = True
                    self._perp_size_usd = -10.0
                    # 回包省略 direction
                    return {
                        "order": {
                            "order_id": "perp-no-dir-1",
                            "order_state": "filled",
                            "filled_amount": 10.0,
                            "average_price": 100_000.0,
                        }
                    }
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return []
                return super().private_get(method, params)

        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _OmitDirectionPerpRest()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        perp_plan = perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0)
        opt_plan = reb.plan_rebalance({})

        rc = _execute_live_target(
            cfg,
            rebalancer=reb,
            perp=perp,
            option_target={},
            perp_plan=perp_plan,
            target={PERP_COL: -1.0},
            actual={},
            decision_date=D2,
            phase="hold_usd",
            regime="normal",
            proposed_strategy=strategy_to_dict(WheelState(perp_contracts=-1.0), {}),
            option_plan=opt_plan,
        )
        self.assertEqual(rc, 0)
        loaded = LiveExecutionState.load()
        self.assertEqual(loaded.status, "confirmed")
        self.assertEqual(loaded.fills[0]["action"], "sell")

    def test_perp_fill_with_contradictory_direction_refuses_confirmed_and_requires_manual_review(self) -> None:
        class _WrongDirectionPerpRest(_SimMmRest):
            def private_get(self, method, params):
                if method == "private/sell":
                    self._perp_size_usd = -10.0
                    return {
                        "order": {
                            "order_id": "perp-wrong-dir",
                            "order_state": "filled",
                            "filled_amount": 10.0,
                            "average_price": 100_000.0,
                            "direction": "buy",  # 与下单方向 sell 矛盾
                        }
                    }
                if method == "private/get_positions":
                    return []
                if method == "private/get_open_orders_by_currency":
                    return []
                return super().private_get(method, params)

        cfg = _review_cfg()
        cfg["execution"]["dry_run"] = False
        rest = _WrongDirectionPerpRest()
        reb = OptionsRebalancer(cfg, rest=rest)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        perp_plan = perp.plan_contracts(100_000.0, -1.0, current_contracts=0.0)
        opt_plan = reb.plan_rebalance({})

        rc = _execute_live_target(
            cfg,
            rebalancer=reb,
            perp=perp,
            option_target={},
            perp_plan=perp_plan,
            target={PERP_COL: -1.0},
            actual={},
            decision_date=D2,
            phase="hold_usd",
            regime="normal",
            proposed_strategy=strategy_to_dict(WheelState(perp_contracts=-1.0), {}),
            option_plan=opt_plan,
        )
        self.assertEqual(rc, 1)
        loaded = LiveExecutionState.load()
        self.assertEqual(loaded.status, "partial")
        self.assertTrue(loaded.manual_review_required)


class TestR11ZeroThresholdFourRegimes(unittest.TestCase):
    """R11 [C]: 阈值为 0 时明确区分完全相等、QTY_EPS 内浮点噪声、触发失配但未达最小步长、达最小可执行步长四个区间。"""

    def test_zero_threshold_distinguishes_eps_tolerance_trigger_and_min_executable_step(self) -> None:
        rest = FakeDeribitRest(
            positions=[{"instrument_name": SHORT_PUT_1, "size": -1.0}],
            instrument={"min_trade_amount": 0.1, "tick_size": 0.0005},
        )
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.0)

        # 1) 完全相等：匹配且不产单
        self.assertFalse(reaches_threshold(0.0, 0.0))
        self.assertTrue(positions_match({SHORT_PUT_1: -1.0}, {SHORT_PUT_1: -1.0}, valuation_date=D1, option_tolerance=0.0)[0])
        self.assertEqual(reb.plan_rebalance({SHORT_PUT_1: -1.0}).orders, [])

        # 2) 1e-10（<= QTY_EPS = 1e-9）：在绝对数值容差内，判匹配且不触发调仓
        self.assertLess(1e-10, QTY_EPS)
        self.assertFalse(reaches_threshold(1e-10, 0.0))
        self.assertTrue(positions_match({SHORT_PUT_1: -1.0}, {SHORT_PUT_1: -1.0 - 1e-10}, valuation_date=D1, option_tolerance=0.0)[0])
        self.assertEqual(reb.plan_rebalance({SHORT_PUT_1: -1.0 - 1e-10}).orders, [])

        # 3) -1.0 → -1.05（差 0.05 > QTY_EPS，但 < 最小可执行步长 0.1）：触发失配与调仓规划，但量化后为 0 跳过不产单
        self.assertTrue(reaches_threshold(-0.05, 0.0))
        self.assertFalse(positions_match({SHORT_PUT_1: -1.0}, {SHORT_PUT_1: -1.05}, valuation_date=D1, option_tolerance=0.0)[0])
        sub_step_plan = reb.plan_rebalance({SHORT_PUT_1: -1.05})
        self.assertEqual(sub_step_plan.orders, [])
        self.assertTrue(any("最小 0.1" in msg for msg in sub_step_plan.messages), sub_step_plan.messages)

        # 4) -1.0 → -1.1（差 0.1 >= 最小可执行步长 0.1）：判失配并正常产出 0.1 卖单
        self.assertFalse(positions_match({SHORT_PUT_1: -1.0}, {SHORT_PUT_1: -1.1}, valuation_date=D1, option_tolerance=0.0)[0])
        step_plan = reb.plan_rebalance({SHORT_PUT_1: -1.1})
        self.assertEqual([(o.instrument, o.action, round(o.amount, 6)) for o in step_plan.orders], [(SHORT_PUT_1, "sell", 0.1)])
        # 说明文档（docstring）明确标注 QTY_EPS 容差与最小下单量区分
        self.assertIn("QTY_EPS", reaches_threshold.__doc__ or "")
        self.assertIn("min_trade_amount", reaches_threshold.__doc__ or "")

    def test_pure_stress_breach_after_phase_a_quantization_with_constant_mm_rejected(self) -> None:
        """复审额外对照（第 93 行）：模拟 MM 固定 0.05 不变，Phase A 买回向下取整导致可达组合压力超预算时仅因压力拒绝。"""
        from run_trade.margin_gate import _projected_margin_allowed

        call_a = "BTC-270129-110000-C"
        call_d = "BTC-270129-120000-C"
        rest = _SimMmRest(
            mm_btc=0.05,
            positions=[{"instrument_name": call_a, "size": -0.3}],
            equity=0.57,
        )
        cfg = _review_cfg(equity_btc=0.57)
        reb = make_rebalancer(rest, dry_run=True, min_order_value=0.0, rebalance_threshold=0.1)
        perp = PerpExecutor(rest, "BTC-PERPETUAL", cfg)
        perp.spec = SPEC
        current = {call_a: -0.3}
        target = {call_a: -0.15, call_d: -0.2}

        self.assertTrue(
            _projected_margin_allowed(
                cfg,
                execute=True,
                rebalancer=reb,
                perp=perp,
                summary={"equity": 0.57},
                target=target,
                current=current,
                regime="normal",
                strategy=None,
                spot=100_000.0,
                now=pd.Timestamp(NOW_D1),
            )
        )
        opt_plan = reb.plan_rebalance(target)
        self.assertFalse(
            _post_plan_risk_allowed(
                cfg,
                execute=True,
                rebalancer=reb,
                perp=perp,
                summary={"equity": 0.57},
                target=target,
                current=current,
                option_plan=opt_plan,
                perp_plan=None,
                regime="normal",
                strategy=None,
                spot=100_000.0,
                now=pd.Timestamp(NOW_D1),
            )
        )


if __name__ == "__main__":
    unittest.main()
