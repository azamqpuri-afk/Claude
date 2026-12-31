"""
Spotlight search (0.25.6 item 7): type a date, a doc/GP number, a party or a quality and get the matching documents
and entities with a link to open them. A flat `search_index` table is rebuilt at each sync; a query parses the words
(number / date / text / combined), matches the index read-only and returns results grouped by kind, limited per group
and filtered to what the caller's role may see. A PRINTED number (gp no, trans no, doc no, set, loom) is matched
EXACTLY on the row's `pno` and ranked above any contains hit.

Generic: it indexes only the canonical store tables; nothing mill-specific lives here.
"""

import re
from datetime import date

# which kinds each non-owner role may search; the owner ('full') sees everything, 'floor' searches nothing
ROLE_KINDS = {
    "accountant": {"gatepass", "dispatch", "approval", "party"},
    "reports": {"approval"},
    "production": {"folding", "loading"},
    "loading": {"loading", "party"},
    "floor": set(),
}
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


def _nums(*vals):
    """The distinct whole-number tokens found in the values, as a space-joined string (for exact pno matching)."""
    out = []
    for v in vals:
        for n in re.findall(r"\d+", str(v) if v is not None else ""):
            if n not in out:
                out.append(n)
    return " ".join(out)


def reindex(con, cfg=None):
    """Rebuild the whole search index from the canonical tables. Each source is guarded so a missing table or column
    never breaks the rebuild. Returns the row count."""
    rows = []

    def add(kind, key, doc_date, party, title, fig, tab, arg, pno="", *extra, gid=""):
        # the haystack excludes `arg` (a routing value like a trans_id / voucher id) so an INTERNAL id never produces a
        # false text hit; only the printed key, party, title and the explicit extras are searchable. gid = the exact
        # gate_passes id for a gate-pass row (numbers repeat across types/years), so its card opens the right slip.
        rows.append((kind, str(key or ""), (str(doc_date)[:10] if doc_date else None), party or "", title, fig or "",
                     tab, str(arg or ""), _low(key, party, title, *extra), str(pno or ""), str(gid or "")))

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
        add("gatepass", no, gdate, party, f"{typ or 'Gate pass'} {no}", fig, "gate", no, _nums(gpno, geno), item, typ, direc, gid=gid)
    # YARN documents live in yarn_movements (not gate_passes): index them as gate-pass kind with the printed GP no
    _YTT = {"IGP_YARN": "Yarn IGP", "OGP_YARN": "Yarn OGP", "to_sizer": "Yarn to sizer", "from_sizer": "Yarn from sizer",
            "to_looms": "Yarn to looms", "from_looms": "Yarn from looms"}
    for no, tt, dd, party, kg in q(
            "SELECT COALESCE(gatepass_no, doc_no), tt, MAX(move_date), MAX(party_name), COALESCE(SUM(kg),0) "
            "FROM yarn_movements WHERE COALESCE(gatepass_no, doc_no) IS NOT NULL GROUP BY COALESCE(gatepass_no, doc_no), tt"):
        label = _YTT.get(str(tt or ""), f"Yarn {tt}" if tt else "Yarn doc")
        add("gatepass", no, dd, party, f"{label} {no}", (f"{kg:g} kg" if kg else ""), "gate", no, _nums(no), tt)
    for doc, trans, transno, dd, party, qual, meters, thaan in q(
            "SELECT MAX(doc_no), COALESCE(trans_id, doc_no), MAX(trans_no), MAX(dispatch_date), MAX(party_code), "
            "quality, COALESCE(SUM(meters),0), COALESCE(SUM(thaan),0) FROM fabric_dispatches "
            "GROUP BY COALESCE(trans_id, doc_no), quality"):
        pno = transno or doc
        add("dispatch", pno, dd, party, f"Fabric OGP {pno}" + (f" · {qual}" if qual else ""),
            f"{meters:g} m / {thaan:g} th", "gate", (trans or doc), _nums(transno, doc), qual)
    for did, dtype, erp_no, erp_date, state, verno in q(
            "SELECT id, doc_type, erp_no, erp_date, state, verify_no FROM approvals"):
        no = _nums(erp_no, verno)
        title = f"{dtype or 'Doc'} {no.split()[0] if no else (erp_no or '')}"
        add("approval", erp_no, erp_date, "", title, str(state or ""), "approvals", f"{dtype}:{erp_no}", no, verno, state)
    for vid, serial, vdate, party, qual, lot, state in q(
            "SELECT id, serial, v_date, COALESCE(party_name, party_code), quality, lot_no, state FROM loading_vouchers WHERE state<>'cancelled'"):
        add("loading", serial, vdate, party, f"Loading {serial}" + (f" · {qual}" if qual else ""),
            str(state or ""), "loading", vid, _nums(serial), lot, qual)
    for loom, cutd, qual, status, fm in q("SELECT loom, cut_date, quality, status, forms_total_m FROM folding_rolls"):
        add("folding", f"L{loom} {cutd}", cutd, "", f"Loom {loom} cut" + (f" · {qual}" if qual else ""),
            (f"{fm:g} m" if fm else ""), "folding", f"{loom}|{cutd}", _nums(loom), qual)

    # --- entities ----------------------------------------------------------------------------------
    for pc, pn, pt in q("SELECT party_code, party_name, party_type FROM parties"):
        add("party", pc, None, pn, pn or pc, str(pt or ""), "finance", pc, _nums(pc), pt)
    for cn, party, qual, om in q("SELECT contract_no, COALESCE(party_name, party_code), quality, ordered_meters FROM contracts"):
        add("contract", cn, None, party, f"Contract {cn}" + (f" · {qual}" if qual else ""),
            (f"{om:g} m" if om else ""), "weaving", cn, _nums(cn), qual)
    for lc, ln, shed in q("SELECT loom_code, loom_name, shed FROM looms"):
        add("loom", lc, None, "", f"Loom {ln or lc}", str(shed or ""), "weaving", lc, _nums(lc, ln), shed)
    for bn, setn, cn, loom, status in q("SELECT beam_no, set_no, contract_no, loom_code, status FROM beams"):
        add("beam", bn, None, "", f"Beam {bn}" + (f" · set {setn}" if setn else ""), str(status or ""),
            "weaving", bn, _nums(bn, setn), setn, cn, loom)
    seen_sets = set()
    for src, col in (("beams", "set_no"), ("beam_movements", "set_no"), ("fold_production", "set_no")):
        for (setn,) in q(f"SELECT DISTINCT {col} FROM {src} WHERE {col} IS NOT NULL"):
            if str(setn) in seen_sets:
                continue
            seen_sets.add(str(setn))
            add("beam", setn, None, "", f"Set {setn}", "", "weaving", setn, _nums(setn))
    for cnt, brand in q("SELECT DISTINCT count, brand FROM yarn_stock WHERE count IS NOT NULL"):
        add("count", cnt, None, "", f"Yarn {cnt}" + (f" · {brand}" if brand else ""), "", "yf", cnt, _nums(cnt), brand)
    for ec, nm, dept, desig in q("SELECT emp_code, name, department, designation FROM employees"):
        add("employee", ec, None, nm, f"{nm or ec}", str(desig or dept or ""), "payroll", ec, _nums(ec), dept, desig)

    with con:
        con.execute("DELETE FROM search_index")
        con.executemany("INSERT INTO search_index (kind, skey, doc_date, party, title, fig, tab, arg, text, pno, gid) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def _valid_dmy(d, mo):
    return 1 <= d <= 31 and 1 <= mo <= 12


def _parse(q):
    """Split a query into a date filter (ISO suffix or full), numeric tokens and free text. An INVALID date (e.g.
    '52/1') is not treated as a date - it falls through to text so counts/qualities like '52/1' or '31/34' match."""
    q = (q or "").strip()
    date_sql, loom_no = None, None
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", q)
    if m and _valid_dmy(int(m.group(1)), int(m.group(2))):
        y = int(m.group(3))
        y = y + 2000 if y < 100 else y
        date_sql = "%04d-%02d-%02d" % (y, int(m.group(2)), int(m.group(1)))
        q = q[:m.start()] + " " + q[m.end():]
    else:
        m = re.search(r"\b(\d{1,2})[/-](\d{1,2})\b", q)
        if m and _valid_dmy(int(m.group(1)), int(m.group(2))):
            date_sql = "%%-%02d-%02d" % (int(m.group(2)), int(m.group(1)))
            q = q[:m.start()] + " " + q[m.end():]
        else:
            m = re.search(r"\b(\d{1,2})\s+([a-z]{3,9})\b", q.lower())
            if m and m.group(2)[:3] in MONTHS and _valid_dmy(int(m.group(1)), MONTHS[m.group(2)[:3]]):
                date_sql = "%%-%02d-%02d" % (MONTHS[m.group(2)[:3]], int(m.group(1)))
                q = q[:m.start()] + " " + q[m.end():]
    ml = re.search(r"\bloom\s+(\d+)\b", q.lower())              # "loom 9" -> an exact loom filter
    if ml:
        loom_no = ml.group(1)
    nums, words = [], []
    for tok in q.split():
        (nums if re.fullmatch(r"[\d]+", tok) else words).append(tok.lower())
    words = [w for w in words if len(w) >= 2 or any(c.isdigit() for c in w)]
    return date_sql, nums, words, loom_no


def query(con, cfg, text, role="full", per=8):
    """Parse `text` and return {groups, total}. Role-limited; read-only. A printed number matches `pno` exactly and
    ranks above a contains hit; a date matches the day; words match party/title/quality (contains)."""
    if role == "floor" or not enabled(cfg):
        return {"groups": [], "total": 0}
    date_sql, nums, words, loom_no = _parse(text)
    if not (date_sql or nums or words or loom_no):
        return {"groups": [], "total": 0}
    where, args = [], []
    if date_sql:
        where.append("doc_date LIKE ?" if "%" in date_sql else "doc_date = ?")
        args.append(date_sql)
    for n in nums:                                             # exact printed-no OR a contains hit (ranked later)
        where.append("((' '||COALESCE(pno,'')||' ') LIKE ? OR skey = ? OR text LIKE ?)")
        args += [f"% {n} %", n, f"%{n}%"]
    for w in words:
        if w == "loom" and loom_no:
            continue                                           # the loom number does the filtering, not the word
        where.append("text LIKE ?")
        args.append(f"%{w}%")
    if loom_no:                                                # "loom 9" -> loom exactly 9 (folding + the loom entity)
        where.append("((' '||COALESCE(pno,'')||' ') LIKE ? AND kind IN ('folding','loom'))")
        args.append(f"% {loom_no} %")
    allowed = None if role == "full" else ROLE_KINDS.get(role, set())
    rows = con.execute(f"SELECT kind, skey, doc_date, party, title, fig, tab, arg, pno, COALESCE(gid,'') FROM search_index "
                       f"WHERE {' AND '.join(where)} LIMIT 600", args).fetchall()
    pset = set(nums)
    scored = []
    for kind, skey, dd, party, title, fig, tab, arg, pno, gid in rows:
        if allowed is not None and kind not in allowed:
            continue
        ptoks = set((pno or "").split())
        exact = bool(pset) and pset <= ptoks                   # every number token is an exact printed-no of this row
        r = {"kind": kind, "key": skey, "date": dd, "party": party, "title": title, "fig": fig, "tab": tab, "arg": arg}
        if gid:
            r["gid"] = gid                                     # the exact ERP slip id -> open that slip, not every no-38
        scored.append((0 if exact else 1, "" if not dd else dd, r))
    scored.sort(key=lambda s: (s[0], s[1] == "", _neg(s[1])))  # exact first, then newest date
    by = {}
    for _e, _d, r in scored:
        by.setdefault(r["kind"], []).append(r)
    groups, total = [], 0
    for kind, label in KIND_ORDER:
        g = by.get(kind)
        if not g:
            continue
        total += len(g)
        groups.append({"kind": kind, "label": label, "rows": g[:per], "more": max(0, len(g) - per)})
    try:                                                       # item 20 stage A: tag gate-pass hits that have photos
        from .gate_match import photos_by_number, photos_for_gatepass
        idx = photos_by_number(con)
        for grp in groups:
            if grp["kind"] != "gatepass":
                continue
            for r in grp["rows"]:
                if r.get("gid"):                               # a real gate_passes slip -> its OWN photos, not every no-38
                    ph = photos_for_gatepass(con, r["gid"])
                elif idx:                                      # a yarn doc (no slip) -> best-effort by printed number
                    d = "".join(ch for ch in str(r.get("arg") or "") if ch.isdigit())
                    ph = ((idx.get(f"in|{d}") or []) + (idx.get(f"out|{d}") or [])) if d else []
                else:
                    ph = []
                if ph:
                    r["photos"] = ph
    except Exception:
        pass
    return {"groups": groups, "total": total}


def _neg(iso):
    return tuple(-ord(c) for c in str(iso))                    # sort ISO dates descending as a secondary key
