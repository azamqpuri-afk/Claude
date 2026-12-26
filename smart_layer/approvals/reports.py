"""Fetch a document's EXACT ERP print as a PDF, from the ERP's own Oracle Reports server (rwservlet). READ-ONLY:
running a report executes its SELECT only, and we only ever call the whitelisted .rep templates named in the mill's
approvals registry - never an arbitrary report or any URL that could write.

URL shape (the owner PC's WebLogic, e.g. http://localhost:7001/reports/rwservlet):
    <base>?dt&report=<...\\X.rep>&desformat=PDF&destype=CACHE&paramform=NO&<params...>&<const params...>
'dt' is a cgicmd.dat key, so there are NO credentials in the URL. The per-type report path, the ordered param names
and the constant params (P_LOGO/P_UC/P_YC) all come from the mapping registry; the param VALUES come from the synced
doc row. Each fetched PDF is validated (PDF header, and the doc number appears in the text) before it can be signed."""

import urllib.parse
import urllib.request

_FIXED = [("desformat", "PDF"), ("destype", "CACHE"), ("paramform", "NO")]


class ReportError(Exception):
    pass


import re as _re
_RW_KEY = _re.compile(r"^[A-Za-z0-9_]+$")


def build_url(base, report, params=None, const_params=None, rw_key="dt"):
    """Assemble the rwservlet URL. Values are passed literally (they are mill-registry constants and synced doc
    numbers/dates, never free user text), matching the verified working URLs; only spaces are escaped.

    rw_key is the cgicmd.dat key (default 'dt'); a mill's payroll reports run under a different key (e.g. 'payroll').
    It is a cgicmd key, so still NO credentials in the URL. Must be [A-Za-z0-9_] only (the mapping validates it too)."""
    rw_key = str(rw_key or "dt")
    if not _RW_KEY.match(rw_key):
        raise ReportError(f"invalid rw_key {rw_key!r}: only letters, digits and underscore are allowed")
    def enc(v):
        return str(v).replace(" ", "%20")
    q = [rw_key, "report=" + enc(report)] + [f"{k}={v}" for k, v in _FIXED]
    for k, v in (params or {}).items():
        q.append(f"{enc(k)}={enc(v)}")
    for k, v in (const_params or {}).items():
        q.append(f"{enc(k)}={enc(v)}")
    return base.rstrip("?") + "?" + "&".join(q)


def _http_get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "SmartLayer-Approvals"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 - internal LAN report server only
        return r.read()


def _extract_text(pdf_bytes):
    try:
        import io
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf_bytes)).pages)
    except Exception:
        return ""


def fetch_pdf(base, report, params=None, const_params=None, expect_text=None, timeout=90,
              retries=1, retry_wait=5, _get=None, _text=None, rw_key="dt"):
    """GET the report PDF and validate it. Returns (pdf_bytes, url). Raises ReportError on a non-PDF or when
    expect_text (the doc number) is not found in the text, so a wrong/blank print never reaches the owner. The ERP
    Reports server can be briefly busy, so a GET that errors or times out is retried `retries` time(s) after
    retry_wait seconds before giving up. rw_key is the cgicmd key (default 'dt')."""
    if not base:
        raise ReportError("no rwservlet base URL configured")
    url = build_url(base, report, params, const_params, rw_key=rw_key)
    getter = _get or _http_get
    import time
    attempt = 0
    while True:
        try:
            data = getter(url, timeout)
            break
        except Exception as exc:                       # timeout / connection error: the report server was busy
            if attempt >= int(retries):
                raise ReportError(f"report fetch failed after {attempt + 1} tr{'y' if attempt == 0 else 'ies'}: "
                                  f"{type(exc).__name__}: {str(exc)[:100]}")
            attempt += 1
            if retry_wait:
                time.sleep(float(retry_wait))
    if not data or data[:5] != b"%PDF-":
        raise ReportError("the report server did not return a PDF")
    if expect_text is not None and str(expect_text).strip():
        import re
        txt = (_text or _extract_text)(data)
        norm = lambda s: re.sub(r"\s+", " ", str(s)).strip()        # whitespace-tolerant: a layout respacing can't break it
        if norm(expect_text) not in norm(txt):
            raise ReportError(f"the PDF does not contain the document number {expect_text!r}")
    return data, url


def fetch_for_doctype(doctype_cfg, base, row, timeout=90, retries=1, retry_wait=5, _get=None, _text=None):
    """Fetch the PDF for one listed doc using its type's registry: report path + ordered param names (pulled from the
    row's same-named columns) + constant params. expect_text defaults to the row's erp_no."""
    dc = doctype_cfg or {}
    report = dc.get("report")
    if not report:
        raise ReportError("doc type has no report template in the mapping")
    names = dc.get("params") or []
    params = {n: row[n] for n in names if n in row}
    missing = [n for n in names if n not in row or row.get(n) in (None, "")]
    if missing:
        raise ReportError("missing report params from the doc row: " + ", ".join(missing))
    # validate on the number the PDF actually prints ('expect' from the list SQL), which can differ from the
    # approval key erp_no (e.g. a fabric GP keyed on trans_no but printed with the same trans_no; a yarn doc keyed
    # tt-tno but printed with just the tno).
    expect = row.get("expect") if row.get("expect") not in (None, "") else row.get("erp_no")
    return fetch_pdf(base, report, params, dc.get("const_params"), expect_text=expect,
                     timeout=timeout, retries=retries, retry_wait=retry_wait, _get=_get, _text=_text,
                     rw_key=dc.get("rw_key", "dt"))
