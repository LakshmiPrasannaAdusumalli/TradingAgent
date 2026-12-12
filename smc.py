"""
Smart Money Concepts — Fair Value Gaps (FVG) and Order Blocks (OB).

FVG:  3-candle price imbalance where the gap between candle-1 and candle-3
      was never re-entered.  Unfilled gaps act as magnet/reaction zones.

OB:   Last opposite-direction candle before a strong displacement (3+
      consecutive same-direction candles).  Institutions left orders there;
      price often returns and reacts.
"""
from typing import Optional


# ------------------------------------------------------------------ #
# Fair Value Gap detection
# ------------------------------------------------------------------ #

def detect_fvgs(candles: list, min_gap_pts: float = 5.0, lookback: int = 100) -> list[dict]:
    """
    Return all UNMITIGATED FVGs found in the last `lookback` candles.

    Bullish FVG  — low[i+2] > high[i]   → zone = (high[i], low[i+2])
                   gap left by fast upward move; acts as support when revisited.

    Bearish FVG  — high[i+2] < low[i]   → zone = (high[i+2], low[i])
                   gap left by fast downward move; acts as resistance when revisited.

    Mitigation:
      Bullish FVG mitigated when any later candle's low  ≤ zone top  (price re-enters gap from above).
      Bearish FVG mitigated when any later candle's high ≥ zone bottom (price re-enters gap from below).
    """
    if len(candles) < 3:
        return []

    scan = candles[-min(lookback + 2, len(candles)):]
    fvgs: list[dict] = []

    for i in range(len(scan) - 2):
        h1, l1 = scan[i][2],     scan[i][3]
        h3, l3 = scan[i + 2][2], scan[i + 2][3]
        ts     = scan[i + 1][0]  # middle (impulse) candle timestamp

        # Bullish FVG
        if l3 > h1 and (l3 - h1) >= min_gap_pts:
            mitigated = any(scan[k][3] <= l3 for k in range(i + 3, len(scan)))
            if not mitigated:
                fvgs.append(dict(
                    type="BULLISH", top=round(l3, 2), bottom=round(h1, 2),
                    size=round(l3 - h1, 2), ts=ts,
                ))

        # Bearish FVG
        if h3 < l1 and (l1 - h3) >= min_gap_pts:
            mitigated = any(scan[k][2] >= h3 for k in range(i + 3, len(scan)))
            if not mitigated:
                fvgs.append(dict(
                    type="BEARISH", top=round(l1, 2), bottom=round(h3, 2),
                    size=round(l1 - h3, 2), ts=ts,
                ))

    return fvgs


# ------------------------------------------------------------------ #
# Order Block detection
# ------------------------------------------------------------------ #

def detect_order_blocks(
    candles:          list,
    displacement_len: int   = 3,
    min_body_pct:     float = 0.4,
    lookback:         int   = 100,
) -> list[dict]:
    """
    Return all UNMITIGATED Order Blocks found in the last `lookback` candles.

    Displacement = `displacement_len` consecutive candles in the same direction,
                   each with body/range ≥ min_body_pct  (no doji / spinning tops).

    Bullish OB  — last bearish candle BEFORE a bullish displacement → support zone.
    Bearish OB  — last bullish candle BEFORE a bearish displacement → resistance zone.

    OB zone = the body (open–close) of the OB candle.

    Mitigation:
      Bullish OB mitigated when a later candle's low  ≤ OB body top.
      Bearish OB mitigated when a later candle's high ≥ OB body bottom.
    """
    if len(candles) < displacement_len + 2:
        return []

    scan = candles[-min(lookback, len(candles)):]
    obs: list[dict] = []
    seen: set       = set()

    def _body_pct(c) -> float:
        rng = c[2] - c[3]
        return abs(c[4] - c[1]) / rng if rng > 0 else 0.0

    def _last_opposite(disp_start: int, want_bearish: bool) -> Optional[tuple]:
        """Walk backwards from disp_start and return (candle, idx) of the last opposite candle."""
        for j in range(disp_start - 1, max(disp_start - displacement_len - 3, -1), -1):
            c = scan[j]
            is_bear = c[4] < c[1]
            is_bull = c[4] > c[1]
            if want_bearish and is_bear:
                return c, j
            if not want_bearish and is_bull:
                return c, j
        return None, None

    for i in range(displacement_len, len(scan)):
        win    = scan[i - displacement_len + 1 : i + 1]
        closes = [c[4] for c in win]
        opens  = [c[1] for c in win]

        all_bull = all(closes[k] > opens[k] for k in range(displacement_len))
        all_bear = all(closes[k] < opens[k] for k in range(displacement_len))
        solid    = all(_body_pct(c) >= min_body_pct for c in win)

        if not solid:
            continue

        disp_start = i - displacement_len + 1

        for is_bull_disp in ([True] if all_bull else []) + ([False] if all_bear else []):
            ob_c, _idx = _last_opposite(disp_start, want_bearish=is_bull_disp)
            if ob_c is None:
                continue

            ob_key = (round(ob_c[1], 0), round(ob_c[4], 0))
            if ob_key in seen:
                continue
            seen.add(ob_key)

            ob_top    = round(max(ob_c[1], ob_c[4]), 2)
            ob_bottom = round(min(ob_c[1], ob_c[4]), 2)
            ob_type   = "BULLISH_OB" if is_bull_disp else "BEARISH_OB"

            # Mitigation check: candles after the displacement window
            if is_bull_disp:
                mitigated = any(scan[k][3] <= ob_top    for k in range(i + 1, len(scan)))
            else:
                mitigated = any(scan[k][2] >= ob_bottom for k in range(i + 1, len(scan)))

            if not mitigated:
                obs.append(dict(
                    type=ob_type, top=ob_top, bottom=ob_bottom,
                    high=round(ob_c[2], 2), low=round(ob_c[3], 2),
                    ts=ob_c[0],
                ))

    return obs


# ------------------------------------------------------------------ #
# Zone helpers
# ------------------------------------------------------------------ #

def _nearest_below(spot: float, zones: list[dict]) -> Optional[dict]:
    """Closest zone whose top is below spot."""
    cands = [z for z in zones if z["top"] < spot]
    return max(cands, key=lambda z: z["top"]) if cands else None


def _nearest_above(spot: float, zones: list[dict]) -> Optional[dict]:
    """Closest zone whose bottom is above spot."""
    cands = [z for z in zones if z["bottom"] > spot]
    return min(cands, key=lambda z: z["bottom"]) if cands else None


def _containing(spot: float, zones: list[dict]) -> Optional[dict]:
    """Zone that currently contains spot (if any)."""
    for z in zones:
        if z["bottom"] <= spot <= z["top"]:
            return z
    return None


# ------------------------------------------------------------------ #
# Main entry point
# ------------------------------------------------------------------ #

def classify_smc(
    spot:        float,
    candles:     list,
    min_fvg_pts: float = 5.0,
    lookback:    int   = 100,
    proximity:   float = 15.0,
) -> dict:
    """
    Run full SMC analysis on the current candle series.

    Returns a dict with:
        fvgs_bull, fvgs_bear        — all unmitigated FVGs
        obs_bull, obs_bear          — all unmitigated OBs
        near_bull_fvg               — closest bullish FVG below spot
        near_bear_fvg               — closest bearish FVG above spot
        near_bull_ob                — closest bullish OB below spot
        near_bear_ob                — closest bearish OB above spot
        active_zone                 — zone currently containing spot (or None)
        signal                      — IN_BULL_ZONE | IN_BEAR_ZONE | NEAR_BULL | NEAR_BEAR | NEUTRAL
        signal_detail               — human-readable string
    """
    _empty = dict(
        fvgs_bull=[], fvgs_bear=[], obs_bull=[], obs_bear=[],
        near_bull_fvg=None, near_bear_fvg=None,
        near_bull_ob=None,  near_bear_ob=None,
        active_zone=None, signal="NEUTRAL", signal_detail="Insufficient data",
    )
    if len(candles) < 5:
        return _empty

    all_fvgs  = detect_fvgs(candles, min_fvg_pts, lookback)
    all_obs   = detect_order_blocks(candles, lookback=lookback)

    fvgs_bull = [f for f in all_fvgs if f["type"] == "BULLISH"]
    fvgs_bear = [f for f in all_fvgs if f["type"] == "BEARISH"]
    obs_bull  = [o for o in all_obs  if o["type"] == "BULLISH_OB"]
    obs_bear  = [o for o in all_obs  if o["type"] == "BEARISH_OB"]

    near_bull_fvg = _nearest_below(spot, fvgs_bull)
    near_bear_fvg = _nearest_above(spot, fvgs_bear)
    near_bull_ob  = _nearest_below(spot, obs_bull)
    near_bear_ob  = _nearest_above(spot, obs_bear)

    # Is spot inside any zone?
    active_zone = _containing(spot, fvgs_bull + obs_bull + fvgs_bear + obs_bear)

    if active_zone:
        is_bull = active_zone["type"] in ("BULLISH", "BULLISH_OB")
        lbl     = "FVG" if "FVG" not in active_zone["type"] and "OB" in active_zone["type"] else "FVG"
        lbl     = "OB"  if "OB" in active_zone["type"] else "FVG"
        if is_bull:
            signal = "IN_BULL_ZONE"
            detail = (
                f"Inside Bullish {lbl} "
                f"[{active_zone['bottom']:,.0f}–{active_zone['top']:,.0f}] "
                f"({active_zone['size'] if 'size' in active_zone else active_zone['top']-active_zone['bottom']:.0f} pts) "
                f"→ expect bounce"
            )
        else:
            signal = "IN_BEAR_ZONE"
            detail = (
                f"Inside Bearish {lbl} "
                f"[{active_zone['bottom']:,.0f}–{active_zone['top']:,.0f}] "
                f"({active_zone['size'] if 'size' in active_zone else active_zone['top']-active_zone['bottom']:.0f} pts) "
                f"→ expect rejection"
            )
    else:
        def _dist_below(z): return (spot - z["top"])  if z else float("inf")
        def _dist_above(z): return (z["bottom"] - spot) if z else float("inf")

        d_bull = min(_dist_below(near_bull_fvg), _dist_below(near_bull_ob))
        d_bear = min(_dist_above(near_bear_fvg), _dist_above(near_bear_ob))

        if d_bull <= proximity:
            signal = "NEAR_BULL"
            detail = f"Approaching bullish zone ({d_bull:.0f} pts below) → watch for bounce"
        elif d_bear <= proximity:
            signal = "NEAR_BEAR"
            detail = f"Approaching bearish zone ({d_bear:.0f} pts above) → watch for rejection"
        else:
            bs = f"{d_bull:.0f} pts" if d_bull != float("inf") else "none"
            br = f"{d_bear:.0f} pts" if d_bear != float("inf") else "none"
            signal = "NEUTRAL"
            detail = f"Bull zone {bs} below | Bear zone {br} above"

    return dict(
        fvgs_bull=fvgs_bull, fvgs_bear=fvgs_bear,
        obs_bull=obs_bull,   obs_bear=obs_bear,
        near_bull_fvg=near_bull_fvg, near_bear_fvg=near_bear_fvg,
        near_bull_ob=near_bull_ob,   near_bear_ob=near_bear_ob,
        active_zone=active_zone,
        signal=signal, signal_detail=detail,
    )
