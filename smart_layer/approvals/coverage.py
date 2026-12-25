"""
0.25.7 coverage check — the safety net behind the owner's rule "everything entered in the ERP should be shown here
to send me for approval". Each approval doc type declares, in the mill MAPPING, which ERP document table(s) it covers:

    [approvals.doctypes.GP_YARN]
    source_tables = ["WYGPTM", "WYGPTD"]

This module compares that covered set against the ERP document headers the sync actually brings in
(erp_doc_headers, already bounded to the rolling sync window), and reports the tables — and the document count —
that no doc type covers. A new document KIND someone starts entering in the ERP therefore shows up on the owner's
morning summary instead of being silently missed.

Everything here is generic: the covered tables come from the mapping, the ignore list from config. No ERP table
names are hard-coded.
"""


def _norm(name):
    return str(name or "").strip().upper()


def covered_tables(mapping):
    """The set (UPPER-cased) of ERP tables that some configured doc type claims via its `source_tables`. Covers every
    configured type, not only the live ones — a type that exists is considered handled."""
    reg = getattr(mapping, "approvals", {}) or {}
    out = set()
    for dc in reg.values():
        for t in (dc or {}).get("source_tables", []) or []:
            if _norm(t):
                out.add(_norm(t))
    return out


def _ignore(cfg):
    try:
        return {_norm(t) for t in (cfg["approvals"].get("coverage_ignore_tables") or []) if _norm(t)}
    except Exception:
        return set()


def _seen(con):
    """Each ERP document table the sync has rows for, with its document count and latest doc date. Primary source is
    erp_doc_headers (the live-document entity); where a mill has no such entity we fall back to the distinct tables in
    the change-history (erp_change_events), with no counts. Returns [{table, docs, last_date}] or [] when neither is
    present. Case is preserved for display; matching is done UPPER-cased by the caller."""
    try:
        rows = con.execute(
            "SELECT table_name, COUNT(*), MAX(doc_date) FROM erp_doc_headers "
            "WHERE table_name IS NOT NULL AND table_name <> '' GROUP BY table_name").fetchall()
        if rows:
            return [{"table": r[0], "docs": int(r[1] or 0), "last_date": r[2]} for r in rows]
    except Exception:
        pass
    try:
        rows = con.execute(
            "SELECT DISTINCT table_name FROM erp_change_events WHERE table_name IS NOT NULL AND table_name <> ''"
        ).fetchall()
        return [{"table": r[0], "docs": None, "last_date": None} for r in rows]
    except Exception:
        return []


def uncovered(con, cfg, mapping):
    """The ERP document tables that no approval doc type covers. Returns
    {enabled, tables:[{table, docs, last_date}], table_count, doc_count}. tables is sorted by document count (most
    first), then name. doc_count sums the per-table counts (None counts as 0 — change-events fallback has no counts)."""
    enabled = True
    try:
        enabled = bool(cfg["approvals"].get("coverage_check", True))
    except Exception:
        pass
    if not enabled:
        return {"enabled": False, "tables": [], "table_count": 0, "doc_count": 0}
    covered = covered_tables(mapping) | _ignore(cfg)
    tables = [t for t in _seen(con) if _norm(t["table"]) not in covered]
    tables.sort(key=lambda t: (-(t["docs"] or 0), str(t["table"])))
    return {"enabled": True, "tables": tables, "table_count": len(tables),
            "doc_count": sum(t["docs"] or 0 for t in tables)}


def coverage_line(con, cfg, mapping):
    """The morning-summary line, or None when the check is off, no header entity is synced, or every table is covered.
    '🗂️ ERP documents not in any approval type: N (TABLE1, TABLE2, …).'"""
    u = uncovered(con, cfg, mapping)
    if not u["enabled"] or not u["tables"]:
        return None
    names = [str(t["table"]) for t in u["tables"][:6]]
    more = u["table_count"] - len(names)
    tail = ", …" if more > 0 else ""
    n = u["doc_count"] or u["table_count"]
    return (f"🗂️ ERP documents not in any approval type: {n} "
            f"({', '.join(names)}{tail}) — add a doc type or ignore the table.")
