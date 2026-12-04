"""
Seed synthetic folding readings for the demo and the tests.

Readings normally come from Gemini reading real form photos, which the demo has none of; this fabricates readings
from the ERP fold_production so the Folding views populate (with a few deliberate discrepancies so the review
screens have something to show). Never used in production.
"""

import json
import random
from datetime import date, timedelta

from . import engine
from .rolls import _erp_rolls


def _pieces(total, n, rnd):
    """Split a total into n whole-ish piece lengths that sum to it (strings, as a form would be written)."""
    if n <= 1 or total <= 0:
        return [round(total, 1)]
    cuts = sorted(rnd.uniform(0.15, 0.85) for _ in range(n - 1))
    pts = [0.0] + cuts + [1.0]
    out = [round(total * (pts[i + 1] - pts[i]), 1) for i in range(n)]
    out[-1] = round(total - sum(out[:-1]), 1)
    return out


def seed(con, cfg, as_of=None, limit=40, looms=6, per_loom=7):
    """Fabricate readings for the most recent CONSECUTIVE ERP loom-dates (so the scoreboard window between cuts is
    about a day, as a real daily cut would be), then rebuild the rolls. Returns the refresh summary."""
    rnd = random.Random(24)
    erp, meta = _erp_rolls(con)
    # the most recent `per_loom` dates for each of the first `looms` looms (daily data -> consecutive)
    dates_by_loom = {}
    for (loom, d) in erp:
        dates_by_loom.setdefault(loom, []).append(d)
    picked = []
    for loom in sorted(dates_by_loom)[:looms]:
        for d in sorted(dates_by_loom[loom], reverse=True)[:per_loom]:
            picked.append(((loom, d), erp[(loom, d)]))
    rows = picked[:limit] if limit else picked
    sides3 = [str(s) for s in (cfg["folding"].get("sides") or ["P.S", "TK", "R.S"])]
    with con:
        con.execute("DELETE FROM folding_readings WHERE photo_hash LIKE 'demo:%'")
        for i, ((loom, d), total) in enumerate(rows):
            m = meta.get((loom, d), {})
            bw = m.get("bwidth") or 1
            quality = m.get("quality")
            sides = sides3 if bw >= len(sides3) else [""]
            # deliberate demo problems: a mismatch, a missing side, a form-sum error - the rest auto-accept
            mismatch = (i % 5 == 0)
            drop_side = (i % 7 == 3) and len(sides) > 1
            sum_err = (i % 11 == 6)
            form_total = total + (rnd.choice([-8, 9]) if mismatch else 0)
            present = sides[:-1] if drop_side else sides
            per = form_total / max(1, len(present))
            cut_min = 14 * 60 + (i % 5) * 7
            ph = f"demo:{loom}:{d}"
            for ix, side in enumerate(present):
                pcs = _pieces(per, rnd.randint(2, 4), rnd)
                box = round(sum(pcs), 1)
                if sum_err and ix == 0:
                    box = round(box + 3, 1)               # the TOTAL box won't match the pieces -> form_sum flag
                tm = f"{(cut_min + ix) // 60}:{(cut_min + ix) % 60:02d} PM"
                con.execute(
                    "INSERT INTO folding_readings (photo_hash, form_ix, model, read_at, loom, cut_date, cut_time, "
                    "side, quality, written_total, forms_total_m, pieces_json, ok) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
                    (ph, ix, "demo", str(as_of or date.today()), loom, d, tm, side, quality, str(box),
                     round(sum(pcs), 1), json.dumps([{"length": str(p), "grade": rnd.choice(["A", "A", "A", "B"])}
                                                     for p in pcs])))
    return engine.refresh(con, cfg, as_of)
