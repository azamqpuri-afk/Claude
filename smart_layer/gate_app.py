"""
Gate screens inside Smart Layer (0.25.6 item 20) — the replacement for the mill's "Dost Entry" Apps Script app.

Stage 1 (this module): the INWARD / OUTWARD / STORE gate entries, entered by the gate login ('reports') on a phone.
The flow is UPLOAD-FIRST: the first photo creates a DRAFT, later photos update it, and the maker submits once the
form is right. Each entry is stored HERE only (photos live on the owner's Drive — Stage 2); the ERP is never written.
Every save/edit is logged; the maker may edit until the owner locks. Attendance / guest / meter / yarn- and beam-stock
records (gate_records) and the Drive upload + slip reader come in the later stages.

Generic: parties, designations and every label come from config / the canonical tables; no mill specifics live here.
"""

import json
from datetime import date, datetime

KINDS = ("inward", "outward", "store")
STATES = ("draft", "saved", "locked", "cancelled")
_DIR = {"inward": "in", "outward": "out", "store": ""}

ENTRY_COLS = ("id", "kind", "direction", "e_date", "register_no", "gp_no", "erp_no", "party_code", "party", "vehicle",
              "e_time", "received_by", "caption", "slip_no", "disposition", "notes", "drive_folder", "state",
              "made_by", "made_role", "created_at", "updated_at")
_SCALAR = ("e_date", "register_no", "gp_no", "erp_no", "party_code", "party", "vehicle", "e_time", "received_by",
           "caption", "slip_no", "disposition", "notes")


def enabled(cfg):
    try:
        return bool(cfg["gate_app"].get("enabled", True))
    except Exception:
        return False


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _history(con, kind, eid, who, role, action, field="", old=None, new=None):
    con.execute("INSERT INTO gate_entry_history (entry_kind, entry_id, at, who, role, field, old_value, new_value, action) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (kind, eid, _now(), str(who or "")[:60], str(role or "")[:20], field,
                                               None if old is None else str(old), None if new is None else str(new),
                                               str(action)[:40]))


def _lines_of(con, eid):
    return [{"seq": s, "line_type": lt or "fabric", "detail": d or "", "meters": _f(m), "pieces": _f(p),
             "quantity": _f(q), "bags": _f(b), "cones": _f(c)}
            for s, lt, d, m, p, q, b, c in con.execute(
                "SELECT seq, line_type, detail, meters, pieces, quantity, bags, cones FROM gate_entry_lines "
                "WHERE entry_id=? ORDER BY seq", (eid,))]


def photos_of(con, kind, eid):
    return [{"id": pid, "role": role, "drive_id": did, "drive_link": link, "filename": fn, "caption": cap,
             "read_status": rs, "read": _loads(rj)}
            for pid, role, did, link, fn, cap, rs, rj in con.execute(
                "SELECT id, role, drive_id, drive_link, filename, caption, read_status, read_json FROM gate_app_photos "
                "WHERE entry_kind=? AND entry_id=? ORDER BY id", (kind, eid))]


def _loads(s):
    try:
        return json.loads(s) if s else None
    except (ValueError, TypeError):
        return None


def save_entry(con, cfg, data, who="", role="reports"):
    """Create or update an inward/outward/store gate entry (its lines replaced). On create it is a DRAFT unless
    `submit` is set. The maker may edit until the owner locks; 'full' may edit anything. Returns {ok, id, state}."""
    if not enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    kind = str(data.get("kind") or "inward").lower()
    if kind not in KINDS:
        return {"ok": False, "error": "bad kind"}
    eid = data.get("id")
    cur = None
    if eid:
        cur = con.execute("SELECT kind, state, made_by FROM gate_entries WHERE id=?", (eid,)).fetchone()
        if not cur:
            return {"ok": False, "error": "entry not found"}
        kind, state, made_by = cur[0], cur[1], cur[2]
        if state == "locked" and role != "full":
            return {"ok": False, "error": "entry is locked"}
        if state == "cancelled":
            return {"ok": False, "error": "entry is cancelled"}
        if role != "full" and str(made_by or "") != str(who or ""):
            return {"ok": False, "error": "only the maker (or the owner) can edit this entry"}
    direction = _DIR.get(kind, "")
    fields = {k: (str(data.get(k) or "").strip()) for k in _SCALAR}
    if not fields["e_date"]:
        fields["e_date"] = str(data.get("date") or "").strip() or date.today().isoformat()   # UI sends 'date'
    fields["e_date"] = fields["e_date"][:10]
    lines = data.get("lines") or []
    want_state = "saved" if data.get("submit") else None
    with con:
        if eid:
            sets = ", ".join(f"{k}=?" for k in _SCALAR) + ", updated_at=?"
            params = [fields[k] for k in _SCALAR] + [_now()]
            if want_state:
                sets += ", state=?"
                params.append(want_state)
            con.execute(f"UPDATE gate_entries SET {sets} WHERE id=?", (*params, eid))
            con.execute("DELETE FROM gate_entry_lines WHERE entry_id=?", (eid,))
            _history(con, kind, eid, who, role, "submit" if want_state else "edit")
        else:
            cols = ["kind", "direction", *_SCALAR, "state", "made_by", "made_role", "created_at", "updated_at"]
            vals = [kind, direction, *[fields[k] for k in _SCALAR], (want_state or "draft"),
                    str(who or "")[:60], str(role or "")[:20], _now(), _now()]
            eid = con.execute(f"INSERT INTO gate_entries ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})", vals).lastrowid
            _history(con, kind, eid, who, role, "create")
        con.executemany("INSERT INTO gate_entry_lines (entry_id, seq, line_type, detail, meters, pieces, quantity, bags, cones) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        [(eid, i + 1, str(ln.get("line_type") or "fabric"), str(ln.get("detail") or ""),
                          _f(ln.get("meters")), _f(ln.get("pieces")), _f(ln.get("quantity")), _f(ln.get("bags")),
                          _f(ln.get("cones"))) for i, ln in enumerate(lines)])
        st = con.execute("SELECT state FROM gate_entries WHERE id=?", (eid,)).fetchone()[0]
    return {"ok": True, "id": eid, "state": st}


def set_entry_state(con, cfg, eid, state, who="", role="full", reason=""):
    """Lock or cancel an entry — owner ('full') only. (Submitting is done through save_entry.)"""
    if role != "full":
        return {"ok": False, "error": "only the owner can lock or cancel an entry"}
    if state not in ("locked", "cancelled", "saved"):
        return {"ok": False, "error": "bad state"}
    row = con.execute("SELECT kind FROM gate_entries WHERE id=?", (eid,)).fetchone()
    if not row:
        return {"ok": False, "error": "entry not found"}
    with con:
        con.execute("UPDATE gate_entries SET state=?, notes=COALESCE(?,notes), updated_at=? WHERE id=?",
                    (state, (reason or None) if state == "cancelled" else None, _now(), eid))
        _history(con, row[0], eid, who, role, state, new=reason)
    return {"ok": True, "id": eid, "state": state}


def add_photo(con, cfg, entry_kind, eid, role_name, drive_id="", drive_link="", filename="", caption="", read_status="none"):
    """Record a photo/video attached to an entry (the actual Drive upload is Stage 2; this stores its reference and
    read status). A SLIP photo starts in the read queue when [gate_app].read_slips is on."""
    rs = read_status
    if role_name == "slip" and read_status == "none" and cfg["gate_app"].get("read_slips", True):
        rs = "waiting"
    with con:
        pid = con.execute("INSERT INTO gate_app_photos (entry_kind, entry_id, role, drive_id, drive_link, filename, "
                          "caption, read_status, read_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (entry_kind, eid, role_name, drive_id, drive_link, filename, caption, rs, None, _now())).lastrowid
    return {"ok": True, "id": pid, "read_status": rs}


def remove_photo(con, pid):
    with con:
        con.execute("DELETE FROM gate_app_photos WHERE id=?", (pid,))   # Stage 2 also trashes the Drive file
    return {"ok": True}


# ---- Slip-read queue (Stage 2c): a SLIP photo -> Gemini -> pre-fill the draft -----------------------
# A slip photo is read in the background (or on demand). What it reads fills only the BLANK fields of the
# entry — the maker's own typing is never overwritten — and anything the slip disagrees with is flagged for
# review, never changed. Read-only on the ERP. The reader (smart_layer.gate.ocr) and its Gemini config live
# in [gate]; this only queues, merges and flags.

_READ_MAP = (("ge_no", "register_no"), ("gp_no", "gp_no"), ("party", "party"), ("vehicle", "vehicle"))


def _iso_date(s):
    """OCR gives the slip date as DD-MM-YY(YY) (sometimes with / or .); return ISO YYYY-MM-DD, or ''."""
    s = str(s or "").strip()
    if not s:
        return ""
    import re
    m = re.match(r"^\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\s*$", s)
    if not m:
        return s[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", s) else ""
    dd, mm, yy = (int(x) for x in m.groups())
    if yy < 100:
        yy += 2000
    try:
        return date(yy, mm, dd).isoformat()
    except ValueError:
        return ""


def _nkey(v):
    return "".join(ch for ch in str(v or "").upper() if ch.isalnum())


def _same_party(a, b):
    na, nb = _nkey(a), _nkey(b)
    if not na or not nb:
        return True
    if na in nb or nb in na:
        return True
    import difflib
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.7


def merge_read(entry, read):
    """Pure: given the current entry (dict) and an OCR read (dict), return {fill, review}. `fill` is the blank
    entry fields the slip can pre-fill; `review` flags fields the maker already filled that the slip disagrees with."""
    fill, review = {}, []
    pairs = [(rk, ek, str(read.get(rk) or "").strip()) for rk, ek in _READ_MAP]
    pairs.append(("date", "e_date", _iso_date(read.get("date"))))
    for rk, ek, rv in pairs:
        if not rv:
            continue
        cur = str(entry.get(ek) or "").strip()
        if not cur:
            fill[ek] = rv
        elif ek == "party":
            if not _same_party(cur, rv):
                review.append({"field": ek, "slip": rv, "entry": cur})
        elif _nkey(cur) != _nkey(rv):
            review.append({"field": ek, "slip": rv, "entry": cur})
    d = str(read.get("direction") or "").strip().lower()
    if d in ("in", "out") and entry.get("direction") and d != entry.get("direction"):
        review.append({"field": "direction", "slip": d, "entry": entry.get("direction")})
    rlines = read.get("lines") if isinstance(read.get("lines"), list) else []
    if rlines:
        fill["_lines"] = [{"detail": str(l.get("item") or ""), "qty": str(l.get("qty") or ""),
                           "unit": str(l.get("unit") or "")} for l in rlines if isinstance(l, dict)]
    return {"fill": fill, "review": review}


def read_photo(con, cfg, pid, image_bytes=None, drive=None, reader=None):
    """Read one slip photo now: OCR it, store the result on the photo, and pre-fill the entry's blank fields
    (never overwriting the maker; disagreements are flagged, not changed). `image_bytes`/`drive`/`reader` may be
    injected for a test. Returns {ok, fill, review, model} or {ok: False, error}."""
    if not enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    row = con.execute("SELECT entry_kind, entry_id, role, drive_id FROM gate_app_photos WHERE id=?", (pid,)).fetchone()
    if not row:
        return {"ok": False, "error": "photo not found"}
    entry_kind, eid, role_name, drive_id = row
    if role_name != "slip":
        return {"ok": False, "error": "only slip photos are read"}
    if image_bytes is None:
        if not drive_id:
            return {"ok": False, "error": "photo has no Drive file yet"}
        if drive is None:
            drive, reason = _drive(cfg)
            if reason:
                return {"ok": False, "error": reason}
        try:
            image_bytes = drive.download(drive_id)
        except Exception as e:
            return {"ok": False, "error": f"Drive download failed: {str(e)[:150]}"}
    if reader is None:
        from .gate.ocr import read_slip as reader
    res = reader(con, cfg, image_bytes)
    if not isinstance(res, dict) or not res.get("ok"):
        err = (res or {}).get("error", "read failed") if isinstance(res, dict) else "read failed"
        with con:
            con.execute("UPDATE gate_app_photos SET read_status='failed', read_json=? WHERE id=?",
                        (json.dumps({"error": err}), pid))
        return {"ok": False, "error": err}
    entry = get_entry(con, cfg, eid)
    locked = (not entry) or entry.get("state") in ("locked", "cancelled")
    m = merge_read(entry or {}, res) if not locked else {"fill": {}, "review": []}
    fill = dict(m["fill"])
    suggest_lines = fill.pop("_lines", None)
    scalar_fill = {k: v for k, v in fill.items() if k in _SCALAR}
    with con:
        if scalar_fill and not locked:
            sets = ", ".join(f"{k}=?" for k in scalar_fill) + ", updated_at=?"
            con.execute(f"UPDATE gate_entries SET {sets} WHERE id=?", (*scalar_fill.values(), _now(), eid))
        if suggest_lines and not locked and not (entry or {}).get("lines"):
            con.executemany("INSERT INTO gate_entry_lines (entry_id, seq, line_type, detail, meters, pieces, quantity, bags, cones) "
                            "VALUES (?,?,'fabric',?,0,0,?,0,0)",
                            [(eid, i + 1, l["detail"], _f(l["qty"])) for i, l in enumerate(suggest_lines)])
        con.execute("UPDATE gate_app_photos SET read_status='read', read_json=? WHERE id=?",
                    (json.dumps({"fields": {k: res.get(k) for k in ("direction", "ge_no", "gp_no", "date", "party", "vehicle", "lines")},
                                 "filled": sorted(scalar_fill) + (["lines"] if suggest_lines and not (entry or {}).get("lines") else []),
                                 "review": m["review"], "model": res.get("model")}), pid))
        _history(con, entry_kind, eid, "slip-reader", "system", "slip-read",
                 new=("filled " + ", ".join(sorted(scalar_fill))) if scalar_fill else ("review: " + ", ".join(r["field"] for r in m["review"]) if m["review"] else "no change"))
    return {"ok": True, "id": pid, "entry_id": eid, "fill": scalar_fill,
            "suggested_lines": suggest_lines or [], "review": m["review"], "model": res.get("model")}


def pending_reads(con, cfg, limit=50):
    return [pid for (pid,) in con.execute("SELECT id FROM gate_app_photos WHERE role='slip' AND read_status='waiting' "
                                          "ORDER BY id LIMIT ?", (limit,))]


def read_queue(con, cfg, limit=20, drive=None):
    """Process waiting slip photos (FIFO). Shares one Drive wrapper. Stops early if Drive/auth is unavailable.
    Returns {read, failed, left}."""
    if not enabled(cfg):
        return {"read": 0, "failed": 0, "left": 0}
    ids = pending_reads(con, cfg, limit)
    if ids and drive is None and any(con.execute("SELECT drive_id FROM gate_app_photos WHERE id=?", (i,)).fetchone()[0] for i in ids):
        drive, reason = _drive(cfg)
        if reason:
            return {"read": 0, "failed": 0, "left": len(ids), "error": reason}
    read = failed = 0
    for pid in ids:
        r = read_photo(con, cfg, pid, drive=drive)
        if r.get("ok"):
            read += 1
        else:
            failed += 1
    return {"read": read, "failed": failed, "left": len(pending_reads(con, cfg, limit))}


# ---- Drive upload (owner OAuth) - gate photos are PRIVATE, never shared ---------------------------

def _dmy_folder(iso):
    try:
        y, m, dd = str(iso)[:10].split("-")
        return f"{dd}-{m}-{y}"
    except Exception:
        return str(iso or "")[:10]


def _entry_folder_name(entry):
    """The Drive subfolder for one entry: 'IN-<reg> · GP<gp>' / 'OUT-…' / 'STORE-<slip>' (the app's own convention)."""
    k = entry.get("kind")
    if k == "store":
        return "STORE-" + str(entry.get("slip_no") or entry.get("register_no") or entry.get("id") or "")
    d = {"inward": "IN", "outward": "OUT"}.get(k, "")
    reg = str(entry.get("register_no") or "").strip()
    gp = str(entry.get("gp_no") or "").strip()
    return f"{d}-{reg}" + (f" · GP{gp}" if gp else "")


def _photo_filename(existing, role_name, ext):
    """Name a photo by its role + the next index for that role, e.g. slip-1.jpg, vehicle-2.mp4."""
    n = sum(1 for p in existing if p.get("role") == role_name) + 1
    return f"{role_name}-{n}.{(ext or 'jpg').lstrip('.')}"


def _drive(cfg):
    """An owner-OAuth Drive wrapper that NEVER shares what it creates (gate photos hold driver IDs), or (None, reason)."""
    a = cfg["approvals"] if "approvals" in getattr(cfg, "data", {}) else (cfg.get("approvals") or {})
    cs, tok = a.get("owner_client_secrets"), a.get("owner_token_file")
    if not cs or not tok:
        return None, "owner Drive OAuth is not configured (approvals.owner_client_secrets / owner_token_file)"
    try:
        from googleapiclient.discovery import build
        from .approvals import drive as drivemod
        creds = drivemod._credentials(cfg.path(cs) if hasattr(cfg, "path") else cs,
                                      cfg.path(tok) if hasattr(cfg, "path") else tok)
        svc = build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=True)
        return drivemod.Drive(svc, share_viewers=None), None     # share_viewers=None -> private
    except Exception as e:
        return None, f"Drive auth failed: {str(e)[:150]}"


def _resolve_photos_root(drive, cfg):
    """The id of the EXISTING 'Gate Pass Photos' folder in the owner's My Drive (the old app's folder), so old and new
    photos stay together. If several folders share the name, pick the one with the most date subfolders; only create
    one when none exists. A configured photos_root_id wins outright."""
    rid = str(cfg["gate_app"].get("photos_root_id") or "").strip()
    if rid:
        return rid
    name = cfg["gate_app"].get("photos_root", "Gate Pass Photos")
    from .approvals.drive import _norm
    cands = [f for f in drive.children("root", folders_only=True) if _norm(f.get("name")) == _norm(name)]
    if not cands:
        return drive.create_folder("root", name)
    if len(cands) == 1:
        return cands[0]["id"]
    best = None                                              # several: the real one has the most date subfolders
    for f in cands:
        try:
            n = len(drive.children(f["id"], folders_only=True))
        except Exception:
            n = 0
        if best is None or n > best[0]:
            best = (n, f["id"])
    return best[1]


def upload_photo(con, cfg, entry_kind, eid, role_name, data, mime="image/jpeg", ext="jpg", caption="", drive=None):
    """Upload one photo/video for an entry into the owner's Drive (private) and record it. The folder is
    'Gate Pass Photos/<dd-mm-yyyy>/<entry folder>'; the file is named by role + index. `drive` may be injected for a
    test. Read-only on the ERP."""
    if not enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    entry = get_entry(con, cfg, eid)
    if not entry:
        return {"ok": False, "error": "entry not found"}
    if drive is None:
        drive, reason = _drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    try:
        from .approvals.drive import ensure_child_folder
        root_id = _resolve_photos_root(drive, cfg)           # the EXISTING "Gate Pass Photos" folder, not a new one
        folder = ensure_child_folder(drive, ensure_child_folder(drive, root_id, _dmy_folder(entry["e_date"])),
                                     _entry_folder_name(entry))
        name = _photo_filename(entry["photos"], role_name, ext)
        fid = drive.upload(folder, name, data, mime=mime)
    except Exception as e:
        return {"ok": False, "error": f"Drive upload failed: {str(e)[:150]}"}
    link = f"https://drive.google.com/file/d/{fid}/view"
    with con:
        con.execute("UPDATE gate_entries SET drive_folder=?, updated_at=? WHERE id=?", (folder, _now(), eid))
    res = add_photo(con, cfg, entry_kind, eid, role_name, drive_id=fid, drive_link=link, filename=name, caption=caption)
    return {**res, "drive_link": link, "filename": name}


def get_entry(con, cfg, eid):
    row = con.execute(f"SELECT {','.join(ENTRY_COLS)} FROM gate_entries WHERE id=?", (eid,)).fetchone()
    if not row:
        return None
    d = dict(zip(ENTRY_COLS, row))
    d["lines"] = _lines_of(con, eid)
    d["photos"] = photos_of(con, d["kind"], eid)
    d["history"] = [{"at": at, "who": w, "role": r, "field": f, "old": o, "new": n, "action": a} for at, w, r, f, o, n, a in
                    con.execute("SELECT at, who, role, field, old_value, new_value, action FROM gate_entry_history "
                                "WHERE entry_kind=? AND entry_id=? ORDER BY id", (d["kind"], eid))]
    d["photo_counts"] = _photo_counts(d["photos"])
    d["needs_review"] = [{**r, "photo_id": p["id"]} for p in d["photos"]
                         for r in ((p.get("read") or {}).get("review") or [])]
    d["slip_read"] = _slip_read_state(d["photos"])
    return d


def _slip_read_state(photos):
    """A one-word slip-read state for the UI: read / waiting / failed / none (over all slip photos)."""
    states = [p.get("read_status") for p in photos if p.get("role") == "slip"]
    for s in ("waiting", "failed", "read"):
        if s in states:
            return s
    return "none"


def _photo_counts(photos):
    out = {}
    for p in photos:
        out[p["role"]] = out.get(p["role"], 0) + 1
    return out


def list_entries(con, cfg, who="", role="full", kind=None, direction=None, day=None, limit=300):
    where, args = ["1=1"], []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if direction:
        where.append("direction=?")
        args.append(direction)
    if day:
        where.append("e_date=?")
        args.append(str(day)[:10])
    if role not in ("full",):                                # a gate login sees its own + today's entries
        where.append("(made_by=? OR e_date=?)")
        args += [str(who or ""), date.today().isoformat()]
    rows = con.execute(f"SELECT {','.join(ENTRY_COLS)} FROM gate_entries WHERE {' AND '.join(where)} "
                       f"ORDER BY e_date DESC, id DESC LIMIT ?", (*args, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(zip(ENTRY_COLS, r))
        d["lines"] = _lines_of(con, d["id"])
        ph = photos_of(con, d["kind"], d["id"])
        d["photo_counts"] = _photo_counts(ph)
        d["slip_read"] = _slip_read_state(ph)
        d["review_count"] = sum(len((p.get("read") or {}).get("review") or []) for p in ph)
        out.append(d)
    return out
