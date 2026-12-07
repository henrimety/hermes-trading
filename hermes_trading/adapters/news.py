"""News adapter. Free by default via Yahoo Finance headlines; premium
override with NEWS_API_KEY (newsapi.org)."""

from __future__ import annotations

import asyncio
import os

import httpx

from . import SchemaError

SCHEMA_VERSION = "1"
MAX_HEADLINES = 10


def _title_of(item):
    if not isinstance(item, dict):
        return None
    if isinstance(item.get("title"), str):
        return item["title"]
    content = item.get("content") or {}
    if isinstance(content, dict) and isinstance(content.get("title"), str):
        return content["title"]
    return None


def _fetch_yahoo(asset):
    import yfinance as yf

    try:
        news = yf.Ticker(asset).news or []
    except Exception:
        news = []
    return [t for t in (_title_of(n) for n in news) if t][:MAX_HEADLINES]


async def _fetch_newsapi(asset, key):
    q = asset.split("/")[0]
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(
            "https://newsapi.org/v2/everything",
            params={"q": q, "pageSize": MAX_HEADLINES, "language": "en",
                    "sortBy": "publishedAt", "apiKey": key},
        )
        r.raise_for_status()
        articles = r.json().get("articles") or []
    return [a.get("title") for a in articles if a.get("title")]


async def fetch(asset):
    key = os.environ.get("NEWS_API_KEY", "").strip()
    if key:
        headlines = await _fetch_newsapi(asset, key)
        source = "newsapi"
    else:
        headlines = await asyncio.to_thread(_fetch_yahoo, asset)
        source = "yahoo"
    payload = {"schema_version": SCHEMA_VERSION, "asset": asset,
               "source": source, "count": len(headlines), "headlines": headlines}
    _validate(payload)
    return payload


def _validate(payload):
    if not isinstance(payload, dict):
        raise SchemaError("news payload is not a dict")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError("news schema_version mismatch")
    if not isinstance(payload.get("headlines"), list):
        raise SchemaError("news payload missing headlines list")
