"""24/7 paper-trading loop.

Every tick (60s): fetch price data, evaluate the strategy in strategy.yaml
(RSI or EMA-RTH engine), manage one paper position, log closed trades to
log, write state/heartbeat.json. Per-adapter retries (3,
exponential backoff). Backs off for 5 minutes after 5 consecutive failed
ticks instead of exiting, so the dashboard stays up; schema violations
halt immediately.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import engines
from .adapters import macro as macro_adapter
from .adapters import news as news_adapter
from .adapters import onchain as onchain_adapter
from .adapters import options as options_adapter
from .adapters import price as price_adapter
from .adapters import SchemaError

STATE = Path(__file__).resolve().parents[1] / "state"
TICK_SECONDS = 60
MAX_CONSECUTIVE_FAILURES = 5
CONTEXT_EVERY_TICKS = 15
RETRIES = 3
INTERVAL_SEC = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch():
    return int(time.time())


def _read_json(name, default):
    p = STATE / name
    if not p.exists():
        return default
    with open(p) as f:
        return json.load(f)


def _write_json(name, data):
    with open(STATE / name, "w") as f:
        json.dump(data, f, indent=2)


def _load_yaml(name):
    with open(STATE / name) as f:
        return yaml.safe_load(f) or {}


def _append_jsonl(name, obj):
    with open(STATE / name, "a") as f:
        f.write(json.dumps(obj) + "\n")


def read_trades():
    p = STATE / "trades.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


async def _retry(coro_factory, name):
    delay = 1.0
    last = None
    for attempt in range(1, RETRIES + 1):
        try:
            return await coro_factory()
        except Exception as e:
            last = e
            print(f"[{name}] attempt {attempt}/{RETRIES} failed: {e}", flush=True)
            if attempt < RETRIES:
                await asyncio.sleep(delay)
                delay *= 2
    raise last


def _interval_for(strategy):
    indicator = strategy.get("entry", {}).get("indicator", "rsi")
    return "5m" if indicator in ("ema_rth", "momentum", "ema_pullback") else "1m"


def _size(equity, strategy):
    """qty such that a full stop-out loses position_size_r * 1% of equity
    (1R = 1% of equity; position_size_r = 0.5 -> risk 0.5% per trade)."""
    stop_frac = float(strategy.get("stop_loss_pct", 2.0)) / 100.0
    risk_frac = float(strategy.get("position_size_r", 0.5)) * 0.01
    return (equity * risk_frac) / stop_frac, stop_frac


def _open_position(asset, side, px, strategy, indicator, rsi_now):
    equity = _read_json("equity.json", {"equity": 10000.0}).get("equity", 10000.0)
    qty, stop_frac = _size(equity, strategy)
    stop_px = px * (1 - stop_frac) if side == "long" else px * (1 + stop_frac)
    limit_px = None
    if indicator in ("ema_rth", "momentum", "ema_pullback"):
        block = strategy.get(indicator) or {}
        rr = float(block.get("take_profit_rr", 2.0))
        dist = abs(px - stop_px)
        limit_px = px + dist * rr if side == "long" else px - dist * rr
    pos = {"asset": asset, "instrument": "equity", "side": side,
           "qty": round(qty, 6), "multiplier": 1,
           "dir_sign": 1 if side == "long" else -1, "entry_px": px,
           "entry_ts": _epoch(), "stop_px": stop_px, "limit_px": limit_px,
           "equity_at_entry": equity, "indicator": indicator,
           "rsi_entry": round(rsi_now, 2) if rsi_now is not None else None,
           "price_source": None, "fill_type": "paper_fill", "real": False}
    _write_json("position.json", pos)
    tp = f" TP {limit_px:.2f}" if limit_px else ""
    print(f"[trade] OPEN {side} {pos['qty']} {asset} @ {px:.2f} | SL {stop_px:.2f}{tp}",
          flush=True)
    return pos


def _close_position(pos, px, reason, price_source=None):
    multiplier = pos.get("multiplier", 1)
    dir_sign = pos.get("dir_sign", 1 if pos["side"] == "long" else -1)
    pnl = (px - pos["entry_px"]) * pos["qty"] * multiplier * dir_sign
    eq = _read_json("equity.json", {"equity": 10000.0})
    eq["equity"] = eq.get("equity", 10000.0) + pnl
    _write_json("equity.json", eq)
    trade = {"opened": pos["entry_ts"], "closed": _epoch(), "asset": pos["asset"],
             "instrument": pos.get("instrument", "equity"),
             "side": pos["side"], "qty": pos["qty"], "entry_px": pos["entry_px"],
             "exit_px": px, "reason": reason, "pnl": round(pnl, 2),
             "pnl_pct": round(pnl / pos["equity_at_entry"], 6),
             "equity_after": round(eq["equity"], 2),
             "indicator": pos["indicator"], "rsi_entry": pos.get("rsi_entry"),
             "option": pos.get("option"),
             "price_source": pos.get("price_source"),
             "exit_price_source": price_source,
             "fill_type": pos.get("fill_type", "paper_mid"),
             "real": bool(pos.get("real", False))}
    _append_jsonl("trades.jsonl", trade)
    _write_json("position.json", None)
    counters = _read_json("counters.json", {})
    counters["trades_since_reflection"] = counters.get("trades_since_reflection", 0) + 1
    _write_json("counters.json", counters)
    print(f"[trade] CLOSE {pos['side']} @ {px:.2f} ({reason}) | pnl {pnl:+.2f} | "
          f"equity {eq['equity']:.2f}", flush=True)
    return trade


def _newest_closed_bars(bars, interval_sec):
    """Drop a still-forming final bar if the adapter returned one."""
    now = _epoch()
    if bars and bars[-1]["ts"] + interval_sec > now:
        return bars[:-1]
    return bars


async def _tick_options(asset, strategy, goal, indicator, bars, last, counters):
    """Options execution: signals on the UNDERLYING chart, single-leg long
    options (call on a long signal, put on a short signal), snapshot-mid
    fills from the delayed free chain. Exits: premium stop, TP bracket
    (ema_rth), expiry, engine signal-exit. Paper sizing allows fractional
    contracts; real fills are whole contracts - at $500 equity a real
    account can often only afford zero or one."""
    opt_cfg = strategy.get("options") or {}
    otm_pct = float(opt_cfg.get("moneyness_otm_pct", 2.5)) / 100.0
    min_dte = int(opt_cfg.get("min_dte", 21))
    stop_frac = float(strategy.get("stop_loss_pct", 50.0)) / 100.0
    spend_frac = float(strategy.get("position_size_r", 0.2))
    rr = None
    if indicator != "rsi":
        rr = float((strategy.get(indicator) or {}).get("take_profit_rr", 2.0))

    pos = _read_json("position.json", None)
    signal = None
    engine_exit = False
    rsi_now = None
    quote_source = None
    quote_as_of = None
    new_bar = last["ts"] != counters.get("last_bar_ts", 0)

    # universal day-trading guard: any position carried past the session
    # (or into a new day's first bar, with RTH-only data) is closed
    if pos is not None and engines.session_flat(bars):
        engine_exit = True

    # engine layer on the underlying
    if indicator == "rsi":
        closes = [b["close"] for b in bars]
        rs = engines.rsi_series(closes)
        rsi_now = rs[-1] if rs else None
        if pos is not None and engines.rsi_exit_signal(closes):
            engine_exit = True
        if pos is None:
            signal = engines.rsi_entry_signal(closes, strategy)
    elif new_bar:
        if indicator == "ema_rth":
            A = engines.ema_rth_analyze(bars, strategy.get("ema_rth") or {})
            i = len(bars) - 1
            if pos is None:
                if A["long_cond"][i]:
                    signal = "long"
                elif A["short_cond"][i]:
                    signal = "short"
        else:
            # momentum / ema_pullback (bar-close engines, bracket exits)
            if pos is None:
                signal = engines.entry_signal(bars, strategy)
        counters["last_bar_ts"] = last["ts"]

    # manage the open option position on a fresh snapshot quote
    if pos is not None:
        spec = pos.get("option") or {}
        try:
            quote = await _retry(lambda: options_adapter.fetch(
                asset, last["close"], side=None,
                expiry=spec.get("expiry"), strike=spec.get("strike"),
                opt_type=spec.get("opt_type")), "options")
        except Exception as e:
            # A stale/illiquid chain must not take down the 24/7 worker or
            # its dashboard; skip management and retry on the next tick.
            print(f"[options] management skipped, will retry: {e}", flush=True)
            return rsi_now, None, None
        mid = quote["mid"]
        quote_source = quote.get("source")
        quote_as_of = quote.get("as_of")
        pos["last_mark"] = round(mid, 4)
        pos["last_mark_ts"] = _epoch()
        pos["last_mark_source"] = quote.get("source")
        pos["last_mark_as_of"] = quote.get("as_of")
        _write_json("position.json", pos)
        if mid <= pos["stop_px"]:
            _close_position(pos, mid, "stop", quote.get("source"))
        elif pos.get("limit_px") is not None and mid >= pos["limit_px"]:
            _close_position(pos, mid, "target", quote.get("source"))
        elif int(quote.get("dte", 99)) <= 0:
            _close_position(pos, mid, "expiry", quote.get("source"))
        elif engine_exit:
            _close_position(pos, mid, "signal_exit", quote.get("source"))
    elif signal is not None:
        try:
            quote = await _retry(lambda: options_adapter.fetch(
                asset, last["close"], side=signal, otm_pct=otm_pct,
                min_dte=min_dte), "options")
        except Exception as e:
            print(f"[options] entry skipped, will retry: {e}", flush=True)
            return rsi_now, None, None
        mid = quote["mid"]
        quote_source = quote.get("source")
        quote_as_of = quote.get("as_of")
        equity = _read_json("equity.json", {"equity": 500.0}).get("equity", 500.0)
        contracts = (equity * spend_frac) / (mid * 100.0)
        if contracts <= 0:
            print(f"[options] {signal} signal - premium {mid:.2f} unaffordable at "
                  f"spend {spend_frac:.0%} of ${equity:.2f}; skipped", flush=True)
        else:
            stop_px = mid * (1.0 - stop_frac)
            limit_px = (mid + (mid - stop_px) * rr) if rr is not None else None
            pos = {
                "asset": asset, "instrument": "option", "side": signal,
                "qty": round(contracts, 6), "multiplier": 100, "dir_sign": 1,
                "entry_px": mid, "entry_ts": _epoch(), "stop_px": stop_px,
                "limit_px": limit_px, "equity_at_entry": equity,
                "indicator": indicator,
                "rsi_entry": round(rsi_now, 2) if rsi_now is not None else None,
                "option": {"expiry": quote["expiry"], "strike": quote["strike"],
                           "opt_type": quote["opt_type"],
                           "symbol": quote.get("asset")},
                "price_source": quote.get("source"),
                "fill_type": "paper_mid",
                "real": False,
            }
            pos["last_mark"] = round(mid, 4)
            pos["last_mark_ts"] = _epoch()
            pos["last_mark_source"] = quote.get("source")
            pos["last_mark_as_of"] = quote.get("as_of")
            _write_json("position.json", pos)
            tp = f" TP {limit_px:.2f}" if limit_px else ""
            print(f"[trade] OPEN {signal} {quote.get('asset')} "
                  f"{contracts:.2f}ct @ {mid:.2f} | SL {stop_px:.2f}{tp}",
                  flush=True)
    return rsi_now, quote_source, quote_as_of


async def tick(asset):
    strategy = _load_yaml("strategy.yaml")
    goal = _load_yaml("goal.yaml")
    indicator = strategy.get("entry", {}).get("indicator", "rsi")
    interval = _interval_for(strategy)
    interval_sec = INTERVAL_SEC.get(interval, 60)

    px = await _retry(lambda: price_adapter.fetch(asset, interval), "price")
    bars = _newest_closed_bars(px["bars"], interval_sec)
    if not bars:
        raise RuntimeError("no closed bars in price payload")
    last = bars[-1]
    last_price = last["close"]

    counters = _read_json("counters.json", {"ticks": 0, "trades_since_reflection": 0})
    counters["ticks"] = counters.get("ticks", 0) + 1
    rsi_now = None
    opt_source = None
    opt_as_of = None
    instrument = goal.get("instrument", "equity")

    if instrument == "options":
        rsi_now, opt_source, opt_as_of = await _tick_options(
            asset, strategy, goal, indicator, bars, last, counters
        )
    elif indicator == "ema_rth":
        cfg = strategy.get("ema_rth") or {}
        A = engines.ema_rth_analyze(bars, cfg)
        i = len(bars) - 1
        if last["ts"] != counters.get("last_bar_ts", 0):  # a new closed bar
            pos = _read_json("position.json", None)
            if pos is not None:
                hit = None
                if pos.get("limit_px") is not None:
                    hit = engines.tv_path_exit(pos["side"], last,
                                               pos["stop_px"], pos["limit_px"])
                if not A["in_rth"][i] or A["rth_open"][i]:
                    _close_position(pos, last["close"], "rth_close")
                elif hit == "stop":
                    _close_position(pos, pos["stop_px"], "stop")
                elif hit == "target":
                    _close_position(pos, pos["limit_px"], "target")
            if _read_json("position.json", None) is None:
                if A["long_cond"][i]:
                    _open_position(asset, "long", last["close"], strategy, "ema_rth", None)
                elif A["short_cond"][i]:
                    _open_position(asset, "short", last["close"], strategy, "ema_rth", None)
            counters["last_bar_ts"] = last["ts"]
    elif indicator == "rsi":
        closes = [b["close"] for b in bars]
        rs = engines.rsi_series(closes)
        rsi_now = rs[-1] if rs else None
        pos = _read_json("position.json", None)
        if pos is not None:
            if pos["side"] == "long" and last_price <= pos["stop_px"]:
                _close_position(pos, pos["stop_px"], "stop")
            elif pos["side"] == "short" and last_price >= pos["stop_px"]:
                _close_position(pos, pos["stop_px"], "stop")
            elif engines.rsi_exit_signal(closes):
                _close_position(pos, last_price, "rsi_exit")
        if _read_json("position.json", None) is None:
            sig = engines.rsi_entry_signal(closes, strategy)
            if sig:
                _open_position(asset, sig, last_price, strategy, "rsi", rsi_now)
    else:
        # momentum / ema_pullback on 5m bars (equity mode, bracket exits)
        if last["ts"] != counters.get("last_bar_ts", 0):
            pos = _read_json("position.json", None)
            if pos is not None:
                hit = None
                if pos.get("limit_px") is not None:
                    hit = engines.tv_path_exit(pos["side"], last,
                                               pos["stop_px"], pos["limit_px"])
                if engines.session_flat(bars):
                    _close_position(pos, last["close"], "day_close")
                elif hit == "stop":
                    _close_position(pos, pos["stop_px"], "stop")
                elif hit == "target":
                    _close_position(pos, pos["limit_px"], "target")
            if _read_json("position.json", None) is None:
                sig = engines.entry_signal(bars, strategy)
                if sig:
                    _open_position(asset, sig, last["close"], strategy,
                                   indicator, None)
            counters["last_bar_ts"] = last["ts"]

    # optional context every N ticks - failures are tolerated, not fatal
    context = None
    if counters["ticks"] % CONTEXT_EVERY_TICKS == 1:
        try:
            news = await _retry(lambda: news_adapter.fetch(asset), "news")
            macro = await _retry(lambda: macro_adapter.fetch(), "macro")
            chain = await _retry(lambda: onchain_adapter.fetch(asset), "onchain")
            context = {
                "news_count": news.get("count"),
                "macro": {k: macro.get(k) for k in ("vix", "dxy", "yield_10y")},
                "onchain_available": chain.get("available"),
            }
        except Exception as e:
            print(f"[context] skipped this cycle: {e}", flush=True)

    _write_json("counters.json", counters)
    equity = _read_json("equity.json", {"equity": 10000.0}).get("equity", 10000.0)
    tsr = counters.get("trades_since_reflection", 0)
    reflection_every = int(goal.get("reflection_every", 5) or 5)
    heartbeat = {
        "ts": _now(), "asset": asset, "instrument": instrument,
        "mode": os.environ.get("HERMES_TRADING_MODE", "paper"),
        "indicator": indicator, "interval": interval,
        "last_price": last_price,
        "rsi": round(rsi_now, 2) if rsi_now is not None else None,
        "price_source": px.get("source"),
        "price_as_of": px.get("as_of"),
        "options_source": opt_source,
        "options_as_of": opt_as_of,
        "market_data_warning": px.get("fallback_reason"),
        "position": _read_json("position.json", None),
        "equity": round(equity, 2),
        "closed_trades": len(read_trades()),
        "trades_since_reflection": tsr,
        "reflection_due": tsr >= reflection_every,
        "last_bar_ts": last["ts"],
        "context": context,
    }
    _write_json("heartbeat.json", heartbeat)
    return heartbeat


async def main_loop(asset, once=False):
    failures = 0
    while True:
        try:
            hb = await tick(asset)
            failures = 0
            pos = hb["position"]
            pos_txt = "flat" if pos is None else f"{pos['side']} {pos['qty']:.2f}"
            due = " | REFLECTION DUE" if hb["reflection_due"] else ""
            print(f"[heartbeat] {hb['ts']} {asset} px={hb['last_price']:.2f} "
                  f"rsi={hb['rsi']} pos={pos_txt} eq=${hb['equity']:.2f}{due}",
                  flush=True)
        except SchemaError as e:
            print(f"[fatal] adapter schema violation - halting loop: {e}", flush=True)
            raise
        except Exception as e:
            failures += 1
            print(f"[tick] failure {failures}/{MAX_CONSECUTIVE_FAILURES}: "
                  f"{type(e).__name__}: {e}", flush=True)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                if once:
                    print("[fatal] circuit breaker tripped after "
                          f"{MAX_CONSECUTIVE_FAILURES} consecutive failures",
                          flush=True)
                    raise
                print(f"[warn] circuit breaker reached after "
                      f"{MAX_CONSECUTIVE_FAILURES} failures; staying up and "
                      f"retrying in 5 minutes", flush=True)
                failures = 0
                await asyncio.sleep(300)
                continue
        if once:
            break
        await asyncio.sleep(TICK_SECONDS)
