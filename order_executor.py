"""
Order executor — Dhan API (live) or paper simulation.

Set PAPER_TRADE=true in .env to simulate without placing real orders.

Paper mode:
  - Entry fills at current LTP; flags low-volume strikes
  - SL is checked every poll (call check_paper_sl with fresh ltp_map)
  - Exit fills at current LTP at time of button press
  - P&L = (exit_ltp - entry_ltp) * qty

Live mode:
  - MARKET BUY entry + STOP_LOSS_MARKET SELL at 25% below entry
  - Manual exit cancels the pending SL order first, then MARKET SELLs
"""
import os
import sys
import time as _time
from datetime import datetime, timezone, timedelta
from typing import Optional

sys.path.insert(0, os.path.dirname(__file__))
from config import Config

DEFAULT_SL_PTS      = 15
DEFAULT_TARGET_PTS  = 30
DAILY_PROFIT_TARGET = 10_000
LOT_SIZE       = 65
MAX_POSITIONS  = 2

_DATA_DIR     = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
_SESSION_FILE = os.path.join(_DATA_DIR, "session.json")

TRADE_START_H, TRADE_START_M = 9, 20
TRADE_END_H,   TRADE_END_M   = 15, 30

_IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    return datetime.now(_IST).replace(tzinfo=None)


def _in_trade_window() -> bool:
    now   = _now_ist()
    start = now.replace(hour=TRADE_START_H, minute=TRADE_START_M, second=0, microsecond=0)
    end   = now.replace(hour=TRADE_END_H,   minute=TRADE_END_M,   second=0, microsecond=0)
    return start <= now <= end


def _paper_id() -> str:
    return f"PAPER-{int(_time.time()*1000) % 1_000_000}"


class OrderExecutor:
    def __init__(self):
        self._orders: list      = []
        self._open_trades: list = []
        self._done_for_day: bool = False

    def done_for_day(self) -> None:
        self._done_for_day = True

    def reset_day(self) -> None:
        self._done_for_day = False

    def new_day(self) -> None:
        """Call at midnight/day boundary — clears yesterday's state completely."""
        self._done_for_day = False
        self._orders       = []
        self._open_trades  = []  # yesterday's options have expired

    def is_done(self) -> bool:
        return self._done_for_day

    def save_session(self) -> None:
        """Persist intraday state to session.json so a server restart can resume."""
        import json as _json
        data = {
            "date":          _now_ist().strftime("%Y-%m-%d"),
            "done_for_day":  self._done_for_day,
            "orders":        self._orders,
            "open_trades":   self._open_trades,
        }
        try:
            with open(_SESSION_FILE, "w") as f:
                _json.dump(data, f, indent=2, default=str)
        except Exception:
            pass

    def load_session(self) -> bool:
        """Restore intraday state from session.json if it's today's session. Returns True if restored."""
        import json as _json
        if not os.path.exists(_SESSION_FILE):
            return False
        try:
            with open(_SESSION_FILE) as f:
                data = _json.load(f)
            if data.get("date") != _now_ist().strftime("%Y-%m-%d"):
                return False  # yesterday's session — ignore
            self._orders      = data.get("orders", [])
            self._open_trades = data.get("open_trades", [])
            # Never restore done_for_day — always start each server session ready to trade
            self._done_for_day = False
            return True
        except Exception:
            return False

    def check_profit_target(self) -> bool:
        """Auto-stops trading when daily P&L hits target. Returns True on first trigger."""
        if self._done_for_day:
            return False
        total = self.session_pnl() + self.unrealised_pnl()
        if total >= DAILY_PROFIT_TARGET:
            self._done_for_day = True
            return True
        return False

    # ------------------------------------------------------------------ #
    # Public interface
    # ------------------------------------------------------------------ #

    def on_signal(
        self,
        overall:    str,
        confidence: str,
        atm_ce_key: Optional[str],
        atm_pe_key: Optional[str],
        atm_ce_ltp: float,
        atm_pe_ltp: float,
        atm_ce_vol: int = 0,
        atm_pe_vol: int = 0,
    ) -> Optional[dict]:
        if overall == "NEUTRAL":
            return None
        if self._done_for_day:
            return {"skipped": True, "reason": "Done for the day"}
        if confidence not in ("VERY HIGH",):
            return {"skipped": True, "reason": f"{confidence} confidence — only VERY HIGH signals traded"}
        if not _in_trade_window():
            return {"skipped": True, "reason": "Outside trade window (9:30–15:00)"}
        if len(self._open_trades) >= MAX_POSITIONS:
            return {"skipped": True, "reason": f"Max {MAX_POSITIONS} positions open"}

        if overall == "BUY":
            if any(t["side"] == "CE" for t in self._open_trades):
                return {"skipped": True, "reason": "CE already open"}
            if any(t["side"] == "PE" for t in self._open_trades):
                return {"skipped": True, "reason": "PE open — one direction at a time"}
            if not atm_ce_key:
                return {"skipped": True, "reason": "ATM CE security_id not available"}
            return self._enter("CE", atm_ce_key, atm_ce_ltp, LOT_SIZE, atm_ce_vol)

        if overall == "SELL":
            if any(t["side"] == "PE" for t in self._open_trades):
                return {"skipped": True, "reason": "PE already open"}
            if any(t["side"] == "CE" for t in self._open_trades):
                return {"skipped": True, "reason": "CE open — one direction at a time"}
            if not atm_pe_key:
                return {"skipped": True, "reason": "ATM PE security_id not available"}
            return self._enter("PE", atm_pe_key, atm_pe_ltp, LOT_SIZE, atm_pe_vol)

        return None

    def exit_trade(self, side: str, ltp_map: dict = None) -> Optional[dict]:
        trade = next((t for t in self._open_trades if t["side"] == side), None)
        if not trade:
            return {"error": f"No open {side} trade to exit"}
        return self._exit(trade, ltp_map or {})

    def check_paper_sl(self, ltp_map: dict) -> list:
        """Called each poll. Checks both SL and target. Returns list of closed trades."""
        hits = []
        for trade in list(self._open_trades):
            if not trade.get("paper"):
                continue
            sid = trade["instrument_key"]
            ltp = ltp_map.get(sid, 0)
            if not ltp:
                continue

            hit_type = None
            if ltp <= trade["sl_trigger"]:
                hit_type = "SL_HIT"
            elif ltp >= trade.get("target_price", float("inf")):
                hit_type = "TARGET_HIT"

            if hit_type:
                pnl = round((ltp - trade["entry_price"]) * trade["qty"], 2)
                trade.update({
                    "status":       hit_type,
                    "exit_price":   ltp,
                    "exit_time":    _now_ist().strftime("%H:%M:%S"),
                    "realised_pnl": pnl,
                })
                self._open_trades = [t for t in self._open_trades if t is not trade]
                self._orders.append({**trade, "transaction_type": "SELL",
                                     "time": trade["exit_time"], "paper": True})
                hits.append(trade)
        if hits:
            self.save_session()
        return hits

    def update_unrealised(self, ltp_map: dict) -> None:
        """Update unrealised P&L on each open paper trade."""
        for trade in self._open_trades:
            if not trade.get("paper"):
                continue
            ltp = ltp_map.get(trade["instrument_key"], 0)
            if ltp:
                trade["current_ltp"]    = ltp
                trade["unrealised_pnl"] = round((ltp - trade["entry_price"]) * trade["qty"], 2)

    def open_trades(self) -> list:
        return list(self._open_trades)

    def order_history(self) -> list:
        return list(self._orders)

    def session_pnl(self) -> float:
        return sum(o.get("realised_pnl", 0) for o in self._orders)

    def unrealised_pnl(self) -> float:
        return sum(t.get("unrealised_pnl", 0) for t in self._open_trades)

    # ------------------------------------------------------------------ #
    # Entry
    # ------------------------------------------------------------------ #

    def _enter(self, side: str, instrument_key: str, ltp: float,
               qty: int, volume: int = 0) -> dict:
        if self._done_for_day:
            return {"error": "Done for the day — no new orders"}
        total = self.session_pnl() + self.unrealised_pnl()
        if total >= DAILY_PROFIT_TARGET:
            self._done_for_day = True
            return {"error": f"Daily profit target ₹{DAILY_PROFIT_TARGET:,} reached — trading stopped"}
        if Config.PAPER_TRADE:
            return self._enter_paper(side, instrument_key, ltp, qty, volume)
        return self._enter_live(side, instrument_key, ltp, qty)

    def _enter_paper(self, side, instrument_key, ltp, qty, volume):
        # Volume-based slippage (NIFTY ATM is very liquid — typically 0 slippage)
        if volume == 0:
            slippage, vol_note = 0.0, "pre-mkt"
        elif volume >= qty * 100:
            slippage, vol_note = 0.0, f"{volume}v"
        elif volume >= qty * 10:
            slippage, vol_note = 0.5, f"{volume}v low"
        else:
            slippage, vol_note = 1.0, f"{volume}v THIN"

        fill_price   = round(ltp + slippage, 2)
        sl_trigger   = round(fill_price - DEFAULT_SL_PTS, 1)
        target_price = round(fill_price + DEFAULT_TARGET_PTS, 1)

        trade = {
            "side":             side,
            "instrument_key":   instrument_key,
            "entry_price":      fill_price,
            "sl_trigger":       sl_trigger,
            "target_price":     target_price,
            "qty":              qty,
            "entry_order_id":   _paper_id(),
            "sl_order_id":      _paper_id(),
            "time":             _now_ist().strftime("%H:%M:%S"),
            "status":           "OPEN",
            "paper":            True,
            "vol_note":         vol_note,
            "slippage":         slippage,
            "current_ltp":      ltp,
            "unrealised_pnl":   0.0,
        }
        self._open_trades.append(trade)
        self._orders.append({
            "order_id":         trade["entry_order_id"],
            "security_id":      instrument_key,
            "side":             side,
            "transaction_type": "BUY",
            "order_type":       "MARKET",
            "qty":              qty,
            "fill_price":       fill_price,
            "slippage":         slippage,
            "vol_note":         vol_note,
            "trigger_price":    0,
            "time":             trade["time"],
            "paper":            True,
        })
        self.save_session()
        return {"trade": trade, "paper": True, "fill_price": fill_price, "vol_note": vol_note}

    def _enter_live(self, side, instrument_key, ltp, qty):
        result = self._place_order(
            security_id=instrument_key, transaction_type="BUY",
            order_type="MARKET", qty=qty, price=0, trigger_price=0,
        )
        if result.get("error"):
            return result

        entry_price  = ltp
        sl_trigger   = round(entry_price - DEFAULT_SL_PTS, 1)
        target_price = round(entry_price + DEFAULT_TARGET_PTS, 1)

        sl_result = self._place_order(
            security_id=instrument_key, transaction_type="SELL",
            order_type="STOP_LOSS_MARKET", qty=qty, price=0, trigger_price=sl_trigger,
        )

        trade = {
            "side":             side,
            "instrument_key":   instrument_key,
            "entry_price":      entry_price,
            "sl_trigger":       sl_trigger,
            "target_price":     target_price,
            "qty":              qty,
            "entry_order_id":   result.get("order_id", ""),
            "sl_order_id":      sl_result.get("order_id", ""),
            "time":             _now_ist().strftime("%H:%M:%S"),
            "status":           "OPEN",
            "paper":            False,
        }
        self._open_trades.append(trade)
        return {"trade": trade, "entry": result, "sl": sl_result}

    # ------------------------------------------------------------------ #
    # Exit
    # ------------------------------------------------------------------ #

    def _exit(self, trade: dict, ltp_map: dict) -> dict:
        if trade.get("paper"):
            return self._exit_paper(trade, ltp_map)
        return self._exit_live(trade)

    def _exit_paper(self, trade, ltp_map):
        sid        = trade["instrument_key"]
        exit_price = ltp_map.get(sid, trade.get("current_ltp", trade["entry_price"]))
        pnl        = round((exit_price - trade["entry_price"]) * trade["qty"], 2)

        trade.update({
            "status":       "CLOSED",
            "exit_price":   exit_price,
            "exit_time":    _now_ist().strftime("%H:%M:%S"),
            "realised_pnl": pnl,
        })
        self._open_trades = [t for t in self._open_trades if t is not trade]
        self._orders.append({
            "order_id":         _paper_id(),
            "security_id":      sid,
            "side":             trade["side"],
            "transaction_type": "SELL",
            "order_type":       "MARKET",
            "qty":              trade["qty"],
            "fill_price":       exit_price,
            "trigger_price":    0,
            "time":             trade["exit_time"],
            "paper":            True,
            "realised_pnl":     pnl,
        })
        self.save_session()
        return {"paper": True, "exit_price": exit_price,
                "pnl": pnl, "entry_price": trade["entry_price"]}

    def _exit_live(self, trade):
        # Cancel pending SL order first to prevent double-sell
        sl_oid = str(trade.get("sl_order_id", ""))
        if sl_oid:
            try:
                from dhan_api import DhanClient
                DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN).cancel_order(sl_oid)
            except Exception:
                pass

        result = self._place_order(
            security_id=trade["instrument_key"], transaction_type="SELL",
            order_type="MARKET", qty=trade["qty"], price=0, trigger_price=0,
        )
        if not result.get("error"):
            trade["status"]     = "CLOSED"
            trade["exit_order"] = result.get("order_id", "")
            self._open_trades   = [t for t in self._open_trades if t is not trade]
        return result

    # ------------------------------------------------------------------ #
    # Live order placement
    # ------------------------------------------------------------------ #

    def _place_order(self, security_id, transaction_type, order_type,
                     qty, price, trigger_price) -> dict:
        try:
            from dhan_api import DhanClient
            client = DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN)
            result = client.place_order(
                security_id=security_id, transaction_type=transaction_type,
                order_type=order_type, qty=qty, price=price, trigger_price=trigger_price,
            )
            record = {
                "order_id":         result.get("order_id", ""),
                "security_id":      security_id,
                "transaction_type": transaction_type,
                "order_type":       order_type,
                "qty":              qty,
                "trigger_price":    trigger_price,
                "time":             _now_ist().strftime("%H:%M:%S"),
                "paper":            False,
            }
            self._orders.append(record)
            return record
        except Exception as e:
            err = {"error": str(e), "time": _now_ist().strftime("%H:%M:%S")}
            self._orders.append(err)
            return err

    # ------------------------------------------------------------------ #
    # Fetch live order status
    # ------------------------------------------------------------------ #

    def fetch_order_book(self) -> list:
        try:
            from dhan_api import DhanClient
            return DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN).get_order_book()
        except Exception:
            return []

    def update_fills(self) -> None:
        book = {str(o.get("orderId", o.get("order_id", ""))): o
                for o in self.fetch_order_book()}
        for trade in self._open_trades:
            if trade.get("paper"):
                continue
            oid = str(trade.get("entry_order_id", ""))
            if oid and oid in book:
                avg = book[oid].get("averageTradedPrice") or book[oid].get("average_price")
                if avg:
                    trade["entry_price"] = float(avg)
            sl_oid = str(trade.get("sl_order_id", ""))
            if sl_oid and sl_oid in book:
                sl_order = book[sl_oid]
                status   = sl_order.get("orderStatus") or sl_order.get("status", "")
                if status.lower() in ("traded", "complete", "filled"):
                    exit_price = float(
                        sl_order.get("averageTradedPrice") or
                        sl_order.get("average_price") or trade["entry_price"]
                    )
                    trade["realised_pnl"] = round(
                        (exit_price - trade["entry_price"]) * trade["qty"], 2)
                    trade["status"]   = "SL_HIT"
                    self._open_trades = [t for t in self._open_trades if t is not trade]
