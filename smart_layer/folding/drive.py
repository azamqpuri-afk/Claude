"""
Pulling folding-form photos from the Google Drive folder the owner's WhatsApp webhook writes them to.

The service-account credentials (Viewer) and the folder id come from [folding] config; a SHA-256 hash of the bytes
blocks the same photo being read twice. The Google client libraries are imported lazily, so the app runs without
them; when they are missing or unconfigured, poll() returns a clear reason and no photos.
"""

import hashlib
from datetime import datetime

MIME_OK = ("image/jpeg", "image/png", "image/webp", "image/heic", "image/heif")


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
        return build("drive", "v3", credentials=creds, cache_discovery=False), None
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
    filename, captured_at, mime and (when download) bytes. Records each in folding_photos so it is read once."""
    svc, err = _service(cfg)
    if svc is None:
        return {"ok": False, "error": err, "new": []}
    folder = cfg["folding"]["drive_folder"]
    since = _cursor(con)
    q = f"'{folder}' in parents and trashed = false and mimeType contains 'image/'"
    if since:
        q += f" and modifiedTime > '{since}'"
    new, newest = [], since
    try:
        page = None
        while True:
            resp = svc.files().list(q=q, orderBy="modifiedTime",
                                    fields="nextPageToken, files(id, name, mimeType, modifiedTime, createdTime)",
                                    pageSize=100, pageToken=page).execute()
            for f in resp.get("files", []):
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
