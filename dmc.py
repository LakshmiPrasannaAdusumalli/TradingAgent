"""
Dumb Money Concepts (DMC) — Higher Time Frame key level analysis.

Strategy:
  1. Mark daily/weekly candle BODIES as key levels.
  2. Untested levels (never touched after formation) = primary trade zones.
  3. Tested levels (price already reacted once) = likely to pass through.
  4. SL behind the NEXT level behind the trade level (not directly behind entry).
  5. Target = next untested level in direction of trade.
  6. R:R minimum: 1.0R.
"""


def _body(candle: list) -> tuple[float, float]:
    """Return (body_bottom, body_top) for a candle [ts, open, high, low, close, vol, oi]."""
    o, c = float(candle[1]), float(candle[4])
    return min(o, c), max(o, c)


def _tested(level_top: float, level_bot: float, subsequent: list) -> bool:
    """True if any subsequent candle's high-low range overlaps the level body zone."""
    for c in subsequent:
        h, l = float(c[2]), float(c[3])
        if l <= level_top and h >= level_bot:
            return True
    return False


def extract_htf_levels(
    candles:      list,
    timeframe:    str,
    spot:         float,
    min_body_pts: float = 30.0,
) -> list[dict]:
    """
    Extract key HTF levels from daily or weekly candles.

    Each level corresponds to one candle body zone.
    Returns list of level dicts sorted by distance to spot (nearest first).
    Excludes the final candle (may still be forming).

    Level dict keys:
        tf, top, bottom, size, ts, status (UNTESTED|TESTED|ACTIVE), side (SUPPORT|RESISTANCE|INSIDE), dist
    """
    if len(candles) < 2:
        return []

    # Ensure chronological order (oldest first) so "subsequent" candles are correct
    candles_sorted = sorted(candles, key=lambda x: x[0])

    levels = []
    for i, c in enumerate(candles_sorted[:-1]):   # exclude last (current/forming)
        bot, top = _body(c)
        size = top - bot
        if size < min_body_pts:
            continue

        subsequent = candles_sorted[i + 1:]
        tested     = _tested(top, bot, subsequent)

        if top < spot:
            side   = "SUPPORT"
            dist   = round(spot - top, 2)
            status = "TESTED" if tested else "UNTESTED"
        elif bot > spot:
            side   = "RESISTANCE"
            dist   = round(bot - spot, 2)
            status = "TESTED" if tested else "UNTESTED"
        else:
            side   = "INSIDE"
            dist   = 0.0
            status = "ACTIVE"

        levels.append(dict(
            tf=timeframe,
            top=round(top, 2),
            bottom=round(bot, 2),
            size=round(size, 2),
            ts=c[0],
            status=status,
            side=side,
            dist=dist,
        ))

    levels.sort(key=lambda x: x["dist"])
    return levels


def analyze_dmc(
    spot:            float,
    daily_candles:   list,
    weekly_candles:  list,
    proximity_pts:   float = 25.0,
    approach_pts:    float = 75.0,
    min_rr:          float = 1.0,
    min_body_daily:  float = 30.0,
    min_body_weekly: float = 80.0,
) -> dict:
    """
    Full DMC analysis combining daily and weekly levels.

    Returns dict with keys:
        signal         BLIND_BUY | BLIND_SELL | NEAR_BUY | NEAR_SELL |
                       WATCH_BUY | WATCH_SELL | MIDRANGE | POOR_RR
        htf_trend      BULLISH | BEARISH | RANGING
        entry_top      top of DCA entry zone
        entry_bot      bottom of DCA entry zone
        dca_1          first entry price
        dca_2          second (averaging) entry price
        target         next HTF level as take-profit
        sl             stop loss (behind next level behind)
        rr             risk:reward ratio
        near_supp      nearest support level dict (or None)
        near_res       nearest resistance level dict (or None)
        active_level   level price is currently inside (or None)
        detail         human-readable description
    """
    _empty = dict(
        signal="MIDRANGE", htf_trend="RANGING",
        entry_top=None, entry_bot=None,
        dca_1=None, dca_2=None,
        target=None, sl=None, rr=None,
        near_supp=None, near_res=None, active_level=None,
        detail="No HTF data",
    )

    if not daily_candles:
        return _empty

    daily_levels  = extract_htf_levels(daily_candles,  "D", spot, min_body_daily)
    weekly_levels = extract_htf_levels(weekly_candles, "W", spot, min_body_weekly) if weekly_candles else []

    all_levels = daily_levels + weekly_levels
    all_levels.sort(key=lambda x: x["dist"])

    if not all_levels:
        return {**_empty, "detail": "No significant HTF levels found"}

    support_levels    = [l for l in all_levels if l["side"] == "SUPPORT"]
    resistance_levels = [l for l in all_levels if l["side"] == "RESISTANCE"]
    active_levels     = [l for l in all_levels if l["side"] == "INSIDE"]

    near_supp    = support_levels[0]    if support_levels    else None
    near_res     = resistance_levels[0] if resistance_levels else None
    active_level = active_levels[0]     if active_levels     else None

    # HTF trend: toward nearest untested level
    untested_supp = [l for l in support_levels    if l["status"] == "UNTESTED"]
    untested_res  = [l for l in resistance_levels if l["status"] == "UNTESTED"]

    nearest_u_supp = untested_supp[0] if untested_supp else None
    nearest_u_res  = untested_res[0]  if untested_res  else None

    if nearest_u_res and nearest_u_supp:
        htf_trend = "BULLISH" if nearest_u_res["dist"] < nearest_u_supp["dist"] else "BEARISH"
    elif nearest_u_res:
        htf_trend = "BULLISH"
    elif nearest_u_supp:
        htf_trend = "BEARISH"
    else:
        htf_trend = "RANGING"

    # --- Classify proximity ---
    at_supp       = bool(near_supp and near_supp["dist"] <= proximity_pts)
    at_res        = bool(near_res  and near_res["dist"]  <= proximity_pts)
    near_supp_app = bool(near_supp and near_supp["dist"] <= approach_pts)
    near_res_app  = bool(near_res  and near_res["dist"]  <= approach_pts)

    signal     = "MIDRANGE"
    entry_top  = None
    entry_bot  = None
    dca_1      = None
    dca_2      = None
    target     = None
    sl         = None
    rr         = None
    detail     = ""

    # ---- Long setup ----
    if active_level or at_supp:
        level = active_level if active_level else near_supp

        entry_top = level["top"]
        entry_bot = level["bottom"]
        dca_1     = entry_top     # enter at body top (better price)
        dca_2     = entry_bot     # DCA at body bottom

        # Target = nearest untested resistance strictly above entry zone
        tgt_cands = [l for l in untested_res if l["bottom"] > entry_top]
        if not tgt_cands:
            tgt_cands = [l for l in resistance_levels if l["bottom"] > entry_top]
        target = tgt_cands[0]["bottom"] if tgt_cands else None

        # SL = behind the next support BELOW the entry zone
        sl_cands = [l for l in support_levels if l["top"] < entry_bot]
        if sl_cands:
            sl = round(sl_cands[0]["bottom"] - 5, 1)
        else:
            sl = round(entry_bot - (entry_top - entry_bot) * 1.5, 1)

        if target and sl:
            risk   = dca_1 - sl
            reward = target - dca_1
            rr     = round(reward / risk, 1) if risk > 0 else None

        is_untested = level["status"] in ("UNTESTED", "ACTIVE")
        tf_lbl      = level["tf"]
        zone_str    = f"{level['bottom']:,.0f}–{level['top']:,.0f}"

        if is_untested:
            signal = "BLIND_BUY"
            detail = f"At untested {tf_lbl} support [{zone_str}] → blind long entry"
        else:
            signal = "WATCH_BUY"
            detail = f"At TESTED {tf_lbl} support [{zone_str}] — may pass through to next level"

    # ---- Short setup ----
    elif at_res:
        level = near_res

        entry_top = level["top"]
        entry_bot = level["bottom"]
        dca_1     = entry_bot     # enter short at body bottom
        dca_2     = entry_top     # DCA at body top

        tgt_cands = [l for l in untested_supp if l["top"] < entry_bot]
        if not tgt_cands:
            tgt_cands = [l for l in support_levels if l["top"] < entry_bot]
        target = tgt_cands[0]["top"] if tgt_cands else None

        sl_cands = [l for l in resistance_levels if l["bottom"] > entry_top]
        if sl_cands:
            sl = round(sl_cands[0]["top"] + 5, 1)
        else:
            sl = round(entry_top + (entry_top - entry_bot) * 1.5, 1)

        if target and sl:
            risk   = sl - dca_1
            reward = dca_1 - target
            rr     = round(reward / risk, 1) if risk > 0 else None

        is_untested = level["status"] == "UNTESTED"
        tf_lbl      = level["tf"]
        zone_str    = f"{level['bottom']:,.0f}–{level['top']:,.0f}"

        if is_untested:
            signal = "BLIND_SELL"
            detail = f"At untested {tf_lbl} resistance [{zone_str}] → blind short entry"
        else:
            signal = "WATCH_SELL"
            detail = f"At TESTED {tf_lbl} resistance [{zone_str}] — may pass through to next level"

    # ---- Approaching a level (advance warning) ----
    elif near_supp_app and (not near_res_app or near_supp["dist"] <= near_res["dist"]):
        level  = near_supp
        signal = "NEAR_BUY" if level["status"] == "UNTESTED" else "WATCH_BUY"
        detail = (
            f"Approaching {level['tf']} support [{level['bottom']:,.0f}–{level['top']:,.0f}] "
            f"({level['status']}) — {level['dist']:.0f} pts away"
        )

    elif near_res_app:
        level  = near_res
        signal = "NEAR_SELL" if level["status"] == "UNTESTED" else "WATCH_SELL"
        detail = (
            f"Approaching {level['tf']} resistance [{level['bottom']:,.0f}–{level['top']:,.0f}] "
            f"({level['status']}) — {level['dist']:.0f} pts away"
        )

    else:
        supp_str = f"{near_supp['top']:,.0f}({near_supp['status'][0]})" if near_supp else "none"
        res_str  = f"{near_res['bottom']:,.0f}({near_res['status'][0]})"  if near_res  else "none"
        detail   = f"Between HTF levels: S {supp_str} ↓  R {res_str} ↑  Trend: {htf_trend}"

    # R:R sanity check for trade signals
    if signal in ("BLIND_BUY", "BLIND_SELL") and rr is not None and rr < min_rr:
        signal  = "POOR_RR"
        detail += f"  [R:R {rr}R < min {min_rr}R — wait]"

    return dict(
        signal=signal,
        htf_trend=htf_trend,
        entry_top=entry_top,
        entry_bot=entry_bot,
        dca_1=dca_1,
        dca_2=dca_2,
        target=target,
        sl=sl,
        rr=rr,
        near_supp=near_supp,
        near_res=near_res,
        active_level=active_level,
        detail=detail,
    )
