"""
ERP-entry-centric verification (0.24): every ERP fabric production roll (loom + date, the A+B roll) is checked
against the folding forms and the scoreboard, and gets a status within a day of entry:

  verified   ✓  forms match the ERP within tolerance (an estimated side counts), scoreboard window OK
  estimate   ◐  verified, but a side form was estimated
  missing    ⚠  the ERP roll has no folding form
  off        ❌  forms differ from the ERP by more than the tolerance, or the ERP is below the scoreboard on a
                reliable window

This is the folding reconciliation, pivoted per ERP roll instead of per form roll. It reuses the folding engine, so
nothing here re-implements the pairing or the checks.
"""

from datetime import date, timedelta

from . import rolls as _rolls

STATUS = ("verified", "estimate", "missing", "off")


def production_status(con, cfg, as_of=None):
    """Per ERP production roll entered on `as_of` (default yesterday), its verification status against the forms +
    scoreboard. Returns the rolls, the status counts, and the looms that are 'off'/'missing'. Folding must be on."""
    as_of = as_of or (date.today() - timedelta(days=1))
    g = cfg["folding"]
    start = _rolls._d(g.get("start_date"))
    allrolls = _rolls.assemble(con, cfg, date.today())
    erp_by_loom, _ = _rolls._erp_rolls(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    ds = as_of.isoformat()

    # index the form rolls by (loom, erp_date, erp_total) so each ERP roll can find the form roll paired to it
    paired = {}
    for r in allrolls:
        if r["erp_total_m"] is not None and r["erp_date"]:
            paired[(r["loom"], str(r["erp_date"])[:10], round(r["erp_total_m"], 1))] = r

    rows, counts = [], {s: 0 for s in STATUS}
    for loom, erps in erp_by_loom.items():
        code = _rolls._loom_code_map(con).get(loom)
        for e in erps:
            if str(e["date"])[:10] != ds:                 # only the rolls ENTERED (dated) on this day
                continue
            fr = paired.get((loom, ds, round(e["total"], 1)))
            if fr is None:
                # no form paired: a missing form only once folding reads this loom; before start it is "not yet covered"
                if start and _rolls._d(ds) and _rolls._d(ds) < start:
                    continue
                status = "missing"
                forms_m, est = None, False
            else:
                flags = fr.get("flags") or []
                est = bool(fr.get("estimated_sides"))
                forms_m = fr.get("est_total_m") if est else fr["forms_total_m"]
                if "erp_mismatch" in flags or "scoreboard_low" in flags:
                    status = "off"
                elif est:
                    status = "estimate"
                else:
                    status = "verified"
            counts[status] += 1
            rows.append({"loom": names.get(code, str(loom)), "loom_no": loom, "erp_date": ds,
                         "erp_m": round(e["total"], 1), "forms_m": forms_m, "status": status,
                         "roll_id": (fr["roll_id"] if fr else None)})
    rows.sort(key=lambda r: (STATUS.index(r["status"]), r["loom_no"]))
    return {"date": ds, "rows": rows, "counts": counts,
            "off_looms": sorted({r["loom_no"] for r in rows if r["status"] == "off"}),
            "missing_looms": sorted({r["loom_no"] for r in rows if r["status"] == "missing"}),
            "total": len(rows)}


def summary_line(d):
    """The one-line morning summary, e.g. 'ERP production 07-Dec: 34 rolls — 29 ✓, 2 ◐, 1 ⚠, 2 ❌ (loom 6, loom 22)'."""
    c = d["counts"]
    tail = ""
    bad = d["off_looms"]
    if bad:
        tail = " (" + ", ".join("loom %s" % b for b in bad) + ")"
    return (f"ERP production {date.fromisoformat(d['date']):%d-%b}: {d['total']} rolls — "
            f"{c['verified']} ✓, {c['estimate']} ◐, {c['missing']} ⚠, {c['off']} ❌{tail}")
