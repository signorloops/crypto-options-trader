"""离线周权交割与停机恢复。仅在 SimExchange 内撮合，策略、闸门、记账和巡检走 CLI。"""

from __future__ import annotations

import sys
from copy import deepcopy

import pandas as pd
import pytest

from config import loader, paths
from execution import lock
from execution.intent_journal import unresolved_execution_intents
from execution.live_state import LiveExecutionState
from execution.strategy_state import strategy_from_dict
from models.instruments import PERP_COL
from models.symbols import OptionChainSnapshot, OptionQuote
from run_trade import cli, executor
from scripts.sim_exchange.exchange import SimExchange, rest_class
from scripts.sim_exchange.market import PERP, StaticMarket

OPEN = pd.Timestamp("2026-12-18 09:00Z")
DECISION = pd.Timestamp("2026-12-25 09:00Z")
CALL = "BTC-25DEC26-40000-C"
PUT = "BTC-1JAN27-40000-P"
QTY = 0.2
STRIKE = 40_000
DELIVERY = 50_000
USD = QTY * STRIKE
CONTRACTS = USD / 10
DEBIT = QTY * (DELIVERY - STRIKE) / DELIVERY


def _market(now: pd.Timestamp) -> StaticMarket:
    # StaticMarket 原生仅有 Put。给两个决策日各一条可成交的七天合约。
    opening = now == OPEN
    market = StaticMarket(spot=38_000 if opening else 49_000, now=now)
    symbol = CALL if opening else PUT
    market.options = {symbol: 0.055}
    return market


def _snapshot(market: StaticMarket, now: pd.Timestamp, delivery: float | None) -> dict:
    (symbol,) = market.options
    book = market.public_get("public/ticker", {"instrument_name": symbol})
    quote = OptionQuote(
        symbol, "BTC", pd.Timestamp(market.expiry_ms, unit="ms", tz="UTC").strftime("%Y%m%d"),
        STRIKE, symbol[-1], bid_price=book["best_bid_price"], ask_price=book["best_ask_price"],
        mark_price=book["mark_price"], mark_iv=0.60, delta=0.25 if symbol == CALL else -0.25,
        index_price=market.spot, timestamp=now,
    )
    day = now.tz_localize(None).normalize()
    return {
        "snapshots": [OptionChainSnapshot("sim", "BTC", now, [quote])],
        "underlying_close": pd.DataFrame({"BTC": [market.spot]}, index=[day]),
        "iv_history": pd.Series(0.60, index=pd.date_range(end=day, periods=30)),
        "delivery_prices": pd.Series({day: delivery}) if delivery is not None and symbol == PUT else pd.Series(dtype=float),
    }


@pytest.fixture
def drill(tmp_path, monkeypatch):
    def offline_only(*args, **kwargs):
        pytest.fail("禁止联网，所有行情与账户接口必须由模拟器提供")

    monkeypatch.setattr("requests.Session.request", offline_only)
    monkeypatch.setattr(loader, "CONFIG_DIR", tmp_path / "config")
    cfg = loader.load_strategy_config()
    cfg["deribit"].update(testnet=True, api_key="sim", api_secret="sim")
    cfg["monitor"]["webhook_url"] = ""
    cfg["margin"].update(leg_notional_pct=0, contracts_per_leg=QTY)
    cfg["tail"]["enabled"] = False
    cfg["execution"]["fill_timeout_seconds"] = 1
    loader.validate_config(cfg)
    exchange = SimExchange(tmp_path / "exchange.json", _market(OPEN), balance_btc=1.0)
    monkeypatch.setattr("deribit.executor.DeribitRest", rest_class(exchange))
    monkeypatch.setattr(cli, "load_config", lambda: deepcopy(cfg))
    monkeypatch.setattr(cli, "log_setup", lambda **kwargs: None)
    monkeypatch.setattr(cli, "ensure_output_dirs", lambda: None)
    monkeypatch.setattr("run_trade.convergence.LIVE_CACHE_PATH", tmp_path / "live" / "option_chain.pkl")
    # conftest 隔离主状态和锁。巡检函数的默认锁路径在导入时绑定，显式使用同一临时锁。
    lock_age = lock.live_execution_lock_age
    monkeypatch.setattr(lock, "live_execution_lock_age", lambda: lock_age(paths.LIVE_LOCK_PATH))

    def run(flag: str, now: pd.Timestamp = DECISION, *, delivery: float | None = DELIVERY) -> int:
        # 只替换行情采集与决策时钟，保留决策时刻守卫、因子计算、风险检查和执行引擎。
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", ["run_trade", flag])
            patch.setattr(pd.Timestamp, "now", lambda tz=None: now.tz_convert(tz))
            patch.setattr(pd.Timestamp, "utcnow", lambda: now)
            patch.setattr(executor, "run_step1", lambda cfg, persist: _snapshot(exchange.market, min(now, DECISION), delivery))
            return cli.main()

    return exchange, run


@pytest.fixture
def opened(drill):
    exchange, run = drill
    assert run("--execute", OPEN) == 0
    before = LiveExecutionState.load()
    assert before.status == "confirmed"
    wheel, _ = strategy_from_dict(before.strategy)
    assert [(leg.tenor, leg.quote.raw_symbol, leg.contracts) for leg in wheel.shorts] == [("weekly", CALL, QTY)]
    assert exchange.positions() == {CALL: -QTY}
    assert wheel.perp_contracts == 0 and not wheel.lots

    return drill


def _cash_settle(exchange: SimExchange, debit: float) -> None:
    # 补齐模拟器缺少的 08:00 UTC 现金交割。只动模拟账户，保留原策略检查点。
    account = exchange.load()
    assert account["positions"].pop(CALL) == -QTY
    account["balance"] -= debit
    exchange.save(account)
    exchange.market = _market(DECISION)
    assert exchange.positions() == {}
    assert LiveExecutionState.load().actual_positions == {CALL: -QTY}


@pytest.fixture
def delivered(opened):
    exchange, _ = opened
    _cash_settle(exchange, DEBIT)
    return opened


def test_otm_delivery_overrides_itm_decision_spot(opened):
    exchange, run = opened
    orders = exchange.orders()
    _cash_settle(exchange, 0.0)
    assert exchange.market.spot > STRIKE
    assert run("--execute", delivery=39_000) == 0
    after = LiveExecutionState.load()
    wheel, _ = strategy_from_dict(after.strategy)
    assert not wheel.lots and wheel.perp_contracts == 0 and not wheel.shorts
    assert not any(e["type"] == "debit" for e in wheel.premium.ledger)
    assert exchange.orders() == orders and not exchange.positions()
    assert run("--monitor") == 0


def test_early_or_missing_delivery_cannot_open_perp(delivered, caplog):
    exchange, run = delivered
    checkpoint = LiveExecutionState.load()
    orders = exchange.orders()
    assert run("--execute", DECISION - pd.Timedelta(minutes=1)) == 1
    assert "早于决策时刻" in caplog.text
    assert run("--execute", delivery=None) == 1
    assert "缺少 Deribit 交割价" in caplog.text
    assert exchange.orders() == orders
    assert exchange.positions() == {}
    assert LiveExecutionState.load() == checkpoint
    assert not unresolved_execution_intents()


def test_weekly_call_itm_to_short_perp(delivered):
    exchange, run = delivered
    assert run("--execute") == 0
    after = LiveExecutionState.load()
    assert after.status == "confirmed" and after.decision_date == "2026-12-25"
    # 策略用张，模拟账户用 USD。先有 USD 覆盖，才可卖下周 Put。
    assert after.actual_positions == after.desired_positions == {PERP_COL: -CONTRACTS, PUT: -QTY}
    assert exchange.positions() == {PERP: -USD, PUT: -QTY}
    orders = exchange.orders()
    assert [(o["instrument_name"], o["direction"], o["filled_amount"]) for o in orders.values()] == [
        (CALL, "sell", QTY), (PERP, "sell", USD), (PUT, "sell", QTY),
    ]
    assert all(o["order_state"] == "filled" for o in orders.values())
    assert [f["order_id"] for f in after.fills] == list(orders)
    wheel, _ = strategy_from_dict(after.strategy)
    assert [leg.quote.raw_symbol for leg in wheel.shorts] == [PUT]
    assert wheel.perp_contracts == -CONTRACTS and wheel.basis_strike == STRIKE
    (lot,) = wheel.lots
    assert lot.source_call_symbol == CALL and lot.status == "open"
    assert lot.remaining_usd == lot.usd_notional == USD
    assert lot.perp_contracts_opened == -CONTRACTS
    # 交割价 50k 与决策 spot 49k 刻意不同。结算借记只出现一次，关联同一笔 USD lot。
    (debit,) = [e for e in wheel.premium.ledger if e["type"] == "debit"]
    assert debit["event_id"] == lot.source_settlement_event_id
    assert debit["amount"] == pytest.approx(DEBIT)
    assert wheel.premium.balance_btc == pytest.approx(after.gross_option_cashflow_btc - DEBIT)
    assert not unresolved_execution_intents()
    assert run("--monitor") == 0

    assert run("--execute") == 0
    replay = LiveExecutionState.load()
    assert exchange.orders() == orders
    assert replay.fills == after.fills
    assert replay.strategy == after.strategy
    assert run("--monitor", DECISION + pd.Timedelta(hours=2)) == 0


def test_shutdown_then_adopt_converges(delivered, caplog):
    exchange, run = delivered
    assert run("--execute") == 0
    before = LiveExecutionState.load()
    assert exchange.positions() == {PERP: -USD, PUT: -QTY}
    assert lock.live_execution_lock_age() is None
    # 暂停决策。挂一个不会成交的模拟限价单，验证巡检与采纳的挂单守卫。
    resting = exchange.private_get("private/buy", {
        "instrument_name": PUT, "amount": QTY, "price": 0.001, "type": "limit",
        "reduce_only": True, "label": "cot-drill",
    })["order"]
    assert resting["order_state"] == "open"
    assert run("--monitor") == 2
    assert "未完成挂单" in caplog.text
    assert run("--adopt-state") == 1
    assert "账户仍有未完成订单" in caplog.text
    assert LiveExecutionState.load() == before

    # master 尚无 C2 CLI，仅用模拟器按已知 ID 撤单。先确认短 Put 买回，再释放空 perp。
    cancelled = exchange.private_get("private/cancel", {"order_id": resting["order_id"]})
    assert cancelled["order_state"] == "cancelled" and cancelled["filled_amount"] == 0
    assert run("--monitor") == 0
    buyback = exchange.private_get("private/buy", {
        "instrument_name": PUT, "amount": QTY, "type": "market", "reduce_only": True,
    })["order"]
    assert buyback["order_state"] == "filled" and buyback["filled_amount"] == QTY
    assert exchange.positions() == {PERP: -USD}
    close = exchange.private_get("private/buy", {
        "instrument_name": PERP, "contracts": CONTRACTS, "type": "market", "reduce_only": True,
    })["order"]
    assert close["order_state"] == "filled" and close["filled_amount"] == USD
    assert not exchange.positions()
    orders = exchange.orders()
    assert run("--status") == 0
    assert run("--account") == 0
    assert run("--monitor") == 2
    assert "本地状态与交易所仓位不一致" in caplog.text
    assert run("--execute") == 1
    assert "状态核对失败" in caplog.text
    assert LiveExecutionState.load() == before
    assert exchange.orders() == orders

    assert run("--adopt-state") == 0
    adopted = LiveExecutionState.load()
    assert adopted.status == "confirmed" and adopted.phase == "adopted"
    assert adopted.actual_positions == adopted.desired_positions == {}
    assert not adopted.manual_review_required and adopted.pending_strategy is None
    assert adopted.strategy is not None
    wheel, _ = strategy_from_dict(adopted.strategy)
    assert not wheel.shorts and wheel.perp_contracts == 0
    (lot,) = wheel.lots
    assert lot.status == "closed" and lot.remaining_usd == 0
    assert lot.lot_id == before.strategy["lots"][0]["lot_id"]
    audit = adopted.audit_log[-1]
    assert audit["kind"] == "adopt_converge"
    assert audit["perp"]["committed"] == -CONTRACTS and audit["perp"]["exchange"] == 0
    assert audit["book"] == {} and not audit["redo_settlement"]
    assert adopted.fills == before.fills  # 人工模拟成交不自动补入策略 fills
    assert run("--plan") == 0
    assert LiveExecutionState.load() == adopted
    assert run("--monitor") == 0
    # 采纳不计作当日决策。宽限期后提示漏跑，恢复决策后消警且未重放交割。
    late = DECISION + pd.Timedelta(hours=2)
    assert run("--monitor", late) == 2
    assert "仅有 --adopt-state 采纳记录" in caplog.text
    assert run("--execute", late) == 0
    assert run("--monitor", late) == 0
    assert not exchange.positions() and exchange.orders() == orders
    assert not unresolved_execution_intents()
