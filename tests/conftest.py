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

import pytest

from deribit.executor import OptionsRebalancer
from models.symbols import OptionQuote


@pytest.fixture(autouse=True)
def _isolate_default_live_state_path(tmp_path, monkeypatch):
    """默认实盘状态路径一律指向每个用例自己的临时目录（审计 B-07）。

    执行路径会在下单前追加执行意图日志（``<state>.intents.jsonl``，路径随默认状态路径），
    部分旧用例只替换 load/save 或 _persist_live_state、未替换默认路径——没有这层兜底，
    全量测试会把意图日志写进仓库 output/live/。用例自行 patch ``LIVE_STATE_PATH`` 时照常覆盖本值。
    """
    monkeypatch.setattr("execution.live_state.LIVE_STATE_PATH", tmp_path / "live" / "execution_state.json")
    # 审计 B-17：巡检按锁文件是否存在判断「此前跑过实盘」，不得读到仓库 output/live/ 下的真实锁文件。
    monkeypatch.setattr("config.paths.LIVE_LOCK_PATH", tmp_path / "live" / "execution.lock")
    # 审计 B-14：账户级锁目录在仓库外（~/.crypto-options-trader/locks），测试一律指向临时目录。
    monkeypatch.setattr("config.paths.ACCOUNT_LOCK_DIR", tmp_path / "account-locks")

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
        "option_slippage_ticks": 0.0,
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


def call_quote(symbol: str = "BTC-260731-110000-C", *, mark: float = 0.02) -> OptionQuote:
    """固定到期（20260731）/行权价（110000）的备兑 call 行情桩（BTC 本位全币账户的首腿）。"""
    return OptionQuote(
        symbol, "BTC", "20260731", 110_000, "C",
        mark_price=mark, mark_iv=0.50, delta=0.25, index_price=100_000, timestamp=SHARED_NOW,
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
    perp_position: ClassVar[dict] = {"size": 0.0}
    open_orders_by_currency: ClassVar[list] = []
    open_orders_by_instrument: ClassVar[list] = []
    # 提交瞬时错误后按 label 清扫成交（execution.orders.fills_by_label）
    order_history_by_instrument: ClassVar[list] = []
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
        if method == "private/get_position":
            return dict(self.perp_position)
        if method == "private/get_open_orders_by_currency":
            return list(self.open_orders_by_currency)
        if method == "private/get_open_orders_by_instrument":
            return list(self.open_orders_by_instrument)
        if method == "private/get_order_history_by_instrument":
            return list(self.order_history_by_instrument)
        raise RuntimeError(method)

    def public_get(self, method, params):
        if method == "public/get_instrument":
            return dict(self.instrument)
        return dict(self.book)


def make_rebalancer(rest=None, **overrides) -> OptionsRebalancer:
    """走真实 ``__init__`` 构造测试用 OptionsRebalancer（rest 注入测试桩）。

    审计 #2 前置：此前用 ``__new__`` + setattr 绕过 ``__init__``，迫使生产
    代码留 5 处 ``getattr(self, ..., 默认)`` 防御分支（配置默认被复制到
    conftest/prod 两处漂移风险）。默认值经 cfg dict 走真实构造路径；
    overrides 逐键 setattr 覆盖仅保留测试临时改属性的场景。
    """
    cfg = {
        "deribit": {"host": "https://test.invalid", "testnet": True},
        "execution": {
            "dry_run": False,
            "order_type": "limit",
            "limit_offset_pct": 0.02,
            "min_order_value": 0.0,
            "rebalance_threshold": 0.1,
            "fill_timeout_seconds": 0.0,
            "fill_poll_interval_seconds": 0.0,
            "order_label_prefix": "cot",
        },
        "backtest": {},  # FeeSchedule.from_config 走默认档
    }
    rebalancer = OptionsRebalancer(cfg, rest=rest)
    for name, value in overrides.items():
        setattr(rebalancer, name, value)
    return rebalancer


# 旧 __new__ 样板的属性集是上述 cfg 默认值的子集；_fee_schedule 由 __init__
# 从 FeeSchedule.from_config(cfg) 设置（backtest 空段 → 默认档，与旧桩一致）。
