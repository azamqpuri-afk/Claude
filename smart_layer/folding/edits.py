"""
Owner edits to a folding reading (0.25.4).

The owner can correct what the OCR read off a form - the header fields and the piece rows - from the dashboard. A
correction marks the reading source='manual'; from then on NO automated path (a re-read, --retry-failed, a sum-check
re-read, or an engine refresh) may overwrite it (see run._store_forms). Every change is kept in folding_edits (one row
per changed field, with who/when and the old value), so a correction is fully audited and reversible (undo = edit it
back). An owner "Re-read" forces one more read with the stronger model even if the photo was already re-read, and
returns the result as a SUGGESTION beside the current values; nothing is applied until the owner accepts it.

Nothing here is mill-specific; it only edits the stored readings and never touches the ERP.
"""

import json
import re
from datetime import date, datetime

from . import parse

# the header fields the owner may edit (piece rows are handled separately). Order = display order.
SCALAR_FIELDS = ("loom", "cut_date", "cut_time", "side", "quality", "last_cut_date", "last_cut_time",
                 "written_total", "written_fresh", "rejection", "voided")
_READ_COLS = ("id", "photo_hash", "form_ix", "model", "read_at", "loom", "cut_date", "cut_time", "side", "quality",
              "last_cut_date", "last_cut_time", "written_total", "written_fresh", "rejection", "forms_total_m",
              "pieces_json", "source", "edited_by", "edited_at", "voided")


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _iso(v):
    """Normalise a date to ISO yyyy-mm-dd. Accepts ISO, dd/mm/yyyy or dd-mm-yyyy; blank -> None; anything else is kept
    as given (the UI validates, and we never want to silently drop an owner's value)."""
    s = str(v or "").strip()
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return s
    return s


def _loom(v):
    ds = re.findall(r"\d+", str(v if v is not None else ""))
    return int(ds[-1]) if ds else None


def _norm(field, v):
    """Normalise one incoming value to how it is stored."""
    if field == "loom":
        return _loom(v)
    if field in ("cut_date", "last_cut_date"):
        return _iso(v)
    if field == "side":
        s = str(v or "").strip()
        # keep a SINGLE SIDE marker as-is; otherwise normalise P.S/TK/R.S; blank stays blank
        return s if (not s or "SINGLESIDE" in re.sub(r"[^A-Z]", "", s.upper())) else parse.norm_side(s)
    if field == "voided":
        return 1 if (v is True or str(v).strip().lower() in ("1", "true", "yes")) else 0
    s = ("" if v is None else str(v)).strip()
    return s or None


def reading(con, reading_id):
    """The reading's current fields, piece rows and edit history - what the owner's edit screen loads. None if gone."""
    row = con.execute(f"SELECT {','.join(_READ_COLS)} FROM folding_readings WHERE id = ?", (int(reading_id),)).fetchone()
    if not row:
        return None
    d = dict(zip(_READ_COLS, row))
    try:
        d["pieces"] = json.loads(d.pop("pieces_json") or "[]")
    except (ValueError, TypeError):
        d["pieces"] = []
    d["manual"] = (d.get("source") == "manual")
    d["history"] = edits(con, reading_id)
    return d


def edits(con, reading_id):
    """The audit trail for a reading, newest first: who changed which field from what to what, and when."""
    out = []
    for fid, field, old, new, who, role, kind, at in con.execute(
            "SELECT id, field, old_value, new_value, who, role, kind, at FROM folding_edits "
            "WHERE reading_id = ? ORDER BY id DESC", (int(reading_id),)):
        out.append({"id": fid, "field": field, "old": old, "new": new, "who": who, "role": role, "kind": kind, "at": at})
    return out


def apply_edit(con, reading_id, changes, who="", role="", base=16, kind="edit"):
    """Apply the owner's corrections to a reading. `changes` may carry any SCALAR_FIELDS plus "pieces" (a list of piece
    dicts). Logs one folding_edits row per field that actually changed, updates the reading, marks it source='manual'
    with edited_by/at, and recomputes forms_total_m from the pieces. Returns {ok, changed:[...]} or {ok:False, error}.
    The caller runs engine.refresh afterwards so the roll, summary and form-missing notes recalculate at once."""
    rid = int(reading_id)
    cur = con.execute(f"SELECT {','.join(_READ_COLS)} FROM folding_readings WHERE id = ?", (rid,)).fetchone()
    if not cur:
        return {"ok": False, "error": "no such reading"}
    cur = dict(zip(_READ_COLS, cur))
    changed = []
    sets, params = [], []
    for f in SCALAR_FIELDS:
        if f not in changes:
            continue
        newv = _norm(f, changes[f])
        oldv = cur.get(f)
        if str(oldv if oldv is not None else "") == str(newv if newv is not None else ""):
            continue
        sets.append(f"{f} = ?")
        params.append(newv)
        changed.append((f, oldv, newv))
    new_total = None
    if "pieces" in changes and isinstance(changes["pieces"], list):
        new_pieces = _clean_pieces(changes["pieces"])
        try:
            old_pieces = json.loads(cur.get("pieces_json") or "[]")
        except (ValueError, TypeError):
            old_pieces = []
        if json.dumps(new_pieces, sort_keys=True) != json.dumps(old_pieces, sort_keys=True):
            new_total = parse.pieces_total(new_pieces, base)
            sets.append("pieces_json = ?")
            params.append(json.dumps(new_pieces))
            sets.append("forms_total_m = ?")
            params.append(new_total)
            changed.append(("pieces", json.dumps(old_pieces), json.dumps(new_pieces)))
    if not changed:
        return {"ok": True, "changed": []}
    at = _now()
    with con:
        for field, oldv, newv in changed:
            con.execute("INSERT INTO folding_edits (reading_id, field, old_value, new_value, who, role, kind, at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (rid, field, None if oldv is None else str(oldv), None if newv is None else str(newv),
                         str(who)[:60], str(role)[:20], str(kind)[:20], at))
        sets += ["source = 'manual'", "edited_by = ?", "edited_at = ?"]
        params += [str(who)[:60], at]
        con.execute(f"UPDATE folding_readings SET {', '.join(sets)} WHERE id = ?", params + [rid])
    return {"ok": True, "changed": [c[0] for c in changed]}


def _clean_pieces(rows):
    """Keep only the piece fields we store, in a stable shape: length (m-16ths string), grade, circled, reject."""
    out = []
    for p in rows or []:
        p = p or {}
        out.append({"length": ("" if p.get("length") is None else str(p.get("length")).strip()),
                    "grade": ("" if p.get("grade") is None else str(p.get("grade")).strip()),
                    "circled": bool(p.get("circled")),
                    "reject": ("" if p.get("reject") is None else str(p.get("reject")).strip())})
    return out


def force_reread(con, cfg, photo_hash):
    """Owner-forced re-read: read the photo ONCE more with the stronger model(s), even if it was already re-read before
    (the normal sum-check re-read skips an already-'reread' photo, which is why an owner Re-read could do nothing). The
    result is RETURNED as a suggestion - it is NOT stored and the photo status is left as-is; the owner accepts a form
    (which applies it as a manual edit) or dismisses it. Returns {ok, forms:[...], model} or {ok:False, error}."""
    from . import run as _run, ocr
    data = _run._photo_bytes(con, cfg, photo_hash)
    if not data:
        return {"ok": False, "error": "photo not available"}
    models = cfg["folding"].get("reread_models") or None
    res = ocr.read_photo(con, cfg, data, hint="re-read carefully; the pieces must add up to the TOTAL box.",
                         models=models)
    if not res.get("called"):
        return {"ok": False, "error": res.get("error") or "no model available"}
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "unreadable"}
    base = int(cfg["folding"].get("fraction_base", 16) or 16)
    forms = []
    for f in (res.get("forms") or []):
        pieces = f.get("pieces") or []
        forms.append({"loom": f.get("loom_no"), "cut_date": f.get("cut_date"), "cut_time": f.get("cut_time"),
                      "side": parse.norm_side(f.get("side")), "quality": f.get("quality"),
                      "last_cut_date": f.get("last_cut_date"), "last_cut_time": f.get("last_cut_time"),
                      "written_total": f.get("written_total"), "written_fresh": f.get("written_fresh"),
                      "rejection": f.get("rejection"), "pieces": _clean_pieces(pieces),
                      "forms_total_m": parse.pieces_total(pieces, base)})
    return {"ok": True, "forms": forms, "model": res.get("model")}
