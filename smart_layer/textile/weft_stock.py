"""
Weft LIVE STOCK per count (0.25.6 item 11).

The mill is treated as ONE POOL = godown + floor/looms; to_looms / from_looms are internal moves. From the physical
opening count ([weft_stock].opening_kg as of opening_date), per weft count label:

    pool_by_production   = opening + receipts - outs - scoreboard consumption      (all since the opening date)
    floor (on the looms) = (to_looms - from_looms) - scoreboard consumption
    godown_by_production = pool - floor

The godown-by-production is compared with the ERP's own godown stock (the yarn_stock 'weft' snapshot, converted cones
-> kg via the gully cone weights). diff = ERP - godown_by_production, a gain (+) or loss (-). Consumption is the
scoreboard weft (the item-J formula) at the owner's sheet basis - [weft_stock].ne_m_per_kg (1693.3) and waste_pct (5%)
- attributed per contract by weft_check, then grouped by the contract's weft count label.

Generic: counts, openings and the cone weights all come from config / the canonical tables; nothing mill-specific
lives here.
"""

from . import gully
from .weft_check import _attributed
from ..reports import Report
from ..dates import dmy


def _norm(s):
    return " ".join(str(s or "").strip().upper().split())


def _labeller(cfg):
    """A function count-label -> canonical label, applying [weft_stock].count_alias (normalised)."""
    alias = {_norm(k): str(v) for k, v in (cfg["weft_stock"].get("count_alias") or {}).items()}

    def lab(s):
        s = str(s or "").strip()
        return alias.get(_norm(s), s)
    return lab


def _code_to_label(con):
    """yarn_code -> its yarn name (the count/brand label), from the yarn movements master. First non-empty name wins."""
    out = {}
    try:
        for code, name in con.execute("SELECT yarn_code, yarn_name FROM yarn_movements WHERE yarn_name IS NOT NULL"):
            if code is not None:
                out.setdefault(str(code), str(name))
    except Exception:
        pass
    return out


def positions(con, cfg, as_of=None):
    """Per weft count label: opening, receipts, outs, consumption, pool, floor, godown-by-production, ERP godown (kg,
    converted) and the diff; plus an `alert` flag. Rows sorted worst-diff first. `as_of` bounds the consumption /
    movement window end (default: all)."""
    w = cfg["weft_stock"]
    lab = _labeller(cfg)
    gcfg = cfg["gully"] if "gully" in cfg.data else {}
    opening_date = str(w.get("opening_date") or "")
    since = opening_date[:10] or None
    opening = {lab(k): float(v or 0) for k, v in (w.get("opening_kg") or {}).items()}
    recv_types = set(w.get("receipt_types") or ["party_receipt", "from_sizer"])
    out_types = set(w.get("out_types") or ["party_return", "sale", "to_sizer"])

    def blank():
        return {"opening": 0.0, "receipts": 0.0, "outs": 0.0, "to_looms": 0.0, "from_looms": 0.0,
                "consumption": 0.0, "erp_godown": 0.0}
    acc = {}
    for label, kg in opening.items():
        acc.setdefault(label, blank())["opening"] += kg

    # yarn movements since the opening date, grouped by the yarn-name (count) label
    try:
        q = "SELECT yarn_name, move_type, COALESCE(SUM(kg),0) FROM yarn_movements WHERE kg IS NOT NULL"
        args = []
        if since:
            q += " AND move_date > ?"
            args.append(since)
        q += " GROUP BY yarn_name, move_type"
        for name, mt, kg in con.execute(q, args):
            label, kg = lab(name), float(kg or 0)
            a = acc.setdefault(label, blank())
            if mt in recv_types:
                a["receipts"] += kg
            elif mt in out_types:
                a["outs"] += kg
            elif mt == "to_looms":
                a["to_looms"] += kg
            elif mt == "from_looms":
                a["from_looms"] += kg
    except Exception:
        pass

    # scoreboard consumption (owner's sheet basis), per contract -> the contract's weft count label
    c2l = _code_to_label(con)
    cweft = {}
    try:
        for c, wy, wc in con.execute("SELECT contract_no, weft_yarn, weft_count FROM contracts"):
            label = c2l.get(str(wy)) if wy is not None else None
            cweft[str(c)] = lab(label if label else (wy if wy not in (None, "") else wc))
    except Exception:
        pass
    ne = float(w.get("ne_m_per_kg", 1693.3) or 1693.3)
    waste = float(w.get("waste_pct", 5.0) or 0) / 100.0
    hi = as_of.isoformat() if hasattr(as_of, "isoformat") else (str(as_of)[:10] if as_of else None)
    for cno, rd, kg in _attributed(con, cfg, ne=ne, waste=waste):
        if since and str(rd)[:10] <= since:
            continue
        if hi and str(rd)[:10] > hi:
            continue
        label = cweft.get(str(cno))
        if label:
            acc.setdefault(label, blank())["consumption"] += kg

    # ERP godown stock: the yarn_stock 'weft' snapshot, cones -> kg via the gully cone weights
    try:
        for cnt, cpb, cones in con.execute("SELECT count, cone_pbag, COALESCE(qty_cones,0) FROM yarn_stock WHERE section = 'weft'"):
            label = lab(cnt)
            per = gully.cone_kg(gcfg, str(cnt), cpb) if cones else 0
            acc.setdefault(label, blank())["erp_godown"] += float(cones or 0) * float(per or 0)
    except Exception:
        pass

    alert_pct = float(w.get("alert_pct", 2.0) or 0)
    alert_kg = float(w.get("alert_kg", 50.0) or 0)
    rows = []
    for label, a in acc.items():
        pool = a["opening"] + a["receipts"] - a["outs"] - a["consumption"]
        floor = (a["to_looms"] - a["from_looms"]) - a["consumption"]
        godown = pool - floor
        diff = a["erp_godown"] - godown                        # ERP minus our figure: gain (+) / loss (-)
        over_pct = a["consumption"] and abs(diff) > alert_pct / 100.0 * a["consumption"]
        alert = bool((over_pct and abs(diff) > alert_kg) or godown < 0)
        rows.append({"count": label, "opening": round(a["opening"], 1), "receipts": round(a["receipts"], 1),
                     "outs": round(a["outs"], 1), "consumption": round(a["consumption"], 1),
                     "pool": round(pool, 1), "floor": round(floor, 1), "godown": round(godown, 1),
                     "erp_godown": round(a["erp_godown"], 1), "diff": round(diff, 1), "alert": alert})
    rows.sort(key=lambda r: (not r["alert"], -abs(r["diff"])))
    totals = {"godown": round(sum(r["godown"] for r in rows), 1), "erp_godown": round(sum(r["erp_godown"] for r in rows), 1),
              "diff": round(sum(r["diff"] for r in rows), 1)}
    return {"opening_date": since, "rows": rows, "totals": totals, "alerts": [r for r in rows if r["alert"]]}


def enabled(cfg):
    try:
        return bool(cfg["weft_stock"].get("enabled") and cfg["weft_stock"].get("opening_kg"))
    except Exception:
        return False


def report(con, cfg, as_of=None):
    """The weft live-stock ledger as a downloadable Report (PDF / CSV / Excel)."""
    d = positions(con, cfg, as_of)
    cols = ["Count", "Opening", "Receipts", "Out", "Consumed", "Pool", "On looms", "Godown", "ERP godown", "Diff"]
    rows = [[r["count"], r["opening"], r["receipts"], r["outs"], r["consumption"], r["pool"], r["floor"],
             r["godown"], r["erp_godown"], ("%+.1f" % r["diff"]) + (" ⚠" if r["alert"] else "")] for r in d["rows"]]
    t = d["totals"]
    span = f"opening {dmy(d['opening_date'])}" if d["opening_date"] else "opening date not set"
    summary = [f"Weft live stock — {span}. ERP godown is converted to kg from the yarn-stock cones.",
               f"Godown by production {t['godown']:,.0f} kg vs ERP godown {t['erp_godown']:,.0f} kg "
               f"(net {t['diff']:+,.0f} kg). {len(d['alerts'])} count(s) need attention."]
    return Report("Weft live stock", cols, rows, summary)
