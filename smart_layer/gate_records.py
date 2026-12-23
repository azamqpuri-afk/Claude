"""
Stage B of item 20: ATTENDANCE as register-page PHOTOS only.

The gate login photographs the attendance register pages each day, tagged by date and page (General / Day / Night) —
no typed times, no Gemini time-read, no duty-rule maths in this bundle (those were dropped by the owner; the old
settings stay in config but unused). One gate_records row per (date, page); the photos hang off it in gate_app_photos
with entry_kind 'attendance', stored privately in the owner's Drive. The owner sees the photos on the Attendance view
and in the half-month pack (gate_pack.py). A date/page with no photo well after the day is flagged in the morning line.

Everything is read-only on the ERP.
"""

from datetime import date, datetime, timedelta

from . import gate_app

ATT_KIND = "attendance"


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def pages(cfg):
    return list(cfg["gate_app"].get("attendance_pages") or ["General", "Day", "Night"])


def save_attendance(con, cfg, data, who="", role="reports"):
    """Create or fetch the attendance record for a (date, page). One row per pair; photos are added separately
    (upload-first). Returns {ok, id, date, page}."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    d = str(data.get("date") or date.today().isoformat())[:10]
    page = str(data.get("page") or "").strip() or pages(cfg)[0]
    if page not in pages(cfg):
        return {"ok": False, "error": "bad page"}
    rid = data.get("id")
    row = None
    if rid:
        row = con.execute("SELECT id FROM gate_records WHERE id=? AND kind=?", (rid, ATT_KIND)).fetchone()
        if not row:
            return {"ok": False, "error": "record not found"}
        rid = row[0]
    else:
        row = con.execute("SELECT id FROM gate_records WHERE kind=? AND r_date=? AND page=?", (ATT_KIND, d, page)).fetchone()
        rid = row[0] if row else None
    with con:
        if rid:
            con.execute("UPDATE gate_records SET updated_at=? WHERE id=?", (_now(), rid))
        else:
            rid = con.execute("INSERT INTO gate_records (kind, r_date, page, ref, body_json, state, made_by, made_role, "
                              "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (ATT_KIND, d, page, "", "{}", "saved", str(who or "")[:60], str(role or "")[:20],
                               _now(), _now())).lastrowid
    return {"ok": True, "id": rid, "date": d, "page": page}


def _attendance_root(drive, cfg):
    """The private 'Attendance Photos' folder in the owner's Drive (reuses the same existing-folder resolver idea)."""
    name = cfg["gate_app"].get("attendance_photos_root", "Attendance Photos")
    from .approvals.drive import _norm
    cands = [f for f in drive.children("root", folders_only=True) if _norm(f.get("name")) == _norm(name)]
    return cands[0]["id"] if cands else drive.create_folder("root", name)


def upload_attendance_photo(con, cfg, rid, data, mime="image/jpeg", ext="jpg", caption="", drive=None):
    """Upload one register-page photo into the owner's Drive (private) under Attendance Photos/<dd-mm-yyyy>/<page>,
    and record it against the attendance row. `drive` may be injected for a test. Read-only on the ERP."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    rec = con.execute("SELECT r_date, page FROM gate_records WHERE id=? AND kind=?", (rid, ATT_KIND)).fetchone()
    if not rec:
        return {"ok": False, "error": "record not found"}
    d, page = rec
    if drive is None:
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    try:
        from .approvals.drive import ensure_child_folder
        folder = ensure_child_folder(drive, ensure_child_folder(drive, _attendance_root(drive, cfg),
                                                                 gate_app._dmy_folder(d)), page)
        existing = gate_app.photos_of(con, ATT_KIND, rid)
        name = gate_app._photo_filename(existing, "page", ext)
        fid = drive.upload(folder, name, data, mime=mime)
    except Exception as e:
        return {"ok": False, "error": f"Drive upload failed: {str(e)[:150]}"}
    link = f"https://drive.google.com/file/d/{fid}/view"
    res = gate_app.add_photo(con, cfg, ATT_KIND, rid, "page", drive_id=fid, drive_link=link, filename=name, caption=caption)
    return {**res, "drive_link": link, "filename": name}


def list_attendance(con, cfg, day=None, start=None, end=None):
    """Attendance rows (newest first), each with its photo count and photos. Filter by a single day or a [start, end]
    range (inclusive). For the owner's Attendance view and the half-month pack."""
    where, args = ["kind=?"], [ATT_KIND]
    if day:
        where.append("r_date=?")
        args.append(str(day)[:10])
    if start:
        where.append("r_date>=?")
        args.append(str(start)[:10])
    if end:
        where.append("r_date<=?")
        args.append(str(end)[:10])
    rows = con.execute(f"SELECT id, r_date, page, state, made_by FROM gate_records WHERE {' AND '.join(where)} "
                       f"ORDER BY r_date DESC, page", args).fetchall()
    out = []
    for rid, d, page, state, who in rows:
        ph = gate_app.photos_of(con, ATT_KIND, rid)
        out.append({"id": rid, "date": d, "page": page, "state": state, "made_by": who,
                    "photos": ph, "photo_count": len(ph)})
    return out


def _with_photos(con, start, end):
    """The set of (date, page) in [start, end] that have at least one attendance photo."""
    got = set()
    for rid, d, page in con.execute("SELECT id, r_date, page FROM gate_records WHERE kind=? AND r_date>=? AND r_date<=?",
                                    (ATT_KIND, start, end)):
        if con.execute("SELECT 1 FROM gate_app_photos WHERE entry_kind=? AND entry_id=? LIMIT 1", (ATT_KIND, rid)).fetchone():
            got.add((d, page))
    return got


def missing_attendance(con, cfg, as_of=None, start=None, end=None):
    """The (date, page) pairs expected but with NO photo. A day is only 'due' once attendance_missing_hours have passed
    since its midnight (so ~noon the next day with the default 36h). Over [start, end] when given, else a lookback."""
    now = datetime.now()
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    miss_h = float(cfg["gate_app"].get("attendance_missing_hours", 36) or 36)
    if not start:
        start = (as_of - timedelta(days=16)).isoformat()
    if not end:
        end = as_of.isoformat()
    got = _with_photos(con, str(start)[:10], str(end)[:10])
    pgs = pages(cfg)
    out = []
    d0, d1 = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])
    dd = d0
    while dd <= d1:
        due = datetime(dd.year, dd.month, dd.day) + timedelta(hours=miss_h) <= now
        if due:
            for page in pgs:
                if (dd.isoformat(), page) not in got:
                    out.append({"date": dd.isoformat(), "page": page})
        dd += timedelta(days=1)
    return out


def missing_line(con, cfg, as_of=None):
    """A morning info line when yesterday's (or an earlier due) attendance page has no photo."""
    if not gate_app.enabled(cfg):
        return ""
    miss = missing_attendance(con, cfg, as_of, start=(date.today() - timedelta(days=3)).isoformat())
    if not miss:
        return ""
    from .dates import dmy
    bits = ", ".join(f"{dmy(m['date'])} {m['page']}" for m in miss[:8]) + (" …" if len(miss) > 8 else "")
    return f"🕑 Attendance photo missing: {bits}"
