"""
OI-change-based intraday signal engine for Nifty option chain.

Volume-confirmed signals:
  OI drop + HIGH volume  → writers aggressively booking profits (strong signal)
  OI drop + LOW  volume  → slow decay / expiry, less significant
  OI rise + HIGH volume  → fresh writing entering (strong wall/floor forming)
  OI rise + LOW  volume  → quiet accumulation

Volume grading uses vol/OI ratio at the strike:
  vol_oi_ratio > 0.30 → AGGRESSIVE (strong)
  vol_oi_ratio 0.10-0.30 → MODERATE
  vol_oi_ratio < 0.10 → SLOW (weak)
"""
from typing import Optional


# ---- OI thresholds ----
SYNTH_EXPAND_THRESH   =  5.0   # premium change > +5 pts = bullish
SYNTH_CONTRACT_THRESH = -5.0
OI_CHANGE_THRESH      =  2.0   # OI change > 2L = significant

# ---- Volume/OI thresholds ----
VOL_OI_AGGRESSIVE = 0.30   # >30% of OI traded → writers aggressively covering
VOL_OI_MODERATE   = 0.10   # 10-30% → moderate activity
# <10% → slow/noise, don't boost confidence

# Signal score weights
_SCORE = {
    "synth_expand":   2,
    "synth_contract": 2,
    "ce_covering":    1,    # base; boosted by volume grade
    "ce_building":    1,
    "pe_weakening":   1,
    "pe_growing":     1,
    "pe_itm_cover":   1,
    "iv_falling":     1,
    "iv_rising":      1,
}


def _vol_grade(vol: int, oi_L: float) -> str:
    """Grade writing activity at a strike based on volume vs OI ratio."""
    if oi_L <= 0 or vol <= 0:
        return "SLOW"
    # oi is in Lakhs; vol is in contracts — convert oi to contracts for ratio
    oi_contracts = oi_L * 100_000
    ratio = vol / oi_contracts if oi_contracts else 0
    if ratio >= VOL_OI_AGGRESSIVE:
        return "AGGRESSIVE"
    if ratio >= VOL_OI_MODERATE:
        return "MODERATE"
    return "SLOW"


def _vol_boost(grade: str) -> int:
    """Extra score points based on volume confirmation."""
    return {"AGGRESSIVE": 2, "MODERATE": 1, "SLOW": 0}[grade]


def compute_signals(current: dict, previous: Optional[dict]) -> dict:
    """
    current/previous shape (from web_server._make_reading()):
        spot, synth_fut, synth_premium,
        strikes: {int_strike: {call_oi, put_oi, call_ltp, put_ltp,
                               call_vol, put_vol, call_iv, put_iv}}
        ivp_proxy: float

    Returns:
        overall:    'BUY' | 'SELL' | 'NEUTRAL'
        confidence: 'HIGH' | 'MEDIUM' | 'LOW'
        bullets:    [{type, text, vol_grade}]
        levels:     {resistance, support, range_lo, range_hi,
                     synth_premium, premium_change}
        oi_changes: [{strike, side, prev, curr, change, vol, vol_grade, signal}]
    """
    result = {
        "overall":    "NEUTRAL",
        "confidence": "LOW",
        "bullets":    [],
        "levels":     {},
        "oi_changes": [],
    }

    spot       = current.get("spot", 0)
    synth_prem = current.get("synth_premium", 0)
    strikes    = current.get("strikes", {})

    result["levels"]["synth_premium"] = round(synth_prem, 2)
    result["levels"]["spot"]          = spot

    # --- Key walls ---
    above = {s: d for s, d in strikes.items() if s >= spot}
    below = {s: d for s, d in strikes.items() if s <= spot}

    if above:
        res = max(above, key=lambda s: above[s].get("call_oi", 0))
        result["levels"]["resistance"] = {"strike": res, "oi": above[res].get("call_oi", 0)}
    if below:
        sup = max(below, key=lambda s: below[s].get("put_oi", 0))
        result["levels"]["support"]    = {"strike": sup, "oi": below[sup].get("put_oi", 0)}
    if above and below:
        result["levels"]["range_hi"] = res
        result["levels"]["range_lo"] = sup

    bull = bear = 0

    if previous is None:
        result["bullets"].append({"type": "INFO", "vol_grade": "",
            "text": "Waiting for second reading to compare OI changes…"})
        return result

    # --- Synth fut premium ---
    prev_prem   = previous.get("synth_premium", synth_prem)
    prem_change = round(synth_prem - prev_prem, 2)
    result["levels"]["premium_change"] = prem_change

    if prem_change > SYNTH_EXPAND_THRESH:
        result["bullets"].append({"type": "BULLISH", "vol_grade": "",
            "text": f"Synth premium expanding +{prem_change:.1f} pts ({prev_prem:.0f}→{synth_prem:.0f})"})
        bull += _SCORE["synth_expand"]
    elif prem_change < SYNTH_CONTRACT_THRESH:
        result["bullets"].append({"type": "BEARISH", "vol_grade": "",
            "text": f"Synth premium contracting {prem_change:.1f} pts ({prev_prem:.0f}→{synth_prem:.0f})"})
        bear += _SCORE["synth_contract"]
    else:
        result["bullets"].append({"type": "NEUTRAL", "vol_grade": "",
            "text": f"Synth premium flat {prem_change:+.1f} pts ({synth_prem:.0f})"})

    # --- IVP ---
    curr_ivp = current.get("ivp_proxy", 0)
    prev_ivp = previous.get("ivp_proxy", curr_ivp)
    ivp_chg  = curr_ivp - prev_ivp
    if ivp_chg < -3:
        result["bullets"].append({"type": "POSITIVE", "vol_grade": "",
            "text": f"IV falling ({prev_ivp:.1f}→{curr_ivp:.1f}) — premium sellers winning"})
        bull += _SCORE["iv_falling"]
    elif ivp_chg > 3:
        result["bullets"].append({"type": "CAUTION", "vol_grade": "",
            "text": f"IV rising ({prev_ivp:.1f}→{curr_ivp:.1f}) — fear increasing"})
        bear += _SCORE["iv_rising"]

    # --- OI + Volume changes at key strikes ---
    prev_strikes = previous.get("strikes", {})
    focus_range  = 500

    for strike in sorted(strikes.keys()):
        if abs(strike - spot) > focus_range:
            continue
        curr_d = strikes[strike]
        prev_d = prev_strikes.get(strike, {})

        # ---- Call OI ----
        c_curr = curr_d.get("call_oi", 0)
        c_prev = prev_d.get("call_oi", 0)
        c_chg  = round(c_curr - c_prev, 1)
        c_vol  = curr_d.get("call_vol", 0)
        c_vg   = _vol_grade(c_vol, c_curr)

        if abs(c_chg) >= OI_CHANGE_THRESH:
            sig = ""
            if strike >= spot and c_chg < 0:
                sig = "BULLISH"
                boost = _vol_boost(c_vg)
                label = _covering_label("CE", strike, c_chg, c_vg, c_vol)
                result["bullets"].append({"type": "BULLISH", "vol_grade": c_vg, "text": label})
                bull += _SCORE["ce_covering"] + boost
            elif strike >= spot and c_chg > 0:
                sig = "BEARISH"
                boost = _vol_boost(c_vg)
                label = _building_label("CE", strike, c_chg, c_vg)
                result["bullets"].append({"type": "BEARISH", "vol_grade": c_vg, "text": label})
                bear += _SCORE["ce_building"] + boost
            result["oi_changes"].append({
                "strike": strike, "side": "CE",
                "prev": c_prev, "curr": c_curr, "change": c_chg,
                "vol": c_vol, "vol_grade": c_vg, "signal": sig,
            })

        # ---- Put OI ----
        p_curr = curr_d.get("put_oi", 0)
        p_prev = prev_d.get("put_oi", 0)
        p_chg  = round(p_curr - p_prev, 1)
        p_vol  = curr_d.get("put_vol", 0)
        p_vg   = _vol_grade(p_vol, p_curr)

        if abs(p_chg) >= OI_CHANGE_THRESH:
            sig = ""
            if strike <= spot and p_chg < 0:
                sig = "BEARISH"
                boost = _vol_boost(p_vg)
                label = _covering_label("PE", strike, p_chg, p_vg, p_vol)
                result["bullets"].append({"type": "BEARISH", "vol_grade": p_vg, "text": label})
                bear += _SCORE["pe_weakening"] + boost
            elif strike <= spot and p_chg > 0:
                sig = "BULLISH"
                boost = _vol_boost(p_vg)
                label = _building_label("PE", strike, p_chg, p_vg)
                result["bullets"].append({"type": "BULLISH", "vol_grade": p_vg, "text": label})
                bull += _SCORE["pe_growing"] + boost
            elif strike > spot and p_chg < 0:
                sig = "POSITIVE"
                boost = _vol_boost(p_vg)
                label = f"{strike} PE (ITM) covering {p_chg:+.1f}L [{c_vg}] — put writers exiting"
                result["bullets"].append({"type": "POSITIVE", "vol_grade": p_vg, "text": label})
                bull += _SCORE["pe_itm_cover"] + boost
            result["oi_changes"].append({
                "strike": strike, "side": "PE",
                "prev": p_prev, "curr": p_curr, "change": p_chg,
                "vol": p_vol, "vol_grade": p_vg, "signal": sig,
            })

    # --- Overall ---
    if bull >= bear + 2:
        result["overall"]    = "BUY"
        if bull >= bear + 7:
            result["confidence"] = "VERY HIGH"
        elif bull >= bear + 4:
            result["confidence"] = "HIGH"
        else:
            result["confidence"] = "MEDIUM"
    elif bear >= bull + 2:
        result["overall"]    = "SELL"
        if bear >= bull + 7:
            result["confidence"] = "VERY HIGH"
        elif bear >= bull + 4:
            result["confidence"] = "HIGH"
        else:
            result["confidence"] = "MEDIUM"
    else:
        result["overall"]    = "NEUTRAL"
        result["confidence"] = "LOW"

    return result


# ---- Label helpers ----

def _covering_label(side: str, strike: int, chg: float, vg: str, vol: int) -> str:
    vol_str = f"{vol:,}" if vol else "—"
    if vg == "AGGRESSIVE":
        return (f"⚡ {strike} {side} writers AGGRESSIVELY BOOKING PROFITS "
                f"{chg:+.1f}L | vol {vol_str} [{vg}]")
    if vg == "MODERATE":
        return (f"↑ {strike} {side} writers booking profits "
                f"{chg:+.1f}L | vol {vol_str} [{vg}]")
    return f"{strike} {side} covering {chg:+.1f}L | vol {vol_str} [SLOW]"


def _building_label(side: str, strike: int, chg: float, vg: str) -> str:
    if vg == "AGGRESSIVE":
        return f"⚡ {strike} {side} FRESH WRITING +{chg:.1f}L [{vg}] — strong wall forming"
    if vg == "MODERATE":
        return f"↑ {strike} {side} fresh writing +{chg:.1f}L [{vg}]"
    return f"{strike} {side} building +{chg:.1f}L [SLOW]"


def top_oi_strikes(strikes: dict, spot: float, n: int = 5) -> dict:
    above = [(s, d.get("call_oi", 0), d.get("call_vol", 0))
             for s, d in strikes.items() if s >= spot and d.get("call_oi", 0) > 0]
    below = [(s, d.get("put_oi",  0), d.get("put_vol",  0))
             for s, d in strikes.items() if s <= spot and d.get("put_oi",  0) > 0]

    top_ce = sorted(above, key=lambda x: x[1], reverse=True)[:n]
    top_pe = sorted(below, key=lambda x: x[1], reverse=True)[:n]

    return {"top_ce": top_ce, "top_pe": top_pe}
