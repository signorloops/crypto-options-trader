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
from run_trade.margin_gate import _compare_stress, _projected_margin_allowed, _reduction_verdict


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

    # 原 test_stress_gate_uses_strategy_cap_not_new_risk_alone 断言「空仓新开、压力介于
    # new_risk 与 emergency 之间也放行」，正是 opus 深审 P2-3 指出的缺陷；新口径见
    # NewRiskDirectionGateTest（新增风险按 new_risk，不增加压力才按紧急线）。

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

    def test_no_spot_rejects_even_with_low_exchange_mm(self) -> None:
        """无 spot 时无法估算压力损失，交易所 MM 达标也不能放行。"""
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
        self.assertFalse(allowed)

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
            spot=100_000.0,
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


# ---- opus 深审 P2-1 / P2-2 / P2-3：按风险度量判定降风险，新增风险按 new_risk ----

import pandas as pd  # noqa: E402

from deribit.rest import ApiError  # noqa: E402
from execution.strategy_state import quote_to_dict  # noqa: E402
from models.margin import (  # noqa: E402
    estimate_portfolio_mm,
    margin_config_from_dict,
    stress_legs_from_positions,
)
from models.perp import PERP_INSTRUMENT, get_perp_spec  # noqa: E402
from models.symbols import OptionQuote  # noqa: E402
from run_trade.margin_gate import _structurally_reduces  # noqa: E402

_NOW = pd.Timestamp("2026-12-15 09:00", tz="UTC")
_SPOT = 90_000.0
_PUT = "BTC-25DEC26-85000-P"
_SPEC = get_perp_spec(PERP_INSTRUMENT)
# 空 perp 张数 = 1 张 Put 的 USD 覆盖（BTC 本位 Wheel：空 perp 即持有的 USD）
_COVER = -85_000.0 / _SPEC.contract_size_usd
# 当前持仓：1 张短 Put + 等额 USD 覆盖 / 1 张裸短 Put
_COVERED = {_PUT: -1.0, PERP_COL: _COVER}
_NAKED = {_PUT: -1.0}
_LIMITS = {
    "new_risk_limit_calm": 0.35,
    "new_risk_limit_volatile": 0.20,
    "emergency_reduce_limit": 0.75,
    "exchange_mm_limit": 0.50,
}


def _put() -> OptionQuote:
    return OptionQuote(
        _PUT, "BTC", "20261225", 85_000.0, "P",
        mark_price=0.01, mark_iv=0.6, delta=-0.2, index_price=_SPOT, timestamp=_NOW.to_pydatetime(),
    )


def _payload(target: dict[str, float]) -> dict:
    """与目标一致的 proposed strategy：一条短 Put（张数取自目标）+ 目标 perp。"""
    contracts = -float(target.get(_PUT, 0.0))
    shorts = []
    if contracts > 0:
        shorts.append({
            "quote": quote_to_dict(_put()),
            "entry_mark": 0.01,
            "tenor": "weekly",
            "option_type": "P",
            "contracts": contracts,
            "exit_policy_id": "default",
        })
    return {
        "phase": "short_put" if shorts else "cash",
        "premium": {"balance_btc": 0.0, "total_earned_btc": 0.0, "total_spent_btc": 0.0},
        "shorts": shorts,
        "perp_contracts": float(target.get(PERP_COL, 0.0)),
        "wings": {},
        "lots": [],
    }


def _stress(cfg: dict, positions: dict[str, float]) -> float:
    """按仓位估算的压力损失（BTC），用来按目标压力比例反推权益。"""
    mc = margin_config_from_dict(cfg)
    shorts, perp_c, tail, tail_c, extra = stress_legs_from_positions(
        positions, spot=_SPOT, now=_NOW, mc=mc, quotes={_PUT: _put()},
    )
    return estimate_portfolio_mm(
        shorts, spot=_SPOT, perp_contracts=perp_c, tail=tail, tail_contracts=tail_c,
        extra_longs=extra, spec=_SPEC, mc=mc,
    )


class _MMRest:
    """simulate_portfolio 桩：MM 由 simulated_positions 决定；mm_fn 返回 None = 接口不可用。

    不可用时抛 ApiError（非瞬时错误，不触发重试退避）。
    """

    currency = "BTC"

    def __init__(self, mm_fn):
        self.mm_fn = mm_fn
        self.rest = self
        self.calls: list[dict[str, float]] = []

    def private_get(self, method, params):
        if method != "private/simulate_portfolio":
            raise RuntimeError(method)
        positions = dict(params["simulated_positions"])
        self.calls.append(positions)
        mm = self.mm_fn(positions)
        if mm is None:
            raise ApiError("simulate_portfolio unavailable")
        return {"maintenance_margin": mm}


def _gate(
    *,
    current: dict[str, float] | None,
    target: dict[str, float],
    equity: float,
    mm_fn=lambda positions: 0.01,
    cfg: dict | None = None,
    regime: str = "normal",
    with_strategy: bool = True,
    spot: float | None = _SPOT,
    execute: bool = True,
) -> bool:
    return _projected_margin_allowed(
        cfg if cfg is not None else {"margin": dict(_LIMITS)},
        execute=execute,
        rebalancer=_MMRest(mm_fn),
        perp=_Perp(),
        summary={"equity": equity},
        target=target,
        current=current,
        regime=regime,
        strategy=_payload(target) if with_strategy else None,
        spot=spot,
        now=_NOW,
    )


class RiskMeasureReductionGateTest(unittest.TestCase):
    """P2-1：超限目标只在「压力不升、交易所 MM 不升、无新合约」时按降风险放行。"""

    def test_reducing_short_perp_cover_keeping_short_put_is_blocked(self) -> None:
        """深审附录 A.1 [1]：{短 Put −1，空 perp 覆盖} → {短 Put −1，perp 0}。

        逐腿看只减不加，旧实现按净减仓放行；但有覆盖的 Put 变成裸 Put，压力
        44% → 80%，越过 75% 紧急线。有 / 无 strategy 两条路径都必须拦。
        """
        target = {_PUT: -1.0}
        cfg = {"margin": dict(_LIMITS)}
        cur_stress, tgt_stress = _stress(cfg, _COVERED), _stress(cfg, target)
        equity = tgt_stress / 0.80
        # 前提：结构上「只减不加」（旧判定为真），压力上升且越过紧急线
        self.assertTrue(_structurally_reduces(_COVERED, target))
        self.assertLess(cur_stress / equity, 0.75)
        self.assertGreater(tgt_stress / equity, 0.75)
        for with_strategy in (True, False):
            with self.subTest(with_strategy=with_strategy):
                self.assertFalse(
                    _gate(current=_COVERED, target=target, equity=equity, with_strategy=with_strategy),
                    "减空 perp、保留短 Put 抬高压力，不得按净减仓放行",
                )

    def test_reducing_short_perp_blocked_when_exchange_mm_rises(self) -> None:
        """去掉覆盖后交易所 MM 上升且超限，即使压力在预算内也要拦。"""

        def mm_fn(positions: dict[str, float]) -> float:
            return 0.10 if _SPEC.symbol in positions else 3.0  # 裸 Put 的 MM 更高

        cfg = {"margin": {**_LIMITS, "exchange_mm_limit": 0.20}}
        self.assertFalse(
            _gate(current=_COVERED, target={_PUT: -1.0}, equity=10.0, mm_fn=mm_fn, cfg=cfg),
        )

    def test_exchange_mm_rise_blocks_even_if_stress_falls(self) -> None:
        """两项度量都要不升：压力下降但交易所 MM 上升（例如模型漏掉的风险）→ 拦。"""

        def mm_fn(positions: dict[str, float]) -> float:
            return 0.60 if abs(positions.get(_PUT, 0.0)) < 1.0 - 1e-9 else 0.55

        cfg = {"margin": dict(_LIMITS)}
        target = {_PUT: -0.5}
        self.assertLess(_stress(cfg, target), _stress(cfg, {_PUT: -1.0}))
        self.assertFalse(_gate(current={_PUT: -1.0}, target=target, equity=1.0, mm_fn=mm_fn))

    def test_proportional_buyback_with_cover_reduction_allowed_over_limit(self) -> None:
        """买回一半短 Put、同比例减覆盖：压力与 MM 都下降，即使两项都仍超限也放行。"""

        def mm_fn(positions: dict[str, float]) -> float:
            return 0.60 * abs(positions.get(_PUT, 0.0))

        cfg = {"margin": {**_LIMITS, "exchange_mm_limit": 0.10}}
        target = {_PUT: -0.5, PERP_COL: _COVER / 2}
        tgt_stress = _stress(cfg, target)
        self.assertLess(tgt_stress, _stress(cfg, _COVERED))
        equity = tgt_stress / 0.90  # 目标压力仍在 90%，超紧急线
        self.assertTrue(_gate(current=_COVERED, target=target, equity=equity, mm_fn=mm_fn, cfg=cfg))

    def test_trimming_excess_cover_allowed_over_limit(self) -> None:
        """只有半张 Put 却持有整张覆盖：减掉多余的空 perp 压力下降，属于降风险。"""
        current = {_PUT: -0.5, PERP_COL: _COVER}
        target = {_PUT: -0.5, PERP_COL: _COVER / 2}
        cfg = {"margin": dict(_LIMITS)}
        tgt_stress = _stress(cfg, target)
        self.assertLess(tgt_stress, _stress(cfg, current))
        self.assertTrue(_gate(current=current, target=target, equity=tgt_stress / 0.90))

    def test_new_contract_still_blocks_reduction_bypass(self) -> None:
        """结构前提保留：目标含新合约，即使度量下降也不豁免。"""
        target = {_PUT: -0.5, "BTC-25DEC26-60000-P": -0.01}
        self.assertFalse(_structurally_reduces({_PUT: -1.0}, target))
        cfg = {"margin": dict(_LIMITS)}
        self.assertFalse(_gate(current={_PUT: -1.0}, target=target, equity=_stress(cfg, target) / 0.90))


class NewRiskDirectionGateTest(unittest.TestCase):
    """P2-3：压力上限与 size_short_leg 逐字对齐——新增风险取 new_risk，否则取紧急线。"""

    def _equity_for(self, positions: dict[str, float], pct: float) -> float:
        return _stress({"margin": dict(_LIMITS)}, positions) / pct

    def test_budget_uses_higher_stress_even_if_target_estimate_drifts(self) -> None:
        """隔离最终预算门，模拟目标估值回退到仅用账本，方向比较仍按实际仓位。"""
        from deribit.portfolio_margin import PortfolioRisk

        for book, positions, allowed in ((0.15, 0.45, False), (0.45, 0.15, False), (0.10, 0.35, True)):
            equity = self._equity_for(_NAKED, positions)
            risk = PortfolioRisk(stress_btc=book * equity, exchange_mm_btc=0.01)
            with self.subTest(book=book, positions=positions), patch("run_trade.margin_gate._target_risk", return_value=risk):
                self.assertEqual(_gate(current={}, target=_NAKED, equity=equity), allowed)

    def test_sub_threshold_quantity_drift_still_uses_higher_stress(self) -> None:
        """两边差 0.05 张，未触发独立的 0.1 张漂移拦截，但只有较重一边超预算。"""
        equity = self._equity_for({_PUT: -0.975}, 0.35)
        for book, target in ((0.95, 1.0), (1.0, 0.95), (0.95, 0.95)):
            with self.subTest(book=book, target=target):
                allowed = _projected_margin_allowed(
                    {"margin": dict(_LIMITS)}, execute=True, rebalancer=_MMRest(lambda pos: 0.01), perp=_Perp(),
                    summary={"equity": equity}, target={_PUT: -target}, current={}, regime="normal",
                    strategy=_payload({_PUT: -book}), spot=_SPOT, now=_NOW,
                )
                self.assertEqual(allowed, book == target)

    def test_negative_stress_on_either_side_is_not_comparable(self) -> None:
        for pair in ((-0.01, 0.0), (0.0, -0.01), (0.0, 0.0)):
            with self.subTest(pair=pair), patch("run_trade.margin_gate._positions_stress_btc", side_effect=pair):
                result = _compare_stress({}, current={}, target=_NAKED, strategy=None, spot=_SPOT, now=_NOW, spec=_Perp().spec)
                self.assertEqual(result is None, min(pair) < 0)

    def test_reduction_verdict_note_mentions_invalid_stress_estimate(self) -> None:
        """C4IND1-C2：压力损失无法比较时日志说明涵盖估算非法情形。"""
        ok, detail = _reduction_verdict(
            structural=True,
            stress_cmp=None,
            target_mm=0.05,
            current_mm=0.10,
        )
        self.assertTrue(ok)
        self.assertIn("或估算非法", detail)

    def test_invalid_position_stress_cannot_hide_behind_valid_book(self) -> None:
        for bad in (float("nan"), -0.01):
            with self.subTest(bad=bad), patch("run_trade.margin_gate._positions_stress_btc", return_value=bad):
                self.assertFalse(_gate(current={}, target=_NAKED, equity=10.0))

    def test_invalid_book_stress_cannot_hide_behind_valid_positions(self) -> None:
        from deribit.portfolio_margin import PortfolioRisk

        for bad in (float("nan"), -0.01):
            risk = PortfolioRisk(stress_btc=bad, exchange_mm_btc=0.01)
            with self.subTest(bad=bad), patch("run_trade.margin_gate.portfolio_risk_btc", return_value=risk):
                self.assertFalse(_gate(current={}, target=_NAKED, equity=10.0))

    def test_opening_from_flat_above_new_risk_blocked(self) -> None:
        """空仓新开，目标压力 50%：介于 new_risk 35% 与紧急线 75% 之间，旧闸门放行。"""
        equity = self._equity_for(_NAKED, 0.50)
        self.assertFalse(_gate(current={}, target=_NAKED, equity=equity))

    def test_increasing_existing_position_above_new_risk_blocked(self) -> None:
        equity = self._equity_for(_NAKED, 0.50)
        self.assertFalse(_gate(current={_PUT: -0.5}, target=_NAKED, equity=equity))

    def test_unchanged_position_drifted_above_new_risk_allowed(self) -> None:
        """持仓不变、压力因行情漂到 50%：不增加压力，按紧急线放行（交给 force-reduce）。"""
        equity = self._equity_for(_NAKED, 0.50)
        self.assertTrue(_gate(current=dict(_NAKED), target=_NAKED, equity=equity))

    def test_reduction_landing_between_limits_allowed(self) -> None:
        target = {_PUT: -0.5}
        equity = self._equity_for(target, 0.50)
        self.assertTrue(_gate(current=_NAKED, target=target, equity=equity))

    def test_increase_within_new_risk_allowed(self) -> None:
        equity = self._equity_for(_NAKED, 0.30)
        self.assertTrue(_gate(current={_PUT: -0.5}, target=_NAKED, equity=equity))

    def test_volatile_regime_uses_tighter_new_risk(self) -> None:
        """目标压力 30%：normal（new_risk 35%）放行，volatile（new_risk 20%）拦。"""
        equity = self._equity_for(_NAKED, 0.30)
        self.assertTrue(_gate(current={}, target=_NAKED, equity=equity, regime="normal"))
        self.assertFalse(_gate(current={}, target=_NAKED, equity=equity, regime="volatile"))

    def test_unchanged_position_above_emergency_still_blocked(self) -> None:
        """不增加压力但已超紧急线、又没有任何腿在减：不放行（与修复前一致）。"""
        equity = self._equity_for(_NAKED, 0.80)
        self.assertFalse(_gate(current=dict(_NAKED), target=_NAKED, equity=equity))

    def test_unknown_current_positions_treated_as_new_risk(self) -> None:
        """current=None（不知道当前仓位）：方向未知，按新增风险取 new_risk。"""
        equity = self._equity_for(_NAKED, 0.50)
        self.assertFalse(_gate(current=None, target=_NAKED, equity=equity))

    def test_new_risk_check_applies_without_strategy(self) -> None:
        """adopt-state 当天（无 strategy）同样按方向取上限。"""
        equity = self._equity_for(_NAKED, 0.50)
        self.assertFalse(_gate(current={}, target=_NAKED, equity=equity, with_strategy=False))
        self.assertTrue(
            _gate(current=dict(_NAKED), target=_NAKED, equity=equity, with_strategy=False),
        )


class ExchangeMMUnavailableGateTest(unittest.TestCase):
    """P2-2 第 1 点：交易所 MM 取不到时，按压力与结构判定为纯降风险的目标放行并告警。"""

    @staticmethod
    def _unavailable(positions: dict[str, float]) -> None:
        return None

    def test_pure_buyback_allowed_when_mm_unavailable(self) -> None:
        """深审附录 A.1 [2]：纯买回一半短 Put，simulate_portfolio 不可用，旧闸门拒绝。"""
        current = {_PUT: -1.0, PERP_COL: _COVER}
        target = {_PUT: -0.5, PERP_COL: _COVER}
        # 目标压力仍在 90%（超紧急线），仍应放行
        equity = _stress({"margin": dict(_LIMITS)}, target) / 0.90
        with self.assertLogs("run_trade.margin_gate", level="WARNING") as logs:
            allowed = _gate(current=current, target=target, equity=equity, mm_fn=self._unavailable)
        self.assertTrue(allowed)
        self.assertTrue(any("纯降风险" in line for line in logs.output))

    def test_risk_increasing_reduction_blocked_when_mm_unavailable(self) -> None:
        current = {_PUT: -1.0, PERP_COL: _COVER}
        self.assertFalse(
            _gate(current=current, target={_PUT: -1.0}, equity=10.0, mm_fn=self._unavailable),
        )

    def test_opening_still_fail_closed_when_mm_unavailable(self) -> None:
        """非降风险目标：execute 拒绝，--plan 仍只告警（行为不变）。"""
        self.assertFalse(_gate(current={}, target={_PUT: -1.0}, equity=10.0, mm_fn=self._unavailable))
        self.assertTrue(
            _gate(current={}, target={_PUT: -1.0}, equity=10.0, mm_fn=self._unavailable, execute=False),
        )

    def test_no_stress_comparison_and_no_mm_fails_closed_even_for_buyback(self) -> None:
        """压力与 MM 都无法比较：没有任何度量，不豁免。"""
        with patch("run_trade.margin_gate._compare_stress", return_value=None) as compare:
            self.assertFalse(
                _gate(current={_PUT: -1.0}, target={_PUT: -0.5}, equity=10.0, mm_fn=self._unavailable),
            )
            compare.assert_called_once()

    def test_nonpositive_mm_anomaly_treated_as_unavailable(self) -> None:
        """非空组合 MM<=0（审计 D5）按取不到处理：纯买回放行，新开仍拒绝。"""
        zero = lambda positions: 0.0  # noqa: E731
        self.assertTrue(_gate(current={_PUT: -1.0}, target={_PUT: -0.5}, equity=10.0, mm_fn=zero))
        self.assertFalse(_gate(current={}, target={_PUT: -1.0}, equity=10.0, mm_fn=zero))

    def test_current_mm_unavailable_falls_back_to_stress_for_buyback(self) -> None:
        """目标 MM 超限、当前组合 MM 取不到：压力下降且结构为纯减仓时放行并告警。"""

        def mm_fn(positions: dict[str, float]) -> float | None:
            return 0.90 if abs(positions.get(_PUT, 0.0)) < 1.0 - 1e-9 else None

        with self.assertLogs("run_trade.margin_gate", level="WARNING"):
            allowed = _gate(current={_PUT: -1.0}, target={_PUT: -0.5}, equity=1.0, mm_fn=mm_fn)
        self.assertTrue(allowed)


class SameDayConfirmedDriftAndResidualTest(unittest.TestCase):
    """A-02 回归：同日 confirmed 复用前校验当前版本必填字段、目标/确认仓位/策略一致性，
    合法量化残差显式处理，漂移时不得新增风险；闸门各分支至少按真实目标重建压力并与账本取高。"""

    def _state_payload(
        self,
        *,
        desired: dict[str, float] | None = None,
        actual: dict[str, float] | None = None,
        strategy: dict | None = None,
        decision_date: str = "2026-12-15",
        phase: str = "cash",
        regime: str = "normal",
        version: int = 2,
    ) -> dict:
        return {
            "version": version,
            "decision_date": decision_date,
            "status": "confirmed",
            "desired_positions": {} if desired is None else dict(desired),
            "actual_positions": {} if actual is None else dict(actual),
            "order_ids": [],
            "fills": [],
            "gross_option_cashflow_btc": 0.0,
            "phase": phase,
            "regime": regime,
            "updated_at": "2026-12-15T09:05:00+00:00",
            "strategy": _payload({}) if strategy is None else strategy,
            "strategy_committed_at": "2026-12-15T09:05:00+00:00",
            "pending_strategy": None,
            "audit_log": [],
            "config_hash": "",
        }

    def _resolve_from_json(
        self,
        payload: dict,
        *,
        actual: dict[str, float] | None,
        execute: bool = True,
        decision_date: str = "2026-12-15",
        rebalance_threshold: float = 0.1,
    ):
        import json
        import tempfile

        from execution.live_state import LiveExecutionState
        from run_trade.executor import _resolve_strategy_target

        cfg = {"execution": {"one_decision_per_day": True, "rebalance_threshold": rebalance_threshold}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "execution_state.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            real_load = LiveExecutionState.load

            def _load(p=path, *, allow_backup=False):
                return real_load(path, allow_backup=allow_backup)

            with (
                patch.object(LiveExecutionState, "load", side_effect=_load),
                patch("run_trade.executor._resolve_from_committed_strategy") as mock_propose,
            ):
                res = _resolve_strategy_target(
                    cfg,
                    execute=execute,
                    actual=actual,
                    decision_date=decision_date,
                )
            return res, mock_propose

    def test_extra_short_leg_in_desired_refused_before_reuse_and_blocked_by_gate(self) -> None:
        """A-02 精确复现：actual 与 strategy 均空仓（strategy 为完整非空字典），desired 单独含
        BTC-25DEC26-85000-P = -1.0。复用前必须拒绝；即使直接进闸门，按仓位重建压力 0.831 BTC > 0.35
        也必须拦截。"""
        from run_trade.margin_gate import _target_risk
        from run_trade.state_errors import StateConsistencyError

        payload = self._state_payload(desired={_PUT: -1.0}, actual={}, strategy=_payload({}))
        for execute in (True, False):
            with self.subTest(execute=execute), self.assertRaises(StateConsistencyError):
                self._resolve_from_json(payload, actual={}, execute=execute)

        # 纵深防御：即使直接调用 _target_risk / _projected_margin_allowed（绕过复用校验），
        # 也必须按真实目标重建压力并与策略账本取高，拒绝超预算新仓。
        cfg = {"margin": dict(_LIMITS)}
        risk = _target_risk(
            cfg,
            rebalancer=_MMRest(lambda _pos: 0.10),
            perp=_Perp(),
            target={_PUT: -1.0},
            strategy=_payload({}),
            spot=_SPOT,
            now=_NOW,
        )
        self.assertGreater(risk.stress_btc, 0.80)
        allowed = _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=_MMRest(lambda _pos: 0.10),
            perp=_Perp(),
            summary={"equity": 1.0},
            target={_PUT: -1.0},
            current={},
            regime="normal",
            strategy=_payload({}),
            spot=_SPOT,
            now=_NOW,
        )
        self.assertFalse(allowed)

    def test_drifted_extra_short_leg_below_budget_still_blocked_from_adding_risk(self) -> None:
        """漂移时不得新增风险：即使额外短腿压力低于 new_risk 上限，目标与策略账本漂移也不得放行新风险。"""
        cfg = {"margin": dict(_LIMITS)}
        small_extra = {_PUT: -0.2}
        self.assertLess(_stress(cfg, small_extra), 0.35)
        allowed = _projected_margin_allowed(
            cfg,
            execute=True,
            rebalancer=_MMRest(lambda _pos: 0.02),
            perp=_Perp(),
            summary={"equity": 1.0},
            target=small_extra,
            current={},
            regime="normal",
            strategy=_payload({}),
            spot=_SPOT,
            now=_NOW,
        )
        self.assertFalse(allowed)

    def test_strategy_drift_from_desired_and_actual_refused_on_same_day_reuse(self) -> None:
        """desired 与 actual 均含短腿、但 strategy 为空仓：账本漂移同样不得复用。"""
        from run_trade.state_errors import StateConsistencyError

        payload = self._state_payload(
            desired={_PUT: -1.0},
            actual={_PUT: -1.0},
            strategy=_payload({}),
            phase="short_put",
        )
        with self.assertRaises(StateConsistencyError):
            self._resolve_from_json(payload, actual={_PUT: -1.0}, execute=True)

    def test_missing_required_keys_refused_on_same_day_reuse(self) -> None:
        """缺键回归：缺失 desired_positions（反向情形会默认补空成平仓目标）及其他必填字段均拒绝复用。"""
        from run_trade.state_errors import StateConsistencyError

        for missing_key in ("desired_positions", "actual_positions", "strategy", "version", "phase", "regime"):
            with self.subTest(missing_key=missing_key):
                payload = self._state_payload(
                    desired={_PUT: -1.0},
                    actual={_PUT: -1.0},
                    strategy=_payload({_PUT: -1.0}),
                    phase="short_put",
                )
                del payload[missing_key]
                with self.assertRaises(StateConsistencyError):
                    self._resolve_from_json(payload, actual={_PUT: -1.0}, execute=True)

        # 空仓时缺 actual_positions（默认值 {} 恰好与空仓相等，仍须按缺键拒绝）与未来版本
        flat_missing_actual = self._state_payload(desired={}, actual={}, strategy=_payload({}))
        del flat_missing_actual["actual_positions"]
        with self.assertRaises(StateConsistencyError):
            self._resolve_from_json(flat_missing_actual, actual={}, execute=True)

        future_ver = self._state_payload(desired={}, actual={}, strategy=_payload({}), version=3)
        with self.assertRaises(StateConsistencyError):
            self._resolve_from_json(future_ver, actual={}, execute=True)

    def test_legal_quantization_residual_reuses_confirmed_positions_without_adding_risk(self) -> None:
        """合法残差回归：期权 / 永续 / 小于最小步长残差均显式处理，按已确认仓位复用且不新增风险。"""
        # 1) 期权量化差额：desired -1.04 vs confirmed -1.0（残差 0.04 < 0.1）
        opt_payload = self._state_payload(
            desired={_PUT: -1.04},
            actual={_PUT: -1.0},
            strategy=_payload({_PUT: -1.0}),
            phase="short_put",
        )
        with self.assertLogs("run_trade.executor", level="INFO") as logs:
            (target, phase, regime, strategy), mock_propose = self._resolve_from_json(
                opt_payload, actual={_PUT: -1.0}, execute=True,
            )
        mock_propose.assert_not_called()
        self.assertEqual(target, {_PUT: -1.0})
        self.assertEqual(phase, "short_put")
        self.assertEqual(regime, "normal")
        self.assertEqual(strategy, _payload({_PUT: -1.0}))
        self.assertTrue(any("残差" in line for line in logs.output))

        # 2) 永续取整差额：desired -8500.4 vs confirmed -8500.0（残差 0.4 < 1.0）
        perp_payload = self._state_payload(
            desired={PERP_COL: -8500.4},
            actual={PERP_COL: -8500.0},
            strategy=_payload({PERP_COL: -8500.0}),
            phase="cash",
        )
        (target_p, *_), mock_propose_p = self._resolve_from_json(
            perp_payload, actual={PERP_COL: -8500.0}, execute=True,
        )
        mock_propose_p.assert_not_called()
        self.assertEqual(target_p, {PERP_COL: -8500.0})

        # 3) 低于最小步长的新开目标被量化为 0：desired -0.04 vs confirmed {} → 复用空仓，不新增风险
        sub_min_payload = self._state_payload(
            desired={_PUT: -0.04},
            actual={},
            strategy=_payload({}),
            phase="cash",
        )
        (target_flat, *_), mock_propose_flat = self._resolve_from_json(
            sub_min_payload, actual={}, execute=True,
        )
        mock_propose_flat.assert_not_called()
        self.assertEqual(target_flat, {})

    def test_sign_flip_within_tolerance_refused_on_same_day_reuse(self) -> None:
        """即使差额在容差内，方向相反（+0.04 vs -0.04）也不是合法量化残差，必须拒绝。"""
        from run_trade.state_errors import StateConsistencyError

        payload = self._state_payload(
            desired={_PUT: 0.04},
            actual={_PUT: -0.04},
            strategy=_payload({_PUT: -0.04}),
            phase="short_put",
        )
        with self.assertRaises(StateConsistencyError):
            self._resolve_from_json(payload, actual={_PUT: -0.04}, execute=True)

    def test_adopted_same_day_does_not_skip_decision_and_null_strategy_key_passes_reuse_schema(self) -> None:
        """审计 N-03：--adopt-state 当日不触发同日复用（走冷启动执行当日策略决策）；
        显式 strategy: null 仍通过复用必填键校验（区别于缺键）。"""
        # 1) phase="adopted" 同日不复用，进入冷启动决策而非原样返回 adopted
        adopted_payload = self._state_payload(
            desired={_PUT: -1.0},
            actual={_PUT: -1.0},
            phase="adopted",
        )
        adopted_payload["strategy"] = None
        with patch(
            "run_trade.executor._resolve_cold_start",
            return_value=({_PUT: -1.0}, "short_put", "normal", _payload({_PUT: -1.0})),
        ) as mock_cold:
            (target, phase, _regime, _strategy), mock_propose = self._resolve_from_json(
                adopted_payload, actual={_PUT: -1.0}, execute=True,
            )
        mock_propose.assert_not_called()
        mock_cold.assert_called_once()
        self.assertEqual(target, {_PUT: -1.0})
        self.assertEqual(phase, "short_put")

        # 2) 非 adopted 的 confirmed 状态显式带 strategy: null 时仍可通过复用（不因显式 null 报缺键）
        non_adopted = self._state_payload(
            desired={_PUT: -1.0},
            actual={_PUT: -1.0},
            phase="short_put",
        )
        non_adopted["strategy"] = None
        (target2, phase2, _regime2, strategy2), mock_propose2 = self._resolve_from_json(
            non_adopted, actual={_PUT: -1.0}, execute=True,
        )
        mock_propose2.assert_not_called()
        self.assertEqual(target2, {_PUT: -1.0})
        self.assertEqual(phase2, "short_put")
        self.assertIsNone(strategy2)

    def test_margin_gate_allows_legal_residual_and_drifted_pure_reduction(self) -> None:
        """闸门纵深校验：容差内合法量化残差在预算内放行；漂移但纯降风险（不新增风险）允许减仓。"""
        cfg = {"margin": dict(_LIMITS)}
        # 1) 合法量化残差（-1.04 vs strategy -1.0），权益充足 → 放行
        self.assertTrue(
            _projected_margin_allowed(
                cfg,
                execute=True,
                rebalancer=_MMRest(lambda _pos: 0.10),
                perp=_Perp(),
                summary={"equity": 10.0},
                target={_PUT: -1.04},
                current={_PUT: -1.0},
                regime="normal",
                strategy=_payload({_PUT: -1.0}),
                spot=_SPOT,
                now=_NOW,
            )
        )
        # 2) 漂移但纯降风险（-1.0 → -0.5，strategy 仍为 -1.0）→ 不新增风险，允许降仓
        self.assertTrue(
            _projected_margin_allowed(
                cfg,
                execute=True,
                rebalancer=_MMRest(lambda pos: 0.40 * abs(pos.get(_PUT, 0.0))),
                perp=_Perp(),
                summary={"equity": 1.0},
                target={_PUT: -0.5},
                current={_PUT: -1.0},
                regime="normal",
                strategy=_payload({_PUT: -1.0}),
                spot=_SPOT,
                now=_NOW,
            )
        )
