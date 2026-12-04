"""Registry reports (PDF / Excel / CLI) for Folding: the rolls reconciliation and the flat piece log."""

from datetime import date

from ..reports import Report
from . import engine


def rolls_report(con, cfg, day=None):
    v = engine.rolls_view(con, cfg, day or date.today(), audience="all")
    cols = ["Loom", "Cut date", "Cut time", "Quality", "Forms m", "ERP m", "Diff m", "Scoreboard m", "Status", "Flags"]
    rows = [[r["loom"], r["cut_date"], (r["cut_time"] or ""), (r["quality"] or ""), r["forms_total_m"],
             r["erp_total_m"], r["diff_m"], r["scoreboard_m"], r["status"],
             ", ".join(engine.FLAG_LABELS.get(f, f) for f in r["flags"])] for r in v["rolls"]]
    need = sum(1 for r in v["rolls"] if r["status"] == "problem")
    summary = ["Folding rolls — the forms read from photos reconciled against the ERP production and the scoreboard.",
               f"{len(rows)} roll(s); {need} need a look. Forms total vs ERP (A+B); a difference beyond the tolerance "
               "is flagged."]
    return Report("Folding rolls", cols, rows, summary)


def piece_log_report(con, cfg, day=None):
    v = engine.piece_log(con, cfg)
    cols = ["Loom", "Cut date", "Quality", "Side", "Piece", "Length m", "Grade", "Rejected", "Source"]
    rows = [[r["loom"], r["cut_date"], (r["quality"] or ""), (r["side"] or ""), r["seq"], r["length_m"],
             (r["grade"] or ""), ("yes" if r["rejected"] else ""), r["source"]] for r in v["rows"]]
    return Report("Folding piece log", cols, rows,
                  [f"{len(rows)} piece(s). Each piece folded, from the OCR of the forms or the one-time sheet import."])
