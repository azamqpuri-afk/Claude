"""
Month-end closing check (0.24): once the previous month's ERP is complete (from the configured day of the month,
default the 4th), compare each loom's ERP month-sum against its scoreboard metres and flag the looms where the ERP
is BELOW the scoreboard by more than the tolerance - rolls woven but not entered in the ERP.

This is the owner's rule: the scoreboard being lower than the ERP is fine (the sensor under-counts); the ERP being
lower is the problem to chase. An ACTION finding is pushed once and sits in Needs attention until the owner marks it
read; because it is recomputed every day, a late ERP correction clears it on its own. A loom whose ERP is ABOVE the
scoreboard by a lot is added as INFO (report only) - a hint the sensor is under-counting, not an entry error.

Needs loom_monitor; generic (no mill-specific SQL) - the metres come from loom_production and loom_monitor, which
every monitored weaving mill syncs.
"""

from datetime import date, timedelta


def run(a):
    g = a.cfg.get("monthly_check") if hasattr(a.cfg, "get") else a.cfg["monthly_check"]
    if not g or not g.get("enabled", True):
        return
    if not a.q("SELECT 1 FROM loom_monitor LIMIT 1"):
        return
    ref = a.d1                                            # the audit's as-of day
    if ref.day < int(g.get("day", 4) or 4):
        return                                            # too early in the month - the previous month's ERP is not in yet
    prev_last = ref.replace(day=1) - timedelta(days=1)    # last day of the previous calendar month
    month = f"{prev_last:%Y-%m}"
    from ..web.looms import month_check
    d = month_check(a.con, a.cfg, month)
    for r in d["rows"]:
        if r["flag"]:
            a.add("ACTION", "Looms", f"monthclose-{month}-{r['loom_no']}",
                  f"{r['loom']}, {d['label']}: ERP {r['erp_m']:,} m vs scoreboard {r['scb_m']:,} m "
                  f"({r['diff_pct']:+.1f}%) — {r['short_m']:,} m not entered",
                  "month-end closing: rolls woven on the scoreboard are not all in the ERP; open the loom ledger for "
                  f"{d['label']} to find the missing roll")
        elif r["over"]:
            a.add("INFO", "Looms", f"monthclose-over-{month}-{r['loom_no']}",
                  f"{r['loom']}, {d['label']}: ERP {r['erp_m']:,} m is {r['diff_pct']:+.1f}% above the scoreboard "
                  f"{r['scb_m']:,} m",
                  "the scoreboard is likely under-counting on this loom (sensor), not an ERP entry error")
