"""
The Folding engine the dashboard and CLI call: recompute the rolls from the readings, apply the owner's / folder's
actions, and serve the views (Rolls tab, owner review, the production "Roll differences" screen, piece log, summary).

Rolls are a recomputed snapshot of the current readings plus the ERP; owner/folder actions are kept separately in
folding_actions and layered on top, so a correction is never lost when the rolls are rebuilt. Nothing is ever
written to the ERP or the owner's sheet.
"""

import json
from datetime import date, datetime

from . import rolls as _rolls


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def enabled(cfg):
    try:
        return bool(cfg["folding"].get("enabled"))
    except Exception:
        return False


# ---- actions (owner + folder), append-only, latest per roll wins -----------------------------

def log_action(con, roll_id, action, who="", role="", detail=""):
    with con:
        con.execute("INSERT INTO folding_actions (at, who, role, roll_id, action, detail) VALUES (?,?,?,?,?,?)",
                    (_now(), str(who)[:60], str(role)[:20], str(roll_id)[:120], str(action)[:40], str(detail)[:500]))
    return {"ok": True}


def _latest_actions(con):
    """{roll_id: {action, who, role, detail, at}} - the most recent action on each roll."""
    out = {}
    try:
        for rid, act, who, role, detail, at in con.execute(
                "SELECT roll_id, action, who, role, detail, at FROM folding_actions ORDER BY id DESC"):
            out.setdefault(rid, {"action": act, "who": who, "role": role, "detail": detail, "at": at})
    except Exception:
        pass
    return out


# ---- recompute + persist ---------------------------------------------------------------------

def refresh(con, cfg, as_of=None):
    """Rebuild the rolls from the readings + ERP, apply actions, and store the snapshot. Returns a small summary."""
    as_of = as_of or date.today()
    rolls = _rolls.assemble(con, cfg, as_of)
    actions = _latest_actions(con)
    with con:
        con.execute("DELETE FROM folding_rolls")
        con.execute("DELETE FROM folding_pieces WHERE source = 'ocr' OR source IS NULL")   # keep migrated history
        for r in rolls:
            act = actions.get(r["roll_id"])
            _apply_action(r, act)
            con.execute(
                "INSERT INTO folding_rolls (roll_id, loom, cut_date, cut_time, prev_cut_date, quality, "
                "bwidth_expected, sides_present, sides_missing, forms_total_m, erp_total_m, erp_date, scoreboard_m, "
                "flags_json, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["roll_id"], r["loom"], r["cut_date"], r["cut_time"], r["prev_cut_date"], r["quality"],
                 r["bwidth_expected"], ",".join(r["sides_present"]), ",".join(r.get("sides_missing") or []),
                 r["forms_total_m"], r["erp_total_m"], r["erp_date"], r["scoreboard_m"],
                 json.dumps({"flags": r["flags"], "folder": r["folder_flags"], "owner": r["owner_flags"],
                             "info": r.get("info") or [], "estimated_sides": r.get("estimated_sides") or {},
                             "est_total_m": r.get("est_total_m"), "window": r.get("scoreboard_window"),
                             "action": act}), r["status"], _now(), _now()))
            for p in r["pieces"]:
                con.execute("INSERT INTO folding_pieces (roll_id, loom, cut_date, side, quality, seq, length_m, "
                            "grade, rejected, source, photo_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (r["roll_id"], r["loom"], r["cut_date"], p["side"], p.get("quality"), p["seq"],
                             p["length_m"], p["grade"], p["rejected"], "ocr", p["photo_hash"]))
    acc = sum(1 for r in rolls if r["status"] == "accepted")
    prob = sum(1 for r in rolls if r["status"] == "problem")
    return {"rolls": len(rolls), "accepted": acc, "problem": prob,
            "pending": sum(1 for r in rolls if r["status"] == "pending"),
            "estimated": sum(1 for r in rolls if r.get("estimated_sides"))}


def _apply_action(r, act):
    """Layer the latest owner/folder action onto a freshly computed roll."""
    if not act:
        return
    a = act.get("action")
    if a == "accept":                                     # the owner force-accepts
        r["status"], r["flags"], r["folder_flags"], r["owner_flags"] = "accepted", [], [], []
    elif a == "dispute":                                  # folder says "ERP is right, reading wrong" -> owner
        if "dispute" not in r["flags"]:
            r["flags"] = sorted(set(r["flags"] + ["dispute"]))
        r["owner_flags"] = sorted(set(r["owner_flags"] + ["dispute"]))
        r["status"] = "problem"
    # "corrected" / "form_resent" are advisory: the roll clears on its own at the next sync when the ERP matches.


# ---- views -----------------------------------------------------------------------------------

def _roll_rows(con, where="", params=()):
    cols = ("roll_id", "loom", "cut_date", "cut_time", "prev_cut_date", "quality", "bwidth_expected", "sides_present",
            "sides_missing", "forms_total_m", "erp_total_m", "erp_date", "scoreboard_m", "flags_json", "status")
    out = []
    try:
        for row in con.execute(f"SELECT {','.join(cols)} FROM folding_rolls {where}", params):
            d = dict(zip(cols, row))
            try:
                fj = json.loads(d.pop("flags_json") or "{}")
            except (ValueError, TypeError):
                fj = {}
            d["flags"] = fj.get("flags") or []
            d["folder_flags"] = fj.get("folder") or []
            d["owner_flags"] = fj.get("owner") or []
            d["info"] = fj.get("info") or []
            d["estimated_sides"] = fj.get("estimated_sides") or {}
            d["est_total_m"] = fj.get("est_total_m")
            d["action"] = fj.get("action")
            d["diff_m"] = (round(d["forms_total_m"] - d["erp_total_m"], 1)
                           if d["forms_total_m"] is not None and d["erp_total_m"] is not None else None)
            d["sides_present"] = [s for s in (d["sides_present"] or "").split(",") if s]
            d["sides_missing"] = [s for s in (d["sides_missing"] or "").split(",") if s]
            out.append(d)
    except Exception:
        pass
    return out


def rolls_view(con, cfg, as_of=None, audience="owner", loom=None, days=None):
    """The Rolls tab (audience 'all'), the owner review ('owner' = problem rolls only) and the production FOLDING
    screen ('folder' = the metre/ERP differences he resolves)."""
    rows = _roll_rows(con)
    if loom is not None:
        rows = [r for r in rows if r["loom"] == loom]
    if audience == "owner":
        rows = [r for r in rows if r["status"] == "problem" and (r["owner_flags"] or _stale_folder(r, as_of))]
    elif audience == "folder":
        # the metre/ERP differences the folder resolves, PLUS estimated-missing rolls (no difference, but the paper
        # form should still be resent so the estimate can be replaced with the real reading)
        rows = [r for r in rows if (r["folder_flags"] or r.get("estimated_sides"))
                and (r.get("action") or {}).get("action") not in ("accept", "dispute")]
    rows.sort(key=lambda r: (str(r["cut_date"]), r["loom"], str(r["cut_time"] or "")), reverse=True)
    return {"date": (as_of or date.today()).isoformat(), "rolls": rows, "count": len(rows),
            "flag_labels": FLAG_LABELS, "info_labels": INFO_LABELS}


def _stale_folder(r, as_of):
    """A folder-side difference the owner should see because it has sat unresolved for over a day."""
    if not r["folder_flags"]:
        return False
    d = _rolls._d(r["cut_date"])
    return bool(d and ((as_of or date.today()) - d).days >= 1)


def pieces(con, roll_id):
    cols = ("side", "seq", "length_m", "grade", "rejected", "quality", "photo_hash")
    out = []
    for row in con.execute(f"SELECT {','.join(cols)} FROM folding_pieces WHERE roll_id = ? ORDER BY side, seq",
                           (roll_id,)):
        out.append(dict(zip(cols, row)))
    return {"roll_id": roll_id, "pieces": out}


def piece_log(con, cfg, loom=None, quality=None, start=None, end=None):
    """The flat piece log (every piece), optionally filtered - the migration target and an export."""
    where, params = ["1=1"], []
    if loom is not None:
        where.append("loom = ?"); params.append(loom)
    if quality:
        where.append("quality = ?"); params.append(quality)
    if start:
        where.append("cut_date >= ?"); params.append(start)
    if end:
        where.append("cut_date <= ?"); params.append(end)
    cols = ("loom", "cut_date", "quality", "side", "seq", "length_m", "grade", "rejected", "source")
    rows = [dict(zip(cols, r)) for r in con.execute(
        f"SELECT {','.join(cols)} FROM folding_pieces WHERE {' AND '.join(where)} ORDER BY cut_date, loom, side, seq",
        params)]
    return {"rows": rows, "count": len(rows)}


def summary(con, cfg, as_of=None):
    """Quality-wise metres and rejection % per loom/quality, plus the roll-status counts for the tiles."""
    looms, quals = {}, {}
    for loom, qual, m, rej in con.execute(
            "SELECT loom, COALESCE(quality,''), COALESCE(length_m,0), COALESCE(rejected,0) FROM folding_pieces"):
        for bucket, key in ((looms, loom), (quals, qual)):
            d = bucket.setdefault(key, {"m": 0.0, "rej_m": 0.0, "pieces": 0})
            d["m"] += m or 0
            d["rej_m"] += (m or 0) if rej else 0
            d["pieces"] += 1

    def _rows(b, label):
        out = []
        for k, d in b.items():
            out.append({label: k, "meters": round(d["m"]), "rejection_m": round(d["rej_m"]),
                        "rejection_pct": (round(100.0 * d["rej_m"] / d["m"], 1) if d["m"] else None), "pieces": d["pieces"]})
        out.sort(key=lambda x: -x["meters"])
        return out

    counts = {"accepted": 0, "problem": 0, "pending": 0, "estimated": 0}
    for st, fj in con.execute("SELECT status, flags_json FROM folding_rolls"):
        counts[st] = counts.get(st, 0) + 1
        try:
            if (json.loads(fj or "{}").get("estimated_sides")):
                counts["estimated"] += 1
        except (ValueError, TypeError):
            pass
    date_review = _rolls.date_review(con, cfg)             # 0.25.6: forms held out for a bad/unreadable cut date
    counts["date_review"] = len(date_review)
    return {"by_loom": _rows(looms, "loom"), "by_quality": _rows(quals, "quality"),
            "counts": counts, "total_m": round(sum(d["m"] for d in quals.values())),
            "date_review": date_review}


FLAG_LABELS = {
    "form_sum": "pieces ≠ TOTAL box", "erp_mismatch": "forms ≠ ERP", "scoreboard_low": "ERP below scoreboard",
    "last_cut": "last-cut mismatch", "duplicate": "duplicate form", "missing_roll": "cut with no form",
    "no_erp": "no ERP entry yet", "no_forms": "ERP roll, no forms", "sides_missing": "a side form missing",
    "dispute": "folder dispute", "piece_unreadable": "a piece length unreadable",
}

# non-blocking annotations shown on a roll (never a review item): a form's date differed, or a cut time looks swapped.
INFO_LABELS = {"date_differs": "date differs on a form", "cut_time": "cut time?",
               "form_sum_minor": "pieces ≈ TOTAL box (minor)", "total_misread": "TOTAL box misread (FRESH+REJ agree)",
               "total_unread": "TOTAL box unreadable", "two_cuts_one_erp": "2 cuts in one ERP entry",
               "date_from_photo": "date taken from the photo's other sides", "sides_from_photo": "sides read from one photo",
               "moved_loom": "moved from another loom — check", "unmatched_form": "form matches no ERP roll — check"}
