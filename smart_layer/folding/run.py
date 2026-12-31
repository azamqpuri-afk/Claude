"""
The Folding pipeline one tick: pull new photos, read each with Gemini, store the per-form readings, rebuild the
rolls, then re-read (once, with a hint) any photo whose roll did not add up. Called from the live sync and the CLI.

Guarded end to end: with the module off, or Drive / Gemini unconfigured, it returns a reason and does nothing. All
state (the Drive cursor, the daily read count, model cool-downs) lives in the store's `state` table.
"""

import json
import re
import time
from datetime import date, datetime, timedelta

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


def _store_forms(con, photo_hash, result, base, cfg=None):
    """Insert one folding_readings row per form the OCR returned for a photo. Returns the number stored. Side labels
    are normalised (T.K->TK, PS->P.S, ...); if a photo holds one form per configured side and exactly one side is
    blank while the others are the remaining distinct sides, the blank one is inferred (a cheap fix for a model that
    leaves a side marker empty, so the roll is not split by a missing side)."""
    forms = result.get("forms") or []
    sides = _fill_missing_sides([parse.norm_side(f.get("side")) for f in forms], cfg)
    # a reading the owner edited by hand (source='manual') is authoritative: a later re-read / retry / sum-check read
    # must NEVER overwrite it. Keep the manual rows, replace only the machine-read ones, and skip any form whose
    # position (form_ix) the owner has already corrected.
    manual_ix = {r[0] for r in con.execute(
        "SELECT form_ix FROM folding_readings WHERE photo_hash = ? AND source = 'manual'", (photo_hash,))}
    arrival = _arrival_date(con, photo_hash)               # the photo's Drive arrival date (Asia/Karachi), for the year rule
    _g = (cfg["folding"] if cfg is not None else {})
    before_days = int(_g.get("date_before_days", 10) or 10)
    after_days = int(_g.get("date_after_days", 3) or 3)
    # item 22: a photo uploaded through the app carries a TYPED loom that overrides ONLY the OCR loom; the date (item-9
    # rule), side, pieces and everything else come from Gemini exactly as for a WhatsApp photo. such rows are 'app'.
    from .appintake import app_loom as _app_loom
    typed_loom = _app_loom(con, photo_hash)
    with con:
        con.execute("DELETE FROM folding_readings WHERE photo_hash = ? AND COALESCE(source,'') != 'manual'", (photo_hash,))
        n = 0
        for ix, f in enumerate(forms):
            if ix in manual_ix:                            # the owner already fixed this form by hand - leave it
                continue
            pieces = f.get("pieces") or []
            ft = parse.pieces_total(pieces, base)
            loom_v = typed_loom if typed_loom else _loom(f.get("loom_no"))   # typed loom wins over the OCR loom
            cut_time_v, side_v = f.get("cut_time"), sides[ix]
            source = "app" if typed_loom else "ocr"
            cut_iso, last_iso, date_bad = _resolve_form_dates(f.get("cut_date"), f.get("last_cut_date"), arrival,
                                                              before_days, after_days)
            con.execute(
                "INSERT INTO folding_readings (photo_hash, form_ix, model, read_at, loom, cut_date, cut_time, side, "
                "quality, last_cut_date, last_cut_time, written_total, written_fresh, rejection, lp_np, "
                "folding_meters, forms_total_m, pieces_json, box_json, raw_json, ok, source, date_bad) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (photo_hash, ix, result.get("model"), datetime.now().isoformat(sep=" ", timespec="seconds"),
                 loom_v, cut_iso, cut_time_v, side_v,
                 f.get("quality"), last_iso, f.get("last_cut_time"), f.get("written_total"),
                 f.get("written_fresh"), f.get("rejection"), f.get("lp_np"), _num(f.get("folding_meters")), ft,
                 json.dumps(pieces), json.dumps(f.get("box_2d")), json.dumps(f)[:4000], source, date_bad))
            n += 1
    return n


def _fill_missing_sides(sides, cfg):
    """Given the normalised side labels of the forms on one photo, infer a single blank one when the photo clearly
    holds one form per configured side (e.g. P.S / TK / R.S of a loom) and only one marker was left empty. Returns the
    possibly-filled list; unchanged when it is not an unambiguous single-blank case."""
    cfg_sides = None
    try:
        if cfg is not None:
            cfg_sides = [parse.norm_side(s) for s in (cfg["folding"].get("sides") or [])]
    except Exception:
        cfg_sides = None
    cfg_sides = cfg_sides or ["P.S", "TK", "R.S"]
    if len(sides) != len(cfg_sides):
        return sides
    blanks = [i for i, s in enumerate(sides) if not s]
    known = [s for s in sides if s]
    if len(blanks) == 1 and len(set(known)) == len(known):     # exactly one blank, the rest distinct
        missing = [s for s in cfg_sides if s not in known]
        if len(missing) == 1:
            sides = list(sides)
            sides[blanks[0]] = missing[0]
    return sides


def _loom(v):
    ds = re.findall(r"\d+", str(v or ""))
    return int(ds[-1]) if ds else None


def _pkt_date(iso_utc):
    """A Drive createdTime (UTC ISO, e.g. '2026-12-21T21:30:00Z') as a date in Asia/Karachi. A photo saved at 02:00
    PKT is 21:00 UTC the previous day, so the timezone matters for the night shift and the year boundary. None if
    unparseable."""
    if not iso_utc:
        return None
    from datetime import datetime, timezone
    s = str(iso_utc).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo("Asia/Karachi"))
    except Exception:
        pass
    return dt.date()


def _arrival_date(con, photo_hash):
    """The photo's arrival date (when the WhatsApp webhook saved it to Drive), in Asia/Karachi; None if unknown."""
    row = con.execute("SELECT captured_at FROM folding_photos WHERE hash = ?", (photo_hash,)).fetchone()
    return _pkt_date(row[0]) if row and row[0] else None


def _resolve_form_dates(written_cut, written_last, arrival, before_days=10, after_days=3):
    """Apply the 0.25.6 date rule to one form. The YEAR is taken from the photo's arrival date (day/month from the
    form, ignoring the written year); the same for Last Cut but it is never flagged. Returns
    (cut_iso, last_iso, date_bad) - date_bad=1 when the cut date is unreadable or outside the arrival window
    (> after_days after / > before_days before). With no arrival date we cannot apply the rule, so we keep the written
    date and do not flag."""
    if arrival is None:
        return _iso_date(written_cut), _iso_date(written_last), 0
    cut = parse.resolve_year(written_cut, arrival)
    last = parse.resolve_year(written_last, arrival)
    bad = (cut is None) or parse.date_out_of_window(cut, arrival, before_days, after_days)
    return cut, last, (1 if bad else 0)


def _num(v):
    try:
        return float(re.sub(r"[^\d.]", "", str(v)))
    except (TypeError, ValueError):
        return None


def _state_get(con, key):
    try:
        row = con.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def _state_set(con, key, value):
    with con:
        con.execute("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                    (key, str(value), str(value)))


def redate(con, cfg):
    """0.25.6 item 9 backfill: re-apply the arrival-year date rule to EXISTING folding readings, re-deriving each from
    its raw_json (the written cut / last-cut dates) + the photo's arrival date. Idempotent (only writes a row that
    actually changes) and SAFE (skips owner-edited rows, and any row whose raw_json has no readable written cut date,
    so a truncated/garbled raw never clobbers a good reading). Rebuilds the rolls when anything changed. Returns the
    number of rows changed."""
    g = cfg["folding"]
    before_days = int(g.get("date_before_days", 10) or 10)
    after_days = int(g.get("date_after_days", 3) or 3)
    rows = con.execute("SELECT id, photo_hash, cut_date, last_cut_date, COALESCE(date_bad, 0), raw_json "
                       "FROM folding_readings WHERE edited_by IS NULL").fetchall()
    arrivals, changed = {}, 0
    for rid, ph, cur_cut, cur_last, cur_bad, raw in rows:
        try:
            f = json.loads(raw or "{}")
        except (ValueError, TypeError):
            continue                                       # unparseable (e.g. truncated) raw - never clobber
        if not isinstance(f, dict) or not f.get("cut_date"):
            continue                                       # no written cut date to re-derive from - leave the row
        if ph not in arrivals:
            arrivals[ph] = _arrival_date(con, ph)
        cut_iso, last_iso, date_bad = _resolve_form_dates(f.get("cut_date"), f.get("last_cut_date"),
                                                          arrivals[ph], before_days, after_days)
        if (cut_iso or None) == (cur_cut or None) and (last_iso or None) == (cur_last or None) and date_bad == cur_bad:
            continue
        with con:
            con.execute("UPDATE folding_readings SET cut_date = ?, last_cut_date = ?, date_bad = ? WHERE id = ?",
                        (cut_iso, last_iso, date_bad, rid))
        changed += 1
    if changed:
        engine.refresh(con, cfg)                           # corrected dates -> re-assemble the rolls
    return changed


def rename_photos(con, cfg, rename_fn=None, limit=50):
    """Give each read photo a tidy in-place name 'L05 - 14-12-2026 - 0915.jpg' (from a representative reading: loom +
    resolved cut date + cut time), via the owner's OAuth. Only renames when the current name differs, so it is
    idempotent and re-reads do not rename again; the stored filename is updated on success. Best-effort, bounded;
    returns the number renamed. `rename_fn(cfg, drive_id, new_name) -> (ok, err)` is injectable for tests."""
    if not (cfg["folding"].get("rename_photos", True)):
        return 0
    rename_fn = rename_fn or (lambda c, did, nm: drive.rename_file(c, did, nm))
    # one representative reading per photo: the newest row that has a loom (prefer a readable cut date)
    rows = con.execute(
        "SELECT p.hash, p.drive_id, p.filename, r.loom, r.cut_date, r.cut_time "
        "FROM folding_photos p JOIN folding_readings r ON r.photo_hash = p.hash "
        "WHERE p.drive_id IS NOT NULL AND r.loom IS NOT NULL "
        "GROUP BY p.hash ORDER BY MAX(r.id) DESC LIMIT ?", (int(limit),)).fetchall()
    done = 0
    for h, drive_id, filename, loom, cut_date, cut_time in rows:
        ext = (str(filename).rsplit(".", 1)[-1] if filename and "." in str(filename) else "jpg")
        target = parse.photo_filename(loom, cut_date, cut_time, ext)
        if filename == target:
            continue                                       # already named - idempotent, re-reads skip
        ok, _err = rename_fn(cfg, drive_id, target)
        if ok:
            with con:
                con.execute("UPDATE folding_photos SET filename = ? WHERE hash = ?", (target, h))
            done += 1
        else:
            break                                          # owner OAuth down / not configured: stop, retry next tick
    return done


def run(con, cfg, as_of=None, max_reads=None):
    """One Folding tick. Returns a summary dict (always - never raises on a missing library / config)."""
    g = cfg["folding"]
    if not engine.enabled(cfg):
        return {"skipped": "folding disabled"}
    if not _state_get(con, "redate_done"):                 # 0.25.6: one-time backfill of the date rule onto old reads
        try:
            redate(con, cfg)
        except Exception:
            pass
        _state_set(con, "redate_done", "1")
    base = int(g.get("fraction_base", 16) or 16)
    key, done = _reads_today(con)
    cap = int(g.get("daily_read_limit", 0) or 0)
    limit = max_reads if max_reads is not None else (cap - done if cap else None)
    per_tick = int(g.get("max_reads_per_tick", 6) or 0)  # a per-tick ceiling so one tick never runs for hours
    if per_tick:
        limit = per_tick if limit is None else min(limit, per_tick)
    budget_s = float(g.get("tick_time_budget_s", 240) or 0)   # ... and a wall-clock budget; 0 = no time limit

    # Nothing can be read right now (no key, library missing, or every model is cooled down): don't poll and don't
    # read, so a big deferred backlog can't burn the daily cap with zero API calls. Rebuild from what we already have.
    ready, why = ocr.available(con, cfg)
    if not ready:
        summary = engine.refresh(con, cfg, as_of)
        return {"ok": True, "read": 0, "failed": 0, "deferred": 0, "rereads": 0, "limited": False,
                "skipped": why, **summary}

    tick_start = datetime.now().isoformat(sep=" ", timespec="seconds")   # photos pulled this tick sort on/after this
    pulled = drive.poll(con, cfg, download=True)
    pending = _deferred_due(con, cfg, tick_start)        # retry backlog as it stands NOW, before we read new photos
    read_ok, read_fail, deferred, calls, limited, no_model = 0, 0, 0, 0, False, False
    pace = float(g.get("min_seconds_between_reads", 0) or 0)
    last_at = [0.0]
    deadline = (time.monotonic() + budget_s) if budget_s else None
    margin = float(g.get("tick_start_margin_s", 60) or 0)   # don't START a read with less than this much budget left

    def _stop():
        """True when this tick has hit its read cap, or is close enough to its time budget that it should not START
        another read (so a call can't push the tick minutes past the budget). The first read always proceeds."""
        nonlocal limited
        if limit is not None and calls >= limit:
            limited = True
        elif deadline is not None and calls > 0 and (deadline - time.monotonic()) < margin:
            limited = True
        return limited

    def _read_one(h, data, mime):
        """Read one photo's bytes and file it. Returns False (and files nothing) when NO API call could be made —
        every model is cooled down or unconfigured — so the caller stops this tick and the photo is read later."""
        nonlocal read_ok, read_fail, deferred, calls
        if pace > 0 and last_at[0]:                        # keep reads at least `pace` seconds apart (avoid an RPM 429)
            wait = pace - (time.monotonic() - last_at[0])
            if wait > 0:
                time.sleep(wait)
        res = ocr.read_photo(con, cfg, data, mime)
        if not res.get("called"):                          # cooldown / config: no request was sent — don't mark/count
            return False
        last_at[0] = time.monotonic()
        calls += 1                                         # a real Gemini request happened: it counts toward the cap
        if res.get("ok"):
            _store_forms(con, h, res, base, cfg)
            _mark_photo(con, h, "read", attempt=True)
            read_ok += 1
        elif res.get("transient"):                         # model retired / quota / rate / network / auth: retry later
            _mark_photo(con, h, "deferred", res.get("error"), attempt=True)
            deferred += 1
        else:                                              # model answered but unreadable, or a bad file: genuine fail
            _mark_photo(con, h, "failed", res.get("error"), attempt=True)
            read_fail += 1
        return True

    # 1) freshly pulled photos (always first in order)
    for ph in pulled.get("new", []):
        if _stop():
            break
        if not _read_one(ph["hash"], ph["bytes"], ph.get("mime", "image/jpeg")):
            no_model = True                                # models got cooled down mid-batch: stop, retry next tick
            break

    # 2) retry the deferred backlog + recover any earlier photo still stuck at 'new' (throttled per retry_min_hours)
    if not limited and not no_model:
        for h, drive_id in pending:
            if _stop():
                break
            data = _photo_bytes(con, cfg, h)
            if not data:
                continue
            if not _read_one(h, data, "image/jpeg"):
                break

    _bump_reads(con, key, done + calls)

    summary = engine.refresh(con, cfg, as_of)
    # re-read sum-check failures too, but only within whatever read budget this tick has left (they are Gemini calls)
    rereads = 0
    if read_ok and not _stop():
        left = None if limit is None else max(0, limit - calls)
        rereads = reread_failures(con, cfg, base, as_of, limit=left, deadline=deadline)
    renamed = 0
    try:                                                   # 0.25.6: tidy photo names in place (owner OAuth); best-effort
        renamed = rename_photos(con, cfg)
    except Exception:
        pass
    return {"ok": pulled.get("ok", True), "poll_error": pulled.get("error"), "read": read_ok, "failed": read_fail,
            "deferred": deferred, "rereads": rereads, "renamed": renamed, "limited": limited, **summary}


def _deferred_due(con, cfg, tick_start=None):
    """Photos due for a (re-)read, oldest first: every 'deferred' photo whose last attempt is older than
    retry_min_hours, plus — when tick_start is given — any photo still stuck at 'new' from an EARLIER tick (fetched
    before this tick), so a photo the poller recorded but never managed to read is not orphaned. No give-up cap: a
    deferred photo is retried while its reason persists, but only once per retry_min_hours so a dead model can't burn
    the daily read budget."""
    v = cfg["folding"].get("retry_min_hours", 1)
    try:
        hrs = float(v) if v not in (None, "") else 1.0   # 0 is valid (retry on the very next tick)
    except (TypeError, ValueError):
        hrs = 1.0
    cutoff = (datetime.now() - timedelta(hours=hrs)).isoformat(sep=" ", timespec="seconds")
    sql = ("SELECT hash, drive_id FROM folding_photos WHERE "
           "(status = 'deferred' AND (last_attempt IS NULL OR last_attempt <= ?))")
    params = [cutoff]
    if tick_start:
        sql += " OR (status = 'new' AND fetched_at < ?)"
        params.append(tick_start)
    sql += " ORDER BY fetched_at"
    return con.execute(sql, params).fetchall()


def photo_health(con):
    """A small health snapshot of the photo pipeline for the dashboard / morning line: how many photos sit in each
    status, and the most recent model/read error. 'deferred' = waiting to be retried; 'failed' = genuinely unreadable."""
    counts = {}
    try:
        for status, n in con.execute("SELECT status, COUNT(*) FROM folding_photos GROUP BY status"):
            counts[status or "?"] = n
        row = con.execute("SELECT reason FROM folding_photos WHERE status IN ('deferred', 'failed') "
                          "AND reason IS NOT NULL AND reason != '' "
                          "ORDER BY last_attempt DESC, fetched_at DESC LIMIT 1").fetchone()
    except Exception:
        row = None
    return {"deferred": counts.get("deferred", 0), "failed": counts.get("failed", 0),
            "last_error": (row[0] if row else None), "counts": counts}


def photo_problems(con):
    """0.25.15: the folding photos that need a person — status 'failed' (unreadable) or 'deferred' (waiting to retry) —
    with the reason, the arrival date and the Drive id, so the dashboard's 'Dates to check' card can list them with
    Open photo / Retry read / Enter manually. Newest first. Best-effort: [] on any error."""
    out = []
    try:
        for h, fn, cap, fet, status, reason, drive in con.execute(
                "SELECT hash, filename, captured_at, fetched_at, status, reason, drive_id FROM folding_photos "
                "WHERE status IN ('failed', 'deferred') "
                "ORDER BY COALESCE(last_attempt, fetched_at) DESC"):
            out.append({"photo_hash": h, "filename": fn or "", "status": status,
                        "reason": reason or "", "drive_id": drive or "",
                        "arrival": (str(cap or fet or "")[:10] or None)})
    except Exception:
        pass
    return out


def retry_one(con, photo_hash):
    """Re-queue ONE photo (failed or deferred) for an immediate re-read on the next tick: status -> 'deferred',
    last_attempt/reason cleared. Returns True if a row changed."""
    ph = str(photo_hash or "")[:80]
    if not ph:
        return False
    with con:
        cur = con.execute("UPDATE folding_photos SET status = 'deferred', last_attempt = NULL, reason = NULL "
                          "WHERE hash = ? AND status IN ('failed', 'deferred')", (ph,))
    return cur.rowcount > 0


def retry_failed(con, since=None):
    """Re-queue photos marked 'failed' back to 'deferred' so the next tick re-reads them (clears last_attempt so the
    retry is immediate). `since` (ISO date) limits it to photos captured/fetched on or after that date. Returns the
    number re-queued. Used by `folding retry-failed` to recover forms that failed under an old model config."""
    # clear the stale reason too, so the dashboard / morning line don't keep showing the old error until each is re-read
    sql = "UPDATE folding_photos SET status = 'deferred', last_attempt = NULL, reason = NULL WHERE status = 'failed'"
    params = []
    if since:
        sql += " AND COALESCE(substr(captured_at, 1, 10), substr(fetched_at, 1, 10)) >= ?"
        params.append(str(since)[:10])
    with con:
        cur = con.execute(sql, params)
    return cur.rowcount


def reread_failures(con, cfg, base=16, as_of=None, limit=None, deadline=None):
    """Re-read (once) each photo whose roll failed its sum check, appending a hint. Marks the photo 'reread' so it is
    never re-read in a loop. `limit` caps how many re-reads this call may make (Gemini calls, shared with the tick's
    read budget) and `deadline` (a time.monotonic value) stops it cleanly when the tick's time budget is spent — so a
    pile of sum-check failures can't turn one tick into an hours-long run. Returns how many photos were re-read."""
    if limit is not None and limit <= 0:
        return 0
    reread_models = cfg["folding"].get("reread_models") or None   # the stronger model(s) for a sum-check re-read
    bad = {}
    for rid, loom in con.execute("SELECT roll_id, loom FROM folding_rolls WHERE flags_json LIKE '%form_sum%'"):
        for (h,) in con.execute("SELECT DISTINCT photo_hash FROM folding_pieces WHERE roll_id = ?", (rid,)):
            bad[h] = loom
    done, used = 0, 0
    for h, loom in bad.items():
        if limit is not None and used >= limit:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        row = con.execute("SELECT status FROM folding_photos WHERE hash = ?", (h,)).fetchone()
        if not row or row[0] == "reread":
            continue
        data = _photo_bytes(con, cfg, h)
        if not data:
            continue
        res = ocr.read_photo(con, cfg, data, hint=f"a form on loom {loom} did not match its TOTAL box.",
                             models=reread_models)
        if not res.get("called"):                          # no model available: stop re-reading, leave it for next tick
            break
        used += 1
        if res.get("ok"):
            _store_forms(con, h, res, base, cfg)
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


def _mark_photo(con, h, status, reason=None, attempt=False):
    with con:
        if attempt:
            con.execute("UPDATE folding_photos SET status = ?, reason = ?, last_attempt = ? WHERE hash = ?",
                        (status, reason, datetime.now().isoformat(sep=" ", timespec="seconds"), h))
        else:
            con.execute("UPDATE folding_photos SET status = ?, reason = ? WHERE hash = ?", (status, reason, h))
