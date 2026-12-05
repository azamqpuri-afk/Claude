"""
The Folding pipeline one tick: pull new photos, read each with Gemini, store the per-form readings, rebuild the
rolls, then re-read (once, with a hint) any photo whose roll did not add up. Called from the live sync and the CLI.

Guarded end to end: with the module off, or Drive / Gemini unconfigured, it returns a reason and does nothing. All
state (the Drive cursor, the daily read count, model cool-downs) lives in the store's `state` table.
"""

import json
import re
from datetime import date, datetime

from . import drive, engine, ocr, parse


def _iso_date(s):
    """DD-MM-YY or DD-MM-YYYY (as written on a form) -> ISO. Returns None if it cannot be read."""
    if not s:
        return None
    m = re.match(r"^\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{2,4})\s*$", str(s))
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100:
        y += 2000
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def _reads_today(con):
    key = "folding.reads." + date.today().isoformat()
    row = con.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return (key, int(row[0]) if row and row[0] else 0)


def _bump_reads(con, key, n):
    with con:
        con.execute("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                    (key, str(n), str(n)))


def _store_forms(con, photo_hash, result, base):
    """Insert one folding_readings row per form the OCR returned for a photo. Returns the number stored."""
    with con:
        con.execute("DELETE FROM folding_readings WHERE photo_hash = ?", (photo_hash,))     # replace on a re-read
        n = 0
        for ix, f in enumerate(result.get("forms") or []):
            pieces = f.get("pieces") or []
            ft = parse.pieces_total(pieces, base)
            con.execute(
                "INSERT INTO folding_readings (photo_hash, form_ix, model, read_at, loom, cut_date, cut_time, side, "
                "quality, last_cut_date, last_cut_time, written_total, written_fresh, rejection, lp_np, "
                "folding_meters, forms_total_m, pieces_json, box_json, raw_json, ok) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (photo_hash, ix, result.get("model"), datetime.now().isoformat(sep=" ", timespec="seconds"),
                 _loom(f.get("loom_no")), _iso_date(f.get("cut_date")), f.get("cut_time"), parse.norm_side(f.get("side")),
                 f.get("quality"), _iso_date(f.get("last_cut_date")), f.get("last_cut_time"), f.get("written_total"),
                 f.get("written_fresh"), f.get("rejection"), f.get("lp_np"), _num(f.get("folding_meters")), ft,
                 json.dumps(pieces), json.dumps(f.get("box_2d")), json.dumps(f)[:4000]))
            n += 1
    return n


def _loom(v):
    ds = re.findall(r"\d+", str(v or ""))
    return int(ds[-1]) if ds else None


def _num(v):
    try:
        return float(re.sub(r"[^\d.]", "", str(v)))
    except (TypeError, ValueError):
        return None


def run(con, cfg, as_of=None, max_reads=None):
    """One Folding tick. Returns a summary dict (always - never raises on a missing library / config)."""
    g = cfg["folding"]
    if not engine.enabled(cfg):
        return {"skipped": "folding disabled"}
    base = int(g.get("fraction_base", 16) or 16)
    key, done = _reads_today(con)
    cap = int(g.get("daily_read_limit", 0) or 0)
    limit = max_reads if max_reads is not None else (cap - done if cap else None)

    pulled = drive.poll(con, cfg, download=True)
    read_ok, read_fail, limited = 0, 0, False
    for ph in pulled.get("new", []):
        if limit is not None and read_ok + read_fail >= limit:
            limited = True
            break
        res = ocr.read_photo(con, cfg, ph["bytes"], ph.get("mime", "image/jpeg"))
        if res.get("ok"):
            _store_forms(con, ph["hash"], res, base)
            _mark_photo(con, ph["hash"], "read")
            read_ok += 1
        else:
            _mark_photo(con, ph["hash"], "failed", res.get("error"))
            read_fail += 1
    _bump_reads(con, key, done + read_ok + read_fail)

    summary = engine.refresh(con, cfg, as_of)
    rereads = reread_failures(con, cfg, base, as_of) if read_ok else 0
    return {"ok": pulled.get("ok", True), "poll_error": pulled.get("error"), "read": read_ok, "failed": read_fail,
            "rereads": rereads, "limited": limited, **summary}


def reread_failures(con, cfg, base=16, as_of=None):
    """Re-read (once) each photo whose roll failed its sum check, appending a hint. Marks the photo 'reread' so it is
    never re-read in a loop. Returns how many photos were re-read."""
    bad = {}
    for rid, loom in con.execute("SELECT roll_id, loom FROM folding_rolls WHERE flags_json LIKE '%form_sum%'"):
        for (h,) in con.execute("SELECT DISTINCT photo_hash FROM folding_pieces WHERE roll_id = ?", (rid,)):
            bad[h] = loom
    done = 0
    for h, loom in bad.items():
        row = con.execute("SELECT status FROM folding_photos WHERE hash = ?", (h,)).fetchone()
        if not row or row[0] == "reread":
            continue
        data = _photo_bytes(con, cfg, h)
        if not data:
            continue
        res = ocr.read_photo(con, cfg, data, hint=f"a form on loom {loom} did not match its TOTAL box.")
        if res.get("ok"):
            _store_forms(con, h, res, base)
            done += 1
        _mark_photo(con, h, "reread")
    if done:
        engine.refresh(con, cfg, as_of)
    return done


def _photo_bytes(con, cfg, h):
    row = con.execute("SELECT drive_id FROM folding_photos WHERE hash = ?", (h,)).fetchone()
    if not row:
        return b""
    svc, _ = drive._service(cfg)
    return drive._download(svc, row[0]) if svc else b""


def _mark_photo(con, h, status, reason=None):
    with con:
        con.execute("UPDATE folding_photos SET status = ?, reason = ? WHERE hash = ?", (status, reason, h))
