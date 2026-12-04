"""
The Gate pipeline one tick: pull new gate-slip photos from the Drive folder (with their WhatsApp caption), read each
with Gemini, store the reads, and rebuild the checks. Guarded end to end: with the module off, or Drive / Gemini
unconfigured, it returns a reason and does nothing. Nothing is written to the ERP.
"""

import hashlib
import json
import re
from datetime import date, datetime

from . import engine, ocr


def _service(cfg):
    g = cfg["gate"]
    cred = g.get("credentials_file") or cfg["folding"].get("credentials_file")   # may share folding's service account
    folder = g.get("drive_folder")
    if not cred:
        return None, "no Drive credentials_file configured", None
    if not folder:
        return None, "no Drive drive_folder configured", None
    try:
        from google.oauth2 import service_account  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
    except Exception:
        return None, "google-api-python-client is not installed", None
    try:
        creds = service_account.Credentials.from_service_account_file(
            cred, scopes=["https://www.googleapis.com/auth/drive.readonly"])
        return build("drive", "v3", credentials=creds, cache_discovery=False), None, folder
    except Exception as e:
        return None, f"Drive auth failed: {str(e)[:150]}", None


def parse_caption(text):
    """Pull (direction, ge_no) out of a gate photo's WhatsApp caption, e.g. 'IN 640', 'OUT GE-668', 'O 668'."""
    t = str(text or "").upper()
    direction = ""
    if re.search(r"\bIN\b|INWARD|\bI\b|IGP", t):
        direction = "in"
    elif re.search(r"\bOUT\b|OUTWARD|\bO\b|OGP", t):
        direction = "out"
    m = re.search(r"(?:GE[-\s]*|G\.?E\.?[-\s]*|#\s*)?(\d{2,7})", t)
    return direction, (m.group(1) if m else "")


def _cursor(con):
    r = con.execute("SELECT value FROM state WHERE key = 'gate.drive_cursor'").fetchone()
    return r[0] if r and r[0] else None


def poll(con, cfg, download=True):
    svc, err, folder = _service(cfg)
    if svc is None:
        return {"ok": False, "error": err, "new": []}
    since = _cursor(con)
    q = f"'{folder}' in parents and trashed = false and mimeType contains 'image/'"
    if since:
        q += f" and modifiedTime > '{since}'"
    new, newest = [], since
    try:
        page = None
        while True:
            resp = svc.files().list(q=q, orderBy="modifiedTime", pageToken=page, pageSize=100,
                                    fields="nextPageToken, files(id, name, mimeType, modifiedTime, createdTime, description)").execute()
            for f in resp.get("files", []):
                newest = max(newest or "", f["modifiedTime"])
                data = svc.files().get_media(fileId=f["id"]).execute() if download else b""
                h = hashlib.sha256(data).hexdigest() if data else f["id"]
                if con.execute("SELECT 1 FROM gate_photos WHERE hash = ?", (h,)).fetchone():
                    continue
                caption = f.get("description") or ""
                direction, ge = parse_caption(caption)
                with con:
                    con.execute("INSERT OR IGNORE INTO gate_photos (hash, drive_id, filename, captured_at, fetched_at, "
                                "caption, direction, ge_no, status) VALUES (?,?,?,?,?,?,?,?, 'new')",
                                (h, f["id"], f.get("name"), f.get("createdTime"),
                                 datetime.now().isoformat(sep=" ", timespec="seconds"), caption, direction, ge))
                new.append({"hash": h, "mime": f.get("mimeType", "image/jpeg"), "bytes": data,
                            "direction": direction, "ge_no": ge, "caption": caption})
            page = resp.get("nextPageToken")
            if not page:
                break
        if newest:
            with con:
                con.execute("INSERT INTO state (key, value) VALUES ('gate.drive_cursor', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (newest,))
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "new": new}
    return {"ok": True, "new": new}


def _store_read(con, photo_hash, res):
    with con:
        con.execute("DELETE FROM gate_reads WHERE photo_hash = ?", (photo_hash,))
        con.execute(
            "INSERT INTO gate_reads (photo_hash, model, read_at, direction, ge_no, gp_no, slip_date, party, vehicle, "
            "lines_json, raw_json, ok) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
            (photo_hash, res.get("model"), datetime.now().isoformat(sep=" ", timespec="seconds"),
             (res.get("direction") or "").strip().lower(), res.get("ge_no"), res.get("gp_no"), res.get("date"),
             res.get("party"), res.get("vehicle"), json.dumps(res.get("lines") or []), json.dumps(res)[:4000]))


def _mark(con, h, status, reason=None):
    with con:
        con.execute("UPDATE gate_photos SET status = ?, reason = ? WHERE hash = ?", (status, reason, h))


def run(con, cfg, as_of=None, max_reads=None):
    g = cfg["gate"]
    if not engine.enabled(cfg):
        return {"skipped": "gate disabled"}
    pulled = poll(con, cfg, download=True)
    ok = fail = 0
    cap = int(g.get("daily_read_limit", 0) or 0)
    for i, ph in enumerate(pulled.get("new", [])):
        if (max_reads is not None and ok + fail >= max_reads) or (cap and ok + fail >= cap):
            break
        res = ocr.read_slip(con, cfg, ph["bytes"], ph.get("mime", "image/jpeg"))
        if res.get("ok"):
            # the caption's direction/ge win when the slip didn't show them
            res.setdefault("direction", ph.get("direction"))
            if not res.get("ge_no"):
                res["ge_no"] = ph.get("ge_no")
            _store_read(con, ph["hash"], res)
            _mark(con, ph["hash"], "read")
            ok += 1
        else:
            _mark(con, ph["hash"], "failed", res.get("error"))
            fail += 1
    summary = engine.refresh(con, cfg, as_of)
    return {"ok": pulled.get("ok", True), "poll_error": pulled.get("error"), "read": ok, "failed": fail, **summary}
