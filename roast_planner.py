"""
roast_planner.py - Jpresso roast-profile guideline engine (skill: roast-profile, built 2026-11-30).

Green-bean parameters + machine file  ->  a starting roast profile:
  charge temperature, phase time targets, development (DTR), drop temperature,
  heat + airflow steps in NORMALISED % (0-100) and in the machine's own units (0-10 dial, kPa, %, Bullet P/F).

Every adjustment carries a WHY and a confidence label:
  HOUSE      = Jason's own numbers for his roaster (memory jason_roast_levels_his_machine)
  CONSENSUS  = 3+ independent sources agree on the direction
  EXPERT     = one named expert / one lab (Royal Coffee, Rao, Sucafina, Cooper ...)
  DERIVED    = our own arithmetic from the research, not published anywhere - must be tuned on the machine
  DISPUTED   = experts disagree; the planner picks a neutral value and says so

The output is a STARTING profile. Cupping decides the final one (Royal's own Ikawa trials:
density did not predict which profile won). Research: references/01..03 in this skill folder.

Usage:
  python -I roast_planner.py --machine jpresso_house --process washed --density 715 --density-method sinar \
      --moisture 10.8 --level medium --use espresso --batch 6
  python -I roast_planner.py --input bean.json --json
  python -I roast_planner.py --list-machines

No third-party libraries. Python 3.8+.
"""

import argparse
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MACHINE_DIR = os.path.join(HERE, "machines")

# ---------------------------------------------------------------------------
# Research constants (each one is cited in SKILL.md / references)
# ---------------------------------------------------------------------------

# Density bands differ by MEASURING METHOD (Royal Coffee precision study). Never mix methods.
# low_max = at or below this is "low"; high_min = at or above this is "high"; centre = "average".
DENSITY_BANDS = {
    "sinar":    {"low_max": 675, "centre": 700, "high_min": 720, "label": "EXPERT (Royal Coffee, Sinar meter)"},
    "cylinder": {"low_max": 665, "centre": 680, "high_min": 695, "label": "EXPERT (Royal Coffee, free-settled cylinder)"},
}

# Royal IR-5, 14 same-era 50 % batches: +0.60 F per g/L  ~= +17 C per +50 g/L  (r 0.84)  -> 0.34 C per g/L
CHARGE_C_PER_GL = 0.34
CHARGE_DENSITY_CLAMP = 20.0

# Batch fill: Royal charged ~15 C lower at 36 % fill than at 50 % -> about 1 C per 1 % of capacity (DERIVED)
NOMINAL_FILL_PCT = 55.0
CHARGE_C_PER_FILL_PCT = 1.0
CHARGE_FILL_CLAMP = 25.0
CHARGE_TOTAL_CLAMP = 25.0      # cap on all charge corrections added together (DERIVED)
# Starting charge when a machine has no measured base yet (ESTIMATE, BT probe, average washed bean, usual batch).
# Classic gas drums: Rao TJ-067 199-213 C, Diedrich IR-12 210. Loring: Royal S15 232. Fluid bed: no charge.
START_CHARGE_BY_DESIGN = {"drum_conduction": 205, "drum_hybrid": 205, "infrared": 210,
                          "convection_recirc": 232, "electric": 200, "fluid_bed": None}

# Jason's drop temperatures, written as degrees ABOVE first crack (his FC ~200 C) so they move to other probes.
# medium_light: drop 208-210 (no DTR given by him - never invent one)
# medium:       drop 218-222, DTR 18-20 %
# medium_dark:  drop 224-228, DTR 25-28 %  (darkest Jpresso roasts - no true dark)
HOUSE_LEVELS = {
    "medium_light": {"drop_above_fc": (8, 10),  "dtr": None,     "label": "HOUSE (Jason 11-16: drop 208-210)"},
    "medium":       {"drop_above_fc": (18, 22), "dtr": (18, 20), "label": "HOUSE (Jason 11-16: drop 218-222, DTR 18-20 %)"},
    "medium_dark":  {"drop_above_fc": (24, 28), "dtr": (25, 28), "label": "HOUSE (Jason 10-30: drop 224-228, DTR 25-28 %)"},
}
# For medium-light there is no house DTR. Research range only, shown as research, not as Jason's number.
RESEARCH_DTR_LIGHT = (15, 20)   # Royal 21 (sample/light) roasts avg 16.5 % (14-20). NOT Rao: he calls 15 % an outlier
                                # (2020) and allows ~15 % only for high burner-to-batch capacity (2016). Factcheck 11-30.

# Total time targets (CONSENSUS of 4 sources: filter ~8.5-10.5, espresso ~10-13)
# DERIVED starting targets, NOT a published consensus (factcheck 11-30): Rao recommends no fixed duration
# ("dependent on the ratio of batch size to burner output"). Replace with your own good batches.
TOTAL_TIME_S = {"filter": (510, 630), "omni": (570, 660), "espresso": (630, 720)}

PROCESSES = ["washed", "natural", "honey", "anaerobic", "wet_hulled", "decaf",
             "robusta", "liberica", "excelsa"]
LEVELS = list(HOUSE_LEVELS.keys())
USES = list(TOTAL_TIME_S.keys())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def mmss(seconds):
    seconds = int(round(seconds))
    return "%d:%02d" % (seconds // 60, seconds % 60)


def load_machine(name_or_path):
    """Machine file = how this roaster's controls map to normalised % (see machines/*.json)."""
    path = name_or_path
    if not os.path.isfile(path):
        path = os.path.join(MACHINE_DIR, name_or_path + ".json")
    if not os.path.isfile(path):
        raise SystemExit("Machine file not found: %s (try --list-machines)" % name_or_path)
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    m["_path"] = path
    return m


def list_machines():
    out = []
    for fn in sorted(os.listdir(MACHINE_DIR)):
        if fn.endswith(".json"):
            with open(os.path.join(MACHINE_DIR, fn), encoding="utf-8") as f:
                m = json.load(f)
            out.append("%-22s %s" % (fn[:-5], m.get("name", "")))
    return out


# ---------------------------------------------------------------------------
# Machine adapters: normalised % -> native control value
# ---------------------------------------------------------------------------

def heat_to_native(energy_pct, heat):
    """energy_pct = % of the machine's maximum heat POWER (not % of the dial)."""
    t = heat.get("type", "percent")
    e = clamp(energy_pct, 0, 100)
    if t == "percent":
        return "%d %%" % round(e)
    if t == "scale" and (heat.get("min") is None or heat.get("max") is None):
        return "%d %%" % round(e)
    if t == "scale":
        # A 0-10 style dial. law 'linear' = dial is proportional to power (electric, or burner % dial).
        # law 'pressure' = the dial sets gas PRESSURE linearly, so power ~ sqrt(dial) -> dial = max*(e/100)^2.
        lo, hi = heat.get("min", 0), heat.get("max", 10)
        frac = (e / 100.0) ** 2 if heat.get("law", "linear") == "pressure" else e / 100.0
        val = lo + frac * (hi - lo)
        step = heat.get("step", 0.5)
        val = round(val / step) * step
        return ("%g" % val) + heat.get("suffix", "")
    if t == "gas_pressure":
        # Fixed orifice: gas flow (power) ~ sqrt(pressure)  ->  P = Pmax * (e/100)^2   (gauge AFTER the valve)
        if heat.get("p_max") is None:
            # Gauge range not measured yet: give the pressure as a fraction of full-flame pressure.
            return "%.2f x Pmax" % ((e / 100.0) ** 2)
        p = heat["p_max"] * (e / 100.0) ** 2
        p_min = heat.get("p_min_flame") or 0
        note = ""
        if e > 0 and p < p_min:
            p, note = p_min, " (min stable flame)"
        if e == 0:
            p = 0
        return "%.2f %s%s" % (p, heat.get("unit", "kPa"), note)
    if t == "electric_steps":
        # Pick the step whose real wattage is nearest the wanted power (never step-number / max-step).
        watts = {k: v for k, v in heat["watts"].items() if v is not None}   # unpublished steps are null
        w_max = heat.get("w_max") or max(watts.values())
        want = e / 100.0 * w_max
        best = min(watts.items(), key=lambda kv: abs(kv[1] - want))
        return best[0]
    return "%d %%" % round(e)


def air_to_native(air_pct, air):
    t = air.get("type", "percent")
    a = clamp(air_pct, 0, 100)
    if t == "percent":
        return "%d %%" % round(a)
    if t in ("scale", "hz") and (air.get("min") is None or air.get("max") is None):
        # Range not measured yet on this unit: fall back to % of the fan's range.
        return "%d %% of range" % round(a)
    if t in ("scale", "hz"):
        lo, hi = air.get("min", 0), air.get("max", 10)
        val = lo + a / 100.0 * (hi - lo)
        step = air.get("step", 1)
        val = round(val / step) * step
        unit = " Hz" if t == "hz" else air.get("suffix", "")
        return ("%g" % val) + unit
    if t == "steps":
        names = air["names"]            # e.g. ["F1".."F9"] lowest -> highest
        idx = int(round(a / 100.0 * (len(names) - 1)))
        return names[idx]
    return "%d %%" % round(a)


# ---------------------------------------------------------------------------
# Bean reading
# ---------------------------------------------------------------------------

def density_band(bean, machine, why):
    """Return ('low'|'average'|'high'|'unknown', g/L offset from centre or None)."""
    d = bean.get("density")
    method = (bean.get("density_method") or "").lower()
    house = machine.get("density_bands")      # Jpresso's own bands win once it has ~10 lots measured
    if d:
        if house and house.get("method") == method:
            b = {"low_max": house["low_max"], "centre": house["centre"], "high_min": house["high_min"],
                 "label": "HOUSE bands (%s)" % method}
        elif method in DENSITY_BANDS:
            b = DENSITY_BANDS[method]
        else:
            why.append(("DENSITY", "Density %s g/L given without a known method (sinar / cylinder). "
                        "Bands depend on the method, so density was NOT used. Measure with one method." % d,
                        "EXPERT"))
            return "unknown", None
        if d <= b["low_max"]:
            band = "low"
        elif d >= b["high_min"]:
            band = "high"
        else:
            band = "average"
        why.append(("DENSITY", "%d g/L (%s) = %s density. Bands: low <= %d, average ~%d, high >= %d."
                    % (d, method, band.upper(), b["low_max"], b["centre"], b["high_min"]), b["label"]))
        return band, d - b["centre"]
    # No density: altitude is only a proxy (Kornman: elevation is "more of an artifact"; latitude shifts it)
    alt = bean.get("altitude")
    if alt:
        band = "high" if alt >= 1600 else ("low" if alt <= 1100 else "average")
        why.append(("DENSITY", "No density measured - altitude %d masl used as a WEAK proxy -> %s. "
                    "Measure density (g/L) for a real plan." % (alt, band), "CONSENSUS (proxy only)"))
        return band, None
    why.append(("DENSITY", "No density and no altitude - planned as AVERAGE density.", "DERIVED"))
    return "average", None


def blend_density(bean, why, warn):
    """Pre-roasted blend (components roasted together): plan on the weighted-average density.

    bean["components"] = [{"name": "Brazil", "density": 660, "pct": 40}, ...]  (same density method for all).
    Sets bean["density"] to the weighted mean and returns a summary dict, or None when there is no blend.
    """
    comps = [c for c in (bean.get("components") or []) if c.get("density") and c.get("pct")]
    if len(comps) < 2:
        return None
    total = sum(float(c["pct"]) for c in comps)
    mean = sum(float(c["density"]) * float(c["pct"]) for c in comps) / total
    lo = min(comps, key=lambda c: c["density"])
    hi = max(comps, key=lambda c: c["density"])
    spread = float(hi["density"]) - float(lo["density"])
    bean["density"] = round(mean)
    parts = ", ".join("%s %g g/L %.0f %%" % (c.get("name") or "part", c["density"], 100.0 * c["pct"] / total)
                      for c in comps)
    why.append(("BLEND", "Roasted together: %s -> planned on the weighted density %d g/L (spread %d g/L)."
                % (parts, round(mean), spread), "DERIVED"))
    if spread >= 30:
        why.append(("BLEND", "Wide density spread: the soft part (%s, %g g/L) heats faster and finishes darker; the "
                    "dense part (%s, %g g/L) lags. Drop by the blend's colour, then check the roasted beans: soft "
                    "beans tipped/scorched or dense beans grassy/sour in the cup = the spread is too wide for one "
                    "roast. Experts pre-blend only similar coffees; the fix is to roast the odd one separately and "
                    "mix after (post-blend)." % (lo.get("name") or "soft", lo["density"],
                                                hi.get("name") or "dense", hi["density"]),
                    "CONSENSUS (pre-blend similar coffees only)"))
        warn.append("Blend density spread %d g/L - check the soft component (%s) for tipping and the dense one (%s) "
                    "for an underdeveloped cup." % (spread, lo.get("name") or "soft", hi.get("name") or "dense"))
    return {"mean": round(mean), "spread": spread, "parts": len(comps)}


# ---------------------------------------------------------------------------
# The planner
# ---------------------------------------------------------------------------

def plan(bean, machine):
    why = []          # (topic, text, label)
    warn = []

    process = bean.get("process", "washed")
    level = bean.get("level", "medium")
    use = bean.get("use", "filter")
    fc_c = float(machine.get("fc_c", 200))

    blend = blend_density(bean, why, warn)
    band, d_off = density_band(bean, machine, why)
    mc = bean.get("moisture")
    aw = bean.get("water_activity")

    # ---------------- Charge temperature ----------------
    charge_offset = 0.0
    if d_off is not None:
        c = clamp(d_off * CHARGE_C_PER_GL, -CHARGE_DENSITY_CLAMP, CHARGE_DENSITY_CLAMP)
        charge_offset += c
        why.append(("CHARGE", "Density %+d g/L from average -> charge %+.0f C (Royal Diedrich: about +17 C per "
                    "+50 g/L within one machine + batch size)." % (d_off, c), "EXPERT (14 roasts, r 0.84)"))
    elif band == "high":
        charge_offset += 8
        why.append(("CHARGE", "High density (proxy) -> charge +8 C.", "CONSENSUS (direction)"))
    elif band == "low":
        charge_offset -= 8
        why.append(("CHARGE", "Low density (proxy) -> charge -8 C.", "CONSENSUS (direction)"))

    cap = machine.get("capacity_kg")
    batch = bean.get("batch_kg") or machine.get("nominal_batch_kg")
    fill = None
    if cap and batch:
        fill = 100.0 * batch / cap
        # base_charge_c is the charge at the machine's USUAL batch, so correct relative to that fill.
        # Only when no usual batch is known do we fall back to a generic ~55 % fill.
        nominal = machine.get("nominal_batch_kg")
        ref_fill = 100.0 * nominal / cap if nominal else NOMINAL_FILL_PCT
        c = clamp((fill - ref_fill) * CHARGE_C_PER_FILL_PCT, -CHARGE_FILL_CLAMP, CHARGE_FILL_CLAMP)
        if abs(c) >= 1:
            charge_offset += c
            why.append(("CHARGE", "Batch %g kg = %.0f %% of %g kg drum vs usual %.0f %% -> charge %+.0f C (smaller "
                        "batch = lower charge; Royal 36 %% fill ran ~15 C cooler than 50 %%)."
                        % (batch, fill, cap, ref_fill, c), "DERIVED (tune on your machine)"))
        if fill < 25:
            warn.append("Batch is %.0f %% of capacity - below ~25-33 %% the probe and curve get unreliable." % fill)
        if fill > 80:
            warn.append("Batch is %.0f %% of capacity - above ~80 %% risks overload, smoke and facing." % fill)
    else:
        why.append(("CHARGE", "Batch size or drum capacity unknown - no batch correction.", "DERIVED"))

    if mc is not None:
        if mc >= 12.0:
            charge_offset += 5
            why.append(("CHARGE", "Moisture %.1f %% is high -> charge +5 C and more drying energy (wet beans ran "
                        "~1 min slower through Maillard and lighter on the same inputs)." % mc,
                        "CONSENSUS"))
            if mc > 12.5:
                warn.append("Moisture %.1f %% is above the usual 12 %% export line - mould / fading risk; "
                            "check storage (Malaysian humidity)." % mc)
        elif mc < 10.0:
            charge_offset -= 5
            why.append(("CHARGE", "Moisture %.1f %% is low -> charge -5 C, less early heat (first phase runs "
                        "fast)." % mc, "EXPERT (Boot)"))
    if aw is not None and aw > 0.65:
        warn.append("Water activity %.2f is high - affects shelf life / fading more than the roast "
                    "(Cafe Imports database: aw explains only ~5.5 %% of roast colour)." % aw)

    soak_s = 0
    if process in ("natural", "honey"):
        if band == "high":
            why.append(("CHARGE", "Natural/honey but DENSE -> no process cut; it can take the heat, just slow it "
                        "before FC so it does not take off.", "CONSENSUS"))
        else:
            charge_offset -= 8
            why.append(("CHARGE", "Natural/honey, not dense -> charge -8 C, gentler Maillard (sugar-rich, "
                        "tips / scorches, runs away after FC).", "CONSENSUS (some dissent: Sucafina)"))
    elif process == "anaerobic":
        if band == "high":
            charge_offset -= 4
            why.append(("CHARGE", "Anaerobic / co-ferment but dense -> only -4 C (Royal roasted dense anaerobics "
                        "hot).", "EXPERT"))
        else:
            charge_offset -= 12
            soak_s = 45
            why.append(("CHARGE", "Anaerobic / co-ferment -> charge -12 C + 45 s soak (absorbs heat fast: outside "
                        "burns, inside stays raw; colour change comes early).", "EXPERT (Sucafina Roest 185 vs 200)"))
    elif process == "decaf":
        why.append(("CHARGE", "Decaf: charge direction is DISPUTED (lower 5-10 C vs higher with restrained heat). "
                    "Planner keeps it neutral - roast two test batches at -8 C and +5 C. Judge by GROUND colour "
                    "and aroma, not bean colour; early pops are not FC.", "DISPUTED"))
    elif process == "wet_hulled":
        why.append(("CHARGE", "Wet-hulled (Giling Basah): low density + higher moisture are handled above. "
                    "Expect a longer run to FC and a quiet crack.", "EXPERT (Royal Indonesian lots)"))
    elif process in ("robusta", "liberica", "excelsa"):
        warn.append("%s: no reliable published profiles with green data were found. Treat this plan as a first "
                    "test only and log the batch (FC on one robusta study read 190-194 C on its own probe)."
                    % process.capitalize())

    if band == "low" and soak_s == 0 and process not in ("decaf",):
        soak_s = 30
        why.append(("CHARGE", "Low density -> 30 s soak at low heat before full heat.", "CONSENSUS"))

    # Stacked corrections can run away (e.g. soft + natural + small batch = -34 C). Royal's whole soft-vs-dense
    # spread on one machine was ~20 C, so cap the total and say so.
    if abs(charge_offset) > CHARGE_TOTAL_CLAMP:
        warn.append("Charge corrections added up to %+.0f C - capped at %+.0f C. Several factors stack here; "
                    "do a test batch and check time-to-yellow before trusting it."
                    % (charge_offset, math.copysign(CHARGE_TOTAL_CLAMP, charge_offset)))
        charge_offset = math.copysign(CHARGE_TOTAL_CLAMP, charge_offset)

    base = machine.get("base_charge_c") or bean.get("base_charge_c")
    charge_offset = int(round(charge_offset))
    # No measured base yet -> use a research starting point so the plan still gives a number.
    # Per-machine start_charge_c first; otherwise by design. Fluid beds have no charge concept.
    est = None
    if not base:
        est = machine.get("start_charge_c")
        if est is None:
            est = START_CHARGE_BY_DESIGN.get(machine.get("design") or "drum_conduction")
    if base:
        charge_txt = "%d C  (your base %d %+d)" % (base + charge_offset, base, charge_offset)
        charge_value = base + charge_offset
    elif est:
        charge_txt = "%d C  (starting estimate %d %+d - enter your usual charge to replace the estimate)" % (
            est + charge_offset, est, charge_offset)
        charge_value = est + charge_offset
        why.append(("CHARGE", "Base %d C is a research starting point for this machine type, not measured on your "
                    "machine. %s Roast one test batch, check time-to-yellow, then enter your own usual charge."
                    % (est, machine.get("_start_charge_note") or ""), "ESTIMATE"))
        warn.append("Charge %d C is an ESTIMATE (no usual charge entered). Treat the first batch as a test."
                    % charge_value)
    else:
        charge_txt = "no charge temperature - this machine type is profiled by air temperature, not a drum charge"
        charge_value = None

    # The roaster's own charge range on this machine (e.g. Bideli: Jason charges 180-200 C only) caps the suggestion.
    cr = machine.get("charge_range")
    if cr and charge_value is not None and not (cr[0] <= charge_value <= cr[1]):
        clamped = max(cr[0], min(cr[1], charge_value))
        why.append(("CHARGE", "Worked out %d C, kept inside your usual %d-%d C on this roaster. %s"
                    % (charge_value, cr[0], cr[1], machine.get("_charge_range_note") or ""), "HOUSE"))
        charge_txt = charge_txt.replace("%d C" % charge_value, "%d C" % clamped, 1) + " (held inside your %d-%d C)" % (cr[0], cr[1])
        charge_value = clamped

    # The roaster's own charge for THIS batch (e.g. Jason picks 180 / 185 / 195 / 200 C per coffee) wins over the
    # suggestion; the suggestion stays visible so the two can be compared.
    fixed = bean.get("charge_c_fixed")
    if fixed and charge_value is not None:
        suggested = charge_value
        charge_value = int(round(fixed))
        charge_txt = "%d C  (your charge today; the planner would suggest %d)" % (charge_value, suggested)
        warn[:] = [w for w in warn if "is an ESTIMATE (no usual charge" not in w]
        d = charge_value - suggested
        if abs(d) >= 8:
            warn.append("Your charge is %d C %s than suggested: expect yellow and first crack %s than the times shown "
                        "(no published rule for how much - check your time to yellow)."
                        % (abs(d), "hotter" if d > 0 else "cooler", "earlier" if d > 0 else "later"))

    # ---------------- Development & drop ----------------
    # A machine file can carry the roaster's OWN drop temperatures (absolute C on that probe) - they win.
    lv = dict(HOUSE_LEVELS[level])
    lv.update((machine.get("house_levels") or {}).get(level) or {})
    if lv.get("drop_c"):
        lo, hi = lv["drop_c"][0] - fc_c, lv["drop_c"][1] - fc_c
    else:
        lo, hi = lv["drop_above_fc"]
    if lv["dtr"]:
        dtr_lo, dtr_hi = lv["dtr"]
        dtr_label = lv["label"]
    else:
        dtr_lo, dtr_hi = RESEARCH_DTR_LIGHT
        dtr_label = "RESEARCH only (Jason gave no DTR for medium-light - do not quote as his number)"
    # Dense -> lower end of the range; soft -> upper end. Direction only, from Sucafina SAMPLE/cupping roasts
    # (~6 min ROEST; they "don't develop filter or espresso profiles") - numbers do NOT transfer: dense 50-55 s / 206-207 C,
    # low density 60-70 s / 209-210 C). Espresso -> upper end.
    pick = 0.5
    if band == "high":
        pick -= 0.3
    elif band == "low":
        pick += 0.3
    if use == "espresso":
        pick += 0.2
    elif use == "filter":
        pick -= 0.1
    pick = clamp(pick, 0.0, 1.0)
    dtr = dtr_lo + pick * (dtr_hi - dtr_lo)
    drop_above = lo + pick * (hi - lo)
    why.append(("DEVELOPMENT", "DTR %.0f %% and drop FC %+.0f C picked inside the %s range (%s density, %s): dense "
                "= shorter/cooler end, soft or espresso = longer/hotter end."
                % (dtr, drop_above, level.replace("_", "-"), band, use), "DIRECTION from sample roasts (Sucafina) + " + lv["label"]))

    # ---------------- Time targets ----------------
    t_lo, t_hi = TOTAL_TIME_S[use]
    total = (t_lo + t_hi) / 2.0
    if level == "medium_dark":
        total += 30
    if band == "low" or (mc is not None and mc >= 12):
        total += 20       # DERIVED from Royal roast logs (Royal states no density->time rule)
    if band == "high":
        total -= 20       # DERIVED from Royal logs (~40 s shorter per +50 g/L is OUR number, not Royal's)
    # The roaster's own target total time (e.g. Jason's Has Garanti = 14:00) replaces the generic targets.
    # Per-level house totals when the logs give them (e.g. Bideli: medium-dark runs ~40 s longer than medium).
    house_total = (machine.get("house_total_by_level") or {}).get(level) or machine.get("house_total_s")
    if house_total:
        total = float(house_total)
        why.append(("TIME", "Total %s = this roaster's house target. %s" % (mmss(total), machine.get("_house_total_note") or ""),
                    "HOUSE"))
    fc_time = total * (1 - dtr / 100.0)
    dev_time = total - fc_time
    # Yellowing share of the roast. Generic 45 %; a machine file may carry its own measured share
    # (house_yellow_frac, from the owner's Artisan logs). Dense beans 5 points earlier, soft/wet 5 later.
    base_yf = machine.get("house_yellow_frac") or 0.45
    yellow_frac = base_yf
    if band == "high":
        yellow_frac = base_yf - 0.05
    if band == "low" or (mc is not None and mc >= 12):
        yellow_frac = base_yf + 0.05
    if machine.get("house_yellow_frac"):
        why.append(("TIME", "Yellowing at %.0f %% of the roast = this roaster's own logs. %s"
                    % (base_yf * 100, machine.get("_house_yellow_note") or ""), "HOUSE"))
    yellow_time = total * yellow_frac
    why.append(("TIME", "Total %s (%s target), yellowing ~%s (%.0f %% of roast), FC ~%s, development %s."
                % (mmss(total), use, mmss(yellow_time), yellow_frac * 100, mmss(fc_time), mmss(dev_time)),
                "DERIVED (no published total-time standard; Rao: duration depends on batch vs burner) - replace with your own batches"))
    if dev_time < 75:
        warn.append("Development under 1:15 - watch for underdevelopment / grassy cup.")

    # ---------------- Heat + air steps (normalised %) ----------------
    # DERIVED composite: front-load energy (Rao), cut at colour change, LAST cut 45-60 s before FC,
    # NO change FC -45 s .. +45 s, never add heat during FC, then ease off.
    if band == "high":
        e = {"charge": 100, "tp": 100, "yellow": 70, "pre_fc": 40, "dev": 30}
        pre_fc_s = 75
        why.append(("HEAT", "Dense: full energy early, cut HARD and EARLY (~75 s before FC) - dense beans 'take off' "
                    "after FC and throw early outlier pops (mark FC only at ~1 pop/second).", "CONSENSUS"))
    elif band == "low" or process in ("natural", "honey", "anaerobic"):
        e = {"charge": 75, "tp": 75, "yellow": 55, "pre_fc": 45, "dev": 40}
        pre_fc_s = 60
        why.append(("HEAT", "Soft / natural / ferment: gentler start, smaller cuts, keep some heat into FC "
                    "(they absorb heat fast but can stall late).", "CONSENSUS"))
    else:
        e = {"charge": 85, "tp": 85, "yellow": 65, "pre_fc": 45, "dev": 35}
        pre_fc_s = 60
    if mc is not None and mc >= 12:
        e["tp"] = min(100, e["tp"] + 10)
        why.append(("HEAT", "High moisture: +10 % energy through drying.", "CONSENSUS"))

    a = {"charge": 20, "tp": 20, "yellow": 50, "pre_fc": 60, "dev": 85}
    if band == "low" or process == "anaerobic":
        a = {k: min(100, v + 10) for k, v in a.items()}
        why.append(("AIR", "Soft / ferment: +10 % airflow throughout (convective, protects the surface).",
                    "EXPERT (Royal notes, Sucafina)"))
    why.append(("AIR", "Air low at charge (not zero - scorching), up at yellowing, up again before FC, full only "
                "once the crack is ROLLING (opening hard at FC onset can crash the RoR). Check with Rao's ET rule: "
                "ET peaking >2 min before FC = too much air; ET still rising at drop = too little.",
                "CONSENSUS (direction) / EXPERT (Rao ET check)"))

    steps = []
    if soak_s:
        steps.append(("0:00", "CHARGE + SOAK", 25, a["charge"], "soak %d s at low heat" % soak_s))
        steps.append((mmss(soak_s), "after soak", e["charge"], a["charge"], "bring heat in"))
    else:
        steps.append(("0:00", "CHARGE", e["charge"], a["charge"], "adequate early energy"))
    steps.append(("~1:15", "turning point", e["tp"], a["tp"], "TP should come by ~1:30"))
    steps.append((mmss(yellow_time), "YELLOWING / colour change", e["yellow"], a["yellow"], "main heat cut"))
    steps.append((mmss(fc_time - pre_fc_s), "%d s before FC" % pre_fc_s, e["pre_fc"], a["pre_fc"],
                  "LAST real heat cut"))
    steps.append((mmss(fc_time), "FIRST CRACK", e["pre_fc"], a["pre_fc"],
                  "NO changes FC -45 s..+45 s; never add heat"))
    steps.append((mmss(fc_time + 45), "crack rolling (+45 s)", e["dev"], a["dev"], "ease off, open air"))
    drop_c = fc_c + drop_above
    drop_max = machine.get("drop_max_c")
    if drop_max and drop_c > drop_max:
        drop_c = float(drop_max)
        drop_above = drop_c - fc_c
    if drop_max:
        why.append(("DROP", "Never past %d C on this roaster. %s" % (drop_max, machine.get("_drop_max_note") or ""),
                    "HOUSE"))
    steps.append((mmss(total), "DROP", 0, 100, "at %.0f C (FC %+.0f) / DTR %.0f %%" % (drop_c, drop_above, dtr)))

    heat_cfg = machine.get("heat", {"type": "percent"})
    air_cfg = machine.get("air", {"type": "percent"})
    rows = []
    for t, ev, ep, ap, note in steps:
        is_drop = ev == "DROP"
        rows.append({"time": t, "event": ev, "energy_pct": ep, "air_pct": ap,
                     "heat": "-" if is_drop else heat_to_native(ep, heat_cfg),
                     "air": "-" if is_drop else air_to_native(ap, air_cfg), "note": note})

    design = machine.get("design")
    if design == "fluid_bed":
        warn.append("FLUID BED (no drum): there is NO charge temperature - beans drop into running hot air. Use the "
                    "TIMES / DTR / drop targets and the HEAT% shape as a guide for your inlet/exhaust set-point curve; "
                    "keep fan high early to lift heavy wet beans, lower it as they dry.")
    elif design == "convection_recirc":
        warn.append("CONVECTION / RECIRCULATING (e.g. Loring): heat responds almost at once and air carries the heat - "
                    "make smaller, later burner steps and avoid big mid-roast fan changes. Charge offsets from drum "
                    "roasters do NOT transfer (DISPUTED).")
    elif design == "drum_conduction":
        warn.append("HEAVY CONDUCTION DRUM: heat changes show up late - make each cut one phase EARLIER than the table "
                    "(lead time not published; measure with a step test).")
    if machine.get("uncalibrated"):
        warn.append("Machine file '%s' is UNCALIBRATED (placeholder ranges). Fill in its real heat/air units, "
                    "capacity and base charge before trusting native values." % machine.get("name"))

    return {
        "bean": bean,
        "machine": machine.get("name"),
        "density_band": band,
        "charge": charge_txt,
        "charge_c": charge_value,
        "charge_offset_c": charge_offset,
        "blend": blend,
        "batch_fill_pct": round(fill) if fill else None,
        "targets": {
            "total": mmss(total), "yellowing": mmss(yellow_time), "first_crack": mmss(fc_time),
            "first_crack_c": fc_c, "development": mmss(dev_time), "dtr_pct": round(dtr, 1),
            "dtr_source": dtr_label, "drop_c": round(drop_c, 1), "drop_above_fc_c": round(drop_above, 1),
        },
        "steps": rows,
        "why": [{"topic": t, "text": x, "label": l} for t, x, l in why],
        "warnings": warn,
        "machine_note": machine.get("_note"),
        "reminder": "STARTING profile only. Roast, log (charge, TP, yellow, FC, drop, DTR, colour, ambient temp/RH), "
                    "cup, then adjust ONE thing at a time.",
    }


def print_plan(p):
    b = p["bean"]
    print("=" * 78)
    print("ROAST PLAN  %s" % (b.get("name") or ""))
    print("  %s | %s | density %s %s | moisture %s | %s | %s" % (
        b.get("origin", "-"), b.get("process", "washed"), b.get("density", "-"), b.get("density_method", ""),
        b.get("moisture", "-"), b.get("level", "medium").replace("_", "-"), b.get("use", "filter")))
    print("  Machine: %s   batch fill: %s" % (p["machine"],
                                             ("%s %%" % p["batch_fill_pct"]) if p["batch_fill_pct"] else "-"))
    print("-" * 78)
    t = p["targets"]
    print("CHARGE      %s" % p["charge"])
    print("TARGETS     yellow %s | FC %s at ~%.0f C | drop %s at %.0f C (FC %+.0f) | DTR %.0f %% | dev %s"
          % (t["yellowing"], t["first_crack"], t["first_crack_c"], t["total"], t["drop_c"],
             t["drop_above_fc_c"], t["dtr_pct"], t["development"]))
    print("            DTR source: %s" % t["dtr_source"])
    print("-" * 78)
    print("%-7s %-26s %6s %6s   %-14s %-8s %s" % ("TIME", "EVENT", "HEAT%", "AIR%", "HEAT (yours)", "AIR", "NOTE"))
    for r in p["steps"]:
        print("%-7s %-26s %6d %6d   %-14s %-8s %s" % (r["time"], r["event"], r["energy_pct"], r["air_pct"],
                                                    r["heat"], r["air"], r["note"]))
    print("-" * 78)
    print("WHY")
    for w in p["why"]:
        print("  [%s] %s  -- %s" % (w["topic"], w["text"], w["label"]))
    if p.get("machine_note"):
        print("MACHINE NOTES")
        print("  " + p["machine_note"])
    if p["warnings"]:
        print("WARNINGS")
        for w in p["warnings"]:
            print("  ! " + w)
    print(p["reminder"])
    print("=" * 78)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Jpresso roast-profile guideline engine")
    ap.add_argument("--input", help="bean JSON file (keys as the flags below, underscores)")
    ap.add_argument("--machine", default="jpresso_house")
    ap.add_argument("--name")
    ap.add_argument("--origin")
    ap.add_argument("--altitude", type=float)
    ap.add_argument("--process", choices=PROCESSES)
    ap.add_argument("--density", type=float, help="green density g/L")
    ap.add_argument("--density-method", choices=["sinar", "cylinder"])
    ap.add_argument("--moisture", type=float, help="moisture content %%")
    ap.add_argument("--water-activity", type=float)
    ap.add_argument("--level", choices=LEVELS)
    ap.add_argument("--use", choices=USES)
    ap.add_argument("--batch", type=float, help="batch size kg")
    ap.add_argument("--base-charge", type=float, help="override the machine's base charge C")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list-machines", action="store_true")
    a = ap.parse_args()

    if a.list_machines:
        print("\n".join(list_machines()))
        return

    bean = {}
    if a.input:
        with open(a.input, encoding="utf-8") as f:
            bean = json.load(f)
    cli = {"name": a.name, "origin": a.origin, "altitude": a.altitude, "process": a.process,
           "density": a.density, "density_method": a.density_method, "moisture": a.moisture,
           "water_activity": a.water_activity, "level": a.level, "use": a.use, "batch_kg": a.batch,
           "base_charge_c": a.base_charge}
    bean.update({k: v for k, v in cli.items() if v is not None})
    bean.setdefault("process", "washed")
    bean.setdefault("level", "medium")
    bean.setdefault("use", "filter")

    machine = load_machine(bean.get("machine") or a.machine)
    if a.base_charge:
        machine["base_charge_c"] = a.base_charge
    p = plan(bean, machine)
    if a.json:
        print(json.dumps(p, indent=1, ensure_ascii=False))
    else:
        print_plan(p)


if __name__ == "__main__":
    main()
