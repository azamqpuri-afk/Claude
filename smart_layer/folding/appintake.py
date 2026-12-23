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
from datetime import date, datetime


def _today():
    return date.today()


def _dmy(iso):
    try:
        y, m, d = str(iso)[:10].split("-")
        return f"{d}-{m}-{y}"
    except Exception:
        return str(iso or "")[:10]


def _loom(v):
    import re
    ds = re.findall(r"\d+", str(v or ""))
    return int(ds[-1]) if ds else None


def app_upload(con, cfg, data, loom, mime="image/jpeg", ext="jpg", drive=None):
    """Upload one folding-form photo from the app. The uploader TYPES the loom number; Gemini reads everything else
    (date with the item-9 rule, side, pieces) exactly as for a WhatsApp photo. The typed loom is stored as metadata
    (app_loom, via='app') and overrides ONLY the OCR loom. Saved privately to the same 'Folding Forms' Drive folder,
    today's arrival-date subfolder, deduped by byte hash. Returns {ok, hash, filename, drive_link, deduped} or error."""
    from . import engine
    if not engine.enabled(cfg):
        return {"ok": False, "error": "folding is off"}
    lm = _loom(loom)
    if not lm:
        return {"ok": False, "error": "type the loom number"}
    if not data:
        return {"ok": False, "error": "empty photo"}
    h = hashlib.sha256(data).hexdigest()
    if con.execute("SELECT 1 FROM folding_photos WHERE hash = ?", (h,)).fetchone():
        return {"ok": True, "deduped": True, "hash": h}      # already arrived (WhatsApp or a re-tap)
    folder_id = str(cfg["folding"].get("drive_folder") or "").strip()
    if not folder_id:
        return {"ok": False, "error": "[folding].drive_folder is not set"}
    if drive is None:
        from .. import gate_app
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    # a tidy name with the typed loom; the item-9 reader renames it to 'L05 - date - time.jpg' once Gemini reads the date.
    name = ("L%02d - " % lm) + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + h[:6] + "." + (ext or "jpg").lstrip(".")
    try:
        from ..approvals.drive import ensure_child_folder
        sub = ensure_child_folder(drive, folder_id, _dmy(_today().isoformat()))   # arrival-date subfolder (today)
        fid = drive.upload(sub, name, data, mime=mime)
    except Exception as e:
        return {"ok": False, "error": f"Drive upload failed: {str(e)[:150]}"}
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with con:
        con.execute("INSERT OR IGNORE INTO folding_photos (hash, drive_id, filename, captured_at, fetched_at, status, "
                    "via, app_loom) VALUES (?,?,?,?,?,?,?,?)", (h, fid, name, now, now, "new", "app", lm))
    return {"ok": True, "hash": h, "filename": name, "loom": lm, "drive_link": f"https://drive.google.com/file/d/{fid}/view"}


def app_loom(con, photo_hash):
    """The typed loom for an app photo (overrides only the OCR loom), or None when not an app upload / no loom."""
    row = con.execute("SELECT via, app_loom FROM folding_photos WHERE hash = ?", (photo_hash,)).fetchone()
    return row[1] if (row and row[0] == "app" and row[1]) else None


def uploaded_today(con):
    """How many app photos were uploaded today (for the 'N uploaded today' line)."""
    like = datetime.utcnow().strftime("%Y-%m-%d") + "%"
    row = con.execute("SELECT COUNT(*) FROM folding_photos WHERE via = 'app' AND captured_at LIKE ?", (like,)).fetchone()
    return row[0] if row else 0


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
