#!/usr/bin/env python3
"""
Verify the 0.24 Folding engine against ACTUAL data, without a live Gemini call.

It replays the owner's already-read forms (an export of the Google Sheet's **Sheet1 / forms** tab) as
folding_readings, syncs `fold_production` from the real Oracle (READ-ONLY), rebuilds the rolls, and prints how they
reconcile. Compare the result against what the owner knows to be true for those days.

Usage (on DBSERVER, with the real config.toml that points at Oracle):
    python tools/verify_folding.py --config C:/SmartLayer/config.toml --sheet1 Sheet1.csv [--start 2026-11-01]

Export: open the sheet in Drive, download the **forms** tab as .csv (File -> Download -> CSV), pass it as --sheet1.
Nothing is written to Oracle or to the sheet; it uses a throwaway store DB (--store, default a temp file).
"""

import argparse
import csv
import json
import re
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from smart_layer import config, erp, store                    # noqa: E402
from smart_layer.folding import engine, parse, run as frun    # noqa: E402


def _norm(h):
    return re.sub(r"[.\s]", "", str(h or "").lower().strip())


def _find(headers, *names):
    """All column indices whose header matches any of `names`, left-to-right. Sheet1 repeats its columns (a raw set
    and a cleaned set), so a field can live in more than one column; the caller takes the right-most non-empty.

    Prefer an EXACT (normalised: lowercase, dots/spaces stripped) match, so 'status' matches 'STATUS' / 'Status' but
    NOT 'Extract Status' (a different column whose values are Done/Failed). Fall back to substring only when no header
    matches exactly, so 'computed meter' still finds 'Computed Meters'."""
    ns = [_norm(n) for n in names]
    norm = [_norm(h) for h in headers]
    exact = [i for i, h in enumerate(norm) if h in ns]
    if exact:
        return exact
    return [i for i, h in enumerate(norm) if any(n in h for n in ns)]


def _pieces(cell):
    """Best-effort parse of the sheet's Pieces cell into [{length, grade}]. Handles a JSON array, or a delimited
    'len grade, len grade' list. Tell the dev the real format if this misreads."""
    t = str(cell or "").strip()
    if not t:
        return []
    try:
        j = json.loads(t)
        if isinstance(j, list):
            return [{"length": str(p.get("length", p) if isinstance(p, dict) else p),
                     "grade": (p.get("grade") if isinstance(p, dict) else "")} for p in j]
    except (ValueError, TypeError):
        pass
    out = []
    for tok in re.split(r"[;,\n]+", t):
        m = re.match(r"\s*([\d.\-]+)\s*([A-Za-z]{0,2})", tok)
        if m and m.group(1):
            out.append({"length": m.group(1), "grade": m.group(2)})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--sheet1", required=True, help="CSV export of the sheet's forms tab")
    ap.add_argument("--start", default="")
    ap.add_argument("--store", default="")
    a = ap.parse_args()

    cfg = config.load(a.config)
    cfg.data.setdefault("folding", {})
    cfg.data["folding"] = {**cfg["folding"], "enabled": True}
    if a.start:
        cfg.data["folding"]["start_date"] = a.start

    store_path = a.store or str(Path(tempfile.mkdtemp()) / "verify.db")
    con = store.open_store(store_path)

    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), erp.Mapping(cfg.path(cfg["erp"]["mapping"])),
                cfg["sources"], cfg.base_dir)
    print("Syncing fold_production from Oracle (read-only)…")
    store.sync(con, e, 120, entities=["fold_production"], full_history=(), fabric_history=False, log=lambda *_: None)
    print("  fold_production rows:", con.execute("SELECT COUNT(*) FROM fold_production").fetchone()[0])

    rows = list(csv.reader(open(a.sheet1, newline="", encoding="utf-8-sig")))
    head = rows[0]
    ci = {k: _find(head, *v) for k, v in {
        "loom": ("loom",), "cut_date": ("cut date",), "cut_time": ("cut time",), "side": ("side",),
        "quality": ("quality",), "last_cut": ("last cut date",), "computed": ("computed meter", "computed mtr"),
        "fold": ("folding meter", "fold meter"), "pieces": ("pieces",), "status": ("status",),
    }.items()}
    n = skipped = 0
    with con:
        for r in rows[1:]:
            def g(k):
                # right-most non-empty of the field's (possibly repeated) columns, so the cleaned column wins
                for i in reversed(ci.get(k) or []):
                    if i < len(r) and str(r[i]).strip():
                        return r[i]
                return None
            # only rows the owner marked Approved are real production forms
            st = str(g("status") or "").strip().lower()
            if "approv" not in st:
                skipped += 1
                continue
            # loom is stored like "2.0" - take the FIRST digit group (re ...[-1] would turn "2.0" into loom 0)
            loom = re.findall(r"\d+", str(g("loom") or ""))
            cd = frun._iso_date(g("cut_date"))
            if not loom or not cd:
                continue
            pcs = _pieces(g("pieces"))
            # trust the pieces, not the sheet's Computed Meters column
            ft = parse.pieces_total(pcs)
            con.execute("INSERT INTO folding_readings (photo_hash, form_ix, model, loom, cut_date, cut_time, side, "
                        "quality, last_cut_date, written_total, forms_total_m, pieces_json, ok) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
                        (f"sheet:{n}", 0, "sheet", int(loom[0]), cd, g("cut_time"), parse.norm_side(g("side")),
                         g("quality"), frun._iso_date(g("last_cut")), g("fold"), ft, json.dumps(pcs)))
            n += 1
    print("  readings loaded from the sheet:", n, "| skipped (not Approved):", skipped)

    summ = engine.refresh(con, cfg)
    print("\n=== reconciliation ===")
    print("  rolls", summ["rolls"], "| auto-accepted", summ["accepted"], "| need review", summ["problem"],
          "| pending", summ["pending"])
    flags = Counter()
    for (fj,) in con.execute("SELECT flags_json FROM folding_rolls"):
        for f in (json.loads(fj or "{}").get("flags") or []):
            flags[f] += 1
    print("  flags:", dict(flags))
    print("\n=== a few PROBLEM rolls (check these against what you know) ===")
    for r in engine.rolls_view(con, cfg, audience="all")["rolls"]:
        if r["status"] == "problem":
            print(f"  loom {r['loom']} cut {r['cut_date']} {r['cut_time'] or ''}: forms {r['forms_total_m']} vs "
                  f"ERP {r['erp_total_m']} (diff {r['diff_m']}) scb {r['scoreboard_m']} -> {r['flags']}")
    print("\nCompare: do the auto-accepted rolls really match, and are the flagged ones genuinely off? "
          "Tell the dev the Pieces cell format if the piece counts look wrong.")


if __name__ == "__main__":
    main()
