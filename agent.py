"""
Intraday Signal Agent — main loop.

Polls Upstox v2 every 60 s for 1-min candles + option chain.
Displays EMA-9 / Max Pain / Volume signals in a live Rich dashboard.

Usage:
    python agent.py

Requirements:
    pip install -r requirements.txt
    Set UPSTOX_ACCESS_TOKEN in .env  (refresh every trading day)
"""
import asyncio
import sys
from collections import deque
from datetime import date, datetime, timedelta

from rich.console import Console
from rich.live import Live

from config import Config
from display import log_line, render
from max_pain import calculate_max_pain
from signals import Signal, build_signal
from upstox_api import UpstoxClient

console = Console()

# ------------------------------------------------------------------ #
# Expiry helpers
# ------------------------------------------------------------------ #

def _next_weekday(d: date, weekday: int) -> date:
    """Return the next occurrence of `weekday` (0=Mon … 6=Sun) on or after `d`."""
    delta = (weekday - d.weekday()) % 7
    return d + timedelta(days=delta)


def nearest_nifty_expiry() -> str:
    """NIFTY weekly options expire on Thursdays (weekday=3)."""
    return _next_weekday(date.today(), 3).isoformat()


def nearest_banknifty_expiry() -> str:
    """BANKNIFTY weekly options expire on Wednesdays (weekday=2)."""
    return _next_weekday(date.today(), 2).isoformat()


# ------------------------------------------------------------------ #
# Market hours guard
# ------------------------------------------------------------------ #

def in_market_hours() -> bool:
    now = datetime.now()
    open_  = now.replace(hour=Config.MARKET_OPEN_H,  minute=Config.MARKET_OPEN_M,  second=0, microsecond=0)
    close_ = now.replace(hour=Config.MARKET_CLOSE_H, minute=Config.MARKET_CLOSE_M, second=0, microsecond=0)
    return open_ <= now <= close_


# ------------------------------------------------------------------ #
# Instrument registry
# ------------------------------------------------------------------ #

INSTRUMENTS = [
    dict(name="NIFTY",    index_key=Config.NIFTY_KEY,    fut_key=Config.NIFTY_FUT_KEY,    strike_gap=Config.NIFTY_STRIKE_GAP),
    dict(name="BANKNIFTY",index_key=Config.BANKNIFTY_KEY,fut_key=Config.BANKNIFTY_FUT_KEY,strike_gap=Config.BANKNIFTY_STRIKE_GAP),
]


# ------------------------------------------------------------------ #
# Main agent loop
# ------------------------------------------------------------------ #

async def run() -> None:
    if not Config.ACCESS_TOKEN:
        console.print("[bold red]ERROR:[/bold red] UPSTOX_ACCESS_TOKEN is empty.")
        console.print("  1. Create a .env file in trading_agent/")
        console.print("  2. Add:  UPSTOX_ACCESS_TOKEN=<your_daily_token>")
        console.print("  3. Get the token from: https://developer.upstox.com/")
        sys.exit(1)

    client = UpstoxClient(Config.ACCESS_TOKEN)

    # Auto-discover futures keys if not set in .env
    for inst in INSTRUMENTS:
        if not inst["fut_key"]:
            console.print(f"[dim]Discovering {inst['name']} futures key…[/dim]")
            key = await client.find_futures_key(inst["name"])
            if key:
                inst["fut_key"] = key
                console.print(f"[dim]  → {key}[/dim]")
            else:
                console.print(f"[yellow]  Could not find {inst['name']} futures. Set NIFTY_FUTURES_KEY in .env to skip this.[/yellow]")

    nifty_expiry    = nearest_nifty_expiry()
    bnf_expiry      = nearest_banknifty_expiry()
    expiry_map      = {"NIFTY": nifty_expiry, "BANKNIFTY": bnf_expiry}
    console.print(f"[dim]NIFTY expiry: {nifty_expiry}  |  BANKNIFTY expiry: {bnf_expiry}[/dim]")

    # State
    candles_map:  dict[str, list] = {i["name"]: [] for i in INSTRUMENTS}
    opt_data_map: dict[str, dict] = {i["name"]: {} for i in INSTRUMENTS}
    htf_map:      dict[str, dict] = {i["name"]: {"daily": [], "weekly": []} for i in INSTRUMENTS}
    signals: list[Signal]         = [build_signal(i["name"], [], {}) for i in INSTRUMENTS]
    signal_log: deque[str]        = deque(maxlen=100)
    opt_refresh_counter           = 0   # refresh option chain every 5 polls
    htf_refresh_counter           = 0   # refresh HTF candles every Config.DMC_HTF_REFRESH_POLLS

    async def refresh() -> None:
        nonlocal opt_refresh_counter, htf_refresh_counter
        opt_refresh_counter += 1
        htf_refresh_counter += 1
        fetch_opts = (opt_refresh_counter % 5 == 1)   # first run + every 5 min
        fetch_htf  = (htf_refresh_counter % Config.DMC_HTF_REFRESH_POLLS == 1)  # first + hourly

        new_signals = []
        for inst in INSTRUMENTS:
            name      = inst["name"]
            index_key = inst["index_key"]
            fut_key   = inst["fut_key"]

            # --- Candles: index + futures (if key known) ---
            try:
                candles_map[name] = await client.get_intraday_candles(index_key, "1minute")
            except Exception as e:
                console.log(f"[yellow]{name} index candles: {e}[/yellow]")

            if fut_key:
                try:
                    fut_candles = await client.get_intraday_candles(fut_key, "1minute")
                    if len(fut_candles) > len(candles_map[name]):
                        candles_map[name] = fut_candles
                except Exception as e:
                    console.log(f"[yellow]{name} futures candles: {e}[/yellow]")

            # --- Option chain (throttled) ---
            if fetch_opts:
                expiry = expiry_map[name]
                try:
                    chain = await client.get_option_chain(index_key, expiry)
                    opt_data_map[name] = calculate_max_pain(chain)
                except Exception as e:
                    console.log(f"[yellow]{name} option chain: {e}[/yellow]")

            # --- HTF candles for DMC (refresh once per hour) ---
            if fetch_htf:
                try:
                    htf_map[name]["daily"] = await client.get_historical_candles(
                        index_key, "1day", Config.DMC_DAILY_LOOKBACK
                    )
                except Exception as e:
                    console.log(f"[yellow]{name} daily candles (DMC): {e}[/yellow]")
                try:
                    htf_map[name]["weekly"] = await client.get_historical_candles(
                        index_key, "1week", Config.DMC_WEEKLY_LOOKBACK
                    )
                except Exception as e:
                    console.log(f"[yellow]{name} weekly candles (DMC): {e}[/yellow]")

            sig = build_signal(name, candles_map[name], opt_data_map[name], inst["strike_gap"], htf_map[name])
            new_signals.append(sig)

        # --- Live LTP for all index instruments (single batch call) ---
        try:
            index_keys = [inst["index_key"] for inst in INSTRUMENTS]
            ltp_map    = await client.get_ltp(index_keys)
            for sig, inst in zip(new_signals, INSTRUMENTS):
                live_price = ltp_map.get(inst["index_key"])
                if live_price is not None:
                    sig.cmp = live_price
        except Exception as e:
            console.log(f"[yellow]LTP fetch failed: {e}[/yellow]")

        # --- Log events ---
        for sig in new_signals:
            ema_event = sig.cross and sig.signal in ("BUY", "SELL")
            opt_event = sig.opt_signal in ("CE_BUY", "PE_BUY", "BREAKOUT_CE", "BREAKDOWN_PE")
            smc_event = sig.smc_signal in ("IN_BULL_ZONE", "IN_BEAR_ZONE")
            dmc_event = sig.dmc_signal in ("BLIND_BUY", "BLIND_SELL")
            if ema_event or opt_event or smc_event or dmc_event:
                signal_log.append(log_line(sig))

        return new_signals

    # Initial data fetch
    console.print("[dim]Fetching initial market data…[/dim]")
    signals = await refresh()

    # Live dashboard
    with Live(render(signals, list(signal_log)), console=console, refresh_per_second=1) as live:
        while True:
            if not in_market_hours():
                # Outside trading hours — slow refresh, show last state
                live.update(render(signals, list(signal_log)))
                await asyncio.sleep(60)
                continue

            signals = await refresh()
            live.update(render(signals, list(signal_log)))

            # Sleep until ~1 second into the next minute candle
            now = datetime.now()
            sleep_secs = max(60 - now.second + 1, 10)
            await asyncio.sleep(sleep_secs)


def main() -> None:
    console.print("[bold cyan]Intraday Signal Agent starting…[/bold cyan]")
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/dim]")


if __name__ == "__main__":
    main()
