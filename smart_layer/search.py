"""
Spotlight search (0.25.6 item 7): type a date, a doc/GP number, a party or a quality and get the matching documents
and entities with a preview and a link to open them. A flat `search_index` table (kind, key, date, party, title, fig,
tab, arg, text) is rebuilt at each sync; a query parses the words (number / date / text / combined), matches the index
read-only and returns results grouped by kind, limited per group and filtered to what the caller's role may see.

Generic: it indexes only the canonical store tables; nothing mill-specific lives here.
"""

import re
from datetime import date

# which kinds each non-owner role may search; the owner ('full') sees everything, 'floor' searches nothing
ROLE_KINDS = {
    "accountant": {"approval", "loading"},
    "reports": {"approval"},
    "production": {"folding", "loading"},
    "loading": {"loading"},
    "floor": set(),
}
# display order + labels for the groups
KIND_ORDER = [("gatepass", "Gate passes"), ("dispatch", "Fabric dispatches"), ("approval", "Approvals"),
              ("loading", "Loading vouchers"), ("folding", "Folding forms"), ("party", "Parties"),
              ("contract", "Contracts"), ("loom", "Looms"), ("beam", "Beams / sets"), ("count", "Yarn counts"),
              ("employee", "Employees")]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def enabled(cfg):
    try:
        return bool(cfg["search"].get("enabled", True))
    except Exception:
        return True


def _low(*vals):
    return " ".join(str(v) for v in vals if v not in (None, "")).lower()


def reindex(con, cfg=None):
    """Rebuild the whole search index from the canonical tables. Each source is guarded so a missing table or column
    never breaks the rebuild. Returns the row count."""
    rows = []

    def add(kind, key, doc_date, party, title, fig, tab, arg, *extra):
        rows.append((kind, str(key or ""), (str(doc_date)[:10] if doc_date else None), party or "", title, fig or "",
                     tab, str(arg or ""), _low(key, party, title, arg, *extra)))

    def q(sql, *a):
        try:
            return con.execute(sql, a).fetchall()
        except Exception:
            return []

    # --- documents ---------------------------------------------------------------------------------
    for gid, gpno, geno, gdate, direc, typ, party, item, qty, uom, thaan in q(
            "SELECT gatepass_id, MAX(gp_no), MAX(ge_no), MAX(gp_date), MAX(direction), MAX(type), MAX(party_name), "
            "MAX(item), COALESCE(SUM(qty),0), MAX(uom), COALESCE(SUM(thaan),0) FROM gate_passes GROUP BY gatepass_id"):
        no = gpno or geno or gid
        fig = (f"{thaan:g} thaan" if thaan else (f"{qty:g} {uom}" if qty else ""))
        add("gatepass", no, gdate, party, f"{typ or 'Gate pass'} {no}", fig, "gate", no, geno, item, typ, direc)
    for doc, trans, dd, party, qual, meters, thaan in q(
            "SELECT MAX(doc_no), COALESCE(trans_id, doc_no), MAX(dispatch_date), MAX(party_code), quality, "
            "COALESCE(SUM(meters),0), COALESCE(SUM(thaan),0) FROM fabric_dispatches GROUP BY COALESCE(trans_id, doc_no), quality"):
        add("dispatch", doc, dd, party, f"Fabric OGP {doc}" + (f" · {qual}" if qual else ""),
            f"{meters:g} m / {thaan:g} th", "gate", doc, qual, trans)
    for did, dtype, erp_no, erp_date, state, verno in q(
            "SELECT id, doc_type, erp_no, erp_date, state, verify_no FROM approvals"):
        add("approval", erp_no, erp_date, "", f"{dtype or 'Doc'} {erp_no}", str(state or ""), "approvals",
            f"{dtype}:{erp_no}", verno, state)
    for vid, serial, vdate, party, qual, lot, state in q(
            "SELECT id, serial, v_date, COALESCE(party_name, party_code), quality, lot_no, state FROM loading_vouchers WHERE state<>'cancelled'"):
        add("loading", serial, vdate, party, f"Loading {serial}" + (f" · {qual}" if qual else ""),
            str(state or ""), "loading", vid, lot, qual)
    for loom, cutd, qual, status, fm in q(
            "SELECT loom, cut_date, quality, status, forms_total_m FROM folding_rolls"):
        add("folding", f"L{loom} {cutd}", cutd, "", f"Loom {loom} cut" + (f" · {qual}" if qual else ""),
            (f"{fm:g} m" if fm else ""), "folding", f"{loom}|{cutd}", status, qual)

    # --- entities ----------------------------------------------------------------------------------
    for pc, pn, pt in q("SELECT party_code, party_name, party_type FROM parties"):
        add("party", pc, None, pn, pn or pc, str(pt or ""), "finance", pc, pt)
    for cn, party, qual, om in q("SELECT contract_no, COALESCE(party_name, party_code), quality, ordered_meters FROM contracts"):
        add("contract", cn, None, party, f"Contract {cn}" + (f" · {qual}" if qual else ""),
            (f"{om:g} m" if om else ""), "weaving", cn, qual)
    for lc, ln, shed in q("SELECT loom_code, loom_name, shed FROM looms"):
        add("loom", lc, None, "", f"Loom {ln or lc}", str(shed or ""), "weaving", lc, shed)
    for bn, setn, cn, loom, status in q("SELECT beam_no, set_no, contract_no, loom_code, status FROM beams"):
        add("beam", bn, None, "", f"Beam {bn}" + (f" · set {setn}" if setn else ""), str(status or ""),
            "weaving", bn, setn, cn, loom)
    for (setn,) in q("SELECT DISTINCT set_no FROM beams WHERE set_no IS NOT NULL"):
        add("beam", setn, None, "", f"Set {setn}", "", "weaving", setn)
    for cnt, brand in q("SELECT DISTINCT count, brand FROM yarn_stock WHERE count IS NOT NULL"):
        add("count", cnt, None, "", f"Yarn {cnt}" + (f" · {brand}" if brand else ""), "", "yf", cnt, brand)
    for ec, nm, dept, desig in q("SELECT emp_code, name, department, designation FROM employees"):
        add("employee", ec, None, nm, f"{nm or ec}", str(desig or dept or ""), "payroll", ec, dept, desig)

    with con:
        con.execute("DELETE FROM search_index")
        con.executemany("INSERT INTO search_index (kind, skey, doc_date, party, title, fig, tab, arg, text) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def _parse(q):
    """Split a query into a date filter (ISO suffix or full), numeric tokens and free text."""
    q = (q or "").strip()
    date_sql, nums, words = None, [], []
    # dd/mm/yyyy or dd-mm-yyyy
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", q)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        date_sql = f"{y:04d}-{mo:02d}-{d:02d}"
        q = q[:m.start()] + " " + q[m.end():]
    else:
        m = re.search(r"\b(\d{1,2})[/-](\d{1,2})\b", q)                 # dd/mm -> match the month-day in any year
        if m:
            date_sql = "%%-%02d-%02d" % (int(m.group(2)), int(m.group(1)))
            q = q[:m.start()] + " " + q[m.end():]
        else:
            m = re.search(r"\b(\d{1,2})\s+([a-z]{3,9})\b", q.lower())    # "8 dec" / "8 december"
            if m and m.group(2)[:3] in MONTHS:
                date_sql = "%%-%02d-%02d" % (MONTHS[m.group(2)[:3]], int(m.group(1)))
                q = q[:m.start()] + " " + q[m.end():]
    for tok in q.split():
        (nums if re.fullmatch(r"\d+", tok) else words).append(tok.lower())
    return date_sql, nums, [w for w in words if len(w) >= 2 or w.isdigit()]


def query(con, cfg, text, role="full", per=8):
    """Parse `text` and return {groups:[{kind,label,rows,more}], total}. Role-limited; read-only. A number matches a
    key/no; a date matches the day; words match party/title/quality (prefix + contains)."""
    if role == "floor" or not enabled(cfg):
        return {"groups": [], "total": 0}
    date_sql, nums, words = _parse(text)
    if not (date_sql or nums or words):
        return {"groups": [], "total": 0}
    where, args = [], []
    if date_sql:
        where.append("doc_date LIKE ?" if "%" in date_sql else "doc_date = ?")
        args.append(date_sql)
    for n in nums:                                          # the number appears as a standalone token in the haystack
        where.append("(' '||text||' ' LIKE ? OR skey = ?)")
        args += [f"% {n}%", n]
    for w in words:
        where.append("text LIKE ?")
        args.append(f"%{w}%")
    allowed = None if role == "full" else ROLE_KINDS.get(role, set())
    rows = con.execute(f"SELECT kind, skey, doc_date, party, title, fig, tab, arg FROM search_index "
                       f"WHERE {' AND '.join(where)} ORDER BY doc_date IS NULL, doc_date DESC LIMIT 400", args).fetchall()
    by = {}
    for kind, skey, dd, party, title, fig, tab, arg in rows:
        if allowed is not None and kind not in allowed:
            continue
        by.setdefault(kind, []).append({"kind": kind, "key": skey, "date": dd, "party": party, "title": title,
                                        "fig": fig, "tab": tab, "arg": arg})
    groups, total = [], 0
    for kind, label in KIND_ORDER:
        g = by.get(kind)
        if not g:
            continue
        total += len(g)
        groups.append({"kind": kind, "label": label, "rows": g[:per], "more": max(0, len(g) - per)})
    return {"groups": groups, "total": total}
