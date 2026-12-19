"""
Gully / rewind-yarn tracking.

Background (generic to any mill, driven entirely by the mapping and [gully] config):
  A sized beam comes back from the sizer with some yarn still on the returned baby cones - the "gully". The ERP
  records that gully weight on the sized-beam receipt (it is the per-set `gullay_kg` the sizer ledger already uses),
  but it does NOT record what happens next: the mill rewinds the gully and re-uses it. For some yarns the rewound
  gully goes back to SIZING as a small lot in the next set; for others it is used as WEFT on the looms. The ERP
  never separates that rewound yarn from fresh yarn, so the gully quietly goes untraced.

Two owner-facing views are built from the ERP sized-set records plus a few owner-entered, dated figures that live
only in Smart Layer (never written back to the ERP), both counting from [gully].start_date:

  GULLY BOOK - one row per sized set: the gully the sizer returned (ERP kg, net of the empty cones/tubes), the
    rewound yarn the owner recovered (owner-entered, dated, several entries per set summed), a Done tick, the
    rewind loss (shown once a set is Done = net - rewound) and what is still pending to rewind (net - rewound).
    Per yarn it rolls up to received / rewound / used / in stock / pending / loss%. "Used" is where the rewound
    yarn went: for a sizing-route yarn it auto-matches the rewound lots re-sent to sizing (reuse rewind_lines);
    for a weft-route yarn the owner enters the kg + date (+ optional loom) it was woven as weft.

  SET YIELD - per set, the theoretical vs recorded warp length, from the cone count and the real yarn count:
    cone length m = actual_count x 768.1 (840 yd/lb in m) x cone_lb (= bag_lb / cones_per_bag); total length =
    cones x cone length; full length/end = total / ends; cone used % = (yarn sent - net gully) / yarn sent;
    actual warp length/end = full length/end x cone used %, compared to the ERP set_length_m (warp length/end for
    the whole set) as a "warping/sizing difference %". Weaving shrinkage = 1 - woven / beam set length over the
    set's FINISHED beams (deduped to the beam instance of THAT set, panel-aware), "running" until all are off.

Nothing here is mill-specific: the yarn labels, the move_type values, the route, the real counts, the bag/cone
weights and the start date all come from config / the mapping. This module does NOT touch the contract-closing code.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .. import manual
from ..reports import Report
from ..dates import dmy, dmy_time

LB_PER_KG = 1.0 / 0.45359237            # 2.2046 lb per kg
M_PER_LB_NE1 = 768.1                    # one lb of Ne-1 yarn = 840 yards = 768.1 m (length per lb = count x this)


# ---- small helpers ---------------------------------------------------------------------------

def _norm(s):
    return " ".join(str(s or "").strip().upper().split())


def _has_column(con, table, col):
    try:
        return any(r[1] == col for r in con.execute(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def _f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def rewound_net(gross, cones=0, cone_g=0, bags=0, bag_g=0):
    """Net rewound yarn from a GROSS weigh-in, less the tare: the rewind cones and the polythene bags.
        net = gross - cones x cone_g/1000 - bags x bag_g/1000   (grams -> kg)
    cones = bags = 0 gives net = gross (a plain net-kg entry). Only the net is used in the Gully Book."""
    return round(_f(gross) - _f(cones) * _f(cone_g) / 1000.0 - _f(bags) * _f(bag_g) / 1000.0, 2)


def route_for(gcfg, yarn_label):
    """The reuse route for a yarn: "sizing" or "weft". reuse_to maps a yarn label -> route; "default" is the
    fallback. Matched case-insensitively, exact first, then as a substring either way, so "30/1 PC" in config
    matches a yarn named "30/1 PC CARDED"."""
    reuse = {_norm(k): str(v).strip().lower() for k, v in (gcfg.get("reuse_to") or {}).items() if k != "default"}
    default = str((gcfg.get("reuse_to") or {}).get("default", "weft")).strip().lower()
    y = _norm(yarn_label)
    if y in reuse:
        return reuse[y]
    for k, v in reuse.items():
        if k and (k in y or y in k):
            return v
    return default or "weft"


def cone_kg(gcfg, yarn_label, cone_pbag=None):
    """Weight of one cone (kg), for an opening the owner enters as bags + cones. cone kg = bag_kg / cones-per-bag;
    cones-per-bag comes from [gully].cone_pbag per yarn, else the value passed from the yarn stock."""
    bag_kg = bag_kg_for(gcfg, yarn_label)
    per = (gcfg.get("cone_pbag") or {})
    cpb = None
    yk = _norm(yarn_label)
    for k, v in per.items():
        if _norm(k) == yk or _norm(k) in yk or yk in _norm(k):
            cpb = v
            break
    if cpb is None:
        cpb = cone_pbag
    try:
        cpb = float(cpb)
    except (TypeError, ValueError):
        cpb = 0
    return (bag_kg / cpb) if cpb else 0.0


def _per_yarn(mapping, yarn_label, default):
    """Look up a per-yarn config value (exact, then substring either way), else the default."""
    yk = _norm(yarn_label)
    for k, v in (mapping or {}).items():
        if _norm(k) == yk or _norm(k) in yk or yk in _norm(k):
            return v
    return default


def bag_kg_for(gcfg, yarn_label):
    """Weight of one bag (kg) for a yarn: [gully].bag_kg_by_yarn per yarn, else the scalar bag_kg (100 lb). Some
    yarns (e.g. 120/1 viscose) come in 50 lb bags, so a flat 45.36 would mis-flag them as under-weight."""
    default = gcfg.get("bag_kg", 45.359237)
    try:
        return float(_per_yarn(gcfg.get("bag_kg_by_yarn"), yarn_label, default) or default)
    except (TypeError, ValueError):
        return 45.359237


def cone_weight(gcfg, yarn_label):
    """Weight (kg) of one empty gully cone/tube for this yarn - subtracted from the gully weight to leave the net
    rewind yarn (the gully weight the sizer books includes the tubes)."""
    try:
        return float(_per_yarn(gcfg.get("cone_weight_by_yarn"), yarn_label, gcfg.get("cone_weight_kg", 0.060)) or 0)
    except (TypeError, ValueError):
        return 0.060


def _contract_yarn(con, gcfg):
    """{contract_no: yarn_label} - the dominant yarn on a contract's sizing / receipt movements, so a set's gully
    (which carries only a contract) can be attributed to a yarn. Falls back to the contract's warp count."""
    types = set(gcfg.get("to_sizing_types") or []) | set(gcfg.get("party_receipt_types") or [])
    out, best = {}, {}
    if types:
        q = "SELECT contract_no, yarn_name, SUM(COALESCE(kg,0)) FROM yarn_movements WHERE move_type IN (%s) " \
            "AND contract_no IS NOT NULL GROUP BY contract_no, yarn_name" % ",".join("?" * len(types))
        for cno, yname, kg in con.execute(q, tuple(types)):
            c = str(cno)
            if yname and (c not in best or (kg or 0) > best[c]):
                best[c], out[c] = (kg or 0), yname
    # warp-count fallback for contracts with no sizing/receipt line
    try:
        for cno, warp in con.execute("SELECT contract_no, COALESCE(warp_yarn, warp_count) FROM contracts"):
            out.setdefault(str(cno), warp)
    except Exception:
        pass
    return out


# ---- per-set: slip gully vs the gully weighed at the gate ------------------------------------

def gully_sets(con, cfg, as_of=None):
    """Per sized set: the slip gully (ERP `gullay_kg`) vs the owner's 'gully weighed at gate', and the difference.
    The owner suspects the sizer's slip gully is overstated; this shows it set by set and in total."""
    as_of = as_of or date.today()
    gcfg = cfg["gully"]
    cmap = _contract_yarn(con, gcfg)
    manset = manual.latest(con, "gully_set")         # {set_no: {"gate_kg": kg, "cones": gate cross-check count, ...}}
    rows, t_slip, t_gate, t_net = [], 0.0, 0.0, 0.0
    for sno, sdate, cno, slip, bags, cpb, loose in con.execute(
            "SELECT set_no, set_date, contract_no, COALESCE(gullay_kg,0), COALESCE(bags,0), "
            "COALESCE(cones_per_bag,0), COALESCE(loose_cones,0) FROM sized_sets "
            "WHERE set_date <= ? ORDER BY set_date, set_no", (as_of.isoformat(),)):
        slip = float(slip or 0)
        yarn = cmap.get(str(cno))
        m = manset.get(str(sno), {}) or {}
        g = m.get("gate_kg")
        g = (float(g) if g is not None else None)
        # the gully-cone (tube) count comes from the set record itself: bags x cones/bag + loose cones
        cones = float(bags or 0) * float(cpb or 0) + float(loose or 0)
        if not cones:                                                       # old sets with no cone detail: per-yarn fallback
            fb = _per_yarn(gcfg.get("default_gully_cones"), yarn, None)
            cones = (float(fb) if fb not in (None, "") else 0.0)
        gate_cones = m.get("cones")                                         # the gate app's count, kept only as a cross-check
        gate_cones = (float(gate_cones) if gate_cones not in (None, "") else None)
        cw = cone_weight(gcfg, yarn)
        tube = cones * cw
        net = max(0.0, (g if g is not None else slip) - tube)              # net rewind yarn, off the gate weight if weighed
        rows.append({"set_no": sno, "set_date": sdate, "contract": cno, "yarn": yarn,
                     "slip_kg": round(slip, 1), "gate_kg": (round(g, 1) if g is not None else None),
                     "cones": round(cones), "gate_cones": (round(gate_cones) if gate_cones is not None else None),
                     "cones_diff": (round(cones - gate_cones) if gate_cones is not None else None),
                     "tube_kg": round(tube, 1), "net_kg": round(net, 1),
                     "difference": (round(slip - g, 1) if g is not None else None)})
        t_slip += slip
        t_net += net
        if g is not None:
            t_gate += g
    weighed = [r for r in rows if r["gate_kg"] is not None]
    return {"date": as_of.isoformat(), "rows": rows,
            "total_slip_kg": round(t_slip), "total_gate_kg": round(t_gate), "total_net_kg": round(t_net),
            "total_difference_kg": (round(sum(r["difference"] for r in weighed)) if weighed else None),
            "weighed_sets": len(weighed), "sets": len(rows)}


def yarn_weight_flags(con, cfg, as_of=None):
    """Data-quality check on the yarn ledger: receipts/movements whose weight is clearly wrong, because they throw
    the gully (and every yarn) balance off. Two kinds: (a) bags entered but the ERP weight is 0 / missing; (b) the
    weight per bag is far from one bag (kg / (bags x bag_kg) outside the band), e.g. a kg typed in the bags box.

    The check runs on the ERP's OWN entered weight (raw_kg) where the mapping carries it, because the mapping's `kg`
    may already substitute bags x a standard bag weight for a missing/implausible ERP weight (which would hide the
    very rows we want to flag). Where raw_kg is not mapped, it falls back to kg."""
    as_of = as_of or date.today()
    gcfg = cfg["gully"]
    lo = float(gcfg.get("weight_ratio_low", 0.5) or 0.5)
    hi = float(gcfg.get("weight_ratio_high", 2.0) or 2.0)
    # Use the ERP's own weight where the row has it; fall back to kg for rows (or mappings) without raw_kg, so a
    # row with a genuinely-0 ERP weight is flagged while a plausible substituted kg is not falsely flagged.
    wcol = "COALESCE(raw_kg, kg)" if _has_column(con, "yarn_movements", "raw_kg") else "kg"
    gcol = "gatepass_no" if _has_column(con, "yarn_movements", "gatepass_no") else "doc_no"
    rows = []
    for md, doc, gp, mt, yname, cno, bags, w in con.execute(
            "SELECT move_date, doc_no, " + gcol + ", move_type, yarn_name, contract_no, COALESCE(bags,0), " + wcol +
            " FROM yarn_movements WHERE move_date <= ? AND COALESCE(bags,0) > 0", (as_of.isoformat(),)):
        bags = float(bags or 0)
        bag_kg = bag_kg_for(gcfg, yname)                 # per-yarn bag weight (50 lb bags etc.)
        k = (float(w) if w is not None else None)
        base = {"date": md, "doc_no": doc, "gatepass_no": gp, "move_type": mt, "yarn": yname, "contract": cno,
                "bags": round(bags)}
        if k is None or k == 0:
            rows.append({**base, "kg": (round(k) if k is not None else None), "issue": "weight missing", "ratio": None})
            continue
        ratio = k / (bags * bag_kg) if bags and bag_kg else None
        if ratio is not None and (ratio < lo or ratio > hi):
            rows.append({**base, "kg": round(k),
                         "issue": ("weight too low" if ratio < lo else "weight too high"), "ratio": round(ratio, 2)})
    rows.sort(key=lambda r: str(r["date"]), reverse=True)
    return {"date": as_of.isoformat(), "rows": rows, "count": len(rows)}


# ---- movements and the rewound-vs-fresh decision ---------------------------------------------

def _movements(con, types, upto):
    if not types:
        return []
    gcol = "gatepass_no" if _has_column(con, "yarn_movements", "gatepass_no") else "doc_no"
    q = "SELECT move_date, doc_no, " + gcol + ", yarn_name, contract_no, COALESCE(kg,0), COALESCE(bags,0) " \
        "FROM yarn_movements WHERE move_type IN (%s) AND move_date <= ? ORDER BY move_date, doc_no" % ",".join("?" * len(types))
    out = []
    for md, doc, gp, yname, cno, kg, bags in con.execute(q, tuple(types) + (upto.isoformat(),)):
        out.append({"date": md, "doc_no": doc, "gatepass_no": gp, "yarn": yname, "contract": cno,
                    "kg": float(kg or 0), "bags": float(bags or 0)})
    return out


def _line_key(line):
    """A stable id for a movement line: date + doc + yarn. Doc numbers repeat across dates/years, so keying an
    owner's rewound/fresh tick by doc_no alone would flip other lines that share the number."""
    return f"{str(line['date'])[:10]}|{line.get('doc_no')}|{_norm(line.get('yarn'))}"


def _as_date(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


def _auto_rewound(line, receipts, match_days, tol_pct):
    """A to-sizing line is FRESH (not rewound) when it matches a fresh party receipt of the same yarn within the
    window and weight tolerance - i.e. the mill just forwarded fresh party yarn to the sizer. Otherwise it is
    rewound gully going back to sizing."""
    try:
        d = date.fromisoformat(str(line["date"])[:10])
    except ValueError:
        return True
    y = _norm(line["yarn"])
    kg = line["kg"]
    lo, hi = kg * (1 - tol_pct / 100.0), kg * (1 + tol_pct / 100.0)
    for r in receipts:
        if _norm(r["yarn"]) != y:
            continue
        try:
            rd = date.fromisoformat(str(r["date"])[:10])
        except ValueError:
            continue
        if abs((rd - d).days) <= match_days and lo <= r["kg"] <= hi:
            return False
    return True


def rewind_lines(con, cfg, as_of=None):
    """The movement lines the owner can tick: to-sizing lines (for sizing-route yarns, auto-flagged rewound vs
    fresh) and weft-issue lines (for weft-route yarns, owner-marked). Each carries the auto flag and the owner's
    override (manual scope 'gully_line', field 'rewound', 1/0), with the override winning."""
    as_of = as_of or date.today()
    gcfg = cfg["gully"]
    if not gcfg.get("track_reuse", True):
        return []                                    # reuse tracking off: no sizing auto-match / weft line ticking
    md, tol = int(gcfg.get("match_days", 3) or 0), float(gcfg.get("match_tolerance_pct", 1.0) or 0)
    receipts = _movements(con, gcfg.get("party_receipt_types") or [], as_of)
    override = manual.latest(con, "gully_line")      # {line_id (date|doc|yarn): {"rewound": 1/0}}
    out = []
    for line in _movements(con, gcfg.get("to_sizing_types") or [], as_of):
        if route_for(gcfg, line["yarn"]) != "sizing":
            continue
        lid = _line_key(line)
        auto = _auto_rewound(line, receipts, md, tol)
        ov = (override.get(lid, {}) or {}).get("rewound")
        rewound = (bool(ov) if ov is not None else auto)
        out.append({**line, "line_id": lid, "kind": "to_sizing", "auto_rewound": auto,
                    "owner_set": (None if ov is None else bool(ov)), "rewound": rewound})
    for line in _movements(con, gcfg.get("weft_issue_types") or [], as_of):
        if route_for(gcfg, line["yarn"]) != "weft":
            continue
        lid = _line_key(line)
        ov = (override.get(lid, {}) or {}).get("rewound")
        rewound = (bool(ov) if ov is not None else False)   # weft lines default fresh until the owner marks them
        out.append({**line, "line_id": lid, "kind": "weft", "auto_rewound": False,
                    "owner_set": (None if ov is None else bool(ov)), "rewound": rewound})
    return out


# ---- the Gully Book and Set Yield ------------------------------------------------------------

def _start_date(gcfg):
    """[gully].start_date (ISO) - the Gully Book counts only sets on or after it. Blank = all sets."""
    s = gcfg.get("start_date")
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except (ValueError, TypeError):
        return None


def _set_yield_start(gcfg):
    """Set Yield's start date. [gully].set_yield_start_date when the KEY is present - an empty string "" means all
    sets (no date filter) - else fall back to [gully].start_date. This lets a mill run the Gully Book from a date
    while Set Yield keeps its full history (Dost: set_yield_start_date = "", start_date = "2026-10-01")."""
    if "set_yield_start_date" in gcfg:
        s = gcfg.get("set_yield_start_date")
        try:
            return date.fromisoformat(str(s)[:10]) if s else None
        except (ValueError, TypeError):
            return None
    return _start_date(gcfg)


def _count_from_label(label):
    """The nominal count parsed from a yarn label when the owner has not mapped an actual count. '30/1 PC' -> 30,
    '2/40 PC' (2-ply of 40s) -> 40, '120/1 VISCOSE' -> 120, '30s' -> 30. A BARE code/number (e.g. a yarn id like
    '109' or '4') is NOT a count - it returns None so Set Yield shows "count not set" rather than a wrong length."""
    s = str(label or "").upper()
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", s)   # a count/ply spec: "30/1", "2/40"
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        return b if a <= 4 else a                                # "2/40" -> singles count 40; "30/1" -> 30
    m = re.search(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*S\b", s)     # "30S", "40 S"
    if m:
        return float(m.group(1))
    return None                                                  # a bare code is not a count -> "count not set"


def actual_count_for(gcfg, yarn_label):
    """The REAL (actual) count for a yarn: the [gully].actual_count map (owner-measured, e.g. a '30/1 PC' that runs
    31), matched normalised exact-then-substring; else the count parsed from the label."""
    v = _per_yarn(gcfg.get("actual_count"), yarn_label, None)
    try:
        if v not in (None, ""):
            return float(v)
    except (TypeError, ValueError):
        pass
    return _count_from_label(yarn_label)


def _cone_pbag(gcfg, yarn_label):
    """[gully].cone_pbag fallback cones-per-bag for a yarn (used only when the set record has no cones_per_bag)."""
    v = _per_yarn(gcfg.get("cone_pbag"), yarn_label, None)
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _ledger(con, scope):
    """An owner dated-entry ledger kept in manual_inputs under keys '{set_no}|{seq}', each with fields kg, on (a
    date ordinal) and optionally loom. Returns {set_no: [ {seq, kg, on (iso), loom} ]}, skipping voided entries."""
    out = {}
    for key, flds in manual.latest(con, scope).items():
        if float(flds.get("void") or 0):
            continue
        kg = flds.get("kg")
        if kg in (None, ""):
            continue
        set_no, _, seq = str(key).partition("|")
        on = flds.get("on")
        try:
            on_iso = date.fromordinal(int(on)).isoformat() if on not in (None, "") else None
        except (TypeError, ValueError, OverflowError):
            on_iso = None
        loom = flds.get("loom")
        try:
            loom = int(loom) if loom not in (None, "") else None
        except (TypeError, ValueError):
            loom = None
        entry = {"seq": seq, "kg": float(kg), "on": on_iso, "loom": loom}
        for f in ("gross", "cones", "cone_g", "bags", "bag_g"):   # a gross/tare rewound entry carries its breakdown
            v = flds.get(f)
            if v not in (None, ""):
                try:
                    entry[f] = float(v)
                except (TypeError, ValueError):
                    pass
        out.setdefault(set_no, []).append(entry)
    for v in out.values():
        v.sort(key=lambda e: (e["on"] or "", e["seq"]))
    return out


def gully_book(con, cfg, as_of=None):
    """One row per sized set from [gully].start_date, tracked SET-WISE: the gully the sizer returned (net of the empty
    cones), the owner's rewound yarn and rewind waste (each dated entries summed), a Done tick, what is unaccounted
    (net - rewound - waste) and the waste %. Rolled up per yarn. Owner figures live only in Smart Layer."""
    as_of = as_of or date.today()
    gcfg = cfg["gully"]
    start = _start_date(gcfg)
    sets = gully_sets(con, cfg, as_of)                       # per-set gross/net/cones/yarn (net = gully less tubes)
    rw = _ledger(con, "gully_rw")                            # owner rewound kg per set (dated)
    ws = _ledger(con, "gully_waste")                         # owner rewind waste kg per set (dated)
    done_m = manual.latest(con, "gully_set", "done")         # {set_no: {"done": 1/0}}

    rows = []
    for r in sets["rows"]:
        d = _as_date(r["set_date"])
        if start and d and d < start:
            continue
        sno, y = str(r["set_no"]), r["yarn"]
        net = r["net_kg"]
        rwl, wsl = rw.get(sno, []), ws.get(sno, [])
        rewound = round(sum(e["kg"] for e in rwl), 1)
        waste = round(sum(e["kg"] for e in wsl), 1)
        done = bool(float((done_m.get(sno, {}) or {}).get("done") or 0))
        unaccounted = round(net - rewound - waste, 1)
        waste_pct = round(100.0 * waste / net, 1) if net else None
        rows.append({"set_no": r["set_no"], "set_date": r["set_date"], "contract": r["contract"], "yarn": y,
                     "route": route_for(gcfg, y), "slip_kg": r["slip_kg"], "gate_kg": r["gate_kg"],
                     "cones": r["cones"], "tube_kg": r["tube_kg"], "net_kg": net,
                     "rewound_kg": rewound, "rewound_entries": rwl,
                     "waste_kg": waste, "waste_entries": wsl,
                     "done": done, "unaccounted_kg": unaccounted, "waste_pct": waste_pct})

    # per-yarn roll-up (set-wise totals)
    yt = {}
    for row in rows:
        y = _norm(row["yarn"])
        d = yt.setdefault(y, {"yarn": row["yarn"] or y, "net": 0.0, "rewound": 0.0, "waste": 0.0,
                              "unaccounted": 0.0, "sets": 0})
        d["net"] += row["net_kg"]
        d["rewound"] += row["rewound_kg"]
        d["waste"] += row["waste_kg"]
        d["unaccounted"] += row["unaccounted_kg"]
        d["sets"] += 1
    yarns = []
    for y, d in yt.items():
        yarns.append({"yarn": d["yarn"], "net_kg": round(d["net"]), "rewound_kg": round(d["rewound"]),
                      "waste_kg": round(d["waste"]), "unaccounted_kg": round(d["unaccounted"]), "sets": d["sets"],
                      "waste_pct": (round(100.0 * d["waste"] / d["net"], 1) if d["net"] else None)})
    yarns.sort(key=lambda d: -d["net_kg"])
    rows.sort(key=lambda r: (str(r["set_date"]), str(r["set_no"])))
    tot = {"net": round(sum(r["net_kg"] for r in rows)), "rewound": round(sum(r["rewound_kg"] for r in rows)),
           "waste": round(sum(r["waste_kg"] for r in rows)),
           "unaccounted": round(sum(r["unaccounted_kg"] for r in rows))}
    return {"date": as_of.isoformat(), "start": (start.isoformat() if start else None),
            "track_reuse": bool(gcfg.get("track_reuse", True)),
            "rewind_cone_g": _f(gcfg.get("rewind_cone_g", 65)) or 65, "rewind_bag_g": _f(gcfg.get("rewind_bag_g", 0)),
            "rows": rows, "yarns": yarns, "totals": tot}


# ---- Set Yield: theoretical warp length vs the ERP, and weaving shrinkage ---------------------

_MAX_PANELS = 12            # sane cap when inferring a beam's panel count from its woven/length ratio


def _set_weaving(con, cfg):
    """Per set: woven metres and weaving shrinkage from the set's beams, deduped to the beam instance of THAT set
    (a beam number is re-used across sets) by keying on (beam, set) and merging the beams snapshot with the beam
    movements - so a finished beam that has left the snapshot (its row now carries a later set) is still counted.
    Shrinkage = 1 - SUM(woven / panels) / SUM(set length) over the FINISHED beams; running until all are off."""
    length, wov, panels, fin, setof, beamno = {}, {}, {}, {}, {}, {}
    pvocab = set()             # panel counts (>=2) actually seen in the data - the mill's real panel vocabulary

    def k(beam, sno):
        key = (_norm(beam), _norm(sno))
        setof.setdefault(key, sno)
        beamno[key] = beam
        return key

    try:
        for beam, sno, st, ln, wv, bw in con.execute(
                "SELECT beam_no, set_no, status, COALESCE(set_length_m,0), COALESCE(woven_m,0), bwidth "
                "FROM beams WHERE set_no IS NOT NULL AND set_no <> ''"):
            key = k(beam, sno)
            length[key] = max(length.get(key, 0), ln or 0)
            wov[key] = max(wov.get(key, 0), wv or 0)
            panels[key] = (float(bw) if bw else 1)
            if bw and float(bw) >= 2:
                pvocab.add(int(round(float(bw))))
            fin[key] = st not in ("on_loom", "sized_waiting")
    except Exception:
        pass
    try:
        for beam, sno, mt, ln, wv, bw in con.execute(
                "SELECT beam_no, set_no, move_type, COALESCE(length_m,0), COALESCE(woven_m,0), bwidth "
                "FROM beam_movements WHERE set_no IS NOT NULL AND set_no <> ''"):
            key = k(beam, sno)
            if mt == "sized_received":
                length[key] = max(length.get(key, 0), ln or 0)
            if (wv or 0) > 0:
                wov[key] = max(wov.get(key, 0), wv or 0)
            if bw not in (None, "") and float(bw) > (panels.get(key) or 0):
                panels[key] = float(bw)                 # the production record's panel count wins (wybeams' is often 1)
            if bw not in (None, "") and float(bw) >= 2:
                pvocab.add(int(round(float(bw))))
            if mt in ("from_loom_finished", "from_loom_cut"):
                fin[key] = True
    except Exception:
        pass

    agg = {}
    for key in set(length) | set(wov):
        sno = setof.get(key)
        if sno is None:
            continue
        d = agg.setdefault(_norm(sno), {"set_no": sno, "n": 0, "n_off": 0, "n_used": 0, "num": 0.0, "den": 0.0,
                                        "woven": 0.0})
        d["n"] += 1
        d["woven"] += wov.get(key, 0)
        if fin.get(key):
            d["n_off"] += 1                             # off the loom (finished / cut)
            p = panels.get(key, 1) or 1
            wvk = wov.get(key, 0)
            lnk = length.get(key, 0)
            warp_equiv = (wvk / p) if p else 0
            # A finished beam counts toward shrinkage only when its panels look right: warp-equivalent woven must not
            # exceed the warp length by more than ~10% (shrinkage makes woven < warp). wybeams often stores 1 panel
            # for a 3-panel beam, so warp_equiv comes out ~3x the length. When the production BWIDTH did not reach
            # beam_movements, INFER the panels from the woven/length ratio (each panel weaves just under the warp
            # length) instead of discarding the beam and printing "panels?".
            if lnk > 0 and warp_equiv > lnk * 1.10:
                guess = max(1, min(_MAX_PANELS, int(round(wvk / lnk))))
                pp = (wvk / guess / lnk) if guess else 0        # per-panel woven/length (= 1 - shrinkage) at the guess
                # accept the inferred count only if the mill actually runs that many panels (pvocab, e.g. Dost's 1/3);
                # with no panel vocabulary in the data, fall back to a tight shrinkage band so a genuine multi-panel
                # beam still resolves but real over-production on a 1-panel beam (odd ratio) stays "panels?".
                ok = (guess in pvocab) if pvocab else (0.85 <= pp <= 1.05)
                if guess > p and ok and (wvk / guess) <= lnk * 1.10:
                    p, warp_equiv = guess, wvk / guess
            if lnk > 0 and warp_equiv <= lnk * 1.10:
                d["n_used"] += 1
                d["num"] += warp_equiv
                d["den"] += lnk
                d.setdefault("ratios", []).append((beamno.get(key), warp_equiv / lnk))
    out = {}
    for sn, d in agg.items():
        running = d["n"] == 0 or d["n_off"] < d["n"]    # still running until every beam is off the loom
        shrink = (100.0 * (1 - d["num"] / d["den"])) if d["den"] else None
        # name a beam that wove far less of its warp than the rest of the set (it drags the set's shrinkage up)
        low_beam, ratios = None, [r for r in d.get("ratios", []) if r[0] and r[1] is not None]
        if len(ratios) >= 2:
            rs = sorted(ratios, key=lambda x: x[1])
            if rs[0][1] < 0.85 * rs[-1][1]:
                low_beam = rs[0][0]
        out[sn] = {"running": running, "assumed": (d["n_off"] > 0 and d["n_used"] < d["n_off"]),
                   "n": d["n"], "n_fin": d["n_off"], "n_used": d["n_used"], "woven": round(d["woven"]),
                   "beam_len": round(d["den"]), "shrink_pct": (round(shrink, 1) if shrink is not None else None),
                   "low_beam": low_beam}
    return out


def set_yield(con, cfg, as_of=None):
    """Per sized set from [gully].set_yield_start_date (falls back to start_date; "" = all history): the theoretical
    warp length from the cone count and the real yarn count, the cone-used %, the actual warp length/end vs the ERP
    set length (warping/sizing difference %), and the weaving shrinkage. Rolled up per yarn."""
    as_of = as_of or date.today()
    gcfg = cfg["gully"]
    start = _set_yield_start(gcfg)                 # Set Yield can run from its own date (or all history), see above
    gs = {str(r["set_no"]): r for r in gully_sets(con, cfg, as_of)["rows"]}
    weav = _set_weaving(con, cfg)
    rows = []
    for sno, sdate, sizer, cno, ends, slen, bags, cpb, loose, sent in con.execute(
            "SELECT set_no, set_date, sizer_name, contract_no, COALESCE(ends,0), COALESCE(set_length_m,0), "
            "COALESCE(bags,0), COALESCE(cones_per_bag,0), COALESCE(loose_cones,0), COALESCE(yarn_sent_kg,0) "
            "FROM sized_sets WHERE set_date <= ? ORDER BY set_date, set_no", (as_of.isoformat(),)):
        d = _as_date(sdate)
        if start and d and d < start:
            continue
        g = gs.get(str(sno), {})
        yarn = g.get("yarn")
        cpb = cpb or _cone_pbag(gcfg, yarn) or 0
        cones = float(bags or 0) * float(cpb or 0) + float(loose or 0)
        count = actual_count_for(gcfg, yarn)
        bag_lb = bag_kg_for(gcfg, yarn) * LB_PER_KG
        cone_lb = (bag_lb / cpb) if cpb else 0
        cone_len = (count * M_PER_LB_NE1 * cone_lb) if (count and cone_lb) else None       # metres on one cone
        total_len = (cones * cone_len) if cone_len else None
        full_per_end = (total_len / ends) if (total_len and ends) else None                 # if all yarn were warp
        net_gully = g.get("net_kg", 0.0)
        cone_used = ((sent - net_gully) / sent) if sent else None                           # fraction of cone used
        actual_per_end = (full_per_end * cone_used) if (full_per_end is not None and cone_used is not None) else None
        diff_pct = (100.0 * (actual_per_end - slen) / slen) if (actual_per_end is not None and slen) else None
        w = weav.get(_norm(sno), {})
        rows.append({"set_no": sno, "set_date": sdate, "sizer": sizer, "contract": cno, "yarn": yarn,
                     "ends": round(ends) if ends else None, "bags": round(bags) if bags else None,
                     "cones_per_bag": round(cpb) if cpb else None, "loose_cones": round(loose) if loose else None,
                     "cones": round(cones) if cones else None, "actual_count": (round(count, 1) if count else None),
                     "cone_len_m": (round(cone_len) if cone_len else None),
                     "full_len_per_end": (round(full_per_end) if full_per_end else None),
                     "cone_used_pct": (round(100.0 * cone_used, 1) if cone_used is not None else None),
                     "actual_len_per_end": (round(actual_per_end) if actual_per_end else None),
                     "erp_len_per_end": round(slen) if slen else None,
                     "warp_diff_pct": (round(diff_pct, 1) if diff_pct is not None else None),
                     "yarn_sent_kg": round(sent, 1) if sent else None, "net_gully_kg": round(net_gully, 1),
                     "woven_m": w.get("woven"), "beam_len_m": w.get("beam_len"),
                     "weav_shrink_pct": (None if w.get("running", True) else w.get("shrink_pct")),
                     "weav_running": w.get("running", True), "weav_assumed": w.get("assumed", False),
                     "weav_low_beam": w.get("low_beam"),
                     "beams_fin": w.get("n_fin"), "beams_n": w.get("n")})

    # per-yarn summary
    yt = {}
    for r in rows:
        y = _norm(r["yarn"])
        d = yt.setdefault(y, {"yarn": r["yarn"] or y, "sets": 0, "cu": [], "wd": [], "ws": [],
                              "woven": 0.0, "sent": 0.0, "gully": 0.0})
        d["sets"] += 1
        if r["cone_used_pct"] is not None:
            d["cu"].append(r["cone_used_pct"])
        if r["warp_diff_pct"] is not None:
            d["wd"].append(r["warp_diff_pct"])
        if r["weav_shrink_pct"] is not None:
            d["ws"].append(r["weav_shrink_pct"])
        d["woven"] += (r["woven_m"] or 0)
        d["sent"] += (r["yarn_sent_kg"] or 0)
        d["gully"] += (r["net_gully_kg"] or 0)

    def _avg(v):
        return round(sum(v) / len(v), 1) if v else None

    yarns = []
    for y, d in yt.items():
        used_kg = d["sent"] - d["gully"]                                   # yarn actually consumed (net of gully)
        yarns.append({"yarn": d["yarn"], "sets": d["sets"], "cone_used_pct": _avg(d["cu"]),
                      "warp_diff_pct": _avg(d["wd"]), "weav_shrink_pct": _avg(d["ws"]),
                      "actual_m_per_kg": (round(d["woven"] / used_kg, 1) if used_kg > 0 and d["woven"] else None)})
    yarns.sort(key=lambda d: d["yarn"])
    return {"date": as_of.isoformat(), "start": (start.isoformat() if start else None),
            "rows": rows, "yarns": yarns}


# ---- registry reports (PDF / Excel / CLI) ----------------------------------------------------

def gully_report(con, cfg, day=None):
    book = gully_book(con, cfg, day)
    cols = ["Yarn", "Net gully kg", "Rewound kg", "Rewind waste kg", "Unaccounted kg", "Waste %", "Sets"]
    rows = [[r["yarn"], r["net_kg"], r["rewound_kg"], r["waste_kg"], r["unaccounted_kg"],
             (r["waste_pct"] if r["waste_pct"] is not None else ""), r["sets"]] for r in book["yarns"]]
    t = book["totals"]
    summary = [f"Gully Book as of {dmy(book['date'])}" + (f", from {dmy(book['start'])}." if book["start"] else "."),
               "Net gully = the sizer's gully weight less the empty cones. Unaccounted = net − rewound − rewind waste.",
               f"Net {t['net']:,} kg · rewound {t['rewound']:,} kg · waste {t['waste']:,} kg · "
               f"unaccounted {t['unaccounted']:,} kg across {len(rows)} yarn(s)."]
    return Report("Gully Book", cols, rows, summary)


def set_yield_report(con, cfg, day=None):
    sy = set_yield(con, cfg, day)
    cols = ["Set", "Date", "Yarn", "Ends", "Cones", "Count", "Full len/end", "Cone used %", "Actual len/end",
            "ERP len/end", "Warp diff %", "Weaving shrink %"]
    rows = [[r["set_no"], (str(r["set_date"])[:10] if r["set_date"] else ""), r["yarn"], r["ends"], r["cones"],
             r["actual_count"], r["full_len_per_end"], r["cone_used_pct"], r["actual_len_per_end"],
             r["erp_len_per_end"], r["warp_diff_pct"],
             ("running" if r["weav_running"] else (r["weav_shrink_pct"] if r["weav_shrink_pct"] is not None else ""))]
            for r in sy["rows"]]
    summary = [f"Set Yield as of {dmy(sy['date'])}" + (f", from {dmy(sy['start'])}." if sy["start"] else "."),
               "Full length/end = cones × cone length (actual count × 768.1 × cone lb) ÷ ends. Cone used % = "
               "(yarn sent − net gully) ÷ yarn sent. Warp diff % = actual warp length/end vs the ERP set length.",
               f"{len(rows)} set(s) across {len(sy['yarns'])} yarn(s)."]
    return Report("Set Yield", cols, rows, summary)
