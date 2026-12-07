# Crypto Options Trader — Wheel Income + Far-Dated Put Hedge

[English](README.md) | [简体中文](README.zh.md)

> **Wheel generates cash flow** → premium pool funds → **buy far-dated OTM puts to compress margin and hedge the tail**

📖 **Full project documentation**: [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) (architecture, pipeline, Wheel state machine, margin, configuration, live-ops manual)

## Strategy architecture (dual engine)

```
┌─────────────────────────────────────────────────────────┐
│  Engine A: Wheel income (middle of the distribution)     │
│  Sell near-dated put → Perp takeover → Sell covered call  │
│  → Close → repeat. Premiums → PremiumPool                │
└────────────────────────┬────────────────────────────────┘
                         │ allocates
                         ▼
┌─────────────────────────────────────────────────────────┐
│  Engine B: Tail hedge                                    │
│  Buy far-dated deep OTM puts (default)                   │
│  Purpose: compress short-put margin + hedge perp/tail    │
│  crash                                                   │
└─────────────────────────────────────────────────────────┘
```

## Tail call vs put — how to choose?

Default and preferred is buying **puts**: a long far-dated put hedges the downside **and** discounts the short-put margin (`tail_mm_offset`); when shorts span both sides, both wings are bought, and a call-only hedge occurs just for a naked short call with no perp (rare in this system). The full position-by-position selection table lives in [docs/PROJECT_GUIDE.md § 10.2](docs/PROJECT_GUIDE.md#102-尾部选型strategytailpy).

## Wheel four phases

1. `CASH` → IV rank ≥ 30% → sell puts to collect premium (premium ≥ 0.01 BTC)
2. `SHORT_PUT` → weekly put expires ITM, cash-settled → take over inverse perp
3. `LONG_PERP` → sell covered calls
4. `SHORT_CALL` → weekly call expires ITM, cash-settled → close perp → back to `CASH`

## Position sizing & risk budget

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `account.equity_btc` | 1.0 | Account equity (backtest start); live reads the Deribit API; research sizing follows the simulated NAV |
| `margin.leg_notional_pct` | 1.0 | Target notional per leg = equity × this (BTC; 1 contract = 1 BTC). `0` = use absolute `contracts_per_leg` |
| `margin.new_risk_limit_calm` | **35%** | Stress-loss budget for new risk (normal regime) |
| `margin.new_risk_limit_volatile` | **20%** | Stress-loss budget for new risk (volatile — tighter) |
| `margin.emergency_reduce_limit` | **75%** | Above this, strict mode buys back shorts and then cuts the perp |
| `margin.exchange_mm_limit` | **50%** | Live gate: Deribit `simulate_portfolio` maintenance margin / equity |

**What the budget measures.** The local risk number is a *stress loss*: how many BTC the portfolio loses in a crash scenario whose depth scales with the holding period — `1 − exp(−k·σ·√T)` with `k=5`, `σ = max(80%, leg IV)`, `T` = the short leg's remaining life, clamped to `[30%, 90%]`. A 7-day put is priced at a ≈ −42.5% crash (about the worst weekly BTC moves of 2020-03 / 2021-05), a 30-day leg at ≈ −67%. `new_risk_limit_calm: 0.35` therefore reads "a 5-sigma crash over the life of the position may cost at most 35% of equity". This is a risk-appetite knob, **not** an exchange margin rate; margin feasibility is checked separately against Deribit's own number (`exchange_mm_limit`). Reproduce the old fixed −90% model with `crash_min_shock = crash_max_shock = 0.9` (the strategy then barely trades — that was the 2026-12 hard-flaw #1). Details: `docs/design/deep-crash-margin-floor.md` (D-6/D-7).

> `max_mm_pct_calm/volatile` and `pm_divergence_tolerance` are legacy keys.
> Stress = max(span_lite, scenario_shock, delivery_risk_floor).

- **Far-dated long put** hedge → short-put MM discounted by `tail_mm_offset` (default 35%)
- Live: `python run_trade.py --account` shows the exchange `maintenance_margin` and the committed target's stress loss side by side

> In backtests the option `mark_price` is quoted in BTC. Before live orders, respect the Deribit instrument's `contract_size`, minimum order size, and current `mark_price`.

## Contract selection for sells (your habit)

| Market state | What to sell | Premium | Close |
|--------------|--------------|---------|-------|
| **Normal** | Weekly ~7 DTE | ≥ 0.01 BTC | Hold to expiry; if ITM at expiry, cash-settle and switch Wheel phase |
| **High volatility** | **Both put + call**, daily ≤3D + weekly | ≥ 0.01 BTC | Daily take profit at **≥80%**; weekly goes through Wheel |

In high volatility, sell both sides (short strangle) — when Vega lifts, daily premiums are thick, and taking 80% profit is enough to close.

## Notebook-derived features (options-trading-2024)

Seven sub-strategy modules are integrated by P0–P3 priority — live PM simulate (P0), IV-band sizing and trend trimming (P1), tenor preference and carcass mode (P2), tail roll and drawdown laddering (P3). The authoritative module/trigger table lives in [docs/PROJECT_GUIDE.md § 12](docs/PROJECT_GUIDE.md#12-子策略模块笔记落地).

## Tail rules

- Target: ~60 DTE, ~12Δ far-dated puts
- Buy when the premium pool ≥ `min_premium_btc`
- **Force hedge when short puts exist** (`force_hedge_on_short_put`), overdrawing the pool up to `tail.max_negative_premium_btc` (default 0 = strict budget; excess is size-reduced or rejected)
- Roll when remaining DTE < 14 days

## Configuration

```yaml
account:
  equity_btc: 1.0

margin:
  new_risk_limit_calm: 0.35      # stress-loss budget, see "Position sizing & risk budget"
  new_risk_limit_volatile: 0.20
  emergency_reduce_limit: 0.75
  exchange_mm_limit: 0.50
  leg_notional_pct: 1.0
  min_contracts: 0.1

risk:
  strict: true

factor:
  volatile_iv_rank: 0.65      # above this → high volatility
  volatile_iv_jump: 0.12
  volatile_daily_move: 0.03

wheel:
  sell_mode: premium
  min_sell_premium_btc: 0.01
  weekly_dte: 7
  daily_max_dte: 3
  volatile_daily_take_profit_pct: 0.80
  put_delta: 0.25
  max_sell_delta: 0.35

tail:
  put_delta: 0.12
  far_dte: 60
  min_premium_btc: 0.005
  premium_pct_to_tail: 0.50
  force_hedge_on_short_put: true

execution:
  order_type: limit
  perp_order_type: market

backtest:
  option_trade_fee_btc: 0.0003
  option_slippage_pct: 0.02
  perp_funding_rate_8h: 0.0
```

## Running

```bash
python run_all.py
python run_trade.py --status
python -m pytest
ruff check .
```

### Live safety workflow

```bash
python run_trade.py --plan          # Query real equity and generate a plan, no orders
python run_trade.py --adopt-state   # Only for the first-time takeover of an existing account
python run_trade.py --execute       # Mainnet asks you to type MAINNET (or pass --yes-mainnet)
python run_trade.py --monitor       # Read-only risk check; exit code 2 on any alert
```

`--execute` is fail-closed: any failure to query account / positions / open orders / instrument specs / target-portfolio PM stops the run. It also refuses to run before `wheel.decision_hour_utc` (default 09:00 UTC, after Deribit's 08:00 delivery), and refuses to settle an expired leg without Deribit's delivery price for *that leg's* expiry date. The pre-trade gate checks two numbers separately: the target's stress loss against the risk budget, and Deribit's simulated maintenance margin against `exchange_mm_limit`. The option execution order is close shorts, buy protection legs, sell old long legs, open new shorts; limit orders must reach `filled`, on timeout a cancel is attempted (a cancel that loses the race to a fill is resolved by re-querying the order), and if cancel fails the leg explicitly enters a partial state. Actual positions, target, average fill prices, order IDs, and the cumulative option fill cash flow are stored in `output/live/execution_state.json`; live market data goes to its own cache (`output/live/option_chain.pkl`) and never overwrites the research cache. By default a strategy target is generated only once per UTC date; a process lock prevents concurrent execution or state adoption under the same output directory.

**First run.** Without committed strategy state the system starts from the account's *actual* positions (flat → empty state; after `--adopt-state` → positions are rebuilt into strategy legs/wings/perp) and makes a single-day decision. It never replays history to derive a target. Positions the strategy cannot represent (short perp, two long options on the same side, contracts missing from the chain) are rejected instead of being silently closed.

**History.** On the Deribit source, step 1 backfills `data.history_backfill_days` (default 120) of daily delivery prices (price history + settlement prices) and the DVOL index (IV-rank history), so IV rank and trend work from the first live run.

**Scheduling (cron, UTC):**

```cron
# daily decision a few minutes after the 09:00 UTC decision hour
5 9 * * *    cd /path/to/repo && .venv/bin/python run_trade.py --execute --yes-mainnet >> output/live/cron.log 2>&1
# risk check every 15 minutes; non-zero exit → alert (e.g. MAILTO or a wrapper that pages you)
*/15 * * * * cd /path/to/repo && .venv/bin/python run_trade.py --monitor >> output/live/monitor.log 2>&1 || echo "crypto-options monitor alert" 
```

`--monitor` never trades. It alerts (exit 2) when exchange MM exceeds `exchange_mm_limit`, the stress loss recomputed at the current index price exceeds `emergency_reduce_limit`, local state and exchange positions disagree, the last run ended `partial`, orders are left open, or today's decision has not happened an hour after the decision time. What to do about an alert is left to a human.

When installed as a wheel, use `CRYPTO_OPTIONS_CONFIG_DIR` to point to a directory containing `default.yaml`/`account.yaml`, and `CRYPTO_OPTIONS_OUTPUT_DIR` for a writable output directory. The wheel installs a `cot` console entry point (`run_trade.py` itself is not packaged — it shares its name with the `run_trade/` package); `python -m run_trade` also works.

The strategy stage emits `output/substrat/strategy_ledger.csv`, recording strategy actions, premium cashflows, trade intents, risk decisions, and paper fills; Step3's cash summary is based on `premium_cashflow`, with `paper_fill` used only for fill auditing. Under strict risk control, if the stress loss exceeds `emergency_reduce_limit`, short options are force-bought back first, and if that is not enough the long perp is cut to the line (stop-loss). Research sizing follows the simulated NAV (a `NavTracker` runs the backtest ledger in lockstep with the strategy), so losses shrink later positions exactly as they would live. Backtest outputs include `output/backtest/pnl.csv` and an auditable event ledger `output/backtest/ledger.csv`; the ledger records option trades, option MTM, perp MTM, perp funding, perp rebalance, and NAV snapshots.

> **About results.** Synthetic data (`data.source: synthetic`) is a smoke test: fat-tailed returns with jumps, an explicit volatility-risk-premium parameter (`vrp`, default 10%), put skew, and a Deribit-like strike grid. Any edge it shows is an input to the generator, not evidence. The only data that can support a performance claim is historical Deribit option chains (e.g. a Tardis.dev `options_chain` export converted into a `data.historical_path` bundle) run through `run_walk_forward.py --bundle`.

## Inverse Perp

Only `BTC-PERPETUAL` (coin-margined). Internal contracts = `btc × spot / 10`; PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC. The Deribit API boundary uses `contracts` for orders; the API-returned USD `size` is divided by `contract_size` before converting back to internal contracts.
