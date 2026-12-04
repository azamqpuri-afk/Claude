"""
Match each gate-pass photo set to the ERP gate pass and compare what the slip says to what was keyed.

A gate pass in the ERP is all gate_passes rows that share a gatepass_id (one row per item line). A photo set is the
photos that came from the gate within a few minutes, carrying the direction + GE number (from the WhatsApp caption or
read off the slip). We match on (direction + ge_no), falling back to (gp_no + type + date), then compare the slip's
party / vehicle / line count / quantity to the ERP's. A clean match auto-accepts; a mismatch or an unmatched photo
set goes to owner review. Nothing is written to the ERP.
"""

import json
import re
from datetime import date, datetime


def enabled(cfg):
    try:
        return bool(cfg["gate"].get("enabled"))
    except Exception:
        return False


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _norm(s):
    return re.sub(r"[^A-Z0-9]+", " ", str(s or "").upper()).strip()


def _veh(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _digits(s):
    d = re.findall(r"\d+", str(s or ""))
    return d[-1] if d else ""


def _d(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


# ---- the ERP gate passes --------------------------------------------------------------------

def _erp_passes(con):
    """Group gate_passes rows into passes (by gatepass_id). Returns a list of pass dicts and two indexes for matching:
    by (direction, ge_no) and by (gp_no, type, date)."""
    passes = {}
    try:
        for gid, gpno, geno, gdate, direc, typ, party, veh, item, qty, uom in con.execute(
                "SELECT gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, item, qty, uom "
                "FROM gate_passes"):
            p = passes.get(gid)
            if p is None:
                p = passes[gid] = {"gatepass_id": gid, "gp_no": gpno, "ge_no": (geno or None),
                                   "gp_date": str(gdate)[:10] if gdate else None, "direction": direc, "type": typ,
                                   "party": party, "vehicle": veh, "lines": [], "total_qty": 0.0}
            if item is not None or qty is not None:
                p["lines"].append({"item": item, "qty": (qty or 0), "uom": uom})
                p["total_qty"] += (qty or 0)
    except Exception:
        return [], {}, {}
    by_ge, by_gp = {}, {}
    for p in passes.values():
        p["line_count"] = len(p["lines"])
        if p["ge_no"]:
            by_ge[(p["direction"], _digits(p["ge_no"]))] = p
        by_gp.setdefault((_digits(p["gp_no"]), p["direction"]), []).append(p)
    return list(passes.values()), by_ge, by_gp


# ---- the photo reads ------------------------------------------------------------------------

def _reads(con, start):
    """The gate-slip reads with their photo + caption info, grouped into pass sets keyed by (direction, ge_no) when
    known, else a time-window bucket. Returns a list of set dicts."""
    rows = []
    try:
        cur = con.execute(
            "SELECT r.id, r.photo_hash, r.direction, r.ge_no, r.gp_no, r.slip_date, r.party, r.vehicle, r.lines_json, "
            "p.captured_at, p.caption, p.direction, p.ge_no FROM gate_reads r "
            "LEFT JOIN gate_photos p ON p.hash = r.photo_hash WHERE r.ok = 1 ORDER BY p.captured_at")
        for r in cur:
            direction = (r[2] or r[11] or "").strip().lower()
            ge = _digits(r[3] or r[12] or "")
            cap = r[9]
            if start and cap and str(cap)[:10] < start:
                continue
            try:
                lines = json.loads(r[8] or "[]")
            except (ValueError, TypeError):
                lines = []
            rows.append({"id": r[0], "hash": r[1], "direction": direction, "ge_no": ge, "gp_no": _digits(r[4]),
                         "slip_date": r[5], "party": r[6], "vehicle": r[7], "lines": lines,
                         "captured_at": cap})
    except Exception:
        return []
    return rows


def _group(reads, window_min):
    """Group reads into gate-pass sets: same (direction, ge_no) when both known; else photos within window_min."""
    sets, bykey, loose = [], {}, []
    for r in reads:
        if r["direction"] and r["ge_no"]:
            k = (r["direction"], r["ge_no"])
            if k not in bykey:
                bykey[k] = {"direction": r["direction"], "ge_no": r["ge_no"], "items": []}
                sets.append(bykey[k])
            bykey[k]["items"].append(r)
        else:
            loose.append(r)
    loose.sort(key=lambda r: str(r["captured_at"] or ""))
    cur = None
    for r in loose:
        t = _ts(r["captured_at"])
        if cur is None or (cur["anchor"] is not None and t is not None and (t - cur["anchor"]) > window_min * 60):
            cur = {"direction": r["direction"], "ge_no": r["ge_no"], "items": [], "anchor": t}
            sets.append(cur)
        cur["items"].append(r)
        if cur.get("anchor") is None:
            cur["anchor"] = t
    return sets


def _ts(v):
    try:
        return datetime.fromisoformat(str(v)[:19]).timestamp()
    except (ValueError, TypeError):
        return None


# ---- assemble + compare ---------------------------------------------------------------------

def assemble(con, cfg, as_of=None):
    g = cfg["gate"]
    start = str(g.get("start_date") or "")[:10]
    tol = float(g.get("qty_tol_pct", 2.0) or 0)
    match_days = int(g.get("match_days", 2) or 2)
    _, by_ge, by_gp = _erp_passes(con)
    sets = _group(_reads(con, start), int(g.get("window_min", 3) or 3))
    checks = []
    for s in sets:
        # merge the set's reads (several photos of one pass)
        party = next((r["party"] for r in s["items"] if r["party"]), None)
        vehicle = next((r["vehicle"] for r in s["items"] if r["vehicle"]), None)
        gp = next((r["gp_no"] for r in s["items"] if r["gp_no"]), "")
        lines = [ln for r in s["items"] for ln in (r["lines"] or [])]
        read_qty = round(sum(_num(ln.get("qty")) for ln in lines), 2)
        cap = next((r["captured_at"] for r in s["items"] if r["captured_at"]), None)
        direction, ge = s.get("direction"), s.get("ge_no")
        # resolve the ERP pass
        erp = by_ge.get((direction, ge)) if (direction and ge) else None
        if erp is None and gp:                              # fallback: gp_no + direction, nearest date
            cand = by_gp.get((gp, direction)) or []
            cd = _d(cap)
            cand = [p for p in cand if cd is None or p["gp_date"] is None or abs((_d(p["gp_date"]) - cd).days) <= match_days] if cd else cand
            erp = min(cand, key=lambda p: abs((_d(p["gp_date"]) - cd).days) if (cd and _d(p["gp_date"])) else 0) if cand else None
        check_id = f"{direction or '?'}|{ge or gp or (str(cap)[:16])}"
        diffs, status = [], "unmatched"
        if erp:
            status = "ok"
            if party and erp["party"] and not _party_match(party, erp["party"]):
                diffs.append("party")
            if vehicle and erp["vehicle"] and _veh(vehicle) != _veh(erp["vehicle"]):
                diffs.append("vehicle")
            if lines and erp["line_count"] and len(lines) != erp["line_count"]:
                diffs.append("line_count")
            if read_qty and erp["total_qty"] and abs(read_qty - erp["total_qty"]) > erp["total_qty"] * tol / 100.0:
                diffs.append("qty")
            if diffs:
                status = "review"
        checks.append({"check_id": check_id, "direction": direction, "ge_no": ge, "gp_no": gp,
                       "gp_date": (erp["gp_date"] if erp else (str(cap)[:10] if cap else None)),
                       "type": (erp["type"] if erp else None), "party": party, "vehicle": vehicle,
                       "erp_party": (erp["party"] if erp else None), "erp_vehicle": (erp["vehicle"] if erp else None),
                       "erp_lines": (erp["line_count"] if erp else None), "read_lines": len(lines),
                       "erp_qty": (round(erp["total_qty"], 2) if erp else None), "read_qty": read_qty,
                       "diffs": diffs, "status": status, "lines": lines,
                       "photo_hashes": [r["hash"] for r in s["items"]]})
    return checks


def _party_match(a, b):
    na, nb = _norm(a), _norm(b)
    return bool(na) and bool(nb) and (na == nb or na in nb or nb in na)


def _num(v):
    try:
        return float(re.sub(r"[^\d.]", "", str(v)))
    except (TypeError, ValueError):
        return 0.0


# ---- persist + actions + views --------------------------------------------------------------

def log_action(con, check_id, action, who="", role="", detail=""):
    with con:
        con.execute("INSERT INTO gate_actions (at, who, role, check_id, action, detail) VALUES (?,?,?,?,?,?)",
                    (_now(), str(who)[:60], str(role)[:20], str(check_id)[:160], str(action)[:40], str(detail)[:500]))
    return {"ok": True}


def _latest_actions(con):
    out = {}
    try:
        for cid, act, who, role, detail, at in con.execute(
                "SELECT check_id, action, who, role, detail, at FROM gate_actions ORDER BY id DESC"):
            out.setdefault(cid, {"action": act, "who": who, "role": role, "detail": detail, "at": at})
    except Exception:
        pass
    return out


def refresh(con, cfg, as_of=None):
    checks = assemble(con, cfg, as_of)
    actions = _latest_actions(con)
    with con:
        con.execute("DELETE FROM gate_checks")
        for c in checks:
            if (actions.get(c["check_id"]) or {}).get("action") == "accept":
                c["status"], c["diffs"] = "ok", []
            con.execute(
                "INSERT INTO gate_checks (check_id, direction, ge_no, gp_no, gp_date, type, party, vehicle, erp_party, "
                "erp_vehicle, erp_lines, read_lines, erp_qty, read_qty, diffs_json, photo_hashes, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (c["check_id"], c["direction"], c["ge_no"], c["gp_no"], c["gp_date"], c["type"], c["party"],
                 c["vehicle"], c["erp_party"], c["erp_vehicle"], c["erp_lines"], c["read_lines"], c["erp_qty"],
                 c["read_qty"], json.dumps({"diffs": c["diffs"], "lines": c["lines"],
                                            "action": actions.get(c["check_id"])}),
                 ",".join(c["photo_hashes"]), c["status"], _now(), _now()))
    return {"checks": len(checks), "ok": sum(1 for c in checks if c["status"] == "ok"),
            "review": sum(1 for c in checks if c["status"] == "review"),
            "unmatched": sum(1 for c in checks if c["status"] == "unmatched")}


def checks_view(con, cfg, as_of=None, audience="all"):
    cols = ("check_id", "direction", "ge_no", "gp_no", "gp_date", "type", "party", "vehicle", "erp_party",
            "erp_vehicle", "erp_lines", "read_lines", "erp_qty", "read_qty", "diffs_json", "status")
    rows = []
    for row in con.execute(f"SELECT {','.join(cols)} FROM gate_checks ORDER BY gp_date DESC, ge_no"):
        d = dict(zip(cols, row))
        try:
            fj = json.loads(d.pop("diffs_json") or "{}")
        except (ValueError, TypeError):
            fj = {}
        d["diffs"] = fj.get("diffs") or []
        d["lines"] = fj.get("lines") or []
        rows.append(d)
    if audience == "review":
        rows = [r for r in rows if r["status"] in ("review", "unmatched")]
    return {"date": (as_of or date.today()).isoformat(), "checks": rows, "count": len(rows), "flag_labels": DIFF_LABELS}


DIFF_LABELS = {"party": "party differs", "vehicle": "vehicle differs", "line_count": "line count differs",
               "qty": "quantity differs"}
