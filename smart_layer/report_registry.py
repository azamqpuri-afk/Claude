"""
One list of every report, used by both the command line and the owner dashboard so the two never drift apart.

Each entry is  name -> (builder, label shown to the owner, day_report)
  builder(con, cfg, day) -> Report
  label      plain words for the dashboard's report menu
  day_report True when the report is for a single day (defaults to yesterday), False for a position "as of today"
"""

from datetime import date, timedelta

from .reports import finance, gatepass, payroll, production, reconcile, stock, store_extra
from .textile import beams, closing, contracts, gully, pilferage, sizing, stock_position


def _folding_rolls(con, cfg, day=None):     # lazy so the folding package (and its guarded Google imports) load on demand
    from .folding import report
    return report.rolls_report(con, cfg, day)


def _folding_pieces(con, cfg, day=None):
    from .folding import report
    return report.piece_log_report(con, cfg, day)


def _month_check(con, cfg, day=None):       # 0.24: month-end closing check (the month `day` falls in; dashboard picks one)
    from .web import looms
    return looms.month_check_report(con, cfg, day)


def _weft_check(con, cfg, day=None):        # 0.24: weft-issue check (rolling window ending at `day`)
    from .textile import weft_issue
    return weft_issue.weft_issue_report(con, cfg, day)


def _closing_stock(con, cfg, day=None):     # 0.24: physical stock count vs system stock (the month `day` falls in)
    from .web import stockcount
    return stockcount.closing_report(con, cfg, day)


def _prodverify(con, cfg, d0=None, d1=None):   # 0.24: per-roll ERP production check (single day or From/To range)
    from .folding import verify
    return verify.prodverify_report(con, cfg, d0, d1)


REPORTS = {
    "stock":        (stock.stock_status,            "Store: stock status (out / low / in stock)", False),
    "zero":         (stock.new_zero,                "Store: items newly at zero", False),
    "reorder":      (stock.reorder_list,            "Store: reorder list", False),
    "demand":       (stock.demand_list,             "Store: demand (what to buy, on usage)", False),
    "store-expense": (store_extra.store_expense,     "Store: expense (issues − returns), net", False),
    "issue-slips":  (store_extra.issue_slips,       "Store: issue slips", False),
    "store-returns": (store_extra.store_returns,     "Store: returns", False),
    "unused-stock": (store_extra.unused_stock,      "Store: unused stock (no issue for months)", False),
    "loom-consumption": (store_extra.loom_consumption, "Store: consumption by loom (monthly)", False),
    "production":   (production.daily_production,   "Production on the day (per loom)", True),
    "value":        (production.production_value,   "Production value (earnings per loom / contract)", True),
    "trial-balance": (finance.trial_balance,         "Finance: trial balance check (as of the To date)", False),
    "unbalanced":   (finance.unbalanced,             "Finance: unbalanced entries (debit ≠ credit)", False),
    "pilferage":    (pilferage.pilferage,           "Yarn: pilferage check", True),
    "beams":        (beams.beam_report,             "Beams on looms (days left, backups)", False),
    "weekly-beams": (beams.weekly_beam_report,      "Beams: weekly beam report (ERP + monitor rate)", False),
    "sizers":       (beams.sizer_ledger,            "Empty beams with sizers (by quantity)", False),
    "sizer-batches": (beams.empty_beam_batch_report, "Empty beams with sizers (batch ledger: short / overdue)", False),
    "sizer-ledger": (sizing.sizer_ledger_full,      "Sizer ledger (yarn, beams, gullay, balances)", False),
    "empty-beams":  (sizing.empty_beams,            "Empty beams in mill and at sizers (by size)", False),
    "sized-closing": (sizing.sized_yarn_closing,     "Sizing: sized-yarn closing count (per set)", False),
    "gully":        (gully.gully_report,            "Yarn: Gully Book (per yarn)", False),
    "set-yield":    (gully.set_yield_report,        "Yarn: Set Yield (warp length + shrinkage)", False),
    "folding-rolls": (_folding_rolls,                "Folding: rolls vs ERP + scoreboard", False),
    "folding-pieces": (_folding_pieces,              "Folding: piece log", False),
    "month-check":  (_month_check,                  "Weaving: month-end closing check (ERP vs scoreboard)", False),
    "weft-check":   (_weft_check,                   "Yarn: weft-issue check (issued vs scoreboard plan)", False),
    "weft-stock":   (lambda con, cfg, day=None: __import__("smart_layer.textile.weft_stock", fromlist=["report"]).report(con, cfg),
                     "Yarn: weft live stock (pool vs ERP godown)", False),
    "yarn-limits":  (lambda con, cfg, day=None: __import__("smart_layer.textile.yarn_limits", fromlist=["report"]).report(con, cfg, day),
                     "Yarn: issue limits per contract (allowed vs issued)", False),
    "closing-stock": (_closing_stock,                "Closing: physical stock count vs system (fabric + yarn)", False),
    "prodverify":   (_prodverify,                   "Weaving: ERP production check (per roll vs forms + scoreboard)", False),
    "weft-consumption": (sizing.weft_consumption,    "Yarn: weft consumption vs issued", False),
    "cost-metre":   (finance.cost_per_metre,        "Finance: cost per metre (with / without sizing)", False),
    "contracts":    (contracts.contract_progress,   "Weaving: contract progress", False),
    "yarn-shortage": (contracts.yarn_shortage,       "Yarn: shortage warning", False),
    "pnl":          (finance.pnl,                   "Finance: profit and loss", False),
    "balances":     (finance.balances,              "Finance: balance summary", False),
    "parties":      (finance.parties,               "Finance: party balances", False),
    "store-recon":  (reconcile.store_consumption,   "Store: consumption reconciliation", False),
    "yarn-stock":   (stock_position.yarn_stock,     "Yarn stock position", False),
    "fabric-stock": (stock_position.fabric_stock,   "Fabric stock position", False),
    "gate-register": (gatepass.register,            "Gate passes: latest register", False),
    "gate-summary": (gatepass.summary,              "Gate passes: summary by type", True),
    "gate-reg-check": (lambda con, cfg, day=None: __import__("smart_layer.gate_register", fromlist=["report"]).report(con, cfg, day),
                       "Gate: register vs ERP cross-check", False),
    "wage-bill":    (payroll.wage_bill,             "Payroll: wage bill by section", False),
    "payslips":     (payroll.payslips,              "Payroll: payslips for the period", False),
    "staff":        (payroll.staff,                 "Payroll: employee list", False),
    "emp-loans":    (payroll.loans,                 "Payroll: employee loans & advances", False),
}

NAMES = list(REPORTS)

# reports that take a from/to window (builder signature (con, cfg, d0, d1)); everything else takes a single as-of day.
RANGE = {"unbalanced", "store-expense", "issue-slips", "store-returns", "loom-consumption", "weft-consumption", "prodverify"}

# item AR-3: the broad section each report belongs to, for grouping it on a tab (e.g. the Weaving tab's reports card).
# Reports not listed here have section "" and appear only in the full Reports tab. Kept generic - no mill specifics.
SECTIONS = {
    "production": "weaving", "value": "weaving", "contracts": "weaving", "month-check": "weaving", "weft-check": "weaving",
    "weft-stock": "weaving",
    "yarn-limits": "weaving",
    "prodverify": "weaving",
    "beams": "beams", "weekly-beams": "beams", "sizers": "beams", "sizer-batches": "beams", "empty-beams": "beams",
    "sizer-ledger": "sizing", "sized-closing": "sizing", "weft-consumption": "sizing",
    "gully": "sizing", "set-yield": "sizing",
    "folding-rolls": "folding", "folding-pieces": "folding",
}


def section_of(name):
    """The broad section a report belongs to ("weaving"/"beams"/"sizing"/...), or "" when it is not grouped."""
    return SECTIONS.get(name, "")


def build(con, cfg, name, day=None, d0=None, d1=None):
    """The Report for one name. A range report uses d0/d1 (To defaults to today, From to a year before). Every other
    report is a single-day / position report and uses the To date as its as-of (falling back to its own default)."""
    builder = REPORTS[name][0]
    if name in RANGE:
        return builder(con, cfg, d0, d1 or day)
    return builder(con, cfg, report_day(name, d1 or day))


def report_day(name, day=None):
    if day:
        return day
    return date.today() - timedelta(days=1) if REPORTS[name][2] else date.today()


def menu():
    """[(name, label, is_range)] for the dashboard's report list (is_range = the report uses the From/To window)."""
    return [(name, label, name in RANGE) for name, (_, label, _) in REPORTS.items()]
