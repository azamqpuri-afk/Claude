"""
Yarn-issue limits (0.25.6 item 13): the ERP has issued warp (to sizing) or weft (to looms) yarn beyond the contract's
allowed kg, or has woven past the contracted metres. Alert only - the ERP is never touched. A contract over 100% of
its allowance is an ACTION; over the warn threshold (default 90%), or woven past quantity, is a WATCH; a running
contract missing its quantity or a yarn weight is a WATCH (the limit can't be checked). Needs contracts + the yarn
movements; everything (counts, weights, thresholds) is generic / config.
"""


def run(a):
    cfg = a.cfg
    y = cfg.get("yarn_limits") if hasattr(cfg, "get") else cfg["yarn_limits"]
    if not y or not y.get("enabled", True):
        return
    if not a.q("SELECT 1 FROM contracts LIMIT 1"):
        return
    from ..textile import yarn_limits
    try:
        d = yarn_limits.positions(a.con, cfg, a.d1)
    except Exception:
        return
    warn = d["warn_pct"]
    for r in d["alerts"]:
        c, party = r["contract"], (r["party"] or "")
        who = f"{c}" + (f" ({party})" if party else "")
        for side in ("warp", "weft"):
            pct = r[f"{side}_pct"]
            if pct is None:
                continue
            allowed, issued = r[f"allowed_{side}_kg"], r[f"{side}_issued_kg"]
            comp = " (weight computed from construction)" if r[f"{side}_computed"] else ""
            if pct >= 100:
                a.add("ACTION", "Yarn", f"yarn-limit-{side}-{c}",
                      f"Contract {who}: {side} issued {issued:,.0f} kg = {pct:.0f}% of the {allowed:,.0f} kg allowed",
                      f"the ERP has issued {side} yarn beyond the contract's allowance{comp} - check the issues against "
                      f"the contract quantity before more goes out")
            elif pct >= warn:
                a.add("WATCH", "Yarn", f"yarn-limit-{side}-{c}",
                      f"Contract {who}: {side} issued {issued:,.0f} kg = {pct:.0f}% of the {allowed:,.0f} kg allowed",
                      f"approaching the {side} issue limit{comp}")
        if "woven > quantity" in r["flags"]:
            a.add("WATCH", "Yarn", f"yarn-over-qty-{c}",
                  f"Contract {who}: woven {r['woven_m']:,.0f} m is past the contracted {r['ordered_m']:,.0f} m",
                  "production has exceeded the contract quantity - confirm it is intended (an extension or an over-run)")
        if "no contract quantity" in r["flags"]:
            a.add("WATCH", "Yarn", f"yarn-limit-data-{c}",
                  f"Contract {who}: the contract quantity is missing, so the yarn-issue limit can't be checked",
                  "fill the contracted metres on the contract so the limit can be computed")
        if any(f.startswith("weight not in ERP") for f in r["flags"]):
            a.add("WATCH", "Yarn", f"yarn-limit-weight-{c}",
                  f"Contract {who}: a yarn weight is not in the ERP, so the issue limit is not checked "
                  f"(warp issued {r['warp_issued_kg']:,.0f} kg, weft {r['weft_issued_kg']:,.0f} kg)",
                  "add the warp/weft weight (lb/m) to the contract in the ERP so the limit can be computed and checked")
