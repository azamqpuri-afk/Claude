"""
Loom efficiency by date, and the live/historic scoreboard view (items 29 & 30a).

Everything here reads data Smart Layer already syncs: ERP production (loom_production) and the loom monitor /
scoreboard (loom_monitor for finished shifts/days, loom_monitor_live for the running shift, loom_stops for the
sensor duplicate-timings check). All generic - no ERP-specific SQL. A mill with no monitor still gets the ERP
columns; the scoreboard columns just read blank.

ERP efficiency uses the same weighting as the daily report (EFF_AGG). Scoreboard efficiency is weighted by shift
time (run-time / shift-time), matching the Overview tile and the Weaving tab. Day vs night on the SCOREBOARD side
needs the monitor to report per shift (loom_monitor.shift); where it only gives a whole-day figure that column is
left blank rather than guessed.
"""

from datetime import date, timedelta

from ..reports.production import EFF_AGG, loom_sort_key

# scoreboard efficiency = run-time / shift-time across the rows, weighted by shift_sec (falling back to meters)
SCB_EFF = ("SUM(efficiency_pct * COALESCE(shift_sec, meters)) / "
           "NULLIF(SUM(CASE WHEN efficiency_pct IS NOT NULL THEN COALESCE(shift_sec, meters) END), 0)")


def _date_clause(col, d0, d1, dates):
    """(sql_fragment, params) for either a BETWEEN range or an explicit list of ticked dates."""
    if dates:
        ds = [d if isinstance(d, str) else d.isoformat() for d in dates]
        return f"{col} IN ({','.join('?' * len(ds))})", list(ds)
    return f"{col} BETWEEN ? AND ?", [d0.isoformat(), d1.isoformat()]


def _resolve_range(d0, d1, dates):
    if dates:
        ds = sorted(d if isinstance(d, str) else d.isoformat() for d in dates)
        return ds[0], ds[-1]
    return (d0 or (date.today() - timedelta(days=29))).isoformat(), (d1 or date.today()).isoformat()


def efficiency(con, cfg, d0=None, d1=None, dates=None):
    """Per-loom ERP vs scoreboard efficiency over a date range (or a set of ticked dates): efficiency %, metres,
    RPM and stops on each side. Sortable in the UI. Looms are the ones that actually wove or were monitored in the
    window (never the full LOOMS master, never phantom monitor-only channels)."""
    lo, hi = _resolve_range(d0, d1, dates)
    pc, pp = _date_clause("prod_date", d0 or date.fromisoformat(lo), d1 or date.fromisoformat(hi), dates)
    mc, mp = _date_clause("read_date", d0 or date.fromisoformat(lo), d1 or date.fromisoformat(hi), dates)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    erp = {r[0]: r for r in con.execute(
        f"SELECT loom_code, {EFF_AGG} AS eff, SUM(meters) AS m, MAX(prod_date) AS last, COUNT(DISTINCT prod_date) AS days "
        f"FROM loom_production WHERE {pc} GROUP BY loom_code", pp)}
    scb = {r[0]: r for r in con.execute(
        f"SELECT loom_code, {SCB_EFF} AS eff, SUM(meters) AS m, AVG(rpm) AS rpm, SUM(stops) AS stops "
        f"FROM loom_monitor WHERE {mc} GROUP BY loom_code", mp)}
    std = _standard_rpm(con)                                # loom_code -> standard RPM (latest period), item 30c
    real = set(erp)                                        # real looms = those with ERP production in the window
    monitor_only = sorted(set(scb) - real, key=loom_sort_key)   # monitor channels with no ERP production (shown, flagged)
    rows = []
    for code in sorted(real | set(scb), key=loom_sort_key):      # item AS: loom number ascending, numerically
        e, s = erp.get(code), scb.get(code)
        rows.append({
            "loom": names.get(code, code), "code": code,
            "erp_eff": round(e[1], 1) if e and e[1] is not None else None,
            "scb_eff": round(s[1], 1) if s and s[1] is not None else None,
            "meters": round(e[2] or 0) if e else 0,
            "scb_meters": round(s[2] or 0) if s else 0,
            "rpm": round(s[3]) if s and s[3] else None,
            "stops": round(s[4]) if s and s[4] else 0,
            "std_rpm": round(std[code]) if std.get(code) else None,
            "days": e[4] if e else 0, "last": e[3] if e else None,
            "monitor_only": code in set(monitor_only),
        })
    scb_avail = bool(scb)
    shed_erp = con.execute(f"SELECT {EFF_AGG} FROM loom_production WHERE {pc}", pp).fetchone()[0]
    real_only = " AND loom_code IN (SELECT DISTINCT loom_code FROM loom_production)"
    shed_scb = con.execute(f"SELECT {SCB_EFF} FROM loom_monitor WHERE {mc}{real_only}", mp).fetchone()[0] if scb_avail else None
    totals = {"erp_eff": round(shed_erp, 1) if shed_erp is not None else None,
              "scb_eff": round(shed_scb, 1) if shed_scb is not None else None,
              "meters": sum(r["meters"] for r in rows), "scb_meters": sum(r["scb_meters"] for r in rows)}
    return {"from": lo, "to": hi, "dates": (sorted(dates) if dates else None), "rows": rows, "totals": totals,
            "scoreboard_available": scb_avail, "monitor_only": monitor_only}


def efficiency_report(con, cfg, d0=None, d1=None, dates=None):
    """The per-loom efficiency table as a downloadable Report (CSV / PDF / xlsx)."""
    from ..reports import Report
    data = efficiency(con, cfg, d0, d1, dates)
    cols = ["Loom", "ERP eff %", "Scoreboard eff %", "Metres (ERP)", "Metres (scb)", "RPM", "Stops", "Days"]
    rows = [[r["loom"], r["erp_eff"], r["scb_eff"], r["meters"], r["scb_meters"], r["rpm"], r["stops"], r["days"]]
            for r in data["rows"]]
    t = data["totals"]
    span = ("dates " + ", ".join(data["dates"])) if data.get("dates") else f"{data['from']} to {data['to']}"
    summary = [f"Loom efficiency — {span}",
               f"Shed ERP {t['erp_eff'] if t['erp_eff'] is not None else '—'}% · "
               f"scoreboard {t['scb_eff'] if t['scb_eff'] is not None else '—'}% · "
               f"{t['meters']:,} m woven (ERP)"]
    return Report("Loom efficiency", cols, rows, summary)


def _standard_rpm(con):
    """loom_code -> the latest standard RPM from loom_standards (item 30c), or {} when not mapped. The ERP's
    loom-detail table often has only RPM filled (no real target), so this is shown as 'standard RPM', not a target."""
    try:
        out = {}
        for code, rpm in con.execute(
                "SELECT loom_code, standard_rpm FROM loom_standards WHERE standard_rpm IS NOT NULL "
                "ORDER BY from_date"):
            out[code] = rpm                                # later period wins (ordered by from_date)
        return out
    except Exception:
        return {}


def loom_days(con, cfg, code, d0=None, d1=None, dates=None):
    """One loom's day-by-day figures: ERP eff / metres (with a per-shift breakdown where the ERP records shift) and
    the scoreboard eff / metres / RPM / stops (per shift when the monitor reports it, else whole day)."""
    lo, hi = _resolve_range(d0, d1, dates)
    pc, pp = _date_clause("prod_date", d0 or date.fromisoformat(lo), d1 or date.fromisoformat(hi), dates)
    mc, mp = _date_clause("read_date", d0 or date.fromisoformat(lo), d1 or date.fromisoformat(hi), dates)
    name = dict(con.execute("SELECT loom_code, loom_name FROM looms")).get(code, code)
    erp = {}
    for d, sh, eff, m in con.execute(
            f"SELECT prod_date, COALESCE(shift,'-'), {EFF_AGG}, SUM(meters) FROM loom_production "
            f"WHERE loom_code = ? AND {pc} GROUP BY prod_date, shift", [code, *pp]):
        erp.setdefault(d, {"shifts": {}})["shifts"][sh] = {"eff": round(eff, 1) if eff is not None else None, "m": round(m or 0)}
    scb = {}
    for d, sh, eff, m, rpm, st in con.execute(
            f"SELECT read_date, COALESCE(shift,'-'), {SCB_EFF}, SUM(meters), AVG(rpm), SUM(stops) FROM loom_monitor "
            f"WHERE loom_code = ? AND {mc} GROUP BY read_date, shift", [code, *mp]):
        scb.setdefault(d, {})[sh] = {"eff": round(eff, 1) if eff is not None else None, "m": round(m or 0),
                                     "rpm": round(rpm) if rpm else None, "stops": round(st) if st else 0}
    out = []
    for d in sorted(set(erp) | set(scb), reverse=True):
        e, s = erp.get(d, {"shifts": {}}), scb.get(d, {})
        erp_eff = _agg_shift_eff(e["shifts"])
        scb_eff = _agg_shift_eff({k: {"eff": v["eff"], "m": v["m"]} for k, v in s.items()})
        out.append({"date": d, "erp_eff": erp_eff, "erp_m": sum(v["m"] for v in e["shifts"].values()),
                    "erp_shifts": e["shifts"],
                    "scb_eff": scb_eff, "scb_m": sum(v["m"] for v in s.values()),
                    "scb_rpm": next((v["rpm"] for v in s.values() if v.get("rpm")), None),
                    "scb_stops": sum(v["stops"] for v in s.values()), "scb_shifts": s})
    return {"loom": name, "code": code, "from": lo, "to": hi, "rows": out}


def _agg_shift_eff(shifts):
    """Metre-weighted efficiency across a loom's shifts for one day (a simple, robust combine for the drill)."""
    num = den = 0.0
    for v in shifts.values():
        if v.get("eff") is not None and v.get("m"):
            num += v["eff"] * v["m"]; den += v["m"]
    return round(num / den, 1) if den else (next((v["eff"] for v in shifts.values() if v.get("eff") is not None), None))


def scoreboard_date(con, cfg, day):
    """The scoreboard for one past date: per-loom efficiency split by shift where recorded, the mill day/night and
    whole-day totals, and the sensor duplicate-timings verdict for the day and night shifts of that date."""
    day = day or (date.today() - timedelta(days=1))
    ds = day.isoformat()
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    erp_shifts = _shift_set(con, "loom_production", "prod_date", ds)
    scb_shifts = _shift_set(con, "loom_monitor", "read_date", ds)
    looms = []
    erp = {(c, sh): (eff, m) for c, sh, eff, m in con.execute(
        f"SELECT loom_code, COALESCE(shift,'-'), {EFF_AGG}, SUM(meters) FROM loom_production WHERE prod_date = ? GROUP BY loom_code, shift", (ds,))}
    scb = {(c, sh): (eff, m, rpm, st) for c, sh, eff, m, rpm, st in con.execute(
        f"SELECT loom_code, COALESCE(shift,'-'), {SCB_EFF}, SUM(meters), AVG(rpm), SUM(stops) FROM loom_monitor WHERE read_date = ? GROUP BY loom_code, shift", (ds,))}
    codes = sorted({c for (c, _s) in erp} | {c for (c, _s) in scb}, key=loom_sort_key)   # item AS: numeric loom order
    for c in codes:
        row = {"loom": names.get(c, c), "code": c, "erp": {}, "scb": {}}
        for sh in erp_shifts:
            v = erp.get((c, sh))
            if v:
                row["erp"][sh] = {"eff": round(v[0], 1) if v[0] is not None else None, "m": round(v[1] or 0)}
        for sh in scb_shifts:
            v = scb.get((c, sh))
            if v:
                row["scb"][sh] = {"eff": round(v[0], 1) if v[0] is not None else None, "m": round(v[1] or 0),
                                  "rpm": round(v[2]) if v[2] else None, "stops": round(v[3]) if v[3] else 0}
        looms.append(row)
    totals = {"erp": {sh: _shed(con, "loom_production", "prod_date", ds, sh, EFF_AGG) for sh in erp_shifts},
              "scb": {sh: _shed(con, "loom_monitor", "read_date", ds, sh, SCB_EFF, real_only=True) for sh in scb_shifts},
              "erp_all": _shed(con, "loom_production", "prod_date", ds, None, EFF_AGG),
              "scb_all": _shed(con, "loom_monitor", "read_date", ds, None, SCB_EFF, real_only=True)}
    return {"date": ds, "erp_shifts": erp_shifts, "scb_shifts": scb_shifts, "looms": looms, "totals": totals,
            "scoreboard_available": bool(scb), "scb_has_shifts": scb_shifts != ["-"],
            "sensor": _sensor_for_date(con, cfg, day)}


def _shift_set(con, table, datecol, ds):
    rows = [r[0] or "-" for r in con.execute(f"SELECT DISTINCT shift FROM {table} WHERE {datecol} = ? ORDER BY 1", (ds,))]
    return rows or ["-"]


def _shed(con, table, datecol, ds, shift, agg, real_only=False):
    where = f"{datecol} = ?"
    params = [ds]
    if shift is not None:
        where += " AND COALESCE(shift,'-') = ?"; params.append(shift)
    if real_only:
        where += " AND loom_code IN (SELECT DISTINCT loom_code FROM loom_production)"
    v = con.execute(f"SELECT {agg} FROM {table} WHERE {where}", params).fetchone()[0]
    return round(v, 1) if v is not None else None


def trend(con, cfg, d0=None, d1=None):
    """Per-date shed ERP vs scoreboard efficiency AND metres over a range (default 30 days) - for the Compare view,
    where the owner picks the range, ticks dates, or adds any one date. Metres + range totals come back too, so the
    shed-average card can be a metre-weighted average over the range (or over the ticked dates) in the browser."""
    d1 = d1 or (date.today() - timedelta(days=1))
    d0 = d0 or (d1 - timedelta(days=29))
    lo, hi = d0.isoformat(), d1.isoformat()
    real_only = " AND loom_code IN (SELECT DISTINCT loom_code FROM loom_production)"
    erp = {r[0]: r for r in con.execute(
        f"SELECT prod_date, {EFF_AGG} AS eff, SUM(meters) AS m FROM loom_production WHERE prod_date BETWEEN ? AND ? GROUP BY prod_date", (lo, hi))}
    scb = {r[0]: r for r in con.execute(
        f"SELECT read_date, {SCB_EFF} AS eff, SUM(meters) AS m FROM loom_monitor WHERE read_date BETWEEN ? AND ?{real_only} GROUP BY read_date", (lo, hi))}
    days = sorted(set(erp) | set(scb))
    rows = [{"date": d,
             "erp": round(erp[d][1], 1) if erp.get(d) and erp[d][1] is not None else None,
             "scb": round(scb[d][1], 1) if scb.get(d) and scb[d][1] is not None else None,
             "erp_m": round(erp[d][2] or 0) if erp.get(d) else 0,
             "scb_m": round(scb[d][2] or 0) if scb.get(d) else 0} for d in days]
    shed_erp = con.execute(f"SELECT {EFF_AGG} FROM loom_production WHERE prod_date BETWEEN ? AND ?", (lo, hi)).fetchone()[0]
    shed_scb = con.execute(f"SELECT {SCB_EFF} FROM loom_monitor WHERE read_date BETWEEN ? AND ?{real_only}", (lo, hi)).fetchone()[0]
    # item 15: the metres card is ROLL-ALIGNED (cut-to-cut), the same basis as the roll check and the month check, so
    # Compare no longer over-reads the scoreboard by counting calendar days (uncut cloth at the end, month-end booked
    # ahead at the start). The plain calendar sums are kept as a secondary line. Efficiency stays as-is (different
    # definitions on each side) with a note.
    today = date.today()
    uncut_to = min(d1, today)
    per = _cut_to_cut_by_loom(con, lo, hi, uncut_to)
    ra_erp = sum(p["erp_m"] for p in per)
    ra_scb = sum(p["scb_m"] for p in per)
    ra_uncut = sum(p["uncut_m"] for p in per)
    totals = {"erp_eff": round(shed_erp, 1) if shed_erp is not None else None,
              "scb_eff": round(shed_scb, 1) if shed_scb is not None else None,
              "eff_note": "scoreboard and ERP efficiency are calculated differently",
              # roll-aligned metres (the card): agree with the roll / month checks
              "erp_m": ra_erp, "scb_m": ra_scb, "uncut_m": ra_uncut,
              "diff_m": ra_erp - ra_scb, "diff_pct": (round(100.0 * (ra_erp - ra_scb) / ra_scb, 1) if ra_scb else None),
              # plain calendar-day sums, kept as a secondary line
              "calendar": {"erp_m": sum(r["erp_m"] for r in rows), "scb_m": sum(r["scb_m"] for r in rows)}}
    return {"from": lo, "to": hi, "rows": rows, "totals": totals, "scoreboard_available": bool(scb)}


# ---- 0.24: month-end closing check + loom ledger (metres, ERP vs scoreboard) -----------------

def _month_bounds(month=None):
    """(first_day, last_day, 'YYYY-MM', 'Mon YYYY') for a 'YYYY-MM' string, defaulting to the PREVIOUS calendar month."""
    if month:
        y, m = int(month[:4]), int(month[5:7])
    else:
        t = date.today().replace(day=1) - timedelta(days=1)   # last day of the previous month
        y, m = t.year, t.month
    first = date(y, m, 1)
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return first, last, f"{y:04d}-{m:02d}", f"{first:%b %Y}"


def _mon_meters_by_loomno(con, lo, hi):
    """loom number -> scoreboard (loom_monitor) metres in [lo, hi], mapping monitor codes to the ERP loom by the audit
    key (code, else the number in the name). All widths, both shifts."""
    from ..audit.monitor import loom_key
    from ..reports.production import loom_sort_key  # noqa: F401 (kept for parity of imports)
    key = loom_key(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    import re
    num = {}
    for code, name in names.items():
        ds = re.findall(r"\d+", str(name or code or ""))
        if ds:
            num[code] = int(ds[0])
    out = {}
    for mc, m in con.execute("SELECT loom_code, SUM(meters) FROM loom_monitor WHERE read_date BETWEEN ? AND ? GROUP BY loom_code", (lo, hi)):
        erp_code = key(mc) or mc
        n = num.get(erp_code)
        if n is None:
            dd = re.findall(r"\d+", str(mc))
            n = int(dd[0]) if dd else None
        if n is not None:
            out[n] = (out.get(n, 0) or 0) + (m or 0)
    return out


def _mon_window(con, loom_no, d_from, d_to):
    """Scoreboard (loom_monitor) metres for one loom number in the window (d_from, d_to] - the cut-to-cut window the
    folding ledger reconciles each roll against. Monitor codes are mapped to the ERP loom the same way as the month
    check. Returns None when there is no scoreboard for the loom in that window (so a window can't be judged)."""
    if d_to is None or d_from is None:
        return None
    from ..audit.monitor import loom_key
    import re
    key = loom_key(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    total, found = 0.0, False
    for mc, m in con.execute("SELECT loom_code, SUM(meters) FROM loom_monitor WHERE read_date > ? AND read_date <= ? GROUP BY loom_code",
                             (d_from.isoformat(), d_to.isoformat())):
        erp_code = key(mc) or mc
        ds = re.findall(r"\d+", str(names.get(erp_code) or erp_code or mc))
        n = int(ds[0]) if ds else None
        if n == loom_no:
            total += (m or 0); found = True
    return round(total) if found else None


def _cut_to_cut_by_loom(con, lo, hi, uncut_to):
    """Per-loom ROLL-ALIGNED scoreboard metres over [lo, hi], shared by the month check and the Compare tab so they
    agree with the roll check. For each loom with ERP rolls in the range: the scoreboard counted CUT-TO-CUT from the
    cut of the last roll before `lo` to the cut of the last roll in [lo, hi] (the same cut-to-cut function), the ERP
    sum over the range, and the "uncut since last roll" tail (scoreboard after the last in-range roll up to
    `uncut_to`). Returns a list of {loom_no, name, erp_m, scb_m, uncut_m, window}."""
    import re
    from ..folding import rolls as _rolls
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    def _no(code):
        ds = re.findall(r"\d+", str(names.get(code) or code or ""))
        return int(ds[0]) if ds else None
    erp_by_no, name_by_no, dates_by_no = {}, {}, {}
    for code, m in con.execute("SELECT loom_code, SUM(meters) FROM loom_production WHERE prod_date BETWEEN ? AND ? "
                               "GROUP BY loom_code", (lo, hi)):
        n = _no(code)
        if n is not None:
            erp_by_no[n] = (erp_by_no.get(n, 0) or 0) + (m or 0)
            name_by_no.setdefault(n, names.get(code, code))
    for code, pd in con.execute("SELECT loom_code, prod_date FROM loom_production WHERE prod_date IS NOT NULL"):
        n = _no(code)
        if n is not None:
            dates_by_no.setdefault(n, []).append(str(pd)[:10])
    code_map = _rolls._loom_code_map(con)
    first = date.fromisoformat(lo)
    cut_times = {}
    try:
        for lm, cd, ct in con.execute("SELECT loom, cut_date, MIN(cut_time) FROM folding_readings "
                                      "WHERE loom IS NOT NULL AND cut_date IS NOT NULL AND COALESCE(date_bad,0)=0 "
                                      "GROUP BY loom, cut_date"):
            cut_times[(int(lm), str(cd)[:10])] = ct
    except Exception:
        cut_times = {}
    out = []
    for n in sorted(erp_by_no):
        if (erp_by_no[n] or 0) <= 0 or code_map.get(n) is None:
            continue
        ds_all = sorted(dates_by_no.get(n, []))
        in_range = [d for d in ds_all if lo <= d <= hi]
        if not in_range:
            continue
        last_in = in_range[-1]
        before = [d for d in ds_all if d < lo]
        prev = before[-1] if before else None
        this_dt = _rolls._cut_dt(last_in, cut_times.get((n, last_in)))
        prev_dt = _rolls._cut_dt(prev, cut_times.get((n, prev))) if prev else None
        day_from = _rolls._d(prev) if prev else (first - timedelta(days=1))
        scb_m, window, _approx = _rolls.cut_to_cut_meters(con, code_map, n, this_dt, prev_dt, day_from, _rolls._d(last_in))
        if scb_m is None:
            continue
        uncut = _rolls._scoreboard_between(con, code_map, n, _rolls._d(last_in), uncut_to) or 0
        out.append({"loom_no": n, "name": name_by_no.get(n, str(n)), "erp_m": round(erp_by_no[n] or 0),
                    "scb_m": round(scb_m), "uncut_m": round(uncut), "window": window})
    return out


def month_check(con, cfg, month=None):
    """Per-loom month-end closing check: ERP month-sum (loom_production) vs scoreboard (loom_monitor). The scoreboard
    is counted CUT-TO-CUT (item 15): from the cut of the last roll before the month to the cut of the last roll in the
    month, so cloth still on the looms ("uncut since last roll") does not count against the ERP. Flag when the ERP is
    BELOW the scoreboard by more than tol_pct (rolls not entered); INFO when ABOVE by more than over_pct (sensor
    under-counting). An open month is labelled "(to last cut)"."""
    g = cfg["monthly_check"]
    tol = float(g.get("tol_pct", 2.0) or 2.0)
    over = float(g.get("over_pct", 10.0) or 10.0)
    first, last, mkey, mlabel = _month_bounds(month)
    lo, hi = first.isoformat(), last.isoformat()
    today = date.today()
    is_open = first <= today <= last                          # the current (still-running) month
    uncut_to = min(last, today) if is_open else last
    per = _cut_to_cut_by_loom(con, lo, hi, uncut_to)
    rows, flagged, info = [], 0, 0
    for p in per:
        erp, scb = p["erp_m"], p["scb_m"]
        if erp <= 0 or scb <= 0:
            continue
        diff = erp - scb
        pctv = round(100.0 * diff / scb, 1)
        flag = erp < scb * (1 - tol / 100.0)
        over_hi = erp > scb * (1 + over / 100.0)
        flagged += 1 if flag else 0
        info += 1 if over_hi else 0
        rows.append({"loom": p["name"], "loom_no": p["loom_no"], "erp_m": erp, "scb_m": scb,
                     "diff_m": diff, "diff_pct": pctv, "flag": bool(flag), "over": bool(over_hi),
                     "short_m": (scb - erp) if flag else 0, "uncut_m": p["uncut_m"], "window": p["window"]})
    rows.sort(key=lambda r: (not r["flag"], r["diff_pct"]))    # flagged first, then most-short first
    t_erp = sum(r["erp_m"] for r in rows)
    t_scb = sum(r["scb_m"] for r in rows)
    return {"month": mkey, "label": mlabel + (" (to last cut)" if is_open else ""), "from": lo, "to": hi,
            "tol_pct": tol, "over_pct": over, "open": is_open, "rows": rows, "flagged": flagged, "info": info,
            "uncut_total_m": round(sum(r["uncut_m"] for r in rows)),
            "totals": {"erp_m": t_erp, "scb_m": t_scb, "diff_m": t_erp - t_scb,
                       "diff_pct": (round(100.0 * (t_erp - t_scb) / t_scb, 1) if t_scb else None)},
            "scoreboard_available": bool(per)}


def month_check_report(con, cfg, day=None):
    """The month-end closing check as a downloadable Report. `day` selects the month it falls in; the dashboard passes
    an explicit month to the route instead."""
    from ..reports import Report
    month = f"{day:%Y-%m}" if day else None
    d = month_check(con, cfg, month)
    cols = ["Loom", "ERP m", "Scoreboard m", "Diff m", "Diff %", "Flag"]
    rows = [[r["loom"], r["erp_m"], r["scb_m"], r["diff_m"], r["diff_pct"],
             ("BELOW" if r["flag"] else ("above" if r["over"] else ""))] for r in d["rows"]]
    t = d["totals"]
    rows.append(["Shed total", t["erp_m"], t["scb_m"], t["diff_m"], t["diff_pct"], ""])
    summary = [f"Month-end closing check — {d['label']}",
               f"{d['flagged']} loom(s) with ERP below scoreboard by more than {d['tol_pct']}% "
               f"(ERP {t['erp_m']:,} m vs scoreboard {t['scb_m']:,} m shed-wide)"]
    return Report("Month-end closing check", cols, rows, summary)


def _loom_no_of(con, code):
    import re
    nm = dict(con.execute("SELECT loom_code, loom_name FROM looms")).get(code, code)
    ds = re.findall(r"\d+", str(nm or code or ""))
    return int(ds[0]) if ds else None


def ledger(con, cfg, code, d0=None, d1=None):
    """One loom's day-by-day ledger for pinpointing a missing roll: the folding form roll(s) cut each day, the ERP
    roll paired to each (folding pairing), the scoreboard window from the previous cut to each cut, ERP rolls with no
    form, and the running ERP-vs-scoreboard and forms-vs-ERP differences. Metres only."""
    from ..folding import rolls as frolls
    d1 = d1 or date.today()
    d0 = d0 or date(d1.year, d1.month, 1)
    lo, hi = d0.isoformat(), d1.isoformat()
    g = cfg["folding"]
    loom_no = _loom_no_of(con, code)
    name = dict(con.execute("SELECT loom_code, loom_name FROM looms")).get(code, code)
    allrolls = frolls.assemble(con, cfg, date.today()) if loom_no is not None else []
    loom_rolls = [r for r in allrolls if r["loom"] == loom_no]
    erp_by_loom, _ = frolls._erp_rolls(con)
    paired = {(str(r["erp_date"])[:10], round(r["erp_total_m"], 1))
              for r in loom_rolls if r["erp_total_m"] is not None and r["erp_date"]}

    # One unified list of this loom's rolls across all dates. Two date notions, kept distinct so the running column
    # and the footer can never disagree (the peer's bug): `seq` = the physical CUT (form cut date, else the ERP roll
    # date) drives the scoreboard window order and each window's lower bound; `member` = the ERP date when the roll
    # has one, else the cut date, decides which range the roll belongs to (matching the ERP report and month check).
    lr = []
    for r in loom_rolls:
        cutd = frolls._d(str(r["cut_date"])[:10])
        erpd = frolls._d(str(r["erp_date"])[:10]) if r["erp_date"] else None
        lr.append({"kind": "form", "cut_date": cutd, "erp_date": erpd, "erp_m": r["erp_total_m"],
                   "forms_m": r["forms_total_m"], "cut_time": r["cut_time"], "sides": r["sides_present"],
                   "info": r.get("info") or [], "mismatch": "erp_mismatch" in (r.get("flags") or []),
                   "seq": cutd or erpd, "member": erpd or cutd})
    for e in erp_by_loom.get(loom_no, []):
        if (str(e["date"])[:10], round(e["total"], 1)) in paired:
            continue                                           # a paired ERP roll is represented by its form row
        ed = frolls._d(str(e["date"])[:10])
        lr.append({"kind": "erp_only", "cut_date": None, "erp_date": ed, "erp_m": round(e["total"], 1),
                   "forms_m": None, "cut_time": None, "sides": [], "info": [], "mismatch": False,
                   "seq": ed, "member": ed})
    lr.sort(key=lambda x: (x["seq"] or date.min, frolls._sortmin(x["cut_time"]) if x["kind"] == "form" else 0))
    in_rng = lambda m: m is not None and d0 <= m <= d1       # noqa: E731
    inrange = [x for x in lr if in_rng(x["member"])]
    has_forms = any(x["kind"] == "form" for x in inrange)
    # an ERP roll with no form is only a genuine "missing form" (⚠) once folding is actually reading this loom. Before
    # [folding].start_date (or on a loom that has no forms at all) it is just a period folding does not cover: mark it
    # "no forms yet" and judge it by ERP vs the scoreboard window instead. Decided per row by date, not per loom.
    start = frolls._d(g.get("start_date"))
    loom_has_form = any(x["kind"] == "form" for x in lr)

    def _erp_mark(ed):
        if start:
            return "no_forms" if (ed and ed < start) else "erp_no_form"
        return "erp_no_form" if loom_has_form else "no_forms"

    out, sum_scb, sum_erp, sum_forms = [], 0.0, 0.0, 0.0
    day = timedelta(days=1)
    for i, x in enumerate(inrange):
        # the row windows TILE the whole range [d0, d1]: the first row reaches back to the range start (so no scoreboard
        # day is dropped between the previous month's closing cut and the first in-range roll), the last row runs to the
        # range end; in between each window is cut-to-cut. So Σ windows = the loom's scoreboard over [d0, d1], and the
        # running ΣERP−Σscoreboard ends exactly at the footer (which then matches the calendar month check).
        lower = (d0 - day) if i == 0 else inrange[i - 1]["seq"]
        if lower is None or lower < d0 - day:
            lower = d0 - day
        upper = x["seq"]
        if i == len(inrange) - 1 and (upper is None or upper < d1):
            upper = d1
        win = _mon_window(con, loom_no, lower, upper if upper and upper >= lower else lower)
        erp_m, forms_m = x["erp_m"], x["forms_m"]
        if x["kind"] == "form":
            mark = ("form_no_erp" if erp_m is None else ("erp_mismatch" if x["mismatch"] else "ok"))
        else:
            mark = _erp_mark(x["seq"])
        sum_forms += forms_m or 0
        if erp_m is not None:
            sum_erp += erp_m
        if win:
            sum_scb += win
        date_col = (x["erp_date"] or x["cut_date"])
        cut_note = (x["cut_date"].isoformat() if (x["cut_date"] and x["cut_date"] != date_col) else None)
        out.append({"date": date_col.isoformat() if date_col else None, "cut_time": x["cut_time"], "scb_m": win,
                    "forms_m": forms_m, "sides": x["sides"],
                    "erp_date": x["erp_date"].isoformat() if x["erp_date"] else None, "erp_m": erp_m,
                    "cut_note": cut_note, "mark": mark,
                    "run_erp_scb": round(sum_erp - sum_scb, 1), "run_forms_erp": round(sum_forms - sum_erp, 1),
                    "info": x["info"],
                    "scb_short_m": (round(win - (erp_m or 0)) if (win and erp_m is not None) else None)})
    scb_total = round(sum_scb)                                # = Σ of the row windows (consistent with the running column)
    erp_total = round(sum_erp)                                # = Σ of the in-range rolls' ERP (same set as the running)
    forms_total = round(sum_forms)
    explain = ""
    missing = [r for r in out if r["mark"] == "form_no_erp" and r["forms_m"]]
    gap = erp_total - scb_total
    if missing and gap < 0 and abs(gap + sum(r["forms_m"] for r in missing)) <= max(5, 0.02 * (scb_total or 1)):
        add = sum(r["forms_m"] for r in missing)
        biggest = max(missing, key=lambda r: r["forms_m"])
        explain = (f"missing ERP roll {biggest['forms_m']:,.0f} m on {biggest['date']} covers the {gap:,.0f} m"
                   if len(missing) == 1 else
                   f"{len(missing)} form rolls not entered in the ERP ({add:,.0f} m) cover the {gap:,.0f} m")
    else:
        # name the window where the scoreboard most exceeds the ERP (a period with no form) - about one roll not entered
        shorts = [r for r in out if r["mark"] == "no_forms" and r.get("scb_short_m") and r["scb_short_m"] > 0]
        if shorts:
            b = max(shorts, key=lambda r: r["scb_short_m"])
            if b["scb_short_m"] >= max(50, 0.03 * (b["scb_m"] or 1)):
                explain = (f"scoreboard {b['scb_m']:,} m vs ERP {b['erp_m']:,.0f} m to {b['date']} — about "
                           f"{b['scb_short_m']:,} m (a roll) not entered")
    return {"loom": name, "code": code, "loom_no": loom_no, "from": lo, "to": hi, "rows": out, "has_forms": has_forms,
            "totals": {"erp_m": erp_total, "scb_m": scb_total, "forms_m": forms_total,
                       "diff_erp_scb": erp_total - scb_total, "diff_forms_erp": forms_total - erp_total,
                       "explain": explain},
            "counts": {"form_no_erp": sum(1 for r in out if r["mark"] == "form_no_erp"),
                       "erp_no_form": sum(1 for r in out if r["mark"] == "erp_no_form"),
                       "no_forms": sum(1 for r in out if r["mark"] == "no_forms")}}


def ledger_all(con, cfg, d0=None, d1=None):
    """All looms over a range: one row per loom with ERP vs scoreboard totals and a count of ❌/⚠ rolls, so the owner
    can see at a glance which loom to open. ERP = fold_production rolls; scoreboard = loom_monitor; both all widths."""
    from ..folding import rolls as frolls
    d1 = d1 or date.today()
    d0 = d0 or date(d1.year, d1.month, 1)
    lo, hi = d0.isoformat(), d1.isoformat()
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    allrolls = frolls.assemble(con, cfg, date.today())
    erp_by_loom, _ = frolls._erp_rolls(con)
    scb_by_no = _mon_meters_by_loomno(con, lo, hi)
    code_by_no = {}
    import re
    for code, nm in names.items():
        ds = re.findall(r"\d+", str(nm or code or ""))
        if ds:
            code_by_no.setdefault(int(ds[0]), code)
    looms = sorted(set(scb_by_no) | {r["loom"] for r in allrolls if r["loom"] is not None}
                   | set(erp_by_loom.keys()))
    start = frolls._d(cfg["folding"].get("start_date"))
    rows = []
    for n in looms:
        rolls = [r for r in allrolls if r["loom"] == n and lo <= str(r["cut_date"])[:10] <= hi]
        erp_rolls = [e for e in erp_by_loom.get(n, []) if lo <= str(e["date"])[:10] <= hi]
        loom_has_form = any(r["loom"] == n for r in allrolls)
        paired = {(str(r["erp_date"])[:10], round(r["erp_total_m"], 1)) for r in rolls if r["erp_total_m"] is not None}
        no_erp = sum(1 for r in rolls if r["erp_total_m"] is None)
        # only count "ERP roll with no form" (⚠) once folding reads this loom: an ERP roll before [folding].start_date,
        # or on a loom with no forms at all, is a period folding does not cover - not a missing form
        def _is_missing_form(e):
            ed = frolls._d(str(e["date"])[:10])
            if (str(e["date"])[:10], round(e["total"], 1)) in paired:
                return False
            if start:
                return bool(ed and ed >= start)
            return loom_has_form
        no_form = sum(1 for e in erp_rolls if _is_missing_form(e))
        erp_m = round(sum(e["total"] for e in erp_rolls))
        scb_m = round(scb_by_no.get(n, 0) or 0)
        if not (erp_m or scb_m or rolls):
            continue
        rows.append({"loom": names.get(code_by_no.get(n), str(n)), "loom_no": n, "code": code_by_no.get(n),
                     "erp_m": erp_m, "scb_m": scb_m, "diff_m": erp_m - scb_m,
                     "no_erp": no_erp, "no_form": no_form,
                     "issues": no_erp + no_form})
    rows.sort(key=lambda r: (-r["issues"], r["loom_no"]))
    return {"from": lo, "to": hi, "rows": rows,
            "totals": {"erp_m": sum(r["erp_m"] for r in rows), "scb_m": sum(r["scb_m"] for r in rows)}}


def ledger_report(con, cfg, code, d0=None, d1=None):
    """One loom's ledger as a downloadable Report."""
    from ..reports import Report
    d = ledger(con, cfg, code, d0, d1)
    cols = ["Date", "Scoreboard m", "Cut time", "Forms m", "ERP date", "ERP m", "Mark", "ΣERP−Σscb", "Σforms−ΣERP"]
    marklabel = {"ok": "✓", "form_no_erp": "form, no ERP", "erp_no_form": "ERP, no form", "no_forms": "no forms yet"}
    rows = [[r["date"] + (f" (cut {r['cut_note']})" if r.get("cut_note") else ""), r["scb_m"], r["cut_time"] or "",
             r["forms_m"], r["erp_date"] or "", r["erp_m"],
             marklabel.get(r["mark"], r["mark"]), r["run_erp_scb"], r["run_forms_erp"]] for r in d["rows"]]
    t = d["totals"]
    rows.append(["Totals", t["scb_m"], "", t["forms_m"], "", t["erp_m"], "", t["diff_erp_scb"], t["diff_forms_erp"]])
    summary = [f"Loom ledger — {d['loom']} — {d['from']} to {d['to']}",
               f"ERP {t['erp_m']:,} m vs scoreboard {t['scb_m']:,} m (diff {t['diff_erp_scb']:,})"
               + (f" — {t['explain']}" if t["explain"] else "")]
    return Report("Loom ledger", cols, rows, summary)


def loom_list(con, cfg):
    """Every loom from the master, numeric order, each flagged whether it produced in the current month (for the
    ledger's dropdown: a loom with no recent production is marked, still selectable)."""
    from ..reports.production import loom_sort_key
    first = date.today().replace(day=1).isoformat()
    produced = {c for (c,) in con.execute("SELECT DISTINCT loom_code FROM loom_production WHERE prod_date >= ?", (first,))}
    rows = []
    for code, name in con.execute("SELECT loom_code, loom_name FROM looms"):
        rows.append({"code": code, "loom": name or code, "idle": code not in produced})
    rows.sort(key=lambda r: loom_sort_key(r["code"]))
    return {"looms": rows}


def _sensor_for_date(con, cfg, day):
    """Duplicate-timings (sensor-swap) verdict for the day shift (06:00-18:00) and night shift (18:00 d -> 06:00 d+1)
    of a date, from the raw stop log. 'all clear' / 'possible' / 'confirmed' per shift. None when no stop log."""
    if not con.execute("SELECT 1 FROM loom_stops LIMIT 1").fetchone():
        return None
    from ..audit import sensor
    t = sensor.settings(cfg)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    nm = lambda c: names.get(c) or names.get(str(sensor._loom_num(c))) or f"loom {c}"   # noqa: E731
    rows = con.execute("""SELECT loom_code, stop_time, restart_time FROM loom_stops
                          WHERE stop_date >= ? AND stop_date <= ? AND stop_time IS NOT NULL AND restart_time IS NOT NULL
                          ORDER BY stop_time""",
                       ((day - timedelta(days=1)).isoformat(), (day + timedelta(days=1)).isoformat())).fetchall()
    out = {}
    windows = {"day": (f"{day.isoformat()} 06:00:00", f"{day.isoformat()} 18:00:00"),
               "night": (f"{day.isoformat()} 18:00:00", f"{(day + timedelta(days=1)).isoformat()} 06:00:00")}
    for label, (lo, hi) in windows.items():
        sub = [r for r in rows if lo <= str(r[1])[:19] <= hi]
        eps = [e for e in sensor.episodes(sub, t) if e["twins"] >= 3]
        conf = [e for e in eps if e["confirmed"]]
        verdict = "confirmed" if conf else ("possible" if eps else "all clear")
        pairs = [{"a": nm(e["a"]), "b": nm(e["b"]), "twins": e["twins"], "share": round(e["share"], 2)}
                 for e in (conf or eps)[:6]]
        out[label] = {"verdict": verdict, "pairs": pairs}
    return out


def sensor_live(con, cfg):
    """Duplicate-timings over the most recent stop activity (the running shift) - the Scoreboard tab's live panel."""
    if not con.execute("SELECT 1 FROM loom_stops LIMIT 1").fetchone():
        return None
    last = con.execute("SELECT MAX(stop_date) FROM loom_stops").fetchone()[0]
    if not last:
        return None
    return _sensor_for_date(con, cfg, date.fromisoformat(str(last)[:10]))
