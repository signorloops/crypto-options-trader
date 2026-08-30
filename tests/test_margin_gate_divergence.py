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
