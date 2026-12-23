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


def _party_match(a, b, thr):
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    if SequenceMatcher(None, na, nb).ratio() >= thr:
        return True
    ta, tb = set(na.split()), set(nb.split())           # token overlap (Jaccard) for reordered / partial names
    return bool(ta and tb and len(ta & tb) / len(ta | tb) >= thr)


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
    for tab in (g.get("inward_tab"), g.get("outward_tab")):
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

    def val(row, field):
        return row.get(col.get(field, "__none__"))

    groups = {}
    newest = None
    for tab, rows in (sheets or {}).items():
        direction = tab_dir.get(_norm(tab), "")
        for row in rows:
            d = _to_date(val(row, "date"))
            reg = str(val(row, "register_no") or "").strip()
            key = (direction, reg, d)
            if not reg and not d:
                continue
            e = groups.get(key)
            if e is None:
                e = groups[key] = {"direction": direction, "reg_no": reg, "date": d, "gp_no": "", "erp_no": "",
                                   "party": "", "vehicle": "", "timestamp": "", "meters": 0.0, "pieces": 0.0,
                                   "qty": 0.0, "lines": 0}
            for f in ("gp_no", "erp_no", "party", "vehicle", "timestamp"):
                if not e[f] and val(row, f) not in (None, ""):
                    e[f] = str(val(row, f)).strip()
            for f in ("meters", "pieces", "qty"):
                e[f] += _num(val(row, f))
            e["lines"] += 1
            if d and (newest is None or d > newest):
                newest = d
    return list(groups.values()), newest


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
    passes = {}
    try:
        for gid, gpno, geno, gdate, direc, typ, party, veh, item, qty, uom in con.execute(
                "SELECT gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, item, qty, uom FROM gate_passes"):
            gd = str(gdate)[:10] if gdate else None
            if gd and ((lo and gd < lo) or (hi and gd > hi)):
                continue
            if not _crosses(typ, wanted):
                continue
            p = passes.get(gid)
            if p is None:
                dirn = "in" if "in" in str(direc or "").lower() else ("out" if "out" in str(direc or "").lower() else str(direc or "").lower())
                p = passes[gid] = {"gatepass_id": gid, "gp_no": gpno, "ge_no": geno, "gp_date": gd, "direction": dirn,
                                   "type": typ, "party": party, "vehicle": veh, "qty": 0.0, "meters": 0.0}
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
    pm_days = int(g.get("party_match_days", 1) or 1)
    fuzzy = float(g.get("party_fuzzy", 0.8) or 0.8)
    tol = float(g.get("qty_tol_pct", 2.0) or 0)
    stale_days = int(g.get("stale_days", 3) or 3)

    entries, newest = _entries(cfg, sheets)
    entries = [e for e in entries if e["date"] and lo <= e["date"] <= hi]
    passes, by_gp, by_ge = _erp_passes(con, cfg, lo, hi)
    used = set()                                            # gatepass_ids already matched to a register entry

    def pick(cands, ed):
        cands = [p for p in cands if p["gatepass_id"] not in used]
        if not cands:
            return None
        if ed:
            def dd(p):
                x = _daydiff(p["gp_date"], ed) if p["gp_date"] else None
                return 99 if x is None else x
            cands = sorted(cands, key=dd)
        return cands[0]

    def match(e):
        ed, dr = e["date"], e["direction"]
        if e["erp_no"]:                                     # key 1: the ERP # written on the entry
            dg = _digits(e["erp_no"])
            m = pick((by_gp.get((dg, dr)) or []) + (by_ge.get((dg, dr)) or []), ed)
            if m:
                return m
        def within(p, days):
            if not ed or not p["gp_date"]:
                return True
            dd = _daydiff(p["gp_date"], ed)
            return dd is None or dd <= days
        if e["gp_no"]:                                      # key 2: Gate-Pass # digits + direction, within gp_match_days
            cand = [p for p in (by_gp.get((_digits(e["gp_no"]), dr)) or []) if within(p, gp_days)]
            m = pick(cand, ed)
            if m:
                return m
        # key 3: party (fuzzy) + direction + date +-party_match_days, vehicle as the tie-break
        cand = [p for p in passes if p["gatepass_id"] not in used and p["direction"] == dr
                and _party_match(e["party"], p["party"], fuzzy) and within(p, pm_days)]
        if len(cand) > 1 and e["vehicle"]:
            veh = [p for p in cand if p["vehicle"] and _veh(p["vehicle"]) == _veh(e["vehicle"])]
            cand = veh or cand
        return pick(cand, ed)

    register_only, mismatches, ok = [], [], 0
    for e in entries:
        m = match(e)
        if m is None:
            register_only.append(_row("register_only", e, None, []))
            continue
        used.add(m["gatepass_id"])
        diffs = []
        if e["party"] and m["party"] and not _party_match(e["party"], m["party"], fuzzy):
            diffs.append("party")
        if e["vehicle"] and m["vehicle"] and _veh(e["vehicle"]) != _veh(m["vehicle"]):
            diffs.append("vehicle")
        base = m["meters"] or m["qty"]
        reg_amt = e["meters"] or e["qty"]
        if base and reg_amt and abs(reg_amt - base) > base * tol / 100.0:
            diffs.append("qty")
        if diffs:
            mismatches.append(_row("mismatch", e, m, diffs))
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
            "erp_qty": round(p.get("qty", 0) or 0, 1), "type": p.get("type", ""), "diffs": diffs}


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
        return f"🚪 Gate register: {st['banner']}"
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
