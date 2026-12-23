"""
Stage B2 of item 20: the HALF-MONTH ATTENDANCE PACK.

On the 1st and the 16th, Smart Layer builds ONE private PDF of every attendance register-page photo for the period
that just ended (16th-end of the previous month, or 1st-15th of the current one), in date order, each image on its own
page headed dd/mm/yyyy + the page name (General / Day / Night). A completeness list at the front names any date/page
with no photo. The PDF is saved to the owner's Drive under "Attendance Registers/<yyyy-mm> <1-15|16-end>.pdf" so the
accountant keys the half-monthly payroll from one file. A manual build is available for any period.

Read-only on the ERP; the only writes are the PDF to Drive and a small state marker so the scheduled build runs once.
"""

import calendar
from datetime import date, datetime, timedelta

from . import gate_app, gate_records, store
from .dates import dmy


def pack_period(as_of):
    """The half-month that just ended as of `as_of` (meant to run on the 1st or the 16th). Returns (start, end, label)
    with label '1-15' or '16-end'. On the 1st -> the 16th..end of the previous month; otherwise -> the 1st..15th of
    as_of's month (so running on the 16th packs the first half)."""
    as_of = as_of if isinstance(as_of, date) else date.fromisoformat(str(as_of)[:10])
    if as_of.day == 1:
        prev_end = as_of - timedelta(days=1)                 # last day of the previous month
        return date(prev_end.year, prev_end.month, 16), prev_end, "16-end"
    return date(as_of.year, as_of.month, 1), date(as_of.year, as_of.month, 15), "1-15"


def _pack_name(start, label):
    return f"{start.year:04d}-{start.month:02d} {label}.pdf"


def _records_in(con, cfg, start, end):
    """Attendance records in [start, end], oldest first, page in the configured order, each with its photos."""
    order = {p: i for i, p in enumerate(gate_records.pages(cfg))}
    recs = gate_records.list_attendance(con, cfg, start=start.isoformat(), end=end.isoformat())
    return sorted(recs, key=lambda r: (r["date"], order.get(r["page"], 99)))


def build_pack(con, cfg, start, end, label=None, drive=None, save=True):
    """Build the half-month pack PDF (bytes) for [start, end] and, when save, upload it privately to Drive. Returns
    {ok, name, missing, pages, drive_link?}. `drive` may be injected for a test; save=False skips Drive (bytes only)."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    label = label or pack_period(end + timedelta(days=1))[2]
    recs = _records_in(con, cfg, start, end)
    missing = gate_records.missing_attendance(con, cfg, as_of=end, start=start.isoformat(), end=end.isoformat())
    if drive is None and save:
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    pdf = _render(cfg, start, end, label, recs, missing, drive)
    name = _pack_name(start, label)
    out = {"ok": True, "name": name, "missing": missing, "pages": sum(len(r["photos"]) for r in recs)}
    if save:
        try:
            from .approvals.drive import _norm
            root_name = cfg["gate_app"].get("attendance_pack_root", "Attendance Registers")
            cands = [f for f in drive.children("root", folders_only=True) if _norm(f.get("name")) == _norm(root_name)]
            root = cands[0]["id"] if cands else drive.create_folder("root", root_name)
            existing = next((f for f in drive.children(root) if _norm(f.get("name")) == _norm(name)), None)
            if existing:
                drive.update_media(existing["id"], pdf, mime="application/pdf")
                fid = existing["id"]
            else:
                fid = drive.upload(root, name, pdf, mime="application/pdf")
            out["drive_link"] = f"https://drive.google.com/file/d/{fid}/view"
        except Exception as e:
            return {"ok": False, "error": f"Drive save failed: {str(e)[:150]}", "missing": missing}
    return out


def _render(cfg, start, end, label, recs, missing, drive):
    """The PDF bytes: a cover page with the completeness list, then one register photo per page with a dd/mm/yyyy +
    page header. A photo that cannot be fetched is noted on its page rather than dropped."""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    # cover
    c.setFont("Helvetica-Bold", 18)
    c.drawString(20 * mm, H - 28 * mm, "Attendance register")
    c.setFont("Helvetica", 12)
    c.drawString(20 * mm, H - 36 * mm, f"{dmy(start)} - {dmy(end)}  ({label})")
    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, H - 46 * mm, f"{sum(len(r['photos']) for r in recs)} register photo(s) in this pack.")
    y = H - 58 * mm
    c.setFont("Helvetica-Bold", 11)
    if missing:
        c.drawString(20 * mm, y, f"Missing — no photo for {len(missing)} date/page(s):")
        y -= 7 * mm
        c.setFont("Helvetica", 10)
        for m in missing[:40]:
            c.drawString(24 * mm, y, f"• {dmy(m['date'])}  {m['page']}")
            y -= 5.5 * mm
            if y < 20 * mm:
                break
        if len(missing) > 40:
            c.drawString(24 * mm, y, f"… and {len(missing) - 40} more")
    else:
        c.drawString(20 * mm, y, "Complete — every date/page has a photo.")
    c.showPage()
    # one photo per page
    for r in recs:
        for p in r["photos"]:
            c.setFont("Helvetica-Bold", 13)
            c.drawString(20 * mm, H - 20 * mm, f"{dmy(r['date'])}  —  {r['page']}")
            img = None
            if drive and p.get("drive_id"):
                try:
                    img = ImageReader(BytesIO(drive.download(p["drive_id"])))
                except Exception:
                    img = None
            if img is not None:
                try:
                    iw, ih = img.getSize()
                    aw, ah = W - 40 * mm, H - 40 * mm
                    scale = min(aw / iw, ah / ih)
                    dw, dh = iw * scale, ih * scale
                    c.drawImage(img, (W - dw) / 2, (H - 28 * mm) - dh, dw, dh, preserveAspectRatio=True, mask="auto")
                except Exception:
                    c.setFont("Helvetica", 10)
                    c.drawString(20 * mm, H - 30 * mm, "(photo could not be rendered)")
            else:
                c.setFont("Helvetica", 10)
                c.drawString(20 * mm, H - 30 * mm, f"(photo on Drive: {p.get('filename') or p.get('drive_link') or '?'})")
            c.showPage()
    c.save()
    return buf.getvalue()


def build_due(con, cfg, as_of=None):
    """Called each sync: on the 1st/16th, build the just-ended half-month pack ONCE (guarded by a state marker).
    Returns the build result, or None when nothing is due. Never raises into the sync."""
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    if as_of.day not in (1, 16):
        return None
    start, end, label = pack_period(as_of)
    marker = _pack_name(start, label)
    if store.get_state(con, "attendance_pack_built", "") == marker:
        return None
    res = build_pack(con, cfg, start, end, label)
    if res.get("ok"):
        store.set_state(con, "attendance_pack_built", marker)
    return res


def pack_due_line(con, cfg, as_of=None):
    """A morning line on the 1st/16th: the pack is ready, with its completeness count."""
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    if as_of.day not in (1, 16):
        return ""
    start, end, label = pack_period(as_of)
    miss = gate_records.missing_attendance(con, cfg, as_of=end, start=start.isoformat(), end=end.isoformat())
    tail = f" — ⚠ {len(miss)} date/page(s) have no photo" if miss else " — complete"
    return f"📄 Attendance pack {dmy(start)}–{dmy(end)} ready{tail}"
