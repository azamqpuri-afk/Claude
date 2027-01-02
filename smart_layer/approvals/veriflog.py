"""Public verification log (0.25.6).

On approval, Smart Layer appends a row to a private Google Sheet in the OWNER's Drive ("Verification Log"). A QR on
the signed paper points at a tiny PUBLIC Apps Script web app (shipped under integrations/verify-web-app/, deployed by
the owner), which reads that sheet by the random code and shows only "Document Verified" + minimal identity. Nothing
public ever touches the mill PC or Smart Layer's own server.

This module is the Smart Layer side: build the row, append it, and update its status on withdraw/change. Everything is
injectable (the sheet client is passed in) so it is fully unit-tested offline, and every call is best-effort - a sheet
failure is caught by the caller and never blocks the approve (the row is re-tried on the next sync via sync_pending).

The owner's existing full `drive` OAuth scope is ALSO accepted by the Sheets API, so no new scope / re-consent is
needed - the same owner credentials build a Sheets service.
"""

import re

HEADER = ["code", "type", "printed_no", "date", "approved_by", "approved_at", "status"]


class VerifLogError(Exception):
    pass


def _friendly(err):
    """A clear, actionable message when the Google Sheets API is DISABLED on the owner's project (a 403
    SERVICE_DISABLED / accessNotConfigured), including the enable link Google puts in the error. Returns None
    for any other error, so the caller keeps the raw text."""
    m = str(err)
    if any(k in m for k in ("SERVICE_DISABLED", "accessNotConfigured", "has not been used in project", "it is disabled")):
        u = re.search(r"https://console\.(?:developers|cloud)\.google\.com/\S+", m)
        where = f" at {u.group(0).rstrip('.').rstrip(')')}" if u else \
                " in the Google Cloud console (APIs & Services → Library → enable 'Google Sheets API')"
        return ("the Google Sheets API is DISABLED in your Google project — enable it" + where +
                ", then approvals will log automatically on the next sync (no re-approval needed)")
    return None


def _fail(prefix, err):
    return VerifLogError(_friendly(err) or f"{prefix}: {str(err)[:150]}")


def service(cfg):
    """A Sheets v4 service on the owner's account, or (None, reason). Reuses the Drive OAuth credentials (the `drive`
    scope is accepted by the Sheets API), so no extra consent is required."""
    a = cfg["approvals"]
    cs = a.get("owner_client_secrets") or ""
    tok = a.get("owner_token_file") or ""
    if not cs or not tok:
        return None, "owner OAuth is not configured (owner_client_secrets / owner_token_file)"
    try:
        from googleapiclient.discovery import build
    except Exception:
        return None, "google-api-python-client is not installed"
    try:
        from . import drive as drivemod
        creds = drivemod._credentials(cfg.path(cs) if hasattr(cfg, "path") else cs,
                                      cfg.path(tok) if hasattr(cfg, "path") else tok)
        svc = build("sheets", "v4", credentials=creds, cache_discovery=False, static_discovery=True)
        return svc, None
    except Exception as e:
        return None, (_friendly(e) or f"owner Sheets auth failed: {str(e)[:150]}")


def _dmy(iso):
    import re
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(iso or ""))
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else str(iso or "")


def row_values(code, type_name, printed_no, doc_date, approved_by, approved_at, status="APPROVED"):
    """One verification-log row, matching HEADER. Dates dd/mm/yyyy; approved_at is passed through already formatted."""
    return [str(code or ""), str(type_name or ""), str(printed_no or ""), _dmy(doc_date),
            str(approved_by or ""), str(approved_at or ""), str(status or "APPROVED")]


# ---- sheet primitives (operate on an injected Sheets service; a fake stands in for tests) --------------------

def _values(svc):
    return svc.spreadsheets().values()


def ensure_header(svc, sheet_id):
    """Make sure row 1 is the header (write it once on an empty sheet). Best-effort; raises VerifLogError on API error."""
    try:
        got = _values(svc).get(spreadsheetId=sheet_id, range="A1:G1").execute()
        if not (got or {}).get("values"):
            _values(svc).update(spreadsheetId=sheet_id, range="A1:G1", valueInputOption="RAW",
                                 body={"values": [HEADER]}).execute()
    except Exception as e:
        raise _fail("verification sheet header failed", e)


def append(svc, sheet_id, values):
    """Append one row to the log. Raises VerifLogError on API error (the caller catches and re-tries later)."""
    try:
        _values(svc).append(spreadsheetId=sheet_id, range="A:G", valueInputOption="RAW",
                             insertDataOption="INSERT_ROWS", body={"values": [values]}).execute()
    except Exception as e:
        raise _fail("verification sheet append failed", e)


def set_status(svc, sheet_id, code, status):
    """Update the status (column G) of the row whose code (column A) matches. No-op if the code is not found. Raises
    VerifLogError on API error."""
    try:
        got = _values(svc).get(spreadsheetId=sheet_id, range="A:A").execute()
        col = (got or {}).get("values") or []
        for i, cell in enumerate(col):                     # i is 0-based; sheet rows are 1-based
            if cell and str(cell[0]) == str(code):
                _values(svc).update(spreadsheetId=sheet_id, range=f"G{i + 1}", valueInputOption="RAW",
                                    body={"values": [[str(status)]]}).execute()
                return True
        return False
    except VerifLogError:
        raise
    except Exception as e:
        raise _fail("verification sheet status update failed", e)


# ---- high level: enabled?, build a service, record an approval, reconcile a status ---------------------------

def enabled(cfg):
    """The feature is on only when both the public QR base and the log sheet id are configured."""
    a = cfg["approvals"]
    return bool(str(a.get("verify_base_url") or "").strip() and str(a.get("verification_sheet_id") or "").strip())


def verify_url(cfg, code):
    """The QR target for a signed doc: '<verify_base_url>?v=<code>' when configured, else '' (keep the JSON QR).
    The param MUST be 'v': Google Apps Script web apps reserve 'c' (and 'sid') — an /exec URL carrying ?c=... returns
    Google's own HTTP 400 'Page not found' before doGet runs, so the verify page is never reached. The Apps Script side
    routes params.v -> serveSmartLayerVerify_."""
    base = str(cfg["approvals"].get("verify_base_url") or "").strip()
    return (base + ("&" if "?" in base else "?") + "v=" + str(code)) if (base and code) else ""
