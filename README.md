# hermes-trading

Self-improving paper-trading agent. A Python **worker** (this repo) pulls
market data, takes paper trades, and logs every outcome; **Hermes** (the
desktop agent) is the brain that periodically reflects on the outcomes and
evolves the strategy — changing exactly ONE variable per cycle.

Paper trading only. No orders are ever sent to a broker.

## Current strategy lock (state/goal.yaml)

- **Asset / instrument:** QQQ — single-leg long **options** (calls on long
  signals, puts on short signals); signals computed on the underlying chart
- **Contract selection:** ~2.5% OTM (25-delta proxy — the free feed has no
  greeks), nearest expiry with **≥ 21 DTE** (skips weeklies/0DTE)
- **Risk:** stop at **50% of premium**, TP at 2R (EMA-RTH engine), spend
  **20% of equity** per trade → ~10% risk per trade
- **Paper equity:** $500 (fractional contracts in paper; a real $500 account
  can only buy whole contracts — usually zero or one)
- **Goal:** +10% / 30d, max drawdown 8%, min Sharpe 1.2, reflect every 5
  closed trades, one variable per reflection

## Run locally

    uv run python -m hermes_trading.run             # 24/7 loop (Ctrl+C stops)
    uv run python -m hermes_trading.run --once      # single tick (smoke test)
    uv run python -m hermes_trading.reflect --fallback   # deterministic reflection
    uv run python -m hermes_trading.reflect --hermes     # LLM reflection via `hermes` CLI

## Dashboard (served by the worker)

- **Live:** https://hermes-trading-production-a9660abc.up.railway.app
- Read-only, stdlib HTTP server on the Railway-injected `$PORT`, started
  automatically in persistent mode (not `--once`). Locally: `PORT=8090 uv run python -m hermes_trading.run` → http://localhost:8090
- The page shows data freshness (tick/bar age, LIVE/DELAYED/STALE/DOWN), paper
  equity vs the +10% goal, the score with its three components (return /
  drawdown / Sharpe), trade stats (win rate, avg/total R, profit factor,
  best/worst, avg hold, peak/trough), the open position with its last mark and
  unrealized P&L, the equity curve with a drawdown strip, the reflection log
  (latest entries plus version archive), and the chat panel.
- The chat answers instantly from live state (status, position, trades with R,
  score, performance, drawdown, pace, strategy, risk, reflection, freshness,
  best/worst trade). Unmatched questions queue for the Hermes brain and the
  panel shows how long each has been waiting. Instant answers are labelled
  Instant and brain answers Brain; the chat sits above the closed-trade table.
- A top **at a glance** panel gives the plain-language account, open position,
  strategy, last trade, review state, and data freshness.
- Visual language: a Marriott-inspired editorial treatment — warm cream canvas,
  Caudex display serif, Avenir Next/Helvetica body, gold-bronze accent, 2px
  radii, and restrained navy-tinted shadows. It keeps the dashboard dense and
  glanceable rather than adding a marketing hero.
- JSON API: `/api/status` (heartbeat, freshness, goal, strategy, extended
  stats, score components, equity points, position/mark, reflection log vs
  worker counter, history), `/api/trades` (last 50, oldest → newest, each with
  a computed `r`), `/api/hypotheses` (reflection log), `/api/history`
  (strategy version archive), `/api/chat`. Auto-refreshes every 15s.
- The equity curve starts at the first trade's starting equity (derived from
  the first close: equity_after − pnl), not the current equity.json value.
  Trade R is derived from entry/exit/qty and the 50% premium stop; it is not
  written back into trades.jsonl.
- The dashboard computes "closed since last logged reflection" from
  hypotheses.jsonl and flags it when that disagrees with the worker's
  `trades_since_reflection` counter (a stuck counter shows as review due + a warning
  rather than silently reading 0/5).
- The URL is public to anyone who has it (paper-trading data only, no
  secrets). Remove with `railway domain delete 6223e8f0-91a3-4fe5-9d2c-94fceb1b25dc`.

## Entry engines (state/strategy.yaml → entry.indicator)

- `momentum` — **active** (best of the validated battery): ROC(12) continuation
  with a session-VWAP side filter, 5m bars. QQQ 59d train/test: test avgR +0.27,
  net positive on both splits after costs (`strategy_search.py`)
- `ema_rth` — the verified 9 EMA RTH Pine port (5m bars, 15m EMA filter with
  no lookahead, RTH-anchored VWAP, lunch filter, TV-emulator exit rule).
  Preset: `state/presets/strategy-ema-rth.yaml`. NOTE: rejected out-of-sample
  in the QQQ search (test avgR −0.40) — kept available for the brain to switch back
- `ema_pullback` — 20/50 EMA trend-resume (2nd best, test avgR +0.25)
- `rsi` — runbook v01: RSI(14) < threshold long entry, flat at RSI ≥ 50 (1m bars)

Re-run the battery anytime: `uv run python strategy_search.py --symbol QQQ --days 59`
(train/test split, costs included, honest verdicts — validated = positive avg R
on BOTH splits with ≥ 15 test trades). Cross-check on SPY: it will show which
edges are QQQ-specific.

## State files (state/)

- `goal.yaml` — operator-locked strategy target (scores are computed against this)
- `strategy.yaml` — the live strategy; starts at v01, evolves via reflections
- `history/v{NN}.yaml` — every prior strategy version (never overwritten)
- `trades.jsonl` — one JSON line per closed paper trade; new options
  records include `price_source`/`exit_price_source`, `fill_type`, and
  `real` (the ledger is never rewritten with live data)
- `hypotheses.jsonl` — one JSON line per reflection (what changed and why)
- `position.json`, `equity.json`, `counters.json`, `heartbeat.json` — live worker state

The worker reloads `strategy.yaml` every tick — an edit takes effect within
60 seconds, no restart needed.

## Railway ops

    railway logs --lines 50                  # recent logs
    railway logs --build                    # build logs
    railway run python -m hermes_trading.reflect --fallback   # reflect inside the service
    railway volume files download /strategy.yaml ./s.yaml    # read live state
    railway volume files upload ./s.yaml /strategy.yaml       # write live state

The state lives on a persistent volume (`hermes-trading-volume`, mounted at
`/app/state`), so it survives restarts and redeploys — but a `railway up`
push does NOT update state files on the volume (the volume shadows the
image). Edit live state via `railway run` or `railway volume files upload`.

On first boot in a fresh volume, `run.py` self-heals `goal.yaml` /
`strategy.yaml` from `hermes_trading/defaults/`.

## Honest caveats

- Public.com market data is real-time when `PUBLIC_API_SECRET` is set: option
  quotes/chains and underlying bars come from Public, and the dashboard labels
  them `Public real-time`. With no key, or with
  `MARKET_DATA_SOURCE=yahoo`, the worker falls back to free Yahoo data
  (~15-min delayed). `MARKET_DATA_FALLBACK=0` disables the silent fallback.
- Yahoo data is free and ~15-min delayed; option fills at the bid/ask mid
  are a paper-mode approximation
- Public is a market-data source only. Entries/exits remain paper fills at
  the option mid; the dashboard does not show balances or the API key. Actual
  Public order placement/execution is a separate build and is not implemented.
- The 25-delta target is a moneyness proxy; real delta varies with volatility
- Paper fractional contracts keep risk math exact but overstate what a real
  $500 account can do
- `stop_loss_pct` means % of **premium** in options mode, % of price in
  equity mode (goal.yaml has no `instrument:` key)
- Backtest ≠ live. Not financial advice.

## Public.com market data (optional)

The worker reads `PUBLIC_API_SECRET` (Public -> Account Settings -> Security ->
API). Optionally set `PUBLIC_ACCOUNT_ID` if the account has multiple accounts;
otherwise the first account with options access is used. Set
`MARKET_DATA_SOURCE=yahoo` to force the old path, or `MARKET_DATA_FALLBACK=0`
to fail loudly when Public is configured but unreachable.

Public is used for:

- underlying 5-minute bars (the same WEEK/FIVE_MINUTES historical endpoint),
- exact option quotes for an open position,
- option expirations/chains when selecting a new 2.5% OTM contract.

The Public API is free for personal, non-commercial use; the documented limit
is 10 requests/second per account. The worker ticks every 60 seconds and
caches the bearer token and account ID, so the steady load is one tick, not
one token exchange per tick. Public's historical option bars can reconstruct
historical prices where available, but this worker does not rewrite the
append-only paper ledger with them; paper records stay paper, and the current
mark is labeled by its source.
