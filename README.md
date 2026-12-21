# Crypto Options Trader — BTC-Base Wheel Income + Far-Dated Wing Hedge

[English](README.md) | [简体中文](README.zh.md)

> **BTC-denominated Wheel generates cash flow** (rotating between coin and USD) → premium pool funds → **buy far-dated OTM wings on whichever side loses BTC**

📖 **Full project documentation**: [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) (architecture, pipeline, Wheel state machine, margin, configuration, live-ops manual)

## Strategy architecture (dual engine)

```
┌─────────────────────────────────────────────────────────┐
│  Engine A: BTC-base Wheel (coin ⇄ USD)                   │
│  Coin-covered call → ITM: sell coin at K (short perp=USD) │
│  → USD-covered put → ITM: buy coin back at K → repeat.    │
│  Premiums → PremiumPool                                  │
└────────────────────────┬────────────────────────────────┘
                         │ allocates
                         ▼
┌─────────────────────────────────────────────────────────┐
│  Engine B: Tail hedge                                    │
│  Buy far-dated deep OTM wings on the BTC-losing side     │
│  Calls/USD → call wing; naked puts (off by default) → put │
└─────────────────────────────────────────────────────────┘
```

## Why BTC-base

The account is denominated and settled in BTC, so performance is a BTC count. A USD-style Wheel (sell a naked put → "take delivery" as a long perp → covered call) is the wrong shape here: an inverse short put loses `(K−S)/S` BTC per contract — unbounded as S→0 — and a long perp on a fully-coined account is 2× BTC leverage. The BTC-base Wheel rotates between the account's two "cash" assets instead: **coin** covers short calls, **USD** (held as a short inverse perp) covers short puts. Cash settlement plus the perp conversion replicates physical delivery exactly. Design record: [docs/design/btc-base-wheel.md](docs/design/btc-base-wheel.md).

## Tail call vs put — how to choose?

The wing goes on the side where the portfolio loses BTC: short calls and held USD lose BTC in a rally → **call wing** (size = call contracts + USD/spot); naked puts or a long perp lose without bound in a crash → **put wing**. A USD-covered put needs no put wing: the short perp's crash gain offsets it. Full table: [docs/PROJECT_GUIDE.md § 10.2](docs/PROJECT_GUIDE.md#102-尾部选型strategytailpy).

## Wheel four phases

1. `CASH` (all coin) → IV rank ≥ 30% → sell weekly calls covered by coin (premium ≥ 0.01 BTC)
2. `SHORT_CALL` → weekly call expires ITM, cash-settled → sell `c` BTC at K = open `c·K` USD short perp
3. `HOLD_USD` → sell weekly puts covered by the USD (a K put needs K USD)
4. `SHORT_PUT` → weekly put expires ITM, cash-settled → buy `c` BTC back at K = close `c·K` USD of short perp

Naked puts are off (`wheel.allow_naked_puts: false`); the phase is derived from positions every day.

## Position sizing & risk budget

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `account.equity_btc` | 1.0 | Account equity (backtest start); live reads the Deribit API; research sizing follows the simulated NAV |
| `margin.leg_notional_pct` | 1.0 | Target notional per leg = equity × this (BTC; 1 contract = 1 BTC). `0` = use absolute `contracts_per_leg` |
| `margin.new_risk_limit_calm` | **35%** | Stress-loss budget for new risk (normal regime) |
| `margin.new_risk_limit_volatile` | **20%** | Stress-loss budget for new risk (volatile — tighter) |
| `margin.emergency_reduce_limit` | **75%** | Above this, strict mode buys back the shorts that actually reduce stress, then cuts the perp (and buys back any put that loses its USD cover) |
| `margin.exchange_mm_limit` | **50%** | Live gate: Deribit `simulate_portfolio` maintenance margin / equity |

**What the budget measures.** The local risk number is a *stress loss*: how many BTC the portfolio loses in a crash scenario whose depth scales with the holding period — `1 − exp(−k·σ·√T)` with `k=5`, `σ = max(80%, leg IV)`, `T` = the short leg's remaining life, clamped to `[30%, 90%]`. A 7-day put is priced at a ≈ −42.5% crash (about the worst weekly BTC moves of 2020-03 / 2021-05), a 30-day leg at ≈ −67%. `new_risk_limit_calm: 0.35` therefore reads "a 5-sigma crash over the life of the position may cost at most 35% of equity". This is a risk-appetite knob, **not** an exchange margin rate; margin feasibility is checked separately against Deribit's own number (`exchange_mm_limit`). Reproduce the old fixed −90% model with `crash_min_shock = crash_max_shock = 0.9` (the strategy then barely trades — that was the 2026-12 hard-flaw #1). Details: `docs/design/deep-crash-margin-floor.md` (D-6/D-7).

> `max_mm_pct_calm/volatile` and `pm_divergence_tolerance` are legacy keys.
> Stress = max(span_lite, scenario_shock, delivery_risk_floor).

- **Far-dated long put** hedge → short-put MM discounted by `tail_mm_offset` (default 35%)
- Scenarios and the delivery floor include the perp's PnL: a USD-covered put is not priced as naked
- Sizing bisects the total stress directly (stress is convex in the new contracts); between the new-risk budget and the emergency line only legs that do not increase the worst loss are allowed
- Live: `python run_trade.py --account` shows the exchange `maintenance_margin` and the committed target's stress loss side by side

> In backtests the option `mark_price` is quoted in BTC. Before live orders, respect the Deribit instrument's `contract_size`, minimum order size, and current `mark_price`.

## Contract selection for sells (your habit)

| Market state | What to sell | Premium | Close |
|--------------|--------------|---------|-------|
| **Normal** | Weekly ~7 DTE on the phase's side (call with coin, put with USD) | ≥ 0.01 BTC | Hold to expiry; if ITM at expiry, cash-settle and convert coin ⇄ USD |
| **High volatility** | **Both sides within cover**, daily ≤3D + weekly | ≥ 0.01 BTC | Daily take profit at **≥80%**; weekly goes through Wheel |

In high volatility, sell both sides where cover exists — when Vega lifts, daily premiums are thick, and taking 80% profit is enough to close. "High volatility" is a minority state: IV at the 95th percentile of its 60-day window, an IV jump ≥ 12%, a move ≥ 2.5× the trailing 20-day daily vol, or a realized-vol spike (the old 0.65-rank / 3%-move rules fired on a third of all days).

## Notebook-derived features (options-trading-2024)

Seven sub-strategy modules are integrated by P0–P3 priority — live PM simulate (P0), IV-band sizing and trend trimming (P1), tenor preference and carcass mode (P2), tail roll and drawdown laddering (P3). The authoritative module/trigger table lives in [docs/PROJECT_GUIDE.md § 12](docs/PROJECT_GUIDE.md#12-子策略模块笔记落地).

## Tail rules

- Target: ~60 DTE, ~12Δ far-dated wings on the side chosen above
- Buy when the premium pool ≥ `min_premium_btc`
- **Force hedge on unbounded downside** (naked put / long perp; `force_hedge_on_short_put` keeps its old name), overdrawing the pool up to `tail.max_negative_premium_btc` (default 0 = strict budget; excess is size-reduced or rejected)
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
  iv_rank_window: 60
  volatile_iv_rank: 0.95      # extreme of the 60-day window → high volatility
  volatile_iv_jump: 0.12
  volatile_move_sigmas: 2.5   # |move| ≥ 2.5 × trailing 20-day daily vol

wheel:
  sell_mode: premium
  min_sell_premium_btc: 0.01
  weekly_dte: 7
  daily_max_dte: 3
  volatile_daily_take_profit_pct: 0.80
  put_delta: 0.25
  max_sell_delta: 0.35
  allow_naked_puts: false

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
  option_slippage_ticks: 1.0  # fills at least 1 Deribit tick worse than mark
  perp_funding_rate_8h: 0.0   # the strategy only holds short perps: 0 is conservative

walk_forward:
  param_grid: {}              # e.g. {"wheel.call_delta": [0.15, 0.25]} → chosen on train, scored on test
  objective: sharpe_btc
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

`--execute` is fail-closed: any failure to query account / positions / open orders / instrument specs / target-portfolio PM stops the run. It also refuses to run before `wheel.decision_hour_utc` (default 09:00 UTC, after Deribit's 08:00 delivery), and refuses to settle an expired leg without Deribit's delivery price for *that leg's* expiry date. The pre-trade gate checks two numbers separately: the target's stress loss against the risk budget, and Deribit's simulated maintenance margin against `exchange_mm_limit`. The execution order is close shorts → reduce perp → buy protection legs → increase perp → sell old long legs → open new shorts, and if any risk-reducing step before them is not fully confirmed, the later sell legs do not run; limit orders must reach `filled`, on timeout a cancel is attempted (a cancel that loses the race to a fill is resolved by re-querying the order), and if cancel fails the leg explicitly enters a partial state. Actual positions, target, average fill prices, order IDs, and the cumulative option fill cash flow are stored in `output/live/execution_state.json`; live market data goes to its own cache (`output/live/option_chain.pkl`) and never overwrites the research cache. By default a strategy target is generated only once per UTC date; a process lock prevents concurrent execution or state adoption under the same output directory.

**First run.** Without committed strategy state the system starts from the account's *actual* positions (flat → empty state; after `--adopt-state` → positions are rebuilt into strategy legs/wings/perp) and makes a single-day decision. It never replays history to derive a target. A short perp is adopted as held USD (with a lot priced at the current spot). Positions the strategy cannot represent (a long perp, two long options on the same side, contracts missing from the chain) are rejected instead of being silently closed.

**History.** On the Deribit source, step 1 backfills `data.history_backfill_days` (default 120) of daily delivery prices (price history + settlement prices) and the DVOL index (IV-rank history), so IV rank and trend work from the first live run.

**Emergency cancellation.** Stop scheduled `--execute` runs and wait for any active run to finish. Review the orders listed by `.venv/bin/python run_trade.py --cancel-open-orders --dry-run` before running `.venv/bin/python run_trade.py --cancel-open-orders`. Mainnet cancellation requires typing `MAINNET` in an interactive terminal and rejects `--yes-mainnet`. Each invocation takes its own snapshot. Cancellation covers only options and the perpetual for the configured currency with this strategy's label prefix. It leaves new orders found on recheck for manual review and never closes positions or stops the scheduler. See [launch checklist §6.2](docs/mainnet-launch-checklist.md#62-处置步骤按顺序).

**Primary alert test.** Run `.venv/bin/python run_trade.py --monitor --test-alert` separately and confirm the recipient sees `[TEST]` in the title and message body. This tests only the primary webhook, skips account collection and writes no heartbeat. Adding it to the scheduled `wrap --verify-heartbeat` job would cause heartbeat verification to fail.

**Secondary alert test.** Run each command once in the indicated job environment. Each sends a fixed `[TEST]` message without checking the heartbeat. Add `--json` to inspect each channel's result.

- In the trading host's `wrap` job environment, run `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label wrap-host`.
- In the independent scheduler's `check` job environment, run `.venv/bin/python scripts/check_monitor_heartbeat.py test --env-label check-host`.

A job environment means the PATH and variable source the scheduler actually uses, not an interactive shell. cron defaults to `PATH=/usr/bin:/bin` and launchd to `/usr/bin:/bin:/usr/sbin:/sbin`, so a test that passes in a terminal does not show that the scheduled job can deliver. Give `COT_FALLBACK_ALERT_CMD` an absolute path, and use absolute paths for any program the hook calls. Run `test` once through the same scheduler, or under `env -i` with a minimal PATH and only the job's variable source loaded.

The hook receives `exit_code=0` and `source=test`. Do not filter test messages by `exit_code` or `source`. A hook that silently drops the message and exits 0 can make the test appear to pass. Require exit code 0 on both hosts and have the on-call recipient confirm both `[TEST]` messages, one titled with `[WRAP-HOST]` and the other with `[CHECK-HOST]`.

A title of `[cot][***]` means the label matches a webhook path segment or credential. Rerun with another label and check for that label instead. A title and body reading `webhook URL 异常，详情已隐藏` mean a configured webhook URL cannot be parsed. If `test` returns 0, it is the primary URL (`COT_ALERT_WEBHOOK_URL` or `monitor.webhook_url` in the config directory). If it returns 1, check the primary URL and `COT_FALLBACK_WEBHOOK_URL`. Use `--json` to see `webhook_sent`. Treat either case as a failure and rerun after fixing the URL. If `--fallback-webhook-url` is passed, it replaces `COT_FALLBACK_WEBHOOK_URL` for sending, but an unparseable `COT_FALLBACK_WEBHOOK_URL` left in the environment still produces this title and body, even when `test` returns 0.

**Scheduling (cron, UTC):**

Set `CRYPTO_OPTIONS_CONFIG_DIR` and `CRYPTO_OPTIONS_OUTPUT_DIR` in the job environment and create the output directory's `live/` subdirectory first. Configure an independent destination via `COT_FALLBACK_WEBHOOK_URL` or `COT_FALLBACK_ALERT_CMD` for both the wrapper and the watchdog. Keep secrets out of crontab.

```cron
5 9 * * *    cd /path/to/repo && .venv/bin/python scripts/check_monitor_heartbeat.py wrap --command-timeout 3600 -- .venv/bin/python run_trade.py --execute --yes-mainnet >> "$CRYPTO_OPTIONS_OUTPUT_DIR/live/cron.log" 2>&1
*/15 * * * * cd /path/to/repo && .venv/bin/python scripts/check_monitor_heartbeat.py wrap --verify-heartbeat --expected-network mainnet -- .venv/bin/python run_trade.py --monitor >> "$CRYPTO_OPTIONS_OUTPUT_DIR/live/monitor.log" 2>&1
```

`wrap` forwards nonzero exits to the secondary channel and preserves the exit code. On monitor success, `--verify-heartbeat` checks that this run wrote its own heartbeat. Set the execution timeout above the longest expected run (example 3600 seconds). A timeout kills the child and returns 124. Reconcile orders and positions before any retry.

Allow time for data collection and primary webhook retries when setting `wrap --command-timeout` for monitoring (default 300 seconds). The monitor writes its heartbeat after sending alerts. With a per-attempt timeout of T seconds, three attempts plus 1- and 2-second delays can take about 3T + 3 seconds or longer. If `wrap` terminates the monitor during delivery, the heartbeat stays unchanged.

The secondary webhook also makes up to three attempts with 1 and 2 seconds of backoff. In `wrap`, these attempts run after the child exits and do not count toward `--command-timeout`. If both secondary channels are configured, the command hook runs once after the webhook attempts finish. With a per-attempt timeout of T seconds (`COT_FALLBACK_WEBHOOK_TIMEOUT` or `--webhook-timeout`, default 10), an unreachable webhook delays the hook by about 3T + 3 seconds (about 33 seconds by default) or longer. Primary and secondary webhooks also retry when a request arrives but its response is lost, so the recipient may see the same message two or three times.

Run `check --skip-delivered-exit-alerts` every 15 minutes on an independent scheduler that can still read the heartbeat if the trading host stops. The independent scheduler needs a checkout of the same version with its own `.venv`. Run the commands from the repository root.

On the `check` host, you must pass `--heartbeat-file` or set `COT_MONITOR_HEARTBEAT_FILE` in the scheduled job. Point it to the read-only mount of the trading host's `live/monitor_heartbeat.json`. Omit `--output-dir` when using the environment variable because that flag takes precedence. Do not rely on the local default path, especially if this host has run `--monitor` on testnet. Keep `--expected-network mainnet` to reject a testnet heartbeat. With `--json`, the `heartbeat_path` field shows which file was read.

The check flags missing, invalid or stale heartbeats (over 40 minutes since the last complete assessment by default). Set the threshold with `--max-age-seconds` or `COT_HEARTBEAT_MAX_AGE_SECONDS` (2400 in the example). For a nonzero monitor exit, `check` skips the extra alert only when the heartbeat records `webhook_sent: true`.

The `generic` primary webhook counts a final HTTP status below 400 (or a nonstandard status of 600 or above), after following redirects, as delivery without checking the response body for application errors. Use the final URL. On a 301, 302 or 303 redirect the client resends the request as a GET without the body. If the receiver drops a message or fails to process it, it must return a 4xx or 5xx status. Otherwise the recipient may miss the alert, and `check` will skip it as delivered. The `telegram` and `feishu` channels also check JSON responses for application errors. Even with HTTP 200, `telegram` treats `ok: false` as failure and `feishu` treats a nonzero `code` or `StatusCode` as failure. A response body that is not a JSON object, or lacks these fields, counts as delivered. The channel comes from `monitor.webhook_format` (or `COT_ALERT_WEBHOOK_FORMAT`). With the default `auto`, subdomains of `telegram.org` use `telegram`, hosts ending in `feishu.cn` or `larksuite.com` use `feishu`, and all others use `generic`. Set the format explicitly for Telegram or Feishu behind a proxy or custom domain. The secondary webhook follows the same rules with `COT_FALLBACK_WEBHOOK_FORMAT` or `--fallback-webhook-format`.

The same rule for skipping exit alerts applies to exit code 1 (monitor self-failure). A failed assessment does not advance `last_completed_at`, so repeated failures still produce a stale-heartbeat alert on the first check more than 40 minutes after the last complete assessment. If the heartbeat does not record `webhook_sent: true`, `check` also reports the alert from its independent host, even if `wrap` has already forwarded it. If the output directory contains live files but has no binding marker, `--monitor` adds a binding alert and exits 2 after a successful assessment. If the assessment itself fails in this case, it reports a monitor failure and exits 1 instead. If the binding does not match or cannot be read, it also reports a monitor failure and exits 1. In all three cases, `--monitor` attempts to send the alert only if `monitor.webhook_url` (or `COT_ALERT_WEBHOOK_URL`) is configured. It skips writing the heartbeat either way, so `check` keeps evaluating the previous heartbeat by the rules above: it alerts once that heartbeat is missing or stale, and right away if it records a nonzero exit without `webhook_sent: true`, though that alert repeats the earlier result, not this one. `wrap` still forwards the nonzero exit, but the heartbeat metadata in its alert (`exit`, `updated_at` and primary webhook status) also comes from the previous heartbeat, not from this run.

Use `--freshness-only` for liveness checks only. It relies on `wrap` for secondary forwarding, so if the trading host cannot send any alerts, `check` will miss the risk alert.

```bash
.venv/bin/python scripts/check_monitor_heartbeat.py check --skip-delivered-exit-alerts --heartbeat-file /mnt/live/monitor_heartbeat.json --expected-network mainnet --max-age-seconds 2400
```

**First deployment.** With no local state or live history, missed-decision alerts stay disabled indefinitely. A lock from `--bind-environment` alone does not count. Verify the first scheduled `--execute` succeeded with today's UTC decision date and confirm that the next monitor advances `last_completed_at`. See [launch checklist §5](docs/mainnet-launch-checklist.md#5-监控告警).

Before going live you can rehearse on the simulated exchange (`python -m scripts.sim_exchange`: testnet market data, a locally simulated account, injectable faults; see `scripts/sim_exchange/README.md`).

`--monitor` never trades. It alerts (exit 2) when exchange MM exceeds `exchange_mm_limit`, the stress loss recomputed at the current index price exceeds `emergency_reduce_limit`, local state and exchange positions disagree, the last run ended `partial`, orders are left open, or today's decision has not happened an hour after the decision time. An `--adopt-state` record alone does not count as today's decision. A missing local state also counts as a missed run once live trading has ever run (a live execution lock record or an execution/emergency journal exists); only a first deployment is exempt. Options expiring today are compared at the exact 08:00 UTC settlement time, so a recorded leg missing from the exchange before 08:00 is a mismatch. While an `--execute` run holds the live lock, open orders and position differences are treated as in-flight and only reported; if the lock has been held for more than 30 minutes, that itself is an alert. If the monitor's own data collection fails (account, positions, open orders or state read raises), it exits 1 and sends a sanitized "monitor failed" alert to the configured webhook; a config that cannot load or a process that never starts must be caught by an external heartbeat. What to do about an alert is left to a human.

**Command exit codes**

Both CLIs return 2 for argument parsing errors, including incompatible flags such as `--cancel-open-orders --yes-mainnet`. For valid invocations, interpret the code by command. Check the logs for the cause of a refusal or runtime error (1).

| Command | 0 | 1 | Other codes |
|---|---|---|---|
| `--status`, `--account`, `--chain`, `--plan` | Query or preview completed | Refused or failed | — |
| `--bind-environment` | Directory bound | Confirmation declined or binding failed | — |
| `--adopt-state` | Positions adopted and live history recorded | Refused (e.g. open orders or missing fill evidence) or failed | — |
| `--execute` | Execution confirmed and positions reconciled | Refused, partial or failed. Check fills before retrying | — |
| `--monitor` | Assessment completed without alerts | Monitor failed | 2 = risk alert, regardless of webhook delivery |
| `--monitor --test-alert` | Primary webhook reported success | Webhook missing or send failed | — |
| `--cancel-open-orders --dry-run` | Preview completed, possibly with matches. No cancellations | Unclassifiable orders or preview failed. Review manually | — |
| `--cancel-open-orders` | No matches, or all cancellations confirmed and recheck clean | Manual review required after refusal, unclassified orders, unconfirmed cancellations, residual orders or errors | — |
| `check_monitor_heartbeat.py test` | All configured secondary channels reported success | No channels configured, any failure or `--dry-run-alerts` | 2 = invalid arguments |
| `check --skip-delivered-exit-alerts` | Valid, fresh heartbeat and `webhook_sent: true` recorded for any nonzero exit | Configuration error | 2 = heartbeat or exit alert, regardless of secondary delivery |
| `wrap` | Child succeeded and any requested verification passed | Child returned 1 or wrapper configuration error | Preserves child exit codes. 2 also covers failed heartbeat verification, 124 timeout, 127 launch failure |

Set `CRYPTO_OPTIONS_CONFIG_DIR` to the environment directory. The loader starts with the bundled `config/default.yaml`, then applies `overrides.yaml` and `account.yaml` from that directory, followed by credential and notification environment variables. External copies of `default.yaml` are ignored. Move intentional differences to `overrides.yaml` and check the network setting in `account.yaml`. While such a copy still holds values that differ from the effective configuration, `--execute` and `--adopt-state` refuse to run and print the differing keys (credential and notification values redacted); delete or rename the copy after migrating. Execution logs the sanitized configuration and its SHA256 and warns on changes. Set `CRYPTO_OPTIONS_OUTPUT_DIR` to a writable directory. The output directory's `live/environment.json` records the network, host, currency, and account fingerprint (first 16 hex digits of the SHA-256 of the API client id; no credentials) it is bound to. A fresh directory is bound on the first `--execute` or `--adopt-state`. After that, a configuration that does not match the binding makes `--execute`, `--adopt-state`, `--plan`, `--status`, and `--account` refuse to run, and `--monitor` report a monitor failure (exit 1, no heartbeat written). A directory created before this check existed, holding live files but no binding, must be migrated explicitly with `--bind-environment`, which also tags the live cache with its network. Until then execution and adoption are refused, while read-only commands only warn and the monitor adds a binding alert after a successful assessment (exit 2; exit 1 if the assessment itself fails), writing no heartbeat in either case. Use `--bind-environment` as well after rotating the API key on the same network. A directory bound to another network, host, or currency cannot be rebound; use a separate output directory. An account-level lock in `~/.crypto-options-trader/locks` (override with `CRYPTO_OPTIONS_LOCK_DIR`) keeps two output directories on the same account from running at once. Wheel installations support both `cot` and `python -m run_trade`.

`--plan` computes in memory without writing market or factor files. Execution and adoption check all currencies for positions outside the configured options and perpetual. Pending options or perpetual orders block rebalancing. Monitoring uses the larger stress loss from actual and committed positions and alerts on missing index prices. An unreadable state or a lone `.bak` stops execution and adoption. Preserve both files, reconcile positions and missing fills, then restore the primary file manually. A state file that parses but has invalid fields (for example `actual_positions` is a list, `status` is neither `confirmed` nor `partial`, or the committed strategy cannot be deserialized) is a state-consistency failure instead. `--execute` refuses to trade the strategy and runs only the reduce-only emergency check. `--status`, `--account` and `--adopt-state` refuse and name the fields. `--monitor` alerts. Repair the file by hand, using `.bak` as a reference.

The strategy stage emits `output/substrat/strategy_ledger.csv`, recording strategy actions, premium cashflows, trade intents, risk decisions, and paper fills; Step3's cash summary is based on `premium_cashflow`, with `paper_fill` used only for fill auditing. Under strict risk control, if the stress loss exceeds `emergency_reduce_limit`, short options are force-bought back first, and if that is not enough the perp is cut to the line, buying back any put that loses its USD cover. Research sizing follows the simulated NAV (a `NavTracker` runs the backtest ledger in lockstep with the strategy), so losses shrink later positions exactly as they would live. Backtest outputs include `output/backtest/pnl.csv` and an auditable event ledger `output/backtest/ledger.csv`; the ledger records option trades, option MTM, perp MTM, perp funding, perp rebalance, and NAV snapshots.

> **About results.** Synthetic data (`data.source: synthetic`) is a smoke test: GARCH(1,1) volatility clustering with fat-tailed shocks and jumps (an exact martingale), IV set to the model's own conditional variance forecast so that `vrp = 0` means no edge, an explicit volatility-risk-premium parameter (`vrp`, default 10%), put skew, tick-sized spreads, and a Deribit-like strike grid. The smile is not calibrated to the generator, so OTM pricing edge is unknown. Any edge it shows is an input to the generator, not evidence. Reports show ES 5%/1%, worst day and skew next to Sharpe: for a short-vol strategy read the tail numbers first. A historical bundle's `underlying_close` must be the decision-time index price (08:00 delivery price), not the daily close; loading checks it against the snapshots' `index_price`. The only data that can support a performance claim is historical Deribit option chains (e.g. a Tardis.dev `options_chain` export converted into a `data.historical_path` bundle) run through `run_walk_forward.py --bundle`.

## Inverse Perp

Only `BTC-PERPETUAL` (coin-margined). Internal contracts = `btc × spot / 10`; PnL = `contracts × 10 × (1/P₀ − 1/P₁)` BTC. The Deribit API boundary uses `contracts` for orders; the API-returned USD `size` is divided by `contract_size` before converting back to internal contracts.
