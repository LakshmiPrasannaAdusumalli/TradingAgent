"""
Position tracker — live P&L, stop-loss / target alerts, weekly PE sell monitoring.

Each position is a dict:
    {
      symbol:   "25900 CE"
      buy_price: 194.0
      qty:       75          # lots * lot_size (default 1 for P&L units)
      stop_loss: 175.0       # None = not set
      target:    265.0       # None = not set
      notes:     ""          # e.g. "weekly PE sell: 25800 PE"
      tag:       "WEEKLY_PE" | "INTRADAY" | ""
      added_at:  "10:32:15"
    }
"""
from datetime import datetime
from typing import Optional


class PositionTracker:
    def __init__(self):
        self._positions: list[dict] = []
        self._alerts: list[dict]    = []   # {time, symbol, type, price, text}

    # ------------------------------------------------------------------ #
    # CRUD
    # ------------------------------------------------------------------ #

    def add(
        self,
        symbol: str,
        buy_price: float,
        qty: int = 1,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        notes: str = "",
        tag: str = "INTRADAY",
    ) -> dict:
        pos = {
            "id":        len(self._positions),
            "symbol":    symbol,
            "buy_price": buy_price,
            "qty":       qty,
            "stop_loss": stop_loss,
            "target":    target,
            "notes":     notes,
            "tag":       tag,
            "added_at":  datetime.now().strftime("%H:%M:%S"),
            "status":    "OPEN",   # OPEN | HIT_SL | HIT_TARGET | CLOSED
            "peak_ltp":  buy_price,
            "ltp":       buy_price,
        }
        self._positions.append(pos)
        return pos

    def update_sl(self, pos_id: int, new_sl: float) -> bool:
        pos = self._by_id(pos_id)
        if pos:
            pos["stop_loss"] = new_sl
            return True
        return False

    def update_target(self, pos_id: int, new_tgt: float) -> bool:
        pos = self._by_id(pos_id)
        if pos:
            pos["target"] = new_tgt
            return True
        return False

    def close(self, pos_id: int, exit_price: float) -> Optional[dict]:
        pos = self._by_id(pos_id)
        if pos and pos["status"] == "OPEN":
            pos["status"]     = "CLOSED"
            pos["exit_price"] = exit_price
            pos["pnl"]        = round((exit_price - pos["buy_price"]) * pos["qty"], 2)
            return pos
        return None

    def remove(self, pos_id: int) -> bool:
        before = len(self._positions)
        self._positions = [p for p in self._positions if p["id"] != pos_id]
        return len(self._positions) < before

    def open_positions(self) -> list[dict]:
        return [p for p in self._positions if p["status"] == "OPEN"]

    def all_positions(self) -> list[dict]:
        return list(self._positions)

    # ------------------------------------------------------------------ #
    # LTP refresh + alert check
    # ------------------------------------------------------------------ #

    def refresh_prices(self, ltp_map: dict) -> list[dict]:
        """
        ltp_map: { "25900 CE": 241.1, ... }
        Returns list of new alert dicts triggered by this refresh.
        """
        new_alerts = []
        for pos in self.open_positions():
            ltp = ltp_map.get(pos["symbol"])
            if ltp is None:
                continue

            pos["ltp"] = ltp
            if ltp > pos["peak_ltp"]:
                pos["peak_ltp"] = ltp

            # Stop loss
            if pos["stop_loss"] and ltp <= pos["stop_loss"]:
                alert = self._fire_alert(pos, "SL_HIT",
                    f"{pos['symbol']} SL hit at {ltp:.2f} (SL={pos['stop_loss']:.2f})")
                new_alerts.append(alert)
                pos["status"] = "HIT_SL"

            # Target
            elif pos["target"] and ltp >= pos["target"]:
                alert = self._fire_alert(pos, "TARGET_HIT",
                    f"{pos['symbol']} TARGET hit at {ltp:.2f} (tgt={pos['target']:.2f})")
                new_alerts.append(alert)
                pos["status"] = "HIT_TARGET"

        return new_alerts

    def pnl_summary(self) -> dict:
        """Aggregate live P&L across all open positions."""
        total_pnl  = 0.0
        total_pct  = []
        for pos in self.open_positions():
            bp  = pos["buy_price"]
            ltp = pos.get("ltp", bp)
            pts = ltp - bp
            pct = pts / bp * 100 if bp else 0
            pos["pnl_pts"] = round(pts, 2)
            pos["pnl_pct"] = round(pct, 2)
            total_pnl += pts * pos["qty"]
            total_pct.append(pct)
        return {
            "total_pnl":    round(total_pnl, 2),
            "avg_pnl_pct":  round(sum(total_pct) / len(total_pct), 2) if total_pct else 0,
            "open_count":   len(self.open_positions()),
        }

    # ------------------------------------------------------------------ #
    # Weekly PE sell tracker
    # ------------------------------------------------------------------ #

    def add_weekly_pe_sell(
        self,
        strike: int,
        expiry: str,
        sell_price: float,
        stop_loss: Optional[float] = None,
        qty: int = 1,
    ) -> dict:
        """Track a weekly PE sell (premium received = profit when expires worthless)."""
        return self.add(
            symbol    = f"{strike} PE ({expiry})",
            buy_price = sell_price,  # premium received
            qty       = qty,
            stop_loss = stop_loss,
            target    = 0.5,         # near-zero = profit target
            tag       = "WEEKLY_PE",
            notes     = f"Weekly PE sell at {strike} exp {expiry}",
        )

    def weekly_pe_positions(self) -> list[dict]:
        return [p for p in self.open_positions() if p["tag"] == "WEEKLY_PE"]

    # ------------------------------------------------------------------ #
    # Alerts
    # ------------------------------------------------------------------ #

    def recent_alerts(self, n: int = 10) -> list[dict]:
        return self._alerts[-n:]

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def _by_id(self, pos_id: int) -> Optional[dict]:
        for p in self._positions:
            if p["id"] == pos_id:
                return p
        return None

    def _fire_alert(self, pos: dict, alert_type: str, text: str) -> dict:
        alert = {
            "time":    datetime.now().strftime("%H:%M:%S"),
            "symbol":  pos["symbol"],
            "type":    alert_type,
            "price":   pos.get("ltp", 0),
            "text":    text,
        }
        self._alerts.append(alert)
        return alert

    def to_dict(self) -> dict:
        return {
            "positions": self._positions,
            "alerts":    self._alerts,
            "summary":   self.pnl_summary(),
        }
