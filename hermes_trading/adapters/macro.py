"""Macro adapter. Free public data via Yahoo Finance reference tickers:
VIX (^VIX), dollar index (DX-Y.NYB), 10y yield (^TNX)."""

from __future__ import annotations

import asyncio

from . import SchemaError

SCHEMA_VERSION = "1"
_TICKERS = {"vix": "^VIX", "dxy": "DX-Y.NYB", "yield_10y": "^TNX"}


def _snapshot():
    import yfinance as yf

    out = {}
    for key, sym in _TICKERS.items():
        try:
            h = yf.Ticker(sym).history(period="5d", interval="1d")
            out[key] = float(h["Close"].iloc[-1]) if not h.empty else None
        except Exception:
            out[key] = None
    return out


async def fetch():
    snap = await asyncio.to_thread(_snapshot)
    payload = {"schema_version": SCHEMA_VERSION, **snap}
    _validate(payload)
    return payload


def _validate(payload):
    if not isinstance(payload, dict):
        raise SchemaError("macro payload is not a dict")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError("macro schema_version mismatch")
    for k in _TICKERS:
        if k not in payload:
            raise SchemaError(f"macro payload missing {k!r}")
