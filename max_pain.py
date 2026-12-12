"""Max pain and PCR calculator from Upstox option chain data."""
from typing import Optional


def calculate_max_pain(chain: list) -> dict:
    """
    Accepts the raw list returned by UpstoxClient.get_option_chain().

    Returns:
        max_pain:     float | None  — strike with minimum total OI loss
        pcr:          float | None  — total PE OI / total CE OI
        total_ce_oi:  int
        total_pe_oi:  int
        strikes:      dict[float → {ce_oi, pe_oi, ce_ltp, pe_ltp}]
    """
    if not chain:
        return dict(max_pain=None, pcr=None, total_ce_oi=0, total_pe_oi=0, strikes={})

    strikes: dict[float, dict] = {}
    for item in chain:
        strike = item.get("strike_price")
        if strike is None:
            continue
        strike = float(strike)

        ce = item.get("call_options", {}).get("market_data", {}) or {}
        pe = item.get("put_options", {}).get("market_data", {}) or {}

        strikes[strike] = dict(
            ce_oi=int(ce.get("oi", 0) or 0),
            pe_oi=int(pe.get("oi", 0) or 0),
            ce_ltp=float(ce.get("ltp", 0) or 0),
            pe_ltp=float(pe.get("ltp", 0) or 0),
        )

    if not strikes:
        return dict(max_pain=None, pcr=None, total_ce_oi=0, total_pe_oi=0, strikes={})

    all_strikes = sorted(strikes)

    # For each potential expiry price, sum ITM option intrinsic value × OI
    pain: dict[float, float] = {}
    for exp in all_strikes:
        total = 0.0
        for s, d in strikes.items():
            if exp > s:  # calls that are ITM
                total += (exp - s) * d["ce_oi"]
            elif exp < s:  # puts that are ITM
                total += (s - exp) * d["pe_oi"]
        pain[exp] = total

    max_pain_strike = min(pain, key=pain.__getitem__)

    total_ce_oi = sum(d["ce_oi"] for d in strikes.values())
    total_pe_oi = sum(d["pe_oi"] for d in strikes.values())
    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else None

    return dict(
        max_pain=max_pain_strike,
        pcr=pcr,
        total_ce_oi=total_ce_oi,
        total_pe_oi=total_pe_oi,
        strikes=strikes,
    )


def oi_walls(strikes: dict, top_n: int = 3) -> dict:
    """
    Identify where option WRITERS have concentrated the most open interest.

    CE writers cluster at the strike they expect will NOT be breached above
    → highest CE OI strike = resistance ceiling.

    PE writers cluster at the strike they expect will NOT be breached below
    → highest PE OI strike = support floor.

    These two walls define the expected day range.

    Returns:
        ce_wall:   strike with highest CE OI  (resistance)
        pe_wall:   strike with highest PE OI  (support)
        top_ce:    list of (strike, oi) top N CE strikes, sorted by OI desc
        top_pe:    list of (strike, oi) top N PE strikes, sorted by OI desc
        range_pts: ce_wall - pe_wall  (expected day range in index points)
    """
    if not strikes:
        return dict(ce_wall=None, pe_wall=None, top_ce=[], top_pe=[], range_pts=None)

    ce_ranked = sorted(
        ((s, d["ce_oi"]) for s, d in strikes.items() if d["ce_oi"] > 0),
        key=lambda x: x[1], reverse=True,
    )
    pe_ranked = sorted(
        ((s, d["pe_oi"]) for s, d in strikes.items() if d["pe_oi"] > 0),
        key=lambda x: x[1], reverse=True,
    )

    top_ce   = ce_ranked[:top_n]
    top_pe   = pe_ranked[:top_n]
    ce_wall  = top_ce[0][0] if top_ce else None
    pe_wall  = top_pe[0][0] if top_pe else None
    range_pts = round(ce_wall - pe_wall) if (ce_wall and pe_wall) else None

    return dict(
        ce_wall=ce_wall,
        pe_wall=pe_wall,
        top_ce=top_ce,
        top_pe=top_pe,
        range_pts=range_pts,
    )


def option_buy_signal(
    spot:       float,
    ce_wall:    Optional[float],
    pe_wall:    Optional[float],
    ema_pos:    str,
    vwap_pos:   str,
    strike_gap: int = 50,
    target_pts: int = 50,
) -> dict:
    """
    Determine whether to buy CE or PE based on proximity to OI walls.

    Strategy:
      Near PE wall (support) + upward bias  → Buy ATM CE, target +50 pts
      Near CE wall (resistance) + downward  → Buy ATM PE, target -50 pts
      Breakout above CE wall                → Buy ATM CE, target +50 pts
      Breakdown below PE wall               → Buy ATM PE, target -50 pts
      Middle of range                       → MIDRANGE (wait)

    Returns:
        signal:     'CE_BUY' | 'PE_BUY' | 'BREAKOUT_CE' | 'BREAKDOWN_PE'
                    | 'MIDRANGE' | 'HOLD'
        opt_strike: float | None   (ATM strike to buy)
        target:     float | None   (target spot price)
        sl:         float | None   (stop-loss spot price)
        reason:     str
    """
    atm = round(spot / strike_gap) * strike_gap

    no_signal = dict(signal="HOLD", opt_strike=None, target=None, sl=None, reason="No walls")
    if ce_wall is None or pe_wall is None:
        return no_signal

    proximity = strike_gap  # how close (in index points) to trigger

    near_pe = abs(spot - pe_wall) <= proximity
    near_ce = abs(spot - ce_wall) <= proximity
    above_ce = spot > ce_wall + proximity    # breakout above resistance
    below_pe = spot < pe_wall - proximity    # breakdown below support

    # --- Breakout / breakdown (overrides wall proximity) ---
    if above_ce:
        return dict(
            signal="BREAKOUT_CE",
            opt_strike=atm,
            target=round(spot + target_pts),
            sl=round(ce_wall - strike_gap),
            reason=f"Price broke above CE wall {ce_wall:,.0f}",
        )
    if below_pe:
        return dict(
            signal="BREAKDOWN_PE",
            opt_strike=atm,
            target=round(spot - target_pts),
            sl=round(pe_wall + strike_gap),
            reason=f"Price broke below PE wall {pe_wall:,.0f}",
        )

    # --- At the walls ---
    upward_bias   = ema_pos == "ABOVE" or vwap_pos == "ABOVE"
    downward_bias = ema_pos == "BELOW" or vwap_pos == "BELOW"

    if near_pe and upward_bias:
        return dict(
            signal="CE_BUY",
            opt_strike=atm,
            target=round(spot + target_pts),
            sl=round(pe_wall - strike_gap),
            reason=f"Near PE wall {pe_wall:,.0f} → bounce expected",
        )
    if near_ce and downward_bias:
        return dict(
            signal="PE_BUY",
            opt_strike=atm,
            target=round(spot - target_pts),
            sl=round(ce_wall + strike_gap),
            reason=f"Near CE wall {ce_wall:,.0f} → rejection expected",
        )
    if near_pe:
        return dict(
            signal="WATCH_CE",
            opt_strike=atm,
            target=round(spot + target_pts),
            sl=round(pe_wall - strike_gap),
            reason=f"Near PE wall — wait for EMA/VWAP confirmation",
        )
    if near_ce:
        return dict(
            signal="WATCH_PE",
            opt_strike=atm,
            target=round(spot - target_pts),
            sl=round(ce_wall + strike_gap),
            reason=f"Near CE wall — wait for EMA/VWAP confirmation",
        )

    # Range position %
    if ce_wall > pe_wall:
        pct = (spot - pe_wall) / (ce_wall - pe_wall) * 100
        zone = "lower half" if pct < 50 else "upper half"
        return dict(
            signal="MIDRANGE",
            opt_strike=None,
            target=None,
            sl=None,
            reason=f"Mid-range {pct:.0f}% ({zone}) — wait for wall approach",
        )

    return no_signal


def max_pain_bias(spot: float, max_pain: Optional[float], threshold_pct: float = 0.3) -> str:
    """
    'BULLISH'  — spot is below max pain (gravity should push price up)
    'BEARISH'  — spot is above max pain (gravity should push price down)
    'AT_PAIN'  — within threshold_pct% of max pain
    'NEUTRAL'  — max pain unknown
    """
    if max_pain is None or max_pain == 0:
        return "NEUTRAL"
    diff_pct = (spot - max_pain) / max_pain * 100
    if diff_pct > threshold_pct:
        return "BEARISH"
    if diff_pct < -threshold_pct:
        return "BULLISH"
    return "AT_PAIN"
