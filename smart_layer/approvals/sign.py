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
import threading
from datetime import datetime


class SignError(Exception):
    pass


# PDFium (pypdfium2) is NOT thread-safe: concurrent use from the dashboard's ThreadingHTTPServer threads caused
# native access violations that killed the whole serve process (0.25.6, 25-Dec). This ONE process-wide lock
# serializes every native pdfium call — here (page_text_positions) and in the server's thumbnail renderer — so all
# rasterising/text extraction runs one at a time. Keep every pdfium use inside `with sign.pdfium_lock:`.
pdfium_lock = threading.Lock()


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

def box_clear(positions, box, pad=1.0):
    """True when no glyph rectangle overlaps the stamp box. `positions` is a list of (text, l, b, r, t) glyph boxes in
    page points (origin bottom-left); `box` is (x, y, w, h). Rectangle intersection, so a wide footer line only blocks
    the box if it actually overlaps it (not merely because the line's origin is far to the left)."""
    x, y, w, h = box
    x0, y0, x1, y1 = x - pad, y - pad, x + w + pad, y + h + pad
    for item in positions:
        if not str(item[0]).strip():                       # a space glyph is blank area, not ink - ignore it
            continue
        l, b, r, t = float(item[1]), float(item[2]), float(item[3]), float(item[4])
        if l < x1 and r > x0 and b < y1 and t > y0:
            return False
    return True


def find_label(positions, label):
    """The (x, top) of a label's text on the page - its left edge and the TOP of its glyphs - matched on the
    concatenated glyphs (case-insensitive), or None. choose_placement puts the stamp box just ABOVE this top, so the
    stamp never lands on the label itself."""
    want = str(label or "").strip()
    if not want:
        return None
    raw = "".join(str(p[0]) for p in positions)
    idx = raw.lower().find(want.lower())
    if idx < 0:
        return None
    chars = positions[idx:idx + len(want)]
    if not chars:
        return None
    return (min(float(c[1]) for c in chars), max(float(c[4]) for c in chars))


def _frange(lo, hi, step):
    """Grid coordinates from lo to hi (inclusive of hi) at `step` points. Always yields at least lo."""
    out, v = [], float(lo)
    if hi < lo:
        return [float(lo)]
    while v < hi:
        out.append(v)
        v += step
    out.append(float(hi))
    return out


def search_clear(positions, anchors, w, h, page_w, page_h, step=6.0, margin=12.0):
    """Find the nearest CLEAR box of size (w, h) anywhere on the page, kept `margin` pt inside the edges. Scans a grid
    at `step` pt and scores each clear cell by its distance to the preferred `anchors` (a list of (x, y) origins, best
    first): the same column is cheap (horizontal drift costs double), a spot BELOW an anchor is preferred over one
    above it, and ties break toward the first anchors. Returns (box, True) for the best clear spot, or (None, False)
    when the whole page is covered. Pure logic — no PDF libraries, so it is unit-tested directly."""
    if not anchors:
        anchors = [(margin, margin)]
    x_hi = max(margin, page_w - w - margin)
    y_hi = max(margin, page_h - h - margin)
    xs, ys = _frange(margin, x_hi, step), _frange(margin, y_hi, step)

    def cost(gx, gy):
        best = None
        for ai, (ax, ay) in enumerate(anchors):
            dx, dy = abs(gx - ax), abs(gy - ay)
            above = max(0.0, gy - ay)                      # sitting ABOVE the anchor is less preferred than below
            c = 2.0 * dx + dy + 3.0 * above + 0.5 * ai     # prefer same column, below, and the earlier anchors
            if best is None or c < best:
                best = c
        return best

    best = None
    for gx in xs:
        for gy in ys:
            if not box_clear(positions, (gx, gy, w, h)):
                continue
            c = cost(gx, gy)
            if best is None or c < best[0]:
                best = (c, gx, gy)
    if best is None:
        return None, False
    return (best[1], best[2], w, h), True


def choose_placement(stamp, positions, page_w, page_h):
    """Decide where the stamp goes. Returns (box, how): box = (x, y, w, h) in page points, how = 'configured' |
    'above_label' | 'alt' | 'searched' | 'shrunk' | 'overlap'. Tries the configured box; if text sits on it, moves
    just above the type's label (when it has one), then an explicit `alt` box from the registry. If all three are
    covered, SEARCHES for the nearest clear box of the same size, then shrinks the box to 70% and searches again, so a
    tight/crowded page still gets a clean signature. Only when the whole page is covered does it fall back to the old
    blind nudge, recorded as 'overlap' so the owner/UI can flag "signature may overlap text — check". Always kept
    inside the page."""
    x = float(stamp.get("x", 0)); y = float(stamp.get("y", 0))
    w = float(stamp.get("box_w", 120)); h = float(stamp.get("box_h", 40))
    label = stamp.get("label")
    gap = 4.0

    def clamp(bx, by, bw=w, bh=h):
        return (max(0.0, min(bx, page_w - bw)), max(0.0, min(by, page_h - bh)), bw, bh)

    box = clamp(x, y)
    if positions is None or box_clear(positions, box):
        return box, "configured"
    anchors = [(x, y)]
    lab = find_label(positions, label)
    if lab:
        cand = clamp(lab[0], lab[1] + gap)                 # stamp sits ABOVE the label line
        if box_clear(positions, cand):
            return cand, "above_label"
        anchors.append((lab[0], lab[1] + gap))
    alt = stamp.get("alt")
    if isinstance(alt, dict):                              # an explicit alternate spot (e.g. a page with no label)
        ax, ay = float(alt.get("x", x)), float(alt.get("y", y))
        cand = clamp(ax, ay, float(alt.get("box_w", w)), float(alt.get("box_h", h)))
        if box_clear(positions, cand):
            return cand, "alt"
        anchors.append((ax, ay))

    # All known spots are covered — search for the nearest clear box, at full size, then shrinking toward 70%, so a
    # crowded page still gets a clean (if smaller) signature before we ever risk overlapping printed figures.
    search_anchors = anchors + [(page_w - w - 12.0, 12.0), (12.0, 12.0)]   # ... then the blank bottom-right / -left
    found, ok = search_clear(positions, search_anchors, w, h, page_w, page_h)
    if ok:
        return found, "searched"
    for shrink in (0.85, 0.7):
        sw, sh = w * shrink, h * shrink
        sa = anchors + [(page_w - sw - 12.0, 12.0), (12.0, 12.0)]
        found, ok = search_clear(positions, sa, sw, sh, page_w, page_h)
        if ok:
            return found, "shrunk"
    return clamp(x, y + h + gap), "overlap"                # whole page covered: blind nudge, flagged for a human check


def keep_pages(pdf_bytes, pages):
    """Return a PDF with only the given 1-based pages, in order (empty / None = unchanged). Used when the owner signs
    only the first page(s) of a long ERP report (e.g. a 22-page yarn-issue print whose empty-beam list runs on). If no
    listed page exists, the original is returned rather than an empty PDF."""
    if not pages:
        return pdf_bytes
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(BytesIO(pdf_bytes))
    writer = PdfWriter()
    n = len(reader.pages)
    for p in pages:
        i = int(p) - 1
        if 0 <= i < n:
            writer.add_page(reader.pages[i])
    if not len(writer.pages):
        return pdf_bytes
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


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


def _qr_image(text, ecc=None):
    import qrcode
    level = ecc if ecc is not None else qrcode.constants.ERROR_CORRECT_M
    q = qrcode.QRCode(border=1, box_size=4, error_correction=level)
    q.add_data(text)
    q.make(fit=True)
    return q.make_image(fill_color="black", back_color="white").convert("RGBA")


# ---- page text positions (pypdf) -------------------------------------------------------------

def page_text_positions(pdf_bytes, page_index=0):
    """Every character's (text, l, b, r, t) glyph box on a page, in PDF points (origin bottom-left), via pypdfium2 -
    self-contained per-glyph boxes, so the blank-box check and label lookup are accurate (pypdf's text visitor returns
    a whole footer line as one item at its left origin, which mis-placed the stamp). Best-effort: returns [] when
    pypdfium2 is not present, in which case choose_placement trusts the configured (measured) box."""
    try:
        import pypdfium2 as pdfium
    except Exception:
        return []
    pdf = page = tp = None
    with pdfium_lock:                                      # PDFium is not thread-safe — serialize every native call
        try:
            pdf = pdfium.PdfDocument(pdf_bytes)
            page = pdf[page_index]
            tp = page.get_textpage()
            out = []
            for i in range(tp.count_chars()):
                ch = tp.get_text_range(i, 1)
                if not ch or ch in ("\r", "\n"):
                    continue                               # keep spaces (the label text needs them); drop line breaks
                l, b, r, t = tp.get_charbox(i)
                out.append((ch, float(l), float(b), float(r), float(t)))
            return out
        except Exception:
            return []
        finally:
            # close children BEFORE the document (a page/textpage outliving a closed doc double-frees on finalize)
            for obj in (tp, page, pdf):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:
                    pass


def _page_count(pdf_bytes):
    """Number of pages in a PDF (0 if it can't be read). Used to resolve a negative stamp page to a real index."""
    try:
        from pypdf import PdfReader
        return len(PdfReader(io.BytesIO(pdf_bytes)).pages)
    except Exception:
        return 0


def resolve_page(stamp, pdf_bytes):
    """Turn the configured stamp page into a real 0-based index for THIS PDF, once. A negative page counts from the
    end (page = -1 -> the last page), so a document whose page count varies (e.g. a salary sheet) can always be signed
    on its last page over 'Approved By'. An out-of-range index falls back to the last page. Every pdfium/pypf access
    (positions, _page_size, the merge, and the stored placement) must use THIS index - pdfium's pdf[-1] raises, which
    silently emptied the glyph positions and skipped box_clear/above_label."""
    raw = int(stamp.get("page", 0))
    n = _page_count(pdf_bytes)
    idx = raw + n if raw < 0 else raw                      # -1 -> last page
    if n:
        if idx < 0 or idx >= n:
            idx = n - 1                                    # out of range -> last page (safe default)
    elif idx < 0:
        idx = 0                                            # page count unknown: never hand a negative index onward
    return idx


def _page_size(pdf_bytes, page_index, fallback_w, fallback_h):
    try:
        from pypdf import PdfReader
        mb = PdfReader(io.BytesIO(pdf_bytes)).pages[page_index].mediabox
        return float(mb.width), float(mb.height)
    except Exception:
        return float(fallback_w), float(fallback_h)


# ---- compose ---------------------------------------------------------------------------------

def _stamp_text_lines(signer, approved_at, ref, one_line):
    """The caption under the signature: normally two lines — '<signer>  |  <approved_at>' and 'Ref: <ref>' — or a
    single compact line in a short box. Missing parts are dropped. Returns a list of 0, 1 or 2 strings."""
    signer = str(signer or "").strip()
    approved_at = str(approved_at or "").strip()
    ref = str(ref or "").strip()
    if not (signer or approved_at or ref):
        return []
    if one_line:
        head = "  ".join(p for p in (signer, approved_at) if p)
        return ["  ·  ".join(p for p in (head, (f"Ref: {ref}" if ref else "")) if p)]
    line1 = "  |  ".join(p for p in (signer, approved_at) if p)
    lines = []
    if line1:
        lines.append(line1)
    if ref:
        lines.append(f"Ref: {ref}")
    return lines


def stamp_pdf(pdf_bytes, signature_png, payload, stamp, *, positions=None, near_white=245,
              signer=None, approved_at=None, ref=None, qr_content=None):
    """Stamp the signature + a QR of `payload` onto the ERP PDF at the type's box (or a clear fallback). Returns
    (signed_bytes, placement) where placement = {how, page, x, y, w, h, qr_text}. The source page count is preserved
    and no ERP data is altered - this only overlays on top. `positions` may be injected (tests); otherwise they are
    read from the real page.

    signer / approved_at / ref: when given, draw a caption inside the box under the signature + QR (restores the old
    Apps Script stamp text): line 1 '<signer>  |  <approved_at>', line 2 'Ref: <ref>'. The signature and QR shrink
    upward to make room (the box size never changes). The font auto-shrinks to fit the box width, floor 5.5pt; a short
    box (< ~40pt high) collapses to a single line. Raises SignError on a bad signature or a compose failure."""
    from io import BytesIO
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase.pdfmetrics import stringWidth

    page_index = resolve_page(stamp, pdf_bytes)            # normalise a negative page (e.g. -1 = last) ONCE, up front
    pw, ph = _page_size(pdf_bytes, page_index, stamp.get("page_w", 612), stamp.get("page_h", 792))
    if positions is None:
        positions = page_text_positions(pdf_bytes, page_index)

    (bx, by, bw, bh), how = choose_placement(stamp, positions, pw, ph)

    try:
        sig = prepare_signature(signature_png, near_white=near_white)
    except Exception as exc:
        raise SignError(f"could not read the signature image: {str(exc)[:80]}")

    # the QR encodes the public verify URL when one is given (short, easy to scan), else the stable JSON payload. The
    # DB keeps the JSON (qr_payload) regardless; placement.qr_text reflects what the QR actually encodes. A URL uses
    # ECC level L (fewer modules -> larger module size on paper, so a phone scans it reliably).
    is_url = bool(qr_content)
    text = str(qr_content) if qr_content else qr_text(payload)
    try:
        import qrcode
        qr = _qr_image(text, ecc=(qrcode.constants.ERROR_CORRECT_L if is_url else None))
    except Exception:
        qr = _qr_image(text)

    inset = 2.0

    # The QR is a square at the box's RIGHT edge and keeps the FULL box height (so it prints large enough to scan from
    # paper); capped ~42pt. The caption band sits only under the SIGNATURE column (left of the QR), never under the QR.
    qs = max(12.0, min(bh - 2 * inset, 42.0))
    qx = bx + bw - qs - inset
    qy = by + (bh - qs) / 2.0
    sig_col_l = bx + inset
    sig_col_r = qx - inset
    sig_col_w = max(10.0, sig_col_r - sig_col_l)

    # caption (signer | time, Ref). A short box collapses to one line. The font auto-shrinks to fit the SIGNATURE
    # column width (not the whole box, since the QR owns the right), floor 5.5pt.
    lines = _stamp_text_lines(signer, approved_at, ref, one_line=(bh < 40.0))
    font, text_h, fs = "Helvetica", 0.0, 0.0
    if lines:
        fs = 7.0
        while fs > 5.5 and max(stringWidth(ln, font, fs) for ln in lines) > sig_col_w:
            fs -= 0.25
        lead = fs + 1.5
        text_h = min(len(lines) * lead + 1.0, bh * 0.6)    # caption band height, within the signature column

    # the signature fills the signature column ABOVE the caption band
    sig_top_h = max(8.0, bh - text_h)
    sh_avail = max(8.0, sig_top_h - 2 * inset)
    iw, ih = sig.size
    scale = min(sig_col_w / iw, sh_avail / ih) if iw and ih else 1.0
    sw, sh = iw * scale, ih * scale
    sx = sig_col_l
    sy = by + text_h + (sig_top_h - sh) / 2.0

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw, ph))
    try:
        c.drawImage(ImageReader(sig), sx, sy, width=sw, height=sh, mask="auto", preserveAspectRatio=True)
        c.drawImage(ImageReader(qr), qx, qy, width=qs, height=qs, mask="auto")
        if lines:
            c.setFont(font, fs)
            c.setFillGray(0.0)
            lead = fs + 1.5
            for i, ln in enumerate(lines):                 # stack top-to-bottom inside the caption band
                baseline = by + text_h - (i + 1) * lead + 1.5
                c.drawString(sig_col_l, baseline, ln)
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
                 "w": round(bw, 1), "h": round(bh, 1), "qr": round(qs, 1), "qr_text": text}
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
