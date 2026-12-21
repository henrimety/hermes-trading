"""Options adapter - free public data via Yahoo Finance option chains.

No greeks on the free feed, so "~25 delta" is approximated by moneyness:
default 2.5% OTM at the nearest expiry with at least `min_dte` days left
(>= 21 DTE skips the 0DTE/weekly trap). Quotes are ~15-min delayed
snapshots - fills at the mid are a paper-mode approximation.

Two modes:
  pick mode  - side='long' -> OTM call, side='short' -> OTM put
  quote mode - expiry+strike+opt_type given -> quote exactly that contract
               (used to manage an open position)
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from . import SchemaError
from . import public as public_api
from ..engines import to_ny  # reuse the NY/DST-safe clock

SCHEMA_VERSION = "1"


def _dte(expiry):
    exp = datetime.strptime(expiry, "%Y-%m-%d").date()
    today = to_ny(datetime.now(timezone.utc).timestamp()).date()
    return (exp - today).days


def _pick_contract(asset, spot, side, otm_pct, min_dte):
    import yfinance as yf

    tk = yf.Ticker(asset)
    expiries = list(tk.options or [])
    if not expiries:
        raise RuntimeError(f"no option expiries listed for {asset}")
    expiry = next((e for e in expiries if _dte(e) >= min_dte), expiries[-1])
    chain = tk.option_chain(expiry)
    opt_type = "call" if side == "long" else "put"
    df = chain.calls if opt_type == "call" else chain.puts
    if df is None or df.empty:
        raise RuntimeError(f"empty {opt_type} chain for {asset} {expiry}")
    target = spot * (1.0 + otm_pct) if opt_type == "call" else spot * (1.0 - otm_pct)
    df = df.copy()
    df["_dist"] = (df["strike"] - target).abs()
    for _, row in df.sort_values("_dist").head(4).iterrows():
        quote = _quote_row(row, expiry, opt_type)
        if quote is not None:
            return quote
    raise RuntimeError(f"no tradable OTM {opt_type} quote for {asset} {expiry}")


def _quote_spec(asset, expiry, strike, opt_type):
    import yfinance as yf

    chain = yf.Ticker(asset).option_chain(expiry)
    df = chain.calls if opt_type == "call" else chain.puts
    row = df[df["strike"] == float(strike)]
    if row is None or row.empty:
        raise RuntimeError(f"strike {strike} not listed for {asset} {expiry}")
    quote = _quote_row(row.iloc[0], expiry, opt_type)
    if quote is None:
        raise RuntimeError(f"stale/empty quote for {asset} {expiry} {strike}{opt_type[0].upper()}")
    return quote


def _num(x):
    try:
        f = float(x)
        return f if f == f else None  # NaN guard
    except (TypeError, ValueError):
        return None


def _quote_row(row, expiry, opt_type):
    bid = _num(row.get("bid"))
    ask = _num(row.get("ask"))
    last = _num(row.get("lastPrice"))
    strike = _num(row.get("strike"))
    if strike is None or ask is None or ask <= 0:
        return None
    mid = (bid + ask) / 2.0 if (bid is not None and bid > 0) else (last or 0.0)
    if mid is None or mid < 0.05:
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "asset": str(row.get("contractSymbol", "")),
        "expiry": expiry,
        "dte": _dte(expiry),
        "strike": strike,
        "opt_type": opt_type,
        "bid": round(bid, 4) if bid else None,
        "ask": round(ask, 4),
        "mid": round(mid, 4),
        "last": round(last, 4) if last else None,
        "volume": _num(row.get("volume")) or 0.0,
    }


def _validate(payload):
    if not isinstance(payload, dict):
        raise SchemaError("options payload is not a dict")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError("options schema_version mismatch")
    for k in ("expiry", "strike", "opt_type", "mid"):
        if k not in payload:
            raise SchemaError(f"options payload missing {k!r}")
    if not isinstance(payload["mid"], (int, float)) or payload["mid"] <= 0:
        raise SchemaError("options mid must be a positive number")
    if payload["opt_type"] not in ("call", "put"):
        raise SchemaError("options opt_type must be 'call' or 'put'")


def _public_enabled():
    return public_api.is_configured()


async def _fetch_yahoo(asset, spot, side=None, otm_pct=0.025, min_dte=21,
                expiry=None, strike=None, opt_type=None):
    """Pick a new OTM contract (side='long' -> call, 'short' -> put) or
    quote an exact contract (expiry + strike + opt_type)."""
    if expiry and strike and opt_type:
        payload = await asyncio.to_thread(_quote_spec, asset, expiry, strike, opt_type)
    elif side in ("long", "short"):
        payload = await asyncio.to_thread(_pick_contract, asset, spot, side,
                                          otm_pct, min_dte)
    else:
        raise SchemaError("options fetch needs side, or expiry+strike+opt_type")
    payload.setdefault("source", "yahoo")
    payload.setdefault("as_of", int(datetime.now(timezone.utc).timestamp()))
    _validate(payload)
    return payload


async def fetch(asset, spot, side=None, otm_pct=0.025, min_dte=21,
                expiry=None, strike=None, opt_type=None):
    """Public.com real-time quotes when configured, else the Yahoo fallback.

    Public is a market-data source only; this module never places orders.
    """
    if _public_enabled():
        try:
            if expiry and strike and opt_type:
                return await public_api.fetch_option_quote(asset)
            if side in ("long", "short"):
                return await public_api.fetch_option_pick(
                    asset, spot, side, otm_pct, min_dte
                )
        except Exception as exc:
            if os.getenv("MARKET_DATA_FALLBACK", "1") == "0":
                raise
            print(f"[options] Public failed, falling back to Yahoo: {exc}",
                  flush=True)
            payload = await _fetch_yahoo(asset, spot, side=side,
                                        otm_pct=otm_pct, min_dte=min_dte,
                                        expiry=expiry, strike=strike,
                                        opt_type=opt_type)
            payload["source"] = "yahoo-fallback"
            payload["fallback_reason"] = str(exc)
            return payload
    return await _fetch_yahoo(asset, spot, side=side, otm_pct=otm_pct,
                             min_dte=min_dte, expiry=expiry, strike=strike,
                             opt_type=opt_type)
