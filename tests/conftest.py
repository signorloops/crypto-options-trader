"""tests/ 共享测试基建：Rebalancer 构造工厂 + 假 REST 桩 + 高频共享常量。

收口前全仓散布（审计 tests 维度 finding 3/4/5/6）：
- 20 处 ``OptionsRebalancer.__new__(OptionsRebalancer)`` 后跟 3~11 行属性赋值样板；
- 约 39 个假 REST 类，其中「equity: 1」账户摘要桩 16 处、0.049/0.051 盘口桩 13 处；
- ``_put_quote``（r13/r14/reconciliation 三份近似拷贝）、``_on_grid``（r14 与
  test_build_order_decomposed 逐字重复）、``ZERO_COST_CFG``（backtest_engine /
  engine_pipeline / expiry_settlement 三处逐字相同）各持一份本地副本。

测试模块按 ``from conftest import ...`` 导入：pytest 以 rootdir prepend 模式收集时
会把 tests/ 目录插到 sys.path 上，conftest.py 即是可导入的普通模块（无需 fixture）。

纪律：这里的桩是协作对象而非断言对象——测试钉死的是 deribit/executor 等
生产代码的行为。改桩默认值时必须保持「比旧桩更宽的超集」：未覆盖的 method
一律 ``raise RuntimeError(method)``（fail-closed，与旧桩一致），测试据此证明
生产代码没有触碰未声明的外部依赖。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar

from deribit.executor import OptionsRebalancer
from models.fees import FeeSchedule
from models.symbols import OptionQuote

# 共享时间戳：各 audit 回归文件历史 NOW 的同一值（2026-07-10 09:00 UTC）
SHARED_NOW = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)

# 零成本回测配置：手续费/滑点/资金费全 0，让回测断言只钉组合与结算语义
ZERO_COST_CFG: ClassVar[dict] = {
    "account": {"equity_btc": 1.0},
    "perp": {"contract_size_usd": 10.0, "settle_ccy": "BTC"},
    "deribit": {"perp_symbol": "BTC-PERPETUAL"},
    "backtest": {
        "option_fee_btc_per_contract": 0.0,
        "option_slippage_pct": 0.0,
        "perp_funding_rate_daily": 0.0,
    },
}


def on_grid(price: float, tick: float) -> bool:
    """price 是否落在 tick 网格上（1e-6 容差吸收浮点残渣）。"""
    return abs(price / tick - round(price / tick)) < 1e-6


def put_quote(symbol: str = "BTC-260731-90000-P", *, mark: float = 0.02) -> OptionQuote:
    """固定到期（20260731）/行权价（90000）的短 put 行情桩。"""
    return OptionQuote(
        symbol, "BTC", "20260731", 90_000, "P",
        mark_price=mark, mark_iv=0.50, delta=-0.25, index_price=100_000, timestamp=SHARED_NOW,
    )


class FakeDeribitRest:
    """假 Deribit REST：账户摘要 / 持仓 / 挂单 / 盘口+合约信息四组槽位可覆写。

    - 数据差异 → 改类属性槽位（account_summary / positions / open_orders_by_* /
      instrument / book）；
    - 行为差异（按 method 分支、有状态、抛错）→ 子类覆写 private_get/public_get，
      未覆盖分支 ``return super().xxx(...)`` 回落基类；未知 method 仍 raise，
      保持旧桩 fail-closed 语义（生产代码多取一个未声明的依赖就该红）。

    槽位默认值 = 各散布桩中出现频次最高的「最小可用账户」：equity 1 BTC、
    无持仓、无挂单、0.049/0.051 盘口、min_trade_amount 0.1 + tick 0.0005。
    """

    account_summary: ClassVar[dict] = {
        "equity": 1, "balance": 1, "available_funds": 1,
        "maintenance_margin": 0, "initial_margin": 0,
    }
    positions: ClassVar[list] = []
    open_orders_by_currency: ClassVar[list] = []
    open_orders_by_instrument: ClassVar[list] = []
    instrument: ClassVar[dict] = {"min_trade_amount": 0.1, "tick_size": 0.0005}
    book: ClassVar[dict] = {"best_bid_price": 0.049, "best_ask_price": 0.051, "mark_price": 0.05}

    def __init__(self, **overrides) -> None:
        """实例级覆写槽位（None 项跳过，沿用类默认）；子类可自由加自己的状态。"""
        for name, value in overrides.items():
            if value is not None:
                setattr(self, name, value)

    def private_get(self, method, params):
        if method == "private/get_account_summary":
            return dict(self.account_summary)
        if method == "private/get_positions":
            return list(self.positions)
        if method == "private/get_open_orders_by_currency":
            return list(self.open_orders_by_currency)
        if method == "private/get_open_orders_by_instrument":
            return list(self.open_orders_by_instrument)
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return dict(self.instrument)
        return dict(self.book)


def make_rebalancer(rest=None, **overrides) -> OptionsRebalancer:
    """不走 ``__init__``（无网络/配置依赖）构造测试用 OptionsRebalancer。

    默认值取 20 处旧裸构造样板的中位数：dry_run=False / limit / 偏移 2% /
    min_order_value 0 / threshold 0.1 / fill 超时与轮询 0s / label 前缀 "cot"，
    费率表用 ``FeeSchedule.from_config(None)`` 默认档（executor 在缺失时也回退
    同一默认，见 _fill_fee_btc）。overrides 逐键 setattr 覆盖（含 ``_fee_schedule``
    等私有属性名）；旧样板的属性集都是这里默认值的子集——多出的属性只是
    「显式中位数」，executor 各方法只读自己需要的属性，不改变任何行为。
    """
    rebalancer = OptionsRebalancer.__new__(OptionsRebalancer)
    attrs: dict = {
        "rest": rest,
        "currency": "BTC",
        "dry_run": False,
        "order_type": "limit",
        "limit_offset_pct": 0.02,
        "min_order_value": 0.0,
        "rebalance_threshold": 0.1,
        "fill_timeout_seconds": 0.0,
        "fill_poll_interval_seconds": 0.0,
        "order_label_prefix": "cot",
        "_fee_schedule": FeeSchedule.from_config(None),
    }
    attrs.update(overrides)
    for name, value in attrs.items():
        setattr(rebalancer, name, value)
    return rebalancer
