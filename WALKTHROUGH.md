# Build Walkthrough — the hermes-trading Agent

**Date:** December 6, 2026 (session ran ~21:00–02:45 ET)
**Operator:** henry emetulu · **Builder:** Hermes Agent (this session)
**Status at close:** live paper-trading agent on Railway, reflection brain on cron, public dashboard, both projects on GitHub

Everything below is what was actually done, in order, with the real numbers.

---

## 1. Where it started: the Pine Script review

You pasted a Pine v6 strategy — "9 EMA RTH Strategy (TP/SL + VWAP + Lunch
Filter)" — 5-minute EMA9 crossover entries filtered by a 15m EMA, VWAP, an
RTH session (09:30–16:00 NY), and a no-trade lunch window, with a 0.50-point
stop and 2:1 take-profit.

**Bugs found (ranked by money impact):**

1. **SL/TP anchored to the signal bar's close, not the fill price.** Pine
   fills entries at the NEXT bar's open, so every gap silently shifted the
   bracket. Fix: reissue `strategy.exit` every bar from
   `strategy.position_avg_price`.
2. **No session-end flatten.** Entries were gated to RTH, but open positions
   were held overnight. Fix: flatten at 16:00.
3. **`ta.vwap` anchors at midnight**, not 09:30 — the "VWAP filter" included
   overnight volume. Fix: manually anchored session VWAP.
4. **No commission/slippage modeled** — with a 0.50-pt stop, one tick is
   10–20% of the risk per side.
5. Minor: the "compiler safety plot" was unnecessary; only BUY shapes were
   drawn; the 15m filter used `lookahead_off` (correct) but the developing
   HTF value still appears on live bars.

A fixed Pine script was delivered alongside the review.

---

## 2. The standalone agent: `~/ema-rth-agent`

A faithful port of the (fixed) strategy as a single stdlib-only Python file,
`ema_agent.py`, with five modes: `demo` (seeded synthetic bars), `backtest`
(Yahoo Finance 5m bars, free, no key), `signal` (one-shot status), `watch`
(live paper loop with persistent state), `csv` (your own bars).

Fidelity details carried over: next-bar-open fills, fill-anchored brackets,
no-lookahead 15m HTF mapping (fully-closed buckets only), 09:30-anchored
VWAP with the day-change clause, RTH session + lunch window, session-open
fill skip, TV emulator same-bar rule, manual US-DST NY-clock fallback for
Python without tzdata.

**Verified results (all modes executed):**
- `demo` — 3,120 synthetic bars, 195 trades, engine verified offline
- `backtest SPY 30d` — 130 trades: **30% win rate, net −$154.50, PF 0.37**
  (the honest headline: a 0.50-pt stop on a $730 symbol is inside 5m noise)

---

## 3. Learning from losses + the win-rate scan

Two modes were added to the agent:

- **`learn`** — mines per-trade features at the signal bar (hour, side, VWAP
  margin, HTF margin, EMA slope, after-loss streak) and accepts a filter
  **only if avg R improves on BOTH the train split (first 60% of bars) and
  the out-of-sample remainder**. On 59d SPY (231 trades): exactly one rule
  survived — **block short entries** (cut the net loss from −$262 to −$103
  at the original exits). The other 23 candidates failed OOS.
- **`scan`** — sweeps 80 SL×TP exit structures with identical entries.

**Fidelity bug found and fixed during this work:** my same-bar rule was
blanket stop-first; TradingView's broker emulator actually infers the
intrabar path from bar color (green = open→low→high→close, red =
open→high→low→close). Corrected everywhere; the skill reference was wrong
on this point and was updated.

**The win-rate math, measured:** max NET win rate ≈ **87.6%** at SL 4.0 /
TP 0.4 (89.3% gross) — and that row loses money (−$171, PF 0.38). A
zero-cost scan proved the entry signal itself has ~zero edge on SPY 5m in
that window. Breakeven WR = 1/(1+TP/SL): TP = SL/10 needs 90.9% wins before
costs just to break even. Win rate is a vanity metric; expectancy is the
scoreboard.

---

## 4. The runbook: `~/hermes-trading` (the main build)

You provided a deployment runbook (worker → Railway → Hermes as the brain).
Adaptations made: Hermes CLI install skipped (you were already inside Hermes
— I'm the brain), Railway's referral-tagged URL replaced with the plain
one, and the scripted Yapper promo dropped.

**Phase 1 — environment:** Windows; git 2.56.1, node 26.12.1 present; uv
missing → installed via the official PowerShell installer (0.13.13), PATH
refreshed in place.

**Phase 2 — strategy lock (your answers):** QQQ · +10% per 30d · max
drawdown 8% · min Sharpe 1.2 · reflect every 5 closed trades · one variable
per reflection → `state/goal.yaml`.

**Phase 3 — the worker** (Python 3.11+, stdlib + the runbook's dependency
set via `uv add ccxt yfinance pyyaml httpx aiofiles numpy pandas rich`):

| File | Role |
|---|---|
| `run.py` | entrypoint; `--asset` override, `--once` smoke mode, self-healing state bootstrap (fresh Railway volume recreates goal/strategy from defaults), refuses non-paper mode |
| `loop.py` | 60s ticks; per-adapter retries ×3 exponential; circuit-breaker after 5 consecutive failures; schema violations halt; reloads strategy.yaml every tick |
| `engines.py` | the signal layer: RSI, the EMA-RTH port, momentum, EMA-pullback (later), shared primitives (NY clock, EMAs, RSI, no-lookahead HTF map, session VWAP, TV-path exits) |
| `reflect.py` | `--fallback` deterministic (one variable, version bump, history archive, hypotheses log) and `--hermes` (LLM via subprocess) |
| `score.py` | composite score in [−1, +1]: return vs target (50%), drawdown vs max (25%), Sharpe vs min (25%), steeply negative below −4% realized |
| `adapters/price.py` | Yahoo intraday bars (equities) or ccxt public OHLCV (crypto tickers) |
| `adapters/options.py` | free Yahoo option chains; pick mode (side → OTM contract) and quote mode (exact expiry/strike/type for managing a position) |
| `adapters/{news,macro,onchain}.py` | context: Yahoo headlines, ^VIX/DXY/10Y snapshot, mempool.space/Glassnode (crypto only) |
| `Dockerfile` | python:3.11-slim + uv; `ENV PAPER_EQUITY_START=500.0` |

All schema-versioned; malformed payloads raise `SchemaError` and halt.

**Mid-build pivot (your correction):** equity $10,000 → **$500**, execution
→ **single-leg long QQQ options**. You chose: **OTM ~25Δ (2.5% moneyness
proxy), ≥21 DTE, stop 50% of premium, TP 2R, spend 20% of equity per trade
→ ~10% risk per trade.** Percent stops, paper fractional contracts, ~15-min
delayed quotes — all documented honestly.

**Verified end-to-end on live chains:** forced entry picked real contract
`QQQ261231C00671000` (Dec 31 expiry, $671 strike, mid $10.735), sizing
exact (0.0932 ct = $100.00 = 20% of $500; SL $5.37 = 10% risk), quote-mode
close through the full trade-logging path.

---

## 5. Railway deployment

- Railway CLI 5.77.2 installed via npm (needed `--allow-scripts=@railway/cli
  --foreground-scripts` — npm blocks postinstall scripts by default)
- `railway login` (browser OAuth) → account henry emetulu
- Project **hermes-trading** created; first `railway up --detach` deployed;
  persistent volume **hermes-trading-volume** attached at `/app/state`
  (containers are otherwise ephemeral)
- Boot line + heartbeats verified in `railway logs`

**Key v5 CLI discovery:** `railway run` now executes LOCALLY with the
service's env — not in the container. The pattern for touching volume state
is **pull → run → push**: `railway volume files download` / `upload
--overwrite` (SSH-key gated — registered `~/.ssh/id_ed25519` via
`railway ssh keys add`). Also: the volume SHADOWS the image's `state/`, so
`railway up` pushes never update live state — only volume file ops do.

**First reflection cycle:** ran the deterministic fallback via pull-run-push
with zero closed trades — it correctly **refused to change a variable with
no evidence** (v01→v02 bumps happen only after real trades). Three state
files opened locally for you per the runbook.

---

## 6. The brain: cron reflection loop

Instead of pasting a briefing into a separate Hermes CLI (runbook Phase 6/7),
I took the briefing directly and armed a cron job:

- **Job `cefdd18e9f1e` — "hermes-trading brain"**: `*/30 9-16 * * 1-5`
  America/New_York (every 30 min, 09:00–16:59 ET, Mon–Fri), workdir
  `~/hermes-trading`, terminal toolset only, delivers to your Desktop Inbox
- **Monitor-gated** for near-zero cost: a deterministic script
  (`~/AppData/Local/hermes/scripts/hermes_trading_monitor.py`) pulls the
  heartbeat each tick and prints `due=…|closed=…|pos=…|eq=…` — identical
  output suppresses the LLM entirely; the agent wakes only when a trade
  closes, a position changes, a reflection comes due, or the worker goes
  unreachable
- On wake: trade reports in 1–2 lines; when due: full cycle — pull state,
  score via `hermes_trading.score`, reason, change **exactly one variable**
  from an allowlist, bump version, archive to `state/history/v{NN}.yaml`,
  append the hypothesis, push back. No restarts (the worker reloads
  strategy.yaml every tick)
- One-shot test fire verified the whole pipeline (monitor → agent → inbox)

---

## 7. The strategy search (your "find me the best strategy" ask)

`strategy_search.py` — 12 families in one stdlib harness (your EMA-cross ×3,
RSI(14)/RSI(2) reversion, ORB 15/30m, VWAP reclaim, ROC momentum, ROC
reversion, Bollinger 20/2.2, EMA 20/50 pullback), all under the verified
engine semantics (RTH, no-lunch, next-bar fills, fill-anchored brackets,
TV-path same-bar rule, day-close flatten, 2 bps/side + slippage, 10%
sizing), split 60/40 on a day boundary.

**QQQ 59d results (train / test):**

| Family | Train avgR | Test avgR | Test net | Verdict |
|---|---|---|---|---|
| **momentum12 + VWAP** | +0.12 | **+0.27** | **+$217** | **VALIDATED** |
| ema_pullback 20/50 | +0.07 | +0.25 | +$130 | validated |
| rsi2 reversion | +0.02 | +0.04 | −$16 | fees eat it |
| **your ema9_cross (full)** | +0.16 | **−0.40** | −$339 | rejected OOS |

SPY cross-check: nearly everything fails — the momentum edge is
QQQ-specific. Honest caveats stated: 49 test trades over 59 days is
suggestive (~2σ from zero), not proven.

**Shipped:** momentum ported into `engines.py` (params in strategy.yaml:
lookback 12, roc 0.4%, VWAP-side filter), wired into both execution paths
with new-bar gating (prevents 60s-tick re-entry churn) and a universal
session-flat guard, made the **active engine** (v01), worker **redeployed**
(code changes need `railway up`, not just state upload — caught by the
heartbeat showing `interval: 1m` with the old image), heartbeat confirmed
`momentum | 5m`, and the brain's allowlist extended (engine switching
counts as the one variable).

---

## 8. GitHub

- `gh` CLI 2.106.1 installed (winget)
- Account: yours (signup was your step); auth via the OAuth **device flow**
  (`EC94-472F` → github.com/login/device) — logged in as **henrimety**
- Created and pushed (verified via API):
  - **henrimety/hermes-trading** (private) — the full worker + search + state
  - **henrimety/ema-rth-agent** (private) — the Pine port + learned filters
- `.env` excluded by .gitignore — no secrets in either repo

---

## 9. The dashboard (website)

`hermes_trading/web.py` — read-only dashboard **served by the worker
itself** (stdlib `ThreadingHTTPServer` on Railway's injected `$PORT`, daemon
thread; the data is already on the volume):

- **Live:** https://hermes-trading-production-a9660abc.up.railway.app
- Page: paper equity + goal-progress bar, score vs goal with components,
  open position (contract, entry, SL/TP), strategy in force, equity-curve
  sparkline, reflection loop counter + hypotheses, recent-trades table;
  auto-refresh 15s; dark theme; no external assets
- API: `/api/status`, `/api/trades`, `/api/hypotheses`, `/api/history`
- A real bug was caught in local testing (dict `.encode()` on the 404 path
  dropped connections) and fixed before deploy; all endpoints verified from
  the public URL including clean 404s
- Public URL (paper data only, no secrets) — removable with
  `railway domain delete 6223e8f0-91a3-4fe5-9d2c-94fceb1b25dc`

---

## Artifacts map

| Where | What |
|---|---|
| `~/hermes-trading/` | worker repo (also on GitHub: henrimety/hermes-trading) |
| `~/hermes-trading/state/` | goal.yaml, strategy.yaml (momentum v01), trades.jsonl, hypotheses.jsonl, history/, presets/, equity/position/counters/heartbeat |
| `~/ema-rth-agent/` | standalone Pine port + learn/scan modes (GitHub: henrimety/ema-rth-agent) |
| `~/hermes-trading-config/` | copies of the three reflection-cycle files (runbook Phase 5) |
| Railway | project `hermes-trading`, service `04e77fb6`, volume `50e3d240` at /app/state, public domain above |
| Hermes cron | job `cefdd18e9f1e` "hermes-trading brain" + monitor script in `~/AppData/Local/hermes/scripts/` |
| Skills updated | `pine-strategy-agents` (TV path-rule correction, win-rate/learn/search recipes in `references/`) |

## Operating commands

```bash
cd ~/hermes-trading
uv run python -m hermes_trading.run --once          # local smoke tick
uv run python strategy_search.py --symbol QQQ       # re-run the battery
railway logs --lines 50 --service 04e77fb6-c475-457e-8688-f5523f547976
railway volume files --volume 50e3d240-064d-44c8-bc99-754e7fea4726 \
  download /strategy.yaml state/strategy.yaml --overwrite
railway up --detach --service 04e77fb6-c475-457e-8688-f5523f547976   # code changes only
git add -A && git commit -m "update" && git push     # to GitHub
```

## Honest caveats going forward

- **No broker, paper only** — no real orders anywhere; live mode refuses to
  start and has no execution code
- Free data is ~15-min delayed; option fills at the mid are approximations;
  the 25Δ target is a moneyness proxy (no greeks on free feeds)
- Paper fractional contracts keep the risk math exact but overstate what a
  real $500 account can do (whole contracts only — one ATM QQQ call costs
  more than the account)
- The momentum edge is one QQQ-specific backtest on 49 test trades; the
  reflection loop exists precisely to falsify it — trust the score, not the
  win rate
- 59 days is the free 5m data limit; conclusions are regime-dependent
