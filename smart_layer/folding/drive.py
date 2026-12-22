"""
Pulling folding-form photos from the Google Drive folder the owner's WhatsApp webhook writes them to.

The service-account credentials (Viewer) and the folder id come from [folding] config; a SHA-256 hash of the bytes
blocks the same photo being read twice. The Google client libraries are imported lazily, so the app runs without
them; when they are missing or unconfigured, poll() returns a clear reason and no photos.
"""

import hashlib
import re
from datetime import datetime

MIME_OK = ("image/jpeg", "image/png", "image/webp", "image/heic", "image/heif")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")      # a date-named subfolder, e.g. "2026-12-09" (optionally with a suffix)


def _list_all(svc, q, order="modifiedTime"):
    """Every file matching q (paginated), with id/name/mimeType/modifiedTime/createdTime."""
    out, page = [], None
    while True:
        resp = svc.files().list(q=q, orderBy=order, pageSize=200, pageToken=page,
                                fields="nextPageToken, files(id, name, mimeType, modifiedTime, createdTime)").execute()
        out.extend(resp.get("files", []))
        page = resp.get("nextPageToken")
        if not page:
            return out


def _service(cfg):
    g = cfg["folding"]
    cred = g.get("credentials_file")
    if not cred:
        return None, "no Drive credentials_file configured"
    if not g.get("drive_folder"):
        return None, "no Drive drive_folder configured"
    try:
        from google.oauth2 import service_account  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
    except Exception:
        return None, "google-api-python-client is not installed"
    try:
        creds = service_account.Credentials.from_service_account_file(
            cred, scopes=["https://www.googleapis.com/auth/drive.readonly"])
        return build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=True), None
    except Exception as e:
        return None, f"Drive auth failed: {str(e)[:150]}"


def _cursor(con):
    row = con.execute("SELECT value FROM state WHERE key = 'folding.drive_cursor'").fetchone()
    return row[0] if row and row[0] else None


def _set_cursor(con, value):
    with con:
        con.execute("INSERT INTO state (key, value) VALUES ('folding.drive_cursor', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))


def poll(con, cfg, download=True):
    """Return the NEW form photos in the Drive folder since the last poll: a list of dicts with hash, drive_id,
    filename, captured_at, mime and (when download) bytes. Records each in folding_photos so it is read once.

    The owner's webhook saves photos in DATE SUBFOLDERS (drive_folder/YYYY-MM-DD/...), so this scans the drive_folder
    itself AND its subfolders - but only subfolders on/after the floor (the cursor, else [folding].start_date), so the
    first run does NOT walk all history. daily_read_limit caps the batch. Hash de-dup blocks a re-read."""
    svc, err = _service(cfg)
    if svc is None:
        return {"ok": False, "error": err, "new": []}
    g = cfg["folding"]
    folder = g["drive_folder"]
    since = _cursor(con)
    floor = since or (str(g.get("start_date") or "")[:10] or None)   # first run starts at start_date, not all history
    floor10 = str(floor)[:10] if floor else None
    try:
        cap = int(g.get("daily_read_limit", 0) or 0)                 # 0 = no cap; else read at most this many per poll
    except (TypeError, ValueError):
        cap = 0
    new, newest = [], since
    try:
        # the folders to scan: the drive_folder, plus its date subfolders on/after the floor (photos live in subfolders)
        folders = [folder]
        for sf in _list_all(svc, f"'{folder}' in parents and trashed = false "
                                 "and mimeType = 'application/vnd.google-apps.folder'", order="name"):
            name10 = str(sf.get("name") or "")[:10]
            if floor:
                if _DATE_RE.match(name10):
                    if name10 < floor10:                             # a dated subfolder before the floor date: skip
                        continue
                elif (sf.get("modifiedTime") or "") < floor:         # an un-dated subfolder untouched since the floor
                    continue
            folders.append(sf["id"])

        done = False
        for fid in folders:
            if done:
                break
            q = f"'{fid}' in parents and trashed = false and mimeType contains 'image/'"
            if since:
                q += f" and modifiedTime > '{since}'"
            page = None
            while not done:
                resp = svc.files().list(q=q, orderBy="modifiedTime", pageSize=100, pageToken=page,
                                        fields="nextPageToken, files(id, name, mimeType, modifiedTime, createdTime)").execute()
                for f in resp.get("files", []):
                    if cap and len(new) >= cap:
                        done = True
                        break
                    newest = max(newest or "", f["modifiedTime"])
                    data = _download(svc, f["id"]) if download else b""
                    h = hashlib.sha256(data).hexdigest() if data else f["id"]
                    if con.execute("SELECT 1 FROM folding_photos WHERE hash = ?", (h,)).fetchone():
                        continue
                    with con:
                        con.execute("INSERT OR IGNORE INTO folding_photos (hash, drive_id, filename, captured_at, "
                                    "fetched_at, status) VALUES (?,?,?,?,?, 'new')",
                                    (h, f["id"], f.get("name"), f.get("createdTime"),
                                     datetime.now().isoformat(sep=" ", timespec="seconds")))
                    new.append({"hash": h, "drive_id": f["id"], "filename": f.get("name"),
                                "captured_at": f.get("createdTime"), "mime": f.get("mimeType", "image/jpeg"), "bytes": data})
                page = resp.get("nextPageToken")
                if not page:
                    break
        if newest:
            _set_cursor(con, newest)
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "new": new}
    return {"ok": True, "new": new}


def _download(svc, file_id):
    try:
        return svc.files().get_media(fileId=file_id).execute()
    except Exception:
        return b""


def rename_file(cfg, drive_id, new_name):
    """Rename a folding photo IN PLACE (its arrival-date folder is left as it is) to `new_name`. The folding service
    account is read-only, so this uses the OWNER's OAuth (full `drive` scope, from [approvals]); the photos live in the
    owner's Drive. Best-effort - returns (True, None) or (False, reason). Never raises."""
    try:
        a = cfg["approvals"]
        cs, tok = a.get("owner_client_secrets") or "", a.get("owner_token_file") or ""
        if not cs or not tok:
            return False, "owner OAuth not configured ([approvals] owner_client_secrets / owner_token_file)"
        from ..approvals import drive as _approv
        from googleapiclient.discovery import build
        creds = _approv._credentials(cfg.path(cs) if hasattr(cfg, "path") else cs,
                                     cfg.path(tok) if hasattr(cfg, "path") else tok)
        svc = build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=True)
        svc.files().update(fileId=drive_id, body={"name": new_name}, supportsAllDrives=True).execute()
        return True, None
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
