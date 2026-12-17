"""
Dhan API v2 client — market data + order placement.

Requires DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env.
Access token expires daily; refresh from Dhan Console → Apps.
"""
import os
import sys
import time
from datetime import date, timedelta
from typing import Optional

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from config import Config

DHAN_BASE = "https://api.dhan.co/v2"
_NIFTY_SCRIP = 13          # must be int, not string
_expiry_cache: list = []   # cached so we don't re-fetch every poll


# ------------------------------------------------------------------ #
# Expiry helper
# ------------------------------------------------------------------ #

def _next_tuesdays(n: int = 6) -> list:
    """Return the next n Tuesdays from today (inclusive) as YYYY-MM-DD strings."""
    result = []
    d = date.today()          # start from today so expiry day is included
    while len(result) < n:
        if d.weekday() == 1:  # 1 = Tuesday
            result.append(d.isoformat())
        d += timedelta(days=1)
    return result


def nearest_nifty_expiry(client: "DhanClient | None" = None) -> str:
    """Return nearest upcoming NIFTY expiry as YYYY-MM-DD (includes today if expiry day)."""
    global _expiry_cache
    today = date.today().isoformat()

    upcoming = [d for d in _expiry_cache if d >= today]   # >= includes today
    if upcoming:
        return upcoming[0]

    if client is not None:
        try:
            dates = client.get_expiry_dates()
            if dates:
                _expiry_cache = sorted(dates)
                upcoming = [d for d in _expiry_cache if d >= today]   # >= includes today
                if upcoming:
                    return upcoming[0]
        except Exception:
            pass

    # Fallback: nearest Tuesday including today
    d = date.today()
    days_ahead = (1 - d.weekday()) % 7   # 0 when today is Tuesday
    return (d + timedelta(days=days_ahead)).isoformat()


# ------------------------------------------------------------------ #
# Dhan client
# ------------------------------------------------------------------ #

class DhanClient:
    def __init__(self, client_id: str = "", access_token: str = ""):
        self._client_id = client_id or Config.DHAN_CLIENT_ID
        self._headers = {
            "access-token": access_token or Config.DHAN_ACCESS_TOKEN,
            "client-id":    self._client_id,
            "Content-Type": "application/json",
            "Accept":       "application/json",
        }
        self.last_underlying_ltp: float = 0.0
        self.last_valid_expiry:   str   = ""

    # ---------------------------------------------------------------- #
    # Option chain
    # ---------------------------------------------------------------- #

    def get_option_chain(self, expiry_date: str) -> list:
        """
        Returns list in the shape web_server._make_reading() expects.
        Auto-retries with successive Tuesdays when Dhan returns 813.

        Dhan v2 response format:
          {"data": {"last_price": <spot>, "oc": {"<strike>.000000": {"ce": {...}, "pe": {...}}}}}
        Fields per leg: last_price, oi, previous_oi, implied_volatility,
                        security_id, volume, previous_volume, previous_close_price
        """
        global _expiry_cache

        seen: set = set()
        candidates = []
        for d in [expiry_date] + _next_tuesdays(6):
            if d not in seen:
                seen.add(d)
                candidates.append(d)

        last_err: Exception = ValueError("No valid NIFTY expiry found")
        for expiry in candidates:
            try:
                resp = self._post("/optionchain", {
                    "UnderlyingScrip": _NIFTY_SCRIP,
                    "UnderlyingSeg":   "IDX_I",
                    "Expiry":          expiry,
                })
            except ValueError as e:
                if '"813"' in str(e) or "'813'" in str(e):
                    last_err = e
                    time.sleep(2)
                    continue
                raise

            # Success — remember this expiry for future polls
            self.last_valid_expiry = expiry
            if expiry not in _expiry_cache:
                _expiry_cache = sorted(set(_expiry_cache) | {expiry})

            raw = resp.get("data", {}) or {}

            # Extract underlying spot price
            ul = raw.get("last_price") or raw.get("lastPrice")
            if ul:
                self.last_underlying_ltp = float(ul)

            # "oc" is a dict: {"19800.000000": {"ce": {...}, "pe": {...}}, ...}
            oc = raw.get("oc", {}) or {}
            if not oc:
                return []

            def _fv(opt, *keys):
                for k in keys:
                    v = opt.get(k)
                    if v is not None:
                        try:
                            return float(v)
                        except (TypeError, ValueError):
                            pass
                return 0.0

            result = []
            for strike_str, legs in oc.items():
                strike = float(strike_str)
                ce = legs.get("ce") or {}
                pe = legs.get("pe") or {}

                # During market hours: oi is live. After hours: oi=0, use previous_oi.
                ce_oi = int(_fv(ce, "oi") or _fv(ce, "previous_oi"))
                pe_oi = int(_fv(pe, "oi") or _fv(pe, "previous_oi"))
                ce_vol = int(_fv(ce, "volume") or _fv(ce, "previous_volume"))
                pe_vol = int(_fv(pe, "volume") or _fv(pe, "previous_volume"))

                result.append({
                    "strike_price": strike,
                    "call_options": {
                        "instrument_key": str(ce.get("security_id") or ""),
                        "market_data": {
                            "ltp":    _fv(ce, "last_price", "previous_close_price"),
                            "oi":     ce_oi,
                            "iv":     _fv(ce, "implied_volatility"),
                            "volume": ce_vol,
                        },
                    },
                    "put_options": {
                        "instrument_key": str(pe.get("security_id") or ""),
                        "market_data": {
                            "ltp":    _fv(pe, "last_price", "previous_close_price"),
                            "oi":     pe_oi,
                            "iv":     _fv(pe, "implied_volatility"),
                            "volume": pe_vol,
                        },
                    },
                })

            return sorted(result, key=lambda x: x["strike_price"])

        raise last_err

    # ---------------------------------------------------------------- #
    # Spot price
    # ---------------------------------------------------------------- #

    def get_ltp_batch(self, security_ids: list) -> dict:
        """Fast LTP for a list of NSE_FNO option security IDs. Returns {str(id): ltp}."""
        ids = []
        for s in security_ids:
            try:
                ids.append(int(s))
            except (TypeError, ValueError):
                pass
        if not ids:
            return {}
        try:
            resp = self._post("/marketfeed/ltp", {"NSE_FNO": ids})
            raw  = resp.get("data", {}).get("NSE_FNO", {})
            result = {}
            for k, v in raw.items():
                ltp = v.get("last_price") or v.get("ltp") or v.get("LTP")
                if ltp:
                    result[str(k)] = float(ltp)
            return result
        except Exception:
            return {}

    def get_spot(self) -> float:
        # Use underlying LTP cached from the last option chain call (no extra API call)
        if self.last_underlying_ltp:
            return self.last_underlying_ltp

        # Try market-feed LTP (NSE_IDX is the correct segment key for index)
        try:
            resp = self._post("/marketfeed/ltp", {"NSE_IDX": [_NIFTY_SCRIP]})
            data = resp.get("data", {})
            idx  = data.get("NSE_IDX", {})
            row  = idx.get(str(_NIFTY_SCRIP)) or idx.get(_NIFTY_SCRIP) or {}
            ltp  = row.get("last_price") or row.get("ltp") or row.get("LTP")
            if ltp:
                return float(ltp)
        except Exception:
            pass

        # Last resort: call option chain again and extract header price
        try:
            resp = self._post("/optionchain", {
                "UnderlyingScrip": _NIFTY_SCRIP,
                "UnderlyingSeg":   "IDX_I",
                "Expiry":          nearest_nifty_expiry(),
            })
            raw = resp.get("data", {}) or {}
            ltp = raw.get("last_price") or raw.get("lastPrice")
            if ltp:
                return float(ltp)
        except Exception:
            pass
        return 0.0

    # ---------------------------------------------------------------- #
    # Expiry dates
    # ---------------------------------------------------------------- #

    def get_expiry_dates(self) -> list:
        try:
            resp = self._post("/optionchain/expirylist", {
                "UnderlyingScrip": _NIFTY_SCRIP,
                "UnderlyingSeg":   "IDX_I",
            })
            raw = resp.get("data", []) or []
            if isinstance(raw, dict):
                raw = (raw.get("expiryList") or raw.get("ExpiryList") or
                       raw.get("expiry_list") or raw.get("data") or [])
            result = []
            from datetime import datetime as _dt
            for d in raw:
                s = str(d).strip()
                # Strip time component from ISO datetimes like "2026-12-15T00:00:00"
                if "T" in s:
                    s = s.split("T")[0]
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y",
                            "%d-%m-%Y", "%b %d, %Y", "%d %b %Y",
                            "%d %B %Y", "%b %d %Y"):
                    try:
                        result.append(_dt.strptime(s, fmt).strftime("%Y-%m-%d"))
                        break
                    except ValueError:
                        pass
            return sorted(result)
        except Exception:
            return []

    def get_expiry_dates_raw(self) -> dict:
        """Return the raw Dhan response for debugging."""
        return self._post("/optionchain/expirylist", {
            "UnderlyingScrip": _NIFTY_SCRIP,
            "UnderlyingSeg":   "IDX_I",
        })

    # ---------------------------------------------------------------- #
    # Order placement
    # ---------------------------------------------------------------- #

    def place_order(
        self,
        security_id:      str,
        transaction_type: str,   # "BUY" | "SELL"
        order_type:       str,   # "MARKET" | "LIMIT" | "STOP_LOSS" | "STOP_LOSS_MARKET"
        qty:              int,
        price:            float = 0,
        trigger_price:    float = 0,
        tag:              str   = "oc-agent",
    ) -> dict:
        body = {
            "dhanClientId":      self._client_id,
            "transactionType":   transaction_type,
            "exchangeSegment":   "NSE_FNO",
            "productType":       "INTRADAY",
            "orderType":         order_type,
            "validity":          "DAY",
            "tradingSymbol":     "",
            "securityId":        str(security_id),
            "quantity":          qty,
            "disclosedQuantity": 0,
            "price":             price,
            "triggerPrice":      trigger_price,
            "afterMarketOrder":  False,
            "boProfitValue":     0,
            "boStopLossValue":   0,
        }
        resp     = self._post("/orders", body)
        data     = resp.get("data") or {}
        order_id = data.get("orderId") or data.get("order_id") or ""
        return {"order_id": str(order_id), "raw": resp}

    # ---------------------------------------------------------------- #
    # Order book
    # ---------------------------------------------------------------- #

    def get_order_book(self) -> list:
        try:
            with httpx.Client(timeout=8) as c:
                r = c.get(f"{DHAN_BASE}/orders", headers=self._headers)
                r.raise_for_status()
                return r.json().get("data", []) or []
        except Exception:
            return []

    def cancel_order(self, order_id: str) -> dict:
        try:
            with httpx.Client(timeout=8) as c:
                r = c.delete(f"{DHAN_BASE}/orders/{order_id}", headers=self._headers)
                return r.json()
        except Exception as e:
            return {"error": str(e)}

    # ---------------------------------------------------------------- #
    # Internal
    # ---------------------------------------------------------------- #

    def _post(self, path: str, body: dict) -> dict:
        with httpx.Client(timeout=15) as c:
            r = c.post(f"{DHAN_BASE}{path}", json=body, headers=self._headers)
            if not r.is_success:
                raise ValueError(
                    f"Dhan {r.status_code} on {path}\n"
                    f"Request:  {body}\n"
                    f"Response: {r.text}"
                )
            return r.json()
