"""
Assembling the folding forms into rolls and reconciling them against the ERP and the scoreboard.

A roll is one loom's cut: on narrow (multi-panel) looms it is the P.S, TK and R.S forms of the same loom whose cut
times are within a short window; on a wide loom it is a single form. The ERP production entry (fold_production, one
row per loom per A/B shift per day) is what the folder types from the same forms, so the roll's forms total should
match the ERP roll (sum of that loom-date's A+B total_mtr). The scoreboard gives an independent metre count from the
previous cut to this cut.

Everything here is driven by [folding] config (tolerances, the side list, the pairing window); nothing is hard-coded
to one mill. All of it lives only in Smart Layer - the ERP and the owner's sheet are never written to.
"""

import json
import re
from datetime import date, datetime, timedelta

from . import parse


def _digits(code):
    """The loom's number from a code/name ('5', 'L05', 'LOOM-05', '2.0' -> 2), or None. Takes the FIRST run of digits
    so a float-as-text like '2.0' reads as 2, not 0."""
    ds = re.findall(r"\d+", str(code or ""))
    return int(ds[0]) if ds else None


def _side(s):
    """Normalise the handwritten side marker (see parse.norm_side): RS/R-S/R S -> R.S, T.K/T-K/TC -> TK, PS -> P.S."""
    return parse.norm_side(s)


def _is_single_side(s):
    """True for a 'SINGLE SIDE' form marker (one form covering the whole cut), in any spacing/case. Such a form is not
    one of the P.S/TK/R.S panels, so it must never be counted as a side or make the other panels look missing."""
    return "SINGLESIDE" in re.sub(r"[^A-Z]", "", str(s or "").upper())


def _mins(t):
    """Minutes-since-midnight of a form time, or None when it is blank / unparseable."""
    return parse.parse_time(t) if t else None


def _sortmin(t):
    """A sort-safe time: real minutes, or a large sentinel so a missing/unparseable time sorts last (never None vs int)."""
    m = _mins(t)
    return m if m is not None else 10 ** 9

# flag codes a roll can carry. FOLDER_FLAGS are the metre/ERP differences the production "FOLDING" user resolves;
# the rest are the owner's. A roll with no flags at all is auto-accepted and nobody ever sees it.
FOLDER_FLAGS = ("erp_mismatch", "scoreboard_low", "no_erp", "no_forms")
OWNER_FLAGS = ("form_sum", "piece_unreadable", "last_cut", "duplicate", "missing_roll", "sides_missing")


def _d(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None


def _loom_no(v):
    return _digits(v)


def _f(gcfg, key, default):
    try:
        return float(gcfg.get(key, default))
    except (TypeError, ValueError):
        return float(default)


# ---- the ERP and scoreboard sides -----------------------------------------------------------

def _erp_rolls(con):
    """ERP rolls per loom, split into A+B pairs by sr_no - because ONE loom-date can hold TWO cuts (at month-end the
    1st's cut is booked on the previous month's last day), so a plain loom-date sum would merge two rolls into one.
    Rows of a loom-date are ordered by sr_no and grouped into rolls, each roll taking one of each shift (a repeated
    shift, or a second beam_id, starts a new roll). Returns ({loom: [roll dicts]}, {(loom,date): meta})."""
    rows_by_ld = {}
    try:
        for loom, d, shift, tot, bw, q, sn, bid, sr in con.execute(
                "SELECT loom_code, prod_date, shift, COALESCE(total_mtr,0), COALESCE(bwidth,1), quality, set_no, "
                "beam_id, sr_no FROM fold_production WHERE prod_date IS NOT NULL"):
            n = _loom_no(loom)
            if n is None:
                continue
            rows_by_ld.setdefault((n, str(d)[:10]), []).append(
                {"shift": str(shift or ""), "total": tot or 0, "bwidth": int(bw or 1), "quality": q, "set_no": sn,
                 "beam_id": bid, "sr": (sr if sr is not None else 0)})
    except Exception:
        return {}, {}
    by_loom, meta = {}, {}
    for (loom, d), rows in rows_by_ld.items():
        rows.sort(key=lambda r: r["sr"])
        groups, cur = [], None
        for r in rows:
            start_new = (cur is None or r["shift"] in cur["shifts"] or len(cur["shifts"]) >= 2
                         or (cur["beam_id"] and r["beam_id"] and r["beam_id"] != cur["beam_id"]))
            if start_new:
                cur = {"shifts": set(), "total": 0.0, "bwidth": r["bwidth"], "quality": r["quality"],
                       "set_no": r["set_no"], "beam_id": r["beam_id"], "sr": r["sr"], "date": d}
                groups.append(cur)
            cur["shifts"].add(r["shift"])
            cur["total"] += r["total"]
        for g in groups:
            by_loom.setdefault(loom, []).append({"date": d, "total": round(g["total"], 1), "bwidth": g["bwidth"],
                                                 "quality": g["quality"], "set_no": g["set_no"], "sr": g["sr"]})
        meta[(loom, d)] = {"bwidth": max(r["bwidth"] for r in rows), "quality": rows[0]["quality"],
                           "set_no": rows[0]["set_no"]}
    for loom in by_loom:
        by_loom[loom].sort(key=lambda r: (r["date"], r["sr"]))
    return by_loom, meta


def _loom_code_map(con):
    """loom number -> loom_code, so scoreboard metres (keyed by loom_code) can be found for a form's loom number."""
    m = {}
    try:
        for code, name in con.execute("SELECT loom_code, loom_name FROM looms"):
            n = _digits(code)
            if n is None:
                n = _digits(name)
            if n is not None:
                m.setdefault(n, code)
    except Exception:
        pass
    return m


def _scoreboard_between(con, code_map, loom_no, d_from, d_to):
    """Scoreboard metres for a loom STRICTLY after the previous cut up to and including this cut (all widths - the
    monitor already counts every panel). Returns None when there is no scoreboard data for the loom."""
    code = code_map.get(loom_no)
    if code is None or d_to is None:
        return None
    lo = (d_from.isoformat() if d_from else "0000-00-00")
    hi = d_to.isoformat()
    ix = _idx(con)
    if ix is not None:                                     # SUM(meters) for read_date in (lo, hi]; None when no rows
        ms = [m for (rd, _sh, m, _sec) in ix["mon"].get(str(code), []) if lo < rd <= hi]
        return round(sum(ms), 1) if ms else None
    try:
        row = con.execute(
            "SELECT SUM(meters) FROM loom_monitor WHERE loom_code = ? AND read_date > ? AND read_date <= ?",
            (code, lo, hi)).fetchone()
    except Exception:
        return None
    return round(row[0], 1) if row and row[0] is not None else None


# ---- cut-to-cut scoreboard window (0.25.6 item 15) -------------------------------------------
# The scoreboard must be counted from the PREVIOUS cut to THIS cut, not by whole calendar days, or a roll picks up
# metres from before/after it and false-flags "ERP below scoreboard". We snap each cut to the nearby loom stop that
# brackets it, then sum only the RUNNING time inside the window against each shift's metres-per-running-second.

def _dt(v):
    """Parse a stored datetime ('YYYY-MM-DD HH:MM:SS' or ISO 'T') to a datetime, or None."""
    if not v:
        return None
    s = str(v).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len("2026-12-20 09:15:00")], fmt)
        except ValueError:
            continue
    return None


import contextlib as _ctxlib

# ---- per-request scoreboard index (perf) ---------------------------------------------------------
# production_status / assemble call _loom_stops and the loom_monitor query hundreds of thousands of times over the
# SAME small tables. Loading loom_stops + loom_monitor ONCE for the duration of such a call and filtering in memory
# turns ~226k SQL round-trips + datetime re-parses into in-memory list scans. The index is keyed by id(con) and lives
# only inside a `with scb_index(con):` block; the low-level helpers use it when present and otherwise run the exact
# same SQL as before, so any caller that does not opt in is byte-for-byte unchanged.
_SCB_IDX = {}          # id(con) -> the index active during one computation (for the low-level helpers)
_SCB_BY_VER = {}       # data version -> built index, reused across requests until the next sync changes the version


def _fast_dt(v):
    """Parse a stored timestamp quickly (datetime.fromisoformat handles 'YYYY-MM-DD[ T]HH:MM:SS'), falling back to the
    general _dt for odd formats. Building the index parses ~120k timestamps, so this matters."""
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v)[:19].replace("T", " "))
    except ValueError:
        return _dt(v)


def _build_scb_index(con):
    stops, sdts, mon = {}, {}, {}
    try:
        for code, st, rt in con.execute(
                "SELECT loom_code, stop_time, restart_time FROM loom_stops ORDER BY loom_code, stop_time"):
            sdt = _fast_dt(st)
            if sdt is not None:
                c = str(code)
                stops.setdefault(c, []).append((sdt, _fast_dt(rt)))
                sdts.setdefault(c, []).append(sdt)          # parallel sorted start-times, for bisect in _loom_stops
    except Exception:
        pass
    try:
        for code, rd, shift, m, sec in con.execute(
                "SELECT loom_code, read_date, shift, COALESCE(meters,0), shift_sec FROM loom_monitor"):
            mon.setdefault(str(code), []).append((rd, shift, (m or 0), sec))
    except Exception:
        pass
    return {"stops": stops, "sdts": sdts, "mon": mon, "win": {}, "seg": {}}


def _db_path(con):
    """The main database file path, or '' for an in-memory DB. Cross-request caches key on it so two different stores
    (e.g. separate in-memory test DBs) that happen to share a sync time can never read each other's cached result."""
    try:
        for _seq, name, fname in con.execute("PRAGMA database_list"):
            if name == "main":
                return fname or ""
    except Exception:
        return ""
    return ""


def _scb_data_ver(con):
    # a stable per-store version: the main DB path + the latest sync time. '' path (in-memory) -> not cross-request
    # cacheable (returns None), so tests always build/compute fresh and stay byte-identical.
    path = _db_path(con)
    if not path:
        return None
    try:
        row = con.execute("SELECT MAX(synced_at) FROM sync_log").fetchone()
        v = (row[0] if row else None) or None
        return (path, v) if v else None
    except Exception:
        return None


@_ctxlib.contextmanager
def scb_index(con):
    """Make a loom_stops + loom_monitor index available to the scoreboard helpers for the duration of the block. Built
    ONCE per data version and reused across requests (cleared when the next sync changes the version); nested uses
    share it. Read-only snapshot, so results are identical to the per-call SQL."""
    key = id(con)
    if key in _SCB_IDX:                                    # nested: reuse the active index
        yield _SCB_IDX[key]
        return
    ver = _scb_data_ver(con)
    if ver is not None and ver in _SCB_BY_VER:
        idx = _SCB_BY_VER[ver]
    else:
        idx = _build_scb_index(con)
        if ver is not None:
            _SCB_BY_VER.clear()                            # one version at a time; the old snapshot is dead after a sync
            _SCB_BY_VER[ver] = idx
    _SCB_IDX[key] = idx
    try:
        yield idx
    finally:
        _SCB_IDX.pop(key, None)                            # drop the per-computation handle; the ver cache lives on


def _idx(con):
    return _SCB_IDX.get(id(con))


def _monitor_rows(con, code, lo_d, hi_d):
    """loom_monitor (read_date, shift, meters, shift_sec) for a loom in [lo_d, hi_d] (ISO date strings) — from the
    index when loaded, else the same single query as before."""
    ix = _idx(con)
    if ix is not None:
        return [(rd, sh, m, sec) for (rd, sh, m, sec) in ix["mon"].get(str(code), []) if lo_d <= rd <= hi_d]
    try:
        return con.execute("SELECT read_date, shift, COALESCE(meters,0), shift_sec FROM loom_monitor "
                           "WHERE loom_code = ? AND read_date >= ? AND read_date <= ?", (code, lo_d, hi_d)).fetchall()
    except Exception:
        return []


def _cut_dt(date_iso, time_str):
    """A cut's datetime from its form date + form time ('9:16 AM'); None if either is missing/unreadable."""
    d = _d(date_iso)
    mins = parse.parse_time(time_str)
    if d is None or mins is None:
        return None
    return datetime(d.year, d.month, d.day) + timedelta(minutes=mins)


def _dmy_dt(dt):
    return "%02d/%02d/%04d %s" % (dt.day, dt.month, dt.year, dt.strftime("%I:%M %p").lstrip("0"))


def _shift_interval(read_date_iso, shift):
    """The clock interval a loom_monitor shift covers: a DAY shift (1/A/day) = 06:00-18:00 of read_date; a NIGHT shift
    (2/B/N/night) = 18:00 of read_date -> 06:00 the next day. Returns (start_dt, end_dt) or None."""
    d = _d(read_date_iso)
    if d is None:
        return None
    s = str(shift or "").strip().upper()
    base = datetime(d.year, d.month, d.day)
    if s in ("2", "B", "N", "NIGHT"):
        start = base + timedelta(hours=18)
        return start, start + timedelta(hours=12)
    start = base + timedelta(hours=6)
    return start, start + timedelta(hours=12)


def _overlap_sec(a0, a1, b0, b1):
    lo, hi = max(a0, b0), min(a1, b1)
    return max(0.0, (hi - lo).total_seconds())


def _loom_stops(con, code, lo_dt, hi_dt):
    """loom_stops (stop_dt, restart_dt|None) that overlap [lo, hi], oldest first. An open stop (NULL restart) is kept
    so the caller can treat it as 0 running-seconds effect per the mill's rule."""
    ix = _idx(con)
    if ix is not None:                                     # in-memory: bisect the sorted start-times, don't rescan all
        c = str(code)
        allst = ix["stops"].get(c, [])
        sdts = ix["sdts"].get(c, [])
        import bisect
        hi_i = bisect.bisect_right(sdts, hi_dt)            # stops with start <= hi are allst[:hi_i]
        # a stop overlaps [lo, hi] when restart >= lo (or it is open). Closed stops here are short, so one that reaches
        # lo starts no earlier than lo - 2 days; scan from there. Open stops (restart None) are included too and are
        # ignored by every caller's running-time math, so the exact lower cutoff for them does not change any result.
        lo_i = bisect.bisect_left(sdts, lo_dt - timedelta(days=2))
        return [(sdt, rdt) for sdt, rdt in allst[lo_i:hi_i] if rdt is None or rdt >= lo_dt]
    try:
        rows = con.execute(
            "SELECT stop_time, restart_time FROM loom_stops WHERE loom_code = ? "
            "AND stop_time <= ? AND (restart_time IS NULL OR restart_time >= ?) ORDER BY stop_time",
            (code, hi_dt.isoformat(sep=" "), lo_dt.isoformat(sep=" "))).fetchall()
    except Exception:
        return []
    out = []
    for st, rt in rows:
        sdt = _dt(st)
        if sdt is not None:
            out.append((sdt, _dt(rt)))
    return out


def _stopped_sec(stops, lo_dt, hi_dt):
    """Seconds stopped within [lo, hi]. A stop with a NULL restart counts as 0 s (an open/unknown stop is not counted
    as downtime, per the verified method)."""
    tot = 0.0
    for sdt, rdt in stops:
        if rdt is None:
            continue
        tot += _overlap_sec(sdt, rdt, lo_dt, hi_dt)
    return tot


def _window_meters(con, code, win_start, win_end):
    """Scoreboard metres woven between two datetimes, counting only RUNNING time. For each loom_monitor shift that
    overlaps the window: metres-per-running-second = shift meters / (shift_sec - shift stopped sec); add
    (window running sec in this shift) x that rate. Returns metres or None when no shift overlaps."""
    if win_end <= win_start:
        return None
    ix = _idx(con)
    if ix is not None:                                     # memo: the same (loom, window) recurs across sub-rolls
        wk = (str(code), win_start, win_end)
        if wk in ix["win"]:
            return ix["win"][wk]
    lo_d = (win_start.date() - timedelta(days=1)).isoformat()
    hi_d = win_end.date().isoformat()
    rows = _monitor_rows(con, code, lo_d, hi_d)
    # the scoreboard can SPLIT one shift into several records (e.g. a PC restart). Aggregate meters + shift_sec per
    # (read_date, shift) first, so the shift's stops are counted ONCE against its own total time, not per split record.
    agg = {}
    for rd, shift, meters, shift_sec in rows:
        a = agg.setdefault((rd, shift), {"m": 0.0, "sec": 0.0, "has_sec": False})
        a["m"] += meters or 0
        if shift_sec is not None:
            a["sec"] += float(shift_sec)
            a["has_sec"] = True
    total, any_overlap = 0.0, False
    for (rd, shift), a in agg.items():
        iv = _shift_interval(rd, shift)
        if not iv:
            continue
        s0, s1 = iv
        if _overlap_sec(s0, s1, win_start, win_end) <= 0:
            continue
        any_overlap = True
        stops = _loom_stops(con, code, s0, s1)
        denom = (a["sec"] if a["has_sec"] else (s1 - s0).total_seconds()) - _stopped_sec(stops, s0, s1)
        if denom <= 0:
            continue
        rate = a["m"] / denom                              # metres per running second in this shift
        run_in_win = max(0.0, _overlap_sec(s0, s1, win_start, win_end)
                         - _stopped_sec(stops, max(s0, win_start), min(s1, win_end)))
        total += run_in_win * rate
    res = round(total, 1) if any_overlap else None
    if ix is not None:
        ix["win"][wk] = res
    return res


def _snap_cut(con, code, cut_dt, which):
    """Snap a cut to the loom stop (>= 60 s) whose START is within +/-10 min of it. which='start' -> the stop's RESTART
    (the window begins when weaving resumed after the previous cut); which='end' -> the stop's START (the window ends
    when the loom stopped for this cut). Returns a datetime, or None when no such stop is near."""
    lo_dt = cut_dt - timedelta(minutes=10)
    hi_dt = cut_dt + timedelta(minutes=10)
    ix = _idx(con)
    if ix is not None:
        rows = [(s, r) for s, r in ix["stops"].get(str(code), []) if lo_dt <= s <= hi_dt]
    else:
        lo = lo_dt.isoformat(sep=" ")
        hi = hi_dt.isoformat(sep=" ")
        try:
            rows = con.execute("SELECT stop_time, restart_time FROM loom_stops WHERE loom_code = ? AND stop_time >= ? "
                               "AND stop_time <= ?", (code, lo, hi)).fetchall()
        except Exception:
            return None
        rows = [(_dt(st), _dt(rt)) for st, rt in rows]
    best = None
    for sdt, rdt in rows:
        if sdt is None:
            continue
        dur = (rdt - sdt).total_seconds() if rdt else 0.0
        if dur < 60:
            continue
        gap = abs((sdt - cut_dt).total_seconds())
        if best is None or gap < best[0]:
            best = (gap, sdt, rdt)
    if not best:
        return None
    _gap, sdt, rdt = best
    return (rdt or sdt) if which == "start" else sdt


def _running_segments(con, code, lo_dt, hi_dt):
    """The RUNNING intervals (shift time minus stops) between lo_dt and hi_dt, oldest first, each as
    (seg_start, seg_end, rate) where rate = the shift's metres per running second. Used to walk the scoreboard
    forward and find where a target number of metres is reached (cut-time inference)."""
    if hi_dt <= lo_dt:
        return []
    ix = _idx(con)
    if ix is not None:                                     # memo: cut-time inference revisits the same loom windows
        sk = (str(code), lo_dt, hi_dt)
        if sk in ix["seg"]:
            return ix["seg"][sk]
    lo_d = (lo_dt.date() - timedelta(days=1)).isoformat()
    hi_d = hi_dt.date().isoformat()
    rows = _monitor_rows(con, code, lo_d, hi_d)
    agg = {}
    for rd, shift, meters, shift_sec in rows:
        a = agg.setdefault((rd, shift), {"m": 0.0, "sec": 0.0, "has_sec": False})
        a["m"] += meters or 0
        if shift_sec is not None:
            a["sec"] += float(shift_sec)
            a["has_sec"] = True
    segs = []
    for (rd, shift), a in sorted(agg.items()):
        iv = _shift_interval(rd, shift)
        if not iv:
            continue
        s0, s1 = iv
        lo = max(s0, lo_dt)
        hi = min(s1, hi_dt)
        if hi <= lo:
            continue
        stops = _loom_stops(con, code, s0, s1)
        denom = (a["sec"] if a["has_sec"] else (s1 - s0).total_seconds()) - _stopped_sec(stops, s0, s1)
        rate = (a["m"] / denom) if denom > 0 else 0.0
        # running sub-intervals of [lo, hi] = [lo, hi] minus the stops
        cuts = [(lo, hi)]
        for sdt, rdt in stops:
            if rdt is None:
                continue
            nxt = []
            for a0, a1 in cuts:
                if rdt <= a0 or sdt >= a1:                 # stop outside this piece
                    nxt.append((a0, a1)); continue
                if sdt > a0:
                    nxt.append((a0, min(sdt, a1)))
                if rdt < a1:
                    nxt.append((max(rdt, a0), a1))
            cuts = [(x, y) for x, y in nxt if y > x]
        for a0, a1 in cuts:
            segs.append((a0, a1, rate))
    segs.sort(key=lambda s: s[0])
    if ix is not None:
        ix["seg"][sk] = segs
    return segs


def _infer_cut_time(con, code, start_dt, target_m, hi_bound):
    """Item 17c: infer a cut time when a roll has no form/last-cut. From start_dt, accumulate the scoreboard RUNNING
    metres (the per-shift rate) until they reach target_m; snap the crossing to the nearest loom stop of 60-300 s
    within +/-60 min. Returns a datetime, or None (caller falls back to whole days)."""
    if not target_m or start_dt is None or hi_bound is None or hi_bound <= start_dt:
        return None
    acc, cross = 0.0, None
    for s0, s1, rate in _running_segments(con, code, start_dt, hi_bound):
        if rate <= 0:
            continue
        seg_m = (s1 - s0).total_seconds() * rate
        if acc + seg_m >= target_m:
            need_sec = (target_m - acc) / rate
            cross = s0 + timedelta(seconds=need_sec)
            break
        acc += seg_m
    if cross is None:
        return None
    # snap to the nearest 60-300 s stop whose start is within +/-60 min of the crossing
    lo_dt = cross - timedelta(minutes=60)
    hi_dt = cross + timedelta(minutes=60)
    ix = _idx(con)
    if ix is not None:
        rows = [(s, r) for s, r in ix["stops"].get(str(code), []) if lo_dt <= s <= hi_dt]
    else:
        lo = lo_dt.isoformat(sep=" ")
        hi = hi_dt.isoformat(sep=" ")
        try:
            rows = con.execute("SELECT stop_time, restart_time FROM loom_stops WHERE loom_code = ? AND stop_time >= ? "
                               "AND stop_time <= ?", (code, lo, hi)).fetchall()
        except Exception:
            rows = []
        rows = [(_dt(st), _dt(rt)) for st, rt in rows]
    best = None
    for sdt, rdt in rows:
        if sdt is None:
            continue
        dur = (rdt - sdt).total_seconds() if rdt else 0.0
        if dur < 60 or dur > 300:
            continue
        gap = abs((sdt - cross).total_seconds())
        if best is None or gap < best[0]:
            best = (gap, sdt)
    return best[1] if best else cross


def cut_to_cut_meters(con, code_map, loom_no, this_cut_dt, prev_cut_dt, day_from, day_to):
    """Scoreboard metres for one roll, counted from the PREVIOUS cut to THIS cut. Snaps each cut to the bracketing
    stop; counts only running time between them. Falls back to the whole-day sum (marked approximate) when a cut time
    is unknown. Returns (metres, window_label, approx)."""
    code = code_map.get(loom_no)
    if code is None:
        return None, None, False
    if this_cut_dt is None or prev_cut_dt is None:
        return _scoreboard_between(con, code_map, loom_no, day_from, day_to), "approx. window (no cut time)", True
    start = _snap_cut(con, code, prev_cut_dt, "start") or prev_cut_dt
    end = _snap_cut(con, code, this_cut_dt, "end") or this_cut_dt
    if end <= start:
        return _scoreboard_between(con, code_map, loom_no, day_from, day_to), "approx. window (no cut time)", True
    return _window_meters(con, code, start, end), f"{_dmy_dt(start)} → {_dmy_dt(end)}", False


# ---- roll assembly --------------------------------------------------------------------------

def _photo_cuts(readings, window, sides_cfg):
    """Item 17(a): forms read from the SAME photo with the same/adjacent cut time are ONE cut - one photo of one
    folding sheet cannot be two cuts. When such a group's side labels collide (e.g. all three panels read 'P.S'),
    relabel them to the distinct expected sides so the clustering keeps them as one roll; when the group's cut dates
    disagree (one side's date mis-read), move them all to the MAJORITY date (ties -> earliest). Only acts on a group of
    2..len(sides) forms whose times sit within `window` minutes - a wide single-side loom (one form per photo) and a
    photo holding genuinely separate cuts are left alone. Mutates the readings in place."""
    from collections import Counter
    groups = {}
    for r in readings:
        if r.get("hash"):
            groups.setdefault((r["loom"], r["hash"]), []).append(r)
    expected = [s for s in sides_cfg if s]
    for grp in groups.values():
        if len(grp) < 2 or len(grp) > max(2, len(expected)):
            continue
        if any(_is_single_side(r["side"]) for r in grp):     # wide single-side forms are each their own cut
            continue
        mins = [_mins(r["cut_time"]) for r in grp if _mins(r["cut_time"]) is not None]
        if mins and (max(mins) - min(mins)) > window:         # times too far apart -> not one cut
            continue
        dates = Counter(r["cut_date"] for r in grp if r["cut_date"])
        if len(dates) > 1:
            top = max(dates.values())
            md = min(d for d, c in dates.items() if c == top)
            for r in grp:
                if r["cut_date"] != md:
                    r["cut_date"] = md
                    r.setdefault("pinfo", set()).add("date_from_photo")
        # the LAST-CUT date, too, is one cut's single value: the immediately-preceding cut. Across the photo's forms
        # take the LATEST last-cut on or before this cut's date (the most recent prior cut), so one side's mis-read -
        # e.g. 12/12 read for 21/12, a digit swap that is implausibly far back - does not break the cut chain.
        cd = _d(grp[0]["cut_date"])
        lcs = {r["last_cut_date"]: r.get("last_cut_time") for r in grp if r.get("last_cut_date")}
        if len(lcs) > 1:
            before = [d for d in lcs if _d(d) is not None and (cd is None or _d(d) <= cd)]
            mlc = max(before) if before else max(lcs)
            mlt = lcs[mlc]
            for r in grp:
                if r.get("last_cut_date") != mlc:
                    r["last_cut_date"], r["last_cut_time"] = mlc, mlt
                    r.setdefault("pinfo", set()).add("date_from_photo")
        labels = [r["side"] for r in grp if r["side"]]
        if len(labels) != len(set(labels)) and expected:      # a side collision -> relabel to the distinct sides
            for i, r in enumerate(sorted(grp, key=lambda x: (x.get("id") or 0))):
                r["side"] = expected[i] if i < len(expected) else r["side"]
                r.setdefault("pinfo", set()).add("sides_from_photo")


def _canonical_cut(readings):
    """Item 17(#3): reconcile a loom's forms on ONE cut date across DIFFERENT photos.
    (1) AM/PM flip - when forms share the same clock H:MM but disagree on AM/PM (a mis-read tick), take the majority
        meridiem (e.g. one '2:50 AM' among three '2:50 PM' becomes PM).
    (2) duplicate photo - drop a form that repeats another's (side, metres); the same panel photographed twice would
        otherwise split the cut into two rolls. Mutates cut times in place; returns the kept readings."""
    from collections import defaultdict, Counter
    byld = defaultdict(list)
    for r in readings:
        if r.get("cut_date"):
            byld[(r["loom"], r["cut_date"])].append(r)
    for grp in byld.values():
        clock = defaultdict(list)                       # forms sharing a 12-hour clock position (H:MM mod 12h)
        for r in grp:
            mm = _mins(r["cut_time"])
            ct = (r.get("cut_time") or "").upper()
            if mm is not None and ("AM" in ct or "PM" in ct):
                clock[mm % 720].append(r)
        for forms in clock.values():
            ap = Counter("PM" if _mins(r["cut_time"]) >= 720 else "AM" for r in forms)
            if len(ap) > 1:
                maj = ap.most_common(1)[0][0]
                for r in forms:
                    cur = "PM" if _mins(r["cut_time"]) >= 720 else "AM"
                    if cur != maj:
                        r["cut_time"] = re.sub(r"(?i)\b(am|pm)\b", maj, r["cut_time"])
                        r.setdefault("pinfo", set()).add("time_from_photo")
        seen = set()                                    # (2) drop a duplicate panel photographed twice
        for r in sorted(grp, key=lambda x: (x.get("id") or 0)):
            key = (r["side"], round(r["forms_total_m"] or 0, 1))
            if r["side"] and r.get("forms_total_m") is not None and key in seen:
                r["_drop"] = True
            else:
                seen.add(key)
    return [r for r in readings if not r.get("_drop")]


def _readings(con, start):
    """The per-form OCR readings that carry a loom and a cut date, newest first. One photo can yield several."""
    rows = []
    try:
        cur = con.execute(
            "SELECT id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, last_cut_date, last_cut_time, "
            "written_total, rejection, forms_total_m, pieces_json, written_fresh FROM folding_readings "
            "WHERE loom IS NOT NULL AND cut_date IS NOT NULL AND COALESCE(date_bad, 0) = 0 "   # flagged dates -> review queue
            "AND COALESCE(voided, 0) = 0 "                 # item 16: a form the owner marked a duplicate is excluded
            "ORDER BY cut_date, loom, cut_time")
        for r in cur:
            d = _d(r[4])
            if start and d and d < start:
                continue
            rows.append({"id": r[0], "hash": r[1], "form_ix": r[2], "loom": _loom_no(r[3]), "cut_date": str(r[4])[:10],
                         "cut_time": r[5], "side": _side(r[6]), "quality": r[7], "last_cut_date": r[8],
                         "last_cut_time": r[9], "written_total": r[10], "rejection": r[11],
                         "forms_total_m": r[12], "pieces_json": r[13], "written_fresh": r[14]})
    except Exception:
        pass
    return [r for r in rows if r["loom"] is not None]


def date_review(con, cfg):
    """The 0.25.6 date-review queue: forms whose cut date was unreadable or outside the photo's arrival window
    (date_bad=1). These are kept OUT of the roll counts; the owner sees them as a short list (loom, date, metres) and
    there is no per-form push - only a count in the summary. Newest first. Dates are ISO here; the UI shows dd/mm/yyyy
    (an unreadable date is None/'')."""
    out = []
    try:
        # Every non-voided reading the rolls EXCLUDE needs a person — the rolls require loom NOT NULL AND cut_date NOT
        # NULL AND date_bad=0, so the complement (a bad/out-of-window date, a missing date, or an unreadable loom) must
        # all show here, each with its reason, or it hides behind a count (0.25.15 review gap).
        cur = con.execute(
            "SELECT r.id, r.loom, r.cut_date, r.forms_total_m, r.pieces_json, r.photo_hash, r.side, "
            "COALESCE(r.date_bad, 0), COALESCE(p.captured_at, p.fetched_at) "
            "FROM folding_readings r LEFT JOIN folding_photos p ON p.hash = r.photo_hash "
            "WHERE COALESCE(r.voided, 0) = 0 "
            "AND (COALESCE(r.date_bad, 0) = 1 OR r.cut_date IS NULL OR r.loom IS NULL) "
            "ORDER BY COALESCE(r.cut_date,''), r.loom")
        for rid, loom, cut_date, ft, pj, ph, side, date_bad, arrival in cur:
            metres = ft
            if metres is None:
                try:
                    metres = parse.pieces_total(json.loads(pj or "[]"), int(cfg["folding"].get("fraction_base", 16) or 16))
                except Exception:
                    metres = None
            if loom is None:
                reason = "loom unreadable"
            elif cut_date is None:
                reason = "date unreadable" if date_bad else "date missing"
            else:
                reason = "date out of window"
            out.append({"id": rid, "loom": _loom_no(loom), "cut_date": (str(cut_date)[:10] if cut_date else None),
                        "metres": round(metres, 2) if metres is not None else None, "reason": reason,
                        "photo_hash": ph, "side": _side(side), "arrival": (str(arrival)[:10] if arrival else None)})
    except Exception:
        pass
    out.sort(key=lambda r: (r["cut_date"] or ""), reverse=True)
    return out


_ASM_CACHE = {}        # (data version, cfg fingerprint, as_of) -> assembled rolls ; changes only on a sync


def _asm_cfg_fp(cfg):
    import json
    def sect(name):
        try:
            s = cfg[name]
            return dict(s) if hasattr(s, "items") else s
        except Exception:
            return None
    try:
        return json.dumps([sect("folding"), sect("prodcheck"), sect("prodverify")], sort_keys=True, default=str)
    except Exception:
        return None


def assemble(con, cfg, as_of=None):
    """Group the readings into rolls and reconcile each against the ERP and scoreboard. Returns a list of roll dicts
    (not yet persisted) - the testable core. Pairing, the 7 checks and the status all happen here. Memoised per data
    version (it changes only on a sync); a deep copy is returned so a caller can't corrupt the cache."""
    import copy as _copy
    ver = _scb_data_ver(con)
    fp = _asm_cfg_fp(cfg)
    key = (ver, fp, str(as_of))
    if ver is not None and fp is not None and key in _ASM_CACHE:
        return _copy.deepcopy(_ASM_CACHE[key])
    with scb_index(con):                                   # 0.25.9: load stops+monitor once (nested call reuses it)
        res = _assemble(con, cfg, as_of)
    if ver is not None and fp is not None:
        _ASM_CACHE[key] = res
        if len(_ASM_CACHE) > 12:
            _ASM_CACHE.pop(next(iter(_ASM_CACHE)))
        return _copy.deepcopy(res)
    return res


def _assemble(con, cfg, as_of=None):
    as_of = as_of or date.today()
    g = cfg["folding"]
    base = int(g.get("fraction_base", 16) or 16)
    window = int(g.get("form_window_min", 60) or 60)
    erp_tol = _f(g, "erp_tol_m", 2.0)
    total_tol = _f(g, "total_tol_m", 1.0)
    sum_exact = _f(g, "sum_exact_tol_m", 0.01)
    sum_minor = _f(g, "sum_minor_m", 2.0)
    unread_hi = _f(g, "total_unread_hi", 3.0)
    unread_lo = _f(g, "total_unread_lo", 0.5)
    absurd_m = _f(g, "total_absurd_m", 100000.0)
    sb_tol = _f(g, "scoreboard_tol_pct", 5.0)
    miss_pct = _f(g, "missing_roll_pct", 120.0)
    med_n = int(g.get("median_window", 5) or 5)
    wait_h = _f(g, "wait_hours", 3.0)
    before = int(g.get("pair_days_before", 1) or 1)
    after = int(g.get("pair_days_after", 2) or 2)
    start = _d(g.get("start_date"))
    sides_cfg = [_side(s) for s in (g.get("sides") or ["P.S", "TK", "R.S"])]

    readings = _readings(con, start)
    _photo_cuts(readings, window, sides_cfg)     # item 17(a): same-photo side-collision -> one cut
    readings = _canonical_cut(readings)          # item 17(#3): AM/PM flip + drop a duplicate photo of one cut
    erp, erp_meta = _erp_rolls(con)
    code_map = _loom_code_map(con)

    # cluster each loom's readings into rolls: all forms of one loom on one cut date are ONE roll, UNLESS a side
    # repeats (two P.S forms = a second cut). Order by time only to split on the repeat; a form with no side (a wide
    # single-side loom) counts as its own side marker, so two of them on a day are two rolls. hh:mm written with the
    # wrong AM/PM tick still lands in the same roll, because the split is by side, not by a time window.
    by_loom = {}
    for r in readings:
        by_loom.setdefault(r["loom"], []).append(r)
    rolls = []
    for loom, rs in by_loom.items():
        rs.sort(key=lambda x: (x["cut_date"], _sortmin(x["cut_time"])))
        bydate = {}
        for r in rs:
            bydate.setdefault(r["cut_date"], []).append(r)
        expected = len([s for s in sides_cfg if s]) or 1
        for cut_date, items in bydate.items():
            # on a MULTI-panel loom the side labels are often blank or mis-read, so split cuts by TIME, not by the side
            # label: forms within `window` minutes are the distinct sides of ONE cut (up to the expected side count);
            # a form outside the window is the next cut. On a single-side (wide) loom keep the label split - each form
            # is its own cut. bwidth comes from the ERP roll for this loom-date when present.
            bw = ((erp_meta.get((loom, cut_date)) or {}).get("bwidth") or 1)
            multi = expected > 1 and bw >= expected
            groups, cur = [], None
            for r in items:
                mark = r["side"] or "_single"
                tmin = _mins(r["cut_time"])
                if multi:
                    far = cur is not None and cur["anchor"] is not None and tmin is not None and abs(tmin - cur["anchor"]) > window
                    start_new = cur is None or len(cur["items"]) >= expected or far
                else:
                    start_new = cur is None or mark in cur["sides"]
                if start_new:
                    cur = {"cut_date": cut_date, "anchor": tmin, "items": [], "sides": set()}
                    groups.append(cur)
                cur["items"].append(r)
                cur["sides"].add(mark)
                if cur["anchor"] is None:
                    cur["anchor"] = tmin
            for k, cl in enumerate(groups):
                rb = _build_roll(con, loom, cl, erp, erp_meta, code_map, base, total_tol,
                                 sum_exact, sum_minor, unread_hi, unread_lo, absurd_m)
                if k:                                    # a second cut on the same loom-date (same/blank time) must not
                    rb["roll_id"] += "|%d" % k           # collide with the first on roll_id (UNIQUE)
                rolls.append(rb)

    # merge split partial rolls (one form's date written differently) before pairing, so the whole cut reaches its ERP.
    rolls = _merge_partials(rolls, erp, erp_tol, sides_cfg)

    # per-loom cross-roll work: previous cut, pairing to ERP, scoreboard window, median, the remaining checks.
    rolls.sort(key=lambda x: (x["loom"], x["cut_date"], x["anchor_min"] if x["anchor_min"] is not None else -1))
    rolls = _pair_and_check(con, rolls, erp, code_map, as_of, g, erp_tol, sb_tol, miss_pct, med_n, wait_h, before, after, sides_cfg)
    _match_mixed_up(rolls, erp, _f(g, "mixed_up_tol_pct", 3.0), int(g.get("pair_days_before", 1) or 1),
                    int(g.get("pair_days_after", 2) or 2), as_of, _f(g, "missing_form_hours", 24.0))
    return rolls


def _match_mixed_up(rolls, erp, tol_pct, before, after, as_of=None, missing_form_hours=24.0):
    """Item 17(e): a form whose loom number was mis-written lands as an orphan (no ERP roll on the loom it claims).
    Match such an orphan to ANOTHER loom's UNPAIRED ERP roll within +/-before/after days whose total is within tol_pct
    of the form - the form almost certainly belongs there. The orphan is moved to that loom and roll (info
    'moved from loom X — check'); orphans that match nothing are left with info 'unmatched_form' for the review list.
    Only annotates (no re-windowing) - the metres match is the evidence and the owner confirms."""
    paired = set()                                            # (loom, date, sr) ERP rolls already taken by a form
    orphans = []
    for r in rolls:
        if r.get("erp_date") is not None and r.get("erp_total_m") is not None:
            paired.add((r["loom"], str(r["erp_date"])[:10], r.get("erp_sr") or 0))
        elif r.get("forms_total_m"):                          # a form roll with no ERP of its own
            orphans.append(r)
    if not orphans:
        return
    free, loom_max_erp, mill_max_erp = [], {}, None          # unpaired ERP rolls + the keyed-so-far ERP dates
    for loom, erps in erp.items():
        for e in erps:
            ed = _d(e["date"])
            if ed is not None:
                loom_max_erp[loom] = max(loom_max_erp.get(loom) or ed, ed)
                mill_max_erp = max(mill_max_erp or ed, ed)
            if (loom, str(e["date"])[:10], e.get("sr") or 0) not in paired:
                free.append((loom, e))
    as_of_d = _d(as_of)

    def erp_had_a_chance(loom, rd):
        # the ERP has had a chance to book this cut when the loom's own ERP is already keyed past it, OR the cut is
        # well past the wait (missing_form_hours + a day) AND the mill has keyed ANY ERP after the cut. Until then the
        # form is simply waiting for its ERP entry - not 'unmatched'.
        lm = loom_max_erp.get(loom)
        if lm is not None and (lm - rd).days > 1:
            return True
        old = as_of_d is not None and (as_of_d - rd).days * 24 >= (missing_form_hours + 24)
        return bool(old and mill_max_erp is not None and mill_max_erp > rd)
    for r in sorted(orphans, key=lambda x: -(x["forms_total_m"] or 0)):
        rd, ft = _d(r["cut_date"]), r["forms_total_m"] or 0
        best = None
        for loom, e in free:
            if loom == r["loom"]:                             # a mixed-up form belongs to a DIFFERENT loom
                continue
            ed, et = _d(e["date"]), e.get("total") or 0
            if rd is None or ed is None or not et:
                continue
            dd = (ed - rd).days
            if dd < -before or dd > after:
                continue
            gap = abs(ft - et)
            if gap <= tol_pct / 100.0 * et and (best is None or gap < best[0]):
                best = (gap, loom, e)
        if best is None:
            if rd is not None and erp_had_a_chance(r["loom"], rd) and "unmatched_form" not in r.setdefault("info", []):
                r["info"].append("unmatched_form")            # else: still waiting for its ERP entry -> no tag
            continue
        _gap, loom, e = best
        r["moved_from_loom"] = r["loom"]                      # remember the mis-written loom
        r["loom"], r["erp_total_m"], r["erp_date"], r["erp_sr"] = loom, round(e["total"], 1), e["date"], e.get("sr") or 0
        r["flags"] = [f for f in (r.get("flags") or []) if f != "no_erp"]
        if "moved_loom" not in r.setdefault("info", []):
            r["info"].append("moved_loom")
        r["status"] = "accepted"
        paired.add((loom, str(e["date"])[:10], e.get("sr") or 0))
        free = [(lm, ee) for lm, ee in free if ee is not e]


def _merge_partials(rolls, erp, erp_tol, sides_cfg, span=2):
    """A roll can be split when one form of a cut carries a different cut date (mis-written or mis-read). Merge two
    partial rolls of one loom within +/-`span` days whose sides are DISJOINT, whose union fits the expected sides, and
    whose combined forms total lands within erp_tol of ONE ERP roll for that loom. The merge is owner INFO
    ('date_differs'), never a problem - the fabric and the ERP agree, only a date on a form was off."""
    from collections import defaultdict
    expected = len(sides_cfg)
    byloom = defaultdict(list)
    for r in rolls:
        byloom[r["loom"]].append(r)
    dropped = set()
    for loom, rs in byloom.items():
        erp_totals = [e["total"] for e in erp.get(loom, [])]
        # a partial roll: a non-empty, strict subset of the expected sides (so single-side wide looms never merge here)
        parts = [r for r in rs if r is not None and 0 < len(set(r["sides_present"])) < expected and id(r) not in dropped]
        parts.sort(key=lambda r: (r["cut_date"], -len(r["sides_present"])))
        for a in parts:
            if id(a) in dropped:
                continue
            da = _d(a["cut_date"])
            for b in parts:
                if b is a or id(b) in dropped or id(a) in dropped:
                    continue
                db = _d(b["cut_date"])
                if da is None or db is None or abs((da - db).days) > span:
                    continue
                sa, sb = set(a["sides_present"]), set(b["sides_present"])
                if sa & sb or len(sa | sb) > expected:                 # sides must be disjoint and fit one roll
                    continue
                combined = round((a["forms_total_m"] or 0) + (b["forms_total_m"] or 0), 1)
                if not any(abs(combined - t) <= erp_tol for t in erp_totals):
                    continue
                # keep `a` (it sorts first: earlier date, more sides) and fold `b` into it
                a["pieces"] = (a["pieces"] or []) + (b["pieces"] or [])
                a["forms_total_m"] = combined
                a["side_m"] = {**(a.get("side_m") or {}), **(b.get("side_m") or {})}
                a["sides_present"] = sorted(sa | sb)
                a["n_forms"] = a.get("n_forms", 0) + b.get("n_forms", 0)
                a["sum_problems"] = sorted(set(a.get("sum_problems") or []) | set(b.get("sum_problems") or []))
                a["sum_infos"] = sorted(set(a.get("sum_infos") or []) | set(b.get("sum_infos") or []))
                a["single_side"] = a.get("single_side") or b.get("single_side")
                a.setdefault("info", []).append("date_differs")
                dropped.add(id(b))
    return [r for r in rolls if id(r) not in dropped]


def _side_sum_check(it, plist, ps, base, exact_tol, minor_m, unread_hi, unread_lo, absurd_m=100000.0):
    """Classify ONE form-side's pieces against its TOTAL box (0.25.4 smarter check). `ps` is the pieces sum.
    Returns (problems, infos) - lists of flag names. A side passes clean when the pieces equal the TOTAL box (or
    FRESH+REJECTION when only the TOTAL was misread). A garbage TOTAL box is treated as unread (info, not a problem);
    a small gap is a minor note; a real gap is the owner problem 'form_sum'. An unparseable piece length is the
    separate owner problem 'piece_unreadable'."""
    problems, infos = [], []
    # a non-empty piece length that will not parse = an unreadable piece (owner problem, independent of the sum)
    if any((p or {}).get("length") not in (None, "")
           and parse.piece_length((p or {}).get("length"), base) is None for p in (plist or [])):
        problems.append("piece_unreadable")
    wt = parse.total_length(it.get("written_total"), base)
    wf = parse.total_length(it.get("written_fresh"), base)
    rj = parse.total_length(it.get("rejection"), base)
    fresh_rej = (wf + (rj or 0.0)) if wf is not None else None
    # is the TOTAL box unusable? it will not parse, it is absurdly large on its own (a 10-digit misread), or it is
    # wildly off the pieces sum (a slipped/garbage digit: more than unread_hi x, or under unread_lo x, the pieces)
    total_unread = (wt is None or wt > absurd_m or (ps and (wt > unread_hi * ps or wt < unread_lo * ps)))
    if wt is not None and not total_unread and abs(ps - wt) <= exact_tol:
        return problems, infos                           # clean: pieces == TOTAL box
    if fresh_rej is not None and abs(ps - fresh_rej) <= exact_tol:
        infos.append("total_unread" if total_unread else "total_misread")   # only the TOTAL box was wrong
        return problems, infos
    if total_unread and fresh_rej is None:
        infos.append("total_unread")                     # no usable sum check for this side (info, not a problem)
        return problems, infos
    ref = fresh_rej if (total_unread and fresh_rej is not None) else wt
    if total_unread and fresh_rej is not None:
        infos.append("total_unread")
    if ref is not None:
        diff = abs(ps - ref)
        (infos if diff <= minor_m else problems).append("form_sum_minor" if diff <= minor_m else "form_sum")
    return problems, infos


def _build_roll(con, loom, cl, erp, erp_meta, code_map, base, total_tol,
                exact_tol=0.01, minor_m=2.0, unread_hi=3.0, unread_lo=0.5, absurd_m=100000.0):
    items = cl["items"]
    forms_total = 0.0
    pieces = []
    sides_present = []
    sum_problems, sum_infos = set(), set()
    side_m = {}
    quality = None
    single_side = False
    for it in items:
        try:
            plist = json.loads(it["pieces_json"] or "[]")
        except (ValueError, TypeError):
            plist = []
        ft = it["forms_total_m"]
        if ft is None:
            ft = parse.pieces_total(plist, base)
        forms_total += (ft or 0)
        # check 1 (0.25.4): this form's pieces vs its TOTAL box, with FRESH+REJECTION fallback and garbage handling
        probs, infos = _side_sum_check(it, plist, parse.pieces_total(plist, base),
                                       base, exact_tol, minor_m, unread_hi, unread_lo, absurd_m)
        sum_problems.update(probs)
        sum_infos.update(infos)
        sum_infos.update(it.get("pinfo") or [])              # item 17(a): photo-cut normalisation notes
        # a "SINGLE SIDE" form covers the whole cut on its own - it is not one of the P.S/TK/R.S panels, so it must
        # not count as a side nor leave the others "missing" (that would wrongly estimate a panel and mis-total).
        if _is_single_side(it["side"]):
            single_side = True
        elif it["side"]:
            sides_present.append(it["side"])
            if ft is not None:
                side_m[it["side"]] = round((side_m.get(it["side"], 0) or 0) + ft, 1)   # metres per side (for estimating a missing one)
        quality = quality or it["quality"]
        for i, p in enumerate(plist):
            pieces.append({"side": it["side"], "seq": i + 1, "length_m": parse.piece_length((p or {}).get("length"), base),
                           "grade": (p or {}).get("grade"), "rejected": 1 if parse.is_rejected(p) else 0,
                           "photo_hash": it["hash"], "quality": it["quality"]})
    anchor = cl["anchor"]
    cut_time = next((it["cut_time"] for it in items if it["cut_time"]), None)
    last_cut = next((it["last_cut_date"] for it in items if it["last_cut_date"]), None)
    last_cut_time = next((it["last_cut_time"] for it in items if it.get("last_cut_time")), None)
    roll_id = "%s|%s|%s" % (loom, cl["cut_date"], anchor if anchor is not None else "d")
    km = {(loom, cl["cut_date"])}
    meta = erp_meta.get((loom, cl["cut_date"]), {})
    return {"roll_id": roll_id, "loom": loom, "cut_date": cl["cut_date"], "cut_time": cut_time, "anchor_min": anchor,
            "quality": quality or meta.get("quality"), "forms_total_m": round(forms_total, 1), "pieces": pieces,
            "sides_present": sorted(set(sides_present)), "side_m": side_m,
            "last_cut_date": (str(last_cut)[:10] if last_cut else None), "last_cut_time": last_cut_time,
            "bwidth_expected": meta.get("bwidth"), "single_side": single_side,
            "sum_problems": sorted(sum_problems), "sum_infos": sorted(sum_infos), "n_forms": len(items),
            "flags": [], "info": [], "estimated_sides": {}, "est_total_m": None,
            "erp_total_m": None, "erp_date": None, "erp_sr": None, "scoreboard_m": None, "scoreboard_window": None,
            "prev_cut_date": None, "verdict": None, "status": "pending"}


def _pair_and_check(con, rolls, erp, code_map, as_of, g, erp_tol, sb_tol, miss_pct, med_n, wait_h, before, after, sides_cfg):
    # per loom: pair rolls to ERP rolls within [-before, +after] days by closest total first, then by nearest date;
    # set the previous cut; scoreboard window; then the remaining checks.
    from collections import defaultdict
    byloom = defaultdict(list)
    for r in rolls:
        byloom[r["loom"]].append(r)
    merged_ids = set()                      # item 17(b): orphan cuts folded into a later ERP roll (dropped from output)
    for loom, rs in byloom.items():
        rs.sort(key=lambda x: (x["cut_date"], _sortmin(x["cut_time"])))
        erp_list = [dict(e, used=False) for e in erp.get(loom, [])]   # the loom's A+B-paired ERP rolls
        med = _median([e for e in (x["forms_total_m"] for x in rs[-med_n:]) if e], )

        # ---- pairing: all in-window (roll, ERP) candidates, then greedy by total, then by date ----
        cand = []   # (roll_index, erp_index, days_apart, total_diff)
        for ri, r in enumerate(rs):
            rd = _d(r["cut_date"])
            if rd is None:
                continue
            for ei, e in enumerate(erp_list):
                edd = _d(e["date"])
                if edd is None:
                    continue
                delta = (edd - rd).days
                if delta < -before or delta > after:
                    continue
                cand.append((ri, ei, abs(delta), abs((e["total"] or 0) - (r["forms_total_m"] or 0))))
        roll_erp = {}       # roll_index -> erp_index
        used_erp = set()
        used_roll = set()
        # pass 1 (METRES first): pair a form roll to the ERP sub-roll whose total matches within the tolerance - the
        # larger of erp_tol_m and 2% of the ERP total. A SAME-DATE match (the form is dated on the ERP roll's day) is
        # locked before any cross-date one, so when two ERP rolls share a total a form claims the roll of its own date
        # rather than a neighbour's - then smallest gap first. This still catches a form mis-dated by a day or two
        # (e.g. loom 5's 133.75 form mis-dated to 17/12 is ERP 18/12's 133) once the same-date rolls are placed.
        for ri, ei, dd, td in sorted(cand, key=lambda c: (c[2] != 0, c[3], c[2], c[0])):
            if ri in used_roll or ei in used_erp:
                continue
            etol = max(erp_tol, 0.02 * abs(erp_list[ei]["total"] or 0))
            if td <= etol:
                roll_erp[ri] = ei
                used_roll.add(ri)
                used_erp.add(ei)
        # pass 2 (the CUT CHAIN): a form whose LAST CUT is roll k's cut belongs to the NEXT ERP sub-roll (k+1). ERP
        # entries are usually keyed the morning after the cut, so match an ERP roll dated on the last-cut date OR the
        # day after. This pairs by the roll sequence, not the nearest date - loom 3's 18/12 form (last cut 16/12)
        # belongs to ERP 19/12, not the nearer ERP 17/12 (which is itself the un-formed 16/12 cut).
        erp_order = sorted(range(len(erp_list)), key=lambda i: (str(erp_list[i]["date"])[:10], erp_list[i].get("sr") or 0))
        pos = {ei: p for p, ei in enumerate(erp_order)}
        for ri in sorted((i for i in range(len(rs)) if i not in used_roll), key=lambda i: rs[i]["cut_date"]):
            lc = _d(rs[ri].get("last_cut_date"))
            if lc is None:
                continue
            # the chain anchor k is the LAST ERP sub-roll dated on the last-cut date (or the day after, ERP keyed the
            # morning after) - when a day holds two cuts, the last-cut refers to the LATER sub-roll, so this form
            # belongs to the one after THAT. If k is the latest ERP roll of all, there is no k+1 yet -> leave unpaired.
            ks = [ei for ei in erp_order if _d(erp_list[ei]["date"]) is not None
                  and 0 <= (_d(erp_list[ei]["date"]) - lc).days <= 1]
            if not ks:
                continue
            k = ks[-1]
            nxt = next((erp_order[p] for p in range(pos[k] + 1, len(erp_order)) if erp_order[p] not in used_erp), None)
            if nxt is None:
                continue
            delta = (_d(erp_list[nxt]["date"]) - _d(rs[ri]["cut_date"])).days
            if delta < -before or delta > after:
                continue
            roll_erp[ri] = nxt
            used_roll.add(ri)
            used_erp.add(nxt)
        # pass 3: any leftover paired to the nearest-date unused ERP (then smallest total gap), within a day of the cut.
        for ri, ei, dd, td in sorted(cand, key=lambda c: (c[2], c[3], c[0])):
            if ri in used_roll or ei in used_erp or dd > 1:
                continue
            roll_erp[ri] = ei
            used_roll.add(ri)
            used_erp.add(ei)

        # item 17(b): a form cut left UNPAIRED after both passes (no ERP roll of its own within the window) is an
        # intermediate cut the ERP booked together with a later roll. Fold it into the NEXT paired roll of this loom
        # (info 'two_cuts_one_erp') so it is not an owner-visible 'no_erp' problem and does not anchor the next roll's
        # window on an intermediate, non-ERP cut. A cut with no later paired roll is left alone (it waits for the ERP).
        order = sorted(range(len(rs)), key=lambda i: (rs[i]["cut_date"],
                                                      rs[i]["anchor_min"] if rs[i]["anchor_min"] is not None else -1))
        drop = set()
        for oi in order:
            if oi in roll_erp or oi in drop:
                continue
            od = _d(rs[oi]["cut_date"])
            tgt = next((ti for ti in order if ti in roll_erp and ti not in drop
                        and od is not None and _d(rs[ti]["cut_date"]) is not None
                        and _d(rs[ti]["cut_date"]) > od), None)
            if tgt is None:
                continue
            t = rs[tgt]
            t["forms_total_m"] = round((t["forms_total_m"] or 0) + (rs[oi]["forms_total_m"] or 0), 1)
            t["merged_m"] = round((t.get("merged_m") or 0) + (rs[oi]["forms_total_m"] or 0), 1)
            t["pieces"] = (t.get("pieces") or []) + (rs[oi].get("pieces") or [])
            if "two_cuts_one_erp" not in t.setdefault("info", []):
                t["info"].append("two_cuts_one_erp")
            merged_ids.add(rs[oi]["roll_id"])
            drop.add(oi)
        if drop:
            keep = [i for i in range(len(rs)) if i not in drop]
            remap = {old: new for new, old in enumerate(keep)}
            rs = [rs[i] for i in keep]
            roll_erp = {remap[old]: ei for old, ei in roll_erp.items() if old in remap}

        form_by_erp = {ei: ri for ri, ei in roll_erp.items()}      # which form roll is paired to each ERP roll
        inferred_cut = {}                                          # item 17c cache: ERP index -> inferred cut dt

        # item 17(A): a day can hold two ERP sub-rolls whose sr_no order is NOT their cut order. Order the ERP rolls by
        # their resolved CUT TIME (the paired form's cut, else the ERP date), so each roll's "previous cut" is the one
        # actually before it in time - loom 29's 16/12 09:03 sub-roll follows the 15/12 11:45 one even with a lower sr.
        def _erp_tkey(ei):
            fr = rs[form_by_erp[ei]] if ei in form_by_erp else None
            if fr and fr.get("cut_time"):
                dt = _cut_dt(fr.get("cut_date") or erp_list[ei]["date"], fr["cut_time"])
                if dt:
                    return dt
            d = _d((fr.get("cut_date") if fr else None) or erp_list[ei]["date"])
            return datetime(d.year, d.month, d.day) if d else datetime.max
        time_order = sorted(range(len(erp_list)), key=lambda ei: (_erp_tkey(ei), erp_list[ei].get("sr") or 0))
        tprev = {ei: (time_order[p - 1] if p > 0 else None) for p, ei in enumerate(time_order)}
        tnext = {ei: (time_order[p + 1] if p + 1 < len(time_order) else None) for p, ei in enumerate(time_order)}

        def _erp_cut(k, infer=False):
            """The cut datetime of ERP roll erp_list[k], resolved in order: (a) its own paired form's cut time; (b) the
            NEXT ERP roll's form 'last cut' when that date = this ERP roll's date; (c) item 17c inference (only when
            infer=True) from the PREVIOUS cut + this roll's ERP metres; else None (whole-day fallback). An inferred cut
            is cached so the next roll reuses it as its previous cut."""
            if k is None or k < 0 or k >= len(erp_list):
                return None
            if k in inferred_cut:
                return inferred_cut[k]
            fr = rs[form_by_erp[k]] if k in form_by_erp else None
            # (b) the chain candidate: the NEXT ERP roll's form 'last cut', when dated on this ERP roll's date or the
            # day before (the ERP entry is usually keyed the morning after the cut). Computed up front so it can win
            # over a wildly-off own form below.
            b_dt = None
            nk = form_by_erp.get(tnext.get(k))
            if nk is not None:
                nf = rs[nk]
                lc, ed = _d(nf.get("last_cut_date")), _d(erp_list[k]["date"])
                if lc is not None and ed is not None and 0 <= (ed - lc).days <= 1:
                    b_dt = _cut_dt(nf.get("last_cut_date"), nf.get("last_cut_time"))
            # (a) the roll's own paired form supplies the cut time. When its metres are within 20% of the ERP roll it is
            # trusted outright. When they are wildly off (a mis-read/mis-paired total, e.g. loom 9's 514 vs ERP 301) the
            # time is suspect: if the chain (b) points to a cut more than 6 h away it wins; otherwise the own time is
            # trusted only if it SNAPS to a real stop (a misread total does not make the TIME wrong - loom 35's 12:20
            # snaps), else it is held as a last resort behind (b)/(c).
            a_dt = None
            if fr and fr.get("cut_time"):
                dt = _cut_dt(fr.get("cut_date") or erp_list[k]["date"], fr["cut_time"])
                if dt:
                    et, ft = erp_list[k].get("total") or 0, fr.get("forms_total_m")
                    if et and ft is not None and abs(ft - et) > 0.20 * abs(et):
                        if b_dt is not None and abs((b_dt - dt).total_seconds()) > 6 * 3600:
                            return b_dt
                        if _snap_cut(con, code_map.get(loom), dt, "end"):
                            return dt
                        a_dt = dt
                    else:
                        return dt
            if b_dt is not None:                                   # (b) the chain cut
                return b_dt
            if infer and tprev.get(k) is not None:                 # (c) infer from the previous cut + this ERP metres
                code = code_map.get(loom)
                prev = _erp_cut(tprev.get(k), infer=True)
                hi_bound = datetime.combine(_d(erp_list[k]["date"]), datetime.min.time()) + timedelta(hours=30)
                dt = _infer_cut_time(con, code, prev, erp_list[k].get("total"), hi_bound) if (code and prev) else None
                if dt:
                    inferred_cut[k] = dt
                    return dt
            return a_dt                                            # the wildly-off form's time, only if nothing better

        for i, r in enumerate(rs):
            rd = _d(r["cut_date"])
            prev = rs[i - 1] if i > 0 else None
            r["prev_cut_date"] = prev["cut_date"] if prev else None
            ei = roll_erp.get(i)
            if ei is not None:
                e = erp_list[ei]
                r["erp_total_m"] = round(e["total"], 1)
                r["erp_date"] = e["date"]
                r["erp_sr"] = e.get("sr") or 0          # which ERP sub-roll of the day (a day can hold two cuts)
                if e.get("bwidth"):
                    r["bwidth_expected"] = e["bwidth"]
            # scoreboard window ANCHORED ON ERP ROLLS (item 17): start = the cut of the PREVIOUS ERP roll of this loom,
            # end = this roll's cut. The first ERP roll of the loom has no previous cut -> NULL. A form roll not paired
            # to any ERP roll keeps NULL (it is not an ERP roll).
            prev_ei = tprev.get(ei) if ei is not None else None
            if ei is None or prev_ei is None:
                r["scoreboard_m"], r["scoreboard_window"] = None, None
            else:
                this_dt = _erp_cut(ei, infer=True)
                prev_dt = _erp_cut(prev_ei, infer=True)
                day_from = _d(erp_list[prev_ei]["date"])
                m, win, _approx = cut_to_cut_meters(con, code_map, loom, this_dt, prev_dt, day_from, rd)
                # a DEGENERATE window: this cut coincides with the previous one (two cuts booked a few minutes apart, so
                # one roll's real window landed on its sibling). Its scoreboard span is ~0, which is not this roll's
                # production - drop it to None so the roll-check reconciles it with the sibling that carries the window.
                if this_dt is not None and prev_dt is not None and 0 <= (this_dt - prev_dt).total_seconds() < 600:
                    m = None
                    r["window_degenerate"] = True          # cut coincides with the previous -> reconcile with the sibling
                if win and this_dt is not None and ei in inferred_cut:
                    win = win + " (inferred cut)"          # mark a window whose end we had to infer
                r["scoreboard_m"], r["scoreboard_window"] = m, win
            _run_checks(r, g, erp_tol, sb_tol, miss_pct, med, wait_h, as_of, sides_cfg)
        _scoreboard_pass(rs, sb_tol)
        # item 17: forms are evidence, the ERP-vs-scoreboard verdict decides. Only runs where a scoreboard window
        # exists; a roll with no scoreboard keeps its form-based status. On by default.
        if g.get("forms_as_evidence", True):
            vtol = _f(g, "verdict_tol_pct", sb_tol)
            for r in rs:
                _verdict(r, vtol)
    return [r for r in rolls if r["roll_id"] not in merged_ids]


def _median(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _estimate_sides(r, g, missing_n, named):
    """Estimate the `missing_n` missing side(s) of a multi-panel roll as the mean of the PRESENT forms (to 1/16 m),
    but only when the module is on AND the present forms agree within est_side_tol_pct (otherwise a present form is
    itself likely a misread, so estimating would hide a real problem). Uses the per-side metres when the side labels
    are readable, else the per-form average (blank/duplicate labels). Sets r['estimated_sides'] and r['est_total_m'];
    returns True when an estimate was made."""
    if not g.get("estimate_missing_sides", True) or missing_n <= 0:
        return False
    side_m = r.get("side_m") or {}
    vals = [side_m[s] for s in r["sides_present"] if side_m.get(s)]
    nforms = r.get("n_forms", 0) or 0
    if len(vals) < 2 and nforms >= 2 and r.get("forms_total_m"):
        vals = [r["forms_total_m"] / nforms] * nforms       # labels blank/dup -> the per-form average
    if not vals:
        return False
    if len(vals) >= 2:
        mean = sum(vals) / len(vals)
        tol = _f(g, "est_side_tol_pct", 5.0)
        if not mean or (max(vals) - min(vals)) / mean * 100.0 > tol:
            return False                                   # present forms disagree -> likely a misread, don't estimate
    est = round(sum(vals) / len(vals) * 16) / 16.0         # mean of the present forms, to the nearest sixteenth
    keys = named if named else ["side%d" % (i + 1) for i in range(missing_n)]
    r["estimated_sides"] = {s: est for s in keys}
    r["est_total_m"] = round((r["forms_total_m"] or 0) + est * missing_n, 1)
    return True


def _run_checks(r, g, erp_tol, sb_tol, miss_pct, med, wait_h, as_of, sides_cfg):
    flags = []
    rd = _d(r["cut_date"])
    age_days = (as_of - rd).days if rd else 0
    # check 1 (0.25.4): the smarter sum check. Problems (form_sum / piece_unreadable) are review items; the infos
    # (form_sum_minor / total_misread / total_unread) are shown to the owner but never make a roll a problem.
    for f in (r.get("sum_problems") or []):
        flags.append(f)
    for i in (r.get("sum_infos") or []):
        if i not in r["info"]:
            r["info"].append(i)
    # expected sides from the ERP panel count: 3 panels -> the configured sides; 1 -> a single form (no side). A roll
    # with a "SINGLE SIDE" form covers the whole cut on one form, so no panel is missing and nothing is estimated -
    # it is judged on its real forms total against the ERP, like a complete roll.
    # expected sides from the ERP panel count: a multi-panel loom should have one form per side. Count the FORMS, not
    # the side LABELS (the labels are often blank or mis-read on a multi-panel loom), so a cut read as 3 blank forms is
    # complete, and a cut with 2 forms is short one side. Name the missing side(s) only when the present labels are
    # readable and distinct; otherwise report the count.
    bw = r.get("bwidth_expected")
    expected, nforms = len(sides_cfg), (r.get("n_forms", 0) or 0)
    estimated = missing_n = 0
    if bw and bw >= expected and not r.get("single_side"):
        missing_n = max(0, expected - nforms)
        if missing_n > 0:
            present_labels = [s for s in r["sides_present"] if s]
            named = [s for s in sides_cfg if s not in present_labels] if len(present_labels) == nforms else []
            r["sides_missing"] = named if named else ["%d side" % missing_n]
            # a cut on a multi-panel loom always has every side, so a short form count is a photo/OCR miss, not missing
            # fabric. Estimate the missing side(s) and judge the roll on real+estimated; else it is a review item.
            estimated = _estimate_sides(r, g, missing_n, named)
            if not estimated and age_days >= 1:
                flags.append("sides_missing")             # couldn't estimate (forms disagree / no base) -> review
    # check 2: forms total vs the ERP roll (using real+estimated when a side was estimated). A complete roll, or an
    # estimated one, uses the flat erp_tol; a roll still short with no estimate scales the ERP by the forms present.
    cmp_total = r["est_total_m"] if estimated else r["forms_total_m"]
    # 0.25.6: forms-vs-ERP tolerance is at least 3 m OR 1% of the ERP roll (a tight 2 m default false-flagged a 0.4%
    # gap on a ~700 m roll). The item-17 verdict demotes this to info anyway when the ERP agrees with the scoreboard.
    etol = max(erp_tol, 3.0, 0.01 * abs(r["erp_total_m"])) if r["erp_total_m"] is not None else erp_tol
    if r["erp_total_m"] is not None:
        if estimated:
            if abs(cmp_total - r["erp_total_m"]) > etol:
                flags.append("erp_mismatch")              # estimate does not match -> review, both totals shown
                flags.append("sides_missing")             # ... with the missing side noted as the likely cause
        elif missing_n > 0:
            if nforms and expected:
                scaled = r["erp_total_m"] * nforms / expected
                if abs(r["forms_total_m"] - scaled) > max(scaled * 0.02, 3.0):
                    flags.append("erp_mismatch")
        elif abs(r["forms_total_m"] - r["erp_total_m"]) > etol:
            flags.append("erp_mismatch")
    elif age_days >= 1 and not estimated:
        flags.append("no_erp")                            # check 7: forms with no ERP after a day
    if estimated and "erp_mismatch" not in flags:
        r.setdefault("info", []).append("side_estimated")  # matched (or no ERP yet): OK, just a form to resend
    # check 3 (ERP below the scoreboard) is NOT done here - it needs the neighbouring roll, so _scoreboard_pass runs it
    # after every roll's other checks are in and the previous roll's status is known.
    r["flags"] = sorted(set(flags))
    r["age_days"] = age_days
    _finalize(r)


def _finalize(r):
    """Derive the folder/owner flag split and the roll status from r['flags']. Re-runnable, so a later pass (the
    scoreboard check) can append a flag and call this again."""
    r["folder_flags"] = [f for f in r["flags"] if f in FOLDER_FLAGS]
    r["owner_flags"] = [f for f in r["flags"] if f in OWNER_FLAGS]
    # status: no flags -> auto-accept; waiting for sides within the window -> pending; else a problem to show someone
    if not r["flags"]:
        if r.get("sides_missing") and r.get("age_days", 0) == 0:
            r["status"] = "pending"
        else:
            r["status"] = "accepted"
    else:
        r["status"] = "problem"


def _verdict(r, tol_pct):
    """Item 17: forms are EVIDENCE; the ERP-roll-vs-scoreboard (cut-to-cut) verdict decides. When both are known:
    - within tol  -> the roll is OK regardless of any form-reading problem (form_sum, unreadable piece, side missing,
      forms != ERP ...): every such flag is demoted to INFO, so it never reaches the owner's 'needs you' queue;
    - ERP below the scoreboard beyond tol -> a 'needs you' roll (scoreboard_low), forms attached as evidence;
    - ERP above beyond tol -> info (sensor under-count), not a problem.
    When there is no scoreboard basis (no ERP or no scoreboard window) the form-based status is left as it was."""
    if r.get("erp_total_m") is None or not r.get("scoreboard_m"):
        return
    erp, scb = r["erp_total_m"], r["scoreboard_m"]
    lo, hi = scb * (1 - tol_pct / 100.0), scb * (1 + tol_pct / 100.0)
    if erp >= lo:                                         # ERP is NOT below the scoreboard beyond tol (within or above):
        for f in (r.get("flags") or []):                 # OK - the woven metres confirm the ERP, so every form-reading
            if f not in r["info"]:                       # flag (form_sum, forms != ERP, a missing side ...) is demoted
                r["info"].append(f)                      # to info and never reaches the owner's 'needs you' queue.
        r["flags"] = []
        if erp > hi and "erp_above" not in r["info"]:    # ERP above the scoreboard: a sensor under-count, info only
            r["info"].append("erp_above")
        r["verdict"] = "ok"
        _finalize(r)
    else:
        # ERP below the scoreboard beyond tol: a 'needs you' roll. Leave _scoreboard_pass's decision as it is - it
        # has already reconciled a mis-split cut with the neighbour (marking 'cut_time' instead of scoreboard_low),
        # which a per-roll verdict must not override. The form flags stay as evidence.
        r["verdict"] = "needs_you" if "scoreboard_low" in (r.get("flags") or []) else r.get("verdict")


def _scoreboard_pass(rs, sb_tol):
    """Check 3, per loom, after the other checks: the ERP roll is flagged scoreboard_low only when it is below the
    loom's panel count AND the window can be trusted. The window can be a cut TIME error (one roll low, its neighbour
    high) - detect that by reconciling the two rolls' ERP against their combined scoreboard window; if that pair sums
    up, the ERP is fine and only a cut time is off, so mark 'cut_time' (info) instead of flagging the roll."""
    for i, r in enumerate(rs):
        prev = rs[i - 1] if i > 0 else None
        # eligibility (fix): not the first roll, both cut times known, previous roll not itself a problem
        if prev is None or _mins(r["cut_time"]) is None or _mins(prev["cut_time"]) is None or prev.get("status") == "problem":
            continue
        if r["erp_total_m"] is None or not r["scoreboard_m"]:
            continue
        if r["erp_total_m"] >= r["scoreboard_m"] * (1 - sb_tol / 100.0):
            continue                                       # ERP is not below the scoreboard - fine
        nxt = rs[i + 1] if i + 1 < len(rs) else None       # a shortfall: is it a cut-time/window error?
        if nxt and nxt["erp_total_m"] is not None and nxt["scoreboard_m"]:
            se, ss = r["erp_total_m"] + nxt["erp_total_m"], r["scoreboard_m"] + nxt["scoreboard_m"]
            if ss and se >= ss * (1 - sb_tol / 100.0):     # the two rolls together reconcile -> a cut time is wrong
                r.setdefault("info", []).append("cut_time")
                continue
        r["flags"] = sorted(set(r["flags"] + ["scoreboard_low"]))
        _finalize(r)
