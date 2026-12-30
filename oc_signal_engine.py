"""
OI-change-based intraday signal engine for Nifty option chain.

Four-quadrant OI + Volume framework:
  OI hike + Volume hike  → fresh position building (strong directional) ✓ scored
  OI hike + Volume low   → quiet accumulation / noise — IGNORED (score 0)
  OI drop + Volume hike  → aggressive covering (strong reversal) ✓ scored
  OI drop + Volume low   → normal decay / expiry — IGNORED (score 0)

Additional market-wide indicators:
  Volume PCR  — put vol / call vol (ATM ±200); best intraday + expiry signal
  OI PCR      — put OI / call OI (ATM ±300); overall market bias
  IV Skew     — ATM PE IV - CE IV; fear premium direction

Expiry day mode (auto-detected via expiry_day flag in reading):
  Synth premium at half weight (time decay unreliable, direction still valid)
  Vol PCR direction-context aware: surge while falling = panic put BUYING (bearish)
  Only AGGRESSIVE OI+Volume strikes count
"""
from typing import Optional


# ---- OI thresholds ----
SYNTH_EXPAND_THRESH   =  3.0   # lowered from 5.0 — catches synth moves during 50-pt spot runs
SYNTH_CONTRACT_THRESH = -3.0
OI_CHANGE_THRESH      =  1.0   # lowered from 2.0 — catches smaller Dhan batch refreshes

# ---- Volume/OI thresholds ----
VOL_OI_AGGRESSIVE = 0.30   # >30% of OI traded → aggressive (OI+Vol confirmed)
VOL_OI_MODERATE   = 0.10   # 10-30% → moderate confirmation
# <10% → SLOW: OI alone without volume = noise, score 0

# ---- PCR thresholds (calibrated for Indian market — put OI is structurally dominant) ----
VOL_PCR_STRONG_BULL = 1.5   # put vol >> call vol → strong bullish
VOL_PCR_MILD_BULL   = 1.35  # raised from 1.2 — avoids firing on routine put writer activity
VOL_PCR_MILD_BEAR   = 0.80  # lowered from 0.9 — requires real call vol dominance
VOL_PCR_STRONG_BEAR = 0.65  # lowered from 0.7 — sellers building ceiling

OI_PCR_BULL = 1.8   # raised from 1.4 — Indian market baseline is 1.4-1.7, only score extremes
OI_PCR_BEAR = 0.55  # lowered from 0.7 — only score when call OI very dominant
IV_SKEW_THRESH = 3.0  # ATM PE IV - CE IV > 3 = put fear; < -3 = call fear

# Signal score weights
_SCORE = {
    "synth_expand":   2,
    "synth_contract": 2,
    "iv_falling":     1,
    "iv_rising":      1,
    "vol_pcr_strong": 2,
    "vol_pcr_mild":   1,
    "oi_pcr":         1,
    "iv_skew":        1,
}


def _vol_grade(vol: int, oi_L: float) -> str:
    """Grade writing activity: vol = contracts THIS interval, oi_L = OI change THIS interval (Lakhs)."""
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


def _quadrant_score(vol_grade: str) -> int:
    """Four-quadrant OI+Volume score. Volume boosts the base; SLOW still scores."""
    if vol_grade == "AGGRESSIVE": return 3   # OI hike + vol hike = strongest
    if vol_grade == "MODERATE":   return 2   # moderate volume confirmation
    return 1                                  # SLOW: OI alone = weak but valid


def _compute_vol_pcr(strikes: dict, spot: float, radius: int = 200) -> Optional[float]:
    """Put-Call Volume Ratio in ATM ± radius zone. Best intraday + expiry signal."""
    ce_vol = pe_vol = 0
    for s, d in strikes.items():
        if abs(s - spot) <= radius:
            ce_vol += d.get("call_vol", 0)
            pe_vol += d.get("put_vol", 0)
    return round(pe_vol / ce_vol, 2) if ce_vol else None


def _compute_oi_pcr(strikes: dict, spot: float, radius: int = 300) -> Optional[float]:
    """Put-Call OI Ratio in ATM ± radius zone."""
    ce_oi = pe_oi = 0.0
    for s, d in strikes.items():
        if abs(s - spot) <= radius:
            ce_oi += d.get("call_oi", 0)
            pe_oi += d.get("put_oi", 0)
    return round(pe_oi / ce_oi, 2) if ce_oi else None


def _get_atm_iv(strikes: dict, spot: float):
    """CE and PE IV at the nearest ATM strike."""
    if not strikes:
        return 0.0, 0.0
    atm = min(strikes.keys(), key=lambda s: abs(s - spot))
    d = strikes[atm]
    return d.get("call_iv", 0.0), d.get("put_iv", 0.0)


def compute_signals(current: dict, previous: Optional[dict], anchor: Optional[dict] = None) -> dict:
    """
    current/previous shape (from web_server._make_reading()):
        spot, synth_fut, synth_premium,
        strikes: {int_strike: {call_oi, put_oi, call_ltp, put_ltp,
                               call_vol, put_vol, call_iv, put_iv}}
        ivp_proxy: float
        expiry_day: bool  (True when today == weekly expiry Tuesday)

    Returns:
        overall:    'BUY' | 'SELL' | 'NEUTRAL'
        confidence: 'VERY HIGH' | 'HIGH' | 'MEDIUM' | 'LOW'
        bullets:    [{type, text, vol_grade}]
        levels:     {resistance, support, range_lo, range_hi,
                     synth_premium, premium_change,
                     vol_pcr, oi_pcr, iv_skew}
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

    is_expiry = current.get("expiry_day", False)
    if is_expiry:
        result["bullets"].append({"type": "INFO", "vol_grade": "",
            "text": "⚠ Expiry day — OI signals reduced, Vol PCR primary"})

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

    prev_spot    = previous.get("spot", spot)
    prev_strikes = previous.get("strikes", {})
    spot_falling = spot < prev_spot - 2   # 2+ pts down = selling pressure this interval
    spot_rising  = spot > prev_spot + 2   # 2+ pts up  = buying pressure this interval

    # --- Spot momentum (multi-interval window via anchor ~2 min ago) ---
    # Also derive macro trend context used later in Vol PCR scoring
    falling_macro = False
    rising_macro  = False
    if anchor is not None:
        anchor_spot   = anchor.get("spot", spot)
        spot_move     = round(spot - anchor_spot, 1)
        falling_macro = spot_move <= -12   # 12+ pts down over anchor window = clear downtrend
        rising_macro  = spot_move >= 12    # 12+ pts up  over anchor window = clear uptrend
        if spot_move >= 15:
            bull += 2
            result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                "text": f"Spot momentum +{spot_move:.0f} pts over ~2 min → strong uptrend"})
        elif spot_move >= 8:
            bull += 1
            result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                "text": f"Spot momentum +{spot_move:.0f} pts over ~2 min → uptrend"})
        elif spot_move <= -15:
            bear += 2
            result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                "text": f"Spot momentum {spot_move:.0f} pts over ~2 min → strong downtrend"})
        elif spot_move <= -8:
            bear += 1
            result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                "text": f"Spot momentum {spot_move:.0f} pts over ~2 min → downtrend"})


    # --- Synth fut premium (half weight on expiry — time decay unreliable but direction valid) ---
    prev_prem   = previous.get("synth_premium", synth_prem)
    prem_change = round(synth_prem - prev_prem, 2)
    result["levels"]["premium_change"] = prem_change

    prem_weight = 1 if is_expiry else _SCORE["synth_expand"]
    if prem_change > SYNTH_EXPAND_THRESH:
        result["bullets"].append({"type": "BULLISH", "vol_grade": "",
            "text": f"Synth premium expanding +{prem_change:.1f} pts ({prev_prem:.0f}→{synth_prem:.0f})"})
        bull += prem_weight
    elif prem_change < SYNTH_CONTRACT_THRESH:
        result["bullets"].append({"type": "BEARISH", "vol_grade": "",
            "text": f"Synth premium contracting {prem_change:.1f} pts ({prev_prem:.0f}→{synth_prem:.0f})"})
        bear += prem_weight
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

    # --- Volume PCR (put vol / call vol) — direction-context aware ---
    # High put volume in a FALLING market = panic PUT BUYING (bearish), not support writing.
    # High put volume in a STABLE/RISING market = PUT WRITING (bullish floor building).
    vol_pcr = _compute_vol_pcr(strikes, spot)
    if vol_pcr is not None:
        result["levels"]["vol_pcr"] = vol_pcr
        if vol_pcr > VOL_PCR_STRONG_BULL:
            # Use macro trend (anchor-based) if available, else per-interval check
            trend_down = falling_macro or spot_falling
            trend_up   = rising_macro  or spot_rising
            if trend_down:
                # Panic put buying during downtrend — scale bear with PCR magnitude
                pcr_bear = _SCORE["vol_pcr_strong"] if vol_pcr > 2.0 else _SCORE["vol_pcr_mild"]
                bear += pcr_bear
                result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                    "text": f"Vol PCR {vol_pcr:.2f} ⚠ panic put buying during downtrend → {'strongly ' if vol_pcr > 2.0 else ''}bearish"})
            else:
                bull += _SCORE["vol_pcr_strong"]
                result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                    "text": f"Vol PCR {vol_pcr:.2f} — put volume dominant → buyers protecting floor"})
        elif vol_pcr > VOL_PCR_MILD_BULL:
            bull += _SCORE["vol_pcr_mild"]
            result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                "text": f"Vol PCR {vol_pcr:.2f} — slight put volume dominance"})
        elif vol_pcr < VOL_PCR_STRONG_BEAR:
            if rising_macro or spot_rising:
                bull += _SCORE["vol_pcr_mild"]
                result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                    "text": f"Vol PCR {vol_pcr:.2f} ⚠ call surge while rising → momentum, not ceiling"})
            else:
                bear += _SCORE["vol_pcr_strong"]
                result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                    "text": f"Vol PCR {vol_pcr:.2f} — call volume dominant → sellers building ceiling"})
        elif vol_pcr < VOL_PCR_MILD_BEAR:
            bear += _SCORE["vol_pcr_mild"]
            result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                "text": f"Vol PCR {vol_pcr:.2f} — slight call volume dominance"})
        else:
            result["bullets"].append({"type": "NEUTRAL", "vol_grade": "",
                "text": f"Vol PCR {vol_pcr:.2f} — balanced"})

    # --- OI PCR (put OI / call OI) — score on CHANGE, not static level ---
    # Indian market is structurally put-OI-dominant (1.4-1.7 baseline), so absolute
    # level is not a useful signal. Score when OI PCR moves meaningfully.
    oi_pcr      = _compute_oi_pcr(strikes,      spot)
    prev_oi_pcr = _compute_oi_pcr(prev_strikes, prev_spot)
    if oi_pcr is not None:
        result["levels"]["oi_pcr"] = oi_pcr
        if prev_oi_pcr is not None:
            oi_pcr_delta = round(oi_pcr - prev_oi_pcr, 3)
            if oi_pcr_delta > 0.08:   # put OI building faster than call OI → support forming
                bull += _SCORE["oi_pcr"]
                result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                    "text": f"OI PCR rising {prev_oi_pcr:.2f}→{oi_pcr:.2f} — put OI accumulating"})
            elif oi_pcr_delta < -0.08:  # call OI building / put OI eroding → resistance forming
                bear += _SCORE["oi_pcr"]
                result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                    "text": f"OI PCR falling {prev_oi_pcr:.2f}→{oi_pcr:.2f} — put OI eroding"})
        else:
            # First reading — fall back to extreme absolute levels
            if oi_pcr > OI_PCR_BULL:
                bull += _SCORE["oi_pcr"]
                result["bullets"].append({"type": "BULLISH", "vol_grade": "",
                    "text": f"OI PCR {oi_pcr:.2f} — put OI strongly dominant → support"})
            elif oi_pcr < OI_PCR_BEAR:
                bear += _SCORE["oi_pcr"]
                result["bullets"].append({"type": "BEARISH", "vol_grade": "",
                    "text": f"OI PCR {oi_pcr:.2f} — call OI strongly dominant → resistance"})

    # --- IV Skew (ATM PE IV - CE IV) ---
    atm_ce_iv, atm_pe_iv = _get_atm_iv(strikes, spot)
    if atm_ce_iv and atm_pe_iv:
        iv_skew = round(atm_pe_iv - atm_ce_iv, 2)
        result["levels"]["iv_skew"] = iv_skew
        if iv_skew > IV_SKEW_THRESH:
            bear += _SCORE["iv_skew"]
            result["bullets"].append({"type": "CAUTION", "vol_grade": "",
                "text": f"IV Skew +{iv_skew:.1f} — put fear premium → downside risk elevated"})
        elif iv_skew < -IV_SKEW_THRESH:
            bull += _SCORE["iv_skew"]
            result["bullets"].append({"type": "POSITIVE", "vol_grade": "",
                "text": f"IV Skew {iv_skew:.1f} — call fear premium → upside breakout risk"})

    # --- OI + Volume changes at key strikes (four-quadrant) ---
    focus_range  = 500

    for strike in sorted(strikes.keys()):
        if abs(strike - spot) > focus_range:
            continue
        curr_d = strikes[strike]
        prev_d = prev_strikes.get(strike, {})

        # ---- Call OI ----
        c_curr      = curr_d.get("call_oi", 0)
        c_prev      = prev_d.get("call_oi", 0)
        c_chg       = round(c_curr - c_prev, 1)
        c_vol_cum   = curr_d.get("call_vol", 0)
        c_vol_delta = max(c_vol_cum - prev_d.get("call_vol", 0), 0)  # contracts THIS interval
        c_vg        = _vol_grade(c_vol_delta, abs(c_chg))             # interval vol vs OI spike

        if abs(c_chg) >= OI_CHANGE_THRESH:
            score = _quadrant_score(c_vg)
            if is_expiry and c_vg == "SLOW":
                score = 0   # on expiry: SLOW OI ignored, need at least MODERATE
            sig = ""
            if score > 0:
                if strike >= spot and c_chg < 0:
                    sig = "BULLISH"
                    label = _covering_label("CE", strike, c_chg, c_vg, c_vol_delta)
                    result["bullets"].append({"type": "BULLISH", "vol_grade": c_vg, "text": label})
                    bull += score
                elif strike >= spot and c_chg > 0:
                    sig = "BEARISH"
                    label = _building_label("CE", strike, c_chg, c_vg)
                    result["bullets"].append({"type": "BEARISH", "vol_grade": c_vg, "text": label})
                    bear += score
            result["oi_changes"].append({
                "strike": strike, "side": "CE",
                "prev": c_prev, "curr": c_curr, "change": c_chg,
                "vol": c_vol_delta, "vol_grade": c_vg, "signal": sig,
            })

        # ---- Put OI ----
        p_curr      = curr_d.get("put_oi", 0)
        p_prev      = prev_d.get("put_oi", 0)
        p_chg       = round(p_curr - p_prev, 1)
        p_vol_cum   = curr_d.get("put_vol", 0)
        p_vol_delta = max(p_vol_cum - prev_d.get("put_vol", 0), 0)  # contracts THIS interval
        p_vg        = _vol_grade(p_vol_delta, abs(p_chg))             # interval vol vs OI spike

        if abs(p_chg) >= OI_CHANGE_THRESH:
            score = _quadrant_score(p_vg)
            if is_expiry and p_vg == "SLOW":
                score = 0   # on expiry: SLOW OI ignored, need at least MODERATE
            sig = ""
            if score > 0:
                if strike <= spot and p_chg < 0:
                    sig = "BEARISH"
                    label = _covering_label("PE", strike, p_chg, p_vg, p_vol_delta)
                    result["bullets"].append({"type": "BEARISH", "vol_grade": p_vg, "text": label})
                    bear += score
                elif strike <= spot and p_chg > 0:
                    sig = "BULLISH"
                    label = _building_label("PE", strike, p_chg, p_vg)
                    result["bullets"].append({"type": "BULLISH", "vol_grade": p_vg, "text": label})
                    bull += score
                elif strike > spot and p_chg < 0:
                    sig = "POSITIVE"
                    label = f"{strike} PE (ITM) covering {p_chg:+.1f}L [{p_vg}] — put writers exiting"
                    result["bullets"].append({"type": "POSITIVE", "vol_grade": p_vg, "text": label})
                    bull += score
            result["oi_changes"].append({
                "strike": strike, "side": "PE",
                "prev": p_prev, "curr": p_curr, "change": p_chg,
                "vol": p_vol_delta, "vol_grade": p_vg, "signal": sig,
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
