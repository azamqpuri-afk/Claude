"""
Item 22: upload a folding form from inside Smart Layer (the production kiosk), instead of only via WhatsApp.

The folding person picks the loom, the cut date (today / yesterday / 2 days ago / a picker, up to the item-9 window
back; a future date is refused, an older one goes to the date review) and optionally the cut time, then photographs
each form by SIDE. Each photo uploads immediately to the owner's Drive (private) into the same "Folding Forms" folder,
in the arrival-date subfolder, named like item 9 plus the side ("L05 - 14-12-2026 - 0915 - PS.jpg"). It is recorded in
folding_photos with via='app' and its metadata, so the reader (run._store_forms) takes loom / cut date / cut time /
side from the UPLOAD and lets Gemini read only the pieces/totals. WhatsApp keeps working unchanged; a photo that
arrives both ways is deduped by its byte hash. Read-only on the ERP.
"""

import hashlib
from datetime import date, datetime, timedelta

from .. import gate_app
from . import parse


def _today():
    return date.today()


def looms(con):
    """The loom list for the dropdown: loom_code + name, numeric order."""
    rows = con.execute("SELECT loom_code, loom_name FROM looms ORDER BY CAST(loom_code AS INTEGER), loom_code").fetchall()
    return [{"code": c, "name": n or c} for c, n in rows]


def last_cut_for(con, loom):
    """The previous cut date/time recorded for a loom (for the optional 'Last cut' pre-fill), newest first."""
    row = con.execute("SELECT cut_date, cut_time FROM folding_readings WHERE loom = ? AND cut_date IS NOT NULL "
                      "ORDER BY cut_date DESC, id DESC LIMIT 1", (parse_loom(loom),)).fetchone()
    return {"cut_date": row[0], "cut_time": row[1]} if row else {}


def parse_loom(v):
    import re
    ds = re.findall(r"\d+", str(v or ""))
    return int(ds[-1]) if ds else None


def _side_tag(side):
    return "".join(ch for ch in str(side or "").upper() if ch.isalnum()) or "NA"


def _dmy(iso):
    try:
        y, m, d = str(iso)[:10].split("-")
        return f"{d}-{m}-{y}"
    except Exception:
        return str(iso or "")[:10]


def check_date(cfg, cut_date):
    """Validate a chosen cut date against the item-9 window (arrival = today). Returns (iso, date_bad, error)."""
    g = cfg["folding"]
    before = int(g.get("date_before_days", 10) or 10)
    today = _today()
    try:
        d = date.fromisoformat(str(cut_date)[:10]) if cut_date else today
    except ValueError:
        return None, 0, "bad date"
    if d > today:
        return None, 0, "the cut date can't be in the future"
    return d.isoformat(), (1 if d < today - timedelta(days=before) else 0), None


def app_upload(con, cfg, data, meta, mime="image/jpeg", ext="jpg", drive=None):
    """Upload one folding-form photo (one side) with its metadata. `meta`: loom, cut_date, cut_time, side,
    last_cut_date, last_cut_time, confirm_old. Returns {ok, hash, filename, deduped, date_bad} or {ok: False, error}."""
    from . import engine
    if not engine.enabled(cfg):
        return {"ok": False, "error": "folding is off"}
    loom = parse_loom(meta.get("loom"))
    if not loom:
        return {"ok": False, "error": "pick a loom"}
    side = parse.norm_side(meta.get("side"))
    if not side:
        return {"ok": False, "error": "pick a side"}
    cut_iso, date_bad, err = check_date(cfg, meta.get("cut_date"))
    if err:
        return {"ok": False, "error": err}
    if date_bad and not meta.get("confirm_old"):
        return {"ok": False, "error": "that cut date is more than the review window old — confirm to upload it",
                "needs_confirm": True}
    h = hashlib.sha256(data).hexdigest()
    if con.execute("SELECT 1 FROM folding_photos WHERE hash = ?", (h,)).fetchone():
        return {"ok": True, "deduped": True, "hash": h}      # the same photo already arrived (WhatsApp or a re-tap)
    folder_id = str(cfg["folding"].get("drive_folder") or "").strip()
    if not folder_id:
        return {"ok": False, "error": "[folding].drive_folder is not set"}
    if drive is None:
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    cut_time = str(meta.get("cut_time") or "").strip()
    base = parse.photo_filename(loom, cut_iso, cut_time, ext)   # "L05 - 14-12-2026 - 0915.jpg"
    name = base.rsplit(".", 1)[0] + f" - {_side_tag(side)}." + (ext or "jpg").lstrip(".")
    try:
        from ..approvals.drive import ensure_child_folder
        sub = ensure_child_folder(drive, folder_id, _dmy(_today().isoformat()))   # arrival-date subfolder (today)
        fid = drive.upload(sub, name, data, mime=mime)
    except Exception as e:
        return {"ok": False, "error": f"Drive upload failed: {str(e)[:150]}"}
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with con:
        con.execute("INSERT OR IGNORE INTO folding_photos (hash, drive_id, filename, captured_at, fetched_at, status, "
                    "via, app_loom, cut_date, cut_time, side, last_cut_date, last_cut_time) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h, fid, name, now, now, "new", "app", loom, cut_iso, cut_time or None, side,
                     (str(meta.get("last_cut_date") or "")[:10] or None), (str(meta.get("last_cut_time") or "") or None)))
    link = f"https://drive.google.com/file/d/{fid}/view"
    return {"ok": True, "hash": h, "filename": name, "drive_link": link, "date_bad": date_bad, "side": side}


def app_meta(con, photo_hash):
    """The app metadata for a photo (for run._store_forms to override the OCR), or None when it was not an app upload."""
    row = con.execute("SELECT via, app_loom, cut_date, cut_time, side, last_cut_date FROM folding_photos WHERE hash = ?",
                      (photo_hash,)).fetchone()
    if not row or row[0] != "app":
        return None
    return {"loom": row[1], "cut_date": row[2], "cut_time": row[3], "side": row[4], "last_cut_date": row[5]}


def missing_forms(con, cfg):
    """The chase list: rolls still waiting for a form, so the folding person sees what to send. From folding_rolls —
    a roll with a missing side, or an ERP roll with no forms at all. Each item is tappable on the screen to pre-fill."""
    out = []
    try:
        rows = con.execute("SELECT loom, cut_date, COALESCE(sides_missing,''), status FROM folding_rolls "
                           "WHERE COALESCE(sides_missing,'') != '' OR status IN ('no_forms','missing_roll') "
                           "ORDER BY cut_date DESC, loom").fetchall()
    except Exception:
        return out
    allsides = list(cfg["folding"].get("sides") or ["P.S", "TK", "R.S"])
    for loom, cut_date, missing, status in rows:
        sides = [s for s in missing.split(",") if s] or (allsides if status in ("no_forms", "missing_roll") else [])
        out.append({"loom": loom, "cut_date": cut_date, "sides": sides, "status": status})
    return out


def missing_line(con, cfg):
    """A short morning/kiosk line of the forms still missing."""
    try:
        from . import engine
        if not engine.enabled(cfg):
            return ""
    except Exception:
        return ""
    miss = missing_forms(con, cfg)
    if not miss:
        return ""
    bits = ", ".join(f"loom {m['loom']} {_dmy(m['cut_date'])}" + (" " + "/".join(m["sides"]) if m["sides"] else "")
                     for m in miss[:8])
    return f"📋 Folding forms still missing: {bits}" + (" …" if len(miss) > 8 else "")
