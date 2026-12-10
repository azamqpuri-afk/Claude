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


def _reason(status, fr):
    """A short, plain reason for a roll's status, from the folding flags - so the owner sees WHY, not just the icon."""
    if status == "missing":
        return "no folding form"
    if status == "off":
        flags = (fr.get("flags") or []) if fr else []
        parts = []
        if "erp_mismatch" in flags:
            parts.append("forms differ from ERP")
        if "scoreboard_low" in flags:
            parts.append("ERP below scoreboard")
        if "sides_missing" in flags and "erp_mismatch" in flags:
            parts.append("a side form is missing")
        return "; ".join(parts) or "off"
    if status == "estimate":
        sides = ", ".join((fr.get("estimated_sides") or {}).keys()) if fr else ""
        return "side estimated" + (f" ({sides})" if sides else "")
    return ""                                              # verified


def production_status(con, cfg, as_of=None, d_from=None, d_to=None):
    """Per ERP production roll (loom + ERP date, the A+B roll) in a window, its verification against the folding forms
    and the scoreboard. The window is a From/To range (d_from/d_to), else a single day (as_of), else the latest ERP
    production date. Each row carries the ERP metres, the scoreboard metres for the roll's own window (previous cut ->
    this cut), the folding metres (when forms exist), the difference (ERP vs folding, else vs scoreboard) with its %,
    and a status + short reason. Reuses the folding engine - nothing re-implements the pairing/checks. Folding on."""
    def _dt(x):
        return None if x is None else (x if hasattr(x, "isoformat") else _rolls._d(x))

    g = cfg["folding"]
    start = _rolls._d(g.get("start_date"))
    allrolls = _rolls.assemble(con, cfg, date.today())
    erp_by_loom, _ = _rolls._erp_rolls(con)
    code_map = _rolls._loom_code_map(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))

    # the window: an explicit range, else a single day, else the latest ERP production date
    lo, hi = _dt(d_from), _dt(d_to)
    if lo or hi:
        lo, hi = (lo or hi), (hi or lo)
    elif as_of is not None:
        lo = hi = _dt(as_of)
    else:
        alld = [str(e["date"])[:10] for erps in erp_by_loom.values() for e in erps if e.get("date")]
        lo = hi = (_rolls._d(max(alld)) if alld else (date.today() - timedelta(days=1)))
    lo_s = lo.isoformat() if lo else None
    hi_s = hi.isoformat() if hi else None

    # index the form rolls by (loom, erp_date, erp_total) so each ERP roll can find the form roll paired to it
    paired = {}
    for r in allrolls:
        if r["erp_total_m"] is not None and r["erp_date"]:
            paired[(r["loom"], str(r["erp_date"])[:10], round(r["erp_total_m"], 1))] = r

    rows, counts = [], {s: 0 for s in STATUS}
    for loom, erps in erp_by_loom.items():
        code = code_map.get(loom)
        seq = sorted(((str(e["date"])[:10], e) for e in erps if e.get("date")), key=lambda t: t[0])
        for i, (ds, e) in enumerate(seq):
            if (lo_s and ds < lo_s) or (hi_s and ds > hi_s):
                continue
            prev_ds = seq[i - 1][0] if i > 0 else None
            erp_m = round(e["total"], 1)
            fr = paired.get((loom, ds, erp_m))
            if fr is None:
                if start and _rolls._d(ds) and _rolls._d(ds) < start:
                    continue                               # before folding start: not yet covered
                status, folding_m, est = "missing", None, False
            else:
                flags = fr.get("flags") or []
                est = bool(fr.get("estimated_sides"))
                folding_m = fr.get("est_total_m") if est else fr["forms_total_m"]
                if "erp_mismatch" in flags or "scoreboard_low" in flags:
                    status = "off"
                elif est:
                    status = "estimate"
                else:
                    status = "verified"
            # scoreboard metres for the roll's window (previous cut -> this cut): the paired form roll's own window, or
            # computed from the ERP cut dates so a MISSING roll still shows a scoreboard figure to compare against.
            sb = fr.get("scoreboard_m") if fr else None
            if sb is None and prev_ds:
                sb = _rolls._scoreboard_between(con, code_map, loom, _rolls._d(prev_ds), _rolls._d(ds))
            ref = folding_m if folding_m is not None else sb           # compare ERP to folding, else to the scoreboard
            diff_m = round(erp_m - ref, 1) if ref is not None else None
            diff_pct = round(100.0 * (erp_m - ref) / ref, 1) if ref else None
            counts[status] += 1
            rows.append({"loom": names.get(code, str(loom)), "loom_no": loom, "erp_date": ds, "prev_cut_date": prev_ds,
                         "erp_m": erp_m, "scoreboard_m": (round(sb, 1) if sb is not None else None),
                         "folding_m": (round(folding_m, 1) if folding_m is not None else None),
                         "diff_m": diff_m, "diff_pct": diff_pct, "status": status, "reason": _reason(status, fr),
                         "roll_id": (fr["roll_id"] if fr else None)})
    rows.sort(key=lambda r: (STATUS.index(r["status"]), r["loom_no"]))
    return {"date": hi_s or date.today().isoformat(), "from": lo_s, "to": hi_s,
            "range": bool(lo_s and hi_s and lo_s != hi_s), "rows": rows, "counts": counts,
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


_ICON = {"verified": "✓", "estimate": "◐", "missing": "⚠", "off": "❌"}


def prodverify_report(con, cfg, d0=None, d1=None):
    """The per-roll ERP production check as a downloadable Report (PDF / CSV / Excel): one row per ERP roll with the
    ERP, scoreboard and folding metres, the difference and the status + reason. A single day or a From/To range."""
    from ..reports import Report
    d = production_status(con, cfg, d_from=d0, d_to=d1) if (d0 or d1) else production_status(con, cfg)
    cols = ["Loom", "ERP date", "ERP m", "Scoreboard m", "Folding m", "Diff m", "Diff %", "Status", "Reason"]

    def g(v):
        return "–" if v is None else v
    rows = [[r["loom"], r["erp_date"], r["erp_m"], g(r["scoreboard_m"]), g(r["folding_m"]), g(r["diff_m"]),
             ("–" if r["diff_pct"] is None else f'{r["diff_pct"]:+.1f}%'),
             _ICON.get(r["status"], r["status"]), r["reason"]] for r in d["rows"]]
    c = d["counts"]
    span = d["from"] if (d.get("from") == d.get("to") or not d.get("range")) else f'{d["from"]} to {d["to"]}'
    summary = [f"ERP production check — {span or d['date']}.",
               f"{d['total']} roll(s): {c['verified']} ✓ verified, {c['estimate']} ◐ estimate, "
               f"{c['missing']} ⚠ missing, {c['off']} ❌ off.",
               "Diff is ERP minus folding (or the scoreboard when there is no form); negative = ERP below the real count."]
    return Report("ERP production check", cols, rows, summary)
