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

| Position | Buy | Why |
|----------|-----|-----|
| Short put (Wheel) | **Put** | Hedges the downside; **a long put reduces short-put margin** |
| Long perp | **Put** | Hedges a crash |
| Perp + short call | **Put** | Upside capped by the call, still protect the downside |
| Naked short call, no perp | Call | Protect unlimited upside (rare in this system) |

**Your scenario**: when shorting puts, use **far-dated put hedges to compress margin** → default and preferred is buying **puts**.

## Wheel four phases

1. `CASH` → IV rank ≥ 30% → sell puts to collect premium (premium ≥ 0.01 BTC)
2. `SHORT_PUT` → weekly put expires ITM, cash-settled → take over inverse perp
3. `LONG_PERP` → sell covered calls
4. `SHORT_CALL` → weekly call expires ITM, cash-settled → close perp → back to `CASH`

## Position sizing & margin

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `account.equity_btc` | 1.0 | Account equity (backtest); live reads the Deribit API |
| `margin.contracts_per_leg` | 1.0 | Target contracts per leg |
| `margin.new_risk_limit_calm` | **10%** | New-position MM / equity cap (normal) |
| `margin.new_risk_limit_volatile` | **5%** | New-position MM / equity cap (volatile — tighter) |

> `max_mm_pct_calm/volatile` are legacy keys: runtime gating uses `new_risk_limit_*`
> (they only feed defaults when `new_risk_limit_*` is absent).
> MM = max(span_lite, scenario_shock, delivery_risk_floor) — see `docs/design/deep-crash-margin-floor.md`.

Before opening a position, estimate Portfolio Margin (PM approximation). If the post-add MM% exceeds the current regime's cap, the system automatically reduces the size or skips the leg.

- **Far-dated long put** hedge → short-put MM discounted by `tail_mm_offset` (default 35%)
- Live: `python run_trade.py --account` shows the real `maintenance_margin` from the API

> In backtests the option `mark_price` is quoted in BTC; `contracts_per_leg` is a per-leg quantity multiplier. Before live orders, respect the Deribit instrument's `contract_size`, minimum order size, and current `mark_price`.

## Contract selection for sells (your habit)

| Market state | What to sell | Premium | Close |
|--------------|--------------|---------|-------|
| **Normal** | Weekly ~7 DTE | ≥ 0.01 BTC | Hold to expiry; if ITM at expiry, cash-settle and switch Wheel phase |
| **High volatility** | **Both put + call**, daily ≤3D + weekly | ≥ 0.01 BTC | Daily take profit at **≥80%**; weekly goes through Wheel |

In high volatility, sell both sides (short strangle) — when Vega lifts, daily premiums are thick, and taking 80% profit is enough to close.

## Notebook-derived features (options-trading-2024)

| Priority | Module | Purpose |
|----------|--------|---------|
| P0 | `deribit/portfolio_margin.py` | Live `simulate_portfolio`; offline ITM Put≈-F covered MM |
| P1 | `strategy/iv_sizing.py` | IV 30/50/80/250% bands adjust contract count |
| P1 | `strategy/trend.py` | Close against-trend puts/calls when volatility is one-sided |
| P2 | `strategy/vol_attribute.py` | Short RV high → prefer dailies, low → prefer weeklies |
| P2 | `strategy/carcass.py` | High IV + thin book → carcass mode |
| P3 | `strategy/rollover.py` | Tail roll: book / pricing / funding three-way check |
| P3 | `strategy/drawdown_puts.py` | Ladder put sells on drawdown: 7→3→2→1 day |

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
  new_risk_limit_calm: 0.10
  new_risk_limit_volatile: 0.05
  contracts_per_leg: 1.0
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
python run_trade.py --execute       # PM pre-check, per-leg fill confirmation, final position reconciliation
```

`--execute` is fail-closed: any failure to query account / positions / open orders / instrument specs / target-portfolio PM stops the run. The option execution order is close shorts, buy protection legs, sell old long legs, open new shorts; limit orders must reach `filled`, on timeout a cancel is attempted, and if cancel fails the leg explicitly enters a partial state. Actual positions, target, average fill prices, order IDs, and the cumulative option fill cash flow (immune to fill-audit truncation) are stored in `output/live/execution_state.json`. By default a strategy target is generated only once per UTC date; a process lock prevents concurrent execution or state adoption under the same output directory.

When installed as a wheel, use `CRYPTO_OPTIONS_CONFIG_DIR` to point to a directory containing `default.yaml`/`account.yaml`, and `CRYPTO_OPTIONS_OUTPUT_DIR` for a writable output directory. The wheel installs a `cot` console entry point (`run_trade.py` itself is not packaged — it shares its name with the `run_trade/` package); `python -m run_trade` also works.

The strategy stage emits `output/substrat/strategy_ledger.csv`, recording strategy actions, premium cashflows, trade intents, risk decisions, and paper fills; Step3's cash summary is based on `premium_cashflow`, with `paper_fill` used only for fill auditing. Under strict risk control, if MM exceeds the cap, short options are force-bought back to reduce risk. Backtest outputs include `output/backtest/pnl.csv` and an auditable event ledger `output/backtest/ledger.csv`; the ledger records option trades, option MTM, perp MTM, perp funding, perp rebalance, and NAV snapshots.

## Inverse Perp

Only `BTC-PERPETUAL` (coin-margined). Internal contracts = `btc × spot / 10`; PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC. The Deribit API boundary uses `contracts` for orders; the API-returned USD `size` is divided by `contract_size` before converting back to internal contracts.
