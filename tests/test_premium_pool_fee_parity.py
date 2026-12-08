"""premium pool 费用口径 parity（审计 #11）。

收口前研究侧记毛额（wheel._open_short credit mark×contracts）、实盘
reconciliation 记净额（option_fill_cashflow = gross - fee）——研究 journal
系统性高估可用尾部对冲预算。收口后：WheelConfig.fees 接线时研究池记
净额，与 execution/fills.option_fill_cashflow 同公式；fees=None 保持
历史毛额口径（旧测试兼容）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd
from conftest import call_quote

from execution.fills import option_fill_cashflow
from models.fees import FeeSchedule
from models.margin import MarginConfig
from strategy.wheel import WheelConfig, WheelState, run_wheel_day

NOW = pd.Timestamp("2026-08-27 09:00:00")


def _snap(mark: float = 0.05):
    from models.symbols import OptionChainSnapshot

    # BTC 本位：全币账户首腿是备兑 Call（无 USD 时不卖 Put）
    q = call_quote(mark=mark)
    return OptionChainSnapshot(
        exchange="deribit", underlying="BTC",
        timestamp=NOW.to_pydatetime(), quotes=[q],
    )


def _fees() -> FeeSchedule:
    # flat 0.0003/张、cap 12.5%×price——与 default.yaml 相同量级
    return FeeSchedule.from_config({"backtest": {
        "option_trade_fee_btc": 0.0003,
        "option_trade_fee_cap_pct": 0.125,
    }})


class PremiumPoolNetOfFeeTest(unittest.TestCase):
    def test_open_short_credits_net_of_estimated_fee(self) -> None:
        """开仓：研究池 = 毛额 - FeeSchedule 估算费（与实盘同口径）。"""
        snap = _snap(mark=0.05)
        cfg = WheelConfig(
            iv_rank_min=0.30, min_sell_premium_btc=0.001,
            max_entry_spread_pct=None, margin=MarginConfig(new_risk_limit_calm=10.0), fees=_fees(),
        )
        st, _pos, _logs = run_wheel_day(WheelState(), NOW, snap, 100_000.0, 0.9, cfg)
        self.assertEqual(len(st.shorts), 1)
        contracts = st.shorts[0].contracts
        gross = 0.05 * contracts
        fee = _fees().option_trade_fee_btc(0.05, contracts, str(NOW.date()))
        self.assertGreater(fee, 0.0)
        self.assertAlmostEqual(st.premium.balance_btc, gross - fee, places=10)
        self.assertNotAlmostEqual(st.premium.balance_btc, gross, places=10)

    def test_fees_none_keeps_gross_convention(self) -> None:
        """fees=None（默认/旧配置）：保持历史毛额口径。"""
        snap = _snap(mark=0.05)
        cfg = WheelConfig(
            iv_rank_min=0.30, min_sell_premium_btc=0.001,
            max_entry_spread_pct=None, margin=MarginConfig(new_risk_limit_calm=10.0), fees=None,
        )
        st, _pos, _logs = run_wheel_day(WheelState(), NOW, snap, 100_000.0, 0.9, cfg)
        contracts = st.shorts[0].contracts
        self.assertAlmostEqual(st.premium.balance_btc, 0.05 * contracts, places=10)

    def test_research_pool_matches_live_fill_formula(self) -> None:
        """parity 核心断言：同一笔卖出，研究池增量 == option_fill_cashflow。"""
        snap = _snap(mark=0.05)
        fees = _fees()
        cfg = WheelConfig(
            iv_rank_min=0.30, min_sell_premium_btc=0.001,
            max_entry_spread_pct=None, margin=MarginConfig(new_risk_limit_calm=10.0), fees=fees,
        )
        st, _pos, _logs = run_wheel_day(WheelState(), NOW, snap, 100_000.0, 0.9, cfg)
        contracts = st.shorts[0].contracts
        # 实盘侧：sell 0.05 成交 contracts 张，fee 按 mark 估算（同口径对照）
        live_cf = option_fill_cashflow({
            "instrument": "BTC-20260731-110000-C",
            "action": "sell",
            "filled_amount": contracts,
            "average_price": 0.05,
            "fee": fees.option_trade_fee_btc(0.05, contracts, str(NOW.date())),
        })
        self.assertAlmostEqual(st.premium.balance_btc, live_cf, places=10)


if __name__ == "__main__":
    unittest.main()
