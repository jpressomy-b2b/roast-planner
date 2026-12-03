"""
Jpresso Roast Planner - web app (Version 1, built 2026-11-30).

Wraps roast_planner.py (the same engine as the Claude skill `roast-profile`) in a small Flask app:
  GET  /               the simple roast guide (templates/quick.html)
  GET  /advanced       the full planner page (templates/index.html)
  GET  /api/machines   the machine library (machines/*.json) for the dropdown
  POST /api/plan       {bean: {...}, machine_id: "..."} or {bean: {...}, machine: {...custom...}} -> plan JSON

PUBLIC API (2026-12-01) for the Academy page jpressocoffee.com/academy/tools/roast-profile/ - always open,
CORS-limited to jpressocoffee.com, never behind ACCESS_KEY:
  GET  /api/public/machines   machine library (Pro dropdown)
  POST /api/public/plan       {bean, machine_id?, machine?, house_style?} + optional "Authorization: Bearer <token>"
       Free  = generic drum, heat/fan as % only, Academy starting ranges, no blend split, no own roaster.
       Pro   = (Supabase token whose account owns "roast-pro" in jpresso-checkout /tools/access - comes with any
               Academy tier) any machine or own roaster in native units, own charge, blends, Jpresso house style.

Private by default once deployed: set env ACCESS_KEY on Render, open the page once with ?key=<ACCESS_KEY>,
and a cookie keeps you signed in for 90 days. With no ACCESS_KEY set (local run) the page is open.

Run locally:  python app.py   ->  http://127.0.0.1:8790
"""

import ast
import hashlib
import hmac
import os
import re
import time
from collections import defaultdict, deque

import requests
from flask import Flask, abort, jsonify, render_template, request

import roast_planner as rp

app = Flask(__name__)

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
COOKIE_NAME = "rp_key"

# Public API settings
PUBLIC_ORIGINS = {"https://www.jpressocoffee.com", "https://jpressocoffee.com"} | {
    o.strip() for o in os.environ.get("EXTRA_ORIGINS", "").split(",") if o.strip()}
CHECKOUT_URL = os.environ.get("CHECKOUT_URL", "https://jpresso-checkout.onrender.com").rstrip("/")
PRO_TOOL = "roast-pro"
FREE_MACHINE = "generic_0_10"
PRIVATE_MACHINES = {"jpresso_house"}          # internal placeholder file, never offered on the public page
PUBLIC_IP_LIMIT, PUBLIC_IP_WINDOW = 120, 3600    # plans per IP per hour


# ---------------------------------------------------------------------------
# Private access (only when ACCESS_KEY is set)
# ---------------------------------------------------------------------------

def _key_ok(value):
    return bool(value) and hmac.compare_digest(str(value), ACCESS_KEY)


@app.before_request
def require_key():
    if not ACCESS_KEY or request.path == "/healthz" or request.path.startswith("/api/public/"):
        return None
    if _key_ok(request.args.get("key")) or _key_ok(request.cookies.get(COOKIE_NAME)):
        return None
    abort(403)


@app.after_request
def remember_key(resp):
    # First visit with ?key=... -> store it in a cookie so the link doesn't need the key again.
    if ACCESS_KEY and _key_ok(request.args.get("key")):
        resp.set_cookie(COOKIE_NAME, ACCESS_KEY, max_age=90 * 24 * 3600, httponly=True,
                        secure=request.is_secure, samesite="Lax")
    # The Academy page (another origin) may call the public API only.
    origin = request.headers.get("Origin", "")
    if request.path.startswith("/api/public/") and origin in PUBLIC_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Max-Age"] = "3600"
        resp.headers["Vary"] = "Origin"
    return resp


# ---------------------------------------------------------------------------
# Input cleaning - never pass raw request data straight into the engine
# ---------------------------------------------------------------------------

def _num(v, lo=None, hi=None):
    """Float or None. Out-of-range numbers are rejected (None), not clamped, so typos don't plan silently."""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if lo is not None and f < lo:
        return None
    if hi is not None and f > hi:
        return None
    return f


def _text(v, n=60):
    return str(v).strip()[:n] if v not in (None, "") else None


def clean_bean(raw):
    raw = raw or {}
    bean = {
        "name": _text(raw.get("name")),
        "origin": _text(raw.get("origin")),
        "altitude": _num(raw.get("altitude"), 0, 3500),
        "density": _num(raw.get("density"), 500, 900),
        "moisture": _num(raw.get("moisture"), 5, 16),
        "water_activity": _num(raw.get("water_activity"), 0.2, 0.9),
        "batch_kg": _num(raw.get("batch_kg"), 0.01, 500),
        "base_charge_c": _num(raw.get("base_charge_c"), 100, 300),
        "charge_c_fixed": _num(raw.get("charge_c_fixed"), 100, 300),
    }
    method = raw.get("density_method")
    bean["density_method"] = method if method in ("sinar", "cylinder") else None
    bean["process"] = raw.get("process") if raw.get("process") in rp.PROCESSES else "washed"
    bean["level"] = raw.get("level") if raw.get("level") in rp.LEVELS else "medium"
    bean["use"] = raw.get("use") if raw.get("use") in rp.USES else "filter"
    # Pre-roasted blend: up to 6 components, each with its own density (same method) and share of the batch.
    comps = []
    for c in (raw.get("components") or [])[:6]:
        if not isinstance(c, dict):
            continue
        d = _num(c.get("density"), 500, 900)
        pct = _num(c.get("pct"), 1, 100)
        if d and pct:
            comps.append({"name": _text(c.get("name"), 30), "density": d, "pct": pct})
    if len(comps) >= 2:
        bean["components"] = comps
    return {k: v for k, v in bean.items() if v is not None}


def clean_custom_machine(raw):
    """A roaster the user describes in the page's machine builder."""
    raw = raw or {}
    heat_raw = raw.get("heat") or {}
    air_raw = raw.get("air") or {}

    ht = heat_raw.get("type")
    if ht == "scale":
        heat = {"type": "scale", "min": _num(heat_raw.get("min"), 0, 1000) or 0,
                "max": _num(heat_raw.get("max"), 0.1, 1000) or 10,
                "step": _num(heat_raw.get("step"), 0.01, 100) or 0.5,
                "law": "pressure" if heat_raw.get("law") == "pressure" else "linear"}
    elif ht == "gas_pressure":
        unit = heat_raw.get("unit") if heat_raw.get("unit") in ("kPa", "mbar", "inWC", "psi", "bar") else "kPa"
        heat = {"type": "gas_pressure", "unit": unit,
                "p_max": _num(heat_raw.get("p_max"), 0.001, 1000),
                "p_min_flame": _num(heat_raw.get("p_min_flame"), 0, 1000) or 0}
    else:
        heat = {"type": "percent"}

    at = air_raw.get("type")
    if at in ("scale", "hz"):
        air = {"type": at, "min": _num(air_raw.get("min"), 0, 1000),
               "max": _num(air_raw.get("max"), 0.1, 1000),
               "step": _num(air_raw.get("step"), 0.01, 100) or 1}
        if air["min"] is None:
            air["min"] = 0
    else:
        air = {"type": "percent"}

    design = raw.get("design")
    machine = {
        "name": _text(raw.get("name")) or "My roaster",
        "uncalibrated": False,
        "fc_c": _num(raw.get("fc_c"), 150, 250) or 200,
        "capacity_kg": _num(raw.get("capacity_kg"), 0.01, 500),
        "nominal_batch_kg": _num(raw.get("nominal_batch_kg"), 0.01, 500),
        "base_charge_c": _num(raw.get("base_charge_c"), 100, 300),
        "heat": heat,
        "air": air,
        "_note": None,
    }
    if design in ("drum_conduction", "drum_hybrid", "convection_recirc", "fluid_bed", "infrared", "electric"):
        machine["design"] = design
    return machine


def machine_library():
    out = []
    for fn in sorted(os.listdir(rp.MACHINE_DIR)):
        if not fn.endswith(".json"):
            continue
        m = rp.load_machine(fn[:-5])
        out.append({
            "id": fn[:-5],
            "name": m.get("name", fn[:-5]),
            "design": m.get("design"),
            "uncalibrated": bool(m.get("uncalibrated")),
            "capacity_kg": m.get("capacity_kg"),
            "nominal_batch_kg": m.get("nominal_batch_kg"),
            "fc_c": m.get("fc_c"),
            "base_charge_c": m.get("base_charge_c"),
            "heat_type": (m.get("heat") or {}).get("type"),
            "air_type": (m.get("air") or {}).get("type"),
        })
    return out


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def quick():
    # Simple guide (tap origin / process / level -> profile, Fix my cup, My roaster). Built 2026-12-01.
    return render_template("quick.html")


@app.get("/advanced")
def index():
    # Full planner: every input, any machine, custom roaster builder, chart, WHY lines.
    return render_template("index.html")


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/api/machines")
def api_machines():
    return jsonify(machine_library())


@app.get("/api/house_sheet")
def api_house_sheet():
    # PRIVATE (behind ACCESS_KEY like every non-public route): Jason's printed house profile for a machine.
    mid = request.args.get("machine", "has_garanti_5kg_gas")
    if mid not in {m["id"] for m in machine_library()}:
        abort(404)
    sheet = rp.load_machine(mid).get("house_profile_washed")
    if not sheet:
        abort(404)
    return jsonify(sheet)


@app.post("/api/plan")
def api_plan():
    body = request.get_json(silent=True) or {}
    bean = clean_bean(body.get("bean"))

    if body.get("machine"):
        machine = clean_custom_machine(body["machine"])
    else:
        ids = {m["id"] for m in machine_library()}
        mid = body.get("machine_id")
        if mid not in ids:
            return jsonify({"error": "Unknown machine. Pick one from the list."}), 400
        machine = rp.load_machine(mid)
        machine.pop("_path", None)

    # A base charge typed on the form overrides the machine file for this plan only.
    if bean.get("base_charge_c"):
        machine["base_charge_c"] = bean["base_charge_c"]

    try:
        result = rp.plan(bean, machine)
    except (SystemExit, Exception) as e:   # the engine raises SystemExit on bad machine files
        return jsonify({"error": "Could not build a plan: %s" % e}), 400

    result["machine_design"] = machine.get("design")
    result["machine_uncalibrated"] = bool(machine.get("uncalibrated"))
    return jsonify(result)


# ---------------------------------------------------------------------------
# PUBLIC API (Academy page) - free + Pro
# ---------------------------------------------------------------------------

# Free / Academy starting ranges. Same drop-above-FC numbers the engine uses, but labelled as the
# Academy's teaching range instead of Jason's personal roaster notes.
ACADEMY_LEVELS = {
    "medium_light": {"drop_above_fc": (8, 10), "dtr": (15, 20),
                     "label": "ACADEMY GUIDE (starting range; DTR 15-20 % is a research range)"},
    "medium": {"drop_above_fc": (18, 22), "dtr": (18, 20), "label": "ACADEMY GUIDE (Jpresso Academy starting range)"},
    "medium_dark": {"drop_above_fc": (24, 28), "dtr": (25, 28), "label": "ACADEMY GUIDE (Jpresso Academy starting range)"},
}


def house_style(machine):
    """Pro preset: Jpresso's own Has Garanti numbers, moved to this machine's first-crack temperature."""
    fc = float(machine.get("fc_c") or 200)
    machine["house_levels"] = dict(ACADEMY_LEVELS)
    machine["house_levels"]["medium"] = {
        "drop_above_fc": (20, 24), "dtr": (18, 20),
        "label": "JPRESSO HOUSE STYLE (Has Garanti 5 kg gas drum: drop 220-224 C at FC ~200, DTR 18-20 %)"}
    machine["house_levels"]["medium_dark"] = {
        "drop_above_fc": (31, 31), "dtr": (25, 28),
        "label": "JPRESSO HOUSE STYLE (drop 231 C at FC ~200, Agtron ~57-58, DTR 25-28 %)"}
    machine["drop_max_c"] = round(fc + 31)
    machine["_drop_max_note"] = "Jpresso house style: past FC +31 C (Agtron ~57-58) the beans turn oily."
    machine["house_total_s"] = 840
    machine["_house_total_note"] = "Jpresso house style: a 14-minute roast on a 5 kg gas drum."
    return machine


_pro_cache = {}                       # sha256(token) -> (is_pro, time)
_public_hits = defaultdict(deque)     # ip -> request times


def _client_ip():
    return (request.headers.get("X-Forwarded-For", "") or request.remote_addr or "").split(",")[0].strip()


def _rate_limited():
    q = _public_hits[_client_ip()]
    now = time.time()
    while q and now - q[0] > PUBLIC_IP_WINDOW:
        q.popleft()
    if len(q) >= PUBLIC_IP_LIMIT:
        return True
    q.append(now)
    return False


def is_pro(auth_header):
    """True when the Supabase token's account owns roast-pro (asked of jpresso-checkout, cached 10 min)."""
    token = (auth_header or "").replace("Bearer ", "", 1).strip()
    if not token:
        return False
    key = hashlib.sha256(token.encode()).hexdigest()
    hit = _pro_cache.get(key)
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    try:
        r = requests.post(CHECKOUT_URL + "/tools/access", json={}, timeout=15,
                          headers={"Authorization": "Bearer " + token})
        ok = r.ok and PRO_TOOL in (r.json().get("tools") or [])
    except Exception as e:
        print("[PUBLIC] pro check failed: %s" % e)
        return hit[0] if hit else False   # checkout asleep / down: keep the last answer
    _pro_cache[key] = (ok, time.time())
    return ok


def _public_result(result, pro):
    """Trim what a visitor sees: free = % only and no machine notes."""
    result["pro"] = pro
    result["process"] = (result.get("bean") or {}).get("process")
    result["machine_design"] = None
    result["machine"] = (result.get("machine") or "").replace(" - Jpresso house roaster", "")
    result.pop("bean", None)
    result["warnings"] = [w for w in result.get("warnings") or [] if "UNCALIBRATED" not in w]
    if not pro:
        result["machine"] = "Any gas drum roaster (heat and fan as % of their range)"
        result["machine_note"] = None
        for s in result.get("steps") or []:
            s["heat"] = None
            s["air"] = None
    return result


# ---------------------------------------------------------------------------
# Pro: "My roast logs" - read the user's own Artisan .alog files and return their roaster's real numbers.
# Nothing is stored: the files are read in memory and only the medians go back to the browser.
# ---------------------------------------------------------------------------

ALOG_MAX_FILES = 40
ALOG_MAX_BYTES = 600 * 1024
_COMPUTED = re.compile(r"'computed'\s*:\s*(\{[^{}]*\})")


def read_alog_events(raw):
    """Only Artisan's flat 'computed' block is parsed (ast.literal_eval on that small dict, never the whole file):
    CHARGE / TP / DRY (yellow) / FCs / DROP times + bean temps. Returns None when the batch never reached FC + drop."""
    m = _COMPUTED.search(raw)
    if not m or len(m.group(1)) > 20000:
        return None
    try:
        c = ast.literal_eval(m.group(1))
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    num = lambda k: c.get(k) if isinstance(c.get(k), (int, float)) and c.get(k) > 0 else None
    fc_t, fc_c = num("FCs_time"), num("FCs_BT")
    drop_t = num("DROP_time") or num("totaltime")
    if not (fc_t and fc_c and drop_t and drop_t > fc_t):
        return None
    return {"charge_c": num("CHARGE_BT"), "tp_t": num("TP_time"), "tp_c": num("TP_BT"),
            "yellow_t": num("DRY_time"), "fc_t": fc_t, "fc_c": fc_c, "drop_t": drop_t, "drop_c": num("DROP_BT")}


def _median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def apply_calibration(machine, cal, keep_total=False):
    """Pro user's own numbers (from /api/public/calibrate, sent back by their browser) - each checked to a sane range."""
    if not isinstance(cal, dict):
        return
    def rng(k, lo, hi):
        try:
            v = float(cal.get(k))
        except (TypeError, ValueError):
            return None
        return v if lo <= v <= hi else None
    fc, yf, tot = rng("fc_c", 185, 215), rng("yellow_frac", 0.25, 0.6), rng("total_s", 360, 1200)
    n = int(rng("batches", 1, 10000) or 0)
    if fc:
        machine["fc_c"] = round(fc, 1)
    if yf:
        machine["house_yellow_frac"] = round(yf, 3)
        machine["_house_yellow_note"] = "From your own Artisan logs (%d batches)." % n
    if tot and not keep_total:
        machine["house_total_s"] = round(tot)
        machine["_house_total_note"] = "Median total of your own Artisan logs (%d batches)." % n


@app.route("/api/public/calibrate", methods=["POST", "OPTIONS"])
def public_calibrate():
    if request.method == "OPTIONS":
        return "", 204
    if _rate_limited():
        return jsonify({"error": "Too many requests from this connection. Try again in an hour."}), 429
    if not is_pro(request.headers.get("Authorization")):
        return jsonify({"error": "Reading your roast logs is a Pro feature."}), 403
    if (request.content_length or 0) > ALOG_MAX_FILES * ALOG_MAX_BYTES:
        return jsonify({"error": "Too much data: up to %d files at a time." % ALOG_MAX_FILES}), 413
    files = request.files.getlist("logs")[:ALOG_MAX_FILES]
    batches, skipped = [], []
    for f in files:
        name = os.path.basename(f.filename or "log")[:80]
        raw = f.read(ALOG_MAX_BYTES + 1)
        if not name.lower().endswith(".alog") or len(raw) > ALOG_MAX_BYTES:
            skipped.append(name)
            continue
        ev = read_alog_events(raw.decode("utf-8", errors="replace"))
        if ev:
            ev["name"] = name
            batches.append(ev)
        else:
            skipped.append(name)
    if not batches:
        return jsonify({"error": "No usable batches: each log needs first crack and drop marked in Artisan.",
                        "skipped": skipped}), 400
    med = lambda k: _median([b[k] for b in batches])
    yfs = [b["yellow_t"] / b["drop_t"] for b in batches if b.get("yellow_t")]
    dtrs = [(b["drop_t"] - b["fc_t"]) / b["drop_t"] * 100 for b in batches]
    out = {
        "batches": len(batches), "skipped": skipped,
        "fc_c": med("fc_c"), "fc_c_min": min(b["fc_c"] for b in batches), "fc_c_max": max(b["fc_c"] for b in batches),
        "charge_c": med("charge_c"), "tp_t": med("tp_t"), "tp_c": med("tp_c"),
        "yellow_frac": _median(yfs), "total_s": med("drop_t"), "fc_t": med("fc_t"),
        "drop_c": med("drop_c"), "dtr": _median(dtrs),
        "list": [{k: b.get(k) for k in ("name", "fc_t", "fc_c", "drop_t", "drop_c")} for b in batches],
    }
    return jsonify(out)


@app.route("/api/public/machines", methods=["GET", "OPTIONS"])
def public_machines():
    if request.method == "OPTIONS":
        return "", 204
    return jsonify([{"id": m["id"], "name": m["name"].replace(" - Jpresso house roaster", "").replace(" - Jpresso", ""), "design": m["design"]}
                    for m in machine_library() if m["id"] not in PRIVATE_MACHINES])


@app.route("/api/public/plan", methods=["POST", "OPTIONS"])
def public_plan():
    if request.method == "OPTIONS":
        return "", 204
    if _rate_limited():
        return jsonify({"error": "Too many plans from this connection. Try again in an hour."}), 429
    body = request.get_json(silent=True) or {}
    pro = is_pro(request.headers.get("Authorization"))
    bean = clean_bean(body.get("bean"))

    if pro:
        if body.get("machine"):
            machine = clean_custom_machine(body["machine"])
        elif body.get("machine_id") in {m["id"] for m in machine_library()} - PRIVATE_MACHINES:
            machine = rp.load_machine(body["machine_id"])
            machine.pop("_path", None)
        else:
            machine = rp.load_machine(FREE_MACHINE)
            machine.pop("_path", None)
        # Jason's own roaster notes never go out as they are: Academy ranges, or the named house-style preset.
        for k in ("house_levels", "drop_max_c", "_drop_max_note", "house_total_s", "_house_total_note", "house_profile_washed", "house_batches", "house_yellow_frac", "_house_yellow_note", "_fc_note", "house_total_by_level", "_plate", "_start_charge_note",
                  "charge_range", "_charge_range_note", "max_batch_kg", "_max_batch_note"):
            machine.pop(k, None)
        if isinstance(machine.get("heat"), dict):          # Jason's panel notes / his usual start pressure
            for k in ("_owner_panel", "owner_start_kpa"):
                machine["heat"].pop(k, None)
        machine["house_levels"] = dict(ACADEMY_LEVELS)
        if body.get("house_style"):
            house_style(machine)
        apply_calibration(machine, body.get("calibration"), keep_total=bool(body.get("house_style")))
        if bean.get("base_charge_c"):
            machine["base_charge_c"] = bean["base_charge_c"]
    else:
        machine = rp.load_machine(FREE_MACHINE)
        machine.pop("_path", None)
        machine["house_levels"] = dict(ACADEMY_LEVELS)
        for k in ("components", "base_charge_c", "batch_kg", "charge_c_fixed"):
            bean.pop(k, None)

    try:
        result = rp.plan(bean, machine)
    except (SystemExit, Exception) as e:
        return jsonify({"error": "Could not build a plan: %s" % e}), 400
    return jsonify(_public_result(result, pro))


if __name__ == "__main__":
    # HOST=100.x.x.x (this PC's Tailscale address) lets your other devices on Tailscale open it privately.
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 8790)), debug=False)
