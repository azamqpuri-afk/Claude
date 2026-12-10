"""
ERP-entry-centric verification (0.24): every ERP fabric production roll (loom + ERP date, the merged A+B/day total) is
checked and gets a status. Two paths:

  * FOLDING ON (and the roll is on/after [folding].start_date and a form exists): checked against the folding forms
    (and the scoreboard) - verified ✓ / estimate ◐ / missing ⚠ / off ❌.
  * OTHERWISE (folding off, before the folding start date, or no forms yet): checked ERP vs the SCOREBOARD only -
    ok ✓ / off ❌ (ERP below the scoreboard, the owner's rule) / above ℹ (ERP above, info) / wait ◐ (below but the
    next roll is not in yet) / – (no scoreboard window for this roll). The off rule and the single-roll noise handling
    live in [prodcheck] config.

Per loom-date it merges every ERP entry of that day into ONE roll (a month-end day can hold two cuts booked under
different sr_no - merging them gives the right scoreboard window). The scoreboard window is the previous cut (previous
ERP date for the loom) up to this one. Reuses the folding engine - nothing here re-implements the pairing/checks.
"""

from datetime import date, timedelta

from . import rolls as _rolls

STATUS = ("verified", "estimate", "missing", "off")          # kept for back-compat
_ORDER = ["off", "wait", "missing", "above", "nodata", "estimate", "ok", "verified"]   # most-serious first (status sort)
_ICON = {"verified": "✓", "ok": "✓", "estimate": "◐", "wait": "◐", "missing": "⚠", "off": "❌", "above": "ℹ", "nodata": "–"}
# counts bucket: ok counts as verified (within tolerance), wait as estimate (a soft hold), for the banner / morning line
_BUCKET = {"verified": "verified", "ok": "verified", "estimate": "estimate", "wait": "estimate",
           "missing": "missing", "off": "off", "above": "above", "nodata": "nodata"}


def _pc(cfg):
    """[prodcheck] thresholds for the ERP-vs-scoreboard path (code defaults when the section is absent)."""
    pc = (cfg.get("prodcheck") if hasattr(cfg, "get") else cfg["prodcheck"]) or {}

    def f(k, d):
        try:
            return float(pc.get(k, d))
        except (TypeError, ValueError):
            return d
    return {"tol_pct": f("tol_pct", 5.0), "below_pct": f("below_pct", 15.0), "below_m": f("below_m", 100.0),
            "combined_pct": f("combined_pct", 10.0), "above_pct": f("above_pct", 15.0)}


def _reason_folding(status, flags, est):
    if status == "off":
        parts = []
        if "erp_mismatch" in flags:
            parts.append("forms differ from ERP")
        if "scoreboard_low" in flags:
            parts.append("ERP below scoreboard")
        if "sides_missing" in flags and "erp_mismatch" in flags:
            parts.append("a side form is missing")
        return "; ".join(parts) or "off"
    if status == "estimate":
        return "side estimated"
    return ""


def _scb_status(erp, scb, nxt, pc):
    """ERP vs scoreboard for one roll. nxt is the loom's next roll ({erp_m, scb}) or None. The owner's rule: ERP BELOW
    the scoreboard is the flag; ERP above is only info. A single roll's window is noisy (the cut time is unknown), so
    flag ❌ only when this roll is below by > below_pct AND > below_m AND the combination with the next roll is still
    below by > combined_pct; if the next roll is not in yet, hold at ◐ wait."""
    if scb is None:
        return "nodata", "no scoreboard window"
    diff = erp - scb
    pct = (100.0 * diff / scb) if scb else 0.0
    if diff < 0 and (-pct) > pc["below_pct"] and (-diff) > pc["below_m"]:
        if nxt is not None and nxt.get("scb") is not None:
            ce, cs = erp + nxt["erp_m"], scb + nxt["scb"]
            cpct = (100.0 * (ce - cs) / cs) if cs else 0.0
            if ce < cs and (-cpct) > pc["combined_pct"]:
                return "off", f"ERP {(-pct):.0f}% below scoreboard (still {(-cpct):.0f}% with the next roll)"
            return "ok", "below on this roll; the next roll compensates"
        return "wait", f"ERP {(-pct):.0f}% below scoreboard — wait for the next roll"
    if pct > pc["above_pct"]:
        return "above", f"ERP {pct:.0f}% above scoreboard"
    return "ok", ""


def production_status(con, cfg, as_of=None, d_from=None, d_to=None):
    """Per ERP production roll (loom + ERP date, merged) in a window - a From/To range, else a single day, else the
    latest ERP production date. Each row: loom, ERP date, ERP m, scoreboard m (previous cut -> this cut), folding m
    (when folding on and a form exists, else None), diff m / %, running diff m (cumulative ERP - scoreboard per loom
    over the shown range), status (+ short reason). Folding-on rolls use the forms; everything else uses the
    scoreboard (the owner's ERP-below-scoreboard rule)."""
    def _dt(x):
        return None if x is None else (x if hasattr(x, "isoformat") else _rolls._d(x))

    g = cfg["folding"]
    folding_on = bool(g.get("enabled"))
    start = _rolls._d(g.get("start_date"))
    pc = _pc(cfg)
    allrolls = _rolls.assemble(con, cfg, date.today()) if folding_on else []
    any_forms = bool(allrolls)
    erp_by_loom, _ = _rolls._erp_rolls(con)
    code_map = _rolls._loom_code_map(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))

    # the window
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

    # merge the ERP entries into ONE roll per (loom, date)
    merged = {}
    for loom, erps in erp_by_loom.items():
        for e in erps:
            ds = str(e["date"])[:10]
            m = merged.setdefault(loom, {}).setdefault(ds, {"erp_m": 0.0})
            m["erp_m"] += e["total"] or 0

    # folding metres per (loom, date): sum the paired form rolls, note any estimate and the union of flags
    form_ld = {}
    for r in allrolls:
        if r.get("erp_date") and r.get("erp_total_m") is not None:
            key = (r["loom"], str(r["erp_date"])[:10])
            fm = form_ld.setdefault(key, {"folding_m": 0.0, "est": False, "flags": set()})
            est = bool(r.get("estimated_sides"))
            fm["folding_m"] += (r.get("est_total_m") if est else r.get("forms_total_m")) or 0
            fm["est"] = fm["est"] or est
            fm["flags"].update(r.get("flags") or [])

    rows, counts = [], {k: 0 for k in ("verified", "estimate", "missing", "off", "above", "nodata")}
    for loom in merged:
        code = code_map.get(loom)
        nm = names.get(code, str(loom))
        dates = sorted(merged[loom].keys())
        seq = []
        for i, ds in enumerate(dates):
            prev = dates[i - 1] if i > 0 else None
            scb = _rolls._scoreboard_between(con, code_map, loom, _rolls._d(prev), _rolls._d(ds)) if prev else None
            seq.append({"ds": ds, "prev": prev, "erp_m": round(merged[loom][ds]["erp_m"], 1),
                        "scb": (round(scb, 1) if scb is not None else None)})
        run, seen = 0.0, False
        for i, s in enumerate(seq):
            ds, erp_m = s["ds"], s["erp_m"]
            if s["scb"] is not None and (not lo_s or ds >= lo_s) and (not hi_s or ds <= hi_s):
                run += (erp_m - s["scb"]); seen = True
            if (lo_s and ds < lo_s) or (hi_s and ds > hi_s):
                continue
            fm = form_ld.get((loom, ds))
            before_start = bool(start and _rolls._d(ds) and _rolls._d(ds) < start)
            folding_m = (round(fm["folding_m"], 1) if fm else None) if folding_on else None
            if folding_on and not before_start and fm is not None:                # folding path
                flags, est = fm["flags"], fm["est"]
                status = "off" if ("erp_mismatch" in flags or "scoreboard_low" in flags) else ("estimate" if est else "verified")
                reason, ref = _reason_folding(status, flags, est), folding_m
            elif folding_on and not before_start and any_forms and fm is None:     # a form is genuinely missing
                status, reason, ref = "missing", "no folding form", None
            else:                                                                  # ERP vs scoreboard
                nxt = seq[i + 1] if i + 1 < len(seq) else None
                status, reason = _scb_status(erp_m, s["scb"], nxt, pc)
                ref = s["scb"]
            diff_m = round(erp_m - ref, 1) if ref is not None else None
            diff_pct = round(100.0 * (erp_m - ref) / ref, 1) if ref else None
            counts[_BUCKET.get(status, status)] += 1
            rows.append({"loom": nm, "loom_no": loom, "erp_date": ds, "prev_cut_date": s["prev"], "erp_m": erp_m,
                         "scoreboard_m": s["scb"], "folding_m": folding_m, "diff_m": diff_m, "diff_pct": diff_pct,
                         "running_diff_m": (round(run, 1) if seen else None), "status": status, "reason": reason})
    rows.sort(key=lambda r: (r["loom_no"], r["erp_date"]))
    return {"date": hi_s or date.today().isoformat(), "from": lo_s, "to": hi_s,
            "range": bool(lo_s and hi_s and lo_s != hi_s), "folding_on": folding_on, "rows": rows, "counts": counts,
            "off_looms": sorted({r["loom_no"] for r in rows if r["status"] == "off"}),
            "missing_looms": sorted({r["loom_no"] for r in rows if r["status"] == "missing"}),
            "total": len(rows)}


def summary_line(d):
    """The one-line morning summary, e.g. 'ERP production 07-Dec: 34 rolls — 29 ✓, 2 ◐, 1 ⚠, 2 ❌ (loom 6, loom 22)'."""
    c = d["counts"]
    disp = [(c.get("verified", 0), "✓"), (c.get("estimate", 0), "◐"), (c.get("missing", 0), "⚠"),
            (c.get("off", 0), "❌"), (c.get("above", 0), "ℹ")]
    parts = ", ".join(f"{n} {ic}" for n, ic in disp if n)
    tail = ""
    if d["off_looms"]:
        tail = " (" + ", ".join("loom %s" % b for b in d["off_looms"]) + ")"
    return f"ERP production {date.fromisoformat(d['date']):%d-%b}: {d['total']} rolls — {parts}{tail}"


def prodverify_report(con, cfg, d0=None, d1=None):
    """The per-roll ERP production check as a downloadable Report (PDF / CSV / Excel). A single day or a From/To range."""
    from ..reports import Report
    d = production_status(con, cfg, d_from=d0, d_to=d1) if (d0 or d1) else production_status(con, cfg)
    cols = ["Loom", "ERP date", "ERP m", "Scoreboard m", "Folding m", "Diff m", "Diff %", "Run diff m", "Status", "Reason"]

    def g(v):
        return "–" if v is None else v
    rows = [[r["loom"], r["erp_date"], r["erp_m"], g(r["scoreboard_m"]), g(r["folding_m"]), g(r["diff_m"]),
             ("–" if r["diff_pct"] is None else f'{r["diff_pct"]:+.1f}%'), g(r["running_diff_m"]),
             _ICON.get(r["status"], r["status"]), r["reason"]] for r in d["rows"]]
    c = d["counts"]
    span = d["from"] if (not d.get("range")) else f'{d["from"]} to {d["to"]}'
    summary = [f"ERP production check — {span or d['date']}" + ("" if d["folding_on"] else " (folding off: ERP vs scoreboard)") + ".",
               f"{d['total']} roll(s): {c['verified']} ✓, {c['estimate']} ◐, {c['missing']} ⚠, {c['off']} ❌, {c['above']} ℹ.",
               "Diff is ERP minus folding (or the scoreboard when there is no form); negative = ERP below the real count. "
               "Run diff = cumulative ERP − scoreboard per loom over the range (so a noisy single roll is read with its neighbours)."]
    return Report("ERP production check", cols, rows, summary)
