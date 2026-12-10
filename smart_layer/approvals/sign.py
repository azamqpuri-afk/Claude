"""Sign an ERP gate-pass / document PDF on approval: stamp the owner's signature and a QR code at a fixed per-type
position, then return the signed bytes. Generic - everything mill/ERP-specific (which report, the stamp box, the
signature file) comes from config + the mapping registry; this module only composes.

The source PDF is the EXACT ERP print fetched READ-ONLY via reports.py (rwservlet). Nothing here ever writes to the
ERP. The signed PDF is what later goes to the owner's Drive (upload is a separate module).

Placement: start at the type's configured stamp box (PDF points, origin bottom-left). If that box already has text
on it, fall back to just ABOVE the type's label (e.g. "Approved By", located by its text position); failing that,
nudge up by the box height. These Oracle Reports prints have fixed layouts with a blank signature footer, so a
text-overlap check is enough - we never need to rasterise the page (no native pdfium dependency). The peer verifies
the landing spot on the live PDFs and tunes x/y in the mapping.

Heavy libraries (pypdf, reportlab, qrcode, Pillow) are imported lazily inside the functions, exactly like reports.py,
so importing this module never requires them and the test suite can drive the pure logic directly."""

import io
import json
from datetime import datetime


class SignError(Exception):
    pass


# ---- QR payload ------------------------------------------------------------------------------

def build_qr_payload(doc_type, erp_no, erp_date, version, snapshot_hash, approved_at=None):
    """The QR content stamped on an approved doc: enough to tie the paper back to the exact signed version and its
    ERP snapshot (so a later edit is provable). Keys are fixed and sorted for a stable, verifiable string."""
    return {"doc_type": str(doc_type), "erp_no": str(erp_no), "date": str(erp_date or "")[:10],
            "version": int(version or 1), "approved_at": approved_at or datetime.now().isoformat(timespec="seconds"),
            "snapshot_hash": str(snapshot_hash or "")}


def qr_text(payload):
    """A compact, stable JSON string for the QR (keys sorted, no spaces)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


# ---- placement logic (pure; unit-tested without the heavy libs) ------------------------------

def box_clear(positions, box, pad=2.0):
    """True when no text glyph falls inside the stamp box. `positions` is a list of (text, x, y) in page points
    (origin bottom-left); `box` is (x, y, w, h). A small pad guards against text whose baseline sits just outside."""
    x, y, w, h = box
    x0, y0, x1, y1 = x - pad, y - pad, x + w + pad, y + h + pad
    for t, px, py in positions:
        if t and t.strip() and x0 <= px <= x1 and y0 <= py <= y1:
            return False
    return True


def find_label(positions, label):
    """The (x, y) of a label's text on the page (case-insensitive, trimmed, startswith), or None. Used to anchor the
    stamp just above the type's 'Approved By' line when the configured box is not clear."""
    if not label:
        return None
    want = str(label).strip().lower()
    for t, px, py in positions:
        s = str(t or "").strip().lower()
        if s and (s.startswith(want) or want.startswith(s)) and len(s) >= 3:
            return (px, py)
    return None


def choose_placement(stamp, positions, page_w, page_h):
    """Decide where the stamp goes. Returns (box, how): box = (x, y, w, h) in page points, how = 'configured' |
    'above_label' | 'nudged'. Tries the configured box; if text sits on it, moves just above the label; else nudges
    up by the box height. Always kept inside the page."""
    x = float(stamp.get("x", 0)); y = float(stamp.get("y", 0))
    w = float(stamp.get("box_w", 120)); h = float(stamp.get("box_h", 40))
    label = stamp.get("label")
    gap = 4.0

    def clamp(bx, by):
        bx = max(0.0, min(bx, page_w - w))
        by = max(0.0, min(by, page_h - h))
        return (bx, by, w, h)

    box = clamp(x, y)
    if positions is None or box_clear(positions, box):
        return box, "configured"
    lab = find_label(positions, label)
    if lab:
        cand = clamp(lab[0], lab[1] + gap)                 # stamp sits ABOVE the label line
        if box_clear(positions, cand):
            return cand, "above_label"
    cand = clamp(x, y + h + gap)                            # last resort: nudge up one box height
    return cand, "nudged"


# ---- signature image prep (Pillow) -----------------------------------------------------------

def prepare_signature(png_bytes, near_white=245):
    """Load the owner's signature PNG as RGBA and make a (near-)white background transparent, so a plain scan stamps
    as cleanly as a cut-out with real alpha. Pixels at or above `near_white` on all of R/G/B become fully
    transparent; everything else keeps its own alpha. Returns a PIL RGBA image."""
    from PIL import Image, ImageChops
    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    nw = int(near_white)
    r, g, b, a = im.split()
    mn = ImageChops.darker(ImageChops.darker(r, g), b)         # per-pixel min(R,G,B)
    keep = mn.point(lambda v: 0 if v >= nw else 255)           # 0 where near-white (drop), 255 elsewhere (keep)
    im.putalpha(ImageChops.multiply(a, keep))                  # near-white -> alpha 0, others keep their own alpha
    return im


def _qr_image(text):
    import qrcode
    q = qrcode.QRCode(border=1, box_size=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(text)
    q.make(fit=True)
    return q.make_image(fill_color="black", back_color="white").convert("RGBA")


# ---- page text positions (pypdf) -------------------------------------------------------------

def page_text_positions(pdf_bytes, page_index=0):
    """Every text glyph's (text, x, y) on a page, in PDF points (origin bottom-left), via pypdf's text visitor.
    Used for the blank-box check and to locate the label. Best-effort: returns [] if extraction fails."""
    try:
        from pypdf import PdfReader
        page = PdfReader(io.BytesIO(pdf_bytes)).pages[page_index]
        pos = []

        def visit(text, cm, tm, font_dict, font_size):
            if text and text.strip():
                pos.append((text, float(tm[4]), float(tm[5])))

        page.extract_text(visitor_text=visit)
        return pos
    except Exception:
        return []


def _page_size(pdf_bytes, page_index, fallback_w, fallback_h):
    try:
        from pypdf import PdfReader
        mb = PdfReader(io.BytesIO(pdf_bytes)).pages[page_index].mediabox
        return float(mb.width), float(mb.height)
    except Exception:
        return float(fallback_w), float(fallback_h)


# ---- compose ---------------------------------------------------------------------------------

def stamp_pdf(pdf_bytes, signature_png, payload, stamp, *, positions=None, near_white=245):
    """Stamp the signature + a QR of `payload` onto the ERP PDF at the type's box (or a clear fallback). Returns
    (signed_bytes, placement) where placement = {how, page, x, y, w, h, qr_text}. The source page count is preserved
    and no ERP data is altered - this only overlays on top. `positions` may be injected (tests); otherwise they are
    read from the real page. Raises SignError on a bad signature or a compose failure."""
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader

    page_index = int(stamp.get("page", 0))
    pw, ph = _page_size(pdf_bytes, page_index, stamp.get("page_w", 612), stamp.get("page_h", 792))
    if positions is None:
        positions = page_text_positions(pdf_bytes, page_index)

    (bx, by, bw, bh), how = choose_placement(stamp, positions, pw, ph)

    try:
        sig = prepare_signature(signature_png, near_white=near_white)
    except Exception as exc:
        raise SignError(f"could not read the signature image: {str(exc)[:80]}")

    text = qr_text(payload)
    qr = _qr_image(text)

    # QR is a square anchored to the box's right edge; the signature fills the width to its left, both inset a little.
    inset = 2.0
    qs = max(14.0, min(bh - 2 * inset, bw * 0.42))
    qx = bx + bw - qs - inset
    qy = by + (bh - qs) / 2.0
    sw_avail = max(10.0, (qx - inset) - (bx + inset))
    sh_avail = max(8.0, bh - 2 * inset)
    # scale the signature into its area, preserving aspect
    iw, ih = sig.size
    scale = min(sw_avail / iw, sh_avail / ih) if iw and ih else 1.0
    sw, sh = iw * scale, ih * scale
    sx = bx + inset
    sy = by + (bh - sh) / 2.0

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw, ph))
    try:
        c.drawImage(ImageReader(sig), sx, sy, width=sw, height=sh, mask="auto", preserveAspectRatio=True)
        c.drawImage(ImageReader(qr), qx, qy, width=qs, height=qs, mask="auto")
    except Exception as exc:
        raise SignError(f"could not compose the stamp: {str(exc)[:80]}")
    c.save()

    try:
        overlay = PdfReader(BytesIO(buf.getvalue())).pages[0]
        writer = PdfWriter(clone_from=PdfReader(BytesIO(pdf_bytes)))   # pypdf 7 only merges onto a writer-attached page
        writer.pages[page_index].merge_page(overlay)
        out = BytesIO()
        writer.write(out)
    except Exception as exc:
        raise SignError(f"could not write the signed PDF: {str(exc)[:80]}")

    placement = {"how": how, "page": page_index, "x": round(bx, 1), "y": round(by, 1),
                 "w": round(bw, 1), "h": round(bh, 1), "qr_text": text}
    return out.getvalue(), placement


def stamp_withdrawn(pdf_bytes, text):
    """Overlay a visible 'WITHDRAWN ...' mark on every page of an already-signed PDF: a red banner across the top plus
    a faint diagonal WITHDRAWN watermark, so a PRINTED archived copy shows it too, not only the file name. Returns the
    new bytes (page count and the original content preserved - the mark sits on top)."""
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import red
    writer = PdfWriter(clone_from=PdfReader(BytesIO(pdf_bytes)))
    for page in writer.pages:
        mb = page.mediabox
        pw, ph = float(mb.width), float(mb.height)
        buf = BytesIO()
        c = canvas.Canvas(buf, pagesize=(pw, ph))
        c.setFillColor(red)
        c.setFont("Helvetica-Bold", 12)
        c.drawCentredString(pw / 2.0, ph - 16, str(text)[:140])
        c.saveState()
        try:
            c.setFillAlpha(0.16)
        except Exception:
            pass
        c.translate(pw / 2.0, ph / 2.0)
        c.rotate(35)
        c.setFont("Helvetica-Bold", min(70, pw / 5.0))
        c.drawCentredString(0, 0, "WITHDRAWN")
        c.restoreState()
        c.save()
        page.merge_page(PdfReader(BytesIO(buf.getvalue())).pages[0])
    out = BytesIO()
    writer.write(out)
    return out.getvalue()
