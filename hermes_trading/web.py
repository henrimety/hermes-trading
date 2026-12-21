"""Read-only dashboard served by the worker itself.

Shows the live paper-trading state straight from the volume: heartbeat and
data freshness, equity + curve, open position (with last mark), strategy in
force, goal progress, per-trade R / win-rate / profit-factor stats, recent
trades, the reflection log and the chat panel. Stdlib-only HTTP server on a
daemon thread; binds 0.0.0.0:$PORT (Railway injects PORT and routes the public
domain to it).

Endpoints: / (dashboard page) · /api/status · /api/trades ·
/api/hypotheses · /api/history · /api/chat
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from . import score as score_mod

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"

EQUITY_START_FALLBACK = 500.0


def _read_trades():
    """All closed trades, oldest -> newest, from the live state directory."""
    p = STATE / "trades.jsonl"
    out = []
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    except OSError:
        return out
    return out


def _read_json(name, default):
    try:
        return json.loads((STATE / name).read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _read_jsonl(name, limit=50):
    """The last `limit` lines, returned oldest -> newest.

    The trade/hypothesis logs only grow, so reading from the tail keeps the
    dashboard and chat answers on recent entries even when the file is long.
    """
    p = STATE / name
    out = []
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return out
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
        if len(out) >= limit:
            break
    out.reverse()
    return out


def _load_yaml(name):
    try:
        with open(STATE / name) as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _parse_ts(ts):
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _fmt_ts(ts):
    if not ts:
        return ""
    from .engines import to_ny

    return to_ny(float(ts)).strftime("%m-%d %H:%M")


def _equity_start(trades):
    """Invested paper equity: the first close's equity minus that trade's pnl."""
    if trades:
        first = trades[0]
        if first.get("equity_after") is not None and first.get("pnl") is not None:
            return round(float(first["equity_after"]) - float(first["pnl"]), 2)
    return _read_json("equity.json", {}).get("equity", EQUITY_START_FALLBACK)


def _trade_r(t, stop_pct):
    """Realized R = pnl / (entry premium x stop% x contracts x multiplier).

    Options carry a fractional qty and a 100x multiplier; the stop is a
    percentage of premium, so this matches the worker's risk math.
    """
    entry = t.get("entry_px")
    qty = t.get("qty")
    if entry is None or qty is None:
        return None
    mult = 100.0 if t.get("instrument") == "option" else 1.0
    risk = abs(float(entry)) * (float(stop_pct) / 100.0) * mult * float(qty)
    if risk <= 0:
        return None
    return round(float(t.get("pnl", 0.0)) / risk, 3)


def _annotate(trades, stop_pct):
    out = []
    for t in trades:
        t = dict(t)
        t["r"] = _trade_r(t, stop_pct)
        out.append(t)
    return out


def _equity_points(trades):
    start = _equity_start(trades)
    pts = [{"eq": start, "ts": None, "label": "open"}]
    for t in trades:
        if t.get("equity_after") is not None:
            pts.append({"eq": round(float(t["equity_after"]), 2),
                        "ts": t.get("closed"), "label": t.get("reason") or ""})
    return pts


def _equity_curve(trades):
    return [p["eq"] for p in _equity_points(trades)]


def _trade_summary(t):
    if not t:
        return "n/a"
    o = t.get("option") or {}
    r = t.get("r")
    return (f"{t.get('side')} {o.get('symbol', t.get('asset', ''))} "
            f"{t.get('reason') or ''} ${float(t.get('pnl') or 0):+.2f}"
            + (f" (R {float(r):+.2f})" if r is not None else ""))


def _trade_stats(trades, goal, stop_pct, equity_now=None):
    annotated = _annotate(trades, stop_pct)
    pnls = [float(t.get("pnl") or 0) for t in annotated]
    rs = [float(t["r"]) for t in annotated if t.get("r") is not None]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    start = _equity_start(annotated)
    if equity_now is None:
        equity_now = (annotated[-1].get("equity_after") if annotated
                      else _read_json("equity.json", {}).get("equity", start))
    points = _equity_points(annotated)
    peak = max((p["eq"] for p in points), default=start)
    trough = min((p["eq"] for p in points), default=start)
    holds = []
    for t in annotated:
        if t.get("opened") and t.get("closed"):
            holds.append((float(t["closed"]) - float(t["opened"])) / 3600.0)
    worst = min(annotated, key=lambda t: float(t.get("pnl") or 0), default=None)
    best = max(annotated, key=lambda t: float(t.get("pnl") or 0), default=None)
    return {
        "n_trades": len(annotated),
        # score inputs (sum of per-trade returns, as score.py defines them)
        "realized_return": round(score_mod.realized_return(annotated), 6),
        "max_drawdown": round(score_mod.max_drawdown(annotated), 6),
        "sharpe": round(score_mod.sharpe(annotated), 4),
        "score": round(score_mod.score(annotated, goal), 4),
        # account / trade stats
        "equity_start": round(float(start), 2),
        "equity_now": round(float(equity_now), 2),
        "equity_return": round(float(equity_now) / float(start) - 1.0, 6) if start else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(annotated), 4) if annotated else 0.0,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else 0.0,
        "total_r": round(sum(rs), 3),
        "profit_factor": (round(sum(wins) / abs(sum(losses)), 3)
                          if losses and sum(wins) > 0 else None),
        "best_r": round(max(rs), 3) if rs else None,
        "worst_r": round(min(rs), 3) if rs else None,
        "best_pnl": round(max(pnls), 2) if pnls else None,
        "worst_pnl": round(min(pnls), 2) if pnls else None,
        "avg_hold_h": round(sum(holds) / len(holds), 1) if holds else None,
        "peak_equity": round(float(peak), 2),
        "trough_equity": round(float(trough), 2),
        "worst_trade": _trade_summary(worst),
        "best_trade": _trade_summary(best),
    }


def _score_parts(trades, goal):
    ret = score_mod.realized_return(trades)
    mdd = score_mod.max_drawdown(trades)
    sh = score_mod.sharpe(trades)
    target = float(goal.get("target_return_30d", 0.05)) or 0.05
    max_dd = float(goal.get("max_drawdown", 0.08)) or 0.08
    min_sh = float(goal.get("min_sharpe", 1.2)) or 1.2
    r_score = max(-1.0, min(1.0, ret / target))
    dd_score = max(-1.0, min(1.0, 1.0 - mdd / max_dd))
    sh_score = max(-1.0, min(1.0, sh / min_sh))
    composite = 0.5 * r_score + 0.25 * dd_score + 0.25 * sh_score
    if ret <= float(goal.get("failure_below", -0.04)):
        composite = min(composite, -0.85)
    composite = max(-1.0, min(1.0, composite))
    return {"r": round(r_score, 4), "dd": round(dd_score, 4),
            "sh": round(sh_score, 4), "composite": round(composite, 4)}


def _freshness(hb):
    now = time.time()
    hb_age = None
    if hb.get("ts"):
        hb_age = _parse_ts(hb.get("ts"))
        if hb_age is not None:
            hb_age = max(0.0, now - hb_age)
    bar_age = None
    if hb.get("last_bar_ts"):
        bar_age = max(0.0, now - float(hb["last_bar_ts"]))
    stale = (not hb) or (hb_age is not None and hb_age > 900) or \
        (bar_age is not None and bar_age > 900)
    return {
        "heartbeat_age_s": round(hb_age, 1) if hb_age is not None else None,
        "bar_age_s": round(bar_age, 1) if bar_age is not None else None,
        "stale": bool(stale),
        "now": now,
    }


def _position_info(pos):
    if not pos:
        return None
    o = pos.get("option") or {}
    mult = float(pos.get("multiplier") or 100.0)
    qty = float(pos.get("qty") or 0.0)
    entry = float(pos.get("entry_px") or 0.0)
    stop = float(pos.get("stop_px") or 0.0)
    limit = pos.get("limit_px")
    limit = float(limit) if limit is not None else None
    mark = pos.get("last_mark")
    mark_age = None
    unreal = None
    if mark is not None and pos.get("last_mark_ts") is not None:
        mark_age = max(0.0, time.time() - float(pos["last_mark_ts"]))
        unreal = (float(mark) - entry) * qty * mult
    risk = (entry - stop) * qty * mult if stop else None
    open_age = (max(0.0, time.time() - float(pos["entry_ts"]))
                if pos.get("entry_ts") else None)
    return {
        "side": pos.get("side"),
        "symbol": o.get("symbol"),
        "opt_type": o.get("opt_type"),
        "strike": o.get("strike"),
        "expiry": o.get("expiry"),
        "qty": qty,
        "entry_px": entry,
        "stop_px": stop,
        "limit_px": limit,
        "indicator": pos.get("indicator"),
        "mark": round(float(mark), 4) if mark is not None else None,
        "mark_age_s": round(mark_age, 1) if mark_age is not None else None,
        "unrealized": round(unreal, 2) if unreal is not None else None,
        "risk_to_stop": round(risk, 2) if risk is not None else None,
        "to_tp": round((limit - entry) * qty * mult, 2) if limit else None,
        "open_age_s": round(open_age, 1) if open_age is not None else None,
        "entry_ts": pos.get("entry_ts"),
        "mark_source": pos.get("last_mark_source"),
        "mark_as_of": pos.get("last_mark_as_of"),
        "price_source": pos.get("price_source"),
        "fill_type": pos.get("fill_type"),
        "real": bool(pos.get("real", False)),
    }


def _reflection_info(trades, hb, goal):
    hyps = _read_jsonl("hypotheses.jsonl", 50)
    last = hyps[-1] if hyps else None
    last_ts = _parse_ts(last.get("ts")) if last else None
    since = sum(1 for t in trades
                if last_ts is None or float(t.get("closed") or 0) > last_ts)
    every = int(goal.get("reflection_every", 5) or 5)
    counter = int(hb.get("trades_since_reflection", 0) or 0)
    return {
        "due": bool(hb.get("reflection_due")) or since >= every,
        "trades_since": since,
        "counter": counter,
        "every": every,
        "last": last,
        "last_ts": last_ts,
        "logged": len(hyps),
        "counter_mismatch": counter != since,
    }


def status_payload():
    hb = _read_json("heartbeat.json", {})
    goal = _load_yaml("goal.yaml")
    strategy = _load_yaml("strategy.yaml")
    trades = _read_trades()
    stop_pct = float(strategy.get("stop_loss_pct", 50.0))
    annotated = _annotate(trades, stop_pct)
    equity_now = hb.get("equity")
    if equity_now is None and annotated:
        equity_now = annotated[-1].get("equity_after")
    stats = _trade_stats(annotated, goal, stop_pct, equity_now)
    indicator = (strategy.get("entry") or {}).get("indicator", "rsi")
    engine_cfg = strategy.get(indicator) or {}
    history = []
    hdir = STATE / "history"
    if hdir.exists():
        for f in sorted(hdir.glob("v*.yaml")):
            m = re.match(r"v(\d+)", f.name)
            if not m:
                continue
            try:
                data = yaml.safe_load(f.read_text()) or {}
            except yaml.YAMLError:
                data = {}
            history.append({
                "version": data.get("version", m.group(1)),
                "indicator": (data.get("entry") or {}).get("indicator", "?"),
                "file": f.name,
            })
    return {
        "heartbeat": hb,
        "goal": goal,
        "strategy": {
            "version": strategy.get("version", "?"),
            "indicator": indicator,
            "direction": (strategy.get("entry") or {}).get("direction", ""),
            "stop_loss_pct": strategy.get("stop_loss_pct"),
            "position_size_r": strategy.get("position_size_r"),
            "engine": engine_cfg,
            "options": strategy.get("options") or {},
        },
        "stats": stats,
        "score_parts": _score_parts(annotated, goal),
        "equity_curve": _equity_curve(annotated),
        "equity_points": _equity_points(annotated),
        "position": _position_info(hb.get("position")),
        "history": history,
        "reflection": _reflection_info(annotated, hb, goal),
        "freshness": _freshness(hb),
        "server_now": time.time(),
    }


# ---------------------------------------------------------------------------
# Chat: instant deterministic answers from the bot's own state; anything
# unmatched is queued for the Hermes brain (monitor-gated cron cycle).
# ---------------------------------------------------------------------------

_CHAT_LOG = STATE / "chat.jsonl"
_recent_posts = []  # simple in-process rate limit: epochs of accepted posts


def _chat_messages(limit=100):
    out = []
    try:
        lines = _CHAT_LOG.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out[-limit:]


def _chat_append(msg):
    with open(_CHAT_LOG, "a") as f:
        f.write(json.dumps(msg) + "\n")


def _pending_brain_count():
    msgs = _chat_messages()
    replied = {m.get("reply_to") for m in msgs if m.get("reply_to")}
    return sum(1 for m in msgs
               if m.get("role") == "user" and m.get("id") not in replied)


def _answer(text):
    """Deterministic answers from live state. None = queue for the brain."""
    t = " ".join(text.lower().split())
    s = status_payload()
    hb = s["heartbeat"]
    stats = s["stats"]

    def rfmt(x):
        return "-" if x is None else f"{float(x):+.2f}"

    def hits(*words):
        # word-boundary match - substring matching lets 'hi' hide in 'think'
        return sum(1 for w in words if re.search(r"\b" + re.escape(w) + r"\b", t))

    def engine_desc(e):
        parts = []
        if e.get("lookback"):
            parts.append(f"ROC lookback {e['lookback']}")
        if e.get("roc_pct") is not None:
            parts.append(f"ROC {e['roc_pct']}%")
        if e.get("ema_len"):
            parts.append(f"ema{e['ema_len']}" +
                         (f" / htf{e['htf_len']}" if e.get("htf_len") else ""))
        if e.get("threshold") is not None:
            parts.append(f"RSI {e['threshold']}")
        parts.append(f"VWAP {'on' if e.get('use_vwap') else 'off'}")
        if e.get("no_lunch") is not None:
            parts.append(f"no-lunch {'on' if e['no_lunch'] else 'off'}")
        if e.get("take_profit_rr") is not None:
            parts.append(f"TP {e['take_profit_rr']}R")
        return ", ".join(parts) if parts else "no engine params"

    def trade_line(t):
        r = t.get("r")
        return (f"  {t.get('side')} {((t.get('option') or {}).get('symbol') or t.get('asset', ''))} - "
                f"{t.get('reason') or ''} - R {rfmt(r)} - pnl ${float(t.get('pnl') or 0):+.2f}")

    rules = [
        (("help", "what can you", "commands"), _ans_help),
        (("hi", "hello", "hey", "yo"), _ans_help),
        (("how am i doing", "performance", "how are we", "status update"), _ans_performance),
        (("best trade", "top trade", "best winner"), _ans_best),
        (("worst trade", "bottom trade", "worst loser"), _ans_worst),
        (("drawdown", "max dd", "max drawdown", "dd"), _ans_drawdown),
        (("fresh", "data delay", "data stale", "stale", "heartbeat age", "how old is", "is data current", "data current", "current data"), _ans_fresh),
        (("r multiple", "avg r", "r math", "risk multiple", "what is r"), _ans_r),
        (("pace", "on track", "per 30d", "30d", "annualized"), _ans_pace),
        (("reflection due", "overdue", "reflect", "reflections", "hypothesis", "learn", "evolve", "version"), _ans_reflect),
        (("today", "today's trade", "today's trades"), _ans_today),
        (("status", "heartbeat", "how is", "how's", "alive", "running"), _ans_status),
        (("position", "holding", "open trade", "current trade"), _ans_position),
        (("trades", "trade history", "pnl", "profit", "loss", "losses"), _ans_trades),
        (("score", "sharpe", "return"), _ans_score),
        (("goal", "target"), _ans_goal),
        (("why", "reason", "picked", "chose", "chosen", "best"), _ans_why),
        (("strategy", "engine", "momentum", "rsi", "ema", "indicator"), _ans_strategy),
        (("risk", "sizing", "size", "stop", "position size"), _ans_risk),
        (("real", "broker", "live", "money", "api key"), _ans_paper),
        (("who", "what are you", "your name"), _ans_who),
    ]
    best = None
    best_score = 0
    for words, fn in rules:
        sc = hits(*words)
        if sc > best_score:
            best, best_score = fn, sc
    if best is None or best_score == 0:
        return None
    return best(s, hb, stats)


def _ans_help(s, hb, stats):
    return ("I'm this bot's console - instant answers from the live state.\n"
            "Try: 'status' - 'position' - 'trades' - 'goal score' - "
            "'how are we doing?' - 'drawdown' - 'strategy' - 'why momentum?' - "
            "'risk & size' - 'reflections' - 'is data current?' - 'help'.\n"
            "Anything else goes to the brain, which replies on its next cycle "
            "(about a minute).")


def _ans_status(s, hb, stats):
    pos = "flat" if hb.get("position") is None else hb["position"]["side"]
    age = s.get("freshness", {}).get("heartbeat_age_s")
    age_txt = "?" if age is None else f"{age / 60:.1f}m"
    refl = s.get("reflection", {})
    src = hb.get("price_source") or "unknown"
    opt = hb.get("options_source")
    opt_txt = f" · options {_source_label(opt)}" if opt else ""
    return (f"alive - last tick {hb.get('ts')} (data {age_txt} old)\n"
            f"asset {hb.get('asset')} {hb.get('instrument')} (paper) - "
            f"engine {hb.get('indicator')} on {hb.get('interval')} bars\n"
            f"data source: {_source_label(src)}{opt_txt}\n"
            f"price {round(hb.get('last_price') or 0, 2)} - RSI {hb.get('rsi')}\n"
            f"position: {pos} - equity ${hb.get('equity')}\n"
            f"{stats['n_trades']} closed trades - reflection "
            f"{refl.get('trades_since', 0)}/{refl.get('every', 5)} since the last "
            f"logged reflection (worker counter "
            f"{refl.get('counter', 0)}/{refl.get('every', 5)})")


def _ans_performance(s, hb, stats):
    tgt = float(s["goal"].get("target_return_30d", 0.10))
    max_dd = float(s["goal"].get("max_drawdown", 0.08))
    parts = s.get("score_parts", {})
    return (f"equity ${stats['equity_now']:,.2f} ({stats['equity_return'] * 100:+.2f}% "
            f"since ${stats['equity_start']:,.0f}) - {stats['n_trades']} closed trades, "
            f"{stats['wins']}W/{stats['losses']}L, WR {stats['win_rate'] * 100:.1f}%, "
            f"net ${stats['net_pnl']:+.2f}\n"
            f"avg R {stats['avg_r']:+.2f} - total R {stats['total_r']:+.2f} - "
            f"profit factor "
            f"{stats['profit_factor'] if stats['profit_factor'] is not None else 'n/a'}\n"
            f"score {stats['score']:+.2f} - return part {parts.get('r', 0):+.2f}, "
            f"drawdown part {parts.get('dd', 0):+.2f}, sharpe part "
            f"{parts.get('sh', 0):+.2f}\n"
            f"max drawdown {stats['max_drawdown'] * 100:.2f}% vs "
            f"{max_dd * 100:.0f}% goal - "
            + ("DRAWDOWN BEYOND THE GOAL" if stats["max_drawdown"] > max_dd else "within the drawdown limit"))


def _ans_drawdown(s, hb, stats):
    max_dd = float(s["goal"].get("max_drawdown", 0.08))
    peak = stats["peak_equity"]
    dd_now = (stats["equity_now"] / peak - 1.0) if peak else 0.0
    return (f"max drawdown {stats['max_drawdown'] * 100:.2f}% vs "
            f"{max_dd * 100:.0f}% goal\n"
            f"equity ${stats['equity_now']:,.2f} - peak ${peak:,.2f} - "
            f"trough ${stats['trough_equity']:,.2f} - now {dd_now * 100:.2f}% "
            f"below peak\n"
            f"worst trade: {stats['worst_trade']}")


def _source_label(src):
    if src == "public":
        return "Public real-time quotes/bars"
    if src == "yahoo-fallback":
        return "Yahoo fallback (delayed ~15 min) - Public unavailable"
    if src == "yahoo":
        return "Yahoo free delayed (~15 min)"
    return "unknown"


def _ans_fresh(s, hb, stats):
    fr = s.get("freshness", {})
    ha, ba = fr.get("heartbeat_age_s"), fr.get("bar_age_s")
    ha_txt = "?" if ha is None else f"{ha / 60:.1f}m"
    ba_txt = "?" if ba is None else f"{ba / 60:.1f}m"
    src = hb.get("price_source") or "unknown"
    opt = hb.get("options_source")
    opt_txt = f" · options {_source_label(opt)}" if opt else ""
    return (f"worker tick {ha_txt} old - last closed bar {ba_txt} old - "
            f"{'STALE' if fr.get('stale') else 'fresh'}\n"
            f"data source: {_source_label(src)}{opt_txt} - paper fills, no live orders")


def _ans_r(s, hb, stats):
    if stats["n_trades"] == 0:
        return "no closed trades yet - R needs at least one closed trade."
    return (f"R = pnl / risk at the stop (50% of premium), so a full stop-out "
            f"is -1R\n"
            f"avg R {stats['avg_r']:+.2f} over {stats['n_trades']} trades - "
            f"total {stats['total_r']:+.2f}R - best {stats['best_r']:+.2f}, "
            f"worst {stats['worst_r']:+.2f}")


def _ans_pace(s, hb, stats):
    tgt = float(s["goal"].get("target_return_30d", 0.10))
    trades = _read_trades()
    first = float(trades[0]["closed"]) if trades and trades[0].get("closed") else None
    days = max(0.0, (time.time() - first) / 86400.0) if first else 0.0
    pace = stats["equity_return"] * 100 / days * 30 if days > 0 else 0.0
    return (f"equity ${stats['equity_now']:,.2f} ({stats['equity_return'] * 100:+.2f}% "
            f"since ${stats['equity_start']:,.0f}) over {days:.1f} days\n"
            f"simple pace: {pace:+.1f}% per 30d vs +{tgt * 100:.0f}% goal - "
            f"short sample, not a forecast")


def _ans_reflect(s, hb, stats):
    r = s.get("reflection", {})
    last = r.get("last")
    if not last:
        return (f"no reflections logged yet - the first happens after "
                f"{r.get('every', 5)} closed trades. {r.get('trades_since', 0)} "
                f"closed since the start.")
    if last.get("variable"):
        what = f"{last['variable']} {last.get('old')} -> {last.get('new')}"
    else:
        what = last.get("reason") or "no change"
    tail = f" - {last['expected']}" if last.get("expected") else ""
    warn = ""
    if r.get("counter_mismatch") and r.get("trades_since", 0) >= r.get("every", 5):
        warn = ("\nWARNING: the worker counter disagrees with the log "
                f"({r.get('counter')}/{r.get('every')} vs "
                f"{r.get('trades_since')} since the last logged entry) - "
                "the reflection trigger may be stuck.")
    return (f"last logged reflection: {last.get('ts')} - {what}{tail}\n"
            f"{r.get('trades_since', 0)} closed since then / every "
            f"{r.get('every', 5)} - "
            f"{'DUE' if r.get('due') else 'not due'}\n"
            f"worker counter: {r.get('counter', 0)}/{r.get('every', 5)}{warn}")


def _ans_position(s, hb, stats):
    p = s.get("position")
    if not p:
        return "flat - no open paper position."
    tag = "bullish" if p.get("side") == "long" else "bearish"
    lines = [f"{tag} {p.get('symbol', '')} - {float(p.get('qty') or 0):.3f} contracts "
             f"@ {float(p.get('entry_px') or 0):.2f} ({p.get('opt_type') or 'option'})"]
    if p.get("mark") is not None:
        src_txt = f" - mark source {p.get('mark_source') or 'unknown'}"
        lines.append(f"mark {float(p['mark']):.2f} - unrealized "
                     f"${float(p['unrealized'] or 0):+.2f}" + src_txt +
                     (f" (mark {float(p['mark_age_s']) / 60:.1f}m old)"
                      if p.get("mark_age_s") is not None else ""))
    else:
        lines.append("mark pending")
    if p.get("limit_px") is not None:
        lines.append(f"SL {float(p.get('stop_px') or 0):.2f} - TP {float(p['limit_px']):.2f}")
    else:
        lines.append(f"SL {float(p.get('stop_px') or 0):.2f} - TP none")
    lines.append(f"risk to stop ${float(p.get('risk_to_stop') or 0):.2f}" +
                 (f" - to TP ${float(p['to_tp']):.2f}" if p.get("to_tp") is not None else ""))
    if p.get("price_source"):
        lines.append(f"entry source {p['price_source']} ({p.get('fill_type') or 'paper fill'}); "
                     f"real={bool(p.get('real'))}")
    lines.append(f"entered {_fmt_ts(p.get('entry_ts'))}" +
                 (f" - open {float(p['open_age_s']) / 3600:.1f}h"
                  if p.get("open_age_s") is not None else ""))
    return "\n".join(lines)


def _ans_today(s, hb, stats):
    trades = _read_trades()
    cutoff = time.time() - 86400
    today = [t for t in trades if t.get("closed") and float(t["closed"]) >= cutoff]
    if not today:
        return "no trades closed in the last 24h."
    net = sum(float(t.get("pnl") or 0) for t in today)
    lines = [f"{len(today)} trade(s) closed in the last 24h - net ${net:+.2f}"]
    for t in today[-5:]:
        lines.append(trade_line(t))
    return "\n".join(lines)


def _ans_best(s, hb, stats):
    return f"best trade: {stats['best_trade']}"


def _ans_worst(s, hb, stats):
    return f"worst trade: {stats['worst_trade']}"


def _ans_trades(s, hb, stats):
    trades = _read_jsonl("trades.jsonl", 100)[::-1]
    if not trades:
        return "no closed trades yet - the market is closed; entries resume at the next RTH session."
    net = sum(float(t.get("pnl") or 0) for t in trades)
    lines = [f"{stats['n_trades']} closed trades - net ${net:+.2f} - "
             f"WR {stats['win_rate'] * 100:.1f}% - avg R {stats['avg_r']:+.2f}",
             "all fills are paper; new entries/exits use Public mid when "
             "configured (historical rows are Yahoo/paper)"]
    for t in trades[:5]:
        lines.append(trade_line(t))
    return "\n".join(lines)


def _ans_score(s, hb, stats):
    return (f"score {stats['score']:+.2f} in [-1, +1]\n"
            f"return {stats['realized_return'] * 100:+.2f}% (sum of trade "
            f"returns) vs target "
            f"{float(s['goal'].get('target_return_30d', 0.10)) * 100:+.0f}%\n"
            f"drawdown {stats['max_drawdown'] * 100:.2f}% vs max "
            f"{float(s['goal'].get('max_drawdown', 0.08)) * 100:.0f}%\n"
            f"sharpe {stats['sharpe']:.2f} vs min "
            f"{float(s['goal'].get('min_sharpe', 1.2)):.1f}\n"
            f"equity {stats['equity_return'] * 100:+.2f}% since "
            f"${stats['equity_start']:,.0f}")


def _ans_goal(s, hb, stats):
    g = s["goal"]
    return (f"goal: +{float(g.get('target_return_30d', 0.10)) * 100:.0f}% per 30d with "
            f"Sharpe >= {float(g.get('min_sharpe', 1.2)):.1f}\nfailure: "
            f"{float(g.get('max_drawdown', 0.08)) * 100:.0f}% drawdown\n"
            f"every {g.get('reflection_every', 5)} closed trades the brain "
            f"changes exactly ONE variable\nprogress: "
            f"{stats['equity_return'] * 100:+.2f}% equity on {stats['n_trades']} "
            f"trades")


def _ans_strategy(s, hb, stats):
    st = s["strategy"]
    e = st.get("engine") or {}
    return (f"v{st['version']} - {st['indicator']} engine "
            f"({st.get('direction') or 'both'} directions) - "
            f"{engine_desc(e)}\n"
            f"stop {st.get('stop_loss_pct')}% of premium - TP "
            f"{(e.get('take_profit_rr') or 2)}R - spend "
            f"{(st.get('position_size_r') or 0) * 100:.0f}% of equity\n"
            f"options: ~{st.get('options', {}).get('moneyness_otm_pct', 2.5)}% "
            f"OTM (~25 delta), min "
            f"{st.get('options', {}).get('min_dte', 21)} DTE")


def _ans_why(s, hb, stats):
    return ("momentum won an empirical battery: 12 strategy families tested on "
            "QQQ 5m bars (59 days, 60/40 train/test split on a day boundary, "
            "2bps/side commission + slippage).\n"
            "momentum (ROC-12 continuation with VWAP side): train +0.12R, test "
            "+0.27R, net +$217 on both splits after costs.\n"
            "the original 9-EMA cross from the Pine script: train +0.16R but test "
            "-0.40R - rejected out-of-sample.\n"
            "honest caveats: 49 test trades (~2 sigma from zero), and the edge did "
            "not transfer to SPY - it is QQQ-specific. the reflection loop exists "
            "to falsify it with live data.")


def _ans_risk(s, hb, stats):
    st = s["strategy"]
    e = st.get("engine") or {}
    return (f"spend {(st.get('position_size_r') or 0) * 100:.0f}% of the $500 paper "
            f"equity on premium per trade\nstop at {st.get('stop_loss_pct')}% of "
            f"premium -> about 10% of equity risked per trade\n"
            f"single-leg long options only (defined risk), TP "
            f"{(e.get('take_profit_rr') or 2)}R, flatten at session close; "
            f"weekend holds are allowed by the worker now\n"
            f"paper fills at Public mid or Yahoo fallback mid - no real orders")


def _ans_paper(s, hb, stats):
    src = hb.get("price_source") or "unknown"
    opt = hb.get("options_source")
    opt_txt = f" options: {_source_label(opt)}" if opt else ""
    return (f"paper execution only - no broker, no API key, no order routing.\n"
            f"prices: {_source_label(src)}.{opt_txt} fills are simulated at "
            f"the option mid; trade records stay paper.\n"
            f"live execution is a separate build - this worker refuses to "
            f"start with mode != paper.")


def _ans_who(s, hb, stats):
    return ("the console of a self-improving paper-trading worker deployed on "
            "Railway.\nthe 'brain' - a Hermes agent on a cron cycle - reflects on "
            "outcomes and evolves the strategy one variable at a time.\n"
            "instant answers here come from the live state; open questions "
            "queue for the brain.")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>hermes-trading · paper trading</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Caudex:wght@400;700&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#f9f6f0;--bg-soft:#f5efe5;--bg-warm:#fdf9f2;--surface:#ffffff;--surface-soft:#fdfcf8;--surface-strong:#f5efe5;
  --brand:#a4793f;--brand-hover:#8d6232;--brand-pressed:#6e4d27;--brand-deep:#553c1e;--brand-tint:#f5e9d4;
  --navy:#1f2a44;--navy-deep:#141d33;--navy-soft:rgba(31,42,68,.06);
  --text:#2a2a2a;--text-strong:#1f2a44;--text-muted:#6a6a6a;--text-soft:#8c8c8c;
  --border:#e0d9c8;--border-strong:#c8bea8;--border-soft:#f0eadd;
  --success:#3d8b62;--warning:#c5832e;--danger:#a93535;--info:#1f2a44;
  --display:"Caudex","Trajan Pro","Times New Roman",Georgia,serif;
  --body:"Avenir Next","Segoe UI","Helvetica Neue",Helvetica,Arial,sans-serif;
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,monospace;
}
*{box-sizing:border-box;margin:0}
html{scroll-behavior:smooth}
body{
  background:var(--bg);color:var(--text);font:14px/1.55 var(--body);
  padding:32px;max-width:1280px;margin:0 auto;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
}
::selection{background:var(--brand-tint);color:var(--navy-deep)}
h1{font-family:var(--display);font-size:36px;line-height:1.2;font-weight:400;letter-spacing:-.005em;color:var(--navy)}
h1 span{display:block;font-family:var(--body);font-size:11.5px;font-weight:600;line-height:1.3;letter-spacing:.18em;text-transform:uppercase;color:var(--text-muted);margin-top:8px}
h2{font-size:11px;line-height:1.2;font-weight:700;letter-spacing:.18em;text-transform:uppercase;color:var(--text-muted);margin-bottom:14px}
h2.glance-title{font-family:var(--display);font-size:26px;font-weight:400;line-height:1.2;letter-spacing:0;text-transform:none;color:var(--navy);margin-bottom:16px}
a{color:var(--brand);text-decoration:none}
a:hover{color:var(--navy)}
.grid{display:grid;gap:20px;margin-top:20px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
.grid.main{grid-template-columns:minmax(0,1.65fr) minmax(0,1fr)}
.card{background:var(--surface);border:1px solid var(--border);border-radius:2px;padding:24px;min-width:0;box-shadow:0 2px 12px rgba(31,42,68,.06)}
.card.wide{margin-top:20px}
.big{font-size:32px;font-weight:600;line-height:1.15;color:var(--text-strong);font-variant-numeric:tabular-nums}
.big.sm{font-size:22px}
.sub{color:var(--text-muted);font-size:13px;line-height:1.55;margin-top:6px}
#strategyplain{color:#4a4238;font-size:13.5px}
.pos{font-size:16px;font-weight:600;line-height:1.4;color:var(--text-strong)}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:13px;font-variant-numeric:tabular-nums}
th{color:var(--text-muted);text-align:left;font-weight:600;font-size:10.5px;letter-spacing:.10em;text-transform:uppercase;padding:10px 8px;border-bottom:1px solid var(--border-strong);white-space:nowrap}
td{padding:10px 8px;border-bottom:1px solid var(--border-soft);white-space:nowrap;color:var(--text)}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--bg-soft)}
.g{color:var(--success)}.r{color:var(--danger)}.muted{color:var(--text-muted)}
.bar{height:6px;background:var(--surface-strong);border-radius:1px;margin-top:12px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--brand);transition:width .3s}
.pill{display:inline-block;padding:4px 10px;border:1px solid var(--border-strong);border-radius:999px;font-size:10.5px;font-weight:600;line-height:1.2;letter-spacing:.10em;text-transform:uppercase;color:var(--navy);background:var(--surface-strong);white-space:nowrap}
.pill.live{color:var(--success);border-color:#b9cdbd;background:#f1f6f2}
.pill.delayed{color:var(--warning);border-color:#dfc49c;background:#fbf3e6}
.pill.stale,.pill.down{color:var(--danger);border-color:#dcb9b6;background:#faf0ef}
.statusbar{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;justify-content:space-between;margin-top:16px;font-size:12px;color:var(--text-muted)}
.statusbar .right{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.banner{display:none;margin-top:20px;padding:12px 14px;border-radius:2px;font-size:13px;border:1px solid}
.banner.show{display:block}
.banner.warn{border-color:#dfc49c;background:var(--brand-tint);color:var(--brand-deep)}
.banner.err{border-color:#dcb9b6;background:#faf0ef;color:#7a2f2a}
.mini{display:flex;justify-content:space-between;gap:8px;font-size:12.5px;padding:3px 0;color:var(--text)}
.mini span{color:var(--text-muted)}
.minis{display:grid;grid-template-columns:1fr 1fr;gap:2px 16px;margin-top:12px;padding-top:12px;border-top:1px solid var(--border-soft)}
.minis .mini b{font-variant-numeric:tabular-nums;color:var(--text-strong)}
.comp{margin-top:12px}
.comptop{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;color:var(--text)}
.comptop b{font-variant-numeric:tabular-nums;color:var(--text-strong)}
.czbar{position:relative;height:6px;background:var(--surface-strong);border-radius:1px;margin:5px 0 3px}
.czfill{position:absolute;top:0;bottom:0}
.czfill.g{background:var(--success)}.czfill.r{background:var(--danger)}
.compval{font-size:11px;color:var(--text-muted)}
.contrib{font-size:11px;color:var(--text-muted);margin-top:10px;border-top:1px solid var(--border-soft);padding-top:8px}
.contrib b{color:var(--text-strong)}
.spark{width:100%;height:auto;display:block}
.tooltip{position:absolute;pointer-events:none;background:var(--navy-deep);color:var(--bg-warm);border:1px solid var(--navy-deep);border-radius:2px;padding:6px 9px;font-size:11px;line-height:1.4;white-space:nowrap;z-index:5;box-shadow:0 8px 24px rgba(20,29,51,.18)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0 14px}
.chip{background:var(--surface-soft);border:1px solid var(--border-strong);border-radius:999px;padding:6px 12px;font-size:12px;font-weight:600;color:var(--navy);cursor:pointer;transition:border-color .2s,background .2s}
.chip:hover{border-color:var(--brand);background:var(--bg-warm)}
.chip.on{background:var(--navy);border-color:var(--navy);color:var(--bg-warm)}
#chatlog{max-height:340px;overflow-y:auto;display:flex;flex-direction:column;gap:10px;margin-bottom:12px;padding:4px 2px}
.bubble{max-width:82%;border-radius:2px;padding:9px 12px;font-size:13.5px;line-height:1.5;white-space:pre-wrap;border:1px solid transparent}
.bubble.user{align-self:flex-end;background:var(--navy);color:var(--bg-warm);border-color:var(--navy)}
.bubble.bot,.bubble.brain{align-self:flex-start;background:var(--surface);border:1px solid var(--border)}
.btag{font-size:9.5px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;margin-right:4px}
.btag.blue{color:var(--brand-hover)}.btag.muted{color:var(--text-muted)}
.queued{font-size:11px;color:var(--brand-hover);margin:-6px 0 0 12px}
#chatform{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:4px}
#chatin{flex:1;min-width:220px;background:var(--surface);border:1px solid var(--border-strong);border-radius:0;color:var(--text);padding:12px 14px;font:inherit;transition:border-color .2s,box-shadow .2s}
#chatin:focus{outline:none;border-color:var(--brand);box-shadow:0 0 0 2px var(--brand-tint)}
#send{background:var(--brand);border:0;border-radius:0;padding:12px 22px;color:#fff;font:700 12px/1 var(--body);letter-spacing:.10em;text-transform:uppercase;cursor:pointer;transition:background .2s}
#send:hover{background:var(--brand-hover)}
#send:focus-visible{outline:2px solid var(--brand-deep);outline-offset:2px}
#sendmsg{font-size:11.5px;color:var(--text-muted);flex:1 0 100%;margin-top:2px}
.scroll{overflow-x:auto;scrollbar-width:thin}
footer{color:var(--text-muted);font-size:11.5px;margin-top:24px;padding-top:18px;border-top:1px solid var(--border);line-height:1.7}
.warnline{font-size:11.5px;color:var(--brand-hover);margin-top:6px}
.glance{display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:0 28px;margin-top:12px}
.glance div{font-size:13.5px;line-height:1.55;padding:9px 0;border-bottom:1px solid var(--border-soft);color:var(--text)}
.glance div:last-child{border-bottom:0}
.glance b{color:var(--navy);font-weight:600}
.masthead{padding:28px 0 22px;border-bottom:1px solid var(--border);margin-bottom:20px}
.eyebrow{font-size:11px;font-weight:700;line-height:1.2;letter-spacing:.20em;text-transform:uppercase;color:var(--brand-hover);margin-bottom:10px}
.masthead .statusbar{margin-top:16px}
@media (max-width:760px){
  body{padding:18px}
  .masthead{padding:20px 0 16px;margin-bottom:16px}
  h1{font-size:28px}
  h1 span{font-size:10px;letter-spacing:.14em}
  .grid.main{grid-template-columns:1fr}
  .glance{grid-template-columns:1fr}
  .card{padding:20px}
  .bubble{max-width:92%}
  .statusbar{flex-direction:column;align-items:flex-start;gap:8px}
  .statusbar .right{justify-content:flex-start}
  .big{font-size:28px}
  footer{font-size:11px}
}
</style></head><body>
<div class="masthead">
  <div class="eyebrow">Paper trading console</div>
  <h1>hermes-trading <span id="subtitle">- loading</span></h1>
  <div class="statusbar">
    <div class="right">
      <span class="pill" id="statuspill">loading</span>
      <span id="statusline">-</span>
    </div>
    <div class="right">
      <span class="pill" id="reflectionpill">reflection -</span>
      <span id="refreshline">auto-refresh 15s</span>
    </div>
  </div>
</div>
<div class="banner" id="banner"></div>

<div class="card wide" id="glancecard">
  <h2 class="glance-title">At a glance</h2>
  <div id="glance" class="glance"></div>
</div>

<div class="grid">
  <div class="card">
    <h2>paper equity</h2>
    <div class="big" id="equity">-</div>
    <div class="sub" id="eqsub">-</div>
    <div class="bar"><i id="goalbar" style="width:0%"></i></div>
    <div class="sub" id="goalsub">-</div>
  </div>
  <div class="card">
    <h2>score vs goal</h2>
    <div class="big" id="score">-</div>
    <div class="sub">How close the account is to the goal - return, worst drop, and consistency</div>
    <div id="scoreparts" style="margin-top:8px"></div>
  </div>
  <div class="card">
    <h2>trade stats</h2>
    <div class="big sm" id="statsbig">-</div>
    <div class="sub" id="statssub">-</div>
    <div class="minis" id="statsminis"></div>
  </div>
  <div class="card">
    <h2>position</h2>
    <div class="pos" id="pos">flat</div>
    <div class="sub" id="posdetail">no open paper position</div>
  </div>
  <div class="card">
    <h2>strategy</h2>
    <div class="pos" id="engine">-</div>
    <div class="sub" id="stratdetail">-</div>
    <div class="sub" id="strategyplain"></div>
  </div>
  <div class="card">
    <h2>reflection loop</h2>
    <div class="big sm" id="reflect">-</div>
    <div class="sub" id="reflectsub">-</div>
    <div class="bar"><i id="reflectbar" style="width:0%"></i></div>
    <div id="hypo" class="sub" style="margin-top:8px">-</div>
  </div>
</div>

<div class="grid main">
  <div class="card">
    <h2>equity curve <span class="muted" style="text-transform:none;letter-spacing:0">(USD, open + closed trades)</span></h2>
    <div id="chartwrap" style="position:relative"><div class="sub">building chart...</div></div>
    <div class="sub" id="chartlegend" style="margin-top:4px"></div>
  </div>
  <div class="card">
    <h2>reflection log</h2>
    <div id="histolog" class="sub">no reflections logged yet</div>
    <div id="versionlog" class="sub" style="margin-top:8px"></div>
  </div>
</div>

<div class="card wide" id="chatcard">
  <h2>chat</h2>
  <div id="awaiting" class="sub" style="margin-bottom:6px">no questions waiting</div>
  <div id="chatlog"></div>
  <div class="chips" id="chips"></div>
  <form id="chatform">
    <input id="chatin" placeholder="ask about the paper account..." autocomplete="off">
    <button id="send" type="submit">send</button>
    <div id="sendmsg">instant answers for account questions - anything else goes to the brain (replies within about a minute)</div>
  </form>
</div>

<div class="card wide">
  <h2>closed trades</h2>
  <div class="chips" id="filters"></div>
  <div class="sub" id="tradesum">-</div>
  <div class="scroll" style="margin-top:8px">
    <table>
      <thead><tr><th>closed (UTC)</th><th>side</th><th>contract</th><th>entry&rarr;exit</th><th>reason</th><th>R</th><th>pnl</th><th>equity after</th></tr></thead>
      <tbody id="trades"><tr><td colspan="8" class="sub">no closed trades yet</td></tr></tbody>
    </table>
  </div>
</div>

<footer id="footer">paper fills - prices from the configured source - no live orders - timestamps UTC - refreshes every 15s</footer>
<script>
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const usd = (x, d=2) => x == null ? '-' : (x < 0 ? '-$' : '$') + Math.abs(x).toFixed(d);
const num = (x, d=2) => x == null ? '-' : Number(x).toFixed(d);
const signed = (x, d=2) => x == null ? '-' : (x >= 0 ? '+' : '') + Number(x).toFixed(d);
const pct = (x, d=2) => x == null ? '-' : (x >= 0 ? '+' : '') + (x * 100).toFixed(d) + '%';
const rfmt = x => x == null ? '-' : (x >= 0 ? '+' : '') + Number(x).toFixed(2);
const utc = (ts, withTime=true) => {
  if (!ts) return '-';
  const d = new Date(ts * 1000);
  if (isNaN(d)) return '-';
  return withTime ? d.toISOString().replace('T',' ').slice(0,16) + 'Z' : d.toISOString().slice(0,10);
};
const isoUtc = (iso) => {
  if (!iso) return '-';
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toISOString().replace('T',' ').slice(0,16) + 'Z';
};
const ageTxt = s => s == null ? '?' : s < 60 ? Math.round(s) + 's' : (s / 60 < 60 ? (s / 60).toFixed(1) + 'm' : (s / 3600).toFixed(1) + 'h');
const fmt = (x, d=2) => x == null ? '-' : Number(x).toFixed(d);
const float_or = (v, d) => v == null ? d : v;
const dataSourceLabel = src => src === 'public' ? 'Public real-time'
  : src === 'yahoo-fallback' ? 'Yahoo fallback (delayed)'
  : src === 'yahoo' ? 'Yahoo free delayed'
  : (src || '-');
const versionLabel = v => v == null || v === '' ? '-'
  : String(v).startsWith('v') ? String(v) : 'v' + String(v);

let ALL_TRADES = [];
let TRADE_FILTER = 'all';
let SERVER_NOW = Date.now() / 1000;

function compRow(label, raw, comp) {
  const w = Math.max(-1, Math.min(1, comp == null ? 0 : comp));
  const left = 50 + w * 50;
  const width = Math.abs(w) * 50;
  return `<div class="comp"><div class="comptop"><span>${label}</span><b>${raw}</b></div>
  <div class="czbar"><i class="czfill ${w >= 0 ? 'g' : 'r'}" style="left:${left}%;width:${width}%"></i></div>
  <div class="compval">component ${fmt(comp, 2)} (-1 to +1)</div></div>`;
}

function engineRows(e) {
  const r = [];
  if (e.lookback) r.push(`lookback ${e.lookback}`);
  if (e.roc_pct != null) r.push(`ROC ${e.roc_pct}%`);
  if (e.ema_len) r.push(`ema${e.ema_len}` + (e.htf_len ? ` / htf${e.htf_len}` : ''));
  if (e.threshold != null) r.push(`RSI ${e.threshold}`);
  r.push(`VWAP ${e.use_vwap ? 'on' : 'off'}`);
  if (e.no_lunch != null) r.push(`no-lunch ${e.no_lunch ? 'on' : 'off'}`);
  return r;
}

function renderChart(points) {
  const wrap = $('chartwrap');
  if (!points || points.length < 2) {
    wrap.innerHTML = '<div class="sub">not enough closed trades for a curve yet</div>';
    $('chartlegend').textContent = '';
    return;
  }
  const W = 820, H = 250, pad = {l: 54, r: 14, t: 14, b: 26};
  const plotW = W - pad.l - pad.r, plotH = H - pad.t - pad.b;
  const eqs = points.map(p => p.eq);
  const goalLine = points[0].eq * 1.10;
  let min = Math.min(...eqs, points[0].eq);
  let max = Math.max(...eqs, goalLine);
  if (max - min < 1) { min -= 1; max += 1; }
  const padY = (max - min) * 0.12;
  min -= padY; max += padY;
  const y = v => pad.t + plotH - ((v - min) / (max - min)) * plotH;
  const x = i => pad.l + (points.length === 1 ? plotW / 2 : (i / (points.length - 1)) * plotW);
  const nice = v => '$' + (Math.round(v) >= 1000 ? (v / 1000).toFixed(1) + 'k' : Math.round(v));
  let grid = '';
  for (let i = 0; i <= 4; i++) {
    const v = min + (max - min) * i / 4;
    grid += `<line x1="${pad.l}" y1="${y(v).toFixed(1)}" x2="${W - pad.r}" y2="${y(v).toFixed(1)}" stroke="#e0d9c8" stroke-width="1"/>` +
      `<text x="${pad.l - 8}" y="${(y(v) + 4).toFixed(1)}" fill="#6a6a6a" font-size="11" text-anchor="end">${nice(v)}</text>`;
  }
  const area = points.map((p, i) => `${x(i).toFixed(1)},${y(p.eq).toFixed(1)}`).join(' ');
  const baseY = y(points[0].eq), goalY = y(goalLine);
  const dots = points.map((p, i) => {
    const tip = `${utc(p.ts)} · $${p.eq.toFixed(2)}${p.label ? ' · ' + esc(p.label) : ''}`;
    return `<circle cx="${x(i).toFixed(1)}" cy="${y(p.eq).toFixed(1)}" r="2.4" fill="#a4793f"><title>${tip}</title></circle>`;
  }).join('');
  const last = points[points.length - 1];
  const svg = `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="equity curve">
    <line x1="${pad.l}" y1="${baseY}" x2="${W - pad.r}" y2="${baseY}" stroke="#a4793f" stroke-width="1" stroke-dasharray="4 4"/>
    <text x="${W - pad.r}" y="${(baseY - 6).toFixed(1)}" fill="#a4793f" font-size="11" text-anchor="end">start $${points[0].eq.toFixed(2)}</text>
    <line x1="${pad.l}" y1="${goalY}" x2="${W - pad.r}" y2="${goalY}" stroke="#3d8b62" stroke-width="1" stroke-dasharray="2 5" opacity=".7"/>
    <text x="${W - pad.r}" y="${(goalY - 6).toFixed(1)}" fill="#3d8b62" font-size="11" text-anchor="end">+10% goal</text>
    ${grid}
    <polygon points="${pad.l},${y(min)} ${area} ${W - pad.r},${y(min)}" fill="#1f2a44" opacity=".10"/>
    <polyline points="${area}" fill="none" stroke="#1f2a44" stroke-width="2" stroke-linejoin="round"/>
    ${dots}
    <circle cx="${x(points.length - 1)}" cy="${y(last.eq)}" r="4" fill="#1f2a44"><title>current $${last.eq.toFixed(2)}</title></circle>
    <text x="${pad.l}" y="${H - 6}" fill="#6a6a6a" font-size="11">open</text>
    <text x="${W - pad.r}" y="${H - 6}" fill="#6a6a6a" font-size="11" text-anchor="end">${utc(last.ts, false)}</text>
  </svg>`;
  let peak = -Infinity;
  const dds = points.map(p => { peak = Math.max(peak, p.eq); return (p.eq - peak) / peak; });
  const minDd = Math.min(0, ...dds);
  const ddMax = Math.max(0.02, -minDd);
  const dW = 820, dH = 64, dpad = {l: 54, r: 14, t: 8, b: 18};
  const dpW = dW - dpad.l - dpad.r, dpH = dH - dpad.t - dpad.b;
  const dy = v => dpad.t + dpH - ((-v / ddMax) * dpH);
  const ddArea = dds.map((v, i) => `${pad.l + (i / (points.length - 1 || 1)) * dpW},${dy(v)}`).join(' ');
  let ddgrid = '';
  for (let i = 0; i <= 4; i++) {
    const v = -ddMax * i / 4;
    ddgrid += `<line x1="${pad.l}" y1="${dy(v).toFixed(1)}" x2="${dW - dpad.r}" y2="${dy(v).toFixed(1)}" stroke="#e0d9c8" stroke-width="1"/>` +
      `<text x="${pad.l - 8}" y="${(dy(v) + 4).toFixed(1)}" fill="#6a6a6a" font-size="10" text-anchor="end">${(v * 100).toFixed(0)}%</text>`;
  }
  const ddSvg = `<svg class="spark" viewBox="0 0 ${dW} ${dH}" preserveAspectRatio="xMidYMid meet" style="margin-top:6px" aria-label="drawdown">
    ${ddgrid}
    <line x1="${pad.l}" y1="${dy(0)}" x2="${dW - dpad.r}" y2="${dy(0)}" stroke="#6a6a6a" stroke-width="1"/>
    <polygon points="${pad.l},${dy(0)} ${ddArea} ${dW - dpad.r},${dy(0)}" fill="#a93535" opacity=".18"/>
    <polyline points="${ddArea}" fill="none" stroke="#a93535" stroke-width="1.4"/>
    <text x="${pad.l}" y="${dH - 4}" fill="#6a6a6a" font-size="10">drawdown from peak</text>
  </svg>`;
  wrap.innerHTML = svg + ddSvg;
  $('chartlegend').textContent = `last point ${utc(last.ts)} · max drawdown ${(Math.min(...dds) * 100).toFixed(2)}% · ${points.length} points`;
  const tip = document.createElement('div');
  tip.className = 'tooltip';
  tip.style.display = 'none';
  wrap.appendChild(tip);
  const svgEl = wrap.querySelector('svg');
  svgEl.addEventListener('mousemove', ev => {
    const r = svgEl.getBoundingClientRect();
    const mx = (ev.clientX - r.left) / r.width * W;
    const i = Math.max(0, Math.min(points.length - 1, Math.round((mx - pad.l) / plotW * (points.length - 1))));
    const p = points[i];
    tip.style.display = 'block';
    tip.style.left = (x(i) / W * 100).toFixed(2) + '%';
    tip.style.top = '4px';
    tip.textContent = `${utc(p.ts)} · $${p.eq.toFixed(2)}${p.label ? ' · ' + p.label : ''}`;
  });
  svgEl.addEventListener('mouseleave', () => { tip.style.display = 'none'; });
}

function renderTrades() {
  const all = ALL_TRADES.slice().reverse(); // newest first
  const reasons = ['all', ...new Set(all.map(t => t.reason || 'other').filter(Boolean))];
  $('filters').innerHTML = reasons.map(r => `<button class="chip ${TRADE_FILTER === r ? 'on' : ''}" data-filter="${esc(r)}">${esc(r)}</button>`).join('');
  document.querySelectorAll('#filters .chip').forEach(b => {
    b.onclick = () => { TRADE_FILTER = b.dataset.filter; renderTrades(); };
  });
  const shown = all.filter(t => TRADE_FILTER === 'all' || (t.reason || 'other') === TRADE_FILTER);
  const st = window.__STATS || {};
  $('tradesum').innerHTML = `showing ${shown.length} of ${all.length} closed trades · paper fills · net ${usd(st.net_pnl)} · WR ${st.win_rate != null ? (st.win_rate * 100).toFixed(1) + '%' : '-'} · avg R ${rfmt(st.avg_r)} · PF ${st.profit_factor != null ? Number(st.profit_factor).toFixed(2) : '-'}`;
  if (!all.length) {
    $('trades').innerHTML = '<tr><td colspan="8" class="sub">no closed trades yet</td></tr>';
    return;
  }
  $('trades').innerHTML = shown.slice(0, 100).map(t => {
    const o = t.option || {};
    const r = t.r;
    const src = t.price_source || t.exit_price_source || '';
    const mode = t.real === true ? 'real' : 'paper';
    const badges = `<span class="btag">${mode}</span>` +
      (src && mode !== 'real' ? ` <span class="btag blue">${esc(src)}</span>` : '');
    return `<tr><td>${utc(t.closed)}</td>
    <td class="${t.side === 'long' ? 'g' : 'r'}">${t.side === 'long' ? 'BULL' : 'BEAR'}</td>
    <td>${o.symbol || t.asset || ''}${badges ? ' ' + badges : ''}</td>
    <td>${num(t.entry_px)} &rarr; ${num(t.exit_px)}</td>
    <td>${esc(t.reason || '')}</td>
    <td class="${r != null && r >= 0 ? 'g' : 'r'}">${rfmt(r)}</td>
    <td class="${(t.pnl || 0) >= 0 ? 'g' : 'r'}">${usd(t.pnl)}</td>
    <td>${t.equity_after != null ? '$' + Number(t.equity_after).toFixed(2) : '-'}</td></tr>`;
  }).join('');
}

function renderChat(msgs, serverNow) {
  const replied = new Set((msgs || []).filter(m => m.reply_to).map(m => m.reply_to));
  let awaiting = 0, html = '';
  (msgs || []).forEach(m => {
    const role = m.role || 'user';
    const tag = role === 'brain' ? '<span class="btag blue">Brain</span>' :
      role === 'bot' ? '<span class="btag">Instant</span>' : '';
    html += `<div class="bubble ${esc(role)}">${tag} ${esc(m.text || '')}</div>`;
    if (role === 'user' && !replied.has(m.id)) {
      awaiting++;
      const age = Math.max(0, serverNow - (m.ts || 0));
      html += `<div class="queued">waiting for the brain (${ageTxt(age)})</div>`;
    }
  });
  $('chatlog').innerHTML = html || '<div class="sub">no messages yet - say hi</div>';
  $('awaiting').textContent = awaiting ? `${awaiting} question(s) waiting for the brain` : 'no questions waiting';
}

function renderAll(s, hyps, trades) {
  window.__STATS = s.stats || {};
  SERVER_NOW = s.server_now || Date.now() / 1000;
  const hb = s.heartbeat || {};
  const st = s.stats || {};
  const goal = s.goal || {};
  const strat = s.strategy || {};
  const eng = strat.engine || {};
  const opts = strat.options || {};
  const refl = s.reflection || {};
  const fr = s.freshness || {};
  const tgt = float_or(goal.target_return_30d, 0.10);

  $('subtitle').textContent = `- ${hb.asset || ''} ${hb.instrument || ''} - ${hb.mode || ''} - ${strat.indicator || ''} ${versionLabel(strat.version)}`;
  const age = fr.heartbeat_age_s;
  const pill = !hb || age == null ? 'down' : age > 900 ? 'stale' : age > 90 ? 'delayed' : 'live';
  const ps = $('statuspill');
  ps.textContent = pill;
  ps.className = 'pill ' + pill;
  const pageAge = Math.max(0, Math.round(Date.now() / 1000 - SERVER_NOW));
  $('statusline').textContent = `Updated ${ageTxt(pageAge)} ago · data ${ageTxt(age)} old · last bar ${ageTxt(fr.bar_age_s)} old · prices ${dataSourceLabel(hb.price_source)}`;
  $('refreshline').textContent = 'refreshes every 15s';

  if (fr.stale && hb) {
    const b = $('banner');
    b.className = 'banner show warn';
    b.textContent = `worker heartbeat is ${ageTxt(age)} old - data may be stale or the worker may be between ticks.`;
  } else {
    $('banner').className = 'banner';
  }

  $('equity').textContent = usd(hb.equity != null ? hb.equity : st.equity_now);
  const eqRet = st.equity_return != null ? st.equity_return : 0;
  $('eqsub').textContent = `${st.n_trades} closed - ${pct(eqRet)} since $${num(st.equity_start, 0)}`;
  const pct_of_goal = Math.max(0, Math.min(100, (eqRet / tgt) * 100));
  $('goalbar').style.width = pct_of_goal + '%';
  $('goalsub').textContent = `target +${(tgt * 100).toFixed(0)}% / 30d - ${pct_of_goal.toFixed(0)}% of the way`;

  const sc = st.score != null ? st.score : 0;
  $('score').innerHTML = `<span class="${sc >= 0 ? 'g' : 'r'}">${signed(sc, 2)}</span>`;
  const sp = s.score_parts || {};
  $('scoreparts').innerHTML =
    compRow('return', `${(st.realized_return != null ? st.realized_return * 100 : 0).toFixed(2)}% / +${(tgt * 100).toFixed(0)}%`, sp.r) +
    compRow('drawdown', `${(st.max_drawdown != null ? st.max_drawdown * 100 : 0).toFixed(2)}% / ${((goal.max_drawdown != null ? goal.max_drawdown : 0.08) * 100).toFixed(0)}%`, sp.dd) +
    compRow('sharpe', `${fmt(st.sharpe, 2)} / ${fmt(goal.min_sharpe != null ? goal.min_sharpe : 1.2, 1)}`, sp.sh) +
    `<div class="contrib">0.5&middot;${fmt(sp.r, 2)} + 0.25&middot;${fmt(sp.dd, 2)} + 0.25&middot;${fmt(sp.sh, 2)} = <b>${signed(sc, 2)}</b></div>`;

  $('statsbig').textContent = st.win_rate != null ? (st.win_rate * 100).toFixed(0) + '% win' : '-';
  $('statssub').textContent = `${st.wins || 0}W / ${st.losses || 0}L - net ${usd(st.net_pnl)}`;
  $('statsminis').innerHTML =
    `<div class="mini"><span>avg R</span><b>${rfmt(st.avg_r)}</b></div>` +
    `<div class="mini"><span>total R</span><b>${rfmt(st.total_r)}</b></div>` +
    `<div class="mini"><span>profit factor</span><b>${st.profit_factor != null ? Number(st.profit_factor).toFixed(2) : '-'}</b></div>` +
    `<div class="mini"><span>best / worst R</span><b>${rfmt(st.best_r)} / ${rfmt(st.worst_r)}</b></div>` +
    `<div class="mini"><span>avg hold</span><b>${st.avg_hold_h != null ? Number(st.avg_hold_h).toFixed(1) + 'h' : '-'}</b></div>` +
    `<div class="mini"><span>peak / trough</span><b>$${num(st.peak_equity)} / $${num(st.trough_equity)}</b></div>`;

  const p = s.position;
  if (p) {
    const tag = p.side === 'long' ? 'BULL' : 'BEAR';
    $('pos').innerHTML = `<span class="${p.side === 'long' ? 'g' : 'r'}">${tag}</span> ${p.opt_type === 'put' ? 'PUT' : 'CALL'} (${p.side === 'long' ? 'long premium' : 'short premium'})`;
    let lines = `${esc(p.symbol || '')} · ${num(p.qty, 3)} ct @ ${num(p.entry_px)}<br>`;
    if (p.mark != null) lines += `mark ${num(p.mark)} · ${usd(p.unrealized)} unrealized` +
      (p.mark_source ? ` · mark ${dataSourceLabel(p.mark_source)}` : '') + `<br>`;
    else lines += `mark pending<br>`;
    lines += `stop ${num(p.stop_px)} · TP ${p.limit_px != null ? num(p.limit_px) : '-'}<br>`;
    lines += `risk to stop ${usd(p.risk_to_stop)}` + (p.to_tp != null ? ` · to TP ${usd(p.to_tp)}` : '') + `<br>`;
    lines += `entered ${utc(p.entry_ts)} · open ${ageTxt(p.open_age_s)}` +
      (p.mark_age_s != null ? ` · mark ${ageTxt(p.mark_age_s)} old` : '');
    $('posdetail').innerHTML = lines;
  } else {
    $('pos').textContent = 'flat';
    $('posdetail').textContent = 'no open paper position';
  }

  $('engine').textContent = `${strat.indicator || '-'} ${versionLabel(strat.version)}`;
  const rows = engineRows(eng);
  $('stratdetail').innerHTML =
    (rows.length ? rows.map(esc).join('<br>') + '<br>' : '') +
    `stop ${num(strat.stop_loss_pct, 1)}% of premium · TP ${fmt(eng.take_profit_rr != null ? eng.take_profit_rr : 2, 2)}R · spend ${num((strat.position_size_r != null ? strat.position_size_r * 100 : 0), 0)}%<br>` +
    `~${num(opts.moneyness_otm_pct != null ? opts.moneyness_otm_pct : 2.5, 1)}% OTM · min ${opts.min_dte != null ? opts.min_dte : 21} DTE`;

  const spPlain = $('strategyplain');
  if (spPlain) {
    spPlain.textContent = strat.indicator === 'momentum'
      ? 'Momentum enters when QQQ has a strong 12-bar move and stays on the same side of VWAP, skipping lunch; stop 50% of premium, target 2R.'
      : `The active engine is ${strat.indicator}; the parameters are shown below.`;
  }

  $('reflect').textContent = refl.due ? 'Review due' : 'Up to date';
  $('reflectsub').textContent = `${refl.trades_since != null ? refl.trades_since : 0} closed since the last review / every ${refl.every != null ? refl.every : 5}` +
    (refl.counter_mismatch ? ` · worker counter ${refl.counter}/${refl.every}` : '');
  $('reflectbar').style.width = Math.max(0, Math.min(100, ((refl.trades_since || 0) / (refl.every || 5)) * 100)) + '%';
  const last = refl.last;
  $('hypo').innerHTML = last
    ? `${isoUtc(last.ts)} - ${last.variable ? esc(last.variable) + ' ' + esc(last.old) + ' &rarr; ' + esc(last.new) : esc(last.reason || 'no change')}${last.expected ? '<br><span class="muted">expected: ' + esc(last.expected) + '</span>' : ''}`
    : 'no reflections logged yet';
  if (refl.counter_mismatch) {
    $('hypo').innerHTML += `<div class="warnline">The worker counter ${refl.counter}/${refl.every} disagrees with the log (${refl.trades_since} since the last review) - the review trigger may be stuck.</div>`;
  }
  $('reflectionpill').textContent = refl.due ? 'review due' : 'up to date';
  $('reflectionpill').className = 'pill ' + (refl.due ? 'delayed' : 'live');

  const hist = (hyps || []).slice().reverse(); // latest first
  $('histolog').innerHTML = hist.length
    ? hist.slice(0, 6).map(h => `${isoUtc(h.ts)} - ${h.variable ? esc(h.variable) + ' ' + esc(h.old) + ' &rarr; ' + esc(h.new) : esc(h.reason || h.action || 'no change')}${h.expected ? '<br><span class="muted">expected: ' + esc(h.expected) + '</span>' : ''}<br><span class="muted">score ${fmt(h.stats && h.stats.score, 3)} · ret ${h.stats && h.stats.realized_return != null ? (h.stats.realized_return * 100).toFixed(2) + '%' : '-'} · mdd ${h.stats && h.stats.max_drawdown != null ? (h.stats.max_drawdown * 100).toFixed(2) + '%' : '-'}</span></div>`).join('')
    : 'no reflections logged yet';
  const vers = (s.history || []);
  $('versionlog').innerHTML = vers.length
    ? '<br><b>versions:</b> ' + vers.map(v => `${versionLabel(v.version)} (${esc(v.indicator)})`).join(', ')
    : '<br><b>versions:</b> only the live ' + versionLabel(strat.version) + ' - no prior archive yet';

  const glance = $('glance');
  if (glance) {
    const pos = s.position;
    const lastTrade = ALL_TRADES.length ? ALL_TRADES[ALL_TRADES.length - 1] : null;
    const reasonMap = {signal_exit: 'signal exit', stop: 'stop', tp: 'target', expiry: 'expiry', session_flat: 'session close'};
    const lines = [];
    lines.push(`<div><b>Account:</b> $${num(hb.equity, 2)} · ${pct(st.equity_return)} since $${num(st.equity_start, 0)} · ${st.n_trades} closed · ${st.wins || 0}W/${st.losses || 0}L · net ${usd(st.net_pnl)} · score ${signed(st.score, 2)}</div>`);
    if (pos) {
      lines.push(`<div><b>Open:</b> ${pos.side === 'long' ? 'long' : 'short'} ${esc(pos.opt_type || 'option')} on ${esc(hb.asset || 'QQQ')} · mark ${num(pos.mark)} · unrealized ${usd(pos.unrealized)} · stop ${num(pos.stop_px)} · target ${num(pos.limit_px)}` +
        (pos.mark_source ? ` · mark ${dataSourceLabel(pos.mark_source)}` : '') + `</div>`);
    } else {
      lines.push(`<div><b>Open:</b> flat - no open paper position</div>`);
    }
    lines.push(`<div><b>Strategy:</b> ${versionLabel(strat.version)} ${esc(strat.indicator)} · spend ${num((strat.position_size_r || 0) * 100, 0)}% of equity · stop ${num(strat.stop_loss_pct, 0)}% of premium · target ${num(eng.take_profit_rr != null ? eng.take_profit_rr : 2, 1)}R</div>`);
    if (lastTrade) {
      const o = lastTrade.option || {};
      lines.push(`<div><b>Last trade:</b> ${lastTrade.side === 'long' ? 'Long' : 'Short'} ${esc(lastTrade.asset || hb.asset || '')} ${esc(o.opt_type || 'option')} · ${usd(lastTrade.pnl)} · ${esc(reasonMap[lastTrade.reason] || lastTrade.reason || '')}</div>`);
    } else {
      lines.push(`<div><b>Last trade:</b> none yet</div>`);
    }
    lines.push(`<div><b>Review:</b> ${refl.due ? 'review due' : 'no review due'} · ${refl.trades_since != null ? refl.trades_since : 0} closed since the last review / every ${refl.every || 5} · worker counter ${refl.counter}/${refl.every}</div>`);
    lines.push(`<div><b>Data:</b> ${fr.stale ? 'stale' : 'fresh'} · ${dataSourceLabel(hb.price_source)}` +
      (hb.options_source && hb.options_source !== hb.price_source
        ? ` · options ${dataSourceLabel(hb.options_source)}` : '') +
      ` · heartbeat ${ageTxt(fr.heartbeat_age_s)} old · last bar ${ageTxt(fr.bar_age_s)} old</div>`);
    glance.innerHTML = lines.map(l => `<div>${l}</div>`).join('');
  }

  const footer = $('footer');
  if (footer) {
    footer.textContent = `paper fills - prices ${dataSourceLabel(hb.price_source)}` +
      (hb.options_source && hb.options_source !== hb.price_source
        ? ` · options ${dataSourceLabel(hb.options_source)}` : '') +
      (hb.market_data_warning ? ' · Public unavailable, Yahoo fallback' : '') +
      ' - no live orders - timestamps UTC - refreshes every 15s';
  }
  renderChart(s.equity_points || []);
  renderTrades();
}

async function jget(u) { const r = await fetch(u); return r.json(); }

async function tick() {
  try {
    const [s, hyps, tr] = await Promise.all([jget('/api/status'), jget('/api/hypotheses'), jget('/api/trades')]);
    ALL_TRADES = tr || [];
    renderAll(s, hyps, ALL_TRADES);
  } catch (e) {
    const b = $('banner');
    b.className = 'banner show err';
    b.textContent = 'cannot reach worker state: ' + e.message + ' - retrying.';
  }
}

async function refreshChat() {
  try {
    const msgs = await jget('/api/chat');
    renderChat(msgs, SERVER_NOW);
  } catch (e) { /* keep the last chat */ }
}

async function sendChat(t) {
  t = (t || $('chatin').value).trim();
  if (!t) return;
  $('chatin').value = '';
  try {
    const r = await fetch('/api/chat', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({text: t})});
    const j = await r.json();
    if (j.error) { alert(j.error); return; }
    $('sendmsg').textContent = j.queued ? 'waiting for the brain - it replies within about a minute.' : 'answered instantly from live state.';
    setTimeout(() => { $('sendmsg').textContent = 'instant answers for account questions - anything else goes to the brain (replies within about a minute)'; }, 6000);
    refreshChat();
  } catch (e) { $('sendmsg').textContent = 'send failed: ' + e.message; }
}

tick();
setInterval(tick, 15000);
refreshChat();
setInterval(refreshChat, 10000);
const CHIPS = ['status', 'position', 'trades', 'goal score', 'how are we doing?', 'drawdown', 'strategy', 'why momentum?', 'risk & size', 'reflections', 'is data current?', 'help'];
$('chips').innerHTML = CHIPS.map(c => `<span class="pill" style="cursor:pointer" onclick="sendChat('${c.replace(/'/g, "\\'")}')">${c}</span>`).join('');
$('chatform').addEventListener('submit', e => { e.preventDefault(); sendChat(); });
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        route = self.path.split("?")[0].rstrip("/") or "/"
        try:
            if route == "/":
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif route == "/api/status":
                self._send(200, json.dumps(status_payload()))
            elif route == "/api/trades":
                stop_pct = float(_load_yaml("strategy.yaml").get("stop_loss_pct", 50.0))
                self._send(200, json.dumps(_annotate(_read_jsonl("trades.jsonl", 50), stop_pct)))
            elif route == "/api/hypotheses":
                self._send(200, json.dumps(_read_jsonl("hypotheses.jsonl", 20)))
            elif route == "/api/history":
                self._send(200, json.dumps(status_payload()["history"]))
            elif route == "/api/chat":
                self._send(200, json.dumps(_chat_messages(100)))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:  # dashboard must never kill the worker
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/api/chat":
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2000:
                self._send(413, {"error": "too large"})
                return
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            text = str(body.get("text", "")).strip()[:500]
            if not text:
                self._send(400, {"error": "empty message"})
                return
            now = time.time()
            while _recent_posts and now - _recent_posts[0] > 60:
                _recent_posts.pop(0)
            if len(_recent_posts) >= 20:
                self._send(429, {"error": "rate limit - try again in a minute"})
                return
            _recent_posts.append(now)

            mid = f"{int(now * 1000)}"
            _chat_append({"id": mid, "ts": int(now), "role": "user", "text": text})
            answer = _answer(text)
            if answer is not None:
                _chat_append({"id": mid + "b", "ts": int(now), "role": "bot",
                              "reply_to": mid, "text": answer})
                self._send(200, {"queued": False})
            else:
                self._send(200, {"queued": True})
        except Exception as e:
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def log_message(self, *args):
        pass  # keep Railway logs clean


def start(port=None):
    port = int(port or os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="dashboard").start()
    print(f"[dashboard] serving http://0.0.0.0:{port}/", flush=True)
    return server