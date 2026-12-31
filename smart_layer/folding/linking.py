"""
0.25.16: link the folding forms to the ERP production entry (fold_production.trans_no) per loom, before the daily
production approval (DAILY_PRD).

The ERP production entry has one transaction number (trans_no) per day covering every loom. For one loom the day's
two rows are SHIFT A and B at adjacent sr_no; the roll metres = total_mtr(A) + total_mtr(B). `bwidth` (3 or 1) is the
expected number of forms for that loom. A loom is ✓ when the linked form count == bwidth AND the sum of the linked
forms' metres == the ERP total within tolerance_m (owner rule: exact, 0 m); grades (a/a2/b/c/cp) are shown for
information only and need not match. Everything mill/ERP-specific lives in the mapping + [folding_link] config.
"""

import json
from datetime import date, timedelta

from . import parse
from . import rolls as _rolls


def _now():
    from datetime import datetime
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _flcfg(cfg):
    """The [folding_link] settings with safe defaults (cfg may be a Config or a plain dict in tests)."""
    try:
        fl = cfg["folding_link"]
    except Exception:
        fl = None
    fl = fl or {}

    def f(k, d, cast):
        try:
            return cast(fl.get(k, d))
        except (TypeError, ValueError):
            return d
    doc_key = str(fl.get("doc_key") or "prod_date")
    if doc_key not in ("prod_date", "trans_no"):
        doc_key = "prod_date"
    return {"doctype": str(fl.get("doctype") or "DAILY_PRD"),
            "doc_key": doc_key,
            "tolerance_m": f("tolerance_m", 0.0, float),
            "unlinked_days": f("unlinked_days", 2, int)}


def trans_nos_for_doc(con, cfg, erp_no):
    """The ERP production transaction number(s) a DAILY_PRD approval doc covers. The doctype's erp_no equals the
    fold_production column named by [folding_link].doc_key (prod_date by default, 1:1 with trans_no at Dost, but coded
    as a LIST so a day with a second entry never breaks)."""
    key = _flcfg(cfg)["doc_key"]
    if key == "trans_no":
        return [str(erp_no)] if str(erp_no or "").strip() else []
    out = []
    try:
        for (tno,) in con.execute(
                "SELECT DISTINCT trans_no FROM fold_production WHERE prod_date = ? "
                "AND trans_no IS NOT NULL AND trans_no <> ''", (str(erp_no),)):
            out.append(str(tno))
    except Exception:
        pass
    return out


def _base(cfg):
    try:
        return int(cfg["folding"].get("fraction_base", 16) or 16)
    except Exception:
        return 16


def _jl(s):
    try:
        v = json.loads(s or "[]")
        return v if isinstance(v, list) else []
    except (ValueError, TypeError):
        return []


# ---- ERP side ---------------------------------------------------------------------------------

def entries(con, cfg, limit=60):
    """The ERP production entries for the Link picker: one per trans_no, with its date and loom count. Newest first."""
    out = []
    try:
        for tno, d, looms, rows in con.execute(
                "SELECT trans_no, MAX(prod_date), COUNT(DISTINCT loom_code), COUNT(*) FROM fold_production "
                "WHERE trans_no IS NOT NULL AND trans_no <> '' "
                "GROUP BY trans_no ORDER BY MAX(prod_date) DESC, trans_no DESC LIMIT ?", (int(limit),)):
            out.append({"trans_no": str(tno), "date": (str(d)[:10] if d else None),
                        "looms": looms, "rows": rows})
    except Exception:
        pass
    return out


def _entry_rolls(con, trans_no):
    """Per loom in a trans_no, the A/B roll(s) paired by adjacent sr_no (reusing the roll engine's pairing: a repeated
    shift, a full A+B pair, or a different beam starts a new roll, so a month-end two-cut day stays two rolls). Each:
    {loom, sr_a, sr_b, erp_total, bwidth, grades, quality, prod_date}."""
    by_loom = {}
    try:
        cur = con.execute(
            "SELECT loom_code, prod_date, shift, COALESCE(total_mtr,0), COALESCE(bwidth,1), quality, beam_id, "
            "COALESCE(sr_no,0), COALESCE(a,0), COALESCE(a2,0), COALESCE(b,0), COALESCE(c,0), COALESCE(cp,0) "
            "FROM fold_production WHERE trans_no = ?", (str(trans_no),))
    except Exception:
        return []
    for loom, d, shift, tot, bw, q, bid, sr, a, a2, b, c, cp in cur:
        n = _rolls._loom_no(loom)
        if n is None:
            continue
        by_loom.setdefault(n, []).append(
            {"shift": str(shift or ""), "total": tot or 0, "bwidth": float(bw or 1), "quality": q,
             "beam_id": bid, "sr": sr, "date": str(d)[:10] if d else None,
             "g": {"a": a or 0, "a2": a2 or 0, "b": b or 0, "c": c or 0, "cp": cp or 0}})
    out = []
    for loom, rows in by_loom.items():
        rows.sort(key=lambda r: r["sr"])
        groups, cur_g = [], None
        for r in rows:
            start_new = (cur_g is None or r["shift"] in cur_g["shifts"] or len(cur_g["shifts"]) >= 2
                         or (cur_g["beam_id"] and r["beam_id"] and r["beam_id"] != cur_g["beam_id"]))
            if start_new:
                cur_g = {"shifts": set(), "srs": [], "total": 0.0, "bwidth": r["bwidth"], "quality": r["quality"],
                         "beam_id": r["beam_id"], "date": r["date"], "g": {"a": 0, "a2": 0, "b": 0, "c": 0, "cp": 0}}
                groups.append(cur_g)
            cur_g["shifts"].add(r["shift"])
            cur_g["srs"].append(r["sr"])
            cur_g["total"] += r["total"]
            for k in cur_g["g"]:
                cur_g["g"][k] += r["g"][k]
        for g in groups:
            srs = sorted(g["srs"])
            out.append({"loom": loom, "sr_a": (srs[0] if srs else None), "sr_b": (srs[1] if len(srs) > 1 else None),
                        "erp_total": round(g["total"], 2), "bwidth": int(round(g["bwidth"] or 1)),
                        "quality": g["quality"], "prod_date": g["date"],
                        "grades": {k: round(v, 2) for k, v in g["g"].items()}})
    out.sort(key=lambda r: (r["loom"], r["sr_a"] if r["sr_a"] is not None else 0))
    return out


# ---- form side --------------------------------------------------------------------------------

def _form_metres(con, cfg, rid):
    """A form reading's total metres (its forms_total_m, else the pieces sum). None when unknown."""
    row = con.execute("SELECT forms_total_m, pieces_json FROM folding_readings WHERE id = ?", (int(rid),)).fetchone()
    if not row:
        return None
    if row[0] is not None:
        return round(float(row[0]), 2)
    try:
        return round(parse.pieces_total(_jl(row[1]), _base(cfg)), 2)
    except Exception:
        return None


def _form_brief(con, cfg, rid):
    row = con.execute("SELECT id, loom, side, cut_date, forms_total_m, pieces_json, photo_hash "
                      "FROM folding_readings WHERE id = ?", (int(rid),)).fetchone()
    if not row:
        return None
    m = row[4]
    if m is None:
        try:
            m = parse.pieces_total(_jl(row[5]), _base(cfg))
        except Exception:
            m = None
    return {"id": row[0], "loom": row[1], "side": row[2], "cut_date": (str(row[3])[:10] if row[3] else None),
            "metres": (round(float(m), 2) if m is not None else None), "photo_hash": row[6]}


def linked_reading_ids(con, exclude_trans=None):
    """Every form-reading id already linked to an entry (optionally excluding one trans_no), so a form is never linked
    to two entries."""
    ids = set()
    try:
        if exclude_trans is None:
            cur = con.execute("SELECT reading_ids FROM folding_erp_links")
        else:
            cur = con.execute("SELECT reading_ids FROM folding_erp_links WHERE trans_no <> ?", (str(exclude_trans),))
        for (rids,) in cur:
            ids.update(int(x) for x in _jl(rids))
    except Exception:
        pass
    return ids


def candidates(con, cfg, loom, prod_date=None, erp_total=None, exclude_trans=None):
    """The loom's UNLINKED forms in the cut window (the folding date window around prod_date), closest ERP total first
    — the pool the owner/Tahir picks from. A form linked to another entry is excluded."""
    lo = hi = None
    if prod_date:
        try:
            g = cfg["folding"]
            before = int(g.get("date_before_days", 10) or 10)
            after = int(g.get("date_after_days", 3) or 3)
            d0 = date.fromisoformat(str(prod_date)[:10])
            lo = (d0 - timedelta(days=before)).isoformat()
            hi = (d0 + timedelta(days=after)).isoformat()
        except Exception:
            lo = hi = None
    taken = linked_reading_ids(con, exclude_trans=exclude_trans)
    out = []
    try:
        for rid, side, cd, ft, pj, ph in con.execute(
                "SELECT id, side, cut_date, forms_total_m, pieces_json, photo_hash FROM folding_readings "
                "WHERE loom = ? AND COALESCE(voided,0) = 0", (int(loom),)):
            if rid in taken:
                continue
            cds = str(cd)[:10] if cd else None
            if lo and cds and not (lo <= cds <= hi):
                continue
            m = ft
            if m is None:
                try:
                    m = parse.pieces_total(_jl(pj), _base(cfg))
                except Exception:
                    m = None
            out.append({"id": rid, "side": side, "cut_date": cds,
                        "metres": (round(float(m), 2) if m is not None else None), "photo_hash": ph})
    except Exception:
        return []
    if erp_total is not None:
        out.sort(key=lambda r: abs((r["metres"] or 0) - erp_total))
    else:
        out.sort(key=lambda r: (r["cut_date"] or "", r["id"]))
    return out


def _preselect(cands, bwidth, erp_total, tol):
    """Pre-pick forms for a loom: the size-`bwidth` subset of candidates whose metres sum is closest to the ERP total
    (prefer an exact/in-tolerance match). Small sets only (bwidth is 1 or 3), so an exhaustive check is fine."""
    import itertools
    bwidth = max(1, int(bwidth or 1))
    if not cands:
        return []
    if len(cands) <= bwidth:
        return [c["id"] for c in cands]
    best, best_cost = None, None
    for combo in itertools.combinations(cands, bwidth):
        s = sum((c["metres"] or 0) for c in combo)
        cost = abs(s - (erp_total or 0))
        if best is None or cost < best_cost:
            best, best_cost = combo, cost
            if cost <= tol:
                break
    return [c["id"] for c in best] if best else []


# ---- status + the screen payload --------------------------------------------------------------

def _loom_status(linked_ids, form_metres, bwidth, erp_total, tol):
    """✓ when the linked form count == bwidth AND Σ(form metres) == ERP total within tol; else ❌ with the reason."""
    n = len(linked_ids)
    total = round(sum(form_metres), 2)
    diff = round(total - (erp_total or 0), 2)
    if n == 0:
        return {"ok": False, "forms_total": total, "diff": diff, "reason": "no forms linked"}
    reasons = []
    if n != bwidth:
        reasons.append(("%d extra form(s)" % (n - bwidth)) if n > bwidth else ("missing %d form(s)" % (bwidth - n)))
    if abs(diff) > tol:
        reasons.append("total off by %+g m" % diff)
    return {"ok": not reasons, "forms_total": total, "diff": diff, "reason": "; ".join(reasons)}


def entry_links(con, cfg, trans_no):
    """The full Link-forms screen payload for one ERP entry: per loom the ERP side (metres, bwidth, grades), the
    currently-linked forms (or a pre-selection when none yet), the candidate pool, and the ✓/❌ status."""
    fl = _flcfg(cfg)
    tol = fl["tolerance_m"]
    erp = _entry_rolls(con, trans_no)
    stored = _links_by_loom(con, trans_no)
    looms = []
    any_locked = False
    for e in erp:
        loom = e["loom"]
        link = stored.get(loom)
        cands = candidates(con, cfg, loom, prod_date=e["prod_date"], erp_total=e["erp_total"], exclude_trans=trans_no)
        if link:
            sel_ids = [int(x) for x in link["reading_ids"]]
            any_locked = any_locked or link["locked"]
        else:
            sel_ids = _preselect(cands, e["bwidth"], e["erp_total"], tol)
        selected = [b for b in (_form_brief(con, cfg, i) for i in sel_ids) if b]
        metres = [(s["metres"] or 0) for s in selected]
        st = _loom_status(sel_ids, metres, e["bwidth"], e["erp_total"], tol)
        # candidates the UI offers = pool minus the already-selected (selected shown separately)
        pool = [c for c in cands if c["id"] not in set(sel_ids)]
        looms.append({**e, "selected": selected, "candidates": pool, "status": st,
                      "linked": bool(link), "locked": bool(link and link["locked"]),
                      "proposed": (not link and bool(sel_ids))})
    date_ = erp[0]["prod_date"] if erp else None
    return {"trans_no": str(trans_no), "date": date_, "doctype": fl["doctype"], "tolerance_m": tol,
            "looms": looms, "ok": all(l["status"]["ok"] for l in looms) if looms else False,
            "locked": any_locked}


def _links_by_loom(con, trans_no):
    out = {}
    try:
        for loom, sr_a, sr_b, rids, phs, who, at, locked in con.execute(
                "SELECT loom, sr_a, sr_b, reading_ids, photo_hashes, who, at, locked "
                "FROM folding_erp_links WHERE trans_no = ?", (str(trans_no),)):
            out[loom] = {"loom": loom, "sr_a": sr_a, "sr_b": sr_b, "reading_ids": _jl(rids),
                         "photo_hashes": _jl(phs), "who": who, "at": at, "locked": bool(locked)}
    except Exception:
        pass
    return out


# ---- writes -----------------------------------------------------------------------------------

def save_link(con, cfg, trans_no, loom, reading_ids, who="", role=""):
    """Store (replace) one loom's form links for an entry. Refused when the entry is locked (approved). Records the
    shift sr_no pair and the forms' photo hashes, and logs the change. A form already linked to ANOTHER entry is
    rejected (never link the same form twice)."""
    trans_no = str(trans_no)
    try:
        loom = int(loom)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bad loom"}
    if is_locked(con, trans_no):
        return {"ok": False, "error": "This entry is approved and locked. Unlock it to change links."}
    ids = []
    for x in (reading_ids or []):
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    ids = sorted(set(ids))
    clash = linked_reading_ids(con, exclude_trans=trans_no) & set(ids)
    if clash:
        return {"ok": False, "error": "form(s) %s are already linked to another entry" % sorted(clash)}
    # the ERP roll for this loom (for the sr pair) + the photo hashes of the chosen forms
    erp = {e["loom"]: e for e in _entry_rolls(con, trans_no)}.get(loom)
    sr_a = erp["sr_a"] if erp else None
    sr_b = erp["sr_b"] if erp else None
    phs = []
    for i in ids:
        r = con.execute("SELECT photo_hash FROM folding_readings WHERE id = ?", (i,)).fetchone()
        if r and r[0]:
            phs.append(r[0])
    at = _now()
    with con:
        con.execute(
            "INSERT INTO folding_erp_links (trans_no, loom, sr_a, sr_b, reading_ids, photo_hashes, who, at, locked) "
            "VALUES (?,?,?,?,?,?,?,?,0) "
            "ON CONFLICT(trans_no, loom) DO UPDATE SET sr_a=excluded.sr_a, sr_b=excluded.sr_b, "
            "reading_ids=excluded.reading_ids, photo_hashes=excluded.photo_hashes, who=excluded.who, at=excluded.at",
            (trans_no, loom, sr_a, sr_b, json.dumps(ids), json.dumps(phs), str(who)[:60], at))
        con.execute("INSERT INTO folding_link_history (trans_no, loom, action, detail, who, role, at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (trans_no, loom, "link", json.dumps(ids), str(who)[:60], str(role)[:20], at))
    return {"ok": True, "reading_ids": ids}


def is_locked(con, trans_no):
    try:
        row = con.execute("SELECT MAX(locked) FROM folding_erp_links WHERE trans_no = ?", (str(trans_no),)).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def set_locked(con, trans_no, locked, who="", role=""):
    """Lock (on approval) or unlock (owner) every loom link of an entry. Logged."""
    at = _now()
    with con:
        con.execute("UPDATE folding_erp_links SET locked = ? WHERE trans_no = ?", (1 if locked else 0, str(trans_no)))
        con.execute("INSERT INTO folding_link_history (trans_no, loom, action, detail, who, role, at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (str(trans_no), None, ("lock" if locked else "unlock"), None, str(who)[:60], str(role)[:20], at))
    return {"ok": True, "locked": bool(locked)}


def doc_status(con, cfg, erp_no):
    """The per-loom link status for a DAILY_PRD approval doc (across every trans_no of its date), for the send screen
    and the owner's approval card: each loom's ERP metres, ✓/❌, the linked form photos, and whether a form is
    missing/extra or the total is off. problem_looms lists the ❌ ones (what needs a reason on send)."""
    looms = []
    for tno in trans_nos_for_doc(con, cfg, erp_no):
        j = entry_links(con, cfg, tno)
        for l in j["looms"]:
            looms.append({"trans_no": tno, "loom": l["loom"], "erp_total": l["erp_total"], "bwidth": l["bwidth"],
                          "status": l["status"], "photos": [s.get("photo_hash") for s in l["selected"]],
                          "forms": [{"id": s["id"], "side": s.get("side"), "metres": s.get("metres"),
                                     "photo_hash": s.get("photo_hash")} for s in l["selected"]],
                          "locked": l["locked"]})
    looms.sort(key=lambda r: (r["loom"]))
    problems = [l for l in looms if not l["status"]["ok"]]
    return {"erp_no": str(erp_no), "doctype": _flcfg(cfg)["doctype"], "looms": looms,
            "problem_looms": [l["loom"] for l in problems], "ok": (bool(looms) and not problems)}


def lock_for_doc(con, cfg, erp_no, locked, who="", role=""):
    """Lock or unlock every trans_no of a DAILY_PRD approval doc's date (on approval / correction / reject). Logged."""
    n = 0
    for tno in trans_nos_for_doc(con, cfg, erp_no):
        set_locked(con, tno, locked, who=who, role=role)
        n += 1
    return {"ok": True, "locked": bool(locked), "entries": n}


def is_link_doctype(cfg, doc_type):
    """True when this approval doctype is the one gated by form-linking ([folding_link].doctype)."""
    return str(doc_type or "") == _flcfg(cfg)["doctype"]


def history(con, trans_no):
    out = []
    try:
        for loom, action, detail, who, role, at in con.execute(
                "SELECT loom, action, detail, who, role, at FROM folding_link_history WHERE trans_no = ? "
                "ORDER BY id DESC", (str(trans_no),)):
            out.append({"loom": loom, "action": action, "detail": detail, "who": who, "role": role, "at": at})
    except Exception:
        pass
    return out


# ---- gaps (owner "needs attention" + morning) -------------------------------------------------

def gaps(con, cfg):
    """Two gap lists for the owner: forms uploaded but never linked after `unlinked_days` (by loom + date), and ERP
    looms (in a recent entry) with no linked forms. Best-effort; used by the folding needs card + the morning count."""
    fl = _flcfg(cfg)
    cutoff = (date.today() - timedelta(days=max(0, fl["unlinked_days"]))).isoformat()
    linked = linked_reading_ids(con)
    unlinked_forms = []
    try:
        for rid, loom, cd in con.execute(
                "SELECT id, loom, cut_date FROM folding_readings "
                "WHERE COALESCE(voided,0)=0 AND loom IS NOT NULL AND cut_date IS NOT NULL "
                "AND COALESCE(date_bad,0)=0 AND cut_date <= ? ORDER BY cut_date DESC", (cutoff,)):
            if rid not in linked:
                unlinked_forms.append({"id": rid, "loom": _rolls._loom_no(loom), "cut_date": str(cd)[:10]})
    except Exception:
        pass
    return {"unlinked_forms": unlinked_forms, "unlinked_days": fl["unlinked_days"]}
