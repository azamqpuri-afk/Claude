"""
Gate register vs ERP (0.25.6 item 12).

The mill's gate app logs every vehicle in/out into a Google Sheet ("Factory Entry Log"): one worksheet per direction
(Inward Log / Outward Log), one ROW per item line. We read it READ-ONLY (Drive files.export -> xlsx, so the Sheets API
need not be enabled on the service account's project), group the rows into gate ENTRIES (same Register # + Date on a
tab), and cross-check each entry against the ERP's own gate passes. Three lists come out - register entries with no ERP
pass, ERP passes with no register entry, and matched pairs whose party / vehicle / quantity disagree - plus a staleness
banner for when the gate app goes quiet. Nothing is written to the sheet or the ERP; only our gate_register_checks table.

Generic: the sheet id, the tab names, the column headers and every tolerance live in [gate_register] config, never here.
"""

import json
import re
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher

from .reports import Report
from .dates import dmy
from . import store

STATE_KEY = "gate_register"


def enabled(cfg):
    try:
        g = cfg["gate_register"]
        return bool(g.get("enabled") and g.get("sheet_id"))
    except Exception:
        return False


def _norm(s):
    return " ".join(str(s or "").strip().upper().split())


def _digits(s):
    return re.sub(r"\D", "", str(s or ""))


def _veh(s):
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _num(v):
    if v is None:
        return 0.0
    try:
        return float(re.sub(r"[^\d.\-]", "", str(v)) or 0)
    except (TypeError, ValueError):
        return 0.0


def _has_col(con, table, col):
    try:
        return any(r[1] == col for r in con.execute(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def _cell(v):
    """A sheet cell as clean text. openpyxl gives whole numbers as floats ('8475.0', '811.0'); drop the '.0' so a
    plate / gate-pass number reads as the mill wrote it."""
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def _to_date(v):
    """A cell -> ISO date string (first 10 chars) or None. Handles datetime/date objects and common text formats."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%d/%m/%y", "%d-%b-%Y", "%d %b %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 4], fmt).date().isoformat()
        except ValueError:
            continue
    return s[:10] if re.match(r"\d{4}-\d{2}-\d{2}", s) else None


def _plate(s):
    """A normalised vehicle plate (UPPER, letters+digits only) when the text LOOKS like a plate (2-4 letters + 2-5
    digits), else None. Names ('Sajid'), 'By Hand', 'Tm' and the like are not plates, so they never match or mismatch."""
    n = re.sub(r"[^A-Z0-9]", "", str(s or "").upper())
    letters = sum(c.isalpha() for c in n)
    digits = sum(c.isdigit() for c in n)
    if 2 <= letters <= 4 and 2 <= digits <= 5 and letters + digits == len(n):
        return n
    return None


def _party_tokens(s, strip, aliases):
    """Significant tokens of a party name: UPPER, punctuation split out, generic words (strip) and single letters
    dropped, transliteration aliases applied (DHAKA->DACCA)."""
    out = []
    for w in re.sub(r"[^A-Z0-9]+", " ", str(s or "").upper()).split():
        w = aliases.get(w, w)
        if w in strip or len(w) <= 1:
            continue
        out.append(w)
    return out


def _party_sim(a, b, strip, aliases):
    """Similarity (0..1) of two party names once the generic words are stripped: the better of token-set overlap
    (Jaccard) and a character ratio, so 'Perfect Hardware' ~ 'PERFECT HARDWARE STORE' and 'Dhaka' ~ 'DACCA' score high."""
    ta, tb = _party_tokens(a, strip, aliases), _party_tokens(b, strip, aliases)
    if not ta or not tb:
        return 0.0
    ja = len(set(ta) & set(tb)) / len(set(ta) | set(tb))
    sm = SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    return max(ja, sm)


def _initials_match(short, full, strip, aliases):
    """True when a short register name (2-5 letters) is the initials of the ERP name's significant words, e.g.
    'HTB' = Haji Taj Babu."""
    sa = re.sub(r"[^A-Z]", "", "".join(_party_tokens(short, strip, aliases)))   # strip generic words off the short name too
    if not (2 <= len(sa) <= 5):
        return False
    toks = _party_tokens(full, strip, aliases)
    init = "".join(t[0] for t in toks)
    return bool(init) and init.startswith(sa)                # the register initials are a PREFIX of the ERP initials


def _lev_le1(a, b):
    """Levenshtein distance <= 1 (one substitution, insertion or deletion). For catching plate typos (BFR vs BFQ)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(x != y for x, y in zip(a, b)) == 1
    if la < lb:
        a, b, la, lb = b, a, lb, la                      # a is the longer
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            i += 1
    return True


def _plate_tokens(s):
    """Every plate-like token in a vehicle field (it may list several, comma/slash separated): a real plate (2-4
    letters + 2-5 digits) or a bare digit group (2-5 digits, e.g. '8475'). Normalised UPPER, punctuation removed."""
    s = re.sub(r"(\d)\.0\b", r"\1", str(s or ""))        # 8475.0 -> 8475 (openpyxl numeric cell)
    out = []
    for raw in re.split(r"[,/;]+|\s{2,}", s):
        n = re.sub(r"[^A-Z0-9]", "", raw.upper())
        if _plate(raw) or re.fullmatch(r"\d{2,5}", n):
            out.append(n)
    if not out:                                          # single token without separators
        n = re.sub(r"[^A-Z0-9]", "", s.upper())
        if _plate(s) or re.fullmatch(r"\d{2,5}", n):
            out.append(n)
    return out


def _pl_match(x, y):
    if _lev_le1(x, y):
        return True
    dx, dy = _digits(x), _digits(y)                      # a digits-only field matches a plate's digit part
    return bool(dx and dx == dy and (x == dx or y == dy))


def _veh_match(a, b):
    """True when two vehicle fields share a plate (typo-tolerant, order-insensitive, as sets)."""
    ta, tb = _plate_tokens(a), _plate_tokens(b)
    return bool(ta and tb and any(_pl_match(x, y) for x in ta for y in tb))


def _veh_conflict(a, b):
    """True when BOTH fields are plates yet share none - a genuine vehicle mismatch (not a typo, not a name)."""
    ta, tb = _plate_tokens(a), _plate_tokens(b)
    return bool(ta and tb and not any(_pl_match(x, y) for x in ta for y in tb))


def _real_plates(s):
    return [t for t in _plate_tokens(s) if any(c.isalpha() for c in t)]   # full plates (letters+digits), not digits-only


def _veh_strong(a, b):
    """True when both sides share a FULL plate (letters+digits, typo-tolerant) - i.e. the vehicle match does NOT rely
    on a bare digits-only field, which is weak on its own."""
    ta, tb = _real_plates(a), _real_plates(b)
    return bool(ta and tb and any(_lev_le1(x, y) for x in ta for y in tb))


def _is_fabric(typ):
    t = str(typ or "").lower()
    return "fabric" in t or "ogp" in t or "igp" in t


def _daydiff(a, b):
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days)
    except Exception:
        return None


# ---- read the sheet (Drive export -> xlsx) --------------------------------------------------------

def _drive(cfg):
    """A read-only Drive v3 service, or (None, reason). Shares the gate / folding service account when none is set."""
    g = cfg["gate_register"]
    cred = g.get("credentials_file") or cfg["gate"].get("credentials_file") or cfg["folding"].get("credentials_file")
    if not cred:
        return None, "no Drive credentials_file configured"
    try:
        from google.oauth2 import service_account  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
    except Exception:
        return None, "google-api-python-client is not installed"
    try:
        creds = service_account.Credentials.from_service_account_file(
            cfg.path(cred) if hasattr(cfg, "path") else cred,
            scopes=["https://www.googleapis.com/auth/drive.readonly"])
        return build("drive", "v3", credentials=creds, cache_discovery=False), None
    except Exception as e:
        return None, f"Drive auth failed: {str(e)[:150]}"


def _rows_from_sheet(ws):
    """An openpyxl worksheet -> [row dicts keyed by the header text]. The first non-empty row is the header."""
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    header = [(_norm(h), h) for h in rows[0]]
    out = []
    for r in rows[1:]:
        if not any(c not in (None, "") for c in r):
            continue
        out.append({hn: (r[i] if i < len(r) else None) for i, (hn, _h) in enumerate(header)})
    return out


def fetch(cfg):
    """Read the configured tabs of the gate-register sheet, READ-ONLY. Returns ({tab_name: [row dicts]}, reason). On
    any failure (module off, no creds, Drive error) the reason is set and the sheets are empty - never raises."""
    if not enabled(cfg):
        return {}, "gate_register is off or no sheet_id"
    g = cfg["gate_register"]
    svc, reason = _drive(cfg)
    if reason:
        return {}, reason
    try:
        import io
        import openpyxl  # type: ignore
        data = svc.files().export(
            fileId=g["sheet_id"],
            mimeType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet").execute()
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:
        return {}, f"could not export the sheet: {str(e)[:150]}"
    sheets = {}
    tabs = [g.get("inward_tab"), g.get("outward_tab")]
    if g.get("include_drafts", True) and g.get("pending_tab"):
        tabs.append(g.get("pending_tab"))                   # the gate app now queues new entries here as drafts
    for tab in tabs:
        if tab and tab in wb.sheetnames:
            sheets[tab] = _rows_from_sheet(wb[tab])
    return sheets, (None if sheets else "no matching tabs in the sheet")


# ---- group rows into gate entries -----------------------------------------------------------------

def _col(cfg):
    """canonical field -> NORMALISED header, from [gate_register].columns."""
    cols = cfg["gate_register"].get("columns") or {}
    return {k: _norm(v) for k, v in cols.items()}


def _entries(cfg, sheets):
    """Group the sheet rows into gate entries: one per (tab, Register #, Date), summing meters/pieces/qty and taking
    the first non-empty party / vehicle / gp_no / erp_no / timestamp. direction comes from the tab. Returns the entry
    list and the newest entry date seen (for the staleness banner)."""
    g = cfg["gate_register"]
    col = _col(cfg)
    tab_dir = {_norm(g.get("inward_tab")): "in", _norm(g.get("outward_tab")): "out"}
    pending_norm = _norm(g.get("pending_tab"))

    def val(row, field):
        return row.get(col.get(field, "__none__"))

    groups = {}
    newest = None
    logkeys = set()
    for tab, rows in (sheets or {}).items():
        if _norm(tab) == pending_norm:                      # the Pending Queue is JSON-per-row -> handled below
            continue
        direction = tab_dir.get(_norm(tab), "")
        for row in rows:
            d = _to_date(val(row, "date"))
            reg = _cell(val(row, "register_no"))
            key = (direction, reg, d)
            if not reg and not d:
                continue
            e = groups.get(key)
            if e is None:
                e = groups[key] = {"direction": direction, "reg_no": reg, "date": d, "gp_no": "", "erp_no": "",
                                   "party": "", "vehicle": "", "timestamp": "", "meters": 0.0, "pieces": 0.0,
                                   "qty": 0.0, "lines": 0}
            for f in ("gp_no", "erp_no", "party", "vehicle", "timestamp"):
                if not e[f] and _cell(val(row, f)):
                    e[f] = _cell(val(row, f))
            for f in ("meters", "pieces", "qty"):
                e[f] += _num(val(row, f))
            e["lines"] += 1
            logkeys.add((direction, reg, d))
            if d and (newest is None or d > newest):
                newest = d
    entries = list(groups.values())
    if g.get("include_drafts", True) and pending_norm:       # the Pending Queue drafts count as entries too
        for tab, rows in (sheets or {}).items():
            if _norm(tab) != pending_norm:
                continue
            for e, ed in _pending_entries(g, rows):
                if (e["direction"], e["reg_no"], e["date"]) in logkeys:
                    continue                                 # already written to the logs -> not a separate draft
                entries.append(e)
                if ed and (newest is None or ed > newest):
                    newest = ed
    return entries, newest


def _pending_entries(g, rows):
    """Parse the gate app's Pending Queue DRAFT rows (JSON in the Data column) into gate entries. Each: direction from
    data.direction (fallback the Type tab), date, register no (data.registerNo / entry.registerNo), and the gp no /
    party / vehicle(s) / items from data.entry. An EMPTY-OCR draft still counts (date + register + photos link) so it
    doesn't wrongly trigger the ERP-only check; it is flagged 'unread' to open the photos."""
    type_dir = {"INWARD LOG": "in", "OUTWARD LOG": "out"}
    out = []
    for row in rows:
        if _norm(row.get("STATUS")) != "DRAFT":
            continue
        try:
            d = json.loads(row.get("DATA")) if row.get("DATA") else {}
        except (ValueError, TypeError):
            d = {}
        entry = d.get("entry") or {}
        direction = str(d.get("direction") or "").strip().lower()
        direction = "in" if direction.startswith("in") else ("out" if direction.startswith("out") else type_dir.get(_norm(row.get("TYPE")), ""))
        ed = _to_date(d.get("date"))
        reg = _cell(d.get("registerNo") or entry.get("registerNo"))
        if not reg and not ed:
            continue
        vehs = entry.get("vehicleNos") or ([entry.get("vehicleNo")] if entry.get("vehicleNo") else [])
        vehicle = ", ".join(v for v in (str(x).strip() for x in vehs) if v)
        items = entry.get("items") or []
        party = str(entry.get("party") or "").strip()
        e = {"direction": direction, "reg_no": reg, "date": ed, "gp_no": _cell(entry.get("gatePassNo")), "erp_no": "",
             "party": party, "vehicle": vehicle, "timestamp": _cell(row.get("TIMESTAMP")),
             "meters": sum(_num(i.get("meters")) for i in items), "pieces": sum(_num(i.get("pieces")) for i in items),
             "qty": sum(_num(i.get("quantity")) for i in items), "lines": len(items),
             "draft": True, "unread": not (party or vehicle or items), "photos_url": str(d.get("photosUrl") or "")}
        out.append((e, ed))
    return out


# ---- the ERP gate passes --------------------------------------------------------------------------

def _crosses(typ, wanted):
    if not wanted:
        return True
    t = str(typ or "").lower()
    return any(str(w).lower() in t for w in wanted)


def _erp_passes(con, cfg, lo, hi):
    """ERP gate passes grouped by gatepass_id within [lo, hi], of the types that physically cross the gate. Each pass:
    gatepass_id, gp_no, ge_no, gp_date, direction (in/out), type, party, vehicle, qty, meters. Indexes by gp-no digits
    and ge-no digits (per direction) for matching."""
    wanted = cfg["gate_register"].get("erp_types") or []
    cons_col = next((c for c in (cfg["gate_register"].get("consignee_fields") or []) if _has_col(con, "gate_passes", c)), None)
    sel = "gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, item, qty, uom"
    sel += f", {cons_col}" if cons_col else ", NULL"
    passes = {}
    try:
        for gid, gpno, geno, gdate, direc, typ, party, veh, item, qty, uom, cons in con.execute(
                f"SELECT {sel} FROM gate_passes"):
            gd = str(gdate)[:10] if gdate else None
            if gd and ((lo and gd < lo) or (hi and gd > hi)):
                continue
            if not _crosses(typ, wanted):
                continue
            p = passes.get(gid)
            if p is None:
                dirn = "in" if "in" in str(direc or "").lower() else ("out" if "out" in str(direc or "").lower() else str(direc or "").lower())
                p = passes[gid] = {"gatepass_id": gid, "gp_no": gpno, "ge_no": geno, "gp_date": gd, "direction": dirn,
                                   "type": typ, "party": party, "consignee": cons or "", "vehicle": veh,
                                   "qty": 0.0, "meters": 0.0}
            p["qty"] += (qty or 0)
            if "m" in str(uom or "").lower():                # metres line (uom like 'm' / 'mtr' / 'meters')
                p["meters"] += (qty or 0)
    except Exception:
        return [], {}, {}
    by_gp, by_ge = {}, {}
    for p in passes.values():
        if p["gp_no"]:
            by_gp.setdefault((_digits(p["gp_no"]), p["direction"]), []).append(p)
        if p["ge_no"]:
            by_ge.setdefault((_digits(p["ge_no"]), p["direction"]), []).append(p)
    return list(passes.values()), by_gp, by_ge


# ---- match + assemble -----------------------------------------------------------------------------

def assemble(con, cfg, sheets, as_of=None):
    """Cross-check the register entries (grouped from `sheets`) against the ERP gate passes. Returns a dict with the
    three lists (register_only, erp_only, mismatches), the ok count, the newest register date and a staleness banner.
    Pure: no DB writes, no Drive calls (so it is unit-testable with a synthetic `sheets`)."""
    g = cfg["gate_register"]
    today = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    lookback = int(g.get("lookback_days", 14) or 14)
    lo = (today - timedelta(days=lookback)).isoformat()
    hi = today.isoformat()
    gp_days = int(g.get("gp_match_days", 3) or 3)
    veh_days = int(g.get("vehicle_match_days", 2) or 2)
    pm_days = int(g.get("party_match_days", 1) or 1)
    fuzzy = float(g.get("party_fuzzy", 0.7) or 0.7)
    pm_below = float(g.get("party_mismatch_below", 0.5) or 0.5)
    tol = float(g.get("qty_tol_pct", 2.0) or 0)
    stale_days = int(g.get("stale_days", 3) or 3)
    gp_out_only = bool(g.get("gp_key_outward_only", True))
    strip = {str(w).upper() for w in (g.get("party_strip") or [])}
    aliases = {str(k).upper(): str(v).upper() for k, v in (g.get("party_aliases") or {}).items()}
    generic = {_norm(x) for x in (g.get("generic_parties") or [])}   # ERP cash accounts that never party-mismatch

    def pnames(p):
        return [n for n in (p.get("party"), p.get("consignee")) if n]   # the ERP party AND its consignee / deliver-to

    def pmatch(a, p):
        # the register party refers to this pass's party OR its consignee: stripped similarity or an initials prefix.
        # A GENERIC account (cash sale) is NOT a positive match - it only suppresses the mismatch flag below.
        for b in pnames(p):
            if _party_sim(a, b, strip, aliases) >= fuzzy or _initials_match(a, b, strip, aliases) \
                    or _initials_match(b, a, strip, aliases):
                return True
        return False

    def party_differs(a, p):
        # a REAL party difference: not a spelling/abbreviation/initials variant of the party OR consignee, not a
        # generic account, and not a name that reduces to no significant token (paired on a stronger key then).
        names = pnames(p)
        if not a or not names or any(_norm(n) in generic for n in names) or _norm(a) in generic:
            return False
        if pmatch(a, p):
            return False
        if not _party_tokens(a, strip, aliases) or not any(_party_tokens(n, strip, aliases) for n in names):
            return False
        return min(_party_sim(a, n, strip, aliases) for n in names) < pm_below

    entries, newest = _entries(cfg, sheets)
    entries = [e for e in entries if e["date"] and lo <= e["date"] <= hi]
    passes, by_gp, by_ge = _erp_passes(con, cfg, lo, hi)
    used = set()                                            # gatepass_ids already matched to a register entry

    def within(p, ed, days):
        if not ed or not p["gp_date"]:
            return True
        dd = _daydiff(p["gp_date"], ed)
        return dd is None or dd <= days

    def id_match(e, p):
        if e["erp_no"] and _digits(e["erp_no"]) and _digits(e["erp_no"]) in (_digits(p["gp_no"]), _digits(p["ge_no"])):
            return True
        return bool(e["gp_no"] and _digits(e["gp_no"]) and (e["direction"] == "out" or not gp_out_only)
                    and _digits(e["gp_no"]) == _digits(p["gp_no"]))

    def both_disagree(e, p):
        # both party AND vehicle are known on both sides and both disagree -> not the same movement, never a pair
        return party_differs(e["party"], p) and _veh_conflict(e["vehicle"], p["vehicle"])

    # ---- phase A: the best 1:1 assignment (global best-first; each side taken at most once) ----
    cands = []
    for ei, e in enumerate(entries):
        ed = e["date"]
        for p in passes:
            cross = p["direction"] != e["direction"]
            idm = (not cross) and id_match(e, p) and within(p, ed, gp_days)
            vm = _veh_match(e["vehicle"], p["vehicle"]) and within(p, ed, veh_days)
            if vm and not _veh_strong(e["vehicle"], p["vehicle"]):   # a DIGITS-ONLY vehicle hit is weak: require the
                ddv = _daydiff(p["gp_date"], ed)                     # party or the date (±1) to agree as well
                vm = pmatch(e["party"], p) or (ddv is not None and ddv <= 1)
            pm_ = pmatch(e["party"], p) and within(p, ed, pm_days)
            if not (idm or vm or pm_) or both_disagree(e, p):
                continue
            dd = _daydiff(p["gp_date"], ed) or 0
            score = (100 if idm else 0) + (50 if vm else 0) + (20 if pm_ else 0) + (0 if cross else 5) - dd * 0.1
            cands.append((score, dd, ei, p["gatepass_id"], p, cross))
    pair = {}                                               # entry index -> (primary pass, cross)
    for score, dd, ei, gid, p, cross in sorted(cands, key=lambda c: (-c[0], c[1])):
        if ei in pair or gid in used:
            continue
        pair[ei] = (p, cross)
        used.add(gid)

    # ---- phase B: attach the LEFTOVER passes to an already-paired entry (one truck, several documents) ----
    extra = {ei: [] for ei in pair}
    for p in passes:
        if p["gatepass_id"] in used:
            continue
        best = None
        for ei, (prim, _c) in pair.items():
            e = entries[ei]
            if p["direction"] != e["direction"]:
                continue
            dd = _daydiff(p["gp_date"], e["date"])
            if dd is None or dd > 1:
                continue
            ok_attach = _veh_match(e["vehicle"], p["vehicle"]) if _plate_tokens(p["vehicle"]) else pmatch(e["party"], p)
            if ok_attach and (best is None or dd < best[1]):
                best = (ei, dd)
        if best:
            extra[best[0]].append(p)
            used.add(p["gatepass_id"])

    register_only, mismatches, ok = [], [], 0
    for ei, e in enumerate(entries):
        if ei not in pair:
            register_only.append(_row("register_only", e, None, []))
            continue
        primary, cross = pair[ei]
        ms = [primary] + extra.get(ei, [])
        m = dict(primary)                                   # the primary pass for display; metres summed over the docs
        m["meters"] = sum(p["meters"] for p in ms if _is_fabric(p["type"]))
        diffs = []
        if cross:
            diffs.append("direction")
        if e["party"] and all(party_differs(e["party"], p) for p in ms):           # differs from EVERY attached party
            diffs.append("party")
        if all(_veh_conflict(e["vehicle"], p["vehicle"]) for p in ms):             # both plates, shares none with any doc
            diffs.append("vehicle")
        fabric_m = m["meters"]
        if fabric_m and e["meters"] and abs(e["meters"] - fabric_m) > fabric_m * tol / 100.0:   # fabric metres only
            diffs.append("meters")
        row = _row("mismatch" if diffs else "ok", e, m, diffs)
        row["docs"] = len(ms)
        if diffs:
            mismatches.append(row)
        else:
            ok += 1

    # ERP-only: crossing passes in the window with no register entry. Honour staleness - do not flag passes dated after
    # the register's last entry (the gate app simply stopped logging), only up to the newest register date.
    erp_only = []
    for p in passes:
        if p["gatepass_id"] in used:
            continue
        if newest and p["gp_date"] and p["gp_date"] > newest:
            continue
        erp_only.append(_row("erp_only", None, p, []))

    banner = None
    if newest and (_daydiff(hi, newest) or 0) > stale_days:
        banner = f"Gate register not updated since {dmy(newest)} — ERP passes after that date are not listed as missing."
    elif not entries and enabled(cfg):
        banner = "No gate-register entries in the window."
    return {"register_only": register_only, "erp_only": erp_only, "mismatches": mismatches, "ok": ok,
            "newest": newest, "banner": banner, "window": {"from": lo, "to": hi}}


def _row(kind, e, p, diffs):
    e = e or {}
    p = p or {}
    return {"check_id": _check_id(kind, e, p), "kind": kind, "direction": (e.get("direction") or p.get("direction") or ""),
            "reg_no": e.get("reg_no", ""), "gp_no": (e.get("gp_no") or p.get("gp_no") or ""),
            "erp_no": e.get("erp_no", ""), "gatepass_id": str(p.get("gatepass_id") or ""),
            "entry_date": e.get("date"), "gp_date": p.get("gp_date"),
            "party": e.get("party", ""), "erp_party": p.get("party", ""),
            "vehicle": e.get("vehicle", ""), "erp_vehicle": p.get("vehicle", ""),
            "reg_meters": round(e.get("meters", 0) or 0, 1), "erp_meters": round(p.get("meters", 0) or 0, 1),
            "reg_pieces": round(e.get("pieces", 0) or 0, 1), "reg_qty": round(e.get("qty", 0) or 0, 1),
            "erp_qty": round(p.get("qty", 0) or 0, 1), "type": p.get("type", ""), "diffs": diffs,
            "draft": bool(e.get("draft")), "unread": bool(e.get("unread")), "photos_url": e.get("photos_url", "")}


def _check_id(kind, e, p):
    if kind == "erp_only":
        return f"erp|{p.get('gatepass_id')}"
    return f"{e.get('direction') or '?'}|{e.get('reg_no') or ''}|{e.get('date') or ''}"


# ---- persist + views ------------------------------------------------------------------------------

_COLS = ("check_id", "kind", "direction", "reg_no", "gp_no", "erp_no", "gatepass_id", "entry_date", "gp_date",
         "party", "erp_party", "vehicle", "erp_vehicle", "reg_meters", "erp_meters", "reg_pieces", "reg_qty",
         "erp_qty", "type")


def refresh(con, cfg, as_of=None, sheets=None):
    """One tick: read the sheet (unless `sheets` is injected for a test), assemble the checks, replace the table and
    save the banner/counts to state. Returns {ok, counts/reason}. Read-only against Drive and the ERP."""
    if not enabled(cfg):
        return {"ok": False, "reason": "gate_register is off"}
    reason = None
    if sheets is None:
        sheets, reason = fetch(cfg)
        if reason and not sheets:
            store.set_state(con, STATE_KEY, {"ok": False, "reason": reason, "at": datetime.now().isoformat(timespec="seconds")})
            return {"ok": False, "reason": reason}
    d = assemble(con, cfg, sheets, as_of)
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    checks = d["register_only"] + d["mismatches"] + d["erp_only"]
    with con:
        con.execute("DELETE FROM gate_register_checks")
        for c in checks:
            con.execute(
                f"INSERT INTO gate_register_checks ({','.join(_COLS)}, diffs_json, created_at) "
                f"VALUES ({','.join('?' for _ in _COLS)},?,?)",
                tuple(c.get(k) for k in _COLS) + (json.dumps(c.get("diffs") or []), now))
    counts = {"register_only": len(d["register_only"]), "erp_only": len(d["erp_only"]),
              "mismatches": len(d["mismatches"]), "ok": d["ok"]}
    store.set_state(con, STATE_KEY, {"ok": True, "at": now, "banner": d["banner"], "newest": d["newest"],
                                     "counts": counts, "window": d["window"]})
    return {"ok": True, **counts, "banner": d["banner"]}


def view(con, cfg, as_of=None, audience="all"):
    """The stored checks grouped into the three lists, with the banner and counts from the last tick."""
    st = store.get_state(con, STATE_KEY, {}) or {}
    groups = {"register_only": [], "erp_only": [], "mismatch": []}
    try:
        for row in con.execute(f"SELECT {','.join(_COLS)}, diffs_json FROM gate_register_checks "
                               "ORDER BY entry_date DESC, gp_date DESC"):
            d = dict(zip(_COLS, row))
            try:
                d["diffs"] = json.loads(row[len(_COLS)] or "[]")
            except (ValueError, TypeError):
                d["diffs"] = []
            if d["kind"] in groups:
                groups[d["kind"]].append(d)
    except Exception:
        pass
    counts = st.get("counts") or {"register_only": len(groups["register_only"]), "erp_only": len(groups["erp_only"]),
                                  "mismatches": len(groups["mismatch"]), "ok": 0}
    return {"register_only": groups["register_only"], "erp_only": groups["erp_only"], "mismatches": groups["mismatch"],
            "banner": st.get("banner"), "counts": counts, "updated_at": st.get("at"), "newest": st.get("newest"),
            "ok_sheet": st.get("ok", True), "reason": st.get("reason")}


def count_line(con, cfg):
    """A one-line gate-register summary for the morning push, or None when nothing needs a look / module off."""
    if not enabled(cfg):
        return None
    st = store.get_state(con, STATE_KEY, {}) or {}
    c = st.get("counts") or {}
    n = (c.get("register_only", 0) or 0) + (c.get("erp_only", 0) or 0) + (c.get("mismatches", 0) or 0)
    if st.get("banner"):
        return "🚪 " + str(st["banner"]).split(" — ")[0]    # the banner already reads "Gate register not updated since …"
    if not n:
        return None
    return (f"🚪 Gate register vs ERP: {c.get('register_only', 0)} not in ERP, {c.get('erp_only', 0)} not in register, "
            f"{c.get('mismatches', 0)} mismatched.")


def report(con, cfg, as_of=None):
    """The register-vs-ERP review as a downloadable Report (PDF / CSV / Excel)."""
    d = view(con, cfg, as_of)
    cols = ["Issue", "Dir", "Reg #", "Gate pass", "ERP #", "Date", "Party", "ERP party", "Vehicle", "Meters",
            "ERP meters", "Note"]
    label = {"register_only": "not in ERP", "erp_only": "not in register", "mismatch": "mismatch"}
    rows = []
    for c in d["mismatches"] + d["register_only"] + d["erp_only"]:
        rows.append([label.get(c["kind"], c["kind"]), c["direction"], c["reg_no"], c["gp_no"], c["erp_no"],
                     c["entry_date"] or c["gp_date"] or "", c["party"], c["erp_party"], c["vehicle"] or c["erp_vehicle"],
                     c["reg_meters"], c["erp_meters"], ", ".join(c["diffs"]) if c["diffs"] else ""])
    cc = d["counts"]
    summary = ["Gate register (the gate app's Factory Entry Log) vs the ERP gate passes. Read-only on both sides.",
               f"{cc.get('register_only', 0)} register entries not in the ERP, {cc.get('erp_only', 0)} ERP passes not "
               f"in the register, {cc.get('mismatches', 0)} mismatched, {cc.get('ok', 0)} clean."]
    if d.get("banner"):
        summary.append(d["banner"])
    return Report("Gate register vs ERP", cols, rows, summary)
