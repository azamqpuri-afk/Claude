"""
Stage D of item 20: the ONE-TIME import of the old "Factory Entry Log" Google Sheet into Smart Layer.

Read-only on the sheet (via the owner-OAuth Drive xlsx export, since the Sheets API is disabled). Every imported row
is marked source='sheet' and carries a src_key so a re-run never duplicates (idempotent). Photos in the sheet are Drive
folder links — imported as a photo record pointing at that folder, not re-uploaded. Dates may be real dates or
dd/mm/yyyy text; both are handled. Run with `gate-app import-sheet` or the owner button.
"""

import io
import json
import re
from datetime import date, datetime

from . import gate_app

SRC = "sheet"


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _isodate(v):
    """A sheet date cell -> ISO yyyy-mm-dd. Accepts a real date/datetime or dd/mm/yyyy (or yyyy-mm-dd) text."""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return m.group(0)
    m = re.match(r"^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", s)
    if m:
        dd, mm, yy = (int(x) for x in m.groups())
        yy += 2000 if yy < 100 else 0
        try:
            return date(yy, mm, dd).isoformat()
        except ValueError:
            return ""
    return ""


def _export_xlsx(cfg):
    """The old sheet as xlsx bytes, via the owner's Drive export. Returns (bytes, None) or (None, reason)."""
    sid = str(cfg["gate_app"].get("migrate_sheet_id") or "").strip()
    if not sid:
        return None, "no [gate_app].migrate_sheet_id configured"
    drive, reason = gate_app._drive(cfg)
    if reason:
        return None, reason
    try:
        data = drive.svc.files().export_media(
            fileId=sid, mimeType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet").execute()
        return (data if isinstance(data, (bytes, bytearray)) else bytes(data)), None
    except Exception as e:
        return None, f"sheet export failed: {str(e)[:150]}"


def _sheet_rows(wb, title):
    """[{header: value}] for a tab by (loose) title match; [] when the tab is absent."""
    want = re.sub(r"\s+", "", title.lower())
    ws = next((wb[s] for s in wb.sheetnames if re.sub(r"\s+", "", s.lower()) == want), None)
    if ws is None:
        return []
    it = ws.iter_rows(values_only=True)
    try:
        header = [str(h or "").strip() for h in next(it)]
    except StopIteration:
        return []
    rows = []
    for r in it:
        if not any(c not in (None, "") for c in r):
            continue
        rows.append({header[i]: r[i] for i in range(min(len(header), len(r)))})
    return rows


def _get(row, *names):
    for n in names:
        for k, v in row.items():
            if k.strip().lower() == n.strip().lower():
                return v
    return None


def _photo(con, kind, eid, role, link, filename="(imported)"):
    con.execute("INSERT INTO gate_app_photos (entry_kind, entry_id, role, drive_id, drive_link, filename, caption, "
                "read_status, read_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (kind, eid, role, "", str(link or ""), filename, "", "none", None, _now()))


def _have(con, table, src_key):
    return con.execute(f"SELECT id FROM {table} WHERE source LIKE 'sheet%' AND src_key=?", (src_key,)).fetchone()


def _purge_sheet(con):
    """Remove the rows a previous import wrote (source like 'sheet%') so a re-import rebuilds cleanly (also fixing any
    old float-form keys). PRESERVES any imported row the owner has since touched in Smart Layer — locked, or edited
    (updated_at > created_at) — those are skipped and not re-imported. Owner-entered rows (source '') are untouched.
    Returns the number of preserved rows."""
    keep = "AND state != 'locked' AND (updated_at IS NULL OR updated_at <= created_at)"
    ent = [r[0] for r in con.execute(f"SELECT id FROM gate_entries WHERE source LIKE 'sheet%' {keep}")]
    rec = [r[0] for r in con.execute(f"SELECT id FROM gate_records WHERE source LIKE 'sheet%' {keep}")]
    preserved = (con.execute("SELECT COUNT(*) FROM gate_entries WHERE source LIKE 'sheet%'").fetchone()[0] - len(ent)
                 + con.execute("SELECT COUNT(*) FROM gate_records WHERE source LIKE 'sheet%'").fetchone()[0] - len(rec))
    if ent:
        qs = ",".join("?" * len(ent))
        con.execute(f"DELETE FROM gate_app_photos WHERE entry_kind IN ('inward','outward','store') AND entry_id IN ({qs})", ent)
        con.execute(f"DELETE FROM gate_entry_lines WHERE entry_id IN ({qs})", ent)
        con.execute(f"DELETE FROM gate_entries WHERE id IN ({qs})", ent)
    if rec:
        qs = ",".join("?" * len(rec))
        con.execute(f"DELETE FROM gate_app_photos WHERE entry_kind IN ('attendance','yarn_stock','meter_solar','guest','beam_stock') "
                    f"AND entry_id IN ({qs})", rec)
        con.execute(f"DELETE FROM gate_records WHERE id IN ({qs})", rec)
    return preserved


def import_sheet(con, cfg, force=False):
    """Import every tab of the old sheet. Re-runnable: it rebuilds its own rows from the sheet (the read-only source),
    preserving any imported row the owner has since edited/locked. Once the cut-over date has passed it refuses without
    force, so a stray re-run can't disturb live data. Returns a per-tab count dict (+ preserved), or {ok: False}."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    cutover = str(cfg["gate_app"].get("cutover_date") or "")[:10]
    if cutover and not force and date.today().isoformat() > cutover:
        return {"ok": False, "error": f"the gate app went live on {cutover}; re-importing the old sheet now could "
                f"disturb live data. Re-run with --force (CLI) if you are sure.", "needs_force": True}
    raw, reason = _export_xlsx(cfg)
    if reason:
        return {"ok": False, "error": reason}
    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as e:
        return {"ok": False, "error": f"could not read the sheet: {str(e)[:150]}"}
    n = {}
    with con:
        preserved = _purge_sheet(con)                         # rebuild cleanly, but keep rows edited/locked since import
        n["inward"] = _imp_gate(con, wb, "Inward Log", "inward")
        n["outward"] = _imp_gate(con, wb, "Outward Log", "outward")
        n["pending"] = _imp_pending(con, wb)
        n["attendance"] = _imp_attendance(con, wb)
        n["read_queue_att"] = _imp_read_queue(con, wb)
        n["guest"] = _imp_typed(con, cfg, wb, "Guest Log", "guest")
        n["meter_solar"] = _imp_typed(con, cfg, wb, "Meter Solar Log", "meter_solar")
        n["yarn_stock"] = _imp_typed(con, cfg, wb, "Yarn Stock Log", "yarn_stock")
        n["beam_stock"] = _imp_typed(con, cfg, wb, "Beam Stock Log", "beam_stock")
        n["store"] = _imp_store(con, wb)
    return {"ok": True, "imported": n, "total": sum(n.values()), "preserved": preserved}


def _imp_gate(con, wb, tab, kind):
    """Inward/Outward Log: several rows per entry -> group by (register #, date). Photos column = a Drive folder link."""
    direction = {"inward": "in", "outward": "out"}[kind]
    groups = {}
    for row in _sheet_rows(wb, tab):
        d = _isodate(_get(row, "Date"))
        reg = _s(_get(row, "Register #", "Register No", "Register"))
        if not (d or reg):
            continue
        key = f"{kind}|{reg}|{d}"
        g = groups.setdefault(key, {"date": d, "reg": reg, "gp": "", "party": "", "vehicle": "", "time": "",
                                    "recv": "", "erp": "", "lines": [], "photos": set()})
        g["gp"] = g["gp"] or _s(_get(row, "Gate Pass #", "Gate Pass No"))
        g["party"] = g["party"] or _s(_get(row, "Party"))
        g["vehicle"] = g["vehicle"] or _s(_get(row, "Vehicle Number", "Vehicle"))
        g["time"] = g["time"] or _s(_get(row, "Time"))
        g["recv"] = g["recv"] or _s(_get(row, "Received By"))
        g["erp"] = g["erp"] or _s(_get(row, "ERP #", "ERP No"))
        det = str(_get(row, "Detail") or "").strip()
        if det or _get(row, "Meters") or _get(row, "Pieces") or _get(row, "Quantity"):
            g["lines"].append((det, _get(row, "Meters"), _get(row, "Pieces"), _get(row, "Quantity")))
        for ph in (_get(row, "Photos"), _get(row, "Media")):
            if ph:
                g["photos"].add(str(ph).strip())
    made = 0
    for key, g in groups.items():
        if _have(con, "gate_entries", key):
            continue
        eid = con.execute(
            "INSERT INTO gate_entries (kind, direction, e_date, register_no, gp_no, erp_no, party, vehicle, e_time, "
            "received_by, state, made_by, made_role, created_at, updated_at, source, src_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, direction, g["date"], g["reg"], g["gp"], g["erp"], g["party"], g["vehicle"], g["time"], g["recv"],
             "saved", "import", "sheet", _now(), _now(), SRC, key)).lastrowid
        for i, (det, m, p, q) in enumerate(g["lines"]):
            con.execute("INSERT INTO gate_entry_lines (entry_id, seq, line_type, detail, meters, pieces, quantity, bags, cones) "
                        "VALUES (?,?,?,?,?,?,?,0,0)", (eid, i + 1, "fabric", det, gate_app._f(m), gate_app._f(p), gate_app._f(q)))
        for link in sorted(g["photos"]):
            _photo(con, kind, eid, "folder", link)
        made += 1
    return made


def _imp_pending(con, wb):
    """Pending Queue (Status Draft): real gate passes that were never 'submitted' in the old app. Import them as
    SAVED (source 'sheet-draft') so they match the ERP, skipping any already in the logs. The old JSON sometimes SWAPS
    registerNo and gatePassNo, so the register field carries ALL the candidate numbers (outer registerNo first); the
    matcher expands them and links on whichever equals an ERP ge_no."""
    made = 0
    for row in _sheet_rows(wb, "Pending Queue"):
        if str(_get(row, "Status") or "").strip().lower() != "draft":
            continue
        try:
            data = json.loads(_get(row, "Data") or "{}")
        except (ValueError, TypeError):
            continue
        direction = str(data.get("direction") or "").strip().lower()
        kind = "inward" if direction.startswith("in") else "outward"
        ent = data.get("entry") or {}
        d = _isodate(data.get("date") or ent.get("date"))
        # candidate register numbers, outer registerNo first (the old JSON swaps registerNo/gatePassNo on some rows)
        cands, seen = [], set()
        for v in (data.get("registerNo"), ent.get("gatePassNo"), data.get("gatePassNo"), ent.get("registerNo")):
            s = _s(v)
            if s and s not in seen:
                seen.add(s)
                cands.append(s)
        reg = cands[0] if cands else ""
        logkey = f"{kind}|{reg}|{d}"
        if _have(con, "gate_entries", logkey) or _have(con, "gate_entries", "pending|" + logkey):
            continue                                          # already a real log row for this pass
        eid = con.execute(
            "INSERT INTO gate_entries (kind, direction, e_date, register_no, gp_no, party, vehicle, state, made_by, "
            "made_role, created_at, updated_at, source, src_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, {"inward": "in", "outward": "out"}[kind], d, " ".join(cands), _s(ent.get("gatePassNo")),
             _s(data.get("party")), ", ".join(data.get("vehicleNos") or []), "saved", "import", "sheet-draft",
             _now(), _now(), "sheet-draft", "pending|" + logkey)).lastrowid
        if data.get("photosUrl"):
            _photo(con, kind, eid, "folder", data["photosUrl"])
        made += 1
    return made


def _imp_attendance(con, wb):
    """Attendance Log: import the Media links as register-page photos per (date, page from Shift). Keeps no typed rows
    (dropped by the owner); the legacy typed data stays only as the sheet itself."""
    shift_page = {"general": "General", "day": "Day", "night": "Night", "atg": "General", "atd": "Day", "atn": "Night"}
    made = 0
    for row in _sheet_rows(wb, "Attendance Log"):
        d = _isodate(_get(row, "Date"))
        media = _get(row, "Media")
        if not (d and media):
            continue
        shift = str(_get(row, "Shift") or "").strip().lower()
        page = shift_page.get(shift, "General")
        made += _att_photo(con, d, page, str(media).strip())
    return made


def _imp_read_queue(con, wb):
    """Read Queue rows Kind=ATT (Ref atg/atd/atn) with a Photo Link + Entry Date -> attendance page photos."""
    ref_page = {"atg": "General", "atd": "Day", "atn": "Night"}
    made = 0
    for row in _sheet_rows(wb, "Read Queue"):
        if str(_get(row, "Kind") or "").strip().upper() != "ATT":
            continue
        d = _isodate(_get(row, "Entry Date", "Date"))
        link = _get(row, "Photo Link", "Photo", "Media")
        page = ref_page.get(str(_get(row, "Ref") or "").strip().lower())
        if d and link and page:
            made += _att_photo(con, d, page, str(link).strip())
    return made


def _att_photo(con, d, page, link):
    key = f"{d}|{page}|{link}"
    if _have(con, "gate_records", "attphoto|" + key):
        return 0
    rec = con.execute("SELECT id FROM gate_records WHERE kind='attendance' AND r_date=? AND page=?", (d, page)).fetchone()
    if rec:
        rid = rec[0]
    else:
        rid = con.execute("INSERT INTO gate_records (kind, r_date, page, ref, body_json, state, made_by, made_role, "
                          "created_at, updated_at, source, src_key) VALUES ('attendance',?,?,?,?, 'saved','import','sheet',?,?,?,?)",
                          (d, page, "", "{}", _now(), _now(), SRC, "att|" + d + "|" + page)).lastrowid
    _photo(con, "attendance", rid, "page", link)
    # a marker row so the same (date,page,link) is not re-imported
    con.execute("INSERT INTO gate_records (kind, r_date, page, ref, body_json, state, made_by, made_role, created_at, "
                "updated_at, source, src_key) VALUES ('att_photo_marker',?,?,?, '{}','saved','import','sheet',?,?,?,?)",
                (d, page, "", _now(), _now(), SRC, "attphoto|" + key))
    return 1


def _imp_typed(con, cfg, wb, tab, kind):
    """Guest / Meter Solar / Yarn Stock / Beam Stock logs -> typed records (source='sheet'), idempotent by natural key."""
    from . import gate_records
    alias = {str(k).strip().lower(): str(v) for k, v in (cfg["gate_app"].get("yarn_type_alias") or {}).items()}
    made = 0
    for row in _sheet_rows(wb, tab):
        d = _isodate(_get(row, "Date"))
        if not d:
            continue
        if kind == "guest":
            fields = {"name": _s(_get(row, "Guest Name", "Name")), "guest_of": _s(_get(row, "Guest Of")),
                      "car_no": _s(_get(row, "Car Number", "Car No")), "time_in": _s(_get(row, "Time In")),
                      "time_out": _s(_get(row, "Time Out"))}
            key = f"{d}|{fields['name']}|{fields['time_in']}"
            ref = ""
        elif kind == "meter_solar":
            ref = _s(_get(row, "Reading Time")) or "Reading"
            fields = {f: _s(_get(row, f)) for f in gate_records.meter_fields(cfg)}
            fields["reading_time"] = ref
            key = f"{d}|{ref}"
        elif kind == "yarn_stock":
            yt = _s(_get(row, "Yarn Type"))
            ref = alias.get(yt.strip().lower(), yt)
            fields = {"fresh_bags": _s(_get(row, "Fresh Bags")), "fresh_cones": _s(_get(row, "Fresh Cones")),
                      "rewind_bags": _s(_get(row, "Rewind Bags")), "rewind_cones": _s(_get(row, "Rewind Cones")),
                      "yarn_type": ref}
            key = f"{d}|{ref}"
        else:  # beam_stock
            ref = _s(_get(row, "Quality"))
            fields = {"beam_numbers": _s(_get(row, "Beam Numbers")), "quality": ref}
            key = f"{d}|{ref}"
        if _have(con, "gate_records", kind + "|" + key):
            continue
        rid = con.execute("INSERT INTO gate_records (kind, r_date, page, ref, body_json, state, made_by, made_role, "
                          "created_at, updated_at, source, src_key) VALUES (?,?,?,?,?,'saved','import','sheet',?,?,?,?)",
                          (kind, d, "", ref, json.dumps(fields), _now(), _now(), SRC, kind + "|" + key)).lastrowid
        media = _get(row, "Media")
        if media:
            _photo(con, kind, rid, "photo", str(media).strip())
        made += 1
    return made


def _imp_store(con, wb):
    """Store Photos: Slip # + a Drive folder + disposition + notes -> a store entry with a folder photo."""
    made = 0
    for row in _sheet_rows(wb, "Store Photos"):
        d = _isodate(_get(row, "Date"))
        slip = _s(_get(row, "Slip #", "Slip No", "Slip"))
        if not (d or slip):
            continue
        key = f"store|{slip}|{d}"
        if _have(con, "gate_entries", key):
            continue
        eid = con.execute(
            "INSERT INTO gate_entries (kind, direction, e_date, slip_no, disposition, notes, state, made_by, made_role, "
            "created_at, updated_at, source, src_key) VALUES ('store','',?,?,?,?, 'saved','import','sheet',?,?,?,?)",
            (d, slip, _s(_get(row, "Disposition")), _s(_get(row, "Notes")), _now(), _now(), SRC, key)).lastrowid
        if _get(row, "Folder"):
            _photo(con, "store", eid, "folder", str(_get(row, "Folder")).strip())
        made += 1
    return made


def _s(v):
    """A cell as clean text. An integer-valued float from the xlsx export ("5298.0", "12.0") becomes "5298" / "12" —
    otherwise register/slip/GP numbers never match the ERP."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    return str(v).strip()
