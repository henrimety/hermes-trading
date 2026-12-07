"""Strategy search: run a battery of entry families on real 5m bars with
costs, split train/test, and report honestly.

Ranking rule (validated): avg R > 0 on BOTH the train split (first ~60% of
days) and the out-of-sample test split (remaining ~40%), with >= 15 test
trades. Anything that only works in-sample is called out as overfit.

Shared harness (ported from the verified ~/ema-rth-agent engine):
  RTH 09:30-16:00 NY bars, no-lunch entries, signals confirm at bar close,
  market fills at the NEXT bar open, stop/TP anchored to the actual fill
  price, TradingView broker-emulator same-bar path rule (green dips first),
  flatten at day close, commission 2 bps/side + 0.01 pts slippage,
  10% of a $25k paper equity per trade.

Usage: uv run python strategy_search.py --symbol QQQ --days 59
"""

from __future__ import annotations

import argparse
import json
import math
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _NY = ZoneInfo("America/New_York")
except Exception:
    _NY = None

BAR_SEC = 300
COMMISSION_BPS = 2.0
SLIPPAGE_PTS = 0.01
EQUITY0 = 25000.0
SIZE_PCT = 10.0

# ---------------------------------------------------------------------------
# NY clock + data (ported from ema_agent.py)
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


def fetch_yahoo_5m(symbol, days=59):
    days = max(1, min(int(days), 59))
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol)
           + f"?interval=5m&range={days}d&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (strategy-search)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    res = data["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = []
    for t, o, h, l, c, v in zip(res.get("timestamp") or [],
                                q["open"], q["high"], q["low"], q["close"], q["volume"]):
        if None in (o, h, l, c):
            continue
        bars.append({"ts": int(t), "open": float(o), "high": float(h),
                     "low": float(l), "close": float(c), "volume": float(v or 0.0)})
    return bars


# ---------------------------------------------------------------------------
# Indicators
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
    n = len(closes)
    out = [None] * n
    if n < length + 1:
        return out
    g = l = 0.0
    for i in range(1, length + 1):
        d = closes[i] - closes[i - 1]
        g += max(d, 0.0)
        l += max(-d, 0.0)
    ag, al = g / length, l / length
    out[length] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(length + 1, n):
        d = closes[i] - closes[i - 1]
        ag = (ag * (length - 1) + max(d, 0.0)) / length
        al = (al * (length - 1) + max(-d, 0.0)) / length
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def htf_ema_map(bars, htf_len, bucket_sec=900):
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
    out, j = [], 0
    for b in bars:
        while j < len(keys) and (keys[j] + 1) * bucket_sec <= b["ts"] + BAR_SEC:
            j += 1
        out.append(ema15[j - 1] if j > 0 else None)
    return out


def vwap_series(bars, anchor="rth"):
    out, cpv, cv = [], 0.0, 0.0
    anchored = False
    prev_rth, prev_day = False, None
    for b in bars:
        ny = to_ny(b["ts"])
        day, m = ny.date(), ny.hour * 60 + ny.minute
        rth = ny.weekday() < 5 and 570 <= m < 960
        new = (rth and (not prev_rth or day != prev_day)) if anchor == "rth" else day != prev_day
        hlc3 = (b["high"] + b["low"] + b["close"]) / 3.0
        if new:
            cpv, cv, anchored = hlc3 * b["volume"], b["volume"], True
        elif anchored:
            cpv += hlc3 * b["volume"]
            cv += b["volume"]
        out.append(cpv / cv if cv > 0 else None)
        prev_rth, prev_day = rth, day
    return out


def rolling_mean_std(vals, n):
    mean, std = [None] * len(vals), [None] * len(vals)
    for i in range(n - 1, len(vals)):
        window = vals[i - n + 1: i + 1]
        m = sum(window) / n
        mean[i] = m
        var = sum((x - m) ** 2 for x in window) / n
        std[i] = math.sqrt(var)
    return mean, std


def roc_series(vals, lookback):
    out = [None] * len(vals)
    for i in range(lookback, len(vals)):
        if vals[i - lookback]:
            out[i] = 100.0 * (vals[i] / vals[i - lookback] - 1.0)
    return out


def tv_path_exit(side, bar, stop_px, limit_px):
    green = bar["close"] >= bar["open"]
    if side == "long":
        s, t = bar["low"] <= stop_px, bar["high"] >= limit_px
        if s and t:
            return "stop" if green else "target"
        return "stop" if s else ("target" if t else None)
    s, t = bar["high"] >= stop_px, bar["low"] <= limit_px
    if s and t:
        return "stop" if not green else "target"
    return "stop" if s else ("target" if t else None)

# ---------------------------------------------------------------------------
# Families -> {name, long, short, exit_long, exit_short, stop_pct, tp_pct}
# ---------------------------------------------------------------------------


def session_masks(bars):
    n = len(bars)
    allow, rth_open = [False] * n, [False] * n
    prev_day, prev_rth = None, False
    for i, b in enumerate(bars):
        ny = to_ny(b["ts"])
        day, m = ny.date(), ny.hour * 60 + ny.minute
        rth = ny.weekday() < 5 and 570 <= m < 960
        lunch = 690 <= m < 780
        allow[i] = rth and not lunch
        rth_open[i] = rth and (i == 0 or day != prev_day or not prev_rth)
        prev_day, prev_rth = day, rth
    return allow, rth_open


def fam_ema_cross(bars, filters, direction):
    closes = [b["close"] for b in bars]
    ema9 = ema_series(closes, 9)
    htf, vwap = htf_ema_map(bars, 9), vwap_series(bars, "rth")
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    for i in range(1, n):
        buy = closes[i] > ema9[i] and closes[i - 1] <= ema9[i - 1]
        sell = closes[i] < ema9[i] and closes[i - 1] >= ema9[i - 1]
        if not allow[i]:
            continue
        if buy and direction in ("long", "both"):
            ok = (not filters) or (htf[i] is not None and closes[i] > htf[i]
                                   and vwap[i] is not None and closes[i] > vwap[i])
            long_c[i] = ok
        elif sell and direction in ("short", "both"):
            ok = (not filters) or (htf[i] is not None and closes[i] < htf[i]
                                   and vwap[i] is not None and closes[i] < vwap[i])
            short_c[i] = ok
    return {"name": f"ema9_cross({'full' if filters else 'nofilter'},{direction})",
            "long": long_c, "short": short_c, "exit_long": None, "exit_short": None,
            "stop_pct": 0.60, "tp_pct": 1.20}


def fam_rsi(bars, length, buy_below, exit_above, tag):
    closes = [b["close"] for b in bars]
    rs = rsi_series(closes, length)
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    ex_l, ex_s = [False] * n, [False] * n
    for i in range(1, n):
        r = rs[i]
        if r is None or not allow[i]:
            continue
        if r < buy_below:
            long_c[i] = True
        if r > 100 - buy_below:
            short_c[i] = True
        if r > exit_above:
            ex_l[i] = True
        if r < 100 - exit_above:
            ex_s[i] = True
    return {"name": f"rsi{tag}_rev", "long": long_c, "short": short_c,
            "exit_long": ex_l, "exit_short": ex_s, "stop_pct": 1.00, "tp_pct": None}


def fam_orb(bars, open_minutes=30):
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    day = None
    hi = lo = None
    traded_long = traded_short = False
    open_end_min = 570 + open_minutes
    for i, b in enumerate(bars):
        ny = to_ny(b["ts"])
        d = ny.date()
        if d != day:
            day, hi, lo = d, None, None
            traded_long = traded_short = False
        m = ny.hour * 60 + ny.minute
        if m < open_end_min:
            hi = b["high"] if hi is None else max(hi, b["high"])
            lo = b["low"] if lo is None else min(lo, b["low"])
            continue
        if not allow[i] or hi is None:
            continue
        if not traded_long and b["close"] > hi:
            long_c[i] = True
            traded_long = True
        elif not traded_short and b["close"] < lo:
            short_c[i] = True
            traded_short = True
    return {"name": f"orb{open_minutes}", "long": long_c, "short": short_c,
            "exit_long": None, "exit_short": None, "stop_pct": 0.60, "tp_pct": 1.20}


def fam_vwap_reclaim(bars, below_bars=3):
    closes = [b["close"] for b in bars]
    vwap = vwap_series(bars, "rth")
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    for i in range(below_bars + 1, n):
        if not allow[i] or vwap[i] is None:
            continue
        was_below = all(closes[j] < vwap[j] for j in range(i - below_bars, i))
        was_above = all(closes[j] > vwap[j] for j in range(i - below_bars, i))
        if was_below and closes[i] > vwap[i]:
            long_c[i] = True
        elif was_above and closes[i] < vwap[i]:
            short_c[i] = True
    return {"name": f"vwap_reclaim{below_bars}", "long": long_c, "short": short_c,
            "exit_long": None, "exit_short": None, "stop_pct": 0.75, "tp_pct": 1.50}


def fam_momentum(bars, lookback=12, roc_pct=0.4):
    closes = [b["close"] for b in bars]
    roc = roc_series(closes, lookback)
    vwap = vwap_series(bars, "rth")
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    for i in range(1, n):
        if not allow[i] or roc[i] is None or vwap[i] is None:
            continue
        if roc[i] > roc_pct and closes[i] > vwap[i]:
            long_c[i] = True
        elif roc[i] < -roc_pct and closes[i] < vwap[i]:
            short_c[i] = True
    return {"name": f"momentum{lookback}_{roc_pct:g}", "long": long_c, "short": short_c,
            "exit_long": None, "exit_short": None, "stop_pct": 0.80, "tp_pct": 1.60}


def fam_reversion(bars, lookback=12, drop_pct=0.6):
    closes = [b["close"] for b in bars]
    roc = roc_series(closes, lookback)
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    for i in range(1, n):
        if not allow[i] or roc[i] is None:
            continue
        if roc[i] < -drop_pct:
            long_c[i] = True
        elif roc[i] > drop_pct:
            short_c[i] = True
    return {"name": f"rev{lookback}_{drop_pct:g}", "long": long_c, "short": short_c,
            "exit_long": None, "exit_short": None, "stop_pct": 0.80, "tp_pct": 1.60}


def fam_bollinger(bars, n_len=20, k=2.2):
    closes = [b["close"] for b in bars]
    mean, std = rolling_mean_std(closes, n_len)
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    ex_l, ex_s = [False] * n, [False] * n
    for i in range(1, n):
        if not allow[i] or mean[i] is None or std[i] is None:
            continue
        if closes[i] < mean[i] - k * std[i]:
            long_c[i] = True
        if closes[i] > mean[i] + k * std[i]:
            short_c[i] = True
        if closes[i] > mean[i]:
            ex_l[i] = True
        if closes[i] < mean[i]:
            ex_s[i] = True
    return {"name": f"boll{n_len}_{k:g}", "long": long_c, "short": short_c,
            "exit_long": ex_l, "exit_short": ex_s, "stop_pct": 1.20, "tp_pct": None}


def fam_ema_pullback(bars):
    closes = [b["close"] for b in bars]
    ema20, ema50 = ema_series(closes, 20), ema_series(closes, 50)
    allow, _ = session_masks(bars)
    n = len(bars)
    long_c, short_c = [False] * n, [False] * n
    for i in range(1, n):
        if not allow[i] or ema50[i] is None:
            continue
        up20 = closes[i] > ema20[i] and closes[i - 1] <= ema20[i - 1]
        dn20 = closes[i] < ema20[i] and closes[i - 1] >= ema20[i - 1]
        if up20 and closes[i] > ema50[i]:
            long_c[i] = True
        elif dn20 and closes[i] < ema50[i]:
            short_c[i] = True
    return {"name": "ema_pullback", "long": long_c, "short": short_c,
            "exit_long": None, "exit_short": None, "stop_pct": 0.80, "tp_pct": 1.60}

# ---------------------------------------------------------------------------
# Backtest harness
# ---------------------------------------------------------------------------


def simulate(bars, cfg, allow, rth_open):
    n = len(bars)
    stop_frac = cfg["stop_pct"] / 100.0
    tp_frac = cfg["tp_pct"] / 100.0 if cfg["tp_pct"] else None
    pending, pos = None, None
    equity, trades = EQUITY0, []
    for i in range(n):
        b = bars[i]
        if pending is not None and pos is None:
            side = pending
            pending = None
            if not rth_open[i]:
                fill = b["open"] + (SLIPPAGE_PTS if side == "long" else -SLIPPAGE_PTS)
                qty = equity * SIZE_PCT / 100.0 / fill
                stop_px = fill * (1 - stop_frac) if side == "long" else fill * (1 + stop_frac)
                limit_px = None
                if tp_frac:
                    limit_px = fill * (1 + tp_frac) if side == "long" else fill * (1 - tp_frac)
                pos = {"side": side, "entry": fill, "qty": qty, "stop": stop_px,
                       "limit": limit_px, "eq0": equity,
                       "fee0": fill * qty * COMMISSION_BPS / 10000.0}
        if pos is not None:
            p = pos
            if rth_open[i]:
                px = b["open"] - (SLIPPAGE_PTS if p["side"] == "long" else -SLIPPAGE_PTS)
                trades.append(_close(p, px, "day_close", equity))
                equity = trades[-1]["eq_after"]
                pos = None
            else:
                hit = None
                if p["limit"] is not None:
                    hit = tv_path_exit(p["side"], b, p["stop"], p["limit"])
                elif p["side"] == "long" and b["low"] <= p["stop"]:
                    hit = "stop"
                elif p["side"] == "short" and b["high"] >= p["stop"]:
                    hit = "stop"
                if hit == "stop":
                    px = p["stop"] - (SLIPPAGE_PTS if p["side"] == "long" else -SLIPPAGE_PTS)
                    trades.append(_close(p, px, "stop", equity))
                    equity = trades[-1]["eq_after"]
                    pos = None
                elif hit == "target":
                    trades.append(_close(p, p["limit"], "target", equity))
                    equity = trades[-1]["eq_after"]
                    pos = None
                else:
                    ex = cfg["exit_long"] if p["side"] == "long" else cfg["exit_short"]
                    if ex is not None and ex[i]:
                        trades.append(_close(p, b["close"], "signal_exit", equity))
                        equity = trades[-1]["eq_after"]
                        pos = None
        if pos is None and pending is None:
            if cfg["long"][i]:
                pending = "long"
            elif cfg["short"][i]:
                pending = "short"
    if pos is not None:
        trades.append(_close(pos, bars[-1]["close"], "eod", equity))
    return trades


def _close(p, px, reason, equity):
    dirn = 1.0 if p["side"] == "long" else -1.0
    pts = (px - p["entry"]) * dirn
    fee = p["fee0"] + px * p["qty"] * COMMISSION_BPS / 10000.0
    pnl = pts * p["qty"] - fee
    eq = equity + pnl
    stop_pts = abs(p["entry"] - p["stop"])
    return {"reason": reason, "pnl": pnl, "r": pts / stop_pts if stop_pts else 0.0,
            "eq_after": eq}


def stats(trades):
    n = len(trades)
    if not n:
        return {"n": 0, "wr": 0.0, "avg_r": 0.0, "net": 0.0, "pf": None}
    wins = [t for t in trades if t["pnl"] > 0]
    gw = sum(t["pnl"] for t in wins)
    gl = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
    return {"n": n, "wr": 100.0 * len(wins) / n,
            "avg_r": sum(t["r"] for t in trades) / n,
            "net": sum(t["pnl"] for t in trades),
            "pf": (gw / gl) if gl > 0 else (math.inf if gw > 0 else None)}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="QQQ")
    ap.add_argument("--days", type=int, default=59)
    a = ap.parse_args()

    bars = fetch_yahoo_5m(a.symbol, a.days)
    if len(bars) < 500:
        raise SystemExit(f"only {len(bars)} bars - not enough")
    allow, rth_open = session_masks(bars)

    # split on a day boundary near 60%
    days = []
    for b in bars:
        d = to_ny(b["ts"]).date()
        if not days or days[-1] != d:
            days.append(d)
    split_day = days[int(len(days) * 0.6)]
    split_ts = None
    for b in bars:
        if to_ny(b["ts"]).date() == split_day:
            split_ts = b["ts"]
            break
    tr = [i for i, b in enumerate(bars) if b["ts"] < split_ts]
    te = [i for i, b in enumerate(bars) if b["ts"] >= split_ts]

    def run_range(cfg, idx):
        sub = [bars[i] for i in idx]
        m = {k: ([cfg[k][i] for i in idx] if isinstance(cfg[k], list) else cfg[k])
             for k in ("long", "short", "exit_long", "exit_short", "stop_pct", "tp_pct", "name")}
        al = [allow[i] for i in idx]
        ro = [rth_open[i] for i in idx]
        return simulate(sub, m, al, ro)

    families = [
        fam_ema_cross(bars, True, "both"),
        fam_ema_cross(bars, False, "both"),
        fam_ema_cross(bars, True, "long"),
        fam_rsi(bars, 14, 30, 55, "14"),
        fam_rsi(bars, 2, 10, 70, "2"),
        fam_orb(bars, 30),
        fam_orb(bars, 15),
        fam_vwap_reclaim(bars, 3),
        fam_momentum(bars, 12, 0.4),
        fam_reversion(bars, 12, 0.6),
        fam_bollinger(bars, 20, 2.2),
        fam_ema_pullback(bars),
    ]

    print(f"== strategy search: {a.symbol} | {len(bars)} bars | "
          f"{len(days)} days | split at {split_day} (train {len(tr)} / test {len(te)} bars) ==")
    print(f"{'family':<26} {'trTr':>4} {'trWR':>5} {'trR':>6} {'trNet':>8} "
          f"{'teTr':>4} {'teWR':>5} {'teR':>6} {'teNet':>8}  verdict")
    print("-" * 96)
    results = []
    for cfg in families:
        t_tr = run_range(cfg, tr)
        t_te = run_range(cfg, te)
        s_tr, s_te = stats(t_tr), stats(t_te)
        valid = (s_tr["avg_r"] > 0 and s_te["avg_r"] > 0 and s_te["n"] >= 15)
        results.append((cfg["name"], s_tr, s_te, valid))
        print(f"{cfg['name']:<26} {s_tr['n']:>4} {s_tr['wr']:>5.1f} {s_tr['avg_r']:>+6.2f} "
              f"{s_tr['net']:>8.2f} {s_te['n']:>4} {s_te['wr']:>5.1f} {s_te['avg_r']:>+6.2f} "
              f"{s_te['net']:>8.2f}  {'VALIDATED' if valid else 'reject'}")
    print("-" * 96)

    ranked = sorted([r for r in results if r[3]], key=lambda x: -x[2]["avg_r"])
    if ranked:
        print("validated (train AND test positive, >=15 test trades), best first:")
        for name, s_tr, s_te, _ in ranked:
            print(f"  {name}: test {s_te['n']} trades, WR {s_te['wr']:.1f}%, "
                  f"avgR {s_te['avg_r']:+.2f}, net ${s_te['net']:.2f}")
    else:
        print("NO family validated out-of-sample. Best test-side performers were:")
        for name, s_tr, s_te, _ in sorted(results, key=lambda x: -x[2]["avg_r"])[:3]:
            print(f"  {name}: train avgR {s_tr['avg_r']:+.2f} | test avgR {s_te['avg_r']:+.2f} "
                  f"({s_te['n']} test trades)")
    print("\nnote: 59 days is a small sample; 'validated' here means 'worth paper-")
    print("tracking', not 'proven'. Judge live performance the same way - by avg R.")


if __name__ == "__main__":
    main()
