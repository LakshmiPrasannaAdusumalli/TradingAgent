"""Upstox v2 REST API client — candles, option chain, futures discovery."""
import gzip
import json
import urllib.parse
from datetime import date, timedelta
from typing import Optional

import httpx

from config import Config


def _encode(key: str) -> str:
    return urllib.parse.quote(key, safe="")


class UpstoxClient:
    def __init__(self, access_token: str):
        self._headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }

    # ------------------------------------------------------------------ #
    # Candles
    # ------------------------------------------------------------------ #
    async def get_intraday_candles(self, instrument_key: str, interval: str = "1minute") -> list:
        """Return today's intraday candles: [[ts, open, high, low, close, vol, oi], ...]"""
        url = f"{Config.API_BASE}/historical-candle/intraday/{_encode(instrument_key)}/{interval}"
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers=self._headers)
            r.raise_for_status()
            return r.json().get("data", {}).get("candles", [])

    # ------------------------------------------------------------------ #
    # Live LTP (current market price)
    # ------------------------------------------------------------------ #
    async def get_ltp(self, instrument_keys: list[str]) -> dict[str, float]:
        """
        Fetch Last Traded Price for one or more instruments.

        Returns dict mapping instrument_key → last_price (float).
        Upstox v2 response keys use ':' separator; we normalise back to '|'.
        """
        joined = ",".join(_encode(k) for k in instrument_keys)
        url    = f"{Config.API_BASE}/market-quote/ltp?instrument_key={joined}"
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(url, headers=self._headers)
            r.raise_for_status()
            raw = r.json().get("data", {})

        result: dict[str, float] = {}
        for resp_key, payload in raw.items():
            # Upstox returns "NSE_INDEX:Nifty 50" — normalise to original key form
            norm = resp_key.replace(":", "|", 1)
            ltp  = payload.get("last_price") or payload.get("ltp")
            if ltp is not None:
                result[norm] = float(ltp)
        return result

    # ------------------------------------------------------------------ #
    # Options chain
    # ------------------------------------------------------------------ #
    async def get_option_chain(self, instrument_key: str, expiry_date: str) -> list:
        """Return full option chain for a given expiry (YYYY-MM-DD)."""
        url = f"{Config.API_BASE}/option/chain"
        params = {"instrument_key": instrument_key, "expiry_date": expiry_date}
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, headers=self._headers, params=params)
            r.raise_for_status()
            return r.json().get("data", [])

    async def get_historical_candles(
        self, instrument_key: str, interval: str, days_back: int = 30
    ) -> list:
        """
        Fetch EOD historical candles for daily/weekly analysis.
        interval: '1day' | '1week' | '1month'
        Returns [[ts, open, high, low, close, vol, oi], ...] oldest first.
        """
        to_date   = date.today().isoformat()
        from_date = (date.today() - timedelta(days=days_back)).isoformat()
        encoded   = _encode(instrument_key)
        url = f"{Config.API_BASE}/historical-candle/{encoded}/{interval}/{to_date}/{from_date}"
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, headers=self._headers)
            r.raise_for_status()
            return r.json().get("data", {}).get("candles", [])

    async def get_expiry_dates(self, instrument_key: str) -> list[str]:
        """Return sorted list of available option expiry dates."""
        url = f"{Config.API_BASE}/option/contract"
        params = {"instrument_key": instrument_key}
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(url, headers=self._headers, params=params)
            r.raise_for_status()
            data = r.json().get("data", [])
        return sorted({item["expiry"] for item in data if item.get("expiry")})

    # ------------------------------------------------------------------ #
    # Futures discovery
    # ------------------------------------------------------------------ #
    async def find_futures_key(self, symbol: str) -> Optional[str]:
        """
        Download NFO instruments file and return the nearest-expiry futures key.
        symbol: 'NIFTY' or 'BANKNIFTY'
        """
        cdn_url = "https://assets.upstox.com/market-quote/instruments/exchange/NSE_FO.json.gz"
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
                r = await c.get(cdn_url)
                r.raise_for_status()
                instruments = json.loads(gzip.decompress(r.content))
        except Exception as e:
            return None

        today = date.today()
        candidates = [
            i for i in instruments
            if i.get("instrument_type") == "FUTIDX"
            and i.get("tradingsymbol", "").startswith(symbol)
            and i.get("expiry")
            and date.fromisoformat(i["expiry"]) >= today
        ]
        if not candidates:
            return None

        nearest = min(candidates, key=lambda x: date.fromisoformat(x["expiry"]))
        return nearest.get("instrument_key")
