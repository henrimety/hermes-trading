"""Price adapter. Free public data, no API keys required.

Equity/ETF symbols (no '/'): Yahoo Finance intraday bars via yfinance
(period auto-selected per interval; RTH bars only by default).
ccxt-style pairs (e.g. 'BTC/USDT'): ccxt public OHLCV via binance.

Bars are normalized to dicts: {"ts", "open", "high", "low", "close", "volume"}
with ts = bar-OPEN epoch seconds, newest last.
"""

from __future__ import annotations

import asyncio
import os

from . import SchemaError
from . import public as public_api

SCHEMA_VERSION = "1"
_YAHOO_PERIODS = {"1m": "5d", "2m": "5d", "5m": "30d", "15m": "60d", "1h": "730d"}


def _fetch_yahoo(asset, interval):
    import yfinance as yf

    period = _YAHOO_PERIODS.get(interval, "5d")
    hist = yf.Ticker(asset).history(period=period, interval=interval)
    if hist is None or hist.empty:
        raise RuntimeError(f"no intraday bars returned for {asset} ({interval})")
    hist = hist.reset_index()
    ts_col = next((c for c in ("Datetime", "Date", "index") if c in hist.columns), None)
    if ts_col is None:
        raise RuntimeError(f"unexpected yfinance index columns: {list(hist.columns)}")
    bars = []
    for _, row in hist.iterrows():
        o, h, l, c, v = (row["Open"], row["High"], row["Low"], row["Close"],
                         row.get("Volume", 0.0))
        if o != o or c != c:  # NaN guard
            continue
        bars.append({
            "ts": int(getattr(row[ts_col], "timestamp", lambda *a: row[ts_col])()),
            "open": float(o), "high": float(h), "low": float(l),
            "close": float(c), "volume": float(v or 0.0),
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "asset": asset,
        "source": "yahoo",
        "interval": interval,
        "bars": bars,
        "last_price": bars[-1]["close"] if bars else None,
    }


async def _fetch_ccxt(asset, interval):
    import ccxt.async_support as ccxt

    ex = ccxt.binance()
    try:
        ohlcv = await ex.fetch_ohlcv(asset, timeframe=interval, limit=500)
    finally:
        await ex.close()
    bars = [{
        "ts": int(c[0] // 1000) + 60 * {"1m": 1, "5m": 5, "15m": 15, "1h": 60}.get(interval, 1),
        "open": float(c[1]), "high": float(c[2]), "low": float(c[3]),
        "close": float(c[4]), "volume": float(c[5]),
    } for c in (ohlcv or [])]
    return {
        "schema_version": SCHEMA_VERSION,
        "asset": asset,
        "source": "binance",
        "interval": interval,
        "bars": bars,
        "last_price": bars[-1]["close"] if bars else None,
    }


def _public_enabled():
    return public_api.is_configured()


async def _fetch_public(asset, interval):
    payload = await public_api.fetch_bars(asset, interval)
    _validate(payload, asset, interval)
    return payload


def _validate(payload, asset, interval):
    if not isinstance(payload, dict):
        raise SchemaError("price payload is not a dict")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError(f"price schema_version {payload.get('schema_version')!r} != {SCHEMA_VERSION!r}")
    if payload.get("asset") != asset:
        raise SchemaError(f"price asset mismatch: {payload.get('asset')!r} != {asset!r}")
    if payload.get("interval") != interval:
        raise SchemaError(f"price interval mismatch: {payload.get('interval')!r} != {interval!r}")
    bars = payload.get("bars")
    if not isinstance(bars, list) or not bars:
        raise SchemaError("price payload has no bars")
    for b in bars[-5:]:  # spot-check the newest bars
        for k in ("ts", "open", "high", "low", "close"):
            if k not in b or not isinstance(b[k], (int, float)):
                raise SchemaError(f"bar missing field {k!r}: {b!r}")
    if not isinstance(payload.get("last_price"), (int, float)):
        raise SchemaError("price payload last_price missing")


async def fetch(asset, interval="1m"):
    interval = interval if interval in _YAHOO_PERIODS else "1m"
    if "/" not in asset and _public_enabled():
        try:
            return await _fetch_public(asset, interval)
        except Exception as exc:
            if os.getenv("MARKET_DATA_FALLBACK", "1") == "0":
                raise
            print(f"[price] Public failed, falling back to Yahoo: {exc}", flush=True)
            payload = await asyncio.to_thread(_fetch_yahoo, asset, interval)
            payload["source"] = "yahoo-fallback"
            payload["fallback_reason"] = str(exc)
            return payload
    if "/" in asset:
        payload = await _fetch_ccxt(asset, interval)
    else:
        payload = await asyncio.to_thread(_fetch_yahoo, asset, interval)
    _validate(payload, asset, interval)
    return payload
