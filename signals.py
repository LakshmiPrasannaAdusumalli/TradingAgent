"""Signal generation — combines EMA-9, VWAP, Max Pain, OI walls, SMC, and ongoing volume."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from config import Config
from dmc import analyze_dmc
from indicators import ema_signal, vwap_signal, volume_analysis
from max_pain import max_pain_bias, oi_walls, option_buy_signal
from smc import classify_smc


@dataclass
class Signal:
    timestamp:    str
    instrument:   str
    spot:         float
    ema9:         Optional[float]
    signal:       str           # BUY | SELL | HOLD
    strength:     str           # STRONG | MODERATE | WEAK | N/A
    position:     str           # ABOVE | BELOW | UNKNOWN  (price vs EMA9)
    cross:        bool          # True = EMA-9 crossover on last candle
    max_pain:     Optional[float]
    mp_bias:      str           # BULLISH | BEARISH | AT_PAIN | NEUTRAL
    pcr:          Optional[float]
    # VWAP
    vwap:         Optional[float]
    vwap_pos:     str
    vwap_cross:   bool
    # Volume
    rel_vol:      float
    vol_spike:    bool
    vol_trend:    str           # RISING | FALLING | FLAT
    vol_pct:      int
    cum_vol:      int
    # ATM option prices
    atm_ce_ltp:   Optional[float]
    atm_pe_ltp:   Optional[float]
    # OI walls
    ce_wall:      Optional[float]
    pe_wall:      Optional[float]
    range_pts:    Optional[float]
    range_pct:    Optional[int]
    # Option buy recommendation
    opt_signal:   str
    opt_strike:   Optional[float]
    opt_target:   Optional[float]
    opt_sl:       Optional[float]
    opt_reason:   str
    # SMC
    smc_signal:   str           # IN_BULL_ZONE | IN_BEAR_ZONE | NEAR_BULL | NEAR_BEAR | NEUTRAL
    smc_detail:   str
    # Fields with defaults must come last
    cmp:              Optional[float] = None   # live LTP; falls back to spot when None
    near_bull_fvg:    Optional[dict] = None
    near_bear_fvg:    Optional[dict] = None
    near_bull_ob:     Optional[dict] = None
    near_bear_ob:     Optional[dict] = None
    active_smc_zone:  Optional[dict] = None
    top_ce_oi:        list = field(default_factory=list)
    top_pe_oi:        list = field(default_factory=list)
    notes:            list[str] = field(default_factory=list)
    # DMC (Dumb Money Concepts) — Higher Time Frame Key Levels
    dmc_signal:    str = "MIDRANGE"
    htf_trend:     str = "RANGING"
    dmc_entry_top: Optional[float] = None
    dmc_entry_bot: Optional[float] = None
    dmc_dca_1:     Optional[float] = None
    dmc_dca_2:     Optional[float] = None
    dmc_target:    Optional[float] = None
    dmc_sl:        Optional[float] = None
    dmc_rr:        Optional[float] = None
    dmc_detail:    str = ""
    dmc_near_supp: Optional[dict] = None
    dmc_near_res:  Optional[dict] = None


def build_signal(
    instrument: str,
    candles:    list,
    opt_data:   dict,
    strike_gap: int = 50,
    htf_data:   dict = None,   # {daily: list, weekly: list} for DMC analysis
) -> Signal:
    now_ts = datetime.now().strftime("%H:%M:%S")

    _fvg_min = Config.FVG_MIN_GAP_NIFTY if instrument == "NIFTY" else Config.FVG_MIN_GAP_BANKNIFTY

    _empty = Signal(
        timestamp=now_ts, instrument=instrument, spot=0.0, ema9=None,
        signal="HOLD", strength="N/A", position="UNKNOWN", cross=False,
        max_pain=None, mp_bias="NEUTRAL", pcr=None,
        vwap=None, vwap_pos="UNKNOWN", vwap_cross=False,
        rel_vol=1.0, vol_spike=False, vol_trend="FLAT", vol_pct=50, cum_vol=0,
        atm_ce_ltp=None, atm_pe_ltp=None,
        ce_wall=None, pe_wall=None, range_pts=None, range_pct=None,
        opt_signal="HOLD", opt_strike=None, opt_target=None, opt_sl=None, opt_reason="",
        smc_signal="NEUTRAL", smc_detail="",
        notes=["Waiting for data…"],
    )

    if not candles:
        return _empty

    closes  = [c[4] for c in candles]
    volumes = [c[5] for c in candles]
    spot    = closes[-1]

    ema  = ema_signal(closes, Config.EMA_PERIOD)
    vwap = vwap_signal(candles)
    vol  = volume_analysis(volumes, Config.VOLUME_LOOKBACK, Config.VOLUME_SPIKE_MULT)

    mp    = opt_data.get("max_pain")
    pcr   = opt_data.get("pcr")
    bias  = max_pain_bias(spot, mp)

    # OI walls
    strikes_map = opt_data.get("strikes", {})
    walls       = oi_walls(strikes_map)
    ce_wall     = walls["ce_wall"]
    pe_wall     = walls["pe_wall"]
    range_pts   = walls["range_pts"]

    range_pct: Optional[int] = None
    if ce_wall and pe_wall and ce_wall > pe_wall:
        range_pct = int(max(0, min(100, (spot - pe_wall) / (ce_wall - pe_wall) * 100)))

    # ATM option prices
    atm      = round(spot / strike_gap) * strike_gap
    atm_data = strikes_map.get(float(atm), {})
    atm_ce   = atm_data.get("ce_ltp") or None
    atm_pe   = atm_data.get("pe_ltp") or None

    # Option buy recommendation from OI walls
    opt = option_buy_signal(
        spot=spot, ce_wall=ce_wall, pe_wall=pe_wall,
        ema_pos=ema["position"], vwap_pos=vwap["position"],
        strike_gap=strike_gap,
    )

    # SMC — FVG and Order Block analysis
    smc = classify_smc(
        spot=spot, candles=candles,
        min_fvg_pts=_fvg_min,
        lookback=Config.SMC_LOOKBACK,
        proximity=Config.SMC_PROXIMITY,
    )

    # DMC — Higher Time Frame Key Levels
    _prox = Config.DMC_PROXIMITY_NIFTY     if instrument == "NIFTY" else Config.DMC_PROXIMITY_BANKNIFTY
    _appr = Config.DMC_APPROACH_NIFTY      if instrument == "NIFTY" else Config.DMC_APPROACH_BANKNIFTY
    _daily   = (htf_data or {}).get("daily",  [])
    _weekly  = (htf_data or {}).get("weekly", [])
    dmc = analyze_dmc(
        spot=spot,
        daily_candles=_daily,
        weekly_candles=_weekly,
        proximity_pts=_prox,
        approach_pts=_appr,
        min_rr=Config.DMC_MIN_RR,
        min_body_daily=Config.DMC_MIN_BODY_DAILY,
        min_body_weekly=Config.DMC_MIN_BODY_WEEKLY,
    )

    # ---- EMA-9 signal + 4-way confirmation grading ----
    base  = ema["signal"]
    cross = ema["cross"]
    notes: list[str] = []

    if base in ("BUY", "SELL"):
        expected_vwap = "ABOVE" if base == "BUY" else "BELOW"
        expected_bias = "BULLISH" if base == "BUY" else "BEARISH"
        expected_vol  = "RISING"  if base == "BUY" else "FALLING"
        expected_smc  = ("IN_BULL_ZONE", "NEAR_BULL") if base == "BUY" else ("IN_BEAR_ZONE", "NEAR_BEAR")
        expected_dmc  = ("BLIND_BUY", "NEAR_BUY") if base == "BUY" else ("BLIND_SELL", "NEAR_SELL")

        conf_vwap = vwap["position"] == expected_vwap or vwap["cross"]
        conf_mp   = bias in (expected_bias, "AT_PAIN")
        conf_vol  = vol["spike"] or vol["trend"] == expected_vol
        conf_smc  = smc["signal"] in expected_smc
        conf_dmc  = dmc["signal"] in expected_dmc

        confirms  = sum([conf_vwap, conf_mp, conf_vol, conf_smc, conf_dmc])
        # 4-5 confirms = STRONG, 2-3 = MODERATE, 1 = WEAK
        strength  = {5: "STRONG", 4: "STRONG", 3: "STRONG", 2: "MODERATE", 1: "WEAK"}.get(confirms, "WEAK")

        notes.append("EMA-9 cross")
        if conf_vwap:
            notes.append(f"VWAP {vwap['position'].lower()}")
        if vol["spike"]:
            notes.append(f"vol spike ×{vol['rel_vol']:.1f}")
        elif vol["trend"] != "FLAT":
            notes.append(f"vol {vol['trend'].lower()}")
        if conf_mp and bias != "NEUTRAL":
            notes.append(f"MP {bias.lower()}")
        if conf_smc:
            notes.append(f"SMC {smc['signal'].replace('_', ' ').lower()}")
        if conf_dmc:
            notes.append(f"DMC {dmc['signal'].replace('_', ' ').lower()}")
    else:
        strength = "N/A"
        notes.append(f"EMA9 {ema['position'].lower()}")
        notes.append(f"VWAP {vwap['position'].lower()}")
        if vol["trend"] != "FLAT":
            notes.append(f"vol {vol['trend'].lower()}")
        if smc["signal"] != "NEUTRAL":
            notes.append(f"SMC: {smc['signal'].replace('_', ' ').lower()}")

    if pcr is not None:
        if pcr >= 1.3:
            notes.append(f"PCR {pcr} → bullish")
        elif pcr <= 0.7:
            notes.append(f"PCR {pcr} → bearish")
        else:
            notes.append(f"PCR {pcr}")

    return Signal(
        timestamp=now_ts, instrument=instrument, spot=spot,
        ema9=ema["ema_now"], signal=base, strength=strength,
        position=ema["position"], cross=cross,
        max_pain=mp, mp_bias=bias, pcr=pcr,
        vwap=vwap["vwap"], vwap_pos=vwap["position"], vwap_cross=vwap["cross"],
        rel_vol=vol["rel_vol"], vol_spike=vol["spike"], vol_trend=vol["trend"],
        vol_pct=vol["pct_rank"], cum_vol=vol["cum_vol"],
        atm_ce_ltp=atm_ce, atm_pe_ltp=atm_pe,
        ce_wall=ce_wall, pe_wall=pe_wall, range_pts=range_pts, range_pct=range_pct,
        opt_signal=opt["signal"], opt_strike=opt["opt_strike"],
        opt_target=opt["target"], opt_sl=opt["sl"], opt_reason=opt["reason"],
        smc_signal=smc["signal"], smc_detail=smc["signal_detail"],
        near_bull_fvg=smc["near_bull_fvg"], near_bear_fvg=smc["near_bear_fvg"],
        near_bull_ob=smc["near_bull_ob"],   near_bear_ob=smc["near_bear_ob"],
        active_smc_zone=smc["active_zone"],
        top_ce_oi=walls["top_ce"], top_pe_oi=walls["top_pe"],
        notes=notes,
        dmc_signal=dmc["signal"],
        htf_trend=dmc["htf_trend"],
        dmc_entry_top=dmc["entry_top"],
        dmc_entry_bot=dmc["entry_bot"],
        dmc_dca_1=dmc["dca_1"],
        dmc_dca_2=dmc["dca_2"],
        dmc_target=dmc["target"],
        dmc_sl=dmc["sl"],
        dmc_rr=dmc["rr"],
        dmc_detail=dmc["detail"],
        dmc_near_supp=dmc["near_supp"],
        dmc_near_res=dmc["near_res"],
    )
