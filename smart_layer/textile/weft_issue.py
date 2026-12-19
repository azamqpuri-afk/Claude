"""
Weft-issue limit check (0.24): has the ERP issued MORE weft yarn to the looms than the scoreboard's production can
account for?

The mill plans weft weight at a COUNT MARGIN (a 54s yarn is weighed at ~53), and the issued weft should never exceed
that. So for each loom-day we compute the planned weft weight from the scoreboard's own metres and style, at the
contract's margin count, and compare the family's 7-day plan against the family's 7-day net weft issued to looms.

  plan kg (loom-day) = scoreboard metres x ppi x width_in / (margin_count x m_per_kg)

where m_per_kg follows the mill's weft hank ([weft_check].hank_yards: 840 textile-standard, Dost uses 800 - see
textile/yarn.py). Earlier builds hardwired the 840 hank, which ran ~5% low for a mill weighing on 800.

ppi and width come from the loom's style (loom_styles, matched by loom_monitor.style; its description is parsed as a
fallback). The margin count comes from the contract on the loom that day (weft_margin_count), with a config fallback
by count and a per-contract override for doubled yarn. Yarn codes are grouped into families (how the ERP books the
issues), with an alias map. All mill specifics live in config / the mapping - nothing here is ERP-specific.

Nothing is written back; this only reads what Smart Layer already syncs.
"""

import re
from datetime import date, timedelta

from .yarn import weft_m_per_kg          # the mill's weft hank basis (metres of 1-Ne yarn per kg; 840 vs Dost's 800)
from ..dates import dmy, dmy_time

BAG_KG = 45.36


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _loom_no(v):
    ds = re.findall(r"\d+", str(v or ""))
    return int(ds[0]) if ds else None


def parse_style(desc):
    """ppi + width (inches) + weft count from a style description like '76x66/31x36=118"' or '50x42/36DOUBx36DOUB 46"'.
    EPIxPPI / WARPxWEFT = WIDTH. Returns {} when it can't be read."""
    t = str(desc or "")
    out = {}
    m = re.search(r"(\d+)\s*[xX]\s*(\d+)", t)             # EPI x PPI
    if m:
        out["picks_per_inch"] = float(m.group(2))
    m = re.search(r"/\s*(\d+)\D*[xX]\D*(\d+)", t)          # WARP x WEFT (digits may be followed by DOUB/pc/ctn)
    if m:
        out["warp_count"], out["weft_count"] = float(m.group(1)), float(m.group(2))
    m = re.search(r"=\s*(\d+(?:\.\d+)?)", t) or re.search(r"(\d+(?:\.\d+)?)\s*\"", t)   # width: after '=' or before the inch mark
    if m:
        out["width_in"] = float(m.group(1))
    return out


def _styles(con):
    """style_code -> {picks_per_inch, width_in, weft_count, description}, from loom_styles, filling gaps by parsing the
    description. A style with no ppi or no width after that is returned incomplete (the caller suppresses its plan)."""
    out = {}
    try:
        for code, desc, ppi, wc, warp, width, waste in con.execute(
                "SELECT style_code, description, picks_per_inch, weft_count, warp_count, width_in, waste_pct FROM loom_styles"):
            d = {"description": desc, "picks_per_inch": _num(ppi), "weft_count": _num(wc), "width_in": _num(width)}
            if d["picks_per_inch"] is None or d["width_in"] is None:
                for k, v in parse_style(desc).items():
                    d[k] = d.get(k) if d.get(k) is not None else v
            out[str(code)] = d
    except Exception:
        pass
    return out


def _style_for(styles, raw):
    """Resolve a loom_monitor.style value to a style dict: by code first, else by parsing the value as a description."""
    if raw is None:
        return None
    s = styles.get(str(raw))
    if s is None:
        p = parse_style(raw)
        s = p or None
    return s


def _contracts(con):
    out = {}
    try:
        for cn, wy, wc, wm, ppi, width in con.execute(
                "SELECT contract_no, weft_yarn, weft_count, weft_margin_count, picks_per_inch, width_in FROM contracts"):
            out[str(cn)] = {"weft_yarn": (str(wy) if wy is not None else None), "weft_count": _num(wc),
                            "weft_margin_count": _num(wm), "picks_per_inch": _num(ppi), "width_in": _num(width)}
    except Exception:
        pass
    return out


def _loom_contract_timeline(con):
    """loom_code -> [(prod_date, contract_no)] ascending, so the contract on a loom on any date = the last entry <= it."""
    tl = {}
    try:
        for lc, d, cn in con.execute(
                "SELECT loom_code, prod_date, contract_no FROM loom_production WHERE contract_no IS NOT NULL "
                "ORDER BY loom_code, prod_date"):
            tl.setdefault(str(lc), []).append((str(d)[:10], str(cn)))
    except Exception:
        pass
    return tl


def _contract_on(tl, loom_code, d):
    rows = tl.get(str(loom_code)) or []
    found = None
    for pd, cn in rows:
        if pd <= d:
            found = cn
        else:
            break
    return found


def _family_map(g):
    """yarn code -> family name, from [weft_check] families (a code not listed is its own family)."""
    fam = {}
    for name, codes in (g.get("families") or {}).items():
        for c in codes:
            fam[str(c)] = str(name)
    return fam


def _alias(g):
    return {str(k): str(v) for k, v in (g.get("yarn_alias") or {}).items()}


def _lookup(mapping, *keys):
    """A count/packing map keyed by the ERP count or the family name; tries each key as given, as an int, and as a
    float string. Returns a float or None."""
    mapping = mapping or {}
    norm = {str(k): v for k, v in mapping.items()}
    for key in keys:
        if key is None:
            continue
        for cand in (str(key), (str(int(key)) if isinstance(key, (int, float)) else None)):
            if cand is not None and cand in norm:
                return _num(norm[cand])
    return None


def _counts_for(g, contract, c, family, style):
    """The three planning counts for a loom-day: (actual, factory, contract-margin). base = the ERP weft count (from
    the contract, else the style). actual from the actual_counts map (else base); factory from factory_counts (else
    actual); contract margin from the override, else the contract's own, else the actual count."""
    base = (c.get("weft_count") if c else None) or (style.get("weft_count") if style else None)
    actual = _lookup(g.get("actual_counts"), base, family) or base
    factory = _lookup(g.get("factory_counts"), base, family) or actual
    override = _lookup(g.get("contract_margin_override"), contract)
    margin = override or (c.get("weft_margin_count") if c else None) or actual
    return actual, factory, margin


def _bags_cones(kg, bag_kg, cpb):
    """kg as whole bags + cones (cone kg = bag kg / cones_per_bag), signed. Returns a short text and the parts."""
    if not bag_kg:
        return {"bags": 0, "cones": 0, "text": f"{round(kg):,} kg"}
    sign = -1 if kg < 0 else 1
    a = abs(kg)
    bags = int(a // bag_kg)
    cone_kg = (bag_kg / cpb) if cpb else 0
    cones = int(round((a - bags * bag_kg) / cone_kg)) if cone_kg else 0
    parts = []
    if bags:
        parts.append(f"{bags} bag" + ("s" if bags != 1 else ""))
    if cones:
        parts.append(f"{cones} cone" + ("s" if cones != 1 else ""))
    text = ("-" if sign < 0 else "") + (" ".join(parts) or "0 bags")
    return {"bags": sign * bags, "cones": sign * cones, "text": text}


def _plan(con, cfg, lo, hi, basis, styles, contracts, tl, fam, alias):
    """Per family over [lo, hi], the plan kg at the actual / factory / contract-margin counts, on one BASIS:
    'scb' uses the scoreboard's metres (loom_monitor) and the style's ppi/width; 'erp' uses the ERP's own woven
    metres (loom_production) and the contract's ppi/width. Same counts either way. Returns {family: {...}}."""
    g = cfg["weft_check"]
    mpk = weft_m_per_kg(cfg)              # metres of 1-Ne weft per kg (follows [weft_check].hank_yards: 840, Dost 800)

    def family_of(code):
        if code is None:
            return None
        return fam.get(alias.get(str(code), str(code)), alias.get(str(code), str(code)))

    acc = {}

    def bucket(f):
        return acc.setdefault(f, {"metres": 0.0, "actual": 0.0, "factory": 0.0, "margin": 0.0,
                                  "incomplete": False, "looms": {}, "missing_styles": set(), "codes": set()})
    if basis == "erp":
        rows = con.execute("SELECT prod_date, loom_code, SUM(meters), MAX(contract_no) FROM loom_production "
                           "WHERE prod_date BETWEEN ? AND ? GROUP BY prod_date, loom_code", (lo, hi)).fetchall()
    else:
        rows = con.execute("SELECT read_date, loom_code, SUM(meters), MAX(style) FROM loom_monitor "
                           "WHERE read_date BETWEEN ? AND ? GROUP BY read_date, loom_code", (lo, hi)).fetchall()
    for rd, lc, meters, tag in rows:
        m = _num(meters)
        if not m:
            continue
        style = None if basis == "erp" else tag
        contract = (str(tag) if basis == "erp" and tag else None) or _contract_on(tl, lc, str(rd)[:10])
        c = contracts.get(str(contract)) if contract else None
        weft = c.get("weft_yarn") if c else None
        f = family_of(weft) or family_of(style) or "unknown"
        b = bucket(f)
        if weft:
            b["codes"].add(str(alias.get(str(weft), weft)))
        if basis == "erp":                                    # the ERP basis uses the contract's own construction
            ppi, width = (c.get("picks_per_inch") if c else None), (c.get("width_in") if c else None)
        else:
            st = _style_for(styles, style) or {}
            ppi, width = st.get("picks_per_inch"), st.get("width_in")
        actual, factory, margin = _counts_for(g, contract, c, f, (_style_for(styles, style) or {}))
        if not ppi or not width or not (actual and factory and margin):
            b["incomplete"] = True
            if style:
                b["missing_styles"].add(str(style))
            continue
        num = m * ppi * width / mpk       # kg/m = ppi x width / (count x mpk); the margin count is divided in below
        b["metres"] += m
        b["actual"] += num / actual
        b["factory"] += num / factory
        b["margin"] += num / margin
        n = _loom_no(lc)
        if n is not None:
            b["looms"][n] = round(b["looms"].get(n, 0.0) + num / factory, 1)
    return acc


def _line_cpb(con, lo, hi, fam, alias):
    """family -> cones per bag, from the weft issue lines' own CONE_PBAG (the value carrying the most bags wins);
    the config map is the fallback in weft_issue when a family has no line packing."""
    def family_of(code):
        return fam.get(alias.get(str(code), str(code)), alias.get(str(code), str(code))) if code is not None else None
    tally = {}
    try:
        for yc, cpb, bags in con.execute(
                "SELECT yarn_code, cones_per_bag, SUM(COALESCE(bags,0)) FROM yarn_movements WHERE move_type = 'to_looms' "
                "AND cones_per_bag IS NOT NULL AND move_date BETWEEN ? AND ? GROUP BY yarn_code, cones_per_bag", (lo, hi)):
            f = family_of(yc)
            if f is None or not cpb:
                continue
            tally.setdefault(f, {})[_num(cpb)] = tally.setdefault(f, {}).get(_num(cpb), 0) + (bags or 0)
    except Exception:
        pass
    return {f: max(d.items(), key=lambda kv: kv[1])[0] for f, d in tally.items() if d}


def _issued(con, cfg, lo, hi, fam, alias):
    """Net weft kg issued to looms per family over [lo, hi] (to_looms minus from_looms)."""
    def family_of(code):
        if code is None:
            return None
        return fam.get(alias.get(str(code), str(code)), alias.get(str(code), str(code)))
    out = {}
    try:
        for yc, mv, kg in con.execute(
                "SELECT yarn_code, move_type, SUM(kg) FROM yarn_movements WHERE move_type IN ('to_looms','from_looms') "
                "AND move_date BETWEEN ? AND ? GROUP BY yarn_code, move_type", (lo, hi)):
            f = family_of(yc)
            if f is None:
                continue
            out[f] = out.get(f, 0.0) + ((kg or 0) if mv == "to_looms" else -(kg or 0))
    except Exception:
        pass
    return out


def weft_issue(con, cfg, as_of=None):
    """The weft-issue check. Over the rolling window: per weft family, the scoreboard plan at three counts (actual /
    factory / contract-margin) vs the net weft kg issued to looms. ACTION when the issue exceeds the FACTORY-count
    plan by over a bag (the factory count is the mill's issue limit). Also a surplus/deficit vs the contract-margin
    allowance, run from start_date, shown in kg and bags+cones. Pure read."""
    g = cfg["weft_check"]
    as_of = as_of or date.today()
    win = int(g.get("window_days", 7) or 7)
    lo = (as_of - timedelta(days=win - 1)).isoformat()
    hi = as_of.isoformat()
    bag_kg = float(g.get("bag_kg", BAG_KG) or BAG_KG)
    min_excess = float(g.get("min_excess_kg", BAG_KG) or BAG_KG)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    styles, contracts, tl, fam, alias = _styles(con), _contracts(con), _loom_contract_timeline(con), _family_map(g), _alias(g)
    scb = _plan(con, cfg, lo, hi, "scb", styles, contracts, tl, fam, alias)      # ACTION is on the scoreboard basis
    erp = _plan(con, cfg, lo, hi, "erp", styles, contracts, tl, fam, alias)      # shown alongside (ERP woven metres)
    issued_w = _issued(con, cfg, lo, hi, fam, alias)
    run_from = str(g.get("start_date") or "")[:10] or (as_of.replace(month=1, day=1).isoformat())
    run_scb = _plan(con, cfg, run_from, hi, "scb", styles, contracts, tl, fam, alias)   # surplus vs contract, from the anchor
    issued_r = _issued(con, cfg, run_from, hi, fam, alias)
    line_cpb = _line_cpb(con, run_from, hi, fam, alias)     # cones/bag from the issue lines (config is the fallback)

    fams = []
    for f in sorted(set(scb) | set(erp) | set(issued_w)):
        b = scb.get(f, {})
        e = erp.get(f, {})
        actual, factory, margin = round(b.get("actual", 0)), round(b.get("factory", 0)), round(b.get("margin", 0))
        issued = round(issued_w.get(f, 0))
        vs_factory = issued - factory
        run_margin, run_issued = round(run_scb.get(f, {}).get("margin", 0)), round(issued_r.get(f, 0))
        surplus = run_margin - run_issued                   # + = allowance left under the contract margin; - = over
        codes = sorted(c for c in (b.get("codes", set()) | e.get("codes", set())) if c and c != "?")
        cpb = line_cpb.get(f) or _lookup(g.get("cones_per_bag"), f) or _lookup(g.get("cones_per_bag"), codes[0] if codes else None)
        incomplete = b.get("incomplete", False)
        fams.append({
            "family": f, "metres": round(b.get("metres", 0)), "erp_metres": round(e.get("metres", 0)), "yarn_codes": codes,
            "plan_actual_kg": actual, "plan_factory_kg": factory, "plan_margin_kg": margin,
            "plan_factory_erp_kg": round(e.get("factory", 0)), "plan_margin_erp_kg": round(e.get("margin", 0)),
            "issued_kg": issued, "issued_bags": _bags_cones(issued, bag_kg, cpb)["text"],
            "vs_factory_kg": vs_factory,
            "over": bool((not incomplete) and factory > 0 and vs_factory > min_excess),
            "surplus_kg": surplus, "surplus_bags": _bags_cones(surplus, bag_kg, cpb)["text"], "surplus_from": run_from,
            "incomplete": incomplete, "missing_styles": sorted(b.get("missing_styles", set())),
            "looms": sorted(({"loom": names.get(_code_of(names, n), str(n)), "loom_no": n, "plan_kg": p}
                             for n, p in b.get("looms", {}).items()), key=lambda x: x["loom_no"]),
        })
    fams.sort(key=lambda x: (not x["over"], -x["vs_factory_kg"]))
    return {"from": lo, "to": hi, "window_days": win, "min_excess_kg": min_excess, "bag_kg": bag_kg,
            "families": fams, "flagged": sum(1 for x in fams if x["over"]),
            "incomplete": sum(1 for x in fams if x["incomplete"])}


def _code_of(names, n):
    for code, nm in names.items():
        ds = re.findall(r"\d+", str(nm or code or ""))
        if ds and int(ds[0]) == n:
            return code
    return None


def weft_monthly(con, cfg, as_of=None):
    """Per weft family, a month-by-month surplus/deficit vs the contract allowance, on both bases (scoreboard metres
    and the ERP's own woven metres), from [weft_check].start_date (or this year) to `as_of`. For the Weaving table."""
    g = cfg["weft_check"]
    as_of = as_of or date.today()
    styles, contracts, tl, fam, alias = _styles(con), _contracts(con), _loom_contract_timeline(con), _family_map(g), _alias(g)
    anchor = str(g.get("start_date") or "")[:10] or as_of.replace(month=1, day=1).isoformat()
    y, m = int(anchor[:4]), int(anchor[5:7])
    months, fams = [], {}
    while (y, m) <= (as_of.year, as_of.month):
        first = date(y, m, 1)
        last = min(as_of, (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))
        mk = f"{y:04d}-{m:02d}"
        months.append(mk)
        lo, hi = first.isoformat(), last.isoformat()
        scb = _plan(con, cfg, lo, hi, "scb", styles, contracts, tl, fam, alias)
        erp = _plan(con, cfg, lo, hi, "erp", styles, contracts, tl, fam, alias)
        iss = _issued(con, cfg, lo, hi, fam, alias)
        for f in set(scb) | set(erp) | set(iss):
            issued = round(iss.get(f, 0))
            fams.setdefault(f, []).append({
                "month": mk, "issued_kg": issued,
                "plan_margin_scb_kg": round(scb.get(f, {}).get("margin", 0)),
                "plan_margin_erp_kg": round(erp.get(f, {}).get("margin", 0)),
                "surplus_scb_kg": round(scb.get(f, {}).get("margin", 0)) - issued,
                "surplus_erp_kg": round(erp.get(f, {}).get("margin", 0)) - issued})
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return {"from": anchor, "to": as_of.isoformat(), "months": months,
            "families": [{"family": f, "rows": rows} for f, rows in sorted(fams.items())]}


def weft_issue_report(con, cfg, day=None):
    """The weft-issue check as a downloadable Report."""
    from ..reports import Report
    d = weft_issue(con, cfg, day)
    cols = ["Weft family", "Scb m", "Plan@actual", "Plan@factory", "Plan@margin", "Plan@factory (ERP)",
            "Issued kg", "vs factory", "vs contract", "Status"]
    rows = []
    for f in d["families"]:
        status = ("PLAN INCOMPLETE" if f["incomplete"] else ("OVER" if f["over"] else "ok"))
        rows.append([f["family"], f["metres"], f["plan_actual_kg"], f["plan_factory_kg"], f["plan_margin_kg"],
                     f["plan_factory_erp_kg"], f["issued_kg"],
                     (f["vs_factory_kg"] if f["vs_factory_kg"] <= 0 else "+%d" % f["vs_factory_kg"]),
                     f["surplus_bags"], status])
    summary = [f"Weft-issue check — {dmy(d['from'])} to {dmy(d['to'])} (rolling {d['window_days']} days)",
               f"{d['flagged']} weft family(ies) issued more than the factory-count plan by over 1 bag; "
               f"surplus vs the contract allowance runs from {d['families'][0]['surplus_from'] if d['families'] else '-'}"]
    return Report("Weft-issue check", cols, rows, summary)
