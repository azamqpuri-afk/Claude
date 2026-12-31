"""
Stage A of item 20 (and item 19): match each INWARD / OUTWARD gate entry to the ERP gate pass(es) automatically.

The gate login photographs the goods and types only the gate-register number. The office later keys the real gate
pass (party, vehicle, items) into the ERP. This module links the two with no typing: an entry links to every ERP gate
pass of the same DIRECTION whose gate-entry number (ge_no) equals the entry's register number (ranges like "5288-89"
expand), within [gate_app].match_days of the entry's date. One entry can link to several slips; the photos then appear
on each matched ERP gate pass (Gate tab, approval cards, search).

Two gap lists for the owner:
  (a) gate photos with no ERP gate pass after [gate_app].gap_hours  -> the truck crossed, nobody keyed it;
  (b) ERP gate passes (from [gate_app].cutover_date) with no gate photos -> keyed, but the gate missed the photo.

Everything here is READ-ONLY on the ERP: the only writes are to our own gate_erp_links table.
"""

import re
from datetime import date, datetime, timedelta

from .gate_register import _erp_passes, _digits
from .dates import dmy


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _canon(s):
    """A gate/register number in canonical form for matching: digits only, a '.0' float tail dropped, leading zeros
    removed ('5298.0' / '05298' -> '5298'). '' when there is no number."""
    d = _digits(str(s or "").split(".")[0])
    return str(int(d)) if d else ""


def _expand(s):
    """The register number(s) an entry carries, as a set of canonical number strings. Handles a list ("5288, 5290"),
    a range ("5288-89" or "5288-5289" -> 5288, 5289; the short tail is padded from the start) and a plain number
    (floats like '5298.0' and leading zeros are normalised)."""
    out = set()
    for tok in re.split(r"[,\s]+", str(s or "").strip()):
        if not tok:
            continue
        tok = tok.split(".")[0]                              # drop a '.0' float tail from the xlsx export
        m = re.match(r"^(\d+)\s*[-/]\s*(\d+)$", tok)
        if m:
            a, b = m.group(1), m.group(2)
            if len(b) < len(a):                              # "5288-89" -> hi = 5289
                b = a[:len(a) - len(b)] + b
            lo, hi = int(a), int(b)
            if 0 <= hi - lo <= 200:                          # sane span only
                out.update(str(n) for n in range(lo, hi + 1))
            else:
                out.add(_canon(a))
        elif _canon(tok):
            out.add(_canon(tok))
    return {x for x in out if x}


def _ge_numbers(ge):
    """The matchable register numbers an ERP ge_no yields: ranges expand ("2381-82" -> 2381, 2382); a blank,
    non-numeric or single-digit ge_no (like "1") yields none — it can never be a gate-register number."""
    return {x for x in _expand(ge) if len(x) >= 2}


def _entry_dir(kind):
    return {"inward": "in", "outward": "out"}.get(kind, "")


def match_entries(con, cfg, as_of=None):
    """Rebuild gate_erp_links for every in/out entry that is saved (not a draft, not cancelled). Returns a summary
    {linked, waiting}. Read-only on the ERP."""
    g = cfg["gate_app"]
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    match_days = int(g.get("match_days", 3) or 3)
    entries = con.execute("SELECT id, kind, register_no, e_date FROM gate_entries "
                          "WHERE kind IN ('inward','outward') AND state IN ('saved','locked')").fetchall()
    # the ERP scan window must cover the ENTRIES themselves (the cut-over only governs gap list (b), not matching), so
    # an imported entry dated well before the cut-over still links. Earliest entry date - match_days, bounded ~400 days.
    edates = [str(e[3])[:10] for e in entries if e[3]]
    earliest = min(edates) if edates else as_of.isoformat()
    floor = (as_of - timedelta(days=400)).isoformat()
    lo = max(floor, (date.fromisoformat(earliest[:10]) - timedelta(days=match_days)).isoformat())
    hi = (as_of + timedelta(days=match_days)).isoformat()
    _passes, _by_gp, _by_ge = _erp_passes(con, cfg, lo, hi)
    by_ge = {}                                                # (canonical ge number, direction) -> [passes]
    for p in _passes:
        for num in _ge_numbers(p.get("ge_no")):               # the ERP ge_no can be a RANGE ("2381-82") -> 2381, 2382
            by_ge.setdefault((num, p["direction"]), []).append(p)
    linked = waiting = 0
    with con:
        con.execute("DELETE FROM gate_erp_links")                            # rebuilt from scratch each run
        for eid, kind, reg, edate in entries:
            direc = _entry_dir(kind)
            ed = str(edate or "")[:10]
            seen, rows = set(), []
            for num in _expand(reg):
                for p in by_ge.get((num, direc), []):
                    if p["gatepass_id"] in seen:
                        continue
                    if ed and p["gp_date"] and abs((date.fromisoformat(ed) - date.fromisoformat(p["gp_date"])).days) > match_days:
                        continue
                    seen.add(p["gatepass_id"])
                    rows.append((eid, p["gatepass_id"], p["gp_no"], p["ge_no"], p["type"], p["direction"],
                                 p["party"], p["vehicle"], p["gp_date"], _now()))
            if rows:
                con.executemany("INSERT OR REPLACE INTO gate_erp_links (entry_id, gatepass_id, gp_no, ge_no, gp_type, "
                                "direction, party, vehicle, gp_date, matched_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
                linked += 1
            else:
                waiting += 1
    return {"linked": linked, "waiting": waiting}


def links_for_entry(con, eid):
    return [{"gatepass_id": gid, "gp_no": gp, "ge_no": ge, "type": ty, "direction": d, "party": pa, "vehicle": ve,
             "gp_date": gd}
            for gid, gp, ge, ty, d, pa, ve, gd in con.execute(
                "SELECT gatepass_id, gp_no, ge_no, gp_type, direction, party, vehicle, gp_date FROM gate_erp_links "
                "WHERE entry_id=? ORDER BY gp_date, gatepass_id", (eid,))]


def links_by_entry(con):
    """{entry_id: [link, ...]} for all entries in one query (for the list screen)."""
    out = {}
    for gid, gp, ge, ty, d, pa, ve, gd, eid in con.execute(
            "SELECT gatepass_id, gp_no, ge_no, gp_type, direction, party, vehicle, gp_date, entry_id FROM gate_erp_links"):
        out.setdefault(eid, []).append({"gatepass_id": gid, "gp_no": gp, "ge_no": ge, "type": ty, "direction": d,
                                        "party": pa, "vehicle": ve, "gp_date": gd})
    return out


def entry_status(links):
    """A one-line status for an entry from its links: linked (with the slip summary) or waiting for the ERP."""
    if not links:
        return {"state": "waiting", "text": "waiting for ERP"}
    bits = []
    for l in links[:4]:
        who = " · ".join(x for x in (l.get("party"), l.get("vehicle")) if x)
        bits.append(f"{l.get('type') or 'GP'} {l.get('gp_no') or l.get('ge_no') or '?'}" + (f" · {who}" if who else ""))
    more = f" +{len(links) - 4} more" if len(links) > 4 else ""
    return {"state": "linked", "text": "✓ linked to ERP " + "; ".join(bits) + more, "links": links}


def gatepass_header(con, gatepass_id):
    """The slip header for one ERP gate pass (type / number / date / party / vehicle / driver), or None."""
    row = con.execute(
        "SELECT gatepass_id, gp_no, ge_no, gp_date, direction, type, "
        "COALESCE(party_name,''), COALESCE(vehicle,''), COALESCE(driver,'') "
        "FROM gate_passes WHERE gatepass_id=? LIMIT 1", (gatepass_id,)).fetchone()
    if not row:
        return None
    keys = ("gatepass_id", "gp_no", "ge_no", "gp_date", "direction", "type", "party", "vehicle", "driver")
    return dict(zip(keys, row))


def lines_for_gatepass(con, gatepass_id):
    """The item/qty lines of one ERP gate pass (one row per line), in item order."""
    keys = ("item_code", "item", "qty", "uom", "bags", "cones", "thaan", "contract_no", "beam_no")
    return [dict(zip(keys, r)) for r in con.execute(
        "SELECT item_code, item, qty, uom, bags, cones, thaan, contract_no, beam_no "
        "FROM gate_passes WHERE gatepass_id=? ORDER BY item_code", (gatepass_id,))]


def gatepass_ids_by_number(con, no, direc=""):
    """Gate-pass ids whose printed gp_no or ge_no matches `no` (optionally narrowed to a direction). A printed number
    can repeat across types/dates, so this may return several — the slip card then shows each. Lets the Gate tab and
    search rows (which carry a printed number, not the id) open the same GRN-with-photos card as the entries list."""
    no = str(no or "").strip()
    if not no:
        return []
    dirn = "in" if "in" in str(direc or "").lower() else ("out" if "out" in str(direc or "").lower() else "")
    sql = "SELECT DISTINCT gatepass_id FROM gate_passes WHERE (gp_no=? OR ge_no=?)"
    args = [no, no]
    if dirn:
        sql += " AND direction=?"
        args.append(dirn)
    return [r[0] for r in con.execute(sql + " ORDER BY gatepass_id", args)]


def slip_cards(con, gatepass_ids):
    """For each ERP gate pass id, its header + item lines + the gate photos linked to it (one card per slip). Skips an
    id with no gate_passes row. Used by the 'linked to ERP' chip and the Gate/search rows to open the GRN with photos."""
    seen, out = set(), []
    for gid in gatepass_ids:
        if not gid or gid in seen:
            continue
        seen.add(gid)
        h = gatepass_header(con, gid)
        if not h:
            continue
        h["lines"] = lines_for_gatepass(con, gid)
        h["photos"] = photos_for_gatepass(con, gid)
        out.append(h)
    return out


def photos_for_gatepass(con, gatepass_id):
    """Every gate photo linked to an ERP gate pass (via the entry that matched it) - for the Gate tab, approval cards
    and search. Returns [{role, drive_link, filename, entry_id, e_date}]."""
    return [{"role": role, "drive_link": link, "filename": fn, "entry_id": eid, "e_date": ed}
            for role, link, fn, eid, ed in con.execute(
                "SELECT p.role, p.drive_link, p.filename, p.entry_id, e.e_date FROM gate_erp_links k "
                "JOIN gate_app_photos p ON p.entry_id = k.entry_id "
                "JOIN gate_entries e ON e.id = k.entry_id "
                "WHERE k.gatepass_id=? ORDER BY p.id", (gatepass_id,))]


def photos_by_gatepass(con, ids=None):
    """{gatepass_id: [{role, drive_link, filename, entry_id}]} for a list of ERP slips (or all linked slips when ids is
    None). One query - for the Gate tab / approval cards / search to show a 📷 on a matched gate pass."""
    sql = ("SELECT k.gatepass_id, p.role, p.drive_link, p.filename, p.entry_id FROM gate_erp_links k "
           "JOIN gate_app_photos p ON p.entry_id = k.entry_id")
    args = ()
    if ids:
        ids = [str(i) for i in ids]
        sql += " WHERE k.gatepass_id IN (%s)" % ",".join("?" * len(ids))
        args = tuple(ids)
    sql += " ORDER BY p.id"
    out = {}
    for gid, role, link, fn, eid in con.execute(sql, args):
        out.setdefault(gid, []).append({"role": role, "drive_link": link, "filename": fn, "entry_id": eid})
    return out


def photos_by_number(con):
    """{"<dir>|<digits>": [photos]} keyed by BOTH the printed gp_no and the ge_no of each matched slip, so the views
    that show a printed number (gate register, search, approval cards) can find a slip's photos without its id."""
    out = {}
    for gp, ge, direc, role, link, fn, eid in con.execute(
            "SELECT k.gp_no, k.ge_no, k.direction, p.role, p.drive_link, p.filename, p.entry_id FROM gate_erp_links k "
            "JOIN gate_app_photos p ON p.entry_id = k.entry_id ORDER BY p.id"):
        photo = {"role": role, "drive_link": link, "filename": fn, "entry_id": eid}
        for no in (gp, ge):
            d = "".join(ch for ch in str(no or "") if ch.isdigit())
            if d:
                out.setdefault(f"{direc}|{d}", [])
                if photo not in out[f"{direc}|{d}"]:
                    out[f"{direc}|{d}"].append(photo)
    return out


def gaps(con, cfg, as_of=None):
    """The owner's two gap lists. (a) entries with photos but no ERP link, older than gap_hours; (b) ERP gate passes
    from the cut-over date with no gate photos. Returns {no_erp: [...], no_photo: [...], cutover: iso-or-None}."""
    g = cfg["gate_app"]
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    gh = g.get("gap_hours", 24)
    gap_hours = 24.0 if gh is None else float(gh)
    cutover = str(g.get("cutover_date") or "")[:10]
    linked_ids = {gid for (gid,) in con.execute("SELECT DISTINCT gatepass_id FROM gate_erp_links")}
    linked_entries = {eid for (eid,) in con.execute("SELECT DISTINCT entry_id FROM gate_erp_links")}
    cut = datetime.now() - timedelta(hours=gap_hours)
    no_erp = []                                                               # (a) photos, no ERP pass yet
    for eid, kind, reg, edate, created in con.execute(
            "SELECT id, kind, register_no, e_date, created_at FROM gate_entries "
            "WHERE kind IN ('inward','outward') AND state IN ('saved','locked') ORDER BY e_date DESC, id DESC"):
        if eid in linked_entries:
            continue
        try:
            old = datetime.fromisoformat(str(created)) <= cut
        except (ValueError, TypeError):
            old = True
        if old and con.execute("SELECT 1 FROM gate_app_photos WHERE entry_id=? LIMIT 1", (eid,)).fetchone():
            no_erp.append({"entry_id": eid, "kind": kind, "register_no": reg, "e_date": str(edate or "")[:10]})
    no_photo, no_ge = [], []                                                 # (b) ERP passes, no photos (from cut-over)
    if cutover:
        _passes, _by_gp, _by_ge = _erp_passes(con, cfg, cutover, as_of.isoformat())
        for p in _passes:
            if p["direction"] not in ("in", "out") or p["gatepass_id"] in linked_ids:
                continue
            row = {"gatepass_id": p["gatepass_id"], "gp_no": p["gp_no"], "ge_no": p["ge_no"], "type": p["type"],
                   "direction": p["direction"], "party": p["party"], "vehicle": p["vehicle"], "gp_date": p["gp_date"]}
            # a pass whose ge_no can't be a register number (blank, non-numeric, or a single digit like "1") can NEVER
            # match a photo - it is a data-quality finding, not a missing photo, so it goes in its own list.
            (no_photo if _ge_numbers(p["ge_no"]) else no_ge).append(row)
    return {"no_erp": no_erp, "no_photo": no_photo, "no_ge": no_ge, "cutover": cutover or None}


def morning_line(con, cfg, as_of=None):
    """A morning-summary line only when a gap exists: unlinked gate photos and/or ERP passes with no photo."""
    if not con.execute("SELECT 1 FROM gate_entries LIMIT 1").fetchone():
        return ""
    gp = gaps(con, cfg, as_of)
    bits = []
    if gp["no_erp"]:
        bits.append(f"{len(gp['no_erp'])} gate photo set(s) with no ERP gate pass (24h+)")
    if gp["no_photo"]:
        bits.append(f"{len(gp['no_photo'])} ERP gate pass(es) with no photo")
    if gp.get("no_ge"):
        bits.append(f"{len(gp['no_ge'])} ERP pass(es) with no GE no")
    return "🚪 Gate: " + "; ".join(bits) if bits else ""
