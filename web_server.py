"""
Flask web server — Nifty option chain signal dashboard.

Data + orders: Dhan API v2 (requires DHAN_CLIENT_ID + DHAN_ACCESS_TOKEN in .env)

Usage:
    python web_server.py
    Open http://localhost:5000
"""
import base64
import json
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, date, timezone, timedelta

_IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> datetime:
    return datetime.now(_IST).replace(tzinfo=None)

# DATA_DIR: local = same folder as this file; cloud = set DATA_DIR env var to a persistent volume path
_DATA_DIR    = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
_HISTORY_FILE = os.path.join(_DATA_DIR, "history.json")


def _load_history() -> list:
    if os.path.exists(_HISTORY_FILE):
        try:
            with open(_HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def _save_day_to_history(executor) -> None:
    """Append today's summary to history.json."""
    orders     = executor.order_history()
    closed     = [o for o in orders if o.get("transaction_type") == "SELL" and "realised_pnl" in o]
    realised   = round(executor.session_pnl(), 2)
    wins       = sum(1 for o in closed if o.get("realised_pnl", 0) > 0)
    losses     = sum(1 for o in closed if o.get("realised_pnl", 0) < 0)
    today      = _now_ist().strftime("%Y-%m-%d")

    history    = _load_history()
    # Replace today's entry if it already exists
    history    = [h for h in history if h.get("date") != today]
    history.append({
        "date":         today,
        "realised_pnl": realised,
        "trades":       len(closed),
        "wins":         wins,
        "losses":       losses,
        "paper":        executor._open_trades[0].get("paper", True) if executor._open_trades
                        else (closed[0].get("paper", True) if closed else True),
        "detail":       [
            {
                "side":   o.get("side", "?"),
                "fill":   o.get("fill_price", 0),
                "pnl":    o.get("realised_pnl", 0),
                "status": o.get("status", "CLOSED"),
                "time":   o.get("time", ""),
            }
            for o in closed
        ],
    })
    with open(_HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)

_libs = os.path.join(os.path.dirname(os.path.abspath(__file__)), "libs")
if os.path.isdir(_libs) and _libs not in sys.path:
    sys.path.insert(0, _libs)

from flask import Flask, jsonify, render_template, request

sys.path.insert(0, os.path.dirname(__file__))

from config import Config
from dhan_api import DhanClient, nearest_nifty_expiry
from oc_signal_engine import compute_signals, top_oi_strikes
from order_executor import OrderExecutor
from position_tracker import PositionTracker

app = Flask(__name__)

# ------------------------------------------------------------------ #
# Shared state
# ------------------------------------------------------------------ #

_lock                = threading.Lock()
_executor            = OrderExecutor()
_auto_trade_enabled  = False
_last_signal_overall = "NEUTRAL"

# Restore today's intraday state if the server was restarted mid-session
if _executor.load_session():
    _auto_trade_enabled = False  # keep auto-trade off on restart — user re-enables manually
    if _executor.is_done():
        pass  # done_for_day already set inside executor

_state = {
    "last_update":     None,
    "spot":            0.0,
    "synth_premium":   0.0,
    "expiry":          None,
    "signal":          {"overall": "NEUTRAL", "confidence": "LOW",
                        "bullets": [], "levels": {}, "oi_changes": []},
    "top_oi":          {"top_ce": [], "top_pe": []},
    "strikes":         {},
    "instrument_keys": {},
    "atm_ce_key":      None,
    "atm_pe_key":      None,
    "atm_ce_ltp":      0.0,
    "atm_pe_ltp":      0.0,
    "atm_ce_vol":      0,
    "atm_pe_vol":      0,
    "auto_trade":      False,
    "paper_mode":      Config.PAPER_TRADE,
    "ltp_map":         {},
    "week_high":       0.0,
    "week_low":        0.0,
    "error":           None,
}

_readings:  deque = deque(maxlen=10)  # 10 × 20s = ~3.3 min window for momentum
_tracker    = PositionTracker()
_signal_log = deque(maxlen=50)
_signal_buf: deque = deque(maxlen=3)   # last 3 raw signal directions for confirmation
CONFIRM_COUNT = 2                       # consecutive same-direction readings before trading


# ------------------------------------------------------------------ #
# Reading builder
# ------------------------------------------------------------------ #

def _make_reading(chain: list, spot: float) -> dict:
    strikes         = {}
    instrument_keys = {}
    atm_ce_ltp = atm_pe_ltp = None
    atm_ce_iv  = atm_pe_iv  = 0.0
    atm_ce_key = atm_pe_key = None
    atm = round(spot / 50) * 50

    for item in chain:
        strike = item.get("strike_price", 0)
        ce     = item.get("call_options", {})
        pe     = item.get("put_options",  {})
        ce_md  = ce.get("market_data", {})
        pe_md  = pe.get("market_data", {})

        ce_oi  = round((ce_md.get("oi") or 0) / 100_000, 2)
        pe_oi  = round((pe_md.get("oi") or 0) / 100_000, 2)
        ce_ltp = float(ce_md.get("ltp")    or 0)
        pe_ltp = float(pe_md.get("ltp")    or 0)
        ce_iv  = float(ce_md.get("iv")     or 0)
        pe_iv  = float(pe_md.get("iv")     or 0)
        ce_vol = int(  ce_md.get("volume") or 0)
        pe_vol = int(  pe_md.get("volume") or 0)
        ce_key = ce.get("instrument_key", "")
        pe_key = pe.get("instrument_key", "")

        strikes[int(strike)] = {
            "call_oi":  ce_oi,  "put_oi":  pe_oi,
            "call_ltp": ce_ltp, "put_ltp": pe_ltp,
            "call_iv":  ce_iv,  "put_iv":  pe_iv,
            "call_vol": ce_vol, "put_vol": pe_vol,
        }
        if ce_key or pe_key:
            instrument_keys[int(strike)] = {"ce_key": ce_key, "pe_key": pe_key}
        if int(strike) == int(atm):
            atm_ce_ltp = ce_ltp
            atm_pe_ltp = pe_ltp
            atm_ce_iv  = ce_iv
            atm_pe_iv  = pe_iv
            atm_ce_key = ce_key
            atm_pe_key = pe_key

    ce_v          = atm_ce_ltp or 0
    pe_v          = atm_pe_ltp or 0
    synth_fut     = atm + ce_v - pe_v
    synth_premium = round(synth_fut - spot, 2)
    atm_iv        = round((atm_ce_iv + atm_pe_iv) / 2, 2) if (atm_ce_iv or atm_pe_iv) else 0
    ivp_proxy     = atm_iv if atm_iv else round(ce_v + pe_v, 2)

    return {
        "ts":             _now_ist().strftime("%H:%M:%S"),
        "spot":           spot,
        "synth_fut":      round(synth_fut, 2),
        "synth_premium":  synth_premium,
        "strikes":        strikes,
        "instrument_keys": instrument_keys,
        "atm_ce_key":     atm_ce_key,
        "atm_pe_key":     atm_pe_key,
        "atm_ce_ltp":     ce_v,
        "atm_pe_ltp":     pe_v,
        "ivp_proxy":      ivp_proxy,
    }


# ------------------------------------------------------------------ #
# Background polling — Dhan
# ------------------------------------------------------------------ #

def _poll_once():
    global _last_signal_overall

    if not Config.DHAN_CLIENT_ID or not Config.DHAN_ACCESS_TOKEN:
        with _lock:
            _state["error"] = "DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN missing in .env"
        return

    try:
        client = DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN)
        expiry = nearest_nifty_expiry(client)
        chain  = client.get_option_chain(expiry)
        spot   = client.get_spot()
    except Exception as e:
        with _lock:
            _state["error"] = str(e)
        return

    if not chain:
        with _lock:
            _state["error"] = f"Empty option chain from Dhan for expiry {expiry}"
        return

    # If spot is unavailable, estimate from put/call parity (min |CE_ltp - PE_ltp|)
    if spot == 0.0:
        candidates = [
            (abs(r["call_options"]["market_data"]["ltp"] - r["put_options"]["market_data"]["ltp"]),
             r["strike_price"])
            for r in chain
            if r["call_options"]["market_data"]["ltp"] > 0
            and r["put_options"]["market_data"]["ltp"] > 0
        ]
        if candidates:
            spot = float(min(candidates, key=lambda x: x[0])[1])

    reading = _make_reading(chain, spot)
    reading["expiry_day"] = (_now_ist().weekday() == 1)  # Tuesday = NIFTY weekly expiry
    _readings.append(reading)

    prev   = _readings[-2] if len(_readings) >= 2 else None
    anchor = _readings[0]  if len(_readings) >= 6 else None   # ~2-min momentum baseline
    signal = compute_signals(reading, prev, anchor)

    # --- Signal confirmation: require CONFIRM_COUNT consecutive readings before trading ---
    _signal_buf.append(signal["overall"])
    recent_dirs  = list(_signal_buf)[-CONFIRM_COUNT:]
    is_confirmed = (
        len(recent_dirs) == CONFIRM_COUNT
        and len(set(recent_dirs)) == 1
        and recent_dirs[-1] != "NEUTRAL"
    )
    confirmed_dir         = recent_dirs[-1] if is_confirmed else "NEUTRAL"
    signal["confirmed"]   = is_confirmed
    signal["conf_streak"] = recent_dirs.count(signal["overall"])

    top_oi = top_oi_strikes(reading["strikes"], spot)

    # Build ltp_map {security_id: ltp} and vol_map for paper trading
    ltp_map = {}
    vol_map = {}
    for row in chain:
        for leg in (row["call_options"], row["put_options"]):
            sid = leg.get("instrument_key", "")
            md  = leg.get("market_data", {})
            if sid:
                ltp_map[sid] = md.get("ltp", 0)
                vol_map[sid] = md.get("volume", 0)

    # ATM volumes for paper entry slippage check
    atm      = round(spot / 50) * 50
    atm_data = reading["strikes"].get(int(atm), {})
    atm_ce_vol = atm_data.get("call_vol", 0)
    atm_pe_vol = atm_data.get("put_vol", 0)

    # Check paper SL hits on every poll
    sl_hits = _executor.check_paper_sl(ltp_map)
    for hit in sl_hits:
        pnl      = hit.get("realised_pnl", 0)
        hit_type = hit.get("status", "SL_HIT")
        emoji    = "✓" if hit_type == "TARGET_HIT" else "✗"
        _signal_log.append({
            "ts":         hit.get("exit_time", reading["ts"]),
            "overall":    hit_type,
            "confidence": "PAPER",
            "text":       f"{emoji} {hit['side']} {hit_type} @ {hit.get('exit_price',0):.2f} | "
                          f"P&L: {'+'if pnl>=0 else ''}{pnl:.0f}",
        })
    # Reset signal dedup when a trade closes so re-entry can trigger on next BUY/SELL signal
    if sl_hits:
        _last_signal_overall = "NEUTRAL"
        _signal_buf.clear()   # restart confirmation streak after trade closes

    # Update unrealised P&L on open paper trades
    _executor.update_unrealised(ltp_map)

    # Persist intraday state so server restarts don't lose data
    _executor.save_session()

    # Auto-stop if daily profit target hit
    if _executor.check_profit_target():
        global _auto_trade_enabled
        _auto_trade_enabled = False
        _save_day_to_history(_executor)
        _signal_log.append({
            "ts":         reading["ts"],
            "overall":    "TARGET_HIT",
            "confidence": "DAY",
            "text":       "Daily profit target ₹10,000 reached — trading stopped for today",
        })

    with _lock:
        prev_high = _state.get("week_high", 0)
        prev_low  = _state.get("week_low",  0)
    week_high = max(prev_high, spot) if prev_high else spot
    week_low  = min(prev_low,  spot) if prev_low  else spot

    with _lock:
        _state.update({
            "last_update":    reading["ts"],
            "spot":           spot,
            "synth_premium":  reading["synth_premium"],
            "expiry":         expiry,
            "signal":         signal,
            "top_oi":         top_oi,
            "strikes":        reading["strikes"],
            "instrument_keys": reading["instrument_keys"],
            "atm_ce_key":     reading["atm_ce_key"],
            "atm_pe_key":     reading["atm_pe_key"],
            "atm_ce_ltp":     reading["atm_ce_ltp"],
            "atm_pe_ltp":     reading["atm_pe_ltp"],
            "atm_ce_vol":     atm_ce_vol,
            "atm_pe_vol":     atm_pe_vol,
            "auto_trade":     _auto_trade_enabled,
            "paper_mode":     Config.PAPER_TRADE,
            "ltp_map":        ltp_map,
            "week_high":      week_high,
            "week_low":       week_low,
            "error":          None,
        })

    if signal["overall"] != "NEUTRAL":
        # Show the first bullet that matches the overall direction (not just bullets[0])
        _dir_type = "BULLISH" if signal["overall"] == "BUY" else "BEARISH"
        _matching = [b for b in signal["bullets"] if b.get("type") == _dir_type]
        _log_text = _matching[0]["text"] if _matching else (signal["bullets"][0]["text"] if signal["bullets"] else "")
        _signal_log.append({
            "ts":         reading["ts"],
            "overall":    signal["overall"],
            "confidence": signal["confidence"],
            "text":       _log_text,
        })

    new_overall = signal["overall"]

    # Momentum alignment veto — don't trade against confirmed spot trend
    trade_dir = confirmed_dir
    if trade_dir != "NEUTRAL" and len(_readings) >= 6:
        anchor_sp = _readings[0].get("spot", 0)
        curr_sp   = reading.get("spot", 0)
        sp_trend  = curr_sp - anchor_sp   # positive = rising, negative = falling
        if trade_dir == "BUY"  and sp_trend < -15:
            trade_dir = "NEUTRAL"   # spot fell 15+ pts — no CE entry against trend
            _signal_log.append({"ts": reading["ts"], "overall": "SKIP", "confidence": "",
                "text": f"BUY vetoed — spot trend {sp_trend:.0f} pts (falling) opposes CE entry"})
        elif trade_dir == "SELL" and sp_trend > 15:
            trade_dir = "NEUTRAL"   # spot rose 15+ pts — no PE entry against trend
            _signal_log.append({"ts": reading["ts"], "overall": "SKIP", "confidence": "",
                "text": f"SELL vetoed — spot trend +{sp_trend:.0f} pts (rising) opposes PE entry"})

    if (
        _auto_trade_enabled
        and trade_dir != "NEUTRAL"
        and trade_dir != _last_signal_overall
    ):
        result = _executor.on_signal(
            overall    = trade_dir,
            confidence = signal["confidence"],
            atm_ce_key = reading["atm_ce_key"],
            atm_pe_key = reading["atm_pe_key"],
            atm_ce_ltp = reading["atm_ce_ltp"],
            atm_pe_ltp = reading["atm_pe_ltp"],
            atm_ce_vol = atm_ce_vol,
            atm_pe_vol = atm_pe_vol,
        )
        if result:
            skip_reason = result.get("reason", "")
            # Lock dedup only if order placed OR position already exists.
            # Skips for "outside window" or "Done for the day" allow retrying on next poll.
            if not result.get("skipped") or "already open" in skip_reason or "Max" in skip_reason:
                _last_signal_overall = trade_dir
            _signal_log.append({
                "ts":         reading["ts"],
                "overall":    "ORDER",
                "confidence": "",
                "text":       str(result),
            })
    elif new_overall == "NEUTRAL":
        if not _executor.open_trades():
            _last_signal_overall = "NEUTRAL"


def _in_market_hours() -> bool:
    now = _now_ist()
    if now.weekday() >= 5:
        return False
    market_open  = now.replace(hour=9,  minute=0,  second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=45, second=0, microsecond=0)
    return market_open <= now <= market_close


def _is_weekday() -> bool:
    return _now_ist().weekday() < 5


def _fast_cmp_poll():
    """Fast path: refresh LTP only for open trades, check SL/target, update unrealised P&L.

    Uses Dhan market-feed endpoint (lightweight) instead of the full option chain.
    Runs every 5 s; full option-chain + signal poll runs every 20 s.
    """
    global _last_signal_overall
    open_trades = _executor.open_trades()
    if not open_trades:
        return

    sec_ids = [t["instrument_key"] for t in open_trades if t.get("instrument_key")]
    if not sec_ids:
        return

    try:
        client  = DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN)
        ltp_map = client.get_ltp_batch(sec_ids)
    except Exception:
        with _lock:
            ltp_map = dict(_state.get("ltp_map", {}))

    if not ltp_map:
        return

    sl_hits = _executor.check_paper_sl(ltp_map)
    for hit in sl_hits:
        pnl      = hit.get("realised_pnl", 0)
        hit_type = hit.get("status", "SL_HIT")
        emoji    = "✓" if hit_type == "TARGET_HIT" else "✗"
        _signal_log.append({
            "ts":         hit.get("exit_time", _now_ist().strftime("%H:%M:%S")),
            "overall":    hit_type,
            "confidence": "PAPER",
            "text":       f"{emoji} {hit['side']} {hit_type} @ {hit.get('exit_price',0):.2f} | "
                          f"P&L: {'+'if pnl>=0 else ''}{pnl:.0f}",
        })
    if sl_hits:
        _last_signal_overall = "NEUTRAL"   # allow re-entry after trade closes
        _signal_buf.clear()                # clear confirmation streak so old cached BUY/SELL does not re-trigger

    _executor.update_unrealised(ltp_map)


def _background_loop():
    backoff            = 0
    first_run          = True  # one startup poll outside market hours to populate display
    _last_loop_date    = ""
    _last_signal_time  = 0.0   # epoch timestamp of last full option-chain poll
    SIGNAL_INTERVAL    = 40    # seconds between full option-chain / signal polls
    CMP_INTERVAL       = 5     # seconds between fast CMP / SL polls

    while True:
        in_market = _in_market_hours()

        # On weekends skip entirely — no API calls at all
        if not _is_weekday():
            time.sleep(300)
            continue

        # New trading day detection — reset executor state at day boundary
        today = _now_ist().strftime("%Y-%m-%d")
        if today != _last_loop_date:
            if _last_loop_date:   # not first ever run — genuine day change
                _executor.new_day()
                _signal_log.append({
                    "ts":         _now_ist().strftime("%H:%M:%S"),
                    "overall":    "INFO",
                    "confidence": "",
                    "text":       f"New trading day {today} — session reset",
                })
            _last_loop_date = today

        # Outside market hours on weekdays: one startup fetch, then long pause
        if not in_market:
            if first_run:
                first_run = False
                try:
                    _poll_once()
                except Exception:
                    pass
            with _lock:
                _state["error"] = None
            time.sleep(300)
            continue

        first_run = False

        # ---- Fast path: CMP + SL (every 5 s) ----
        try:
            _fast_cmp_poll()
        except Exception:
            pass

        # ---- Slow path: full option-chain + signals (every 20 s) ----
        now_ts = time.time()
        if now_ts - _last_signal_time >= SIGNAL_INTERVAL:
            if backoff > 0:
                time.sleep(backoff)
                backoff = 0
            try:
                _poll_once()
                _last_signal_time = now_ts
            except Exception as e:
                err = str(e)
                with _lock:
                    _state["error"] = err
                if "429" in err:
                    backoff = 60
                    _signal_log.append({
                        "ts":         _now_ist().strftime("%H:%M:%S"),
                        "overall":    "WARN",
                        "confidence": "",
                        "text":       "Dhan 429 rate-limit — pausing 60 s",
                    })
                elif "401" in err:
                    backoff = 30
                    _signal_log.append({
                        "ts":         _now_ist().strftime("%H:%M:%S"),
                        "overall":    "WARN",
                        "confidence": "",
                        "text":       "Dhan 401 auth failed — update token via 🔑 Token button",
                    })

        time.sleep(CMP_INTERVAL)


# ------------------------------------------------------------------ #
# Flask routes
# ------------------------------------------------------------------ #

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/test_dhan")
def api_test_dhan():
    """Debug endpoint — raw Dhan API responses to verify connectivity."""
    if not Config.DHAN_CLIENT_ID or not Config.DHAN_ACCESS_TOKEN:
        return jsonify({"error": "DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN missing in .env"})

    out    = {}
    client = DhanClient(Config.DHAN_CLIENT_ID, Config.DHAN_ACCESS_TOKEN)

    # 1. Raw expiry list response (shows exact format Dhan returns)
    try:
        raw_exp = client.get_expiry_dates_raw()
        out["expiry_raw"] = raw_exp
    except Exception as e:
        out["expiry_raw"] = {"error": str(e)}

    time.sleep(1)

    # 2. Parsed expiry dates
    try:
        dates = client.get_expiry_dates()
        out["expiry_list"] = {"status": "ok", "dates": dates[:6]}
    except Exception as e:
        out["expiry_list"] = {"error": str(e)}

    time.sleep(1)

    # 3. Spot LTP
    try:
        spot = client.get_spot()
        out["spot"] = {"status": "ok", "value": spot}
    except Exception as e:
        out["spot"] = {"error": str(e)}

    time.sleep(1)

    # 4. Option chain (first 2 rows)
    try:
        expiry = nearest_nifty_expiry(client)
        chain  = client.get_option_chain(expiry)
        out["option_chain"] = {
            "status":    "ok",
            "expiry":    expiry,
            "row_count": len(chain),
            "sample":    chain[:2],
        }
    except Exception as e:
        out["option_chain"] = {"error": str(e)}

    return jsonify(out)


@app.route("/api/state")
def api_state():
    with _lock:
        s = dict(_state)
    s["signal_log"]       = list(_signal_log)
    s["positions"]        = _tracker.to_dict()
    s["orders"]           = _executor.order_history()
    s["open_trades"]      = _executor.open_trades()
    s["session_pnl"]      = _executor.session_pnl()
    s["unrealised_pnl"]   = _executor.unrealised_pnl()
    s["done_for_day"]     = _executor.is_done()
    s.pop("strikes", None)
    s.pop("instrument_keys", None)
    s.pop("ltp_map", None)
    return jsonify(s)


@app.route("/api/strikes")
def api_strikes():
    with _lock:
        return jsonify({"strikes": _state.get("strikes", {}),
                        "spot":    _state.get("spot", 0)})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    threading.Thread(target=_poll_once, daemon=True).start()
    return jsonify({"status": "refreshing"})


# ------------------------------------------------------------------ #
# Auto-trade
# ------------------------------------------------------------------ #

@app.route("/api/auto_trade", methods=["GET"])
def api_auto_trade_status():
    return jsonify({"enabled": _auto_trade_enabled})


@app.route("/api/auto_trade", methods=["POST"])
def api_auto_trade_toggle():
    global _auto_trade_enabled, _last_signal_overall
    data    = request.get_json(force=True)
    enabled = bool(data.get("enabled", False))
    _auto_trade_enabled  = enabled
    _last_signal_overall = "NEUTRAL"
    with _lock:
        _state["auto_trade"] = enabled
    return jsonify({"enabled": enabled})


@app.route("/api/orders", methods=["GET"])
def api_orders():
    return jsonify({
        "orders":      _executor.order_history(),
        "open_trades": _executor.open_trades(),
        "session_pnl": _executor.session_pnl(),
    })


@app.route("/api/orders/manual", methods=["POST"])
def api_manual_order():
    data = request.get_json(force=True)
    side = data.get("side", "CE")
    with _lock:
        atm_ce_key = _state.get("atm_ce_key")
        atm_pe_key = _state.get("atm_pe_key")
        atm_ce_ltp = _state.get("atm_ce_ltp", 0)
        atm_pe_ltp = _state.get("atm_pe_ltp", 0)
        atm_ce_vol = _state.get("atm_ce_vol", 0)
        atm_pe_vol = _state.get("atm_pe_vol", 0)
    if side == "CE":
        result = _executor._enter("CE", atm_ce_key, atm_ce_ltp, 65, atm_ce_vol)
    else:
        result = _executor._enter("PE", atm_pe_key, atm_pe_ltp, 65, atm_pe_vol)
    return jsonify(result)


@app.route("/api/orders/exit", methods=["POST"])
def api_exit_trade():
    data = request.get_json(force=True)
    side = data.get("side", "CE")
    with _lock:
        ltp_map = dict(_state.get("ltp_map", {}))
    result = _executor.exit_trade(side, ltp_map=ltp_map)
    return jsonify(result or {"error": "No open trade"})


@app.route("/api/done_for_day", methods=["POST"])
def api_done_for_day():
    global _auto_trade_enabled
    _executor.done_for_day()
    _auto_trade_enabled = False
    with _lock:
        _state["auto_trade"] = False
    _save_day_to_history(_executor)
    return jsonify({"status": "done", "message": "No more orders today"})


@app.route("/api/reset_day", methods=["POST"])
def api_reset_day():
    """Clear done-for-day flag so trading can resume (e.g. after overnight rollover)."""
    global _auto_trade_enabled
    _executor.new_day()
    _auto_trade_enabled = False   # user still needs to explicitly re-enable auto-trade
    with _lock:
        _state["auto_trade"] = False
    return jsonify({"status": "ok", "message": "Day reset — enable auto-trade to resume"})


@app.route("/api/update_token", methods=["POST"])
def api_update_token():
    """Update Dhan access token without restarting the server.
    Saves to DATA_DIR/token_override.txt so it survives restarts.
    """
    data  = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"error": "token required"}), 400
    # Persist to file so server restarts pick it up
    override_path = os.path.join(_DATA_DIR, "token_override.txt")
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(override_path, "w") as f:
            f.write(token)
    except Exception as e:
        return jsonify({"error": f"could not save token: {e}"}), 500
    # Update in-memory config immediately
    Config.DHAN_ACCESS_TOKEN = token
    return jsonify({"ok": True, "message": "Token updated — takes effect on next poll"})


@app.route("/api/orders/book", methods=["GET"])
def api_order_book():
    return jsonify({"orders": _executor.fetch_order_book()})


# ------------------------------------------------------------------ #
# Positions
# ------------------------------------------------------------------ #

@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/history/import", methods=["POST"])
def api_history_import():
    """Replace history.json with uploaded data (used for backup restore after redeploy)."""
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({"error": "expected a JSON array"}), 400
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        # Deduplicate by date — keep last occurrence of each date
        seen = {}
        for entry in data:
            seen[entry.get("date", "")] = entry
        deduped = list(seen.values())
        with open(_HISTORY_FILE, "w") as f:
            json.dump(deduped, f, indent=2)
        return jsonify({"ok": True, "entries": len(deduped)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/history")
def api_history():
    history = _load_history()
    today   = _now_ist().strftime("%Y-%m-%d")

    # Always inject live today data so dashboard shows intraday without needing Done for Day
    with _lock:
        orders     = _executor.order_history()
        open_trades = _executor.open_trades()
    closed     = [o for o in orders if o.get("transaction_type") == "SELL" and "realised_pnl" in o]
    realised   = round(_executor.session_pnl(), 2)
    unrealised = round(_executor.unrealised_pnl(), 2)
    wins       = sum(1 for o in closed if o.get("realised_pnl", 0) > 0)
    losses     = sum(1 for o in closed if o.get("realised_pnl", 0) < 0)
    is_paper   = (open_trades[0].get("paper", True) if open_trades
                  else (closed[0].get("paper", True) if closed else True))

    if closed or open_trades:
        # Remove any saved version of today (live data is fresher)
        history = [h for h in history if h.get("date") != today]
        history.append({
            "date":          today,
            "realised_pnl":  realised,
            "unrealised_pnl": unrealised,
            "trades":        len(closed),
            "open":          len(open_trades),
            "wins":          wins,
            "losses":        losses,
            "paper":         is_paper,
            "live":          True,
            "detail": [
                {
                    "side":   o.get("side", "?"),
                    "fill":   o.get("fill_price", 0),
                    "pnl":    o.get("realised_pnl", 0),
                    "status": o.get("status", "CLOSED"),
                    "time":   o.get("time", ""),
                }
                for o in closed
            ],
        })

    return jsonify(history)


@app.route("/api/positions", methods=["GET"])
def api_positions():
    return jsonify(_tracker.to_dict())


@app.route("/api/positions", methods=["POST"])
def api_add_position():
    data = request.get_json(force=True)
    pos  = _tracker.add(
        symbol    = data.get("symbol", ""),
        buy_price = float(data.get("buy_price", 0)),
        qty       = int(data.get("qty", 1)),
        stop_loss = float(data["stop_loss"]) if data.get("stop_loss") else None,
        target    = float(data["target"])    if data.get("target")    else None,
        notes     = data.get("notes", ""),
        tag       = data.get("tag", "INTRADAY"),
    )
    return jsonify({"status": "ok", "position": pos})


@app.route("/api/positions/<int:pos_id>", methods=["PATCH"])
def api_update_position(pos_id):
    data = request.get_json(force=True)
    if "stop_loss" in data:
        _tracker.update_sl(pos_id, float(data["stop_loss"]))
    if "target" in data:
        _tracker.update_target(pos_id, float(data["target"]))
    return jsonify({"status": "ok"})


@app.route("/api/positions/<int:pos_id>", methods=["DELETE"])
def api_delete_position(pos_id):
    exit_price = request.args.get("exit_price")
    if exit_price:
        _tracker.close(pos_id, float(exit_price))
    else:
        _tracker.remove(pos_id)
    return jsonify({"status": "ok"})


@app.route("/api/positions/ltp", methods=["POST"])
def api_refresh_position_prices():
    ltp_map = request.get_json(force=True)
    alerts  = _tracker.refresh_prices(ltp_map)
    return jsonify({"alerts": alerts, "summary": _tracker.pnl_summary()})


@app.route("/api/positions/weekly_pe", methods=["POST"])
def api_add_weekly_pe():
    data = request.get_json(force=True)
    pos  = _tracker.add_weekly_pe_sell(
        strike     = int(data.get("strike", 0)),
        expiry     = data.get("expiry", nearest_nifty_expiry()),
        sell_price = float(data.get("sell_price", 0)),
        stop_loss  = float(data["stop_loss"]) if data.get("stop_loss") else None,
        qty        = int(data.get("qty", 1)),
    )
    return jsonify({"status": "ok", "position": pos})


# ------------------------------------------------------------------ #
# Screenshot (optional — needs anthropic package)
# ------------------------------------------------------------------ #

@app.route("/api/parse_screenshot", methods=["POST"])
def api_parse_screenshot():
    try:
        return _do_parse_screenshot()
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "detail": traceback.format_exc()}), 500


def _do_parse_screenshot():
    try:
        import anthropic
    except ImportError:
        return jsonify({"error": "anthropic not installed — screenshot parsing unavailable"}), 400

    file = request.files.get("image")
    if not file:
        return jsonify({"error": "no image uploaded"}), 400

    img_b64    = base64.b64encode(file.read()).decode()
    media_type = file.mimetype or "image/png"

    prompt = """Parse this Sensibull / NSE option chain screenshot.
Return JSON only:
{
  "spot": <number>,
  "expiry": "<YYYY-MM-DD>",
  "strikes": {"<strike>": {"call_oi": <Lakhs>, "put_oi": <Lakhs>,
                            "call_ltp": <num>, "put_ltp": <num>}},
  "atm_ce_ltp": <num>, "atm_pe_ltp": <num>,
  "synth_premium": <num>, "pcr": <num or null>
}
Return ONLY valid JSON. Unknown fields → null."""

    client_ai = anthropic.Anthropic()
    response  = client_ai.messages.create(
        model      = "claude-sonnet-4-5",
        max_tokens = 2000,
        messages   = [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64",
                                             "media_type": media_type, "data": img_b64}},
                {"type": "text",  "text": prompt},
            ],
        }],
    )

    raw_text = response.content[0].text.strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return jsonify({"error": "Claude response was not valid JSON",
                        "raw": raw_text[:500]}), 500

    if parsed.get("spot") and parsed.get("strikes"):
        reading = {
            "ts":            _now_ist().strftime("%H:%M:%S"),
            "spot":          parsed["spot"],
            "synth_premium": parsed.get("synth_premium") or 0,
            "strikes":       {int(k): v for k, v in parsed["strikes"].items()},
            "ivp_proxy":     (parsed.get("atm_ce_ltp") or 0) + (parsed.get("atm_pe_ltp") or 0),
        }
        _readings.append(reading)
        prev   = _readings[-2] if len(_readings) >= 2 else None
        anchor = _readings[0]  if len(_readings) >= 6 else None
        signal = compute_signals(reading, prev, anchor)
        parsed["signal"] = signal

    return jsonify(parsed)


# ------------------------------------------------------------------ #
# Entry point
# ------------------------------------------------------------------ #

def main():
    if not Config.DHAN_CLIENT_ID or not Config.DHAN_ACCESS_TOKEN:
        print("ERROR: DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN missing in .env — cannot start.")
        return

    t = threading.Thread(target=_background_loop, daemon=True, name="dhan-poller")
    t.start()
    print(f"Dhan poller started. Client ID: {Config.DHAN_CLIENT_ID}")
    print("Web server: http://localhost:5000")
    print("Debug:      http://localhost:5000/api/test_dhan")
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
else:
    # Imported by gunicorn — start background poller at module load time
    _t = threading.Thread(target=_background_loop, daemon=True, name="dhan-poller")
    _t.start()
