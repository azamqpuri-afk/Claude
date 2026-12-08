"""
Stock-count variance (0.24): once the owner APPROVES a physical count, flag the fabric qualities / yarns whose
physical stock differs from the ERP's system stock by more than the tolerance. Only the most recent approved count
is looked at, so an older count's flags clear when a fresh one is approved. Needs the stock_count module on.
"""


def run(a):
    g = a.cfg.get("stock_count") if hasattr(a.cfg, "get") else a.cfg["stock_count"]
    if not g or not g.get("enabled", True):
        return
    if not a.q("SELECT 1 FROM stock_counts WHERE status = 'approved' LIMIT 1"):
        return
    last = a.q("SELECT id FROM stock_counts WHERE status = 'approved' ORDER BY count_date DESC, id DESC LIMIT 1")
    cid = last[0][0] if last else None
    if not cid:
        return
    from ..web.stockcount import get_count
    cnt = get_count(a.con, a.cfg, cid)
    if not cnt:
        return
    tol = float(g.get("tol_pct", 1.0) or 1.0)
    for r in cnt["body"].get("fabric", []):
        if r.get("var_pct") is not None and abs(r["var_pct"]) > tol:
            a.add("ACTION", "Fabric", f"stockcount-{cid}-fab-{r['quality']}",
                  f"Stock count {cnt['count_date']}: fabric {r['quality']} physical {r.get('physical_total_m'):,} m vs "
                  f"system {(r.get('system') or {}).get('total_m'):,} m ({r['var_pct']:+.1f}%)",
                  "the counted fabric does not match the ERP's system stock for this quality")
    for r in cnt["body"].get("yarn", []):
        if r.get("var_pct") is not None and abs(r["var_pct"]) > tol:
            a.add("ACTION", "Yarn", f"stockcount-{cid}-yarn-{r['count']}-{r['brand']}",
                  f"Stock count {cnt['count_date']}: yarn {r['count']} {r['brand']} physical {r.get('physical_kg'):,} kg "
                  f"vs system {(r.get('system') or {}).get('kg'):,} kg ({r['var_pct']:+.1f}%)",
                  "the counted yarn does not match the ERP's system stock for this count/brand")
