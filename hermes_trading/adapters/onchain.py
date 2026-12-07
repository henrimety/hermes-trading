"""On-chain adapter. Only meaningful for crypto assets - reports
available=false for equities. Free public endpoint (mempool.space) with a
Glassnode key override via GLASSNODE_API_KEY."""

from __future__ import annotations

import os

import httpx

from . import SchemaError

SCHEMA_VERSION = "1"


async def fetch(asset):
    if "/" not in asset:
        payload = {"schema_version": SCHEMA_VERSION, "asset": asset,
                   "available": False, "data": None}
    elif "BTC" in asset.upper():
        key = os.environ.get("GLASSNODE_API_KEY", "").strip()
        if key:
            url = ("https://api.glassnode.com/v1/metrics/addresses/active_count"
                   "?a=BTC&s=24h")
            r = await _get(url, headers={"x-api-key": key})
            data = {"active_addresses": r.get("v")}
        else:
            fees = await _get("https://mempool.space/api/v1/fees/recommended")
            data = {"fastest_fee_sats_vb": fees.get("fastestFee")}
        payload = {"schema_version": SCHEMA_VERSION, "asset": asset,
                   "available": True, "data": data}
    else:
        payload = {"schema_version": SCHEMA_VERSION, "asset": asset,
                   "available": False, "data": None}
    _validate(payload)
    return payload


async def _get(url, headers=None):
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(url, headers=headers or {})
        r.raise_for_status()
        return r.json()


def _validate(payload):
    if not isinstance(payload, dict):
        raise SchemaError("onchain payload is not a dict")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError("onchain schema_version mismatch")
    if "available" not in payload:
        raise SchemaError("onchain payload missing 'available'")
