"""Seed synthetic gate-slip reads for the demo/tests (they normally come from OCR of real photos). Never used in
production."""

import json
import random
from datetime import date, datetime

from . import engine


def seed(con, cfg, as_of=None, limit=30):
    rnd = random.Random(24)
    passes, _, _ = engine._erp_passes(con)
    passes = [p for p in passes if p.get("ge_no")]
    passes.sort(key=lambda p: (p["gp_date"] or "", p["ge_no"]), reverse=True)
    rows = passes[:limit]
    with con:
        con.execute("DELETE FROM gate_photos WHERE hash LIKE 'demo:%'")
        con.execute("DELETE FROM gate_reads WHERE photo_hash LIKE 'demo:%'")
        for i, p in enumerate(rows):
            h = f"demo:{p['gatepass_id']}"
            when = (str(p["gp_date"]) + " 10:%02d:00" % (i % 50))
            wrong_vehicle = (i % 5 == 0)
            wrong_qty = (i % 7 == 3)
            no_erp = (i % 11 == 6)
            ge = p["ge_no"] if not no_erp else str(900000 + i)        # a GE the ERP doesn't have -> unmatched
            lines = [{"item": ln["item"], "qty": (ln["qty"] * (1.2 if wrong_qty else 1)), "unit": ln["uom"]}
                     for ln in (p["lines"] or [{"item": "goods", "qty": 1, "uom": ""}])]
            con.execute("INSERT INTO gate_photos (hash, captured_at, caption, direction, ge_no, status) "
                        "VALUES (?,?,?,?,?, 'read')",
                        (h, when, f"{p['direction']} {ge}", p["direction"], ge))
            con.execute("INSERT INTO gate_reads (photo_hash, model, read_at, direction, ge_no, gp_no, party, vehicle, "
                        "lines_json, ok) VALUES (?,?,?,?,?,?,?,?,?,1)",
                        (h, "demo", when, p["direction"], ge, p["gp_no"], p["party"],
                         (p["vehicle"] or "ABC-123") + ("X" if wrong_vehicle else ""), json.dumps(lines)))
    return engine.refresh(con, cfg, as_of)
