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


def choose_placement(stamp, positions, page_w, page_h, obstacles=None):
    """Decide where the stamp goes. Returns (box, how): box = (x, y, w, h) in page points, how = 'configured' |
    'above_label' | 'alt' | 'searched' | 'shrunk' | 'overlap'. Tries the configured box; if it is occupied, moves
    just above the type's label (when it has one), then an explicit `alt` box from the registry. If all three are
    covered, SEARCHES for the nearest clear box of the same size, then shrinks the box to 70% and searches again, so a
    tight/crowded page still gets a clean signature. Only when the whole page is covered does it fall back to the old
    blind nudge, recorded as 'overlap' so the owner/UI can flag "signature may overlap text — check". Always kept
    inside the page.

    `positions` is the text glyph boxes and is used to LOCATE the label. `obstacles` (when given) is what the stamp
    must stay clear of — the text boxes PLUS the drawn graphics (table lines, boxes, images) from page_graphics — so a
    blank cell inside a ruled table counts as occupied. When omitted it defaults to `positions` (text-only)."""
    x = float(stamp.get("x", 0)); y = float(stamp.get("y", 0))
    w = float(stamp.get("box_w", 120)); h = float(stamp.get("box_h", 40))
    label = stamp.get("label")
    gap = 4.0
    obst = positions if obstacles is None else obstacles

    def clamp(bx, by, bw=w, bh=h):
        return (max(0.0, min(bx, page_w - bw)), max(0.0, min(by, page_h - bh)), bw, bh)

    box = clamp(x, y)
    if obst is None or box_clear(obst, box):
        return box, "configured"
    anchors = [(x, y)]
    lab = find_label(positions, label)                    # the label is TEXT, so look for it in positions, not obst
    if lab:
        cand = clamp(lab[0], lab[1] + gap)                 # stamp sits ABOVE the label line
        if box_clear(obst, cand):
            return cand, "above_label"
        anchors.append((lab[0], lab[1] + gap))
    alt = stamp.get("alt")
    if isinstance(alt, dict):                              # an explicit alternate spot (e.g. a page with no label)
        ax, ay = float(alt.get("x", x)), float(alt.get("y", y))
        cand = clamp(ax, ay, float(alt.get("box_w", w)), float(alt.get("box_h", h)))
        if box_clear(obst, cand):
            return cand, "alt"
        anchors.append((ax, ay))

    # All known spots are covered — search for the nearest clear box, at full size, then shrinking toward 70%, so a
    # crowded page still gets a clean (if smaller) signature before we ever risk overlapping printed figures.
    search_anchors = anchors + [(page_w - w - 12.0, 12.0), (12.0, 12.0)]   # ... then the blank bottom-right / -left
    found, ok = search_clear(obst, search_anchors, w, h, page_w, page_h)
    if ok:
        return found, "searched"
    for shrink in (0.85, 0.7):
        sw, sh = w * shrink, h * shrink
        sa = anchors + [(page_w - sw - 12.0, 12.0), (12.0, 12.0)]
        found, ok = search_clear(obst, sa, sw, sh, page_w, page_h)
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


def page_graphics(pdf_bytes, page_index=0):
    """Obstacle rectangles (l, b, r, t) for the DRAWN graphics on a page — table grid lines, rule lines, boxes and
    images — in PDF points (origin bottom-left). Returned alongside the text glyph boxes so the stamp-placement search
    treats a blank TABLE CELL as occupied: box_clear only looked at text, so it would drop the signature into an empty
    Mess/Adv/Loan cell between a salary sheet's ruled rows. Best-effort: [] when pypdfium2 is absent.

    A path's STROKED segments become thin rects (so a table OUTLINE blocks only its four edges, never the clear cells
    inside it), while a FILLED path with a non-white fill blocks its whole bounding box (a shaded header band). Each
    segment point is mapped through the object's matrix into page space, exactly like the text boxes."""
    try:
        import ctypes
        import pypdfium2 as pdfium
        import pypdfium2.raw as c
    except Exception:
        return []

    def _near_white(r, g, b, a):
        return a < 24 or (r > 238 and g > 238 and b > 238)      # invisible or ~white fill isn't a real obstacle

    pdf = page = None
    out = []
    with pdfium_lock:                                          # PDFium is not thread-safe — one native call at a time
        try:
            pdf = pdfium.PdfDocument(pdf_bytes)
            page = pdf[page_index]
            for obj in page.get_objects():
                try:
                    t = c.FPDFPageObj_GetType(obj.raw)
                    if t == c.FPDF_PAGEOBJ_IMAGE:
                        l, b, r, tp = (ctypes.c_float() for _ in range(4))
                        if c.FPDFPageObj_GetBounds(obj.raw, *[ctypes.byref(v) for v in (l, b, r, tp)]):
                            out.append((float(l.value), float(b.value), float(r.value), float(tp.value)))
                        continue
                    if t != c.FPDF_PAGEOBJ_PATH:
                        continue
                    m = c.FS_MATRIX()
                    c.FPDFPageObj_GetMatrix(obj.raw, ctypes.byref(m))
                    sw = ctypes.c_float()
                    c.FPDFPageObj_GetStrokeWidth(obj.raw, ctypes.byref(sw))
                    pad = max(float(sw.value) / 2.0, 0.4)       # give a hairline real thickness so a crossing box hits it
                    fill = ctypes.c_int()                   # FPDFPath_GetDrawMode wants c_int pointers (not c_uint)
                    stroke = ctypes.c_int()
                    filled = False
                    if c.FPDFPath_GetDrawMode(obj.raw, ctypes.byref(fill), ctypes.byref(stroke)):
                        filled = fill.value != c.FPDF_FILLMODE_NONE
                    if filled:
                        fr, fg, fb, fa = (ctypes.c_uint() for _ in range(4))
                        if (c.FPDFPageObj_GetFillColor(obj.raw, *[ctypes.byref(v) for v in (fr, fg, fb, fa)])
                                and _near_white(fr.value, fg.value, fb.value, fa.value)):
                            filled = False                      # a white / transparent fill is not ink
                    n = c.FPDFPath_CountSegments(obj.raw)
                    pts = []
                    for i in range(n):
                        seg = c.FPDFPath_GetPathSegment(obj.raw, i)
                        x, y = ctypes.c_float(), ctypes.c_float()
                        c.FPDFPathSegment_GetPoint(seg, ctypes.byref(x), ctypes.byref(y))
                        st = c.FPDFPathSegment_GetType(seg)
                        px = m.a * x.value + m.c * y.value + m.e      # object space -> page space
                        py = m.b * x.value + m.d * y.value + m.f
                        pts.append((st, px, py))
                    if filled and pts:                          # a solid shape blocks its whole area
                        xs = [p[1] for p in pts]; ys = [p[2] for p in pts]
                        out.append((min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad))
                    prev = None
                    for st, px, py in pts:                       # stroked edges / grid lines -> one thin rect each
                        if st == c.FPDF_SEGMENT_MOVETO or prev is None:
                            prev = (px, py)
                            continue
                        x0, y0 = prev
                        out.append((min(x0, px) - pad, min(y0, py) - pad, max(x0, px) + pad, max(y0, py) + pad))
                        prev = (px, py)
                except Exception:
                    continue                                    # skip any object we can't read; never fail the stamp
            return out
        except Exception:
            return []
        finally:
            for obj in (page, pdf):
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


def _truncate_to_width(word, width, font, fs, sw):
    """Shorten a single over-wide token with an ellipsis so it fits `width` (a long Ref that can't be broken)."""
    if sw(word, font, fs) <= width:
        return word
    s = word
    while s and sw(s + "\u2026", font, fs) > width:
        s = s[:-1]
    return (s + "\u2026") if s else "\u2026"


def _wrap_to_width(text, width, font, fs, sw):
    """Word-wrap `text` to `width` at font size `fs`; a single word wider than `width` is ellipsis-truncated. Never
    returns a line wider than `width`. Empty text -> []."""
    out, cur = [], ""
    for word in str(text or "").split():
        cand = (cur + " " + word) if cur else word
        if sw(cand, font, fs) <= width:
            cur = cand
        else:
            if cur:
                out.append(cur)
            cur = word if sw(word, font, fs) <= width else _truncate_to_width(word, width, font, fs, sw)
    if cur:
        out.append(cur)
    return out


def _fit_caption(raw_lines, width, font, sw, top=7.0, floor=5.5):
    """Fit the caption to `width`, preferring the FEWEST lines: shrink the font from `top` to `floor` until each raw
    line fits `width` on a single line; only if a line is still too wide at the floor is it word-wrapped (and any
    single over-wide token ellipsis-truncated), so the caption never overflows horizontally. Returns (lines, fs)."""
    raw = [ln for ln in raw_lines if ln]
    f = top
    while f > floor and max((sw(ln, font, f) for ln in raw), default=0.0) > width:
        f = round(f - 0.25, 2)
    wl = []
    for ln in raw:
        wl += _wrap_to_width(ln, width, font, f, sw)       # no-op when the line already fits at this font
    return wl, f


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
    obstacles = None
    if positions is None:
        positions = page_text_positions(pdf_bytes, page_index)
        graphics = page_graphics(pdf_bytes, page_index)    # table lines/boxes/images, so a blank ruled cell isn't "clear"
        obstacles = positions + [("#", l, b, r, t) for (l, b, r, t) in graphics]

    (bx, by, bw, bh), how = choose_placement(stamp, positions, pw, ph, obstacles=obstacles)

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
    font = "Helvetica"

    # The QR is a square at the box's RIGHT edge. Normally it keeps the FULL box height and the caption sits only under
    # the SIGNATURE column (left of the QR). But on a short/narrow box the caption can be wider than that column even at
    # the floor font — then it would run across the QR and off the page (the bug). So:
    #  - Strategy A: caption in the signature column (QR full height). Wrap to 2+ lines, shrink the font.
    #  - Strategy B (fallback): if it still won't fit the column, the caption band spans the FULL box width and the QR
    #    is raised to sit above it. Either way every line is wrapped/ellipsised to its band and CLIPPED to the box, so
    #    nothing is ever drawn outside [bx, bx+bw].
    raw = _stamp_text_lines(signer, approved_at, ref, one_line=False)
    qs_full = max(12.0, min(bh - 2 * inset, 42.0))
    col_w_A = max(10.0, (bx + bw - qs_full - inset) - (bx + inset) - inset)   # signature-column width (left of the QR)
    cap_lines, fs, under_qr = [], 0.0, False
    if raw:
        wlA, fA = _fit_caption(raw, col_w_A, font, stringWidth)
        if max((stringWidth(x, font, fA) for x in wlA), default=0.0) <= col_w_A:
            cap_lines, fs, under_qr = wlA, fA, False
        else:                                              # won't fit the column -> full-width band, QR raised
            full_w = max(10.0, bw - 2 * inset)
            cap_lines, fs, under_qr = _fit_caption(raw, full_w, font, stringWidth) + (True,)
    qr_min = 24.0                                          # below this a QR won't scan reliably off paper
    lead = (fs + 1.5) if cap_lines else 0.0
    if cap_lines:
        # never let the band (and its baselines) fall below the box: keep only as many lines as fit bh*0.75, and if
        # that drops a line, ellipsise the last kept one so no information silently vanishes mid-word. When the caption
        # is under a RAISED QR (Strategy B), also cap the band so the QR keeps ~qr_min — a one-line ellipsised Ref is
        # better than an unscannable QR (the box must still be large enough overall; this only helps where it can).
        max_lines = max(1, int((bh * 0.75 - 1.0) / lead))
        if under_qr:
            for_qr = int((bh - qr_min - 2 * inset - 1.0) / lead)
            if for_qr >= 1:
                max_lines = min(max_lines, for_qr)
        if len(cap_lines) > max_lines:
            band_w = (bw - 2 * inset) if under_qr else col_w_A
            kept = cap_lines[:max_lines]
            kept[-1] = _truncate_to_width((kept[-1] + " " + " ".join(cap_lines[max_lines:])).strip(),
                                          band_w, font, fs, stringWidth)
            cap_lines = kept
    text_h = (len(cap_lines) * lead + 1.0) if cap_lines else 0.0

    content_h = max(8.0, bh - text_h)                      # the area ABOVE the caption band (signature + QR live here)
    if under_qr:
        qs = max(10.0, min(content_h - 2 * inset, bw - 2 * inset, 42.0))
        qy = by + text_h + (content_h - qs) / 2.0
        cap_x, cap_w = bx + inset, bw - 2 * inset          # caption spans the full box width beneath the raised QR
        sig_top = by + text_h
    else:
        qs = qs_full
        qy = by + (bh - qs) / 2.0
        cap_x, cap_w = bx + inset, col_w_A                 # caption under the signature column only
        sig_top = by + text_h
    qx = bx + bw - qs - inset
    sig_col_l = bx + inset
    sig_col_w = max(10.0, (qx - inset) - sig_col_l)

    # the signature fills the signature column in the content area (above the caption band)
    sh_avail = max(8.0, content_h - 2 * inset)
    iw, ih = sig.size
    scale = min(sig_col_w / iw, sh_avail / ih) if iw and ih else 1.0
    sw, sh = iw * scale, ih * scale
    sx = sig_col_l
    sy = sig_top + (content_h - sh) / 2.0

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(pw, ph))
    try:
        c.drawImage(ImageReader(sig), sx, sy, width=sw, height=sh, mask="auto", preserveAspectRatio=True)
        c.drawImage(ImageReader(qr), qx, qy, width=qs, height=qs, mask="auto")
        if cap_lines:
            c.saveState()                                  # hard clip to the box, so a caption can NEVER spill outside it
            p = c.beginPath(); p.rect(bx, by, bw, bh); c.clipPath(p, stroke=0, fill=0)
            c.setFont(font, fs)
            c.setFillGray(0.0)
            for i, ln in enumerate(cap_lines):             # stack top-to-bottom inside the caption band
                baseline = by + text_h - (i + 1) * lead + 1.5
                c.drawString(cap_x, baseline, ln)
            c.restoreState()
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
