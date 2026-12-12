"""Rich terminal dashboard."""
from datetime import datetime
from typing import Optional

from rich import box
from rich.columns import Columns
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from signals import Signal

_SIG_COLOR  = {"BUY": "green",    "SELL": "red",    "HOLD": "yellow"}
_STR_COLOR  = {"STRONG": "bright_green", "MODERATE": "yellow", "WEAK": "dim", "N/A": "white"}
_BIAS_COLOR = {"BULLISH": "green", "BEARISH": "red", "AT_PAIN": "yellow", "NEUTRAL": "white"}
_VOL_COLOR  = {"RISING": "green",  "FALLING": "red", "FLAT": "white"}
_POS_COLOR  = {"ABOVE": "green",   "BELOW": "red",   "UNKNOWN": "white"}
_OPT_COLOR  = {
    "CE_BUY":      "bright_green",
    "BREAKOUT_CE": "bright_green",
    "WATCH_CE":    "green",
    "PE_BUY":      "bright_red",
    "BREAKDOWN_PE":"bright_red",
    "WATCH_PE":    "red",
    "MIDRANGE":    "yellow",
    "HOLD":        "dim",
}
_SMC_COLOR  = {
    "IN_BULL_ZONE": "bright_green",
    "NEAR_BULL":    "green",
    "IN_BEAR_ZONE": "bright_red",
    "NEAR_BEAR":    "red",
    "NEUTRAL":      "dim",
}
_DMC_COLOR  = {
    "BLIND_BUY":  "bright_green",
    "NEAR_BUY":   "green",
    "WATCH_BUY":  "dim green",
    "BLIND_SELL": "bright_red",
    "NEAR_SELL":  "red",
    "WATCH_SELL": "dim red",
    "MIDRANGE":   "yellow",
    "POOR_RR":    "dim",
}
_HTF_COLOR  = {"BULLISH": "green", "BEARISH": "red", "RANGING": "yellow"}


def _fmt_smc_zone(zone: Optional[dict], spot: float, label: str, direction: str) -> str:
    """Format one FVG or OB zone row: label, range, distance, size."""
    if zone is None:
        return f"[dim]{label}: —[/dim]"

    inside  = zone["bottom"] <= spot <= zone["top"]
    size    = zone.get("size", zone["top"] - zone["bottom"])

    if inside:
        dist_str = "[bold blink]◀ ACTIVE[/bold blink]"
        color    = "bright_green" if "BULL" in zone["type"] else "bright_red"
    elif direction == "BELOW":
        dist = spot - zone["top"]
        dist_str = f"[dim]-{dist:.0f} pts[/dim]"
        color    = "green"
    else:
        dist = zone["bottom"] - spot
        dist_str = f"[dim]+{dist:.0f} pts[/dim]"
        color    = "red"

    return (
        f"[{color}]{label}[/{color}]  "
        f"[bold]{zone['bottom']:,.0f}–{zone['top']:,.0f}[/bold]"
        f"  ({size:.0f} pts)  {dist_str}"
    )


def _c(val: str, palette: dict) -> str:
    return palette.get(val, "white")


def _vol_bar(pct: int, width: int = 10) -> str:
    filled = round(pct / 100 * width)
    bar    = "█" * filled + "░" * (width - filled)
    color  = "bright_green" if pct >= 80 else ("yellow" if pct >= 50 else "dim")
    return f"[{color}]{bar}[/{color}] {pct:3d}th"


def _range_bar(spot: float, pe_wall: float, ce_wall: float, width: int = 22) -> str:
    """
    Visual price position between PE wall (support) and CE wall (resistance).
    Example:  23900 ▓▓▓▓▓░░░░░░░░░░░░░░░░░ 24300  (23%)
    """
    if ce_wall <= pe_wall:
        return "—"
    pct    = max(0.0, min(1.0, (spot - pe_wall) / (ce_wall - pe_wall)))
    pos    = round(pct * width)
    filled = "▓" * pos
    empty  = "░" * (width - pos)
    color  = "green" if pct <= 0.3 else ("red" if pct >= 0.7 else "yellow")
    return (
        f"[dim]{pe_wall:,.0f}[/dim] "
        f"[{color}]{filled}◆{empty}[/{color}] "
        f"[dim]{ce_wall:,.0f}[/dim]  "
        f"[bold]{pct*100:.0f}%[/bold]"
    )


def _fmt_oi(oi: int) -> str:
    if oi >= 1_000_000:
        return f"{oi/1_000_000:.1f}M"
    if oi >= 1_000:
        return f"{oi/1_000:.0f}K"
    return str(oi)


def signal_panel(sig: Signal) -> Panel:
    t = Table(show_header=False, box=box.SIMPLE, padding=(0, 1))
    t.add_column("k", style="bold white", width=14)
    t.add_column("v", width=36)

    sc = _c(sig.signal, _SIG_COLOR)

    # ── CMP (live) + 1-min candle close ────────────────────────
    cmp_val  = sig.cmp if sig.cmp is not None else sig.spot
    cmp_diff = cmp_val - sig.spot                              # CMP vs last candle close
    if abs(cmp_diff) >= 0.01:
        diff_col  = "green" if cmp_diff >= 0 else "red"
        diff_str  = f"  [{diff_col}]({cmp_diff:+.2f})[/{diff_col}]"
    else:
        diff_str = ""
    t.add_row("CMP",       f"[bold bright_white]{cmp_val:,.2f}[/bold bright_white]{diff_str}")
    t.add_row("1m Close",  f"[dim]{sig.spot:,.2f}[/dim]")

    # ── EMA 9 ──────────────────────────────────────────────────
    cross_tag = "  [bold blink]★ CROSS[/bold blink]" if sig.cross else ""
    ema_str   = f"{sig.ema9:,.2f}" if sig.ema9 else "Calculating…"
    pc        = _c(sig.position, _POS_COLOR)
    t.add_row("EMA 9", f"{ema_str}  [{pc}]{sig.position}[/{pc}]{cross_tag}")

    # ── VWAP ───────────────────────────────────────────────────
    vwap_str   = f"{sig.vwap:,.2f}" if sig.vwap else "—"
    vc         = _c(sig.vwap_pos, _POS_COLOR)
    vcross_tag = "  [bold]↕ CROSS[/bold]" if sig.vwap_cross else ""
    t.add_row("VWAP", f"{vwap_str}  [{vc}]{sig.vwap_pos}[/{vc}]{vcross_tag}")

    # ── Max Pain ───────────────────────────────────────────────
    mp_str = f"{sig.max_pain:,.0f}" if sig.max_pain else "—"
    bc     = _c(sig.mp_bias, _BIAS_COLOR)
    t.add_row("Max Pain", f"{mp_str}  [{bc}]{sig.mp_bias}[/{bc}]")
    t.add_row("PCR", f"{sig.pcr:.2f}" if sig.pcr else "—")

    # ── Volume ─────────────────────────────────────────────────
    spike_tag = "  [yellow bold]SPIKE[/yellow bold]" if sig.vol_spike else ""
    tc        = _c(sig.vol_trend, _VOL_COLOR)
    t.add_row("Vol (bar)",  f"×{sig.rel_vol:.1f}{spike_tag}  [{tc}]{sig.vol_trend}[/{tc}]")
    t.add_row("Vol rank",   _vol_bar(sig.vol_pct))
    cum_str = f"{sig.cum_vol/1_000_000:.2f}M" if sig.cum_vol >= 1_000_000 else f"{sig.cum_vol/1_000:.1f}K"
    t.add_row("Vol today",  f"[dim]{cum_str}[/dim]")

    # ── ATM option prices ──────────────────────────────────────
    if sig.atm_ce_ltp is not None:
        t.add_row("ATM CE", f"{sig.atm_ce_ltp:,.2f}")
    if sig.atm_pe_ltp is not None:
        t.add_row("ATM PE", f"{sig.atm_pe_ltp:,.2f}")

    # ── OI Walls (option writer concentration) ─────────────────
    t.add_row("", "")   # spacer

    if sig.top_ce_oi:
        ce_parts = "  ".join(f"{s:,.0f}({_fmt_oi(o)})" for s, o in sig.top_ce_oi)
        t.add_row("[red]CE Wall (R)[/red]", f"[red]{ce_parts}[/red]")
    else:
        t.add_row("[red]CE Wall (R)[/red]", "[dim]—[/dim]")

    if sig.top_pe_oi:
        pe_parts = "  ".join(f"{s:,.0f}({_fmt_oi(o)})" for s, o in sig.top_pe_oi)
        t.add_row("[green]PE Wall (S)[/green]", f"[green]{pe_parts}[/green]")
    else:
        t.add_row("[green]PE Wall (S)[/green]", "[dim]—[/dim]")

    if sig.range_pts is not None:
        t.add_row("Day Range", f"[bold]{sig.range_pts:,.0f} pts[/bold]")

    if sig.ce_wall and sig.pe_wall:
        t.add_row("Position", _range_bar(sig.spot, sig.pe_wall, sig.ce_wall))

    # ── Option Buy Recommendation ──────────────────────────────
    t.add_row("", "")   # spacer

    oc = _c(sig.opt_signal, _OPT_COLOR)
    t.add_row(
        "[bold]OPT SIGNAL[/bold]",
        f"[bold {oc}]{sig.opt_signal}[/bold {oc}]"
    )
    if sig.opt_strike is not None:
        opt_type = "CE" if "CE" in sig.opt_signal else "PE"
        t.add_row("Strike", f"[bold]{sig.opt_strike:,.0f} {opt_type}[/bold]")
    if sig.opt_target is not None:
        t.add_row("Target (+50)", f"[bold green]{sig.opt_target:,.0f}[/bold green]")
    if sig.opt_sl is not None:
        t.add_row("SL (spot)", f"[bold red]{sig.opt_sl:,.0f}[/bold red]")
    if sig.opt_reason:
        t.add_row("Reason", f"[dim]{sig.opt_reason}[/dim]")

    # ── SMC — Fair Value Gaps & Order Blocks ───────────────────
    t.add_row("", "")

    smc_c = _c(sig.smc_signal, _SMC_COLOR)
    t.add_row("[bold]SMC[/bold]", f"[bold {smc_c}]{sig.smc_signal.replace('_', ' ')}[/bold {smc_c}]")

    if sig.active_smc_zone:
        az   = sig.active_smc_zone
        lbl  = "OB" if "OB" in az["type"] else "FVG"
        col  = "bright_green" if "BULL" in az["type"] else "bright_red"
        t.add_row(
            f"[bold {col}]★ IN {lbl}[/bold {col}]",
            f"[bold {col}]{az['bottom']:,.0f}–{az['top']:,.0f}  ({az['top']-az['bottom']:.0f} pts)[/bold {col}]",
        )

    # Nearest bearish zones above (resistance)
    t.add_row(
        "[red]Bear FVG ▲[/red]",
        _fmt_smc_zone(sig.near_bear_fvg, sig.spot, "FVG", "ABOVE"),
    )
    t.add_row(
        "[red]Bear OB  ▲[/red]",
        _fmt_smc_zone(sig.near_bear_ob, sig.spot, "OB", "ABOVE"),
    )

    # Nearest bullish zones below (support)
    t.add_row(
        "[green]Bull FVG ▼[/green]",
        _fmt_smc_zone(sig.near_bull_fvg, sig.spot, "FVG", "BELOW"),
    )
    t.add_row(
        "[green]Bull OB  ▼[/green]",
        _fmt_smc_zone(sig.near_bull_ob, sig.spot, "OB", "BELOW"),
    )

    if sig.smc_detail:
        t.add_row("[dim]SMC note[/dim]", f"[dim]{sig.smc_detail}[/dim]")

    # ── DMC — Higher Time Frame Key Levels ─────────────────────
    t.add_row("", "")

    dc  = _c(sig.dmc_signal, _DMC_COLOR)
    htc = _c(sig.htf_trend,  _HTF_COLOR)
    t.add_row(
        "[bold]DMC HTF[/bold]",
        f"[bold {dc}]{sig.dmc_signal.replace('_', ' ')}[/bold {dc}]"
        f"  [{htc}]{sig.htf_trend}[/{htc}]",
    )

    if sig.dmc_entry_top is not None and sig.dmc_entry_bot is not None:
        t.add_row(
            "Entry zone",
            f"[bold]{sig.dmc_entry_bot:,.0f}–{sig.dmc_entry_top:,.0f}[/bold]",
        )
    if sig.dmc_dca_1 is not None:
        t.add_row(
            "DCA 1 / DCA 2",
            f"[bold]{sig.dmc_dca_1:,.0f}[/bold]"
            + (f"  /  [dim]{sig.dmc_dca_2:,.0f}[/dim]" if sig.dmc_dca_2 is not None else ""),
        )
    if sig.dmc_target is not None:
        t.add_row("Target (HTF)", f"[bold green]{sig.dmc_target:,.0f}[/bold green]")
    if sig.dmc_sl is not None:
        t.add_row("SL (next lvl)", f"[bold red]{sig.dmc_sl:,.0f}[/bold red]")
    if sig.dmc_rr is not None:
        rr_col = "bright_green" if sig.dmc_rr >= 2.0 else ("green" if sig.dmc_rr >= 1.0 else "red")
        t.add_row("R:R", f"[bold {rr_col}]{sig.dmc_rr:.1f}R[/bold {rr_col}]")

    # Nearest support / resistance levels
    def _fmt_htf_lvl(lvl: dict, arrow: str) -> str:
        if lvl is None:
            return "[dim]—[/dim]"
        sc = "TESTED" if lvl["status"] == "TESTED" else "UNTESTED"
        col = "green" if arrow == "▼" else "red"
        return (
            f"[{col}]{lvl['bottom']:,.0f}–{lvl['top']:,.0f}[/{col}]  "
            f"[dim]{lvl['tf']}  {sc}  {lvl['dist']:.0f}pts {arrow}[/dim]"
        )

    t.add_row("[green]HTF Support ▼[/green]", _fmt_htf_lvl(sig.dmc_near_supp, "▼"))
    t.add_row("[red]HTF Resist  ▲[/red]",     _fmt_htf_lvl(sig.dmc_near_res,  "▲"))

    if sig.dmc_detail:
        t.add_row("[dim]DMC note[/dim]", f"[dim]{sig.dmc_detail}[/dim]")

    # ── Notes (EMA trend) ──────────────────────────────────────
    t.add_row("Notes", f"[dim]{' | '.join(sig.notes)}[/dim]")

    strc  = _c(sig.strength, _STR_COLOR)
    title = (
        f"[bold]{sig.instrument}[/bold]  "
        f"[bold {sc}]{sig.signal}[/bold {sc}]  "
        f"[{strc}]({sig.strength})[/{strc}]  "
        f"[dim]{sig.timestamp}[/dim]"
    )
    return Panel(t, title=title, border_style=sc, expand=True)


def log_line(sig: Signal) -> str:
    sc    = _c(sig.signal,     _SIG_COLOR)
    strc  = _c(sig.strength,   _STR_COLOR)
    tc    = _c(sig.vol_trend,  _VOL_COLOR)
    oc    = _c(sig.opt_signal, _OPT_COLOR)
    smcc  = _c(sig.smc_signal, _SMC_COLOR)
    dmcc  = _c(sig.dmc_signal, _DMC_COLOR)
    cross = "  [bold]★[/bold]" if sig.cross else ""

    ema_s = f"{sig.ema9:>10,.2f}"    if sig.ema9     else "          —"
    pe_s  = f"{sig.pe_wall:>7,.0f}"  if sig.pe_wall  else "      —"
    ce_s  = f"{sig.ce_wall:>7,.0f}"  if sig.ce_wall  else "      —"
    rng_s = f"{sig.range_pct:3d}%"   if sig.range_pct is not None else "  —"
    smc_s = sig.smc_signal.replace("_", " ")
    dmc_s = sig.dmc_signal.replace("_", " ")
    cmp_v = sig.cmp if sig.cmp is not None else sig.spot

    return (
        f"[dim]{sig.timestamp}[/dim] "
        f"[bold]{sig.instrument:12s}[/bold] "
        f"[bold {sc}]{sig.signal:4s}[/bold {sc}] "
        f"[{strc}]{sig.strength:8s}[/{strc}] "
        f"Spot [bold]{sig.spot:>10,.2f}[/bold]  "
        f"CMP [bold bright_white]{cmp_v:>10,.2f}[/bold bright_white]  "
        f"EMA9[bold]{ema_s}[/bold]  "
        f"PE▼[green]{pe_s}[/green] CE▲[red]{ce_s}[/red]  "
        f"Range[bold]{rng_s}[/bold]  "
        f"[{oc}]{sig.opt_signal:12s}[/{oc}] "
        f"SMC[{smcc}]{smc_s}[/{smcc}]  "
        f"DMC[{dmcc}]{dmc_s}[/{dmcc}]  "
        f"Vol[{tc}]{sig.vol_trend}[/{tc}]{sig.vol_pct:3d}th"
        f"{cross}"
    )


def render(signals: list[Signal], log: list[str]) -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="hdr",    size=3),
        Layout(name="panels"),
        Layout(name="log",    size=16),
    )

    now = datetime.now().strftime("%Y-%m-%d  %H:%M:%S  IST")
    layout["hdr"].update(Panel(
        f"[bold cyan]Intraday Signal Agent[/bold cyan]  ·  "
        f"EMA-9 × VWAP × Max Pain × OI Walls × Volume  ·  [dim]{now}[/dim]",
        style="cyan",
    ))

    layout["panels"].update(Columns([signal_panel(s) for s in signals], equal=True, expand=True))

    log_t = Table(box=box.SIMPLE, show_header=False, expand=True)
    log_t.add_column("entry")
    for entry in log[-14:]:
        log_t.add_row(entry)
    layout["log"].update(Panel(log_t, title="[dim]Signal Log[/dim]", border_style="dim"))

    return layout
