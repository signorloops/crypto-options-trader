"""MM 闸门 divergence 防线接线（审计 #9）。

portfolio_mm_btc 的本地模型 vs API 分歧容差（pm_divergence_tolerance）
此前唯一调用方是 --account 展示命令——下单那一刻定仓依据（本地 span
模型）与交易所 PM 的分歧永远不被发现。收口后执行路径闸门在有 strategy
上下文时走 portfolio_mm_btc：分歧超容差取保守上界（更大 MM），
可能把「本会放行」的目标变成拒绝。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import ClassVar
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


class MarginGateDivergenceTest(unittest.TestCase):
    CFG: ClassVar[dict] = {"margin": {"new_risk_limit_calm": 0.10}}

    def test_divergent_api_takes_conservative_upper_bound(self) -> None:
        """本地 0.01 / API 0.20（分歧 >> 容差 0.5）：取 0.20 → 超上限拒绝。"""
        rebalancer = _Rebalancer(api_mm=0.20)
        allowed = _projected_margin_allowed(
            self.CFG,
            execute=True,
            rebalancer=rebalancer,
            perp=_Perp(),
            summary=_SUMMARY,
            target={"BTC-20260731-90000-P": -1.0},
            current={},
            regime="normal",
            strategy=_strategy_payload(),
            spot=100_000.0,
        )
        self.assertFalse(allowed)   # 若只看 API 或只看本地都可能误放行

    def test_consistent_api_uses_api_value(self) -> None:
        """分歧在容差内（|api-local|/max ≤ 0.5）：取 API 值，不触发保守上界。

        直接在 portfolio_mm_btc 单元级断言——gate 的接线由
        test_divergent_api_takes_conservative_upper_bound 端到端覆盖。
        本地 span 对 1 张 90k put ≈ 9.0 BTC（delivery_risk_floor 深崩下限
        量级），API 取同量级 8.5 → 分歧 0.056 < 0.5 容差。
        """
        from deribit.portfolio_margin import portfolio_mm_btc

        payload = _strategy_payload()
        st, _wings = __import__(
            "execution.strategy_state", fromlist=["strategy_from_dict"],
        ).strategy_from_dict(payload)
        shorts = [type("Ref", (), {"quote": leg.quote, "contracts": leg.contracts})()
                  for leg in st.shorts]
        mm, source = portfolio_mm_btc(
            shorts, {"BTC-20260731-90000-P": -1.0},
            spot=100_000.0, rest=_Rebalancer(api_mm=8.5), currency="BTC",
        )
        self.assertEqual(source, "deribit_api")
        self.assertAlmostEqual(mm, 8.5, places=6)

    def test_no_strategy_falls_back_to_simulate_only(self) -> None:
        """无 strategy 上下文：保持旧行为（仅 simulate_portfolio_mm）。"""
        rebalancer = _Rebalancer(api_mm=0.05)
        with patch("run_trade.margin_gate.portfolio_mm_btc") as pmm:
            allowed = _projected_margin_allowed(
                self.CFG,
                execute=True,
                rebalancer=rebalancer,
                perp=_Perp(),
                summary=_SUMMARY,
                target={"BTC-20260731-90000-P": -1.0},
                current={},
                regime="normal",
                strategy=None,
                spot=100_000.0,
            )
            pmm.assert_not_called()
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
                    return {"maintenance_margin": 0.50}  # 超 10% 上限
                return {}

        rebalancer = make_rebalancer(FakeRestPM())
        perp = PerpExecutor.__new__(PerpExecutor)
        perp.spec = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")
        summary = {"equity": 1.0, "maintenance_margin": 0.60}
        cfg = {"margin": {"max_mm_pct_calm": 0.10}}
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
