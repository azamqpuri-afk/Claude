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

# Stage C typed records. yarn_stock is one row per (date, yarn type) with a carry-forward pre-fill; meter_solar is one
# row per date; guest is a log (one row per visit). Fields live in body_json so a mill can shape meter/solar via config.
YARN_FIELDS = ("fresh_bags", "fresh_cones", "rewind_bags", "rewind_cones")
GUEST_FIELDS = ("name", "guest_of", "car_no", "time_in", "time_out")
TYPED_KINDS = ("yarn_stock", "meter_solar", "guest", "beam_stock")
CARRY = {"yarn_stock": True, "meter_solar": True, "guest": False, "beam_stock": True}   # kinds that pre-fill from last
# the per-(date) uniqueness key (None = a log of many rows per day); meter/solar allows two readings a day, keyed by
# the reading time; beam stock is one row per quality.
KEYED = {"yarn_stock": "yarn_type", "meter_solar": "reading_time", "guest": None, "beam_stock": "quality"}


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def meter_fields(cfg):
    return list(cfg["gate_app"].get("meter_solar_fields") or ["WAPDA meter", "Solar meter", "Generator meter"])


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


def _loads(s):
    import json
    try:
        return json.loads(s) if s else {}
    except (ValueError, TypeError):
        return {}


def save_typed(con, cfg, kind, data, who="", role="reports"):
    """Create or update a typed record (yarn_stock / meter_solar / guest). yarn_stock upserts per (date, yarn_type);
    meter_solar upserts per date; guest always inserts a new log row. Fields are stored in body_json. Returns
    {ok, id, date}."""
    import json
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    if kind not in TYPED_KINDS:
        return {"ok": False, "error": "bad kind"}
    d = str(data.get("date") or date.today().isoformat())[:10]
    key_field = KEYED.get(kind)
    ref = str(data.get(key_field) or "").strip() if key_field else ""
    if key_field and not ref:
        return {"ok": False, "error": f"{key_field.replace('_', ' ')} is required"}
    fields = {k: v for k, v in (data.get("fields") or {}).items()}
    if key_field:
        fields[key_field] = ref
    rid = data.get("id")
    row = None
    if rid:
        row = con.execute("SELECT id FROM gate_records WHERE id=? AND kind=?", (rid, kind)).fetchone()
        if not row:
            return {"ok": False, "error": "record not found"}
        rid = row[0]
    elif KEYED.get(kind) is not None:                            # one per (date, key): yarn type / reading time / quality
        row = con.execute("SELECT id FROM gate_records WHERE kind=? AND r_date=? AND ref=?", (kind, d, ref)).fetchone()
        rid = row[0] if row else None
    with con:
        if rid:
            merged = _loads(con.execute("SELECT body_json FROM gate_records WHERE id=?", (rid,)).fetchone()[0])
            merged.update(fields)                               # keep fields the form didn't resend (e.g. rewind counts)
            con.execute("UPDATE gate_records SET ref=?, body_json=?, updated_at=? WHERE id=?",
                        (ref, json.dumps(merged), _now(), rid))
        else:
            rid = con.execute("INSERT INTO gate_records (kind, r_date, page, ref, body_json, state, made_by, made_role, "
                              "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (kind, d, "", ref, json.dumps(fields), "saved", str(who or "")[:60],
                               str(role or "")[:20], _now(), _now())).lastrowid
    return {"ok": True, "id": rid, "date": d, "ref": ref}


def list_typed(con, cfg, kind, day=None, start=None, end=None, limit=400):
    where, args = ["kind=?"], [kind]
    if day:
        where.append("r_date=?")
        args.append(str(day)[:10])
    if start:
        where.append("r_date>=?")
        args.append(str(start)[:10])
    if end:
        where.append("r_date<=?")
        args.append(str(end)[:10])
    rows = con.execute(f"SELECT id, r_date, ref, body_json, made_by FROM gate_records WHERE {' AND '.join(where)} "
                       f"ORDER BY r_date DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
    out = []
    for rid, d, ref, body, who in rows:
        ph = gate_app.photos_of(con, kind, rid)
        out.append({"id": rid, "date": d, "ref": ref, "fields": _loads(body), "made_by": who,
                    "photos": ph, "photo_count": len(ph)})
    return out


def carry_forward(con, cfg, kind, ref=None, before=None):
    """The fields of the most recent PRIOR record of this kind (and ref, for yarn_stock), to pre-fill the next entry."""
    if not CARRY.get(kind):
        return {}
    where, args = ["kind=?"], [kind]
    if KEYED.get(kind) is not None and ref:
        where.append("ref=?")
        args.append(str(ref).strip())
    if before:
        where.append("r_date<?")
        args.append(str(before)[:10])
    row = con.execute(f"SELECT body_json FROM gate_records WHERE {' AND '.join(where)} ORDER BY r_date DESC, id DESC LIMIT 1",
                      args).fetchone()
    return _loads(row[0]) if row else {}


def yarn_types_seen(con, cfg):
    """The yarn types entered before (for the dropdown), newest first."""
    return [r[0] for r in con.execute("SELECT ref, MAX(r_date) FROM gate_records WHERE kind='yarn_stock' AND ref<>'' "
                                      "GROUP BY ref ORDER BY MAX(r_date) DESC") if r[0]]


def _typed_root(drive, cfg, kind):
    names = {"yarn_stock": "Yarn Stock Photos", "meter_solar": "Meter Solar Photos", "guest": "Guest Photos"}
    name = names.get(kind, "Gate Record Photos")
    from .approvals.drive import _norm
    cands = [f for f in drive.children("root", folders_only=True) if _norm(f.get("name")) == _norm(name)]
    return cands[0]["id"] if cands else drive.create_folder("root", name)


def upload_record_photo(con, cfg, kind, rid, data, mime="image/jpeg", ext="jpg", caption="", drive=None):
    """One optional photo for a typed record, private in the owner's Drive under '<Kind> Photos/<dd-mm-yyyy>'."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    rec = con.execute("SELECT r_date FROM gate_records WHERE id=? AND kind=?", (rid, kind)).fetchone()
    if not rec:
        return {"ok": False, "error": "record not found"}
    if drive is None:
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    try:
        from .approvals.drive import ensure_child_folder
        folder = ensure_child_folder(drive, _typed_root(drive, cfg, kind), gate_app._dmy_folder(rec[0]))
        existing = gate_app.photos_of(con, kind, rid)
        name = gate_app._photo_filename(existing, "photo", ext)
        fid = drive.upload(folder, name, data, mime=mime)
    except Exception as e:
        return {"ok": False, "error": f"Drive upload failed: {str(e)[:150]}"}
    link = f"https://drive.google.com/file/d/{fid}/view"
    res = gate_app.add_photo(con, cfg, kind, rid, "photo", drive_id=fid, drive_link=link, filename=name, caption=caption)
    return {**res, "drive_link": link, "filename": name}


def _num(v):
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def _cones_per_bag(cfg, yarn_type, label):
    """Cones per bag for a yarn type, from [weft_check].cones_per_bag — tried by the mapped weft label, the raw yarn
    type, and the leading number of each (the config keys look like '52' / '54' / '34'). None when not configured."""
    import re
    cpb = (cfg["weft_check"].get("cones_per_bag") or {}) if "weft_check" in getattr(cfg, "data", {}) else {}
    if not cpb:
        return None
    keys = []
    for s in (label, yarn_type):
        s = str(s or "")
        if s:
            keys.append(s)
            m = re.match(r"\s*(\d+)", s)
            if m:
                keys.append(m.group(1))
    for k in keys:
        for ck, cv in cpb.items():
            if str(ck).strip().lower() == k.strip().lower():
                return float(cv or 0) or None
    return None


def physical_yarn_vs_live(con, cfg, day=None):
    """Compare the physically-counted yarn stock (bags + cones -> kg) for `day` with item-11's weft LIVE godown per
    count, and flag a gap beyond BOTH the weft-stock thresholds (alert_pct and alert_kg). Bags/cones convert with
    [weft_check].bag_kg and cones_per_bag; the typed Yarn Type maps to a weft count label via [gate_app].yarn_type_alias.
    Returns a list of rows (mapped and unmapped). Read-only."""
    day = str(day or date.today())[:10]
    wc = cfg["weft_check"] if "weft_check" in getattr(cfg, "data", {}) else {}
    bag_kg = float(wc.get("bag_kg", 45.36) or 45.36)
    ws = cfg["weft_stock"] if "weft_stock" in getattr(cfg, "data", {}) else {}
    alert_pct = float(ws.get("alert_pct", 2.0) or 2.0)
    alert_kg = float(ws.get("alert_kg", 50.0) or 50.0)
    alias = {str(k).strip().lower(): str(v) for k, v in (cfg["gate_app"].get("yarn_type_alias") or {}).items()}
    live = {}
    try:
        from .textile import weft_stock
        if weft_stock.enabled(cfg):                          # a live comparison is meaningless without an opening stock
            for r in weft_stock.positions(con, cfg, as_of=date.fromisoformat(day))["rows"]:
                if r.get("opening"):                         # only counts with an opening have a real godown figure
                    live[str(r["count"]).strip().lower()] = r["godown"]
    except Exception:
        live = {}
    out = []
    for e in list_typed(con, cfg, "yarn_stock", day=day):
        yt = e["ref"]
        f = e["fields"]
        bags = _num(f.get("fresh_bags")) + _num(f.get("rewind_bags"))
        cones = _num(f.get("fresh_cones")) + _num(f.get("rewind_cones"))
        label = alias.get(yt.strip().lower(), yt)
        cpb = _cones_per_bag(cfg, yt, label)
        note = ""
        phys_kg = bags * bag_kg
        if cones:
            if cpb:
                phys_kg += cones * bag_kg / cpb
            else:
                note = "cones not converted (no cones-per-bag)"
        live_kg = live.get(str(label).strip().lower())
        row = {"yarn_type": yt, "label": label, "bags": bags, "cones": cones, "physical_kg": round(phys_kg, 1),
               "live_kg": None if live_kg is None else round(live_kg, 1), "note": note}
        if live_kg is None:
            row["note"] = (note + "; " if note else "") + "not matched to a weft count"
            row["diff"] = None
            row["alert"] = False
        else:
            diff = phys_kg - live_kg
            row["diff"] = round(diff, 1)
            row["alert"] = abs(diff) > alert_pct / 100.0 * abs(live_kg) and abs(diff) > alert_kg
        out.append(row)
    return out


def yarn_gap_line(con, cfg, day=None):
    """A morning line when a physical yarn count is off the live stock beyond the thresholds."""
    if not gate_app.enabled(cfg):
        return ""
    try:
        rows = physical_yarn_vs_live(con, cfg, day or (date.today() - timedelta(days=1)).isoformat())
    except Exception:
        return ""
    bad = [r for r in rows if r.get("alert")]
    if not bad:
        return ""
    from .dates import dmy
    bits = ", ".join(f"{r['yarn_type']} {r['diff']:+,.0f} kg" for r in bad[:6])
    return f"🧵 Physical yarn vs live off: {bits}"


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
    ref = as_of if hasattr(as_of, "isoformat") else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    miss = missing_attendance(con, cfg, as_of, start=(ref - timedelta(days=3)).isoformat())   # look back FROM as_of, not today
    if not miss:
        return ""
    from .dates import dmy
    bits = ", ".join(f"{dmy(m['date'])} {m['page']}" for m in miss[:8]) + (" …" if len(miss) > 8 else "")
    return f"🕑 Attendance photo missing: {bits}"
