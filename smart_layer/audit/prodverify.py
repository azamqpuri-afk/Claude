"""
ERP production verification (0.24): check each day's ERP production rolls against the folding forms + scoreboard and
flag the ones that are off. Each 'off' roll is an ACTION in Needs attention (pushed once), linked to the loom ledger;
the day's count summary ('34 rolls - 29 verified, 2 estimated, 1 missing, 2 off') goes into the daily report.

Reuses the folding verification engine; runs only when folding is on and the day's production is in.
"""

from datetime import date, timedelta


def run(a):
    g = a.cfg.get("folding") if hasattr(a.cfg, "get") else a.cfg["folding"]
    if not g or not g.get("enabled"):
        return
    if not a.q("SELECT 1 FROM fold_production LIMIT 1"):
        return
    # the most recent production day on/before the audit date (production is entered a day or two behind)
    last = a.q("SELECT MAX(prod_date) FROM fold_production WHERE prod_date <= ?", a.d1.isoformat())
    day = last[0][0] if last and last[0][0] else None
    if not day:
        return
    from ..folding.verify import production_status, summary_line
    d = production_status(a.con, a.cfg, date.fromisoformat(str(day)[:10]))
    if not d["rows"]:
        return
    a.summary.append(summary_line(d))                     # the morning / daily report line
    for r in d["rows"]:
        if r["status"] == "off":
            a.add("ACTION", "Looms", f"prodverify-{d['date']}-{r['loom_no']}",
                  f"ERP production {date.fromisoformat(d['date']):%d-%b} {r['loom']}: forms "
                  f"{('%g' % r['forms_m']) if r['forms_m'] is not None else '—'} m vs ERP {r['erp_m']:g} m — does not verify",
                  "the folding forms or the scoreboard do not back this ERP roll; open the loom ledger for the day",
                  meta={"loom": r["loom_no"], "date": d["date"], "ledger": True})
