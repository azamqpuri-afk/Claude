"""
Parsing the handwritten numbers on a folding form, as the OCR transcribes them.

A piece length is written in "metres - sixteenths" notation: "198-4" or "198.4" both mean 198 + 4/16 m (the dash
and the dot are the SAME separator, a fraction in sixteenths, NOT a decimal point). Bare digits are whole metres.
The fraction base is configurable ([folding].fraction_base, 16 for this mill) because another mill could use eighths.

Nothing here is mill-specific beyond the base; it only turns the transcribed strings into metres.
"""

import re

_SEP = re.compile(r"^(\d+)\s*[-.·=]\s*(\d+)$")      # 198-4 / 198.4 / 198·4 / 198=4
_WHOLE = re.compile(r"^(\d+)$")
MAX_PIECE_M = 450                                   # no single piece runs longer than this; a bigger "whole" is a
#                                                     dropped separator (the handwritten "-" or "." the OCR lost)


def piece_length(s, base=16):
    """Metres from a transcribed piece length: '198-4' -> 198+4/16, '37' -> 37, '' / None -> None. The dash, dot,
    middle-dot and equals are all the sixteenths separator; a value with no separator is whole metres.

    No piece runs longer than MAX_PIECE_M, so a 4-digit run with no separator is a DROPPED separator: the last digit
    is the sixteenths ('1328' -> 132 + 8/16 = 132.5). A dangling separator ('132-') is a dropped fraction -> 132."""
    if s is None:
        return None
    t = str(s).strip().replace(" ", "").strip("-.·=")    # a dangling separator means the fraction was dropped
    if not t:
        return None
    m = _SEP.match(t)
    if m:
        whole, frac = int(m.group(1)), int(m.group(2))
        if frac >= base:                                 # a mis-read like "8-20": treat the fraction as dropped
            return float(whole)
        return whole + frac / float(base)
    m = _WHOLE.match(t)
    if m:
        v = int(t)
        if v > MAX_PIECE_M and len(t) >= 4:              # dropped separator: first digits = metres, last = sixteenths
            whole, frac = int(t[:-1]), int(t[-1])
            return whole + frac / float(base) if frac < base else float(whole)
        return float(v)
    return None


def total_length(s, base=16):
    """Metres from a TOTAL / FRESH / REJECTION box: like piece_length, but a box is a SUM of pieces, so it can run
    well past a single piece - we never apply the dropped-separator heuristic to it. '274-12' -> 274.75, '520' -> 520,
    garbage like '1230' or '1349504923' stays its literal value (so the sum check can see it is wildly off). None/''
    -> None; an unparseable string -> None (an unread box)."""
    if s is None:
        return None
    t = str(s).strip().replace(" ", "").strip("-.·=")
    if not t:
        return None
    m = _SEP.match(t)
    if m:
        whole, frac = int(m.group(1)), int(m.group(2))
        if frac >= base:
            return float(whole)
        return whole + frac / float(base)
    m = _WHOLE.match(t)
    if m:
        return float(int(t))
    return None


_SIDE_MAP = {"PS": "P.S", "RS": "R.S", "TK": "TK", "TC": "TK"}


def norm_side(s):
    """Normalise a handwritten side marker: PS / P-S / P.S / 'P S' -> P.S, RS / R-S -> R.S, TK / T.K / T-K / TC -> TK.
    Dots, dashes and spaces are all just separators. An empty marker stays empty; an unknown one is passed through."""
    t = re.sub(r"[^A-Z]", "", str(s or "").upper())      # drop dots/dashes/spaces -> PS / RS / TK / SS ...
    if not t:
        return ""
    return _SIDE_MAP.get(t, str(s).strip())


def pieces_total(pieces, base=16):
    """Sum the metres of a form's pieces (each a dict with a 'length' string). Unparseable pieces are skipped."""
    tot = 0.0
    for p in pieces or []:
        v = piece_length((p or {}).get("length"), base)
        if v is not None:
            tot += v
    return round(tot, 3)


def is_rejected(piece):
    """A piece is rejected when its grade is circled, or a reject mark is written, or the grade is a C/CP."""
    p = piece or {}
    if p.get("circled"):
        return True
    rj = str(p.get("reject") or "").strip()
    if rj and rj not in ("0", "-", "x", "X"):
        return True
    g = str(p.get("grade") or "").strip().upper()
    return g in ("C", "CP")


def day_month(s):
    """The DAY and MONTH written on a form date, ignoring the year (the year is never trusted - folders roll over and
    the handwritten year is often wrong or blank). 'DD-MM-YY', 'DD/MM/YYYY', 'DD-MM' all work. Returns (day, month)
    or None when it cannot be read. Accepts a valid 1..31 / 1..12 only."""
    if not s:
        return None
    m = re.match(r"^\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?:\s*[-/.]\s*\d{2,4})?\s*$", str(s))
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    return (d, mo) if (1 <= d <= 31 and 1 <= mo <= 12) else None


def resolve_year(s, arrival_date):
    """Resolve a written form date to an ISO date using the DAY and MONTH only; the YEAR comes from the photo's
    arrival date (when the photo reached Drive). At a year boundary the nearest year is chosen - a form written 31-12
    on a photo that arrived 02-01 belongs to the previous year. `arrival_date` is a datetime.date (already in the
    mill's timezone). Returns an ISO date string, or None when the day/month is unreadable or invalid for every
    candidate year."""
    from datetime import date as _date
    dm = day_month(s)
    if not dm or arrival_date is None:
        return None
    d, mo = dm
    best = None
    for y in (arrival_date.year - 1, arrival_date.year, arrival_date.year + 1):
        try:
            cand = _date(y, mo, d)
        except ValueError:
            continue                                   # e.g. 29-02 in a non-leap year
        gap = abs((cand - arrival_date).days)
        if best is None or gap < best[0]:
            best = (gap, cand)
    return best[1].isoformat() if best else None


def date_out_of_window(iso, arrival_date, before_days=10, after_days=3):
    """True when a resolved cut date is implausible for a photo that arrived on `arrival_date`: more than `after_days`
    AFTER arrival (a cut can't be folded before it happened, give or take), or more than `before_days` BEFORE it (a
    very old form showing up). A None/unreadable date is the caller's separate 'unreadable' case, not handled here."""
    from datetime import date as _date
    if not iso or arrival_date is None:
        return False
    try:
        cut = _date.fromisoformat(str(iso)[:10])
    except ValueError:
        return False
    delta = (cut - arrival_date).days
    return delta > after_days or delta < -before_days


def photo_filename(loom, cut_iso, cut_time, ext="jpg"):
    """The tidy in-place name for a folding photo: 'L05 - 14-12-2026 - 0915.jpg'. Loom 'L??' when unreadable, date
    dd-mm-yyyy from the resolved cut date (or 'unknown-date'), time HHMM from the cut time (or '0000'). The arrival-date
    FOLDER is left as it is; only the file is renamed."""
    lm = ("L%02d" % int(loom)) if isinstance(loom, int) else "L??"
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(cut_iso or ""))
    d = f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else "unknown-date"
    t = parse_time(cut_time)
    hhmm = "%02d%02d" % (t // 60, t % 60) if t is not None else "0000"
    e = (str(ext or "jpg").lstrip(".") or "jpg")
    return f"{lm} - {d} - {hhmm}.{e}"


def parse_time(s):
    """Normalise a form time 'H:MM AM' -> minutes since midnight (int), or None. The OCR already returns a colon and
    an explicit AM/PM when ticked; a time with no AM/PM is taken as written (24h if >12, else left as the raw hour)."""
    if not s:
        return None
    t = str(s).strip().upper()
    m = re.match(r"^(\d{1,2})\s*[:=.\-]\s*(\d{1,2})\s*(AM|PM)?$", t)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    if mi >= 60 or h > 23:
        return None
    if ap == "PM" and h < 12:
        h += 12
    elif ap == "AM" and h == 12:
        h = 0
    return h * 60 + mi
