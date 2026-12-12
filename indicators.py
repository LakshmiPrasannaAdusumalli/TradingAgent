"""EMA-9, VWAP, and volume analysis helpers."""
from typing import Optional


# ------------------------------------------------------------------ #
# EMA
# ------------------------------------------------------------------ #

def calculate_ema(prices: list[float], period: int = 9) -> list[Optional[float]]:
    """
    Returns EMA values aligned with `prices`.
    First (period-1) values are None (insufficient data to seed).
    """
    n = len(prices)
    if n == 0:
        return []
    if n < period:
        return [None] * n

    k = 2.0 / (period + 1)
    result: list[Optional[float]] = [None] * (period - 1)
    result.append(sum(prices[:period]) / period)   # seed = SMA

    for price in prices[period:]:
        result.append(price * k + result[-1] * (1 - k))

    return result


def ema_signal(closes: list[float], period: int = 9) -> dict:
    """
    Evaluate EMA-9 signal on the most recent two candles.

    Returns:
        signal:   'BUY' | 'SELL' | 'HOLD'
        cross:    True when a crossover just occurred on the last candle
        position: 'ABOVE' | 'BELOW' | 'UNKNOWN'
        ema_now:  current EMA value (float or None)
    """
    if len(closes) < 2:
        return dict(signal="HOLD", cross=False, position="UNKNOWN", ema_now=None)

    ema       = calculate_ema(closes, period)
    curr_ema  = ema[-1]
    prev_ema  = ema[-2]
    curr_c    = closes[-1]
    prev_c    = closes[-2]

    if curr_ema is None or prev_ema is None:
        return dict(signal="HOLD", cross=False, position="UNKNOWN", ema_now=curr_ema)

    if prev_c <= prev_ema and curr_c > curr_ema:
        signal, cross = "BUY", True
    elif prev_c >= prev_ema and curr_c < curr_ema:
        signal, cross = "SELL", True
    else:
        signal, cross = "HOLD", False

    return dict(
        signal=signal,
        cross=cross,
        position="ABOVE" if curr_c > curr_ema else "BELOW",
        ema_now=round(curr_ema, 2),
    )


# ------------------------------------------------------------------ #
# VWAP  (cumulative from session open)
# ------------------------------------------------------------------ #

def calculate_vwap(candles: list) -> list[float]:
    """
    Cumulative session VWAP from the first candle onward.
    candle format: [timestamp, open, high, low, close, volume, oi]

    Returns one VWAP value per candle (aligned index).
    """
    cum_tpv = 0.0   # Σ(typical_price × volume)
    cum_vol = 0.0   # Σ(volume)
    result  = []

    for c in candles:
        h, l, close, vol = c[2], c[3], c[4], c[5]
        tp       = (h + l + close) / 3.0
        cum_tpv += tp * vol
        cum_vol += vol
        result.append(round(cum_tpv / cum_vol, 2) if cum_vol > 0 else close)

    return result


def vwap_signal(candles: list) -> dict:
    """
    Returns the latest VWAP value and whether price just crossed it.

    Returns:
        vwap:     float | None
        position: 'ABOVE' | 'BELOW' | 'UNKNOWN'
        cross:    True if VWAP crossover on the last candle
    """
    if len(candles) < 2:
        return dict(vwap=None, position="UNKNOWN", cross=False)

    vwap_series = calculate_vwap(candles)
    closes      = [c[4] for c in candles]

    curr_vwap = vwap_series[-1]
    prev_vwap = vwap_series[-2]
    curr_c    = closes[-1]
    prev_c    = closes[-2]

    bull_cross = prev_c <= prev_vwap and curr_c > curr_vwap
    bear_cross = prev_c >= prev_vwap and curr_c < curr_vwap

    return dict(
        vwap=curr_vwap,
        position="ABOVE" if curr_c > curr_vwap else "BELOW",
        cross=bull_cross or bear_cross,
    )


# ------------------------------------------------------------------ #
# Volume — ongoing, minute-by-minute
# ------------------------------------------------------------------ #

def volume_trend(volumes: list[float], window: int = 5) -> str:
    """
    Compare average volume of the last `window` candles to the previous
    `window` candles to determine if participation is building or fading.

    Returns: 'RISING' | 'FALLING' | 'FLAT'
    """
    if len(volumes) < window * 2:
        return "FLAT"

    recent    = volumes[-window:]
    previous  = volumes[-(window * 2):-window]
    avg_r     = sum(recent)   / len(recent)
    avg_p     = sum(previous) / len(previous)

    if avg_p == 0:
        return "FLAT"

    change_pct = (avg_r - avg_p) / avg_p * 100
    if change_pct > 10:
        return "RISING"
    if change_pct < -10:
        return "FALLING"
    return "FLAT"


def volume_percentile(volumes: list[float]) -> int:
    """
    Rank the current candle's volume among all candles seen so far today.
    Returns 0-100 (100 = highest volume bar of the day so far).
    """
    if len(volumes) < 2:
        return 50
    cur   = volumes[-1]
    rest  = volumes[:-1]
    below = sum(1 for v in rest if v <= cur)
    return round(below / len(rest) * 100)


def volume_analysis(volumes: list[float], lookback: int = 20, spike_mult: float = 1.5) -> dict:
    """
    Full ongoing volume analysis — called every minute.

    Returns:
        rel_vol:    current bar vol / rolling avg (last `lookback` bars)
        spike:      True when rel_vol >= spike_mult
        trend:      'RISING' | 'FALLING' | 'FLAT'  (last 5 vs prior 5 candles)
        pct_rank:   percentile rank in today's session (0-100)
        cum_vol:    cumulative session volume
        avg_vol:    rolling average bar volume
        cur_vol:    current bar volume
    """
    if not volumes:
        return dict(rel_vol=1.0, spike=False, trend="FLAT", pct_rank=50, cum_vol=0, avg_vol=0, cur_vol=0)

    cur_vol  = volumes[-1]
    cum_vol  = int(sum(volumes))
    history  = volumes[-(lookback + 1):-1]
    avg_vol  = sum(history) / len(history) if history else cur_vol
    rel_vol  = cur_vol / avg_vol if avg_vol > 0 else 1.0

    return dict(
        rel_vol  = round(rel_vol, 2),
        spike    = rel_vol >= spike_mult,
        trend    = volume_trend(volumes),
        pct_rank = volume_percentile(volumes),
        cum_vol  = cum_vol,
        avg_vol  = round(avg_vol),
        cur_vol  = int(cur_vol),
    )
