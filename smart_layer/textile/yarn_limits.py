"""
Yarn-issue limits per contract (0.25.6 item 13) - ALERT ONLY, never blocking. ERP read-only.

For each running contract the allowed yarn is, per side (warp / weft):

    allowed_kg = CONT_QTY (metres) x WEIGHT (pounds per metre) x 0.4536 x (1 + waste)

CONT_QTY is the contracted metres (contracts.ordered_meters). WEIGHT is the mill's own stated per-metre weight from
the ERP (contracts.warp_weight_lb_m / weft_weight_lb_m when the mapping provides them); when a weight is blank/zero it
is COMPUTED from the construction (ends/picks per inch, width, count) on the mill's hank basis and the row is marked
"weight computed". The issued yarn is warp = to_sizer - from_sizer, weft = to_looms - from_looms (kg). We alert at
`warn_pct` and at 100% of the allowed, for warp and weft separately; when woven metres exceed CONT_QTY; and when
CONT_QTY or a weight is missing on a running contract. Nothing is ever blocked and nothing is written to the ERP.

Generic: counts, weights and the metres column all come from config / the canonical contracts + yarn_movements.
"""

from .yarn import weft_m_per_kg
from ..reports import Report

ISSUE_TYPES = ("to_sizer", "from_sizer", "to_looms", "from_looms")


def enabled(cfg):
    try:
        return bool(cfg["yarn_limits"].get("enabled", True))
    except Exception:
        return False


def _has_col(con, table, col):
    if not col:
        return False
    try:
        return any(r[1] == col for r in con.execute(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def positions(con, cfg, as_of=None):
    """Per running contract: allowed vs issued warp and weft kg, the %s, woven vs CONT_QTY, and the alert flags. Rows
    with no activity are left out; the rest are sorted alert-first then by the worst side %."""
    from datetime import date, timedelta
    y = cfg["yarn_limits"]
    waste = _f(y.get("waste_pct", 5.0)) / 100.0
    warn = _f(y.get("warn_pct", 90.0)) or 90.0
    lb = _f(y.get("lb_to_kg", 0.4536)) or 0.4536
    active_days = int(y.get("active_days", 60) or 60)
    wwf, wef = y.get("warp_weight_field", "warp_weight_lb_m"), y.get("weft_weight_field", "weft_weight_lb_m")
    qf = y.get("qty_field", "ordered_meters") or "ordered_meters"
    ne = weft_m_per_kg(cfg)
    has_ww, has_we = _has_col(con, "contracts", wwf), _has_col(con, "contracts", wef)
    hi = as_of.isoformat() if hasattr(as_of, "isoformat") else (str(as_of)[:10] if as_of else date.today().isoformat())
    try:
        cutoff = (date.fromisoformat(hi) - timedelta(days=active_days)).isoformat()
    except Exception:
        cutoff = ""

    # issued kg per contract per side, woven metres, and the last PRODUCTION date (what "active" means - a finished
    # contract whose weight is wrong must never raise a %-alert or a push).
    mv, woven, prod_last = {}, {}, {}
    for c, mt, kg in con.execute(f"SELECT contract_no, move_type, COALESCE(SUM(kg),0) FROM yarn_movements "
                                 f"WHERE move_type IN {ISSUE_TYPES} GROUP BY contract_no, move_type"):
        mv.setdefault(str(c), {})[mt] = _f(kg)
    for c, mx, sm in con.execute("SELECT contract_no, MAX(prod_date), COALESCE(SUM(meters),0) FROM loom_production "
                                 "GROUP BY contract_no"):
        woven[str(c)] = _f(sm)
        prod_last[str(c)] = str(mx or "")

    cols = ["contract_no", qf, "ends_per_inch", "picks_per_inch", "width_in", "warp_count", "weft_count",
            "party_name", "quality"]
    if has_ww:
        cols.append(wwf)
    if has_we:
        cols.append(wef)
    rows = []
    for row in con.execute(f"SELECT {','.join(cols)} FROM contracts"):
        r = dict(zip(cols, row))
        c = str(r["contract_no"])
        m = mv.get(c, {})
        warp_issued = _f(m.get("to_sizer")) - _f(m.get("from_sizer"))
        weft_issued = _f(m.get("to_looms")) - _f(m.get("from_looms"))
        wov = woven.get(c, 0.0)
        if warp_issued <= 0 and weft_issued <= 0 and wov <= 0:
            continue                                           # no activity -> not a running contract
        ordered = _f(r.get(qf))
        epi, ppi, width = _f(r.get("ends_per_inch")), _f(r.get("picks_per_inch")), _f(r.get("width_in"))
        wcount, fcount = _f(r.get("warp_count")), _f(r.get("weft_count"))

        def weight(stored, amt_per_inch, count):
            w = _f(stored)
            if w > 0:
                return w, True, False                          # the ERP's own stated weight (pounds / metre)
            if amt_per_inch and width and count and ne:        # compute from the construction (greige), NOT limit-checked
                return (amt_per_inch * width / (ne * count)) / lb, False, True
            return 0.0, False, False

        warp_w, warp_erp, warp_comp = weight(r.get(wwf), epi, wcount)
        weft_w, weft_erp, weft_comp = weight(r.get(wef), ppi, fcount)
        allowed_warp = ordered * warp_w * lb * (1 + waste) if (ordered and warp_w) else 0.0
        allowed_weft = ordered * weft_w * lb * (1 + waste) if (ordered and weft_w) else 0.0
        # a %-alert is raised ONLY when the weight came from the ERP (a computed weight is unvalidated, so it is shown
        # as "weight not in ERP - limit not checked", never as a %-over)
        warp_pct = (100.0 * warp_issued / allowed_warp) if (allowed_warp and warp_erp) else None
        weft_pct = (100.0 * weft_issued / allowed_weft) if (allowed_weft and weft_erp) else None
        active = bool(cutoff and prod_last.get(c, "") >= cutoff)

        flags, limit_hit = [], False
        for side, pct in (("warp", warp_pct), ("weft", weft_pct)):
            if pct is not None and pct >= 100:
                flags.append(f"{side} ≥100%")
                limit_hit = True
            elif pct is not None and pct >= warn:
                flags.append(f"{side} ≥{warn:.0f}%")
                limit_hit = True
        if ordered and wov > ordered:
            flags.append("woven > quantity")
            limit_hit = True
        if not ordered:
            flags.append("no contract quantity")
        if not warp_erp or not weft_erp:
            flags.append("weight not in ERP — limit not checked")
        rows.append({"contract": c, "party": r.get("party_name") or "", "quality": r.get("quality") or "",
                     "ordered_m": round(ordered, 1), "woven_m": round(wov, 1),
                     "warp_weight": round(warp_w, 4), "weft_weight": round(weft_w, 4),
                     "warp_computed": warp_comp, "weft_computed": weft_comp,
                     "allowed_warp_kg": round(allowed_warp, 1), "allowed_weft_kg": round(allowed_weft, 1),
                     "warp_issued_kg": round(warp_issued, 1), "weft_issued_kg": round(weft_issued, 1),
                     "warp_pct": (round(warp_pct, 1) if warp_pct is not None else None),
                     "weft_pct": (round(weft_pct, 1) if weft_pct is not None else None),
                     "flags": flags, "active": active, "limit_hit": bool(limit_hit and active),
                     "alert": bool(flags and active)})
    rows.sort(key=lambda r: (not r["alert"], -max(r["warp_pct"] or 0, r["weft_pct"] or 0)))
    return {"rows": rows, "alerts": [r for r in rows if r["alert"]], "count": sum(1 for r in rows if r["limit_hit"]),
            "warn_pct": warn, "as_of": hi,
            "weights_computed": any(r["warp_computed"] or r["weft_computed"] for r in rows)}


def crossings(con, cfg, as_of=None):
    """The (contract, side) pairs that are at or over 100% of the allowed, for the one-shot 100%-crossing push. Only
    active contracts; the caller remembers which were already pushed so each fires once."""
    out = []
    for r in positions(con, cfg, as_of)["alerts"]:
        for side, pct in (("warp", r["warp_pct"]), ("weft", r["weft_pct"])):
            if pct is not None and pct >= 100:
                out.append({"contract": r["contract"], "side": side, "party": r["party"], "pct": pct,
                            "allowed_kg": r[f"allowed_{side}_kg"], "issued_kg": r[f"{side}_issued_kg"]})
    return out


def count_line(con, cfg):
    """A one-line yarn-limit summary for the morning push (active contracts), split into over-limit / near / woven-over,
    or None when nothing is flagged / the module is off."""
    if not enabled(cfg):
        return None
    try:
        d = positions(con, cfg)
    except Exception:
        return None
    warn = d["warn_pct"]
    over = near = woven = 0
    for r in d["rows"]:
        if not r["active"]:
            continue
        pcts = [p for p in (r["warp_pct"], r["weft_pct"]) if p is not None]
        if any(p >= 100 for p in pcts):
            over += 1
        elif any(p >= warn for p in pcts):
            near += 1
        if "woven > quantity" in r["flags"]:
            woven += 1
    parts = []
    if over:
        parts.append(f"{over} over limit")
    if near:
        parts.append(f"{near} near (≥{warn:.0f}%)")
    if woven:
        parts.append(f"{woven} woven > quantity")
    return ("🧶 Yarn limits: " + ", ".join(parts) + ".") if parts else None


def report(con, cfg, as_of=None):
    """The yarn-issue-limit review as a downloadable Report (PDF / CSV / Excel)."""
    d = positions(con, cfg, as_of)
    cols = ["Contract", "Party", "Quality", "Qty (m)", "Woven (m)", "Warp alw", "Warp iss", "Warp %",
            "Weft alw", "Weft iss", "Weft %", "Flags"]
    rows = [[r["contract"], r["party"], r["quality"], r["ordered_m"], r["woven_m"], r["allowed_warp_kg"],
             r["warp_issued_kg"], (r["warp_pct"] if r["warp_pct"] is not None else ""), r["allowed_weft_kg"],
             r["weft_issued_kg"], (r["weft_pct"] if r["weft_pct"] is not None else ""),
             ", ".join(r["flags"])]
            for r in d["rows"]]
    summary = ["Yarn-issue limits per contract (alert only; the ERP is never touched). Allowed = contract metres × the "
               "weight (lb/m) × 0.4536 × (1 + waste).",
               f"{d['count']} running contract(s) at or over the {d['warn_pct']:.0f}% / 100% limit."]
    return Report("Yarn-issue limits", cols, rows, summary)
