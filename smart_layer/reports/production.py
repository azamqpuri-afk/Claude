"""
Daily weaving report: meters, efficiency and rejection per loom for one day,
plus looms that wove nothing (generalised from Dost Textiles' 12_/13_/23_).

Efficiency: the ERP's own efficiency_pct where the mapping provides it, otherwise
meters / meters_at_100; combined over looms and shifts as total meters / total
meters at 100%.
"""

import re
from datetime import date, timedelta

from . import Report
from ..dates import dmy, dmy_time


def loom_num(label):
    """Item AS: the loom number inside a loom name/code ('LOOM # 4' -> 4, 'L07' -> 7, '10.0' -> 10). None if none."""
    s = str(label or "").strip()
    try:
        return int(float(s))                             # '10.0', '10', '6' - a bare number (the monitor returns floats)
    except ValueError:
        m = re.findall(r"\d+", s)                         # 'L07', 'LOOM # 4' - a number inside a code/name
        return int(m[-1]) if m else None


def loom_sort_key(label):
    """A numeric sort key so looms list 1, 2, ... 10 ascending; nameless/numberless looms sort last, never dropped."""
    n = loom_num(label)
    return (0, n, "") if n is not None else (1, 0, str(label))

EFF_SQL = "COALESCE(efficiency_pct, CASE WHEN meters_at_100 > 0 THEN 100.0 * meters / meters_at_100 END)"
# Combined efficiency = total meters / total meters at 100% (as ERP loom-efficiency reports do): each row's
# efficiency weighted by its meters at 100%; rows without that are weighted by meters.
_W = "COALESCE(meters_at_100, meters)"
EFF_AGG = f"SUM({EFF_SQL} * {_W}) / NULLIF(SUM(CASE WHEN {EFF_SQL} IS NOT NULL THEN {_W} END), 0)"


def idle_looms(con, day, min_days=5):
    """Looms that wove in the last 30 days but have had nothing entered for longer than their usual booking gap
    (many mills book production every few days at roll check, so 'nothing today' alone means little)."""
    dates = {}
    for code, name, d in con.execute("""
            SELECT p.loom_code, COALESCE(l.loom_name, p.loom_code), p.prod_date FROM loom_production p
            LEFT JOIN looms l ON l.loom_code = p.loom_code WHERE p.prod_date BETWEEN ? AND ?
            GROUP BY p.loom_code, p.prod_date ORDER BY 1, 3""", ((day - timedelta(days=120)).isoformat(), day.isoformat())):
        dates.setdefault((code, name), []).append(date.fromisoformat(d))
    out = []
    for (code, name), ds in dates.items():
        if ds[-1] < day - timedelta(days=30):
            continue
        gaps = sorted((b - a).days for a, b in zip(ds, ds[1:]))
        usual = gaps[int(0.9 * (len(gaps) - 1))] if len(gaps) >= 5 else 3
        idle = (day - ds[-1]).days
        if idle >= max(min_days, usual + 2):
            out.append((name, idle))
    return sorted(out, key=lambda x: -x[1])


def daily_production(con, cfg, day=None):
    day = day or (date.today() - timedelta(days=1))      # most ERPs get production keyed the next day
    d = day.isoformat()
    rows = con.execute(f"""
        SELECT COALESCE(l.loom_name, p.loom_code), SUM(p.meters),
               {EFF_AGG},
               SUM(COALESCE(p.rejected_m, 0)), GROUP_CONCAT(DISTINCT p.quality)
        FROM loom_production p LEFT JOIN looms l ON l.loom_code = p.loom_code
        WHERE p.prod_date = ? GROUP BY p.loom_code ORDER BY 1""", (d,)).fetchall()
    idle = idle_looms(con, day, int(cfg["audit"]["idle_loom_min_days"]))
    total_m = sum(r[1] or 0 for r in rows)
    # overall efficiency is weighted by meters-at-100 (EFF_AGG), not by meters, so it matches the audit figure
    eff = con.execute(f"SELECT {EFF_AGG} FROM loom_production WHERE prod_date = ?", (d,)).fetchone()[0]
    rej = sum(r[3] or 0 for r in rows)
    # B grade is a saleable second, shown separately and NEVER counted as rejection (owner-confirmed: rejection = C+CP)
    bgrade = con.execute("SELECT SUM(COALESCE(second_quality_m, 0)) FROM loom_production WHERE prod_date = ?", (d,)).fetchone()[0] or 0
    out = [[n, m, round(e, 1) if e is not None else None, round(100.0 * rj / m, 1) if m else None, q]
           for n, m, e, rj, q in rows]
    out.sort(key=lambda r: loom_sort_key(r[0]))          # item AS: loom number ascending, numerically
    summary = [f"{len(rows)} looms wove {total_m:,.0f} m"
               + (f", efficiency {eff:.1f}%" if eff is not None else "")
               + (f", B-grade {100.0 * bgrade / total_m:.1f}%" if total_m and bgrade else "")
               + (f", rejection {100.0 * rej / total_m:.1f}%" if total_m else "") + "."]
    if idle:
        summary.append(f"Longer than usual with no production entered ({len(idle)}): "
                       + ", ".join(f"{n} ({days} days)" for n, days in idle))
    return Report(f"Weaving production - {dmy(day)}", ["Loom", "Meters", "Efficiency %", "Rejection %", "Quality"],
                  out, summary)


def production_value(con, cfg, day=None, days=1):
    """What the looms earned: meters x rate per meter, or picks per inch x rate per pick (per meter), by loom and contract.
    days > 1 sums the days ending on `day` (e.g. 30 for a month)."""
    day = day or (date.today() - timedelta(days=1))
    d0 = (day - timedelta(days=days - 1)).isoformat()
    basis = str(cfg["reports"].get("value_meters", "fresh"))         # fresh (first quality) | all
    m_sql = "COALESCE(p.first_quality_m, p.meters - COALESCE(p.rejected_m, 0))" if basis == "fresh" else "p.meters"
    rows, total = [], 0.0
    for loom, cno, meters, rate_m, ppi, rate_pick in con.execute(f"""
            SELECT COALESCE(l.loom_name, p.loom_code), p.contract_no, SUM({m_sql}), MAX(c.rate_per_meter), MAX(c.picks_per_inch),
                   MAX(c.rate_per_pick)
            FROM loom_production p LEFT JOIN looms l ON l.loom_code = p.loom_code LEFT JOIN contracts c ON c.contract_no = p.contract_no
            WHERE p.prod_date BETWEEN ? AND ? GROUP BY p.loom_code, p.contract_no ORDER BY 1""", (d0, day.isoformat())):
        rate = rate_m if rate_m else (ppi * rate_pick if ppi and rate_pick else None)
        value = (meters or 0) * rate if rate else None
        total += value or 0
        rows.append([loom, cno, round(meters or 0), rate, round(value) if value is not None else None,
                     "" if rate else "no rate on the contract"])
    rows.sort(key=lambda r: (loom_sort_key(r[0]), str(r[1])))    # item AS: loom number ascending, then contract
    cur = cfg["company"]["currency"]
    period = f"{dmy(day)}" if days == 1 else f"{dmy(d0)} to {dmy(day)}"
    return Report(f"Production value - {period}",
                  ["Loom", "Contract", f"{basis.capitalize()} meters", f"Rate {cur}/m", f"Value {cur}", "Note"], rows,
                  [f"Looms earned {cur} {total:,.0f} ({basis} meters x contract rate)."])
