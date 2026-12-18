"""审计 B-12 起离线回归（纯函数 / 内存桩，不联网）。

依据 /tmp/codex_options_audit_report.txt：
- B-12：commit / 跨日收敛 / 采纳从成交重建溢价池时，到期结算现金流必须保留，且到期、partial 重跑、
  次日收敛三段各只计一次。
"""

from __future__ import annotations

import unittest

import pandas as pd
from test_partial_convergence import _blob, _converge, _fill, _leg, _quote

from execution.strategy_state import (
    premium_from_dict,
    premium_to_dict,
    reconcile_strategy_to_actual,
    settlement_ledger_entries,
    strategy_from_dict,
    strategy_to_dict,
)
from strategy.premium_pool import PremiumPool
from strategy.wheel import WheelState
from strategy.wheel_lifecycle import _cash_settle_expired_legs

D1 = "2026-07-09"
SOLD = "BTC-260717-95000-P"       # 历史卖出的周 Put（成交净收入 0.012）
EXPIRED = "BTC-260709-105000-P"   # D1 08:00 到期、ITM 的旧短 Put（结算借记 0.03）
SETTLE_ID = f"settle:{D1}:{EXPIRED}:1.0"


def _pool_with_settlement(*, legacy: bool = False, duplicate: bool = False) -> PremiumPool:
    """审计样例：成交卖出 +0.012、到期结算 -0.03 → 池 -0.018。"""
    pool = PremiumPool()
    pool.credit(0.012, f"卖 周 P {SOLD}", D1)
    pool.force_debit(0.03, f"到期结算 {EXPIRED}", D1, event_id=None if legacy else SETTLE_ID)
    if duplicate:
        pool.force_debit(0.03, f"到期结算 {EXPIRED}", D1, event_id=None if legacy else SETTLE_ID)
    return pool


SELL_FILL = _fill(SOLD, "sell", 1.0, 0.012, "o-sold")


def _reconcile(pool: PremiumPool, fills: list[dict]) -> WheelState:
    st = WheelState(shorts=[_leg(SOLD, 1.0, entry=0.012)], premium=pool)
    out, _wings = reconcile_strategy_to_actual(
        st, {}, {SOLD: -1.0}, [], decision_date=D1, expected_cashflow=0.012, all_fills=fills,
    )
    return out


class B12SettlementCarryTest(unittest.TestCase):
    def test_settlement_tagged_with_event_id(self) -> None:
        st = WheelState(shorts=[_leg(EXPIRED, 1.0, entry=0.01)])
        _cash_settle_expired_legs(st, pd.Timestamp("2026-07-09 09:00", tz="UTC"), 75_000.0, D1, [], None)
        debit = [e for e in st.premium.ledger if e["type"] == "debit"]
        self.assertEqual(len(debit), 1)
        self.assertEqual(debit[0]["event_id"], SETTLE_ID)
        self.assertAlmostEqual(st.premium.balance_btc, -(105_000 - 75_000) / 75_000)
        # 序列化往返保留编号
        self.assertEqual(premium_from_dict(premium_to_dict(st.premium)).ledger[0]["event_id"], SETTLE_ID)

    def test_commit_keeps_settlement_debit(self) -> None:
        """审计样例：输入池 -0.018（含结算借记），成交净收入 0.012 → 重建后仍为 -0.018（旧实现 +0.012）。"""
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                out = _reconcile(_pool_with_settlement(legacy=legacy), [SELL_FILL])
                self.assertAlmostEqual(out.premium.balance_btc, -0.018)
                self.assertAlmostEqual(out.premium.total_spent_btc, 0.03)
                self.assertEqual(len(settlement_ledger_entries(out.premium)), 1)

    def test_duplicate_entries_and_repeated_commits_count_once(self) -> None:
        once = _reconcile(_pool_with_settlement(duplicate=True), [SELL_FILL])
        self.assertAlmostEqual(once.premium.balance_btc, -0.018)
        # partial 重跑 / 次日 commit：以已提交的池为底再重建（成交不变）→ 结算仍只计一次
        twice = _reconcile(once.premium, [SELL_FILL])
        self.assertAlmostEqual(twice.premium.balance_btc, -0.018)
        # 次日新增成交只叠加成交部分
        more = _reconcile(twice.premium, [SELL_FILL, _fill(SOLD, "buy", 0.5, 0.004, "o-bb")])
        self.assertAlmostEqual(more.premium.balance_btc, -0.018 - 0.002)

    def test_cashflow_cross_check_uses_fill_part_only(self) -> None:
        with self.assertNoLogs("execution.strategy_state", level="WARNING"):
            _reconcile(_pool_with_settlement(), [SELL_FILL])
        with self.assertLogs("execution.strategy_state", level="WARNING"):
            st = WheelState(shorts=[_leg(SOLD, 1.0, entry=0.012)], premium=_pool_with_settlement())
            reconcile_strategy_to_actual(
                st, {}, {SOLD: -1.0}, [], decision_date=D1, expected_cashflow=0.5, all_fills=[SELL_FILL],
            )


class B12ConvergenceTest(unittest.TestCase):
    """partial 日 D1：S0 的旧 Put 08:00 ITM 到期（S1 已结算），新 Put 部分成交 0.6。"""

    def _s1(self, *, perp: float = 0.0) -> dict:
        blob = _blob([_leg(SOLD, 1.0, entry=0.02)], perp=perp)
        blob["premium"] = premium_to_dict(_pool_with_settlement())
        return blob

    def test_pending_base_carries_partial_day_settlement_once(self) -> None:
        s0 = _blob([_leg(EXPIRED, 1.0, entry=0.01)])
        st, _wings, audit = _converge(
            s0, self._s1(), recorded={SOLD: -0.6}, actual={SOLD: -0.6},
            fills=[_fill(SOLD, "sell", 0.6, 0.02, "o-new")],
        )
        self.assertEqual(audit["base"], "pending")
        self.assertAlmostEqual(st.premium.balance_btc, 0.6 * 0.02 - 0.03)
        self.assertEqual([e["event_id"] for e in settlement_ledger_entries(st.premium)], [SETTLE_ID])

    def test_committed_redo_base_leaves_settlement_to_next_propose(self) -> None:
        """S1 已做币/USD 转换（perp -8500）但交易所 perp 仍为 S0：以 S0 为底、旧腿留给本次 propose 重做结算。"""
        s0 = _blob([_leg(EXPIRED, 1.0, entry=0.01)])
        st, _wings, audit = _converge(
            s0, self._s1(perp=-8500.0), recorded={SOLD: -0.6}, actual={SOLD: -0.6},
            fills=[_fill(SOLD, "sell", 0.6, 0.02, "o-new")],
            quote_for=lambda sym: _quote(sym),
        )
        self.assertEqual(audit["base"], "committed")
        self.assertIn(EXPIRED, audit["redo_settlement"])
        self.assertEqual(settlement_ledger_entries(st.premium), [], "redo 时结算交给下一次 propose，不得预先计入")
        self.assertAlmostEqual(st.premium.balance_btc, 0.6 * 0.02)

    def test_adopt_pool_check_keeps_settlement(self) -> None:
        """采纳 R7 的池核对与 commit 同口径：已含结算的池不被判漂移、也不被成交重建冲掉。"""
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from test_audit_b01_b04_review import SPEC, _review_cfg, _SimMmRest

        from deribit.executor import OptionsRebalancer
        from deribit.perp import PerpExecutor
        from execution.live_state import LiveExecutionState
        from run_trade.session import adopt_live_state

        committed = strategy_to_dict(_reconcile(_pool_with_settlement(), [SELL_FILL]), {})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "execution_state.json"
            with patch("execution.live_state.LIVE_STATE_PATH", path):
                LiveExecutionState(
                    decision_date=D1, status="confirmed", desired_positions={SOLD: -1.0},
                    actual_positions={SOLD: -1.0}, fills=[SELL_FILL], gross_option_cashflow_btc=0.012,
                    phase="short_put", strategy=committed,
                ).save()
                rest = _SimMmRest(positions=[{"instrument_name": SOLD, "size": -1.0}])
                reb = OptionsRebalancer(_review_cfg(), rest=rest)
                perp = PerpExecutor(rest, "BTC-PERPETUAL", _review_cfg())
                perp.spec = SPEC
                with (
                    patch("run_trade.session._prepare_live_context", return_value=(reb, perp, None, {SOLD: -1.0})),
                    patch("run_trade.session.pd.Timestamp.utcnow", return_value=pd.Timestamp("2026-07-10 09:00", tz="UTC")),
                ):
                    self.assertEqual(adopt_live_state(_review_cfg()), 0)
                adopted = LiveExecutionState.load()
        st, _ = strategy_from_dict(adopted.strategy)
        self.assertAlmostEqual(st.premium.balance_btc, -0.018)
        self.assertEqual(len(settlement_ledger_entries(st.premium)), 1)


if __name__ == "__main__":
    unittest.main()
