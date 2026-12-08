"""
Weft-issue limit (0.24): the ERP has issued more weft yarn to the looms than the scoreboard's production needs.

Each day over a rolling window, per weft-yarn family, the scoreboard's planned weft weight (at the contract's count
margin) is compared with the net weft issued to looms. When the issue exceeds the plan by more than a bag, it is an
ACTION in Needs attention (the count margin is the whole allowance - no extra tolerance). A family whose plan can't
be computed (a loom's style has no settings in the scoreboard) is a WATCH, not an ACTION, so a missing style never
reads as a yarn loss. Needs loom_styles + loom_monitor; generic (families/margins/aliases live in config).
"""

from datetime import date


def run(a):
    g = a.cfg.get("weft_check") if hasattr(a.cfg, "get") else a.cfg["weft_check"]
    if not g or not g.get("enabled", True):
        return
    if not a.q("SELECT 1 FROM loom_styles LIMIT 1") or not a.q("SELECT 1 FROM loom_monitor LIMIT 1"):
        return
    start = g.get("start_date")
    if start and a.d1.isoformat() < str(start)[:10]:
        return                                            # only raise findings on/after the configured start date
    from ..textile.weft_issue import weft_issue
    d = weft_issue(a.con, a.cfg, a.d1)
    for f in d["families"]:
        if f["over"]:
            a.add("ACTION", "Yarn", f"weft-issue-{f['family']}",
                  f"Weft {f['family']}: issued {f['issued_kg']:,} kg in {d['window_days']} days vs "
                  f"{f['plan_factory_kg']:,} kg the scoreboard plans at the factory count — {f['vs_factory_kg']:,} kg extra",
                  "the factory count is the mill's issue limit; weft issued should stay under it - check the yarn going "
                  f"to looms on {', '.join(str(c) for c in f['yarn_codes']) or 'this family'}. "
                  f"Running vs the contract allowance: {f['surplus_kg']:+,} kg ({f['surplus_bags']})")
        elif f["incomplete"] and f["missing_styles"]:
            a.add("WATCH", "Yarn", f"weft-style-missing-{f['family']}",
                  f"Weft {f['family']}: the scoreboard style {', '.join(f['missing_styles'][:3])} has no picks/inch or "
                  f"width settings, so its weft plan can't be computed",
                  "add the style's settings to the scoreboard (RTLSTYLE) so the weft-issue check can run for this family")
