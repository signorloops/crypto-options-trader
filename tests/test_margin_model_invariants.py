"""保证金模型：多头不计 MM、PM 语义与动态权益。

来源（审计 #17 重组，断言与 docstring 原样保留）：
- test_audit_r13…（C1 多头不计 MM）
- test_p1_alignment.py（PM 语义/动态权益）
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from conftest import SHARED_NOW as NOW

from deribit.portfolio_margin import portfolio_risk_btc
from models.margin import (
    MarginConfig,
    ShortLegRef,
    estimate_portfolio_mm,
    estimate_span_lite_mm,
    mm_headroom_btc,
    mm_utilization,
    scenario_shock_loss_btc,
)
from models.option_math import option_payoff_btc
from models.perp import InversePerpSpec
from models.symbols import OptionQuote
from strategy.lots import (
    SyntheticExposureLot,
)
from strategy.wheel import WheelConfig, WheelState, portfolio_margin_btc

SPEC = InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC")


def _open_lot(matched: float = 0.0, remaining: float = 1.0) -> SyntheticExposureLot:
    return SyntheticExposureLot(
        lot_id="lot-abc",
        source_put_symbol="BTC-260717-90000-P",
        source_settlement_event_id="settle-1",
        option_contracts=1.0,
        option_contract_size_btc=1.0,
        synthetic_btc=1.0,
        perp_instrument="BTC-PERPETUAL",
        perp_contracts_opened=10_000.0,
        perp_reference_price=100_000.0,
        basis_strike_usd=100_000.0,
        opened_at=datetime(2026, 7, 17, 8, 0, tzinfo=UTC),
        remaining_synthetic_btc=remaining,
        matched_short_call_btc=matched,
        status="open",
    )


class MarginLongOptionSignTest(unittest.TestCase):
    def test_long_option_mark_not_charged_maintenance_margin(self) -> None:
        """C1：多头 tail / call-wing 是已付清资产，Deribit 对净多头期权收 0 维持保证金。
        旧 estimate_span_lite_mm 把 mark 以正号累加进 MM（资产误计为负债）→
        headroom 缩水、short-put 定仓被系统性砍 5–30%（高 IV 捡尸体档位最严重）。"""
        long_tail = OptionQuote(
            "BTC-260918-70000-P", "BTC", "20260918", 70_000, "P",
            mark_price=0.03, delta=-0.12, index_price=100_000, timestamp=NOW,
        )
        mm_tail = estimate_span_lite_mm(
            [], spot=100_000, tail=long_tail, tail_contracts=1.0, mc=MarginConfig(),
        )
        self.assertAlmostEqual(mm_tail, 0.0, msg="多头 tail 不应计维持保证金")

        long_call_wing = OptionQuote(
            "BTC-260918-140000-C", "BTC", "20260918", 140_000, "C",
            mark_price=0.02, delta=0.12, index_price=100_000, timestamp=NOW,
        )
        mm_extra = estimate_span_lite_mm(
            [], spot=100_000, extra_longs=[(long_call_wing, 1.0)], mc=MarginConfig(),
        )
        self.assertAlmostEqual(mm_extra, 0.0, msg="多头 call-wing 不应计维持保证金")


class PMSemanticsTest(unittest.TestCase):
    """压力损失与交易所 MM 分别报告，不合成（硬伤审查 #1 取代 P1-14 的 divergence 取 max）。"""

    def test_stress_and_exchange_mm_reported_separately(self) -> None:
        class ApiRest:
            def private_get(self, method, params):
                return {"maintenance_margin": 0.12}

        short = _q("BTC-260731-90000-P", "20260731", 90_000, "P", mark=0.01, delta=-0.25)
        risk = portfolio_risk_btc(
            [ShortLegRef(short, 1.0)],
            {"BTC-260731-90000-P": -1.0},
            spot=100_000,
            mc=MarginConfig(),
            rest=ApiRest(),
            spec=InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC"),
        )
        self.assertEqual(risk.exchange_mm_btc, 0.12)
        expected_stress = estimate_portfolio_mm([ShortLegRef(short, 1.0)], spot=100_000, mc=MarginConfig())
        self.assertAlmostEqual(risk.stress_btc, expected_stress)
        self.assertGreater(risk.stress_btc, risk.exchange_mm_btc, "量纲不同：压力损失远大于维持保证金")


class DynamicEquityTest(unittest.TestCase):
    def test_mm_headroom_uses_dynamic_equity_when_set(self) -> None:
        # P1-13：回测亏损路径下 sizing 应按当日 NAV 而非静态初始权益
        mc = MarginConfig(equity_btc=1.0, dynamic_equity_btc=0.5, new_risk_limit_calm=0.10)
        self.assertAlmostEqual(mm_headroom_btc(mc, 0.0), 0.05)
        self.assertAlmostEqual(mm_utilization(0.05, mc), 0.10)

    def test_mm_headroom_falls_back_to_static_equity(self) -> None:
        mc = MarginConfig(equity_btc=1.0, new_risk_limit_calm=0.10)
        self.assertAlmostEqual(mm_headroom_btc(mc, 0.0), 0.10)

    def test_leg_target_scales_with_dynamic_equity(self) -> None:
        # 硬伤审查 #1：leg_notional_pct>0 时每腿目标名义随（当日）权益缩放
        mc = MarginConfig(equity_btc=10.0, leg_notional_pct=0.5)
        self.assertAlmostEqual(mc.leg_target_contracts(), 5.0)
        mc.dynamic_equity_btc = 4.0
        self.assertAlmostEqual(mc.leg_target_contracts(), 2.0)
        # 0 = 旧绝对张数语义
        self.assertAlmostEqual(MarginConfig(contracts_per_leg=2.0).leg_target_contracts(), 2.0)


if __name__ == "__main__":
    unittest.main()


# ---- a7 reduce 档（审计 #17 重组拆入）----


class A7ReduceLimitTest(unittest.TestCase):
    def test_force_reduce_uses_emergency_band_not_new_risk(self) -> None:
        mc = MarginConfig(
            new_risk_limit_calm=0.10,
            emergency_reduce_limit=0.40,
        )
        cfg = WheelConfig(margin=mc)
        st = WheelState()
        _, _, new_limit = portfolio_margin_btc(st, 100_000, cfg=cfg, regime="normal", limit_kind="new_risk")
        _, _, reduce_limit = portfolio_margin_btc(st, 100_000, cfg=cfg, regime="normal", limit_kind="reduce")
        self.assertAlmostEqual(new_limit, 0.10)
        self.assertAlmostEqual(reduce_limit, 0.40)


# ---- r16-F2 场景到期护栏（审计 #17 重组拆入）----


class ScenarioExpiryGuardTest(unittest.TestCase):
    def test_early_wing_not_credited_in_shock(self) -> None:
        """F2：保护翼先于短腿到期时不得扣减 shock loss。"""
        short = type("L", (), {})()
        short.quote = _q("BTC-260731-90000-P", "20260731", 90_000, "P")
        short.contracts = 1.0
        early = _q("BTC-260717-80000-P", "20260717", 80_000, "P")
        loss = scenario_shock_loss_btc(
            [short], spot=100_000, tail=early, tail_contracts=1.0, spot_shocks=(-0.5,),
        )
        true_loss = option_payoff_btc(50_000, 90_000, "P")
        self.assertAlmostEqual(loss, true_loss)


# ---- r16-DC1 哨兵移除（审计 #17 重组拆入）----


class CalmSentinelRemovedTest(unittest.TestCase):
    def test_explicit_new_risk_calm_not_overwritten(self) -> None:
        """DC1：显式 new_risk_limit_calm=0.10 不得被抬高的 calm ceiling 覆盖。"""
        mc = MarginConfig(max_mm_pct_calm=0.20, new_risk_limit_calm=0.10)
        self.assertAlmostEqual(mc.new_risk_limit_calm, 0.10)


# ---- 拆入类的模块级 helper（审计 #17）----


def _q(symbol, exp, strike, otype, *, mark=0.02, delta=0.25, spot=100_000.0, ts=None):
    return OptionQuote(
        symbol, "BTC", exp, strike, otype,
        mark_price=mark, delta=delta, index_price=spot,
        timestamp=ts or NOW,
    )
