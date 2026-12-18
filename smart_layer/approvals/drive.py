"""File a signed approval PDF into the OWNER's Google Drive, under his existing "Approved" tree.

Generic: the per-type subfolder NAME and file CODE come from the mapping list SQL (drive_folder / drive_code); the
"Approved" root id, the signed-name prefix and the archive folder name come from [approvals] config. This module only
does the Drive mechanics - resolve the subfolder by name, upload the signed PDF with the agreed name, and on a re-sign
move the previous signed copy to "Archive/<same subfolder>".

Auth is the owner's own OAuth (full `drive` scope): a one-time loopback consent on his PC (owner_consent_flow) yields
a refresh token that is sealed with DPAPI (secret.seal_secret) and stored locally - never logged, never in the repo.

The Google client libraries are imported lazily (exactly like folding/drive.py and reports.py), so importing this
module never needs them. All Drive calls go through the tiny `Drive` wrapper, so the filing logic is unit-tested with
an in-memory fake and no network."""

import io
import re

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"


class DriveError(Exception):
    pass


# ---- pure naming (fully unit-tested) ---------------------------------------------------------

def _ymd(doc_date):
    """'2026-11-30' / '2026-11-30 10:00' -> '20261130'. Best-effort: digits of the first 10 chars."""
    return re.sub(r"\D", "", str(doc_date or "")[:10])


def _dmy(doc_date):
    """'2026-11-30' -> '30-11-2026' (the owner's file-name date format); '' if it can't be read."""
    d = _ymd(doc_date)
    return f"{d[6:8]}-{d[4:6]}-{d[:4]}" if len(d) == 8 else ""


def _sanitize(s):
    """Make a string safe inside a Drive file name: drop path separators and control chars, collapse spaces."""
    s = re.sub(r"[\\/\r\n\t]+", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:120]


def _doc_base(display, printed_no, doc_date):
    """The human stem of a signed file: '<display name> - <printed no> - dd-mm-yyyy' (missing parts dropped)."""
    parts = [p for p in (_sanitize(display), _sanitize(printed_no), _dmy(doc_date)) if p]
    return " - ".join(parts) or "document"


def signed_name(display, printed_no, doc_date, drive_code, version=1):
    """The signed file name (human-readable) and its stable identity tail. 0.25.4: the NAME is
    '<display> - <printed no> - dd-mm-yyyy[ (vN)].pdf' (vN for a re-approval, N>=2); the TAIL '<drive_code>-<yyyymmdd>'
    is the stable identity kept in the Drive file DESCRIPTION (not the name), so verify/lookup and re-sign matching do
    not depend on the display name."""
    base = _doc_base(display, printed_no, doc_date)
    ver = f" (v{int(version)})" if int(version or 1) > 1 else ""
    tail = f"{drive_code}-{_ymd(doc_date)}"
    return f"{base}{ver}.pdf", tail


def withdrawn_name(display, printed_no, doc_date):
    """A signed copy's name once withdrawn: '<display> - <printed no> - dd-mm-yyyy - WITHDRAWN.pdf'."""
    return f"{_doc_base(display, printed_no, doc_date)} - WITHDRAWN.pdf"


def replaced_name(display, printed_no, doc_date, prior_version):
    """A superseded prior version's name when archived on re-sign: '... (v<prior> - replaced).pdf'."""
    return f"{_doc_base(display, printed_no, doc_date)} (v{int(prior_version or 1)} - replaced).pdf"


def unique_name(existing, name):
    """`name`, or with '-2'/'-3'... inserted before '.pdf' until it does not collide with `existing` (a set/dict of
    names). Used for a first sign; a re-sign archives the old copy instead (so the clean name is free)."""
    if name not in existing:
        return name
    stem, ext = (name[:-4], name[-4:]) if name.lower().endswith(".pdf") else (name, "")
    i = 2
    while f"{stem}-{i}{ext}" in existing:
        i += 1
    return f"{stem}-{i}{ext}"


def _is_prior_version(f, tail):
    """True when a Drive child `f` is a signed copy of the same document (identity `tail`). 0.25.4: the tail lives in
    the file DESCRIPTION; for files written by the old scheme it is still in the name (' - SIGNED - <tail>'), so both
    are matched. Accepts a dict (preferred) or, for the old callers/tests, a bare name string."""
    if isinstance(f, dict):
        if str(f.get("description") or "").strip() == tail:
            return True
        name = str(f.get("name") or "")
    else:
        name = str(f)
    m = f" - SIGNED - {tail}"
    return (m + ".pdf") in name or re.search(re.escape(m) + r"-\d+\.pdf$", name) is not None


# ---- Drive wrapper (thin; the only Google-touching surface) ----------------------------------

class Drive:
    """A minimal wrapper over the Drive v3 service: just the four operations the filing needs. Swapped for an
    in-memory fake in tests, so file_signed_pdf() is exercised without any network."""

    def __init__(self, svc, share_viewers=None):
        self.svc = svc
        # 0.25.4: emails (from [approvals].share_viewers, config only) to add as Viewer on folders WE create - the port
        # of the old Apps Script shareWithAccountant_. Files inherit the folder, so only folders are shared.
        self.share_viewers = [str(e) for e in (share_viewers or []) if str(e).strip()]

    @staticmethod
    def _q_escape(s):
        return str(s).replace("\\", "\\\\").replace("'", "\\'")

    def children(self, parent_id, name=None, folders_only=False):
        """List non-trashed children of a folder. Returns [{id, name, mimeType, description}]; description carries a
        signed file's stable identity tail (0.25.4), kept out of the human file name."""
        q = f"'{self._q_escape(parent_id)}' in parents and trashed=false"
        if name is not None:
            q += f" and name='{self._q_escape(name)}'"
        if folders_only:
            q += f" and mimeType='{FOLDER_MIME}'"
        out, page = [], None
        while True:
            resp = self.svc.files().list(q=q, pageSize=200, pageToken=page,
                                         fields="nextPageToken, files(id, name, mimeType, description)",
                                         supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
            out.extend(resp.get("files", []))
            page = resp.get("nextPageToken")
            if not page:
                return out

    def create_folder(self, parent_id, name):
        meta = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}
        f = self.svc.files().create(body=meta, fields="id", supportsAllDrives=True).execute()
        self._share_folder(f["id"])
        return f["id"]

    def _share_folder(self, folder_id):
        """Add each configured email as a Viewer on a folder WE just created (non-fatal; the email is never logged)."""
        for email in self.share_viewers:
            try:
                self.svc.permissions().create(
                    fileId=folder_id, sendNotificationEmail=False, supportsAllDrives=True,
                    body={"type": "user", "role": "reader", "emailAddress": email}).execute()
            except Exception as e:
                print(f"[approvals] folder share (Viewer) failed: {type(e).__name__}"[:120], flush=True)

    def upload(self, parent_id, name, data, mime="application/pdf", description=None):
        from googleapiclient.http import MediaIoBaseUpload
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
        meta = {"name": name, "parents": [parent_id]}
        if description:
            meta["description"] = description               # the stable identity tail, kept out of the file name
        f = self.svc.files().create(body=meta, media_body=media, fields="id", supportsAllDrives=True).execute()
        return f["id"]

    def move(self, file_id, add_parent, remove_parent):
        self.svc.files().update(fileId=file_id, addParents=add_parent, removeParents=remove_parent,
                                fields="id", supportsAllDrives=True).execute()

    def rename(self, file_id, new_name):
        self.svc.files().update(fileId=file_id, body={"name": new_name}, fields="id", supportsAllDrives=True).execute()

    def download(self, file_id):
        from googleapiclient.http import MediaIoBaseDownload
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, self.svc.files().get_media(fileId=file_id, supportsAllDrives=True))
        done = False
        while not done:
            _status, done = dl.next_chunk()
        return buf.getvalue()

    def update_media(self, file_id, data, mime="application/pdf"):
        from googleapiclient.http import MediaIoBaseUpload
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
        self.svc.files().update(fileId=file_id, media_body=media, fields="id", supportsAllDrives=True).execute()


# ---- filing orchestration (unit-tested with a fake Drive) ------------------------------------

def _norm(s):
    return re.sub(r"\s+", " ", str(s or "").strip()).lower()


def find_child_folder(drive, parent_id, name):
    """Resolve a subfolder by name, case- and whitespace-insensitively (Drive's own name='' query is exact, so we
    list the folders and match normalised). Returns the id or None - the caller decides whether a miss is an error."""
    want = _norm(name)
    for f in drive.children(parent_id, folders_only=True):
        if _norm(f.get("name")) == want:
            return f["id"]
    return None


def ensure_child_folder(drive, parent_id, name):
    return find_child_folder(drive, parent_id, name) or drive.create_folder(parent_id, name)


def file_signed_pdf(drive, root_id, drive_folder, data, name, tail, *, archive_folder="Archive", replace=False,
                    replaced_as=None):
    """File the signed PDF into Approved/<drive_folder>, with the identity `tail` stored in the file's description. On a
    re-sign (replace=True) the prior signed copies of the same document (matched by `tail`, in the description or the
    old name scheme) are moved to Approved/<archive_folder>/<drive_folder> and, when `replaced_as` is given, renamed to
    it ('... (vN - replaced).pdf'); the new file then takes the clean name. On a first sign a name collision gets a
    '-2'/'-3' suffix. Returns {file_id, name, folder_id, archived:[...]}. Raises DriveError if the type's Approved
    subfolder does not exist (it must be created by the owner, who files into the EXISTING tree)."""
    folder_id = find_child_folder(drive, root_id, drive_folder)
    if not folder_id:
        raise DriveError(f"Approved subfolder not found: {drive_folder!r} (it must exist under the Approved root)")
    existing = drive.children(folder_id)
    names = {f["name"] for f in existing}
    archived = []
    if replace:
        priors = [f for f in existing if _is_prior_version(f, tail)]
        if priors:
            arch_root = ensure_child_folder(drive, root_id, archive_folder)
            arch_dir = ensure_child_folder(drive, arch_root, drive_folder)
            arch_existing = {f["name"] for f in drive.children(arch_dir)}
            for i, f in enumerate(priors):
                drive.move(f["id"], arch_dir, folder_id)
                if replaced_as:
                    rn = unique_name(arch_existing, replaced_as if i == 0 else unique_name({replaced_as}, replaced_as))
                    drive.rename(f["id"], rn)
                    arch_existing.add(rn)
                    archived.append(rn)
                else:
                    archived.append(f["name"])
                names.discard(f["name"])
        final = name
    else:
        final = unique_name(names, name)
    file_id = drive.upload(folder_id, final, data, description=tail)
    return {"file_id": file_id, "name": final, "folder_id": folder_id, "archived": archived}


def withdraw_file(drive, root_id, drive_folder, archive_folder, current_name, new_name, new_bytes=None):
    """Move a signed PDF out of Approved/<drive_folder> into Approved/<archive_folder>/<drive_folder> and rename it to
    the WITHDRAWN name. When new_bytes is given (the copy restamped with a visible WITHDRAWN mark), the file's content
    is replaced first, keeping the same file id. Returns {file_id, name, archive_dir}. Raises if the subfolder or the
    signed file is gone."""
    folder_id = find_child_folder(drive, root_id, drive_folder)
    if not folder_id:
        raise DriveError(f"Approved subfolder not found: {drive_folder!r}")
    match = next((f for f in drive.children(folder_id) if f["name"] == current_name), None)
    if not match:
        raise DriveError(f"signed file not found to withdraw: {current_name!r}")
    if new_bytes is not None:
        drive.update_media(match["id"], new_bytes)
    arch_dir = ensure_child_folder(drive, ensure_child_folder(drive, root_id, archive_folder), drive_folder)
    drive.move(match["id"], arch_dir, folder_id)
    drive.rename(match["id"], new_name)
    return {"file_id": match["id"], "name": new_name, "archive_dir": arch_dir}


# ---- owner OAuth (lazy google imports; not unit-tested - needs a browser) ---------------------

def owner_consent_flow(client_secrets_file, token_out, open_browser=False):
    """One-time, run on the owner's PC at install: loopback OAuth consent for full `drive` scope on the OWNER's
    Google account. Seals the resulting refresh token with DPAPI (machine+account bound) and writes it to token_out.
    Returns the sealed token string. Never logs the token."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    from .. import secret
    flow = InstalledAppFlow.from_client_secrets_file(client_secrets_file, SCOPES)
    # access_type=offline + prompt=consent force Google to return a refresh token every time (even on a re-consent),
    # so the sealed token can be used headless afterwards.
    creds = flow.run_local_server(port=0, open_browser=open_browser, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        raise DriveError("no refresh token returned - revoke the app's access at myaccount.google.com and re-run consent")
    sealed = secret.seal_secret(creds.refresh_token)
    from pathlib import Path
    Path(token_out).parent.mkdir(parents=True, exist_ok=True)
    Path(token_out).write_text(sealed, encoding="utf-8")
    return sealed


def _credentials(client_secrets_file, token_file):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    import json
    from pathlib import Path
    from .. import secret
    sealed = Path(token_file).read_text(encoding="utf-8").strip()
    refresh_token = secret.open_secret(sealed)
    data = json.loads(Path(client_secrets_file).read_text(encoding="utf-8"))
    conf = data.get("installed") or data.get("web") or {}
    creds = Credentials(None, refresh_token=refresh_token, token_uri=conf.get("token_uri", "https://oauth2.googleapis.com/token"),
                        client_id=conf.get("client_id"), client_secret=conf.get("client_secret"), scopes=SCOPES)
    creds.refresh(Request())
    return creds


def service(cfg):
    """A Drive wrapper on the owner's account, or (None, reason). Reads [approvals] client secrets + sealed token."""
    a = cfg["approvals"]
    cs = a.get("owner_client_secrets") or ""
    tok = a.get("owner_token_file") or ""
    if not cs or not tok:
        return None, "owner Drive OAuth is not configured (owner_client_secrets / owner_token_file)"
    try:
        from googleapiclient.discovery import build
    except Exception:
        return None, "google-api-python-client is not installed"
    try:
        creds = _credentials(cfg.path(cs) if hasattr(cfg, "path") else cs, cfg.path(tok) if hasattr(cfg, "path") else tok)
        svc = build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=True)
        return Drive(svc, share_viewers=a.get("share_viewers")), None
    except Exception as e:
        return None, f"owner Drive auth failed: {str(e)[:150]}"
