"""Trading engines.

rsi      - the runbook's default v01 strategy: RSI(14) oversold long entry,
           flat when RSI recovers above 50, percent stop-loss.

ema_rth  - faithful port of the verified 9 EMA RTH strategy agent
           (~/ema-rth-agent/ema_agent.py): 5-minute bars, close crossing the
           9 EMA, filtered by the 15m 9 EMA (fully-closed buckets only - no
           lookahead, no repaint) and RTH-anchored session VWAP, RTH
           09:30-16:00 America/New_York Mon-Fri with a no-trade lunch window
           (11:30-13:00), stop/target bracket from the ACTUAL fill price,
           TradingView broker-emulator intrabar path rule (green bars dip
           first, red bars rip first), flatten at session end.

           Difference from the original: stops are expressed in PERCENT
           (worker convention: stop_loss_pct) instead of points.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _NY = ZoneInfo("America/New_York")
except Exception:  # bare Windows Python without tzdata
    _NY = None

BAR_SEC = 300                      # 5-minute bars
RTH_START_MIN, RTH_END_MIN = 570, 960     # 09:30 .. 16:00 NY
LUNCH_START_MIN, LUNCH_END_MIN = 690, 780 # 11:30 .. 13:00 NY
RSI_EXIT = 50.0                    # RSI engine: flat when RSI recovers above this

# ---------------------------------------------------------------------------
# New York time (zoneinfo if available, else built-in US DST rules)
# ---------------------------------------------------------------------------


def _nth_sunday_utc(year, month, n, hour):
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    days = (6 - first.weekday()) % 7
    return (first + timedelta(days=days + 7 * (n - 1))).replace(hour=hour)


def to_ny(ts):
    dt = datetime.fromtimestamp(ts, timezone.utc)
    if _NY is not None:
        return dt.astimezone(_NY)
    dst = _nth_sunday_utc(dt.year, 3, 2, 7) <= dt < _nth_sunday_utc(dt.year, 11, 1, 6)
    return dt.astimezone(timezone(timedelta(seconds=4 * 3600 if dst else 5 * 3600)))

# ---------------------------------------------------------------------------
# Shared indicator math (pure functions over dict bars)
# ---------------------------------------------------------------------------


def ema_series(vals, length):
    out = [None] * len(vals)
    if not vals:
        return out
    a = 2.0 / (length + 1)
    e = vals[0]
    out[0] = e
    for i in range(1, len(vals)):
        e = a * vals[i] + (1.0 - a) * e
        out[i] = e
    return out


def rsi_series(closes, length=14):
    """Wilder RSI. Returns a list aligned with closes (None during warmup)."""
    n = len(closes)
    out = [None] * n
    if n < length + 1:
        return out
    gains = losses = 0.0
    for i in range(1, length + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    ag, al = gains / length, losses / length
    out[length] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(length + 1, n):
        d = closes[i] - closes[i - 1]
        ag = (ag * (length - 1) + max(d, 0.0)) / length
        al = (al * (length - 1) + max(-d, 0.0)) / length
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def htf_ema_map(bars, htf_len, bucket_sec=900):
    """15m EMA mapped onto 5m bars using only FULLY CLOSED 15m buckets
    (replicates request.security lookahead_off without repaint)."""
    buckets = {}
    for b in bars:
        k = b["ts"] // bucket_sec
        e = buckets.get(k)
        if e is None:
            buckets[k] = [b["high"], b["low"], b["close"]]
        else:
            e[0] = max(e[0], b["high"])
            e[1] = min(e[1], b["low"])
            e[2] = b["close"]
    keys = sorted(buckets)
    ema15 = ema_series([buckets[k][2] for k in keys], htf_len)
    out = []
    j = 0
    for b in bars:
        while j < len(keys) and (keys[j] + 1) * bucket_sec <= b["ts"] + BAR_SEC:
            j += 1
        out.append(ema15[j - 1] if j > 0 else None)
    return out


def vwap_series(bars, anchor="rth"):
    """VWAP. anchor='rth' resets at the 09:30 session open (incl. the
    day-change clause that matters for RTH-only data); 'day' mimics ta.vwap."""
    out = []
    cpv = cv = 0.0
    anchored = False
    prev_rth = False
    prev_day = None
    for b in bars:
        ny = to_ny(b["ts"])
        day = ny.date()
        m = ny.hour * 60 + ny.minute
        rth = ny.weekday() < 5 and RTH_START_MIN <= m < RTH_END_MIN
        if anchor == "rth":
            new_anchor = rth and (not prev_rth or day != prev_day)
        else:
            new_anchor = day != prev_day
        hlc3 = (b["high"] + b["low"] + b["close"]) / 3.0
        if new_anchor:
            cpv, cv = hlc3 * b["volume"], b["volume"]
            anchored = True
        elif anchored:
            cpv += hlc3 * b["volume"]
            cv += b["volume"]
        out.append(cpv / cv if cv > 0 else None)
        prev_rth, prev_day = rth, day
    return out

# ---------------------------------------------------------------------------
# RSI engine (runbook v01)
# ---------------------------------------------------------------------------


def rsi_entry_signal(closes, strategy):
    """Long when RSI(14) < entry.threshold; short only if direction allows
    and RSI > 100 - threshold. Returns 'long' | 'short' | None."""
    rs = rsi_series(closes)
    r = rs[-1] if rs else None
    if r is None:
        return None
    threshold = float(strategy.get("entry", {}).get("threshold", 30))
    direction = strategy.get("entry", {}).get("direction", "long")
    if r < threshold and direction in ("long", "both"):
        return "long"
    if r > 100.0 - threshold and direction in ("short", "both"):
        return "short"
    return None


def rsi_exit_signal(closes):
    """Flat when RSI recovers past the midline."""
    rs = rsi_series(closes)
    r = rs[-1] if rs else None
    return r is not None and r >= RSI_EXIT

# ---------------------------------------------------------------------------
# EMA-RTH engine (port of the verified ema_agent.py)
# ---------------------------------------------------------------------------


def ema_rth_analyze(bars, cfg=None):
    """Per-bar condition arrays for the EMA-RTH strategy.

    cfg keys (defaults match the original Pine inputs):
      ema_len=9, htf_len=9, use_htf=True, use_vwap=True,
      vwap_anchor='rth', no_lunch=True, direction='both'
    """
    cfg = cfg or {}
    ema_len = int(cfg.get("ema_len", 9))
    htf_len = int(cfg.get("htf_len", 9))
    use_htf = bool(cfg.get("use_htf", True))
    use_vwap = bool(cfg.get("use_vwap", True))
    no_lunch = bool(cfg.get("no_lunch", True))
    direction = cfg.get("direction", "both")

    n = len(bars)
    closes = [b["close"] for b in bars]
    ema9 = ema_series(closes, ema_len)
    htf = htf_ema_map(bars, htf_len)
    vwap = vwap_series(bars, cfg.get("vwap_anchor", "rth"))

    in_rth = [False] * n
    in_lunch = [False] * n
    rth_open = [False] * n
    allow = [False] * n
    buy = [False] * n
    sell = [False] * n
    long_c = [False] * n
    short_c = [False] * n

    prev_rth = False
    prev_day = None
    for i, b in enumerate(bars):
        ny = to_ny(b["ts"])
        day = ny.date()
        m = ny.hour * 60 + ny.minute
        rth = ny.weekday() < 5 and RTH_START_MIN <= m < RTH_END_MIN
        in_rth[i] = rth
        in_lunch[i] = LUNCH_START_MIN <= m < LUNCH_END_MIN
        rth_open[i] = rth and (i == 0 or not prev_rth or day != prev_day)
        allow[i] = rth and not (no_lunch and in_lunch[i])
        prev_rth, prev_day = rth, day
        if i > 0:
            buy[i] = closes[i] > ema9[i] and closes[i - 1] <= ema9[i - 1]
            sell[i] = closes[i] < ema9[i] and closes[i - 1] >= ema9[i - 1]

    for i in range(n):
        if not allow[i]:
            continue
        h, v = htf[i], vwap[i]
        if buy[i] and direction in ("long", "both"):
            ok_h = (not use_htf) or (h is not None and closes[i] > h)
            ok_v = (not use_vwap) or (v is not None and closes[i] > v)
            long_c[i] = ok_h and ok_v
        elif sell[i] and direction in ("short", "both"):
            ok_h = (not use_htf) or (h is not None and closes[i] < h)
            ok_v = (not use_vwap) or (v is not None and closes[i] < v)
            short_c[i] = ok_h and ok_v

    return {
        "in_rth": in_rth, "in_lunch": in_lunch, "rth_open": rth_open,
        "allow": allow, "buy": buy, "sell": sell,
        "long_cond": long_c, "short_cond": short_c,
        "ema9": ema9, "htf": htf, "vwap": vwap,
    }


def tv_path_exit(side, bar, stop_px, limit_px):
    """Which bracket level would the TradingView broker emulator hit first
    on this bar? Returns 'stop' | 'target' | None. Green bars (close >= open)
    move open->low->high->close (dip first); red bars rip first."""
    green = bar["close"] >= bar["open"]
    if side == "long":
        stop_hit = bar["low"] <= stop_px
        target_hit = bar["high"] >= limit_px
        if stop_hit and target_hit:
            return "stop" if green else "target"
        if stop_hit:
            return "stop"
        if target_hit:
            return "target"
    else:
        stop_hit = bar["high"] >= stop_px
        target_hit = bar["low"] <= limit_px
        if stop_hit and target_hit:
            return "stop" if not green else "target"
        if stop_hit:
            return "stop"
        if target_hit:
            return "target"
    return None


# ---------------------------------------------------------------------------
# Momentum + EMA-pullback engines (best validated families from
# strategy_search.py on QQQ 5m, train/test split, after costs)
# ---------------------------------------------------------------------------


def roc_series(vals, lookback):
    out = [None] * len(vals)
    for i in range(lookback, len(vals)):
        if vals[i - lookback]:
            out[i] = 100.0 * (vals[i] / vals[i - lookback] - 1.0)
    return out


def _bar_allow(bar, no_lunch=True):
    ny = to_ny(bar["ts"])
    m = ny.hour * 60 + ny.minute
    rth = ny.weekday() < 5 and RTH_START_MIN <= m < RTH_END_MIN
    lunch = LUNCH_START_MIN <= m < LUNCH_END_MIN
    return rth and not (no_lunch and lunch)


def session_flat(bars):
    """True when the newest closed bar is out of RTH or is the first bar of
    its session - i.e. any open position carried overnight must be closed."""
    if not bars:
        return False
    last = bars[-1]
    ny = to_ny(last["ts"])
    m = ny.hour * 60 + ny.minute
    in_rth = ny.weekday() < 5 and RTH_START_MIN <= m < RTH_END_MIN
    first_of_day = len(bars) >= 2 and to_ny(bars[-2]["ts"]).date() != ny.date()
    return (not in_rth) or first_of_day or len(bars) < 2


def momentum_signal(bars, strategy):
    """ROC continuation with a VWAP-side filter. Validated best on QQQ 5m
    (test avgR +0.27, net positive on both splits). Params: momentum.lookback
    (12), momentum.roc_pct (0.4), momentum.use_vwap (true), momentum.no_lunch."""
    cfg = strategy.get("momentum") or {}
    lookback = int(cfg.get("lookback", 12))
    thr = float(cfg.get("roc_pct", 0.4))
    use_vwap = bool(cfg.get("use_vwap", True))
    if not _bar_allow(bars[-1], bool(cfg.get("no_lunch", True))):
        return None
    closes = [b["close"] for b in bars]
    roc = roc_series(closes, lookback)
    r = roc[-1]
    if r is None:
        return None
    if use_vwap:
        v = vwap_series(bars, "rth")[-1]
        if v is None:
            return None
        if r > thr and closes[-1] > v:
            return "long"
        if r < -thr and closes[-1] < v:
            return "short"
        return None
    if r > thr:
        return "long"
    if r < -thr:
        return "short"
    return None


def ema_pullback_signal(bars, strategy):
    """Trend resume: price above the 50 EMA and crossing back over the 20
    EMA (dip recovery in an uptrend; mirror for shorts). Validated second
    on QQQ 5m (test avgR +0.25)."""
    cfg = strategy.get("ema_pullback") or {}
    if not _bar_allow(bars[-1], bool(cfg.get("no_lunch", True))):
        return None
    closes = [b["close"] for b in bars]
    ema20 = ema_series(closes, int(cfg.get("ema_fast", 20)))
    ema50 = ema_series(closes, int(cfg.get("ema_slow", 50)))
    i = len(bars) - 1
    if i < 1 or ema50[i] is None or ema20[i - 1] is None:
        return None
    up20 = closes[i] > ema20[i] and closes[i - 1] <= ema20[i - 1]
    dn20 = closes[i] < ema20[i] and closes[i - 1] >= ema20[i - 1]
    if up20 and closes[i] > ema50[i]:
        return "long"
    if dn20 and closes[i] < ema50[i]:
        return "short"
    return None


def entry_signal(bars, strategy):
    """Dispatcher by strategy.entry.indicator for bar-close engines.
    RSI is handled separately in the loop (1m bars, tick-level exits)."""
    indicator = (strategy.get("entry") or {}).get("indicator", "rsi")
    sig = None
    if indicator == "momentum":
        sig = momentum_signal(bars, strategy)
    elif indicator == "ema_pullback":
        sig = ema_pullback_signal(bars, strategy)
    if sig is None:
        return None
    direction = (strategy.get("entry") or {}).get("direction", "both")
    if sig == "long" and direction not in ("long", "both"):
        return None
    if sig == "short" and direction not in ("short", "both"):
        return None
    return sig
