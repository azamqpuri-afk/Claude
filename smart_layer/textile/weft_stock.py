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


def _code(x):
    """A yarn code as a clean string: an ERP numeric code often arrives as a float ('18.0'), so drop a trailing '.0'."""
    s = str(x if x is not None else "").strip()
    return s[:-2] if s.endswith(".0") else s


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
            if code is not None and _code(code):
                out.setdefault(_code(code), str(name))
    except Exception:
        pass
    return out


_POS_CACHE = {}        # (store version, cfg fingerprint, as_of) -> positions ; changes only on a sync


def _pos_data_ver(con):
    # store-scoped (db path + latest sync time); None for an in-memory DB -> not cached (tests compute fresh)
    try:
        path = ""
        for _seq, name, fname in con.execute("PRAGMA database_list"):
            if name == "main":
                path = fname or ""
        if not path:
            return None
        row = con.execute("SELECT MAX(synced_at) FROM sync_log").fetchone()
        v = (row[0] if row else None) or None
        return (path, v) if v else None
    except Exception:
        return None


def _pos_cfg_fp(cfg):
    import json
    def sect(name):
        try:
            s = cfg[name]
            return dict(s) if hasattr(s, "items") else s
        except Exception:
            return None
    try:
        return json.dumps([sect("weft_stock"), sect("gully"), sect("weft_check")], sort_keys=True, default=str)
    except Exception:
        return None


def positions(con, cfg, as_of=None):
    """Memoised per data version (it changes only on a sync); a deep copy is returned so a caller can't corrupt the
    cache. No sync_log / in-memory DB -> computed fresh."""
    import copy as _copy
    ver = _pos_data_ver(con)
    fp = _pos_cfg_fp(cfg)
    key = (ver, fp, str(as_of))
    if ver is not None and fp is not None and key in _POS_CACHE:
        return _copy.deepcopy(_POS_CACHE[key])
    res = _positions(con, cfg, as_of=as_of)
    if ver is not None and fp is not None:
        _POS_CACHE[key] = res
        if len(_POS_CACHE) > 16:
            _POS_CACHE.pop(next(iter(_POS_CACHE)))
        return _copy.deepcopy(res)
    return res


def _positions(con, cfg, as_of=None):
    """Per weft count: opening, receipts, outs, consumption, pool, floor, godown-by-production, ERP godown (kg,
    converted) and the diff; plus an `alert` flag. Counts are grouped case/space-insensitively. Only WEFT counts are
    shown - those with an opening or any to_looms since the opening date; warp-only counts (to_sizer only) are left
    out. Consumption is attributed by the contract's WEFT YARN CODE (mapped through the same code->label map as the
    movements) at the yarn's measured actual count; contracts with no weft code are summed into `unmapped_kg` so
    nothing silently vanishes. Rows sorted alert-then-worst-diff. `as_of` bounds the window end (default: all)."""
    w = cfg["weft_stock"]
    lab = _labeller(cfg)
    gcfg = cfg["gully"] if "gully" in cfg.data else {}
    opening_date = str(w.get("opening_date") or "")
    since = opening_date[:10] or None
    recv_types = set(w.get("receipt_types") or ["party_receipt", "from_sizer"])
    out_types = set(w.get("out_types") or ["party_return", "sale", "to_sizer"])

    def blank(label):
        return {"label": label, "opening": 0.0, "opening_floor": 0.0, "receipts": 0.0, "outs": 0.0, "to_looms": 0.0,
                "from_looms": 0.0, "consumption": 0.0, "erp_godown": 0.0, "contracts": {}}
    acc = {}                                                   # normalised key -> accumulator (label = first seen)

    def bucket(raw):
        label = lab(raw)
        return acc.setdefault(_norm(label), blank(label))

    for k, v in (w.get("opening_kg") or {}).items():
        bucket(k)["opening"] += float(v or 0)
    for k, v in (w.get("opening_floor_kg") or {}).items():                 # weft already on the looms at the opening
        bucket(k)["opening_floor"] += float(v or 0)

    # yarn movements since the opening date, grouped by the yarn-name (count) label
    try:
        q = "SELECT yarn_name, move_type, COALESCE(SUM(kg),0) FROM yarn_movements WHERE kg IS NOT NULL"
        args = []
        if since:
            q += " AND move_date > ?"
            args.append(since)
        q += " GROUP BY yarn_name, move_type"
        for name, mt, kg in con.execute(q, args):
            a, kg = bucket(name), float(kg or 0)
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

    # scoreboard consumption (owner's sheet basis): attribute each contract strictly by its WEFT YARN CODE -> label
    # (the same code->name map as the movements; a spec-vs-issued code is redirected by [weft_stock].code_alias). A
    # code is NEVER resolved through a count number. The yarn's MEASURED ACTUAL count drives the kg. A contract whose
    # code resolves to no name is tracked as unmapped, listed by code so the owner can add an alias - never dropped.
    c2l = _code_to_label(con)
    code_alias = {_code(k): _code(v) for k, v in (w.get("code_alias") or {}).items()}
    cweft, ccode, count_override, cunmapped = {}, {}, {}, {}
    try:
        for c, wy, wc in con.execute("SELECT contract_no, weft_yarn, weft_count FROM contracts"):
            code = _code(wy)
            if code:
                code = code_alias.get(code, code)
                name = c2l.get(code)
            else:
                code, name = "(no code)", None
            if name:
                label = lab(name)
                cweft[str(c)] = _norm(label)
                ccode[str(c)] = code
                acc.setdefault(_norm(label), blank(label))
                ac = gully.actual_count_for(gcfg, label)
                if ac:
                    count_override[str(c)] = ac
            else:
                cunmapped[str(c)] = code                        # code has no issued movement / name -> needs an alias
    except Exception:
        pass
    ne = float(w.get("ne_m_per_kg", 1693.3) or 1693.3)
    waste = float(w.get("waste_pct", 5.0) or 0) / 100.0
    hi = as_of.isoformat() if hasattr(as_of, "isoformat") else (str(as_of)[:10] if as_of else None)
    unmapped = {}                                              # weft code -> {"code", "kg", "contracts"}
    stale = {}                                                 # contract -> {"contract", "label", "kg"} (finished contract)
    # since-guarded attribution: a December reading on a loom whose last ERP production is BEFORE the opening date is a
    # FINISHED contract carried forward (the loom has physically moved on) - never credit it; surface it as stale so the
    # weft it really wove is visible as unattributed, not booked onto a dead contract. max_gap_days=0 disables the extra
    # gap guard here (within the window, uncut cloth after the last roll correctly stays on that roll's contract).
    for cno, rd, kg, is_stale in _attributed(con, cfg, ne=ne, waste=waste, count_override=count_override,
                                             since=since, max_gap_days=0, with_stale=True):
        if (since and str(rd)[:10] <= since) or (hi and str(rd)[:10] > hi):
            continue
        key = cweft.get(str(cno))
        if is_stale:
            label = acc[key]["label"] if key and key in acc else (ccode.get(str(cno), "") or "")
            s = stale.setdefault(str(cno), {"contract": str(cno), "label": label, "kg": 0.0})
            s["kg"] += kg
        elif key and key in acc:
            acc[key]["consumption"] += kg
            acc[key]["contracts"][str(cno)] = acc[key]["contracts"].get(str(cno), 0.0) + kg
        elif str(cno) in cunmapped:
            code = cunmapped[str(cno)]
            u = unmapped.setdefault(code, {"code": code, "kg": 0.0, "contracts": set()})
            u["kg"] += kg
            u["contracts"].add(str(cno))

    # ERP godown stock: the yarn_stock 'weft' snapshot, cones -> kg via the gully cone weights
    try:
        for cnt, cpb, cones in con.execute("SELECT count, cone_pbag, COALESCE(qty_cones,0) FROM yarn_stock WHERE section = 'weft'"):
            per = gully.cone_kg(gcfg, str(cnt), cpb) if cones else 0
            bucket(cnt)["erp_godown"] += float(cones or 0) * float(per or 0)
    except Exception:
        pass

    opening_keys = {_norm(lab(k)) for k in (w.get("opening_kg") or {})} | \
                   {_norm(lab(k)) for k in (w.get("opening_floor_kg") or {})}
    alert_pct = float(w.get("alert_pct", 2.0) or 0)
    alert_kg = float(w.get("alert_kg", 50.0) or 0)
    rows = []
    for key, a in acc.items():
        # a WEFT count = in the opening list, issued to looms, or with consumption (its weft was booked under another
        # code); warp-only counts (to_sizer / receipts only, no looms, no consumption) stay out of the weft table.
        if key not in opening_keys and a["to_looms"] <= 0 and a["consumption"] <= 0 and a["opening_floor"] <= 0:
            continue
        # opening_floor (weft on the looms at the opening) sits in both pool and floor, so it nets out of the godown
        pool = a["opening"] + a["opening_floor"] + a["receipts"] - a["outs"] - a["consumption"]
        floor = a["opening_floor"] + (a["to_looms"] - a["from_looms"]) - a["consumption"]
        godown = pool - floor
        diff = a["erp_godown"] - godown                        # ERP minus our figure: gain (+) / loss (-)
        over_pct = a["consumption"] and abs(diff) > alert_pct / 100.0 * a["consumption"]
        alert = bool((over_pct and abs(diff) > alert_kg) or godown < 0)
        by_contract = sorted(({"contract": c, "code": ccode.get(c, ""), "kg": round(v, 1)}
                              for c, v in a["contracts"].items() if round(v, 1)),
                             key=lambda x: -abs(x["kg"]))
        rows.append({"count": a["label"], "opening": round(a["opening"], 1), "receipts": round(a["receipts"], 1),
                     "outs": round(a["outs"], 1), "consumption": round(a["consumption"], 1),
                     "pool": round(pool, 1), "floor": round(floor, 1), "godown": round(godown, 1),
                     "erp_godown": round(a["erp_godown"], 1), "diff": round(diff, 1), "alert": alert,
                     "contracts": by_contract})
    rows.sort(key=lambda r: (not r["alert"], -abs(r["diff"])))
    totals = {"godown": round(sum(r["godown"] for r in rows), 1), "erp_godown": round(sum(r["erp_godown"] for r in rows), 1),
              "diff": round(sum(r["diff"] for r in rows), 1)}
    unmapped_list = sorted(({"code": u["code"], "name": c2l.get(u["code"]) or "", "kg": round(u["kg"], 1),
                             "contracts": sorted(u["contracts"])} for u in unmapped.values()),
                           key=lambda u: -u["kg"])
    stale_list = sorted(({"contract": s["contract"], "label": s["label"], "kg": round(s["kg"], 1)}
                         for s in stale.values() if round(s["kg"], 1)), key=lambda s: -s["kg"])
    return {"opening_date": since, "rows": rows, "totals": totals, "alerts": [r for r in rows if r["alert"]],
            "unmapped_kg": round(sum(u["kg"] for u in unmapped.values()), 1),
            "unmapped_contracts": sum(len(u["contracts"]) for u in unmapped.values()), "unmapped": unmapped_list,
            "stale_kg": round(sum(s["kg"] for s in stale.values()), 1), "stale": stale_list}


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
