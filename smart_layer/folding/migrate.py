"""
One-time import of the owner's approved "Piece Log" from the old Google Sheet (exported via Drive as .xlsx or .csv,
because the Sheets API is off). After this, the sheet becomes a read-only archive and all new pieces come from the
OCR pipeline.

CAUTION (from the sheet's own history): the live header row was written before the Side column was added, so from
the Side column on the headers sit one column LEFT of the data. We therefore map strictly BY POSITION, not by header
text, and sanity-check that Length is numeric. Length is already decimal metres (not the sixteenths notation).
"""

import csv
import re
from datetime import date

from . import parse

# Piece Log columns, in order, as they actually sit in the data (NOT the misaligned header text):
COLS = ["form_id", "timestamp", "loom_no", "quality", "cut_date", "cut_time", "side", "piece_no", "grade",
        "circled", "reject_mark", "length_m", "status", "photo_link"]


def _iso(s):
    t = str(s or "").strip()
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", t)
    if not m:
        m2 = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", t)        # already ISO-ish
        if m2:
            y, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
            try:
                return date(y, mo, d).isoformat()
            except ValueError:
                return None
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def _rows_from(path):
    """Yield each data row (list of cells) from a .csv or .xlsx export of the Piece Log tab."""
    if str(path).lower().endswith(".csv"):
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                yield row
        return
    try:
        import openpyxl  # type: ignore
    except Exception:
        raise RuntimeError("openpyxl is needed to read an .xlsx export (or export the Piece Log tab as .csv)")
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Piece Log"] if "Piece Log" in wb.sheetnames else wb[wb.sheetnames[0]]
    for row in ws.iter_rows(values_only=True):
        yield list(row)


def _truthy(v):
    return str(v or "").strip().lower() in ("true", "yes", "y", "1", "x", "✓", "circled")


def import_piece_log(con, cfg, path):
    """Import the approved pieces from the sheet export at `path` into folding_pieces (source 'migrated'). Rows before
    [folding].start_date, header rows and rows without a numeric length are skipped. Idempotent per (loom, cut_date,
    side, piece_no, length): a re-import replaces the migrated set for the dates it covers."""
    g = cfg["folding"]
    start = str(g.get("start_date") or "")[:10]
    imported, skipped, dates = 0, 0, set()
    batch = []
    for row in _rows_from(path):
        if not row or len(row) < len(COLS):
            skipped += 1
            continue
        r = dict(zip(COLS, row[:len(COLS)]))
        try:
            length = float(str(r["length_m"]).strip())
        except (TypeError, ValueError):
            skipped += 1                                  # header row or a blank/non-numeric length
            continue
        loom = re.findall(r"\d+", str(r["loom_no"] or ""))
        cut = _iso(r["cut_date"])
        if not loom or not cut:
            skipped += 1
            continue
        if start and cut < start:
            skipped += 1
            continue
        loom = int(loom[-1])
        grade = str(r["grade"] or "").strip().upper()
        rejected = 1 if (_truthy(r["circled"]) or str(r["reject_mark"] or "").strip() or grade in ("C", "CP")) else 0
        seq = re.findall(r"\d+", str(r["piece_no"] or ""))
        batch.append((f"mig|{loom}|{cut}", loom, cut, parse.norm_side(r["side"]), str(r["quality"] or "").strip(),
                      int(seq[-1]) if seq else (imported + 1), length, grade, rejected, "migrated"))
        dates.add(cut)
        imported += 1
    with con:
        for cut in dates:                                 # replace any earlier migrated rows for these dates
            con.execute("DELETE FROM folding_pieces WHERE source = 'migrated' AND cut_date = ?", (cut,))
        con.executemany("INSERT INTO folding_pieces (roll_id, loom, cut_date, side, quality, seq, length_m, grade, "
                        "rejected, source) VALUES (?,?,?,?,?,?,?,?,?,?)", batch)
    return {"imported": imported, "skipped": skipped, "dates": len(dates),
            "from": (min(dates) if dates else None), "to": (max(dates) if dates else None)}
