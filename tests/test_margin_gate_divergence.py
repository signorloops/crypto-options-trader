"""实盘风险闸门：压力损失预算 + 交易所保证金可行性两道独立检查。

历史（审计 #9 → 硬伤审查 #1）：旧闸门把本地模型与交易所 simulate_portfolio
按「分歧超 pm_divergence_tolerance 取 max」合成一个数，再与 new_risk 比较。
本地数字是持有期崩盘压力损失、交易所数字是维持保证金——量纲不同，分歧恒超
容差，交易所数字实际从未参与决策。现两者分别对各自的上限校验。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from conftest import make_rebalancer

from models.instruments import PERP_COL
from models.perp import InversePerpSpec
from run_trade.margin_gate import _projected_margin_allowed


class _Rebalancer:
    currency = "BTC"

    def __init__(self, api_mm: float | None):
        self._api_mm = api_mm
        self.rest = self

    def private_get(self, method, params):
        if method == "private/simulate_portfolio":
            return {"maintenance_margin": self._api_mm}
        raise RuntimeError(method)


class _Perp:
    spec = None

    def __init__(self):
        from models.perp import PERP_INSTRUMENT, get_perp_spec

        self.spec = get_perp_spec(PERP_INSTRUMENT)


_SUMMARY = {"equity": 1.0}


def _strategy_payload(short_mark: float = 0.05, contracts: float = 1.0) -> dict:
    """最小 strategy dict：一条短 put + 无 wings（strategy_from_dict 可还原）。"""
    from conftest import put_quote

    q = put_quote(mark=short_mark)
    return {
        "phase": "short_put",
        "premium": {"balance_btc": 0.0, "total_earned_btc": 0.0, "total_spent_btc": 0.0},
        "shorts": [{
            "quote": {
                "raw_symbol": q.raw_symbol, "underlying": "BTC", "expiry_str": q.expiry_str,
                "strike": q.strike, "option_type": "P",
                "mark_price": q.mark_price, "mark_iv": q.mark_iv, "delta": q.delta,
                "index_price": q.index_price, "timestamp": "2026-08-27T09:00:00+00:00",
            },
            "entry_mark": short_mark,
            "tenor": "weekly",
            "option_type": "P",
            "contracts": contracts,
            "exit_policy_id": "default",
        }],
        "wings": {},
        "lots": [],
    }


class MarginGateTwoChecksTest(unittest.TestCase):
    def _allowed(self, cfg: dict, *, api_mm: float, contracts: float = 1.0) -> bool:
        return _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=_Rebalancer(api_mm=api_mm),
            perp=_Perp(),
            summary=_SUMMARY,
            target={"BTC-20260731-90000-P": -contracts},
            current={},
            regime="normal",
            strategy=_strategy_payload(contracts=contracts),
            spot=100_000.0,
        )

    def test_stress_over_budget_blocks_even_with_low_exchange_mm(self) -> None:
        """交易所 MM 很低（0.05）但本地压力损失超预算 → 拒绝。"""
        cfg = {"margin": {"new_risk_limit_calm": 0.10, "emergency_reduce_limit": 0.10}}
        self.assertFalse(self._allowed(cfg, api_mm=0.05))

    def test_exchange_mm_over_limit_blocks_even_with_small_stress(self) -> None:
        """压力预算宽松但交易所 MM 超 exchange_mm_limit → 拒绝（保证金可行性）。"""
        cfg = {"margin": {"new_risk_limit_calm": 5.0, "emergency_reduce_limit": 5.0, "exchange_mm_limit": 0.10}}
        self.assertFalse(self._allowed(cfg, api_mm=0.20))

    def test_both_within_limits_allowed(self) -> None:
        cfg = {"margin": {"new_risk_limit_calm": 5.0, "emergency_reduce_limit": 5.0, "exchange_mm_limit": 0.50}}
        self.assertTrue(self._allowed(cfg, api_mm=0.20))

    def test_stress_gate_uses_strategy_cap_not_new_risk_alone(self) -> None:
        """闸门的压力上限 = max(new_risk, emergency)，与 size_short_leg 的 cap 一致——
        策略自身已做 new_risk 门控，闸门不应拒绝策略合法产出的目标。"""
        from execution.strategy_state import strategy_from_dict
        from models.margin import MarginConfig, ShortLegRef, estimate_portfolio_mm

        st, _ = strategy_from_dict(_strategy_payload(contracts=0.2))
        stress = estimate_portfolio_mm(
            [ShortLegRef(leg.quote, leg.contracts) for leg in st.shorts], spot=100_000.0, mc=MarginConfig(),
        )
        new_risk = stress * 0.5   # 超 new_risk
        emergency = stress * 1.5  # 但在 emergency 内
        cfg = {"margin": {"new_risk_limit_calm": new_risk, "emergency_reduce_limit": emergency}}
        self.assertTrue(self._allowed(cfg, api_mm=0.05, contracts=0.2))

    def test_no_strategy_with_spot_estimates_stress_from_positions(self) -> None:
        """无 strategy 上下文（如 --adopt-state 当天）但 spot 可用：仍须按目标仓位估算压力损失。"""
        import pandas as pd

        rebalancer = _Rebalancer(api_mm=0.05)
        now = pd.Timestamp("2026-07-24 09:00", tz="UTC")
        # 交易所 MM 很低（0.05 <= 0.10），但 1 张裸卖 Put 压力损失远超 0.10 预算 → 拒绝
        blocked = _projected_margin_allowed(
            {"margin": {"new_risk_limit_calm": 0.10, "emergency_reduce_limit": 0.10, "exchange_mm_limit": 0.50}},
            execute=True,
            rebalancer=rebalancer,
            perp=_Perp(),
            summary=_SUMMARY,
            target={"BTC-20260731-90000-P": -1.0},
            current={},
            regime="normal",
            strategy=None,
            spot=100_000.0,
            now=now,
        )
        self.assertFalse(blocked)

        # 预算宽松时放行
        allowed = _projected_margin_allowed(
            {"margin": {"new_risk_limit_calm": 5.0, "emergency_reduce_limit": 5.0, "exchange_mm_limit": 0.50}},
            execute=True,
            rebalancer=rebalancer,
            perp=_Perp(),
            summary=_SUMMARY,
            target={"BTC-20260731-90000-P": -1.0},
            current={},
            regime="normal",
            strategy=None,
            spot=100_000.0,
            now=now,
        )
        self.assertTrue(allowed)

    def test_no_spot_checks_exchange_mm_only(self) -> None:
        """无 spot 时无法估算现货压力损失，只校验交易所 MM。"""
        rebalancer = _Rebalancer(api_mm=0.05)
        with patch("run_trade.margin_gate.portfolio_risk_btc") as risk:
            allowed = _projected_margin_allowed(
                {"margin": {"exchange_mm_limit": 0.10}},
                execute=True,
                rebalancer=rebalancer,
                perp=_Perp(),
                summary=_SUMMARY,
                target={"BTC-20260731-90000-P": -1.0},
                current={},
                regime="normal",
                strategy=None,
                spot=None,
            )
            risk.assert_not_called()
        self.assertTrue(allowed)

if __name__ == "__main__":
    unittest.main()


# ---- P1-12 净减险放行（审计 #17 重组拆入）----


class ReduceOnlyMarginGateTest(unittest.TestCase):
    def _gate_target(self, *, target: dict[str, float], current: dict[str, float]) -> bool:
        from deribit.perp import PerpExecutor
        from run_trade.margin_gate import _projected_margin_allowed

        class FakeRestPM:
            def private_get(self, method, params):
                if method == "private/simulate_portfolio":
                    return {"maintenance_margin": 0.50}  # 超 10% exchange_mm_limit
                return {}

        rebalancer = make_rebalancer(FakeRestPM())
        perp = PerpExecutor.__new__(PerpExecutor)
        perp.spec = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
        summary = {"equity": 1.0, "maintenance_margin": 0.60}
        cfg = {"margin": {"exchange_mm_limit": 0.10}}
        return _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=rebalancer,
            perp=perp,
            summary=summary,
            target=target,
            current=current,
            regime="normal",
        )

    def test_reduce_only_rebalance_allowed_when_over_limit(self) -> None:
        # P1-12：净减仓调仓即使目标 MM 超上限也应放行
        # 目标把 -1.0 张减到 -0.2 张（净减仓）
        allowed = self._gate_target(
            target={"BTC-260101-90000-P": -0.2}, current={"BTC-260101-90000-P": -1.0},
        )
        self.assertTrue(allowed, "净减仓调仓即使超 new_risk 上限也应放行")

    def test_risk_increasing_rebalance_blocked_when_over_limit(self) -> None:
        # 目标从 -0.2 加到 -1.0（加风险）
        allowed = self._gate_target(
            target={"BTC-260101-90000-P": -1.0}, current={"BTC-260101-90000-P": -0.2},
        )
        self.assertFalse(allowed, "加风险调仓超上限应被拒")

    def test_new_symbol_in_target_blocks_reduction_bypass(self) -> None:
        # 净减仓放行只遍历 current 的 symbol：目标里新开的合约（不在 current 中）
        # 完全不被检查——减一条短腿的同时新开 5 张更深短腿也能借「净减仓」越过 MM 上限。
        allowed = self._gate_target(
            target={"BTC-27NOV26-60000-P": -0.5, "BTC-27NOV26-50000-P": -5.0},
            current={"BTC-27NOV26-60000-P": -1.0},
        )
        self.assertFalse(allowed, "目标含新开合约时不得按净减仓放行")

    def test_long_option_reduction_is_not_risk_reduction(self) -> None:
        # 减少/平掉多头期权（保护性 long put/call 翼）被旧实现算作降风险，
        # 实际是拆对冲、MM 上升。
        allowed = self._gate_target(
            target={"BTC-27NOV26-60000-P": -1.0},
            current={"BTC-27NOV26-60000-P": -1.0, "BTC-25DEC26-40000-P": 1.0},
        )
        self.assertFalse(allowed, "减少/平掉多头期权不得按净减仓放行")

    def test_zero_crossing_reversal_is_not_reduction(self) -> None:
        # 跨零反手（-1.0 → +0.5）虽 |target|<|current|，但方向翻转不是净减仓
        allowed = self._gate_target(
            target={"BTC-260101-90000-P": 0.5}, current={"BTC-260101-90000-P": -1.0},
        )
        self.assertFalse(allowed, "跨零反手不得按净减仓放行")

    def test_perp_reduction_still_allowed_over_limit(self) -> None:
        # Perp 多空减仓仍是真实降风险（P1-12 原语义保留）；多头减仓同理放行
        for current, target in (
            ({PERP_COL: 100.0}, {PERP_COL: 50.0}),
            ({PERP_COL: -100.0}, {PERP_COL: -50.0}),
        ):
            self.assertTrue(
                self._gate_target(target=target, current=current),
                "减 Perp 仓位即使超 new_risk 上限也应放行",
            )

    def test_unchanged_long_wing_does_not_block_short_reduction(self) -> None:
        # 保护翼原样保留（|target|==|current|）、短腿净减：仍是净减仓
        allowed = self._gate_target(
            target={"BTC-27NOV26-60000-P": -0.5, "BTC-25DEC26-40000-P": 1.0},
            current={"BTC-27NOV26-60000-P": -1.0, "BTC-25DEC26-40000-P": 1.0},
        )
        self.assertTrue(allowed, "短腿净减且保护翼不变应按净减仓放行")
