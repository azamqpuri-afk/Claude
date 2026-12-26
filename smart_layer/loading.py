"""
Digital loading voucher / packing slip (0.25.6 item 14).

The folding/loading staff enter each loading on a phone: party, quality, lot, vehicle and a grid of thaan metres (and
a weight per thaan for weighed qualities). It replaces the owner's Apps Script packing slip. Every voucher is stored
HERE only - nothing is written to the ERP - and later reconciled, read-only, against the ERP fabric OUTWARD passes
(fabric_dispatches): several vouchers (lots) may link to one gate pass and one voucher to several, so the tally sums
the linked vouchers' thaans/metres against the linked passes' pieces/metres, flags a party mismatch, and watches the
metres tolerance. A duplicate-entry guard warns on an identical thaan list for the same party within a few days.

Generic: the mill name/address, the weighed qualities and every tolerance live in config; the ERP columns feed the
canonical fabric_dispatches, never this module.
"""

from datetime import date, datetime, timedelta

from .dates import dmy

STATES = ("draft", "saved", "locked", "cancelled")


def enabled(cfg):
    try:
        return bool(cfg["loading"].get("enabled", True))
    except Exception:
        return False


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _history(con, vid, who, role, action, detail=""):
    con.execute("INSERT INTO loading_voucher_history (voucher_id, at, who, role, action, detail) VALUES (?,?,?,?,?,?)",
                (vid, _now(), str(who or "")[:60], str(role or "")[:20], str(action)[:40], str(detail)[:500]))


def _serial(con, yr):
    """The next serial for a year: 'YYYY-NNNN', NNNN counting up within the year."""
    n = 0
    for (s,) in con.execute("SELECT serial FROM loading_vouchers WHERE serial LIKE ?", (f"{yr}-%",)):
        try:
            n = max(n, int(str(s).split("-")[1]))
        except (IndexError, ValueError):
            pass
    return f"{yr}-{n + 1:04d}"


def gm(weight_kg, metres):
    """Grams per metre = kg x 1000 / metres, to 1 decimal. None when either side is missing or zero (owner's rule:
    leave the g/m cell blank then). Generic — used on every row, the total, and the PDF, in every login."""
    w, m = _f(weight_kg), _f(metres)
    if weight_kg in (None, "") or w <= 0 or m <= 0:
        return None
    return round(w * 1000.0 / m, 1)


def _lines_of(con, vid):
    return [{"seq": seq, "metres": _f(m), "weight_kg": (_f(w) if w is not None else None), "grade": g or "",
             "gm": gm(w, m)}
            for seq, m, w, g in con.execute(
                "SELECT seq, metres, weight_kg, grade FROM loading_voucher_lines WHERE voucher_id=? ORDER BY seq", (vid,))]


def _sig(lines):
    """The duplicate signature: the ordered list of (metres, weight) rounded, so an identical grid is caught."""
    return [(round(_f(l.get("metres")), 2), (round(_f(l.get("weight_kg")), 2) if l.get("weight_kg") not in (None, "") else None))
            for l in lines]


def duplicate_of(con, party_code, lines, days, exclude_id=None, around=None):
    """An existing non-cancelled voucher of the same party within +-days whose thaan list is identical, or None."""
    sig = _sig(lines)
    if not sig:
        return None
    d0 = (around or date.today())
    lo, hi = (d0 - timedelta(days=days)).isoformat(), (d0 + timedelta(days=days)).isoformat()
    for vid, serial in con.execute(
            "SELECT id, serial FROM loading_vouchers WHERE party_code=? AND state<>'cancelled' AND v_date BETWEEN ? AND ?"
            + (" AND id<>?" if exclude_id else ""),
            ((party_code, lo, hi) + ((exclude_id,) if exclude_id else ()))):
        if _sig(_lines_of(con, vid)) == sig:
            return {"id": vid, "serial": serial}
    return None


def save(con, cfg, data, who="", role="full"):
    """Create or update a voucher (its lines replaced). Returns {ok, id, serial} or {duplicate: {...}} when an identical
    thaan list exists and confirm_duplicate is not set. Enforces the edit rights (maker until locked; 'full' anything).
    Nothing is written to the ERP."""
    if not enabled(cfg):
        return {"ok": False, "error": "loading module is off"}
    vid = data.get("id")
    lines = [l for l in (data.get("lines") or []) if _f(l.get("metres")) > 0 or _f(l.get("weight_kg")) > 0]
    party_code = str(data.get("party_code") or "").strip()
    v_date = str(data.get("date") or data.get("v_date") or "")[:10] or date.today().isoformat()
    if not party_code:
        return {"ok": False, "error": "a party is required"}
    if not lines:
        return {"ok": False, "error": "at least one thaan is required"}
    cur = None
    if vid:
        cur = con.execute("SELECT made_by, state FROM loading_vouchers WHERE id=?", (vid,)).fetchone()
        if not cur:
            return {"ok": False, "error": "voucher not found"}
        made_by, state = cur
        if state == "locked" and role != "full":
            return {"ok": False, "error": "voucher is locked"}
        if state == "cancelled":
            return {"ok": False, "error": "voucher is cancelled"}
        if role != "full" and str(made_by or "") != str(who or ""):
            return {"ok": False, "error": "only the maker (or the owner) can edit this voucher"}
    around = None
    try:
        around = date.fromisoformat(v_date)
    except ValueError:
        pass
    if not data.get("confirm_duplicate"):
        dup = duplicate_of(con, party_code, lines, int(cfg["loading"].get("duplicate_days", 3) or 3), exclude_id=vid, around=around)
        if dup:
            return {"ok": False, "duplicate": dup}
    fields = {"v_date": v_date, "party_code": party_code, "party_name": str(data.get("party_name") or "").strip(),
              "quality": str(data.get("quality") or "").strip(), "contract_no": str(data.get("contract_no") or "").strip(),
              "lot_no": str(data.get("lot_no") or "").strip(), "vehicle_no": str(data.get("vehicle_no") or "").strip(),
              "remarks": str(data.get("remarks") or "").strip(), "weigh": 1 if data.get("weigh") else 0}
    with con:
        if vid:
            sets = ", ".join(f"{k}=?" for k in fields) + ", updated_at=?"
            con.execute(f"UPDATE loading_vouchers SET {sets} WHERE id=?", (*fields.values(), _now(), vid))
            con.execute("DELETE FROM loading_voucher_lines WHERE voucher_id=?", (vid,))
            _history(con, vid, who, role, "edit", f"{len(lines)} thaan" + (" (confirmed not a duplicate)" if data.get("confirm_duplicate") else ""))
            serial = con.execute("SELECT serial FROM loading_vouchers WHERE id=?", (vid,)).fetchone()[0]
        else:
            yr = v_date[:4]
            serial = _serial(con, yr)
            cols = ["serial", *fields.keys(), "state", "made_by", "made_role", "created_at", "updated_at"]
            vals = [serial, *fields.values(), "saved", str(who or "")[:60], str(role or "")[:20], _now(), _now()]
            cur2 = con.execute(f"INSERT INTO loading_vouchers ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", vals)
            vid = cur2.lastrowid
            _history(con, vid, who, role, "create", f"{serial}: {len(lines)} thaan" + (" (confirmed not a duplicate)" if data.get("confirm_duplicate") else ""))
        con.executemany("INSERT INTO loading_voucher_lines (voucher_id, seq, metres, weight_kg, grade) VALUES (?,?,?,?,?)",
                        [(vid, i + 1, _f(l.get("metres")), (_f(l["weight_kg"]) if l.get("weight_kg") not in (None, "") else None),
                          str(l.get("grade") or "")) for i, l in enumerate(lines)])
    return {"ok": True, "id": vid, "serial": serial}


def set_state(con, cfg, vid, state, who="", role="full", reason=""):
    """Lock or cancel a voucher - owner ('full') only."""
    if role != "full":
        return {"ok": False, "error": "only the owner can lock or cancel a voucher"}
    if state not in ("locked", "cancelled", "saved"):
        return {"ok": False, "error": "bad state"}
    row = con.execute("SELECT state FROM loading_vouchers WHERE id=?", (vid,)).fetchone()
    if not row:
        return {"ok": False, "error": "voucher not found"}
    with con:
        con.execute("UPDATE loading_vouchers SET state=?, cancel_reason=?, updated_at=? WHERE id=?",
                    (state, str(reason or "")[:500] if state == "cancelled" else None, _now(), vid))
        _history(con, vid, who, role, state, reason)
    return {"ok": True, "id": vid, "state": state}


def totals(lines):
    th = len(lines)
    tm = round(sum(_f(l["metres"]) for l in lines), 1)
    tkg = round(sum(_f(l["weight_kg"]) for l in lines if l.get("weight_kg") not in (None, "")), 2)
    return {"thaan": th, "metres": tm, "kg": tkg, "gm": gm(tkg, tm)}   # total g/m = total kg x 1000 / total metres


def _voucher_row(con, row, cols):
    d = dict(zip(cols, row))
    d["lines"] = _lines_of(con, d["id"])
    d["totals"] = totals(d["lines"])
    return d


_VCOLS = ("id", "serial", "v_date", "party_code", "party_name", "quality", "contract_no", "lot_no", "vehicle_no",
          "remarks", "weigh", "state", "made_by", "made_role", "cancel_reason", "created_at", "updated_at")


def get(con, cfg, vid):
    row = con.execute(f"SELECT {','.join(_VCOLS)} FROM loading_vouchers WHERE id=?", (vid,)).fetchone()
    if not row:
        return None
    d = _voucher_row(con, row, _VCOLS)
    d["history"] = [{"at": at, "who": w, "role": r, "action": a, "detail": de} for at, w, r, a, de in con.execute(
        "SELECT at, who, role, action, detail FROM loading_voucher_history WHERE voucher_id=? ORDER BY id", (vid,))]
    _flag_weights(con, cfg, [d])
    return d


def list_vouchers(con, cfg, who="", role="full", party=None, quality=None, day=None, limit=300):
    where, args = ["1=1"], []
    if role not in ("full",):                             # a sender sees own vouchers + today's from others
        where.append("(made_by=? OR v_date=?)")
        args += [str(who or ""), date.today().isoformat()]
    if party:
        where.append("party_code=?")
        args.append(party)
    if quality:
        where.append("quality=?")
        args.append(quality)
    if day:
        where.append("v_date=?")
        args.append(str(day)[:10])
    rows = con.execute(f"SELECT {','.join(_VCOLS)} FROM loading_vouchers WHERE {' AND '.join(where)} "
                       f"ORDER BY v_date DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
    out = [_voucher_row(con, r, _VCOLS) for r in rows]
    _flag_weights(con, cfg, out)
    return out


# ---- weight check: a thaan's kg/m vs the quality's running average -------------------------------

def _quality_avg_kgm(con):
    avg = {}
    for q, sm, sk in con.execute(
            "SELECT v.quality, COALESCE(SUM(l.metres),0), COALESCE(SUM(l.weight_kg),0) FROM loading_vouchers v "
            "JOIN loading_voucher_lines l ON l.voucher_id=v.id WHERE v.state<>'cancelled' AND l.weight_kg IS NOT NULL "
            "GROUP BY v.quality"):
        if _f(sm) > 0 and _f(sk) > 0:
            avg[q] = _f(sk) / _f(sm)
    return avg


def _flag_weights(con, cfg, vouchers):
    tol = _f(cfg["loading"].get("weight_tol_pct", 5.0)) / 100.0
    avg = _quality_avg_kgm(con)
    for v in vouchers:
        a = avg.get(v.get("quality"))
        v["expected_gm"] = round(a * 1000.0, 1) if a else None   # the quality's running g/m, shown next to the total
        for ln in v.get("lines", []):
            ln["weight_flag"] = False
            if a and ln.get("weight_kg") not in (None, "") and _f(ln["metres"]) > 0:
                kgm = _f(ln["weight_kg"]) / _f(ln["metres"])
                ln["weight_flag"] = abs(kgm - a) > a * tol


# ---- ERP OGP reconciliation (read-only) ----------------------------------------------------------

def _ogps(con, lo, hi):
    """ERP fabric OUTWARD passes grouped by gate-pass doc_no within [lo, hi]: party, quality, date, thaan, metres."""
    out = {}
    try:
        # one OGP can carry SEVERAL qualities, so reconcile at the LINE level - per (trans_id, quality). Key by
        # trans_id (doc_no repeats every year); fall back to doc_no when the ERP has no trans_id.
        for trans, doc, dd, party, qual, thaan, meters in con.execute(
                "SELECT COALESCE(trans_id, doc_no), MAX(doc_no), MAX(dispatch_date), MAX(party_code), quality, "
                "COALESCE(SUM(thaan),0), COALESCE(SUM(meters),0) FROM fabric_dispatches "
                "WHERE direction='out' AND dispatch_date BETWEEN ? AND ? GROUP BY COALESCE(trans_id, doc_no), quality",
                (lo, hi)):
            key = f"{trans}|{_normq(qual)}"
            out[key] = {"key": key, "trans_id": str(trans), "doc_no": str(doc), "date": str(dd)[:10] if dd else None,
                        "party_code": party or "", "quality": qual or "", "thaan": int(_f(thaan)),
                        "metres": round(_f(meters), 1)}
    except Exception:
        pass
    return out


def reconcile(con, cfg, as_of=None):
    """Tally the loading vouchers against the ERP fabric OGPs. Returns link-groups (the connected components of the
    stored voucher<->OGP links) each with its summed thaan/metres tally and a status, the auto-suggested links for
    the link editor, and the unlinked / no-OGP-yet vouchers. Read-only."""
    lc = cfg["loading"]
    today = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    link_days = int(lc.get("link_days", 2) or 2)
    tol = _f(lc.get("metres_tol_pct", 0.5))
    no_ogp_h = _f(lc.get("no_ogp_hours", 24))
    lo = (today - timedelta(days=30)).isoformat()
    hi = today.isoformat()
    vs = {v["id"]: v for v in list_vouchers(con, cfg, role="full", limit=2000)
          if v["state"] != "cancelled" and lo <= (v["v_date"] or "") <= hi}
    ogps = _ogps(con, lo, hi)
    links = [(vid, doc) for vid, doc in con.execute("SELECT voucher_id, ogp_doc_no FROM loading_voucher_links")
             if vid in vs and str(doc) in ogps]

    # connected components over nodes ("V", id) and ("O", doc)
    adj = {}
    for vid, doc in links:
        adj.setdefault(("V", vid), set()).add(("O", str(doc)))
        adj.setdefault(("O", str(doc)), set()).add(("V", vid))
    seen, groups = set(), []
    for node in list(adj):
        if node in seen:
            continue
        stack, comp = [node], []
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            comp.append(n)
            stack.extend(adj.get(n, ()))
        gv = [vs[i] for k, i in comp if k == "V"]
        go = [ogps[d] for k, d in comp if k == "O"]
        groups.append(_tally(gv, go, tol))

    linked_v = {i for k, i in seen if k == "V"}
    suggest = {}                                          # voucher id -> [suggested ogp doc_nos]
    unlinked = []
    for v in vs.values():
        if v["id"] in linked_v:
            continue
        cand = [o["key"] for o in ogps.values()
                if o["party_code"] == v["party_code"] and _samequal(o["quality"], v["quality"])
                and _within(o["date"], v["v_date"], link_days)]
        if cand:
            suggest[v["id"]] = cand
        age_h = _age_hours(v["v_date"], today)
        unlinked.append({**_slim(v), "suggested": cand,
                         "status": ("no ERP OGP yet" if (not cand and age_h >= no_ogp_h) else "unlinked")})
    return {"groups": groups, "suggestions": suggest, "unlinked": unlinked,
            "ogps": list(ogps.values()), "window": {"from": lo, "to": hi}}


def _slim(v):
    return {"id": v["id"], "serial": v["serial"], "v_date": v["v_date"], "party_code": v["party_code"],
            "party_name": v["party_name"], "quality": v["quality"], "lot_no": v["lot_no"], "state": v["state"],
            "thaan": v["totals"]["thaan"], "metres": v["totals"]["metres"]}


def _tally(vouchers, ogps, tol):
    tv = sum(v["totals"]["thaan"] for v in vouchers)
    mv = round(sum(v["totals"]["metres"] for v in vouchers), 1)
    te = sum(o["thaan"] for o in ogps)
    me = round(sum(o["metres"] for o in ogps), 1)
    vparties = {v["party_code"] for v in vouchers if v["party_code"]}
    oparties = {o["party_code"] for o in ogps if o["party_code"]}
    diffs = []
    if tv != te:
        diffs.append("thaan")
    if me and abs(mv - me) > me * tol / 100.0:
        diffs.append("metres")
    if vparties and oparties and vparties != oparties:
        diffs.append("party")
    return {"vouchers": [_slim(v) for v in vouchers], "ogps": ogps, "thaan_v": tv, "thaan_erp": te,
            "metres_v": mv, "metres_erp": me, "metres_diff": round(mv - me, 1), "diffs": diffs,
            "status": "tallied" if not diffs else "check",
            "parties_v": sorted(vparties), "parties_erp": sorted(oparties)}


def _normq(q):
    import re
    return " ".join(re.sub(r"[\"']", "", str(q or "")).upper().split())   # case / spaces / quotes insensitive


def _samequal(a, b):
    return _normq(a) == _normq(b)


def _within(a, b, days):
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days) <= days
    except Exception:
        return True


def _age_hours(v_date, today):
    try:
        return (datetime.combine(today, datetime.min.time()) - datetime.fromisoformat(str(v_date)[:10])).total_seconds() / 3600.0
    except Exception:
        return 0.0


def link(con, vid, doc_no, who="", role="full", remove=False):
    """Confirm or remove a voucher<->OGP link - owner only."""
    if role != "full":
        return {"ok": False, "error": "only the owner can edit links"}
    with con:
        if remove:
            con.execute("DELETE FROM loading_voucher_links WHERE voucher_id=? AND ogp_doc_no=?", (vid, str(doc_no)))
        else:
            if not con.execute("SELECT 1 FROM loading_voucher_links WHERE voucher_id=? AND ogp_doc_no=?", (vid, str(doc_no))).fetchone():
                con.execute("INSERT INTO loading_voucher_links (voucher_id, ogp_doc_no, linked_by, linked_at) VALUES (?,?,?,?)",
                            (vid, str(doc_no), str(who or "")[:60], _now()))
        _history(con, vid, who, role, "unlink" if remove else "link", str(doc_no))
    return {"ok": True}


def count_line(con, cfg):
    """A one-line loading summary for the morning push, or None."""
    if not enabled(cfg):
        return None
    try:
        d = reconcile(con, cfg)
    except Exception:
        return None
    check = sum(1 for g in d["groups"] if g["status"] != "tallied")
    noogp = sum(1 for u in d["unlinked"] if u["status"] == "no ERP OGP yet")
    parts = []
    if check:
        parts.append(f"{check} loading group(s) not tallied")
    if noogp:
        parts.append(f"{noogp} with no ERP gate pass")
    return ("📦 Loading: " + ", ".join(parts) + ".") if parts else None


def pdf_slip(con, cfg, vid):
    """The Packing Slip PDF (bytes) for one voucher. Lazy reportlab import so the module loads without it."""
    v = get(con, cfg, vid)
    if not v:
        return None
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas
    comp = cfg["company"] if "company" in getattr(cfg, "data", {}) else cfg.get("company", {})
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    y = h - 18 * mm
    c.setFont("Helvetica-Bold", 15)
    slip_name = str((cfg["loading"].get("slip_name") or "").strip() or comp.get("name") or "Mill")
    c.drawCentredString(w / 2, y, slip_name)
    y -= 6 * mm
    if comp.get("address"):
        c.setFont("Helvetica", 9)
        c.drawCentredString(w / 2, y, str(comp.get("address")))
        y -= 6 * mm
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(w / 2, y, "Packing Slip")
    y -= 9 * mm
    c.setFont("Helvetica", 10)
    hdr = [("Serial", v["serial"]), ("Date", dmy(v["v_date"])), ("Party", v["party_name"] or v["party_code"]),
           ("Quality", v["quality"]), ("Lot", v["lot_no"]), ("Vehicle", v["vehicle_no"])]
    for label, val in hdr:
        if val:
            c.drawString(18 * mm, y, f"{label}: {val}")
            y -= 6 * mm
    y -= 2 * mm
    weigh = bool(v["weigh"]) or any(l.get("weight_kg") not in (None, "") for l in v["lines"])
    per = 12
    c.setFont("Helvetica-Bold", 9)
    c.drawString(18 * mm, y, "Thaan metres" + ("  (kg below)" if weigh else "") + ":")
    y -= 6 * mm
    c.setFont("Helvetica", 8)
    for i in range(0, len(v["lines"]), per):
        chunk = v["lines"][i:i + per]
        c.drawString(18 * mm, y, "  ".join(f"{i + j + 1:>2}:{_f(l['metres']):g}" for j, l in enumerate(chunk)))
        y -= 5 * mm
        if weigh:
            c.drawString(18 * mm, y, "  ".join(f"   {(_f(l['weight_kg']) if l.get('weight_kg') not in (None,'') else 0):g}" for l in chunk))
            y -= 5 * mm
            c.drawString(18 * mm, y, "  ".join(f"   {(l.get('gm') if l.get('gm') is not None else '-')}" for l in chunk) + "   g/m")
            y -= 5 * mm
        if y < 25 * mm:
            c.showPage()
            y = h - 20 * mm
            c.setFont("Helvetica", 8)
    t = v["totals"]
    y -= 3 * mm
    c.setFont("Helvetica-Bold", 10)
    tot = f"Total thaan: {t['thaan']}    Total metres: {t['metres']:g}"
    if weigh:
        tot += f"    Total kg: {t['kg']:g}"
        if t.get("gm") is not None:
            tot += f"    g/m: {t['gm']}"
        if v.get("expected_gm") is not None:
            tot += f"    (expected g/m: {v['expected_gm']})"
    c.drawString(18 * mm, y, tot)
    y -= 7 * mm
    c.setFont("Helvetica", 8)
    c.drawString(18 * mm, y, f"Made by: {v['made_by']}    Printed: {dmy(date.today().isoformat())} {datetime.now().strftime('%I:%M %p')}")
    c.showPage()
    c.save()
    return buf.getvalue()
