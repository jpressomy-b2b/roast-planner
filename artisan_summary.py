"""
artisan_summary.py - read every Artisan roast log (.alog) under artisan_logs/ and summarise Jpresso's real roasts.

    python -I artisan_summary.py                 # table + per-coffee averages -> artisan_logs/_summary.csv / _by_coffee.csv
    python -I artisan_summary.py --show 20       # also print the first 20 batches

Each .alog is a Python literal dict written by Artisan. We read it with ast.literal_eval (data only, never executed).
Artisan's own 'computed' block holds the event times/temps we need: CHARGE, TP, DRY (yellow), FCs, DROP, phase times, RoR.
Folder names tell the machine (e.g. a 1 kg Bideli folder) and the year.

Nothing here changes the planner. The numbers feed the house calibration only after Jason reviews them.
"""

import ast
import csv
import os
import re
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(HERE, "artisan_logs")


def mmss(s):
    if s is None:
        return ""
    s = int(round(s))
    return "%d:%02d" % (s // 60, s % 60)


# File names carry what Artisan's fields don't: "Antigua 3600-3090g, M, 130323 (HG).alog"
#   = coffee, green in - roasted out (g), roast level, date ddmmyy, (HG) = Has Garanti.
NAME_W = re.compile(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*g", re.I)
NAME_LVL = re.compile(r"(?:^|[,\s])(L|ML|M|MD|D)(?=[,\s]|$)")
LEVELS = {"L": "light", "ML": "medium_light", "M": "medium", "MD": "medium_dark", "D": "dark"}


def parse_name(filename):
    base = os.path.splitext(filename)[0]
    w = NAME_W.search(base)
    lv = NAME_LVL.search(base.replace("(HG)", ""))
    # coffee name = text before the first weight / comma / date
    name = re.split(r",|\s\d{2,}|\s\(|\s(?:L|ML|M|MD|D)(?=[,\s]|$)", base)[0].strip(" -_")
    return {
        "name": name or base,
        "w_in": float(w.group(1)) / 1000 if w else None,
        "w_out": float(w.group(2)) / 1000 if w else None,
        "level": LEVELS.get(lv.group(1)) if lv else "",
        "hg": "(HG)" in base.upper(),
    }


def machine_of(relpath, d, batch_kg, hg):
    """Has Garanti if marked (HG), in the O'Brien production folder, or batch > 1.2 kg (too big for the 1 kg Bideli);
    Bideli if Artisan says so or batch <= 1.2 kg. No weight anywhere -> 'unknown'."""
    rt = str(d.get("roastertype") or "").lower()
    if "bideli" in rt or "bideli" in relpath.lower():
        return "Bideli 1 kg"
    if hg or "o'brien" in relpath.lower():
        return "Has Garanti HSR 5"
    if batch_kg:
        return "Bideli 1 kg" if batch_kg <= 1.2 else "Has Garanti HSR 5"
    return "unknown"


def read_one(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    d = ast.literal_eval(raw)
    c = d.get("computed") or {}
    rel = os.path.relpath(path, LOGS)
    w = d.get("weight") or [0, 0, "g"]
    unit = (w[2] if len(w) > 2 else "g") or "g"
    k = 1000.0 if unit == "g" else 1.0
    w_in = (w[0] or 0) / k
    w_out = (w[1] or 0) / k
    nm = parse_name(os.path.basename(path))
    if nm["w_in"]:                      # the file name is what the roaster actually typed for this batch
        w_in, w_out = nm["w_in"], nm["w_out"] or 0
    fc_t, drop_t = c.get("FCs_time"), c.get("DROP_time") or c.get("totaltime")
    dtr = (drop_t - fc_t) / drop_t * 100 if fc_t and drop_t else None
    return {
        "file": rel,
        "folder": os.path.dirname(rel),
        "coffee": nm["name"],
        "level": nm["level"],
        "machine": machine_of(rel, d, nm["w_in"], nm["hg"]),
        "date": d.get("roastisodate") or d.get("roastdate", ""),
        "batch_kg": round(w_in, 2) if w_in else "",
        "loss_pct": round((w_in - w_out) / w_in * 100, 1) if w_in and w_out else "",
        "charge_bt": c.get("CHARGE_BT"), "charge_et": c.get("CHARGE_ET"),
        "tp_time": c.get("TP_time"), "tp_bt": c.get("TP_BT"),
        "yellow_time": c.get("DRY_time"), "yellow_bt": c.get("DRY_BT"),
        "fc_time": fc_t, "fc_bt": c.get("FCs_BT"),
        "drop_time": drop_t, "drop_bt": c.get("DROP_BT"),
        "dtr_pct": round(dtr, 1) if dtr is not None else "",
        "ror_dry": c.get("dry_phase_ror"), "ror_mid": c.get("mid_phase_ror"), "ror_finish": c.get("finish_phase_ror"),
        "met": c.get("MET"),
        "events_logged": len(d.get("specialevents") or []),
        "notes": (d.get("roastingnotes") or "").replace("\n", " ")[:120],
    }


def main():
    rows, bad = [], []
    for root, _, files in os.walk(LOGS):
        for f in files:
            if f.lower().endswith(".alog"):
                p = os.path.join(root, f)
                try:
                    rows.append(read_one(p))
                except Exception as e:      # one damaged file must not stop the rest
                    bad.append((os.path.relpath(p, LOGS), e.__class__.__name__))
    rows.sort(key=lambda r: (r["machine"], r["coffee"], str(r["date"])))
    if not rows:
        print("no .alog files under", LOGS)
        return 1

    cols = list(rows[0].keys())
    with open(os.path.join(LOGS, "_summary.csv"), "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=cols)
        wr.writeheader()
        wr.writerows(rows)

    # per machine + coffee averages (only batches that reached first crack and drop)
    groups = defaultdict(list)
    for r in rows:
        if r["fc_time"] and r["drop_time"]:
            groups[(r["machine"], r["coffee"], r["level"])].append(r)

    def avg(rs, k):
        v = [float(r[k]) for r in rs if r[k] not in (None, "")]
        return sum(v) / len(v) if v else None

    out = []
    for (m, cf, lv), rs in sorted(groups.items()):
        out.append({
            "machine": m, "coffee": cf, "level": lv, "batches": len(rs),
            "batch_kg": round(avg(rs, "batch_kg"), 1) if avg(rs, "batch_kg") else "",
            "charge_bt": round(avg(rs, "charge_bt")) if avg(rs, "charge_bt") else "",
            "tp": mmss(avg(rs, "tp_time")), "tp_bt": round(avg(rs, "tp_bt")) if avg(rs, "tp_bt") else "",
            "yellow": mmss(avg(rs, "yellow_time")), "yellow_bt": round(avg(rs, "yellow_bt")) if avg(rs, "yellow_bt") else "",
            "fc": mmss(avg(rs, "fc_time")), "fc_bt": round(avg(rs, "fc_bt")) if avg(rs, "fc_bt") else "",
            "drop": mmss(avg(rs, "drop_time")), "drop_bt": round(avg(rs, "drop_bt")) if avg(rs, "drop_bt") else "",
            "dtr_pct": round(avg(rs, "dtr_pct"), 1) if avg(rs, "dtr_pct") else "",
            "loss_pct": round(avg(rs, "loss_pct"), 1) if avg(rs, "loss_pct") else "",
        })
    with open(os.path.join(LOGS, "_by_coffee.csv"), "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=list(out[0].keys()))
        wr.writeheader()
        wr.writerows(out)

    print("batches read: %d  (damaged: %d)" % (len(rows), len(bad)))
    for b in bad:
        print("  damaged:", b[0], b[1])
    print("coffees with FC + drop: %d" % len(out))
    if "--show" in sys.argv:
        n = int(sys.argv[sys.argv.index("--show") + 1])
        for r in rows[:n]:
            print(r["machine"], "|", r["coffee"], "|", r["date"], "| FC", mmss(r["fc_time"]), r["fc_bt"], "| drop", mmss(r["drop_time"]), r["drop_bt"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
