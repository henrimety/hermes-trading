"""Public.com market-data adapter (read-only).

Uses the Public Trading API for real-time quotes/historical bars and option
chains. This module never places orders. The worker uses it for prices and
option marks; trade execution remains paper unless a separate live-execution
build is explicitly enabled.

Auth: generate a secret key in Public -> Account Settings -> Security -> API,
then set PUBLIC_API_SECRET. Set PUBLIC_ACCOUNT_ID only if the account has
multiple accounts and you need a specific one. Set MARKET_DATA_SOURCE=yahoo
to force the legacy Yahoo path. Set MARKET_DATA_FALLBACK=0 to stop silently
falling back to Yahoo when Public fails.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from ..engines import to_ny

SCHEMA_VERSION = "1"
DEFAULT_BASE_URL = "https://api.public.com"
OSI_RE = re.compile(
    r"^(?P<underlying>[A-Z0-9]{1,8})(?P<yy>\d{2})(?P<mm>\d{2})(?P<dd>\d{2})"
    r"(?P<cp>[CP])(?P<strike>\d{8})$"
)


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _ts(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _dte(expiry: str) -> int:
    try:
        exp = datetime.strptime(expiry, "%Y-%m-%d").date()
    except ValueError:
        return 0
    return (exp - to_ny(datetime.now(timezone.utc).timestamp()).date()).days


def _osi(symbol: str) -> tuple[str, str, float] | None:
    """Return (underlying, expiry, strike) for an OSI option symbol."""
    m = OSI_RE.match(str(symbol or "").upper())
    if not m:
        return None
    expiry = f"20{m.group('yy')}-{m.group('mm')}-{m.group('dd')}"
    strike = int(m.group("strike")) / 10000.0
    return m.group("underlying"), expiry, strike


def _parse_quote(
    quote: dict,
    *,
    expiry: str | None = None,
    opt_type: str | None = None,
    source: str = "public",
) -> dict | None:
    if not isinstance(quote, dict):
        return None
    if quote.get("outcome") not in (None, "SUCCESS"):
        return None
    instrument = quote.get("instrument") or {}
    symbol = str(instrument.get("symbol") or quote.get("symbol") or "")
    parsed = _osi(symbol)
    detail = quote.get("optionDetails") or {}
    strike = _num(detail.get("strikePrice"))
    if strike is None and parsed:
        strike = parsed[2]
    if expiry is None and parsed:
        expiry = parsed[1]
    if opt_type is None and parsed:
        m = OSI_RE.match(symbol.upper())
        opt_type = "call" if m and m.group("cp") == "C" else ("put" if m else None)
    if strike is None or expiry is None or opt_type not in ("call", "put"):
        return None
    last = _num(quote.get("last"))
    bid = _num(quote.get("bid"))
    ask = _num(quote.get("ask"))
    mid = _num(detail.get("midPrice"))
    if mid is None and bid is not None and ask is not None:
        mid = (bid + ask) / 2.0
    if mid is None:
        mid = last
    if mid is None or mid <= 0:
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "asset": symbol,
        "expiry": expiry,
        "dte": _dte(expiry),
        "strike": round(strike, 4),
        "opt_type": opt_type,
        "bid": round(bid, 4) if bid is not None else None,
        "ask": round(ask, 4) if ask is not None else None,
        "mid": round(mid, 4),
        "last": round(last, 4) if last is not None else None,
        "volume": _num(quote.get("volume")) or 0.0,
        "source": source,
        "as_of": quote.get("lastTimestamp") or quote.get("bidTimestamp")
        or quote.get("askTimestamp"),
    }


def _parse_bars(
    payload: dict,
    *,
    asset: str,
    interval: str,
    source: str = "public",
) -> dict:
    sections = payload or {}
    bars_raw = None
    for key in ("regularMarket", "preMarket", "afterMarket"):
        section = sections.get(key) or {}
        if isinstance(section, dict) and section.get("bars"):
            bars_raw = section["bars"]
            break
    if not bars_raw:
        raise RuntimeError(f"Public bars response has no regular-market bars for {asset}")
    bars = []
    for row in bars_raw:
        ts = _ts(row.get("timestamp"))
        o, h, low, c = (_num(row.get("open")), _num(row.get("high")),
                        _num(row.get("low")), _num(row.get("close")))
        if ts is None or None in (o, h, low, c):
            continue
        bars.append({
            "ts": ts,
            "open": o, "high": h, "low": low, "close": c,
            "volume": _num(row.get("volume")) or _num(row.get("value")) or 0.0,
        })
    if not bars:
        raise RuntimeError(f"Public bars response had no usable bars for {asset}")
    bars.sort(key=lambda b: b["ts"] if b["ts"] is not None else 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "asset": asset,
        "source": source,
        "interval": interval,
        "bars": bars,
        "last_price": bars[-1]["close"],
        "as_of": bars[-1]["ts"],
    }


async def fetch_bars(asset: str, interval: str = "5m") -> dict:
    client = get_client()
    if client is None:
        raise RuntimeError("Public market data is not configured")
    candidates = {
        "1m": (("DAY", "ONE_MINUTE"), ("WEEK", "ONE_MINUTE")),
        "5m": (("WEEK", "FIVE_MINUTES"), ("DAY", "FIVE_MINUTES")),
        "15m": (("WEEK", "FIFTEEN_MINUTES"), ("DAY", "FIFTEEN_MINUTES")),
        "1h": (("WEEK", "ONE_HOUR"), ("DAY", "ONE_HOUR")),
    }.get(interval, (("DAY", "FIVE_MINUTES"),))
    last_error: Exception | None = None
    for period, aggregation in candidates:
        try:
            payload = await client.bars("EQUITY", asset, period, aggregation)
            return _parse_bars(payload, asset=asset, interval=interval,
                              source="public")
        except Exception as exc:
            last_error = exc
    raise last_error or RuntimeError(f"Public bars failed for {asset} ({interval})")


async def fetch_option_quote(asset: str) -> dict:
    client = get_client()
    if client is None:
        raise RuntimeError("Public market data is not configured")
    quotes = await client.quotes([{"symbol": asset, "type": "OPTION"}])
    for quote in quotes:
        parsed = _parse_quote(quote, source="public")
        if parsed is not None:
            return parsed
    raise RuntimeError(f"no usable Public option quote for {asset}")


async def fetch_option_pick(
    asset: str,
    spot: float,
    side: str,
    otm_pct: float = 0.025,
    min_dte: int = 21,
) -> dict:
    client = get_client()
    if client is None:
        raise RuntimeError("Public market data is not configured")
    expirations = await client.option_expirations(asset)
    if not expirations:
        raise RuntimeError(f"Public returned no option expirations for {asset}")
    eligible = sorted(e for e in expirations if _dte(e) >= min_dte)
    if not eligible:
        raise RuntimeError(f"no Public expiration at or beyond {min_dte} DTE for {asset}")
    expiry = eligible[0]
    calls, puts = await client.option_chain(asset, expiry)
    opt_type = "call" if side == "long" else "put"
    rows = calls if opt_type == "call" else puts
    target = spot * (1.0 + otm_pct) if opt_type == "call" else spot * (1.0 - otm_pct)
    parsed_rows = []
    for row in rows:
        parsed = _parse_quote(row, expiry=expiry, opt_type=opt_type,
                             source="public")
        if parsed is not None:
            parsed_rows.append(parsed)
    if not parsed_rows:
        raise RuntimeError(f"no usable Public {opt_type} quotes for {asset} {expiry}")
    parsed_rows.sort(key=lambda q: abs(q["strike"] - target))
    return parsed_rows[0]


class PublicClient:
    def __init__(
        self,
        secret: str,
        account_id: str | None = None,
        base_url: str | None = None,
        timeout: float = 15.0,
    ):
        self.secret = secret
        self.account_id = account_id
        self.base_url = (base_url or os.getenv("PUBLIC_API_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)
        self._token: str | None = None
        self._token_exp = 0.0

    async def close(self) -> None:
        await self._http.aclose()

    async def _token_value(self) -> str:
        if self._token and time.time() < self._token_exp - 30:
            return self._token
        resp = await self._http.post(
            "/userapiauthservice/personal/access-tokens",
            json={"secret": self.secret, "validityInMinutes": 60},
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Public auth failed {resp.status_code}: {resp.text[:300]}"
            )
        data = resp.json()
        token = data.get("accessToken")
        if not token:
            raise RuntimeError("Public auth response did not contain accessToken")
        self._token = str(token)
        self._token_exp = time.time() + 60 * 60
        return self._token

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        token = await self._token_value()
        for attempt in range(2):
            resp = await self._http.request(
                method, path,
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
            if resp.status_code == 401 and attempt == 0:
                self._token = None
                token = await self._token_value()
                continue
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Public API {resp.status_code} {path}: {resp.text[:500]}"
                )
            data = resp.json()
            return data if isinstance(data, dict) else {}
        raise RuntimeError("Public API authentication retry failed")

    async def accounts(self) -> list[dict]:
        data = await self._request("GET", "/userapigateway/trading/account")
        return data.get("accounts") or []

    async def resolve_account_id(self) -> str:
        if self.account_id:
            return self.account_id
        accounts = await self.accounts()
        if not accounts:
            raise RuntimeError("Public API returned no brokerage accounts")
        for acct in accounts:
            if str(acct.get("optionsLevel") or "").upper() != "NONE":
                self.account_id = str(acct["accountId"])
                return self.account_id
        self.account_id = str(accounts[0]["accountId"])
        return self.account_id

    async def quotes(self, instruments: list[dict]) -> list[dict]:
        account = await self.resolve_account_id()
        data = await self._request(
            "POST",
            f"/userapigateway/marketdata/{account}/quotes",
            json={"instruments": instruments},
        )
        return data.get("quotes") or []

    async def option_expirations(self, asset: str) -> list[str]:
        account = await self.resolve_account_id()
        data = await self._request(
            "POST",
            f"/userapigateway/marketdata/{account}/option-expirations",
            json={"instrument": {"symbol": asset, "type": "EQUITY"}},
        )
        return data.get("expirations") or []

    async def option_chain(self, asset: str, expiry: str) -> tuple[list[dict], list[dict]]:
        account = await self.resolve_account_id()
        data = await self._request(
            "POST",
            f"/userapigateway/marketdata/{account}/option-chain",
            json={
                "instrument": {"symbol": asset, "type": "EQUITY"},
                "expirationDate": expiry,
            },
        )
        return data.get("calls") or [], data.get("puts") or []

    async def bars(
        self,
        instrument_type: str,
        symbol: str,
        period: str,
        aggregation: str,
    ) -> dict:
        path = (f"/userapigateway/historicdata/{instrument_type}/{symbol}/"
                f"{period}/{aggregation}")
        return await self._request("GET", path)


_client: PublicClient | None = None


def is_configured() -> bool:
    if os.getenv("MARKET_DATA_SOURCE", "public").lower() == "yahoo":
        return False
    return bool(os.getenv("PUBLIC_API_SECRET"))


def get_client() -> PublicClient | None:
    global _client
    if not is_configured():
        return None
    if _client is None:
        _client = PublicClient(
            os.environ["PUBLIC_API_SECRET"],
            os.getenv("PUBLIC_ACCOUNT_ID") or None,
            os.getenv("PUBLIC_API_BASE_URL") or None,
        )
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None