"""
Phone pushes driven by the sync and the clock (0.15). These replace the old hourly production follow-up.

  notify_changes   on each live sync: push NEW production (once a day, ERP metres next to the same day's
                   scoreboard eff/m/RPM) and each NEW outward fabric gate pass (OGP no, party, metres).
  morning_summary  ~06:20: scoreboard vs ERP production for the day, fabric out and fabric stock.
  night_sensor     ~06:20: the night-shift (18:00-06:00) sensor duplicate-timings result (all clear / pairs).
  weft_check       scoreboard weft weight vs ERP weft issued for a date, once the ERP entries are keyed.

Quiet hours ([notify] quiet_from/quiet_to, 0-23) suppress these non-urgent pushes; nothing is lost - the change
cursor is not advanced while quiet, so the next run outside the window sends the accumulated items.
"""

import json
from datetime import date, datetime, timedelta

from . import notify, outbox, store
from .dates import dmy, dmy_time        # 0.25.4: dates shown to the owner are dd/mm/yyyy (ISO stays in dedup keys)


def _lnum(code):
    """The loom number inside a loom code: '10.0' -> 10 (monitor floats), 'L07' -> 7, '12' -> 12. None if none."""
    s = str(code or "").strip()
    try:
        return int(float(s))
    except ValueError:
        import re
        m = re.findall(r"\d+", s)
        return int(m[-1]) if m else None


def _quiet(cfg, now=None):
    n = cfg["notify"]
    a, b = n.get("quiet_from"), n.get("quiet_to")
    if a is None or b is None:
        return False
    h = (now or datetime.now()).hour
    return (a <= h < b) if a <= b else (h >= a or h < b)     # handles a window crossing midnight


def heartbeat(cfg, con, now=None):
    """Item B3 (reboot blindness). The live sync runs every ~5 minutes. Each run:
      1. If the gap since the previous run is large, the PC was off / asleep / rebooted - push ONCE that the server
         was down over X-Y so the owner knows the live data (and any alert that would have fired) has a gap.
      2. Ping an external dead-man's-switch (e.g. healthchecks.io) so an OUTSIDE service raises the alarm if the
         whole PC or app dies and this code stops running altogether - the app cannot warn about its own death.
    Both are off unless configured sensibly; the gap check needs only the stored last-run time. now is injectable
    for tests."""
    now = now or datetime.now()
    try:
        m = cfg["monitor"] or {}
    except Exception:
        m = {}
    gap_min = int(m.get("restart_gap_minutes", 30) or 0)
    pushed = 0
    last = store.get_state(con, "last_heartbeat")
    if last and gap_min:
        try:
            last_dt = datetime.fromisoformat(last)
        except (TypeError, ValueError):
            last_dt = None
        if last_dt and (now - last_dt).total_seconds() >= gap_min * 60:
            hrs = (now - last_dt).total_seconds() / 3600
            body = (f"The server appears to have been off from {dmy_time(last_dt)} to {dmy_time(now)} "
                    f"(about {hrs:.1f} hours). Live data has a gap for that time - it is catching up now.")
            if outbox.queue(con, f"restart-{last_dt:%Y%m%d%H%M}", "Smart Layer: server was off", body, priority="high"):
                outbox.flush(con, cfg)
                pushed = 1
    store.set_state(con, "last_heartbeat", now.isoformat(timespec="seconds"))
    _ping_external(m.get("heartbeat_url"))
    return pushed


def _ping_external(url):
    """Best-effort GET to an external heartbeat / dead-man's-switch URL (healthchecks.io, Uptime Kuma push, ...).
    Never raises or blocks the sync for long."""
    if not url:
        return
    try:
        import urllib.request
        with urllib.request.urlopen(str(url), timeout=10) as r:   # noqa: S310 - owner-configured monitoring URL
            r.read(0)
    except Exception:
        pass


def notify_changes(cfg, con):
    """Push new production (each production DATE, once, with that date's own scoreboard figures) and each new OGP
    fabric gate pass, from the change_log. Quiet-hours aware.

    On the FIRST run after an upgrade (no push_cursor yet) the cursor is seeded to the current MAX(id) and nothing
    is pushed, so the backlog of change_log rows that already existed is not sent in one burst."""
    if _quiet(cfg):
        return 0
    first_run = store.get_state(con, "push_cursor", None) is None
    cursor = store.get_state(con, "push_cursor", 0) or 0
    rows = con.execute("SELECT id, kind, payload FROM change_log WHERE id > ? ORDER BY id", (cursor,)).fetchall()
    if not rows:
        if first_run:                                     # nothing yet, but record that we've started
            store.set_state(con, "push_cursor", 0)
        return 0
    maxid = rows[-1][0]
    if first_run:                                         # seed the cursor past the pre-upgrade backlog, push nothing
        store.set_state(con, "push_cursor", maxid)
        return 0
    ogp_done = set(store.get_state(con, "ogp_pushed", []) or [])
    prod_done = set(store.get_state(con, "prod_pushed", []) or [])
    sent = 0
    prod_dates = set()                                    # production DATEs that gained meters this batch
    for _id, kind, payload in rows:
        try:
            e = json.loads(payload)
        except (ValueError, TypeError):
            continue
        if kind == "woven":
            # a woven event carries the dates that gained meters (0.15.1); fall back to today for old rows.
            prod_dates.update((e.get("dates") or {}).keys() or {date.today().isoformat()})
        elif kind == "out" and e.get("what") == "fabric":
            key = str(e.get("gatepass_id") or e.get("doc_no") or "")   # dedupe on the unique gatepass_id
            doc = str(e.get("doc_no") or e.get("gatepass_id") or "?")
            if key and key not in ogp_done:
                m = e.get("meters")
                outbox.queue(con, f"ogp-{key}", f"Fabric out · OGP {doc}",
                             f"OGP {doc}: {m:,} m → {e.get('party') or '?'}" if m else f"OGP {doc} → {e.get('party') or '?'}",
                             tags="truck")
                ogp_done.add(key); sent += 1
    # one production push per NEW production date, with that date's own ERP vs scoreboard figures
    for ds in sorted(prod_dates):
        if ds in prod_done:
            continue
        try:
            d = date.fromisoformat(ds)
        except (ValueError, TypeError):
            continue
        outbox.queue(con, f"prod-{ds}", f"Production entered {dmy(d)}", _production_line(con, d, cfg), tags="bar_chart")
        prod_done.add(ds); sent += 1
    outbox.flush(con, cfg)
    store.set_state(con, "ogp_pushed", sorted(ogp_done)[-5000:])
    store.set_state(con, "prod_pushed", sorted(prod_done)[-400:])
    store.set_state(con, "push_cursor", maxid)
    return sent


def _stop_dt(v):
    """Parse a loom_stops timestamp ('YYYY-MM-DD HH:MM:SS') to a datetime, or None."""
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v)[:19].replace("T", " "))
    except (ValueError, TypeError):
        return None


def long_stops(cfg, con, now=None):
    """0.25.6 item 6: push looms stopped at least [monitor].long_stop_minutes (default 120).

    The scoreboard's stop log is noisy: most stops are logged with NO restart and are never closed, and a loom that
    stays down has its restart rewritten to the poll time. So a NULL restart does NOT mean "still stopped": a stop is
    IN PROGRESS only when it is the loom's LATEST stop episode, still open, AND the scoreboard copy is fresh (< fresh
    minutes). Every other open row counts as 0 s. Completed episodes use stop->restart. Rows within merge_minutes are
    one episode (one push per loom per episode). More than summary_over looms in one tick collapse to ONE summary push,
    and no more than daily_cap pushes go out in a day. Quiet-hours aware; needs loom_stops; off when the threshold is 0.
    """
    if _quiet(cfg):
        return 0
    m = cfg["monitor"]
    mins = float(m.get("long_stop_minutes", 120) or 0)
    if mins <= 0:
        return 0
    try:
        if not con.execute("SELECT 1 FROM loom_stops LIMIT 1").fetchone():
            return 0
    except Exception:
        return 0
    now = now or datetime.now()
    summary_over = int(m.get("long_stop_summary_over", 3) or 3)
    cap = int(m.get("long_stop_daily_cap", 10) or 10)
    cands = _stop_candidates(con, cfg, now, mins)
    if cands is None:
        return 0
    first_run = store.get_state(con, "long_stops_seeded", None) is None
    done = set(store.get_state(con, "long_stops_pushed", []) or [])
    key = lambda c: f"{c[0]}|{c[1].isoformat()[:19]}"              # noqa: E731
    seen = {key(c) for c in cands}
    # first run: seed COMPLETED episodes (no backlog blast) but still alert a loom that is in-progress right now
    new = [c for c in cands if key(c) not in done and not (first_run and not c[3])]
    store.set_state(con, "long_stops_pushed", sorted(done | seen)[-5000:])
    store.set_state(con, "long_stops_seeded", True)
    if not new:
        return 0
    day = now.date().isoformat()                                   # daily cap, reset each day
    dc = store.get_state(con, "long_stops_day", None) or {}
    used = int(dc.get(day, 0)) if isinstance(dc, dict) else 0
    if used >= cap:
        return 0

    def nm(loom):
        return names.get(str(loom)) or (names.get(str(_lnum(loom))) if _lnum(loom) is not None else None) or f"loom {loom}"
    names = {}
    for code, name in con.execute("SELECT loom_code, loom_name FROM looms"):
        names[str(code)] = name
        if _lnum(code) is not None:
            names.setdefault(str(_lnum(code)), name)
    looms_hit = sorted({c[0] for c in new}, key=lambda x: (_lnum(x) if _lnum(x) is not None else 1 << 30))
    sent = 0
    if len(looms_hit) > summary_over or used + len(new) > cap:      # collapse to ONE summary push (shed-wide / many)
        names_list = ", ".join(str(_lnum(x) if _lnum(x) is not None else x) for x in looms_hit)
        hrs = int(mins // 60)
        outbox.queue(con, f"longstops-{day}-{int(now.timestamp())}", f"⏸️ {len(looms_hit)} looms stopped >{hrs}h",
                     f"{len(looms_hit)} looms stopped over {hrs}h: {names_list}.", priority="high", tags="warning")
        sent = 1
    else:
        for loom, start, dur, is_open in sorted(new, key=lambda c: c[1]):
            hh, mm = int(dur // 60), int(dur % 60)
            still = " · still stopped" if is_open else ""
            outbox.queue(con, f"longstop-{key((loom, start, dur, is_open))}", f"⏸️ {nm(loom)} stopped {hh}h {mm:02d}m{still}",
                         f"{nm(loom)} stopped at {dmy_time(start)} — down {hh}h {mm:02d}m{still}.", priority="high", tags="warning")
            sent += 1
    if isinstance(dc, dict):
        dc = {k: v for k, v in dc.items() if k >= since}           # prune old days
    else:
        dc = {}
    dc[day] = used + sent
    store.set_state(con, "long_stops_day", dc)
    outbox.flush(con, cfg)
    return sent


def yarn_limit_alerts(cfg, con):
    """0.25.6 item 13: push once when a contract's warp or weft issue first reaches 100% of the allowed kg. One push
    per (contract, side); remembered in state so it never repeats. Quiet-hours aware; off when the module is off."""
    if _quiet(cfg):
        return 0
    try:
        from .textile import yarn_limits
        if not yarn_limits.enabled(cfg):
            return 0
        cross = yarn_limits.crossings(con, cfg)
    except Exception:
        return 0
    done = set(store.get_state(con, "yarn_limits_pushed", []) or [])
    first_run = store.get_state(con, "yarn_limits_seeded", None) is None
    allkeys = {f"{c['contract']}|{c['side']}" for c in cross}
    if first_run:                                           # seed existing crossings silently (no backlog blast)
        store.set_state(con, "yarn_limits_pushed", sorted(done | allkeys)[-5000:])
        store.set_state(con, "yarn_limits_seeded", True)
        return 0
    new = [c for c in cross if f"{c['contract']}|{c['side']}" not in done]
    if not new:
        store.set_state(con, "yarn_limits_pushed", sorted(done | allkeys)[-5000:])
        return 0
    sent = 0
    for c in new:
        who = f"{c['contract']}" + (f" ({c['party']})" if c.get("party") else "")
        outbox.queue(con, f"yarnlimit-{c['contract']}-{c['side']}",
                     f"🧶 {c['side'].title()} limit reached — contract {who}",
                     f"Contract {who}: {c['side']} issued {c['issued_kg']:,.0f} kg = {c['pct']:.0f}% of the "
                     f"{c['allowed_kg']:,.0f} kg allowed. Alert only — check the issues against the contract.",
                     priority="high", tags="warning")
        sent += 1
    store.set_state(con, "yarn_limits_pushed", sorted(done | {f"{c['contract']}|{c['side']}" for c in cross})[-5000:])
    outbox.flush(con, cfg)
    return sent


def beam_sizer_alerts(cfg, con):
    """item 21: push once when a sizer's empty-beam batch first goes 'set back short' or 'overdue'. One push per
    (sizer, doc, date, kind); remembered in state so it never repeats. First run seeds the existing shortfalls
    silently (they still show on the Beams card) so there is no backlog blast. Quiet-hours aware."""
    if _quiet(cfg):
        return 0
    try:
        from .textile import beams
        if not beams.settings(cfg).get("empty_batch_alerts", True):
            return 0
        if not con.execute("SELECT 1 FROM beam_movements LIMIT 1").fetchone():
            return 0
        held = beams.empty_beam_holdings(con, cfg)
    except Exception:
        return 0
    flags = [(s, h) for s, h in held.items() if h["flagged"]]
    key = lambda s, h: f"{s}|{h['held']}"                   # noqa: E731  (re-alert if the held count changes)
    allkeys = {key(s, h) for s, h in flags}
    done = set(store.get_state(con, "beam_sizer_pushed", []) or [])
    first_run = store.get_state(con, "beam_sizer_seeded", None) is None
    if first_run:                                           # seed existing shortfalls silently (shown on the card)
        store.set_state(con, "beam_sizer_pushed", sorted(done | allkeys)[-5000:])
        store.set_state(con, "beam_sizer_seeded", True)
        return 0
    new = [(s, h) for s, h in flags if key(s, h) not in done]
    sent = 0
    for s, h in new:
        short = beams._short_sets_text(h)
        outbox.queue(con, f"beamsizer-{key(s, h)}", f"🪵 Empty beams with {s}",
                     beams._held_fact(s, h) + (". " + short if short else "")
                     + ". Counts only (beam numbers swap); check with the sizer.",
                     priority="high", tags="warning")
        sent += 1
    store.set_state(con, "beam_sizer_pushed", sorted(done | allkeys)[-5000:])
    if sent:
        outbox.flush(con, cfg)
    return sent


def _live_says_running(con, loom, dur_min, now, fresh_s):
    """Cross-check an OPEN (NULL-restart) loom_stops row against the live scoreboard poll (loom_monitor_live). The
    scoreboard sometimes leaves a stop open even though the loom kept running, so a NULL restart alone must not alert.
    Returns True when a FRESH live row CONTRADICTS a still-open stop — i.e. the loom is actually running — by any of:
      • rpm > 0 (the loom is turning), or
      • stop_code = 99 (the monitor's 'running' code), or
      • stopped_sec is clearly below the part of the stop that falls inside the CURRENT shift. stopped_sec resets at
        shift_start, so it is compared with min(dur, now - shift_start), not the whole stop — otherwise a stop that
        spans a shift change looks 'too short' and a genuinely down loom would be silenced.
    Returns False when the live row agrees the loom is stopped, and None when there is no USABLE live data — no row, or
    a STALE row (updated_at older than fresh_s, e.g. the scoreboard PC is off / the copy is stuck) — so the caller
    keeps its existing freshness-based behaviour and a stale/absent live board can never hide a real stop."""
    try:
        row = con.execute("SELECT rpm, stop_code, stopped_sec, shift_start, updated_at FROM loom_monitor_live "
                          "WHERE loom_code = ?", (str(loom),)).fetchone()
    except Exception:
        return None                                         # table not present at this mill
    if row is None:
        return None
    rpm, stop_code, stopped_sec, shift_start, updated_at = row
    udt = _stop_dt(updated_at)                              # trust the live row only while it is fresh
    if udt is None or (now - udt).total_seconds() > fresh_s:
        return None
    try:
        if rpm is not None and float(rpm) > 0:
            return True
    except (TypeError, ValueError):
        pass
    if str(stop_code).strip() in ("99", "99.0"):            # the monitor's running code
        return True
    sdt = _stop_dt(shift_start)                             # rule (c): bound to the current shift (stopped_sec resets at shift_start)
    if stopped_sec is not None and sdt is not None:
        try:
            in_shift = min(dur_min * 60.0, (now - sdt).total_seconds())
            if float(stopped_sec) < in_shift - 120.0:       # clearly below the in-shift stop time (120 s tolerance)
                return True
        except (TypeError, ValueError):
            pass
    return False


def _stop_candidates(con, cfg, now, mins):
    """The long-stop episodes (loom, start_dt, dur_min, open) by the item-6 rules: merge rows within merge_minutes;
    an OPEN stop counts only as the loom's LATEST episode and only on a fresh scoreboard copy (a NULL restart is 0 s).
    Shared by long_stops (the push) and the morning overnight-stops count so the two never disagree. None = no data."""
    m = cfg["monitor"]
    look = int(m.get("long_stop_lookback_days", 2) or 2)
    fresh_s = float(m.get("long_stop_fresh_minutes", 40) or 40) * 60.0
    merge_s = float(m.get("long_stop_merge_minutes", 2) or 2) * 60.0
    since = (now - timedelta(days=look)).date().isoformat()
    byloom, latest = {}, None
    for loom, st, rt in con.execute("""SELECT loom_code, stop_time, restart_time FROM loom_stops
            WHERE stop_time IS NOT NULL AND COALESCE(stop_date, '') >= ? ORDER BY loom_code, stop_time""", (since,)):
        sdt = _stop_dt(st)
        if sdt is None:
            continue
        rdt = _stop_dt(rt)
        latest = max(x for x in (latest, sdt, rdt) if x is not None)
        byloom.setdefault(str(loom), []).append((sdt, rdt))
    if latest is None:
        return None
    data_fresh = (now - latest).total_seconds() <= fresh_s          # trust an OPEN stop only on a fresh scoreboard copy
    cands = []                                                      # (loom, start_dt, dur_min, open)
    for loom, lst in byloom.items():
        eps = []                                                    # merge rows within merge_s into one episode
        for sdt, rdt in lst:
            if eps and (sdt - eps[-1]["last"]).total_seconds() <= merge_s:
                eps[-1]["last"], eps[-1]["end"] = sdt, rdt
            else:
                eps.append({"start": sdt, "last": sdt, "end": rdt})
        for i, ep in enumerate(eps):
            if ep["end"] is None:
                if i != len(eps) - 1 or not data_fresh:
                    continue
                dur, is_open = (now - ep["start"]).total_seconds() / 60.0, True
                if _live_says_running(con, loom, dur, now, fresh_s):   # scoreboard left it open but the loom is running
                    continue                                # -> never alert on a phantom open stop (fresh live row only)
            else:
                dur, is_open = (ep["end"] - ep["start"]).total_seconds() / 60.0, False
            if dur >= mins:
                cands.append((loom, ep["start"], dur, is_open))
    return cands


def _production_line(con, d, cfg=None):
    """'ERP production <date>: <m> m, eff X% | scoreboard eff Y% · <m> m · RPM Z' for one date. The shed scoreboard
    efficiency leaves out [monitor] exclude_looms, matching the Overview tile and the Weaving tab."""
    ds = d.isoformat()
    em, = con.execute("SELECT SUM(meters) FROM loom_production WHERE prod_date = ?", (ds,)).fetchone()
    from .reports.production import EFF_AGG
    eeff = con.execute(f"SELECT {EFF_AGG} FROM loom_production WHERE prod_date = ?", (ds,)).fetchone()[0]
    excl = {_lnum(x) for x in (cfg["monitor"].get("exclude_looms") or [])} if cfg else set()
    excl_codes = [c for (c,) in con.execute("SELECT DISTINCT loom_code FROM loom_monitor") if _lnum(c) in excl] if excl else []
    ex = (" AND loom_code NOT IN (%s)" % ",".join("?" * len(excl_codes))) if excl_codes else ""
    sm, seff, srpm = con.execute(
        f"""SELECT SUM(meters), SUM(efficiency_pct*COALESCE(shift_sec,meters))/NULLIF(SUM(COALESCE(shift_sec,meters)),0), AVG(rpm)
           FROM loom_monitor WHERE read_date = ?{ex}""", [ds, *excl_codes]).fetchone()
    bg, rj = con.execute("""SELECT SUM(COALESCE(second_quality_m, 0)), SUM(COALESCE(rejected_m, 0))
                            FROM loom_production WHERE prod_date = ?""", (ds,)).fetchone()
    # B grade (saleable second) is shown separately and never counted in rejection (rejection = C+CP, owner-confirmed)
    grades = ((f", B {100 * (bg or 0) / em:.0f}%" if bg else "") + (f", rej {100 * (rj or 0) / em:.0f}%" if rj is not None else "")) if em else ""
    erp = f"ERP {em:,.0f} m" + (f", eff {eeff:.0f}%" if eeff is not None else "") + grades if em else "ERP: not keyed yet"
    scb = (f"scoreboard eff {seff:.0f}% · {sm:,.0f} m" + (f" · {srpm:.0f} rpm" if srpm else "")) if sm else "no scoreboard data"
    return f"{dmy(d)}: {erp} | {scb}"


def edit_pushes(cfg, con):
    """Push ERP edits that matter (item 31): every DELETE, and every EDIT of a document older than
    [edits] push_older_than_days, grouped into ONE push per sync. Cursor-based on event_id (like notify_changes),
    so each event is considered once; the first run after an upgrade seeds the cursor and pushes nothing. Quiet-hours
    aware. A mill without the change-history layer has no events, so this is a no-op."""
    if _quiet(cfg):
        return 0
    if not con.execute("SELECT 1 FROM sync_log WHERE entity = 'erp_change_events' LIMIT 1").fetchone():
        return 0                                           # the edit-history layer is not installed here
    first_run = store.get_state(con, "edit_push_cursor", None) is None
    cursor = store.get_state(con, "edit_push_cursor", 0) or 0
    rows = con.execute("""SELECT event_id, changed_at, table_name, action, row_key, doc_ref, doc_date, erp_user,
                                 pc_name, client_host, os_user, module
                          FROM erp_change_events WHERE event_id > ? ORDER BY event_id""", (cursor,)).fetchall()
    if not rows:
        if first_run:
            store.set_state(con, "edit_push_cursor", 0)
        return 0
    maxid = rows[-1][0]
    if first_run:                                          # seed past the pre-upgrade backlog, push nothing
        store.set_state(con, "edit_push_cursor", maxid)
        return 0
    from . import erp_edits
    s = erp_edits._settings(cfg)
    older = int(cfg["edits"].get("push_older_than_days", 2) or 0)
    headers = {}                                           # parent table -> TRANS_NO -> (doc_ref, doc_date, user)
    seen, flagged = set(), []                              # collapse a voucher's header + its line edits into one item
    for eid, at, table, act, rk, dref, ddt, usr, pc, chost, osuser, module in rows:
        # skip the ERP's own routine postings (e.g. AVG_RATE re-rating) - grouped in the tab, never pushed (item 5)
        if str(module or "").strip().upper() in s["system_modules"]:
            continue
        if act == "U":
            cols = [c for (c,) in con.execute("SELECT column_name FROM erp_change_values WHERE event_id = ?", (eid,))]
            if erp_edits._is_system(module, act, cols, s):
                continue
        is_del = act == "D"
        area, doc, who, pcn, ddoc = erp_edits.area_label(s, table), dref or rk or "?", usr, pc, ddt
        parent = s["parent"].get(table) or s["parent"].get(str(table).upper())
        if parent:                                         # a detail line: name it by its header document/date/user
            headers.setdefault(table, erp_edits._header_index(con, s, table))
            tn = erp_edits._rowkey_field(rk, "TRANS_NO")
            hd = headers[table].get(tn) if tn else None
            if hd:
                area, doc = erp_edits.area_label(s, parent), hd["doc"] or doc
                ddoc = ddoc or hd["date"]; who = who or hd["user"]; pcn = pcn or hd["pc"]
        old_edit = act == "U" and erp_edits._is_old_edit(act, at, ddoc, older)
        if not (is_del or old_edit):
            continue
        who = erp_edits._display_user(who, pcn, chost, osuser, s["generic"])
        ddt = ddoc
        key = (is_del, doc, who or "")
        if key in seen:                                    # same document already listed (header + its lines)
            continue
        seen.add(key)
        flagged.append({"area": area, "del": is_del, "doc": doc,
                        "date": str(ddt)[:10] if ddt else None, "user": who or "?"})
    store.set_state(con, "edit_push_cursor", maxid)        # advance past everything we have now considered
    if not flagged:
        return 0
    ndel = sum(1 for f in flagged if f["del"])
    nold = len(flagged) - ndel
    bits = ([f"{ndel} delete{'s' if ndel != 1 else ''}"] if ndel else []) + \
           ([f"{nold} old-entry edit{'s' if nold != 1 else ''}"] if nold else [])
    title = "ERP edits: " + ", ".join(bits)
    lines = []
    for f in flagged[:10]:
        what = "Deleted" if f["del"] else "Edited"
        when = f" ({f['date']})" if f["date"] else ""
        lines.append(f"• {what} {f['area']} {f['doc']}{when} by {f['user']}")
    if len(flagged) > 10:
        lines.append(f"… and {len(flagged) - 10} more")
    outbox.queue(con, f"edits-{maxid}", title, "\n".join(lines), tags=("warning" if ndel else "pencil"),
                 priority=("high" if ndel else "default"))
    outbox.flush(con, cfg)
    return 1


def _edits_by_user_line(con, d, cfg=None):
    """One line summarising the day's edits per ERP user, for the morning summary. '' when nothing / not installed."""
    from . import erp_edits
    try:
        rows = erp_edits.by_user(con, d, d, cfg)
    except Exception:
        return ""
    if not rows:
        return ""
    parts = []
    for r in rows[:6]:
        extra = f", {r['deletes']} del" if r["deletes"] else ""
        parts.append(f"{r['user']} {r['total']}{extra}")
    return "ERP edits today: " + "; ".join(parts)


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def _coverage_line(con, cfg):
    """0.25.7: the ERP-document coverage line (document kinds no approval type covers). Guarded: no mapping / no
    header entity -> None, so a mill without the live-document layer simply shows nothing."""
    from . import erp as _erp
    from .approvals import coverage
    mapping = _erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    return coverage.coverage_line(con, cfg, mapping)


def _approvals_line(con):
    rows = dict(con.execute("SELECT state, COUNT(*) FROM approvals WHERE COALESCE(finalised,0)=0 GROUP BY state").fetchall() or [])
    waiting = (rows.get("pending", 0) or 0) + (rows.get("final", 0) or 0)
    returned = (rows.get("sent_back", 0) or 0) + (rows.get("changed", 0) or 0)
    urgent = con.execute("SELECT COUNT(*) FROM approvals WHERE COALESCE(urgent,0)=1 AND state IN ('pending','final')").fetchone()[0] or 0
    bits = []
    if waiting:
        bits.append(f"{waiting} waiting")
    if returned:
        bits.append(f"{returned} returned")
    if urgent:
        bits.append(f"{urgent} urgent")
    return ("✅ Approvals: " + ", ".join(bits) + ".") if bits else None


def _audit_line(con, cfg, d):
    from . import audit
    a = audit.run(con, cfg, d)
    n = sum(1 for f in a.findings if f.severity in ("ACTION", "CONFIRMED"))
    return f"🔎 ERP audit: {n} need a look." if n else None


def _overnight_stops_line(con, cfg, d):
    mins = float(cfg["monitor"].get("long_stop_minutes", 120) or 120)
    if mins <= 0:
        return None
    now = datetime.now()
    base = now.date() if now.hour >= 18 else (now.date() - timedelta(days=1))
    night_start = datetime(base.year, base.month, base.day, 18, 0)   # last night 18:00 -> now (the same episode logic)
    cands = _stop_candidates(con, cfg, now, mins)
    if not cands:
        return None
    looms = sorted({str(c[0]) for c in cands if c[1] >= night_start},
                   key=lambda x: (_lnum(x) if _lnum(x) is not None else 1 << 30))
    if not looms:
        return None
    names = ", ".join(str(_lnum(x) if _lnum(x) is not None else x) for x in looms)
    return f"⏸️ Stopped over {int(mins // 60)}h overnight: looms {names}."


def _store_stock_line(con, cfg):
    n = con.execute("SELECT COUNT(*) FROM stock_balances WHERE COALESCE(qty,0) <= 0").fetchone()[0] or 0
    return f"🏬 Store: {n} item(s) at zero / negative stock." if n else None


def _beam_sizer_line(con, cfg, d):
    """item 21: a line only when a sizer is holding beams short/overdue."""
    from .textile import beams
    if not con.execute("SELECT 1 FROM beam_movements LIMIT 1").fetchone():
        return None
    if not beams.settings(cfg).get("empty_batch_alerts", True):
        return None
    return beams.empty_beam_morning_line(con, cfg, d) or None


def _production_block(con, cfg, d):
    line = _production_line(con, d, cfg)
    if not con.execute("SELECT 1 FROM loom_production WHERE prod_date = ? LIMIT 1", (d.isoformat(),)).fetchone():
        keyed = con.execute("SELECT MAX(prod_date) FROM loom_production").fetchone()[0]
        line += f"\n(ERP not keyed for {dmy(d)}; last keyed day {dmy(keyed) if keyed else '—'})"
    out_m = con.execute("""SELECT SUM(CASE direction WHEN 'out' THEN 1 ELSE -1 END * meters) FROM fabric_dispatches
                           WHERE dispatch_date = ?""", (d.isoformat(),)).fetchone()[0] or 0
    stock = con.execute("SELECT SUM(meters) FROM fabric_stock").fetchone()[0] or 0
    return f"{line}\nFabric out {out_m:,.0f} m · fabric in stock {stock:,.0f} m"


def morning_lines(cfg, con, d):
    """0.25.6 item 8: the morning summary as an ORDERED list of {text, tab}, most urgent first, with the empty
    sections dropped. The push joins the texts; the dashboard 'Today' card shows the same list, each line linking to
    its tab. Every source is guarded so one broken query never loses the whole summary."""
    from .textile import yarn_limits
    from . import gate_register, loading
    items = [
        (_safe(lambda: _approvals_line(con)), "approvals"),
        (_safe(lambda: _coverage_line(con, cfg)), "approvals"),
        (_safe(lambda: _folding_line(con, cfg)), "weaving"),
        (_safe(lambda: __import__("smart_layer.folding.appintake", fromlist=["missing_line"]).missing_line(con, cfg)), "weaving"),
        (_safe(lambda: _audit_line(con, cfg, d)), "overview"),
        (_safe(lambda: yarn_limits.count_line(con, cfg)), "weaving"),
        (_safe(lambda: _weft_stock_line(con, cfg, d)), "weaving"),
        (_safe(lambda: _beam_sizer_line(con, cfg, d)), "beams"),
        (_safe(lambda: __import__("smart_layer.gate_match", fromlist=["morning_line"]).morning_line(con, cfg, d)), "gateapp"),
        (_safe(lambda: __import__("smart_layer.gate_records", fromlist=["missing_line"]).missing_line(con, cfg, d)), "gateapp"),
        (_safe(lambda: __import__("smart_layer.gate_pack", fromlist=["pack_due_line"]).pack_due_line(con, cfg)), "gateapp"),
        (_safe(lambda: __import__("smart_layer.gate_records", fromlist=["yarn_gap_line"]).yarn_gap_line(con, cfg, d)), "weaving"),
        (_safe(lambda: gate_register.count_line(con, cfg)), "gate"),
        (_safe(lambda: loading.count_line(con, cfg)), "loading"),
        (_safe(lambda: _overnight_stops_line(con, cfg, d)), "weaving"),
        (_safe(lambda: _production_block(con, cfg, d)), "weaving"),
        (_safe(lambda: _store_stock_line(con, cfg)), "store"),
        (_safe(lambda: _edits_by_user_line(con, d, cfg)), "edits"),
    ]
    return [{"text": t, "tab": tab} for t, tab in items if t]


def morning_summary(cfg, con, d=None):
    """Push ONE consolidated morning summary for date d (default yesterday), ordered by urgency; empty sections drop
    out (item 8). The night-sensor push stays separate."""
    d = d or (date.today() - timedelta(days=1))
    lines = morning_lines(cfg, con, d)
    body = "\n".join(l["text"] for l in lines) or "Nothing to report."
    outbox.queue(con, f"morning-{d.isoformat()}", f"Morning summary {dmy(d)}", body, tags="sunrise")
    outbox.flush(con, cfg)
    outbox.prune(con)                                      # keep the outbox from growing forever (daily)
    return body


def _folding_line(con, cfg):
    """0.25.6 item 8: the morning Folding line from the item-17 VERDICT (production_status), not the old form-based
    count: '📒 Folding: N rolls ✓, M need you · K awaiting a form'. Plus a read-health note. None when off / nothing."""
    try:
        from . import folding
        if not folding.enabled(cfg):
            return None
        c = folding.verify.production_status(con, cfg).get("counts", {})
        total = sum(c.values())
        need = c.get("off", 0) + c.get("missing", 0)         # the owner-actionable rolls (bad ERP-vs-scoreboard / side)
        ok = total - need
        h = folding.run.photo_health(con)
        health = ""
        if h["deferred"] or h["failed"]:                     # surface read trouble so a dead model can't fail silently
            bits = []
            if h["deferred"]:
                bits.append(f"{h['deferred']} waiting to retry")
            if h["failed"]:
                bits.append(f"{h['failed']} unreadable")
            health = " · ⚠️ " + ", ".join(bits)
            if h["last_error"]:
                health += f" (last: {h['last_error'][:70]})"
        chase = ""                                           # ERP rolls still waiting for a folding form (>24h)
        try:
            n = len(folding.verify.missing_form_chase(con, cfg))
            if n:
                chase = f" · ⏳ {n} awaiting a form"
        except Exception:
            pass
        extra = ""                                           # 0.25.15/0.25.16: forms needing a person, so nothing hides
        try:
            nd = len(folding.rolls.date_review(con, cfg))
            if nd:
                extra += f" · 📅 {nd} need a date"
        except Exception:
            pass
        try:
            nu = len(folding.linking.gaps(con, cfg).get("unlinked_forms", []))
            if nu:
                extra += f" · 🔗 {nu} not linked"
        except Exception:
            pass
        if not total and not health and not chase and not extra:
            return None
        if not total:
            return f"📒 Folding: no rolls read{health}{chase}{extra}"
        return f"📒 Folding: {ok} rolls ✓, {need} need you{chase}{extra}{health}"
    except Exception:
        return None


def _weft_stock_line(con, cfg, d):
    """0.25.6 item 11: a WEEKLY weft live-stock line in the morning summary - the net gain/loss vs the ERP godown and
    how many counts need attention. Only on the configured weekday (default Monday) and only when weft stock is on."""
    try:
        from .textile import weft_stock
        if not weft_stock.enabled(cfg):
            return None
        if (d or date.today()).weekday() != int(cfg["weft_stock"].get("summary_weekday", 0) or 0):
            return None                                     # weekly, not daily
        pos = weft_stock.positions(con, cfg)
        if not pos["rows"]:
            return None
        t = pos["totals"]
        n = len(pos["alerts"])
        tail = f" · ⚠️ {n} count(s) need you" if n else ""
        return f"🧵 Weft stock: godown {t['godown']:,.0f} vs ERP {t['erp_godown']:,.0f} kg (net {t['diff']:+,.0f}){tail}"
    except Exception:
        return None


def night_sensor(cfg, con, d=None):
    """Push the night-shift sensor duplicate-timings result for the night that started on date d (default
    yesterday). Reuses the generic twin-episode logic over the last two days of the stop log."""
    from .audit import sensor
    d = d or (date.today() - timedelta(days=1))
    if not con.execute("SELECT 1 FROM loom_stops LIMIT 1").fetchone():
        return None
    t = sensor.settings(cfg)
    since = (d - timedelta(days=1)).isoformat()
    rows = con.execute("""SELECT loom_code, stop_time, restart_time FROM loom_stops
                          WHERE stop_date >= ? AND stop_time IS NOT NULL AND restart_time IS NOT NULL ORDER BY stop_time""",
                       (since,)).fetchall()
    # night window 18:00 d -> 06:00 d+1
    lo, hi = f"{d.isoformat()} 18:00:00", f"{(d + timedelta(days=1)).isoformat()} 06:00:00"
    night = [r for r in rows if lo <= str(r[1])[:19] <= hi]
    eps = [e for e in sensor.episodes(night, t) if e["twins"] >= 3]
    conf = [e for e in eps if e["confirmed"]]
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    nm = lambda c: names.get(c) or names.get(str(sensor._loom_num(c))) or f"loom {c}"   # noqa: E731
    if conf:
        body = "Likely sensor move(s):\n" + "\n".join(
            f"• {nm(e['a'])} & {nm(e['b'])}: {e['twins']} same-second stops ({e['share']:.0%})" for e in conf[:6])
        title = f"Night sensor {dmy(d)}: {len(conf)} likely"
    elif eps:
        body = "Possible (below threshold):\n" + "\n".join(f"• {nm(e['a'])} & {nm(e['b'])}: {e['twins']}" for e in eps[:6])
        title = f"Night sensor {dmy(d)}: {len(eps)} possible"
    else:
        body, title = "All clear - no two looms stopped together on the night shift.", f"Night sensor {dmy(d)}: all clear"
    outbox.queue(con, f"nightsensor-{d.isoformat()}", title, body, tags=("warning" if conf else "white_check_mark"))
    outbox.flush(con, cfg)
    return body


def weft_check(cfg, con, d=None):
    """Scoreboard weft weight vs ERP weft issued for a date, pushed once the ERP entries are keyed. Compares total
    WEIGHT (kg), since the two systems may name counts differently; flags a big difference (>10%)."""
    d = d or (date.today() - timedelta(days=1))
    ds = d.isoformat()
    if not con.execute("SELECT 1 FROM loom_production WHERE prod_date = ? LIMIT 1", (ds,)).fetchone():
        return None                                         # ERP not keyed yet - don't push
    from .textile.method import Method
    method = Method(cfg["closing"])
    scb_kg = 0.0
    meta = {c: (q, ppi, w, fc) for c, q, ppi, w, fc in con.execute(
        "SELECT contract_no, quality, picks_per_inch, width_in, weft_count FROM contracts")}
    for cno, m in con.execute("SELECT contract_no, SUM(meters) FROM loom_production WHERE prod_date = ? GROUP BY contract_no", (ds,)):
        q, ppi, w, fc = meta.get(cno, (None, None, None, None))
        if ppi and w and fc:
            lbm = method.weight("weft", method.settings(cno, None), ppi, w, fc)
            if lbm:
                scb_kg += (m or 0) * lbm / 2.2046
    issued = con.execute("SELECT SUM(kg) FROM yarn_movements WHERE move_type='to_looms' AND move_date = ?", (ds,)).fetchone()[0] or 0
    diff = issued - scb_kg
    pct = (diff / scb_kg * 100) if scb_kg else 0
    flag = abs(pct) > 10
    body = f"{dmy(d)}: expected weft {scb_kg:,.0f} kg (from production) vs issued {issued:,.0f} kg ({diff:+,.0f} kg, {pct:+.0f}%)."
    outbox.queue(con, f"weftcheck-{d.isoformat()}", f"Weft check {dmy(d)}" + (" - check" if flag else ""), body,
                 tags=("warning" if flag else "scales"), priority=("high" if flag else "default"))
    outbox.flush(con, cfg)
    return body
