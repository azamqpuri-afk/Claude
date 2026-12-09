"""
Physical stock count vs the ERP's system stock (0.24).

The accountant counts FABRIC (by quality, grades as columns) and YARN (by count/brand, as bags + loose cones) and
records it as a dated voucher. The voucher is pre-filled with the ERP's SYSTEM stock at the count date (fabric_stock
by quality + grade, yarn_stock by count/brand) so the variance shows live. Draft -> submitted -> the owner approves
or rejects with a reason. Nothing is ever written back to the ERP. A Closing view lines the latest approved count in
a month up against the system stock and flags variances above the tolerance.
"""

import json
from datetime import date


def _bag_kg(cfg):
    try:
        return float(cfg["stock_count"].get("bag_kg", 45.36) or 45.36)
    except Exception:
        return 45.36


def _system_fabric(con):
    """Per quality, the ERP's fabric system stock (summed across contracts): fresh/B/C/CP and total metres."""
    out = {}
    try:
        for q, fr, b, c, cp, m in con.execute(
                "SELECT COALESCE(quality,'?'), COALESCE(SUM(fresh_m),0), COALESCE(SUM(b_m),0), COALESCE(SUM(c_m),0), "
                "COALESCE(SUM(cp_m),0), COALESCE(SUM(meters),0) FROM fabric_stock GROUP BY quality"):
            out[str(q)] = {"fresh_m": round(fr), "b_m": round(b), "c_m": round(c), "cp_m": round(cp), "total_m": round(m)}
    except Exception:
        pass
    return out


def _system_yarn(con, cfg):
    """Per (count, brand), the ERP's yarn system stock in cones and kg (cones x bag_kg / cone_pbag)."""
    bag = _bag_kg(cfg)
    out = {}
    try:
        for cnt, brand, cpb, cones in con.execute(
                "SELECT COALESCE(count,'?'), COALESCE(brand,''), cone_pbag, COALESCE(SUM(qty_cones),0) "
                "FROM yarn_stock WHERE section = 'weft' GROUP BY count, brand, cone_pbag"):
            cpb = float(cpb) if cpb else None
            key = "%s|%s" % (cnt, brand)
            kg = round(cones * bag / cpb) if cpb else None
            d = out.setdefault(key, {"count": str(cnt), "brand": str(brand or ""), "cone_pbag": cpb,
                                     "cones": 0.0, "kg": 0.0})
            d["cones"] += cones
            if kg is not None:
                d["kg"] = (d["kg"] or 0) + kg
    except Exception:
        pass
    for d in out.values():
        d["cones"] = round(d["cones"])
        d["kg"] = round(d["kg"]) if d["kg"] else None
        # also as bags + loose cones (how the accountant counts), from this line's own packing
        cpb = d.get("cone_pbag")
        if cpb:
            d["bags"] = int(d["cones"] // cpb)
            d["loose_cones"] = int(d["cones"] - d["bags"] * cpb)
        else:
            d["bags"], d["loose_cones"] = None, None
    return out


def prefill(con, cfg):
    """A fresh voucher body: the system fabric + yarn stock, with blank physical figures for the accountant to fill."""
    fabric = [{"quality": q, "system": s, "physical": {"fresh_m": None, "b_m": None, "c_m": None, "cp_m": None,
                                                        "thaan": None}}
              for q, s in sorted(_system_fabric(con).items())]
    yarn = [{"count": s["count"], "brand": s["brand"], "cone_pbag": s["cone_pbag"], "system": s,
             "physical": {"bags": None, "loose_cones": None}}
            for s in sorted(_system_yarn(con, cfg).values(), key=lambda d: (d["count"], d["brand"]))]
    return {"fabric": fabric, "yarn": yarn}


def _yarn_physical_kg(line, cfg):
    """Physical kg from a yarn line's bags + loose cones, via the line's cone packing and the bag weight."""
    cpb = line.get("cone_pbag")
    bag = _bag_kg(cfg)
    ph = line.get("physical") or {}
    bags, loose = ph.get("bags"), ph.get("loose_cones")
    if bags is None and loose is None:
        return None, None
    cones = (bags or 0) * (cpb or 0) + (loose or 0)
    kg = round(cones * bag / cpb) if cpb else None
    return round(cones), kg


def _enrich(body, cfg):
    """Fill each line's variance (physical − system) in metres / kg and %, so the UI and the Closing view share it."""
    for r in body.get("fabric", []):
        sys_m = (r.get("system") or {}).get("total_m")
        ph = r.get("physical") or {}
        pt = sum(v for v in (ph.get("fresh_m"), ph.get("b_m"), ph.get("c_m"), ph.get("cp_m")) if v is not None)
        r["physical_total_m"] = round(pt) if any(ph.get(k) is not None for k in ("fresh_m", "b_m", "c_m", "cp_m")) else None
        r["var_m"] = (round(r["physical_total_m"] - sys_m) if (r["physical_total_m"] is not None and sys_m is not None) else None)
        r["var_pct"] = (round(100.0 * r["var_m"] / sys_m, 1) if (r["var_m"] is not None and sys_m) else None)
    for r in body.get("yarn", []):
        cones, kg = _yarn_physical_kg(r, cfg)
        r["physical_cones"], r["physical_kg"] = cones, kg
        sys_kg = (r.get("system") or {}).get("kg")
        r["var_kg"] = (round(kg - sys_kg) if (kg is not None and sys_kg is not None) else None)
        r["var_pct"] = (round(100.0 * r["var_kg"] / sys_kg, 1) if (r["var_kg"] is not None and sys_kg) else None)
    return body


def _now():
    from datetime import datetime
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def new_count(con, cfg, count_date=None, counter="", note=""):
    cd = (count_date or date.today().isoformat())
    body = prefill(con, cfg)
    with con:
        cur = con.execute("INSERT INTO stock_counts (count_date, counter, note, status, body_json, created_at, updated_at) "
                          "VALUES (?,?,?,'draft',?,?,?)", (cd, str(counter)[:60], str(note)[:500],
                          json.dumps(body), _now(), _now()))
    return get_count(con, cfg, cur.lastrowid)


def save_count(con, cfg, count_id, body, counter=None, note=None):
    """Save the accountant's typed figures onto a draft (or a rejected voucher being redone)."""
    row = con.execute("SELECT status FROM stock_counts WHERE id = ?", (count_id,)).fetchone()
    if not row or row[0] not in ("draft", "rejected"):
        return {"ok": False, "error": "only a draft can be edited"}
    sets, params = ["body_json = ?", "updated_at = ?", "status = 'draft'"], [json.dumps(body), _now()]
    if counter is not None:
        sets.append("counter = ?"); params.append(str(counter)[:60])
    if note is not None:
        sets.append("note = ?"); params.append(str(note)[:500])
    params.append(count_id)
    with con:
        con.execute(f"UPDATE stock_counts SET {', '.join(sets)} WHERE id = ?", params)
    return get_count(con, cfg, count_id)


def submit_count(con, cfg, count_id):
    with con:
        con.execute("UPDATE stock_counts SET status = 'submitted', updated_at = ? WHERE id = ? AND status IN ('draft','rejected')",
                    (_now(), count_id))
    return get_count(con, cfg, count_id)


def decide_count(con, cfg, count_id, approve, who="", reason=""):
    status = "approved" if approve else "rejected"
    with con:
        con.execute("UPDATE stock_counts SET status = ?, reason = ?, decided_by = ?, decided_at = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'submitted'",
                    (status, str(reason)[:500], str(who)[:60], _now(), _now(), count_id))
    return get_count(con, cfg, count_id)


def get_count(con, cfg, count_id):
    row = con.execute("SELECT id, count_date, counter, note, status, body_json, reason, decided_by, decided_at FROM "
                      "stock_counts WHERE id = ?", (count_id,)).fetchone()
    if not row:
        return None
    try:
        body = json.loads(row[5] or "{}")
    except (ValueError, TypeError):
        body = {}
    return {"id": row[0], "count_date": row[1], "counter": row[2], "note": row[3], "status": row[4],
            "body": _enrich(body, cfg), "reason": row[6], "decided_by": row[7], "decided_at": row[8],
            "bag_kg": _bag_kg(cfg)}


def list_counts(con, cfg, limit=50):
    rows = []
    for r in con.execute("SELECT id, count_date, counter, status, decided_by FROM stock_counts "
                         "ORDER BY count_date DESC, id DESC LIMIT ?", (limit,)):
        rows.append({"id": r[0], "count_date": r[1], "counter": r[2], "status": r[3], "decided_by": r[4]})
    return {"counts": rows}


def closing(con, cfg, month=None):
    """For a month: the latest APPROVED count in it, line by line vs the system stock, flagged over the tolerance;
    plus a month-by-month history of each approved count's biggest variance. PDF/Excel via the report."""
    g = cfg["stock_count"]
    tol = float(g.get("tol_pct", 1.0) or 1.0)
    if not month:
        t = date.today()
        month = f"{t.year:04d}-{t.month:02d}"
    latest = con.execute("SELECT id FROM stock_counts WHERE status = 'approved' AND substr(count_date,1,7) = ? "
                         "ORDER BY count_date DESC, id DESC LIMIT 1", (month,)).fetchone()
    cnt = get_count(con, cfg, latest[0]) if latest else None
    fabric, yarn, flagged = [], [], 0
    if cnt:
        for r in cnt["body"].get("fabric", []):
            over = r.get("var_pct") is not None and abs(r["var_pct"]) > tol
            flagged += 1 if over else 0
            fabric.append({"quality": r["quality"], "system_m": (r.get("system") or {}).get("total_m"),
                           "physical_m": r.get("physical_total_m"), "var_m": r.get("var_m"),
                           "var_pct": r.get("var_pct"), "over": over})
        for r in cnt["body"].get("yarn", []):
            over = r.get("var_pct") is not None and abs(r["var_pct"]) > tol
            flagged += 1 if over else 0
            yarn.append({"count": r["count"], "brand": r["brand"], "system_kg": (r.get("system") or {}).get("kg"),
                         "physical_kg": r.get("physical_kg"), "var_kg": r.get("var_kg"),
                         "var_pct": r.get("var_pct"), "over": over})
    history = []
    for r in con.execute("SELECT substr(count_date,1,7) AS m, MAX(count_date), id FROM stock_counts "
                         "WHERE status = 'approved' GROUP BY m ORDER BY m DESC LIMIT 18"):
        history.append({"month": r[0], "count_date": r[1], "id": r[2]})
    return {"month": month, "tol_pct": tol, "count": ({"id": cnt["id"], "count_date": cnt["count_date"],
            "counter": cnt["counter"]} if cnt else None), "fabric": fabric, "yarn": yarn, "flagged": flagged,
            "history": history}


def closing_report(con, cfg, day=None):
    from ..reports import Report
    month = f"{day:%Y-%m}" if day else None
    d = closing(con, cfg, month)
    cols = ["Kind", "Item", "System", "Physical", "Variance", "Var %"]
    rows = []
    for r in d["fabric"]:
        rows.append(["Fabric", r["quality"], r["system_m"], r["physical_m"], r["var_m"],
                     (r["var_pct"] if r["var_pct"] is not None else "")])
    for r in d["yarn"]:
        rows.append(["Yarn", f"{r['count']} {r['brand']}".strip(), r["system_kg"], r["physical_kg"], r["var_kg"],
                     (r["var_pct"] if r["var_pct"] is not None else "")])
    summary = [f"Closing stock count — {d['month']}" + (f" (counted {d['count']['count_date']})" if d["count"] else " — no approved count"),
               f"{d['flagged']} line(s) over {d['tol_pct']}% variance"]
    return Report("Closing stock count", cols, rows, summary)
