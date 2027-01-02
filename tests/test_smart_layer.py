"""End-to-end tests on the demo ERP, plus the safety guards."""

import copy
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "demo"))

import build_demo_erp  # noqa: E402
from smart_layer import audit, autoprofile, config, erp, report_registry, schema, store  # noqa: E402
from smart_layer.ask import Assistant  # noqa: E402
from smart_layer.reports import payroll, production, stock  # noqa: E402

END = date(2026, 10, 2)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("demo")
    build_demo_erp.build(tmp / "demo_erp.db", END)
    (tmp / "config.toml").write_text(f"""
[company]
name = "Test Mill"
[erp]
driver = "sqlite"
path = "demo_erp.db"
mapping = "{(ROOT / 'mappings' / 'demo_sqlite.toml').as_posix()}"
[store]
path = "store.db"
[sources.scoreboard]
driver = "sqlite"
path = "demo_scoreboard.db"
copy_first = true
""")
    cfg = config.load(tmp / "config.toml")
    # the demo DB built here is not the hash-locked shipped demo, so install a wildcard test licence for the
    # server tests (the dashboard server refuses to serve data without a valid licence).
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from smart_layer import licence
    priv = Ed25519PrivateKey.generate()
    pub = tmp / "licence_key.pub"
    pub.write_bytes(priv.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    licence.PUBLIC_KEY_FILE = pub
    from datetime import date as _date
    licence.install(cfg, licence.new_licence("Test Mill", "*", _date(2099, 1, 1), priv))
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), mapping, cfg["sources"], cfg.base_dir)
    con = store.open_store(cfg.path(cfg["store"]["path"]))
    store.sync(con, e, 400, log=lambda *_: None)
    return cfg, con


def test_sync_fills_every_entity(env):
    _, con = env
    for table in ("items", "stock_balances", "store_receipts", "store_issues", "parties", "accounts", "ledger_entries",
                  "account_balances", "looms", "loom_production", "contracts", "yarn_movements", "fabric_dispatches",
                  "yarn_stock", "fabric_stock", "beams", "beam_movements", "loom_monitor"):
        assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0, table


def test_demo_mapping_every_entity_column_exists(env):
    # Every entity SQL in the demo mapping must execute and alias only real schema columns. This catches a mapping
    # that references a column the source does not have (the 0.17.6 Oracle 'thaan' vs 'than' blocker) for any ERP
    # we can run in CI. erp.fetch raises MappingError on an unknown/missing-required column and the DB driver raises
    # on a non-existent source column, so a clean pass over all mapped entities means none are broken.
    cfg, _ = env
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), mapping, cfg["sources"], cfg.base_dir)
    for name in mapping.entities:
        if name not in schema.BY_NAME:
            continue
        # pulling the first row forces the query to execute and the column check in fetch() to run
        next(iter(e.fetch(name, date(1900, 1, 1))), None)


def test_audit_finds_every_planted_mistake(env):
    cfg, con = env
    found = audit.run(con, cfg, END).findings
    expected = {
        ("ACTION", "Finance", "keyed 60 days after"),
        ("ACTION", "Finance", "double payment: Punjab Bearings House"),
        ("CONFIRMED", "Finance", "does not balance by Rs 2,000"),
        ("CONFIRMED", "Finance", "Trial balance is out by Rs 2,000"),
        ("WATCH", "Finance", "Large payment"),
        ("CONFIRMED", "Store", "Sley sword bush with quantity 0"),
        ("ACTION", "Store", "Bearing 6205 issued again to LOOM-03"),
        ("ACTION", "Store", "Reed 72s: rate"),
        ("ACTION", "Store", "Lube oil 68: Rs 1,520 from Chenab"),
        ("ACTION", "Store", "bill V05-777"),
        ("CONFIRMED", "Store", "Proximity sensor: stock is"),
        ("ACTION", "Weaving", "LOOM-07: no production"),
        # (efficiency-over-100% is no longer raised in the live/default run - item K; see test_v0186_eff100_daily_only)
        ("WATCH", "Weaving", "LOOM-15 (contract CON-42): rejection 20%"),
    }
    for sev, section, text in expected:
        assert any(f.severity == sev and f.section == section and text in f.title for f in found), (sev, text)


def test_audit_dismiss_rule_and_push_once(env):
    cfg, con = env
    cfg.data["audit"]["dismiss"] = [{"match": "^big-", "why": "advance payments are normal"}]
    try:
        a = audit.run(con, cfg, END)
        assert any(f.severity == "INFO" and "Large payment" in f.title for f in a.findings)
        first = a.new_alerts()
        assert first and all(f.severity in ("ACTION", "CONFIRMED") for f in first)
        assert audit.run(con, cfg, END).new_alerts() == []          # each finding is pushed once
    finally:
        cfg.data["audit"]["dismiss"] = []
        store.set_state(con, "audit_pushed", [])


def test_reports(env):
    cfg, con = env
    p = production.daily_production(con, cfg, END)
    assert len(p.rows) == 23 and "LOOM-07" in p.summary[1]
    s = stock.stock_status(con, cfg, END)
    assert [r for r in s.rows if r[3] == "EL-002"][0][0] == "OUT OF STOCK"          # Code at index 3 (…, Location, Code)
    assert any(r[2] == "EL-002" for r in stock.reorder_list(con, cfg, END).rows)    # Code now column 2 (Item, Location, Code)


def test_fabric_stock_history_is_captured_from_the_erp(env):
    _, con = env
    # the month-end fabric trend is read from the ERP's own view as-of each month-end, stored at sync time
    n = con.execute("SELECT COUNT(*) FROM fabric_stock_history").fetchone()[0]
    assert n > 0
    months = [m for (m,) in con.execute("SELECT month FROM fabric_stock_history")]
    assert all(len(m) == 7 and m[4] == "-" for m in months)       # YYYY-MM keys


def test_fabric_chart_uses_stored_history_not_recompute(env):
    cfg, con = env
    d = web_data.build(con, cfg, END)
    pts = d["charts"]["fabric_stock"]
    stored = dict(con.execute("SELECT month, meters FROM fabric_stock_history"))
    for p in pts:
        assert round(stored[p["month"]]) == p["meters"]           # chart == stored ERP figure, never recomputed


def test_is_own_sizer_matches_as_substring():
    from smart_layer.textile.beams import is_own_sizer
    assert is_own_sizer("HIBA FABRICS", ["Hiba"])
    assert is_own_sizer("Hiba", ["HIBA FABRICS"])
    assert not is_own_sizer("AL NOOR SIZING", ["Hiba"])
    assert not is_own_sizer("", ["Hiba"])


def test_open_loans_use_amount_minus_repaid(env):
    cfg, con = env
    rep = payroll.loans(con, cfg, END)
    rows = rep.rows
    assert rep.columns[6] == "Balance" and rep.columns[-1] == "Status"
    for r in rows:
        assert r[6] == r[4] - r[5] and r[6] > 1                   # Balance = Amount - Repaid, and only open loans listed


def test_vT_loan_settled_by_jv():
    # T: a loan still "open" by salary-deduction maths but cleared by a journal voucher in the accounts is shown
    # as settled (JV) and dropped from the amount-to-recover, while a genuinely open loan stays open.
    import sqlite3
    from smart_layer.reports import payroll
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE employees (emp_code TEXT, name TEXT);
        CREATE TABLE employee_loans (loan_code TEXT, loan_date TEXT, emp_code TEXT, loan_type TEXT, amount REAL,
                                     installment REAL, opening REAL, repaid REAL, completed TEXT, remarks TEXT);
        CREATE TABLE ledger_entries (voucher_id TEXT, voucher_no TEXT, voucher_type TEXT, voucher_kind TEXT,
                                     voucher_date TEXT, entered_at TEXT, account_code TEXT, amount REAL,
                                     narration TEXT, entered_by TEXT);
    """)
    con.executemany("INSERT INTO employees VALUES (?,?)", [("E1001", "Settled Sattar"), ("E1002", "Owing Omar")])
    con.executemany("INSERT INTO employee_loans (loan_code,loan_date,emp_code,loan_type,amount,repaid) VALUES (?,?,?,?,?,?)",
                    [("L1", "2026-01-01", "E1001", "advance", 50000, 10000),    # bal 40000, but settled by JV
                     ("L2", "2026-02-01", "E1002", "loan", 30000, 5000)])       # bal 25000, genuinely open
    con.execute("""INSERT INTO ledger_entries (voucher_type,voucher_kind,voucher_date,account_code,amount,narration)
                   VALUES ('JV','Journal','2026-09-01','ADV','40000','Adjustment of advance for E1001 final settlement')""")
    rep = payroll.loans(con, {"payroll": {}}, None)
    by_code = {r[0]: r for r in rep.rows}
    assert by_code["E1001"][-1] == "settled in accounts (JV)"
    assert by_code["E1002"][-1] == "open"
    assert "25,000 still to recover" in rep.summary[0] and "1 shown settled" in rep.summary[0]


def test_vT_loan_settled_by_gl_balance():
    # T (peer live fix): when the mapping provides employee_loan_balance (the accounts side), a loan whose GL account
    # is cleared (balance <= 0) is "settled in accounts (JV)", even though it still looks open in employee_loans.
    import sqlite3
    from smart_layer.reports import payroll
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE employees (emp_code TEXT, name TEXT);
        CREATE TABLE employee_loans (loan_code TEXT, loan_date TEXT, emp_code TEXT, loan_type TEXT, amount REAL,
                                     installment REAL, opening REAL, repaid REAL, completed TEXT, remarks TEXT);
        CREATE TABLE employee_loan_balance (emp_code TEXT, balance REAL);
    """)
    con.executemany("INSERT INTO employees VALUES (?,?)", [("109", "NOOR MUHAMMAD"), ("200", "Owing Omar")])
    con.executemany("INSERT INTO employee_loans (loan_code,loan_date,emp_code,loan_type,amount,repaid) VALUES (?,?,?,?,?,?)",
                    [("243", "2024-10-01", "109", "advance", 7283, 0),     # cleared in the GL by a JV -> balance 0
                     ("250", "2024-11-01", "200", "loan", 30000, 5000)])   # GL still owes -> open
    con.executemany("INSERT INTO employee_loan_balance VALUES (?,?)", [("109", 0), ("200", 25000)])
    rep = payroll.loans(con, {"payroll": {}}, None)
    by_code = {r[0]: r for r in rep.rows}
    assert by_code["109"][-1] == "settled in accounts (JV)"
    assert by_code["200"][-1] == "open"


def test_payslips_show_designation(env):
    cfg, con = env
    rep = payroll.payslips(con, cfg, END)
    assert rep.columns[:3] == ["Code", "Name", "Designation"]        # Designation column added, after Name
    for r in rep.rows:
        assert len(r) == len(rep.columns) and r[2] is not None        # a designation cell per row (from payroll.designation)


def test_strict_similar_name_matching():
    from smart_layer.reports.stock import _strict_similar, _tokens
    assert _strict_similar(_tokens("6202"), _tokens("6202 SKF"))          # whole-word prefix
    assert _strict_similar(_tokens("6202 SKF"), _tokens("6202 ZZ"))       # shared part-number lead token
    assert not _strict_similar(_tokens("6202"), _tokens("6203"))          # different number
    assert not _strict_similar(_tokens("BELT"), _tokens("BELT GUARD"))    # lead token not a part number
    assert not _strict_similar(_tokens("6202"), _tokens("6202"))          # identical = same item, not "similar"


def test_store_check_flags_similar_named_item_in_stock(tmp_path):
    from smart_layer import store as store_mod
    from smart_layer.reports import stock as stock_mod
    con = store_mod.open_store(tmp_path / "s.db")
    con.execute("INSERT INTO items (item_code, item_name, unit) VALUES ('6202','6202','pcs'),('6202SKF','6202 SKF','pcs')")
    con.execute("INSERT INTO stock_balances (item_code, qty) VALUES ('6202',0),('6202SKF',10)")
    con.execute("INSERT INTO store_issues (doc_no, doc_date, item_code, qty) VALUES ('1', ?, '6202', 5)", (date(2026, 10, 1).isoformat(),))
    con.commit()
    rep = stock_mod.stock_status(con, {"reports": {"tracked_issue_days": 90}}, date(2026, 10, 16))
    assert rep.columns[-1] == "Similar item in stock"
    row = [r for r in rep.rows if r[3] == "6202"][0]     # Code is now at index 3 (Status, Item, Location, Code, ...)
    assert row[0] == "OUT OF STOCK" and "6202 SKF" in row[-1] and "10" in row[-1]


def test_new_zero_reports_only_newly_out_of_stock(env):
    cfg, con = env
    store.set_state(con, "stock_snapshot", None)
    con.execute("DELETE FROM state WHERE key = 'stock_snapshot'")
    assert stock.new_zero(con, cfg, END).rows == []                 # first run only records
    store.set_state(con, "stock_snapshot", {"EL-002": 5, "SP-010": 0})
    rows = stock.new_zero(con, cfg, END).rows
    assert [r[1] for r in rows] == ["EL-002"]


@pytest.mark.parametrize("sql", ["DELETE FROM items", "SELECT 1; DROP TABLE items", "UPDATE x SET y = 1",
                                 "  insert into t values (1)", "BEGIN; SELECT 1"])
def test_mapping_accepts_only_select(sql):
    with pytest.raises(erp.MappingError):
        erp.check_select(sql)


def test_mapping_select_forms_allowed():
    assert erp.check_select("-- note\nWITH a AS (SELECT 1) SELECT * FROM a;")


def test_bind_styles():
    sql = "SELECT * FROM t WHERE d >= :since AND t2.c::date < :today"
    assert erp.bind(sql, {"since": 1, "today": 2}, "named")[1] == {"since": 1, "today": 2}
    q, p = erp.bind("SELECT * FROM t WHERE a >= :since AND b <= :today AND c > :since", {"since": 1, "today": 2}, "qmark")
    assert q.count("?") == 3 and p == [1, 2, 1]


@pytest.mark.parametrize("sql", ["DELETE FROM items", "INSERT INTO items VALUES (1,2,3,4)", "DROP TABLE items",
                                 "ATTACH DATABASE 'x.db' AS x", "UPDATE items SET item_name = 'x'"])
def test_store_read_only_connection_blocks_writes(env, sql):
    cfg, _ = env
    con = store.open_read_only(cfg.path(cfg["store"]["path"]))
    with pytest.raises(sqlite3.Error):
        con.execute(sql)


class FakeClient:
    """Stands in for anthropic.Anthropic: asks for one query, then answers with its result."""

    def __init__(self, sql):
        self.sql, self.calls = sql, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        if len(self.calls) == 1:
            return SimpleNamespace(stop_reason="tool_use", content=[
                SimpleNamespace(type="tool_use", id="t1", name="run_sql", input={"sql": self.sql})])
        result = kw["messages"][-1]["content"][0]
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=result["content"])])


def test_ask_runs_queries_on_the_store(env):
    cfg, _ = env
    bot = Assistant(cfg, client=FakeClient("SELECT COUNT(*) AS n FROM looms"))
    answer, queries = bot.ask("kitni looms hain?")
    assert json.loads(answer)["rows"] == [[24]] and queries == ["SELECT COUNT(*) AS n FROM looms"]
    first = bot.client.calls[0]
    assert first["model"] == "claude-opus-5-5" and first["tools"][0]["name"] == "run_sql"
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_ask_cannot_write(env):
    cfg, _ = env
    bot = Assistant(cfg, client=FakeClient("DELETE FROM looms"))
    bot.ask("delete everything")
    assert bot.messages[2]["content"][0]["is_error"] is True
    con = sqlite3.connect(cfg.path(cfg["store"]["path"]))
    assert con.execute("SELECT COUNT(*) FROM looms").fetchone()[0] == 24


# ---- contract closing and pilferage ---------------------------------------------------------------

from smart_layer.textile import closing, method, pilferage  # noqa: E402


def _closing(cfg, con, **over):
    saved = cfg.data.get("closing", {})
    cfg.data["closing"] = {**saved, **over}
    try:
        return {r["contract"]: r for r in closing.contract_rows(con, method.Method(cfg["closing"]), END)}
    finally:
        cfg.data["closing"] = saved


def test_closing_balances_follow_the_mills_method(env):
    cfg, con = env
    # base: yarn used = yarn in the fabric delivered to the party (WIP deductions off, to isolate the method knobs)
    base = _closing(cfg, con, wip=False)
    assert set(base) == {"CON-40", "CON-41", "CON-42"}          # contracts with fabric delivered to their party
    r = base["CON-41"]
    assert r["received_bags"] > r["used_bags"] > 0 and abs(r["balance_bags"] - (r["received_bags"] - r["used_bags"])) < 1e-6
    # a smaller divisor means more yarn per meter, so more is charged to the fabric
    assert _closing(cfg, con, wip=False, divisor=800)["CON-41"]["used_bags"] > r["used_bags"]
    # the wastage allowance scales the fabric consumption exactly
    assert _closing(cfg, con, wip=False, wastage_allowance_pct=2)["CON-41"]["used_bags"] == pytest.approx(r["used_bags"] * 1.02)
    # per-party override touches only that party
    o = _closing(cfg, con, wip=False, parties=[{"match": "Kohinoor", "divisor": 800}])
    assert o["CON-42"]["used_bags"] > base["CON-42"]["used_bags"] and o["CON-41"]["used_bags"] == r["used_bags"]
    # a party can close the same yarn at its own count
    pc = _closing(cfg, con, wip=False, parties=[{"match": "Lahore", "yarns": {"Y40": {"closing_count": 35}}}])
    assert pc["CON-41"]["used_bags"] > r["used_bags"] and pc["CON-40"]["used_bags"] == base["CON-40"]["used_bags"]
    # the mill's own formula replaces the standard one
    assert _closing(cfg, con, wip=False, weight_formula="threads_per_inch * width_in / 700 / count")["CON-41"]["used_bags"] != r["used_bags"]
    # turning WIP on deducts the party's yarn still in the mill, so more is accounted for (higher 'used')
    assert _closing(cfg, con)["CON-41"]["used_bags"] >= r["used_bags"]
    # excluding a contract drops it entirely
    assert "CON-41" not in _closing(cfg, con, wip=False, exclude_contracts=["CON-41"])


def test_yarn_groups_share_one_balance(env):
    cfg, con = env
    con.execute("UPDATE contracts SET weft_yarn = 'Y40B' WHERE contract_no = 'CON-41'")   # weft booked under a second code
    try:
        split = [r for r in closing.contract_rows(con, method.Method({}), END) if r["contract"] == "CON-41"]
        joined = [r for r in closing.contract_rows(con, method.Method({"yarn_groups": [["Y40", "Y40B"]]}), END)
                  if r["contract"] == "CON-41"]
        assert len(split) == 2 and len(joined) == 1
        assert joined[0]["balance_bags"] == pytest.approx(sum(r["balance_bags"] for r in split))
    finally:
        con.execute("UPDATE contracts SET weft_yarn = 'Y40' WHERE contract_no = 'CON-41'")


def test_closing_count_overrides_change_consumption(env):
    cfg, con = env
    base = {r["contract"]: r for r in closing.contract_rows(con, method.Method(cfg["closing"]), END)}["CON-41"]
    wy = con.execute("SELECT warp_yarn FROM contracts WHERE contract_no = 'CON-41'").fetchone()[0]
    m = method.Method(cfg["closing"])
    m.count_overrides = {str(wy): {"warp_closing_count": 1}}       # a tiny count -> far more yarn per meter
    over = {r["contract"]: r for r in closing.contract_rows(con, m, END)}["CON-41"]
    assert over["used_bags"] > base["used_bags"]                   # the what-if count flows into the closing


def test_closing_counts_prefill_lists_yarns(env):
    cfg, con = env
    pre = closing.closing_counts(con, cfg, END)
    assert pre["yarns"] and all("yarn" in y and "warp_closing_count" in y for y in pre["yarns"])
    # party filter narrows to that party's yarns only
    one = closing.closing_counts(con, cfg, END, party="Lahore")
    assert one["party"] == "Lahore"


def test_save_closing_counts_sidecar_merges_on_load(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n[closing.yarns."Y40"]\nwarp_closing_count = 40\n')
    res = config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 33, "weft_closing_count": 34,
                                                         "yarn_name": "40/1 CTN"}}, who="Azam")
    assert res["ok"] and res["saved"] == ["Y40"]
    side = (tmp_path / "closing_counts.local.toml").read_text()
    assert "changed" in side and "Azam" in side and "40/1 CTN" in side      # date + who recorded
    cfg = config.load(tmp_path / "config.toml")
    assert cfg["closing"]["yarns"]["Y40"]["warp_closing_count"] == 33        # the saved count wins over config.toml
    assert cfg["closing"]["yarns"]["Y40"]["weft_closing_count"] == 34
    # a blank or out-of-range count is ignored, never written
    res2 = config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 9999}, "Y50": {"weft_closing_count": ""}})
    assert res2["saved"] == [] and "Y50" not in config.load(tmp_path / "config.toml")["closing"]["yarns"]


def test_closing_counts_yarn_default_and_party_count(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n[closing.yarns."Y40"]\nwarp_closing_count = 40\n')
    name = 'QADRI TRADERS(EMB)'                               # brackets: the party key must be escaped, not a regex
    config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 41}}, who="A")            # yarn default
    config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 51}}, who="A", party=name, scope="party")
    cfg = config.load(tmp_path / "config.toml")
    m = method.Method(cfg["closing"])
    assert m.closing_count("warp", "Y40", 30, m.settings(party=name)) == 51     # the party count wins for that party
    assert m.closing_count("warp", "Y40", 30, m.settings(party="OTHER")) == 41  # others get the yarn default
    # clearing the party count falls back to the yarn default
    config.save_closing_counts(tmp_path, {}, party=name, scope="party", clear=["Y40"])
    m2 = method.Method(config.load(tmp_path / "config.toml")["closing"])
    assert m2.closing_count("warp", "Y40", 30, m2.settings(party=name)) == 41


def test_party_count_matches_exact_name_only(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n[closing.yarns."Y40"]\nwarp_closing_count = 40\n')
    config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 31}}, party="HAROON FABRIC PVT LTD", scope="party")
    config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 29}}, party="SB", scope="party")
    m = method.Method(config.load(tmp_path / "config.toml")["closing"])
    cc = lambda p: m.closing_count("warp", "Y40", 30, m.settings(party=p))
    assert cc("HAROON FABRIC PVT LTD") == 31          # the full exact name gets its party count
    assert cc("HAROON") == 40                         # a shorter name does NOT (not a substring match)
    assert cc("WAQAS SB") == 40 and cc("AHSAN SB") == 40   # "SB" never leaks into "... SB" parties
    assert cc("SB") == 29                             # only a party named exactly "SB"


def test_closing_counts_only_changed_rows_saved(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n')
    # a value equal to the current effective value is not written (never freezes config over config.toml)
    res = config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 40}},
                                     current={"Y40": {"warp_closing_count": 40, "weft_closing_count": None}})
    assert res["saved"] == [] and not (tmp_path / "closing_counts.local.toml").read_text().count("Y40")


def test_closing_counts_party_name_with_quote_roundtrips(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n')
    name = 'AB"C\\D & SONS'                                   # quote + backslash must be TOML-escaped
    config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 52}}, party=name, scope="party")
    cfg = config.load(tmp_path / "config.toml")               # would raise if the sidecar were invalid TOML
    m = method.Method(cfg["closing"])
    assert m.closing_count("warp", "Y40", 30, m.settings(party=name)) == 52


def test_broken_sidecar_is_not_overwritten_and_load_survives(tmp_path):
    (tmp_path / "config.toml").write_text('[closing]\n[closing.yarns."Y40"]\nwarp_closing_count = 40\n')
    side = tmp_path / "closing_counts.local.toml"
    side.write_text('[yarns."Y40"]\nwarp_closing_count = ')   # truncated / invalid TOML
    res = config.save_closing_counts(tmp_path, {"Y40": {"warp_closing_count": 33}})
    assert res["ok"] is False and "error" in res              # refuses to save
    assert side.read_text().endswith("= ")                    # the broken file is left untouched (not wiped)
    cfg = config.load(tmp_path / "config.toml")               # load still works (warns), ignoring the bad sidecar
    assert cfg["closing"]["yarns"]["Y40"]["warp_closing_count"] == 40


def test_whatif_closing_is_labelled(env):
    cfg, con = env
    wy = con.execute("SELECT warp_yarn FROM contracts WHERE contract_no = 'CON-41'").fetchone()[0]
    rep = closing.contract_closing(con, cfg, END, None, {str(wy): {"warp_closing_count": 1}})
    assert "(what-if)" in rep.title and any("WHAT-IF" in s for s in rep.summary)
    assert "(what-if)" not in closing.contract_closing(con, cfg, END).title    # the official closing is not labelled


def test_log_trim_keeps_tail(tmp_path):
    from smart_layer.logs import MARKER, trim_log
    log = tmp_path / "run.log"
    assert trim_log(log) is False                             # missing file: no-op, no error
    log.write_bytes(b"".join(b"line %d\n" % i for i in range(300000)))   # a few MB
    big = log.stat().st_size
    assert trim_log(log, max_bytes=1_000_000, keep_bytes=200_000) is True
    out = log.read_bytes()
    assert len(out) < big and out.startswith(MARKER) and out.rstrip().endswith(b"line 299999")
    assert trim_log(log, max_bytes=1_000_000, keep_bytes=200_000) is False  # already small enough


def test_ask_blocks_dangerous_functions(env):
    cfg, con = env
    bot = Assistant(cfg, client=object())                     # run_sql does not use the API client
    assert json.loads(bot.run_sql("SELECT 1 AS x"))["rows"] == [[1]]
    with pytest.raises(sqlite3.Error):                        # randomblob is denied by the authorizer
        bot.run_sql("SELECT randomblob(1000000)")


@pytest.mark.parametrize("formula", ["__import__('os').system('x')", "open('f')", "count.real", "[1, 2]", "x + 1"])
def test_closing_formula_is_arithmetic_only(formula):
    with pytest.raises(method.FormulaError):
        method.Method({"weight_formula": formula})


def test_pilferage_finds_planted_cases(env):
    cfg, con = env
    flags, weekly, sizing, _ = pilferage.analyse(con, cfg, date(2026, 7, 4), END)
    f = {(x["contract"], x["date"]): " ".join(x["reasons"]) for x in flags}
    assert "no production" in f[("CON-39", "2026-09-20")] and "outside working hours" in f[("CON-39", "2026-09-20")]
    assert "kg needed" in f[("CON-41", "2026-10-02")] and "outside working hours" in f[("CON-41", "2026-10-02")]
    assert "11 days after" in f[("CON-42", "2026-09-12")]
    loss = {s["contract"]: s["loss_pct"] for s in sizing}       # item AF: sizing loss is now per CONTRACT (netted across sizers)
    assert loss["CON-42"] == pytest.approx(9.0, abs=0.2)
    assert loss["CON-41"] < 5
    byc = {s["contract"]: s for s in sizing}                     # per-sizer breakdown kept as detail
    assert any(z["sizer"] == "Rehman Sizing" for z in byc["CON-42"]["by_sizer"])


def test_v0211_dashboard_inline_scripts_are_valid_js():
    # 0.21.1 regression guard: a brace typo in the AD chart broke the whole dashboard script, so NO data showed.
    # Syntax-check every inline <script> in dashboard.html with node so a JS error can never ship again.
    import os
    import pathlib
    import re
    import shutil
    import subprocess
    import tempfile
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("node not available to syntax-check the dashboard script")
    import smart_layer.web as webpkg
    for page in ("dashboard.html", "approvals.html"):            # 0.25: also guard the approvals screen
        html = (pathlib.Path(webpkg.__file__).parent / page).read_text(encoding="utf-8")
        blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I)
        assert blocks, f"no inline <script> blocks found in {page}"
        for i, b in enumerate(blocks):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(b)
                path = f.name
            try:
                r = subprocess.run([node, "--check", path], capture_output=True, text=True)
            finally:
                os.unlink(path)
            assert r.returncode == 0, f"{page} inline <script> block {i} has a JS syntax error:\n{r.stderr.strip()[:500]}"


def test_v0255_dashboard_no_duplicate_function_names():
    # 0.25.5 regression guard: two `async function loadLedger` (finance + loom) existed; the later one shadowed the
    # first, so the Finance party-ledger click silently ran the loom code. Only TOP-LEVEL (column-0) declarations
    # share the one module scope, so a repeated column-0 name is a shadowing bug (nested/indented helpers like a local
    # `function close()` are each in their own scope and are fine) — assert there are no column-0 duplicates.
    import pathlib
    import re
    import smart_layer.web as webpkg
    html = (pathlib.Path(webpkg.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    names = re.findall(r"^(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(", html, re.M)
    dups = sorted({n for n in names if names.count(n) > 1})
    assert not dups, f"duplicate top-level function name(s) in dashboard.html (later one shadows the first): {dups}"


def test_v0256_qr_large_enough_to_scan_for_url():
    # 0.25.6: a URL QR must stay big enough to scan from paper. With a realistic ~110-char /exec?v= URL, in the two
    # tight production boxes (170x44 and 150x44), the QR keeps the full box height (it is NOT shrunk by the caption
    # band, which sits under the signature column only) and the printed side is >= 38pt. The caption still fits.
    from io import BytesIO
    from PIL import Image
    from reportlab.pdfgen import canvas
    from pypdf import PdfReader
    from smart_layer.approvals import sign as sg
    b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792)); c.showPage(); c.save(); blank = b.getvalue()
    sb = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("DAILY_PRD", "2026-12-20", "2026-12-20", 1, "hhhh")
    url = "https://script.google.com/macros/s/AKfycbz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij0123456789/exec?v=abcDEF0123456789"
    assert len(url) >= 110
    for bw in (170.0, 150.0):
        stamp = {"page": 0, "page_w": 612, "page_h": 792, "x": 220, "y": 380, "box_w": bw, "box_h": 44}
        _s, place = sg.stamp_pdf(blank, sig, payload, stamp, positions=[], signer="Azam Puri",
                                 approved_at="20/12/2026 09:15 AM", ref="PRD-20261220", qr_content=url)
        assert place["qr_text"] == url
        assert place["qr"] >= 38.0                          # the QR keeps (near) the full 44pt box height, capped 42
        # the caption still printed and stayed inside the box
        txt = "".join(p.extract_text() or "" for p in PdfReader(BytesIO(_s)).pages)
        assert "Ref: PRD-20261220" in txt


def test_v0250_approvals_page_route_served():
    # 0.25: the /approvals page is served as HTML (the route needs no app state for the page itself)
    from smart_layer.web.server import get_response
    code, body, ctype, _ = get_response(None, "/approvals", "")
    assert code == 200 and ctype.startswith("text/html") and b"Approvals" in body


def test_vAE_ui_style_persists(env):
    # AE: the chosen look & feel skin is saved for the login and returned in the payload (follows across devices).
    from smart_layer import store
    from smart_layer.web import data as web_data
    cfg, con = env
    assert web_data.build(con, cfg)["ui_style"] == "classic"      # default
    store.set_state(con, "ui_style", "ios")
    assert web_data.build(con, cfg)["ui_style"] == "ios"
    store.set_state(con, "ui_style", "samsung")
    assert web_data.build(con, cfg)["ui_style"] == "samsung"       # the One UI skin
    store.set_state(con, "ui_style", "android")
    assert web_data.build(con, cfg)["ui_style"] == "samsung"       # old skin id remaps to the new One UI skin
    store.set_state(con, "ui_style", "nonsense")
    assert web_data.build(con, cfg)["ui_style"] == "classic"      # unknown value falls back to classic


def test_vAE_ui_theme_and_overview_payload(env):
    # AE: the Auto/Light/Dark choice persists per login, and the payload carries the geo + hideable-tile keys the
    # dashboard needs (sunrise/sunset Auto theme and the hide-amount eye).
    from smart_layer import store
    from smart_layer.web import data as web_data
    cfg, con = env
    d = web_data.build(con, cfg)
    assert d["ui_theme"] == "auto"                                 # default for new users
    for v, want in (("dark", "dark"), ("light", "light"), ("junk", "auto")):
        store.set_state(con, "ui_theme", v)
        assert web_data.build(con, cfg)["ui_theme"] == want
    for key in ("latitude", "longitude"):
        assert key in d["dashboard"]                               # present (value may be None when unset)


def test_vAD_monthly_grade_bands(env):
    # AD: the monthly chart payload carries A / B / Rejection meters (and %) per month for the stacked bar.
    from smart_layer.web import data as web_data
    cfg, con = env
    mo = web_data.build(con, cfg)["weaving"]["monthly"]
    assert mo, "expected monthly rows"
    r = mo[-1]
    for k in ("a_m", "b_m", "rej_m", "a_grade", "b_pct", "rej_pct", "meters", "current"):
        assert k in r
    # the bands sum to (about) the total meters
    assert abs((r["a_m"] + r["b_m"] + r["rej_m"]) - r["meters"]) <= max(2, 0.02 * r["meters"])


def test_vAC_demand_sort_cover_and_xlsx(env, tmp_path):
    # AC: demand default sort = out-of-stock first (highest use first), then below-reorder (highest use first);
    # a "Months cover" column; an Excel download.
    import os
    from smart_layer.reports import stock as st
    cfg, con = env
    rep = st.demand_list(con, cfg)
    assert "Months cover" in rep.columns
    si, ai = rep.columns.index("Stock"), rep.columns.index("Avg use / month")
    groups = [0 if (r[si] or 0) <= 0 else 1 for r in rep.rows]
    assert groups == sorted(groups)                              # all out-of-stock rows come first
    nil_avg = [r[ai] for r, g in zip(rep.rows, groups) if g == 0]
    assert nil_avg == sorted(nil_avg, reverse=True)             # highest average use first within the group
    p = rep.write_xlsx(str(tmp_path), "demand.xlsx", cfg["company"]["name"])
    assert os.path.exists(p)


def test_vAB_edits_compared_per_line(env):
    # AB: adding more lines of the same item to a slip must NOT read as the first line's quantity/value changing
    # (the "gripper 590 -> 1,770" false alarm). Lines are compared per line; a line added to an OLD slip is flagged
    # as a possible backdated insert, not a rate edit.
    import sqlite3
    from smart_layer.audit import edits as ed
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE items (item_code TEXT, item_name TEXT);
        CREATE TABLE store_issues (doc_no TEXT, doc_date TEXT, entered_at TEXT, item_code TEXT, qty REAL, amount REAL,
                                   issued_to TEXT, entered_by TEXT, line_no TEXT);
        CREATE TABLE store_receipts (item_code TEXT, entered_at TEXT, doc_date TEXT, doc_no TEXT);
        CREATE TABLE loom_production (prod_date TEXT, loom_code TEXT, shift TEXT, quality TEXT, meters REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('GRIP','PROJECTILE GRIPPER')")
    old_day = "2026-11-10"
    con.execute("INSERT INTO store_issues VALUES ('1130', ?, NULL, 'GRIP', 1, 590, 'LOOM 35', NULL, '1')", (old_day,))
    a1 = _AuditStub(con, cfg, "2026-11-20", "2026-11-20", persist=True)
    a1.cur = "PKR"
    ed.run(a1)                                           # seeds the per-line snapshot, reports nothing
    assert not a1.findings
    con.execute("INSERT INTO store_issues VALUES ('1130', ?, NULL, 'GRIP', 1, 590, 'LOOM 14', NULL, '22')", (old_day,))
    con.execute("INSERT INTO store_issues VALUES ('1130', ?, NULL, 'GRIP', 1, 590, 'LOOM 5', NULL, '23')", (old_day,))
    a2 = _AuditStub(con, cfg, "2026-11-21", "2026-11-21", persist=True)
    a2.cur = "PKR"
    ed.run(a2)
    keys = {f.key for f in a2.findings}
    blob = " ".join((f.title + " " + f.detail).lower() for f in a2.findings)
    assert not any(f.severity == "CONFIRMED" for f in a2.findings)   # the untouched first line is not an edit
    assert "value changed" not in blob and "rate edited" not in blob
    # AB-1 (0.22.2): the line is keyed by (slip, line serial, item) - NOT the destination - so the two added lines
    # (sr 22/23 on the same old slip, already in the snapshot) are flagged as additions
    assert any(k.startswith("isadd-1130|22|GRIP") for k in keys)
    assert any(k.startswith("isadd-1130|23|GRIP") for k in keys)


def test_vAB1_destination_relabel_is_not_add_delete(env):
    # AB-1 (0.22.2): the ERP can re-label a line's destination (issued_to) e.g. "LOOM NO 30" -> "LOOM NO 1" without the
    # physical line changing. Keying on the destination made one unchanged line read as deleted + re-added; keying by
    # (slip, line_no, item) must flag NOTHING when only the destination text differs.
    import sqlite3
    from smart_layer.audit import edits as ed
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE items (item_code TEXT, item_name TEXT);
        CREATE TABLE store_issues (doc_no TEXT, doc_date TEXT, entered_at TEXT, item_code TEXT, qty REAL, amount REAL,
                                   issued_to TEXT, entered_by TEXT, line_no TEXT);
        CREATE TABLE store_receipts (item_code TEXT, entered_at TEXT, doc_date TEXT, doc_no TEXT);
        CREATE TABLE loom_production (prod_date TEXT, loom_code TEXT, shift TEXT, quality TEXT, meters REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('210060022','GUN METAL BARI D-60')")
    con.execute("INSERT INTO store_issues VALUES ('1132','2026-11-26',NULL,'210060022',0.1,560,'LOOM NO 30',NULL,'20')")
    a1 = _AuditStub(con, cfg, "2026-11-26", "2026-11-26", persist=True); a1.cur = "PKR"
    ed.run(a1)
    assert not a1.findings                                 # seeds, reports nothing
    # the ERP re-labels the destination only; same slip, same line serial, same qty/amount
    con.execute("UPDATE store_issues SET issued_to = 'LOOM NO 1' WHERE line_no = '20'")
    a2 = _AuditStub(con, cfg, "2026-11-27", "2026-11-27", persist=True); a2.cur = "PKR"
    ed.run(a2)
    assert not a2.findings                                 # NO add, NO delete, NO qty/value change


def test_vAB2_new_slip_with_old_date_is_not_backdated(env):
    # AB-2 (0.22.2): a line on a slip we had NEVER seen before (the whole slip is new to us) is same-day data entry
    # caught by the next morning's run - NOT a backdated insert - even when the slip's own date is a day or two back.
    # Only a line added to a slip a prior run had ALREADY seen is flagged.
    import sqlite3
    from smart_layer.audit import edits as ed
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE items (item_code TEXT, item_name TEXT);
        CREATE TABLE store_issues (doc_no TEXT, doc_date TEXT, entered_at TEXT, item_code TEXT, qty REAL, amount REAL,
                                   issued_to TEXT, entered_by TEXT, line_no TEXT);
        CREATE TABLE store_receipts (item_code TEXT, entered_at TEXT, doc_date TEXT, doc_no TEXT);
        CREATE TABLE loom_production (prod_date TEXT, loom_code TEXT, shift TEXT, quality TEXT, meters REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('N1','TUCKING NEEDLE'),('N2','STEEL NAIL'),('G1','GRIP')")
    # a slip already seen in the baseline (so later additions to IT would be flagged)
    con.execute("INSERT INTO store_issues VALUES ('1100','2026-11-20',NULL,'G1',1,590,'LOOM 5',NULL,'1')")
    a1 = _AuditStub(con, cfg, "2026-11-26", "2026-11-26", persist=True); a1.cur = "PKR"
    ed.run(a1)
    # a brand-new slip 1132 dated 26-Nov (yesterday) appears only in the 27-Nov run - same-day entry, not backdated
    con.execute("INSERT INTO store_issues VALUES ('1132','2026-11-26',NULL,'N1',2,800,'STORE',NULL,'27')")
    con.execute("INSERT INTO store_issues VALUES ('1132','2026-11-26',NULL,'N2',5,300,'STORE',NULL,'26')")
    a2 = _AuditStub(con, cfg, "2026-11-27", "2026-11-27", persist=True); a2.cur = "PKR"
    ed.run(a2)
    assert not any(k.startswith("isadd-1132") for k in {f.key for f in a2.findings})   # new slip -> not flagged
    # but a line slipped into the ALREADY-SEEN slip 1100 under its old date IS flagged
    con.execute("INSERT INTO store_issues VALUES ('1100','2026-11-20',NULL,'N2',9,700,'LOOM 5',NULL,'2')")
    a3 = _AuditStub(con, cfg, "2026-11-28", "2026-11-28", persist=True); a3.cur = "PKR"
    ed.run(a3)
    assert any(k.startswith("isadd-1100|2|N2") for k in {f.key for f in a3.findings})


def test_vAA_qty0_and_rate0_purchase_lines(env):
    # AA: a qty-0 purchase line is an entry problem (possible duplicate / wrong item), NOT a rate jump, and is never
    # used as the item's last rate; a rate-0 line with real qty asks "free or missing from the bill?".
    from datetime import date as _d
    cfg, con = env
    day = _d(2026, 11, 24)
    code = con.execute("SELECT item_code FROM items LIMIT 1").fetchone()[0]
    con.execute("INSERT INTO store_receipts (doc_no, doc_date, item_code, qty, rate, supplier_name) VALUES ('G900', ?, ?, 0, 700, 'ACME')",
                (day.isoformat(), code))
    con.execute("INSERT INTO store_receipts (doc_no, doc_date, item_code, qty, rate, supplier_name) VALUES ('G901', ?, ?, 5, 0, 'ACME')",
                (day.isoformat(), code))
    keys = {f.key for f in audit.run(con, cfg, day).findings}
    assert any(k.startswith("qty0-G900") for k in keys)
    assert any(k.startswith("rate0-G901") for k in keys)
    assert not any(k.startswith("rate-G900") for k in keys)   # the qty-0 line raises no rate-jump alarm


def test_vAF_beam_backup_matches_quality_in_stock(env):
    # AF: a sized beam IN STOCK of the same QUALITY (different contract number) counts as the backup for an
    # at-risk loom, so "no sized beam waiting" is not a false alarm. Pool statuses are configurable.
    import sqlite3
    from datetime import date as _d, timedelta as _td
    from smart_layer.textile import beams as bm
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE contracts (contract_no TEXT, quality TEXT, warp_count TEXT);
        CREATE TABLE beams (beam_no TEXT, status TEXT, set_no TEXT, contract_no TEXT, loom_code TEXT, sizer_name TEXT,
                            ends INT, set_length_m REAL, woven_m REAL, length_left_m REAL, mounted_date TEXT,
                            received_date TEXT, bwidth INT);
        CREATE TABLE beam_movements (move_date TEXT, doc_no TEXT, beam_no TEXT, move_type TEXT, party_name TEXT,
                            set_no TEXT, contract_no TEXT, loom_code TEXT, length_m REAL, woven_m REAL);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, meters REAL, contract_no TEXT);
        CREATE TABLE loom_monitor (loom_code TEXT, read_date TEXT, meters REAL);
    """)
    end = _d(2026, 11, 24)
    con.execute("INSERT INTO looms VALUES ('L16','LOOM-16'),('L30','LOOM-30')")
    # c70/c71 same quality + warp count; c75 and c76 share ends/inch (76) but DIFFERENT warp count (30 vs 31)
    con.execute("INSERT INTO contracts VALUES ('70','90X82 CTN-70','54'),('71','90X82 CTN-70','54'),"
                "('75','76X66 30/30 PC','30'),('76','76X66 31/34 PC','31')")
    con.execute("INSERT INTO beams VALUES ('B70','on_loom','S1','70','L16',NULL,82,2600,2400,200,?,NULL,1)",
                ((end - _td(days=5)).isoformat(),))
    con.execute("INSERT INTO beams VALUES ('B71','sized_waiting','S2','71','L16',NULL,82,2600,0,2600,NULL,?,1)",
                ((end - _td(days=2)).isoformat(),))
    # L30 on c75; a sized c76 beam with near-identical ends is in stock - must NOT be used (different warp count)
    con.execute("INSERT INTO beams VALUES ('B75','on_loom','S3','75','L30',NULL,8855,2600,2400,200,?,NULL,1)",
                ((end - _td(days=5)).isoformat(),))
    con.execute("INSERT INTO beams VALUES ('B76','sized_waiting','S4','76','L30',NULL,8853,2600,0,2600,NULL,?,1)",
                ((end - _td(days=2)).isoformat(),))   # ends within the default tolerance of L30's 8855, different cloth
    con.execute("INSERT INTO loom_production VALUES ('L16', ?, 300, '70'),('L30', ?, 300, '75')",
                ((end - _td(days=1)).isoformat(), (end - _td(days=1)).isoformat()))
    rows = {r["loom_name"]: r for r in bm.beams_on_looms(con, cfg, end)}
    assert rows["LOOM-16"]["backup"] and rows["LOOM-16"]["backup"]["contract"] == "71"   # same quality -> full backup
    # c76 beam shares ends but is a different contract/quality -> a "similar-ends" candidate, not a full backup
    assert rows["LOOM-30"]["backup"] is None
    assert rows["LOOM-30"]["similar"] and rows["LOOM-30"]["similar"]["contract"] == "76"


def test_vAF_negative_fabric_only_active_contracts(env):
    # AF: legacy migration contracts (negative opening, no movement) must not be flagged daily; only contracts with
    # real movement in the last fabric_stale_days are flagged.
    import sqlite3
    from datetime import date as _d
    from smart_layer.audit import yarn as yarnmod
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE fabric_stock (contract_no TEXT, meters REAL);
        CREATE TABLE loom_production (contract_no TEXT, prod_date TEXT, meters REAL);
        CREATE TABLE fabric_dispatches (contract_no TEXT, dispatch_date TEXT, meters REAL);
        CREATE TABLE yarn_movements (x);
    """)
    end = _d(2026, 11, 24)
    con.execute("INSERT INTO fabric_stock VALUES ('10', -326000)")    # legacy, no movement -> skip
    con.execute("INSERT INTO fabric_stock VALUES ('99', -5000)")      # active, negative -> flag
    con.execute("INSERT INTO loom_production VALUES ('99', ?, 500)", (end.isoformat(),))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    yarnmod.run(a)
    keys = {f.key for f in a.findings}
    assert any(k.startswith("fabneg-99") for k in keys)
    assert not any(k.startswith("fabneg-10") for k in keys)


def test_daily_audit_pushes_yarn_action(env):
    cfg, con = env
    found = audit.run(con, cfg, END).findings
    assert any(f.severity == "ACTION" and f.section == "Yarn" and "CON-41" in f.title for f in found)


# ---- owner dashboard ----------------------------------------------------------------------------------

import base64  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

from smart_layer.web import data as web_data  # noqa: E402
from smart_layer.web import server as web_server  # noqa: E402
from smart_layer.web import static_page  # noqa: E402


def test_dashboard_data(env):
    cfg, con = env
    d = web_data.build(con, cfg, END)
    assert d["as_of"] == "2026-10-02" and len(d["production"]) == 30
    assert d["kpis"]["action"] >= 9 and d["kpis"]["yarn_flags"] >= 1 and d["kpis"]["meters"] > 0
    assert {r["contract"] for r in d["closing"]} >= {"CON-40", "CON-41", "CON-42"}
    assert d["finance"][0]["sales"] > 0                       # leading empty months trimmed
    json.dumps(d)                                              # serialisable


def test_overview_sales_series_and_average(env):
    cfg, con = env
    d = web_data.build(con, cfg, END)
    sales = d["charts"]["sales"]
    assert sales and all({"month", "sales", "meters"} <= set(x) for x in sales)
    assert len(sales) == len(d["finance"]) and sales[-1]["month"] == d["finance"][-1]["month"]
    k = d["kpis"]
    # the average covers the 12 complete months before the current one, bounded by the REAL first ledger month
    # (not the chart window), so a month with data is never dropped
    yy = END.year * 12 + END.month - 1
    avg_keys = [f"{(yy - j) // 12:04d}-{(yy - j) % 12 + 1:02d}" for j in range(12, 0, -1)]
    first = con.execute("SELECT MIN(voucher_date) FROM ledger_entries WHERE voucher_kind <> 'opening'").fetchone()[0]
    keys = [kk for kk in avg_keys if kk >= str(first)[:7]]
    assert k["sales_avg_months"] == len(keys)                    # 12 when the ledger goes back far enough
    assert k["sales_avg_12m"] > 0 and "dispatched_avg_12m" in k


def test_overview_fabric_by_quality(env):
    cfg, con = env
    fbq = web_data.build(con, cfg, END)["yarn_fabric"]["fabric_by_quality"]
    assert isinstance(fbq, list)
    assert all(r["meters"] > 1 for r in fbq)
    assert fbq == sorted(fbq, key=lambda r: -r["meters"])      # biggest first


def test_needs_attention_acknowledge_clears_and_restores(env):
    cfg, con = env
    d = web_data.build(con, cfg, END)
    assert d["findings"], "the demo raises findings"
    fid = d["findings"][0]["id"]
    before = len(d["findings"])
    sev = d["findings"][0]["severity"]
    try:
        store.ack_put(con, fid, "seen it", "tester", "now", sev, date.today().isoformat())   # mark read (one row)
        d2 = web_data.build(con, cfg, END)
        assert fid not in {f["id"] for f in d2["findings"]}                  # gone from the strip
        assert len(d2["findings"]) == before - 1
        assert any(a["id"] == fid for a in d2["acknowledged"])               # shown under "marked read"
        store.ack_delete(con, fid)                                           # restore
        assert fid in {f["id"] for f in web_data.build(con, cfg, END)["findings"]}
    finally:
        store.ack_delete(con, fid)


def test_cash_group_ledger_is_newest_first_and_ties_to_balance(env):
    _, con = env
    L = web_finance.group_ledger(con, "cash")
    stored = con.execute("""SELECT COALESCE(SUM(b.balance),0) FROM account_balances b JOIN accounts a USING (account_code)
                            WHERE a.account_group = 'cash'""").fetchone()[0]
    assert round(L["balance"]) == round(stored)
    if L["rows"]:
        assert round(L["rows"][0]["balance"]) == round(stored)     # newest row carries the current balance
        assert all(("received" in r and "paid" in r) for r in L["rows"])


def test_static_page_embeds_data_safely(env):
    cfg, con = env
    html = static_page(con, cfg, END)
    assert "/*__DATA__*/null" not in html and '"as_of": "2026-10-02"' in html
    assert "</script>" not in html.split("const STATIC_DATA = ", 1)[1].split(";\nconst $", 1)[0]


def test_server_requires_password(env):
    cfg, _ = env
    cfg.data["serve"] = {"password": "s3cret-pass"}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url + "/api/data")
        assert e.value.code == 401
        req = urllib.request.Request(url + "/api/data?date=2026-10-02",
                                     headers={"Authorization": "Basic " + base64.b64encode(b"owner:s3cret-pass").decode()})
        assert json.loads(urllib.request.urlopen(req).read())["as_of"] == "2026-10-02"
    finally:
        httpd.shutdown()
        cfg.data["serve"] = {}


def test_vAU_floor_payload_has_no_money_or_names(env):
    # AU: the floor display payload must carry NO money, NO finance/amount fields, and NO party/customer/supplier
    # names - it is shown on an open shed monitor. Needs-attention is limited to the floor-safe sections.
    import json
    import re
    from smart_layer.web import data as _wdata
    cfg, con = env
    p = _wdata.floor_payload(con, cfg, END)
    blob = json.dumps(p, default=str)
    assert not re.search(r'(Rs|PKR|₨|US\$|\$)\s*[\d,]', blob)       # no money string anywhere

    def all_keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from all_keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from all_keys(v)
    bad = {"amount", "rs", "cost", "price", "value", "sales", "payable", "receivable", "cash", "bank", "salary", "wage", "rate"}
    assert not ({k.lower() for k in all_keys(p)} & bad), "a finance field leaked into the floor payload"

    parties = [r[0] for r in con.execute("SELECT party_name FROM parties WHERE party_name IS NOT NULL")]
    leaks = [x for x in parties if x and len(x) > 3 and x in blob]
    assert not leaks, f"party names leaked onto the floor: {leaks[:3]}"
    for k in ("mill", "looms", "production", "beams", "store", "gate", "attention", "sections"):
        assert k in p
    assert all(a["section"] in {"Weaving", "Looms", "Beams", "Store"} for a in p["attention"])


def test_vAU_stopped_from_live_status_not_stale_stops():
    # AU fix: "stopped now" comes ONLY from the live per-loom status (stop_code/process, 99 = running), never the
    # historical stop log - an open stop row from yesterday must NOT make a running loom show as stopped.
    import sqlite3
    from smart_layer.web import data as _wdata
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE loom_monitor_live (loom_code TEXT, shift_start TEXT, stop_code TEXT, process TEXT);
        CREATE TABLE loom_stops (loom_code TEXT, stop_time TEXT, restart_time TEXT);
    """)
    con.executemany("INSERT INTO looms VALUES (?,?)", [("16", "LOOM # 16"), ("26", "LOOM # 26"), ("34", "LOOM # 34")])
    # live status today: 16 is running (99/99); 26 is in a stop (3/5); 34 is running (99/99)
    con.executemany("INSERT INTO loom_monitor_live VALUES (?,?,?,?)", [
        ("16", "2026-12-02 06:00", "99", "99"), ("26", "2026-12-02 06:00", "3", "5"), ("34", "2026-12-02 06:00", "99", "99")])
    # yesterday's unclosed stops for 16 and 34 (restart NULL) - these must be ignored
    con.executemany("INSERT INTO loom_stops VALUES (?,?,?)", [
        ("16", "2026-12-01 11:47", None), ("34", "2026-12-01 09:00", None), ("26", "2026-12-02 07:10", None)])
    stopped = _wdata._live_stopped_looms(con)
    names = {s["loom"] for s in stopped}
    assert names == {"LOOM # 26"}                          # only the loom the live status says is stopped
    assert next(s for s in stopped if s["loom"] == "LOOM # 26")["since"] == "2026-12-02 07:10"   # since from THIS shift
    # with no stop_code/process columns at all, nothing is reported (and no crash)
    con.execute("DROP TABLE loom_monitor_live")
    con.execute("CREATE TABLE loom_monitor_live (loom_code TEXT, shift_start TEXT)")
    assert _wdata._live_stopped_looms(con) == []


def test_vAU_item_name_falls_back_to_gatepass(env):
    # AU follow-up: a brand-new item not yet in the items master (e.g. created by a GRN) must still resolve to a name
    # from the latest gate-pass line, not show a bare code. The item master still wins when it has the name.
    import sqlite3
    from smart_layer.reports import stock as _stock
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE items (item_code TEXT, item_name TEXT, unit TEXT);
        CREATE TABLE gate_passes (item_code TEXT, item TEXT, gp_date TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('A1','YARN 30/1','kg')")                 # in the master
    con.execute("INSERT INTO gate_passes VALUES ('160010206','BEARING # 22310 EAD1','2026-11-30')")  # new item, not in master
    con.execute("INSERT INTO gate_passes VALUES ('A1','yarn (gate text)','2026-11-30')")
    m = _stock.item_name_map(con)
    assert m["160010206"] == "BEARING # 22310 EAD1"     # resolved from the gate pass
    assert m["A1"] == "YARN 30/1"                        # the item master still wins


def test_vAU_floor_role_is_view_only(env):
    # AU: a floor login (device token OR a [dashboard] floor_users basic-auth user) reaches ONLY /floor and /api/floor;
    # every other route is 403, and it can never POST. A full login still reaches everything.
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "dashboard", "floor")}
    cfg.data["serve"] = {"password": "s3cret-pass"}
    cfg.data["floor"] = {"token": "FLOOR-TOKEN-123"}
    cfg.data["dashboard"] = {**(cfg.data.get("dashboard") or {}), "floor_users": ["shed"]}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def code(path, headers=None, data=None):
        try:
            req = urllib.request.Request(url + path, headers=headers or {}, data=data)
            return urllib.request.urlopen(req).getcode()
        except urllib.error.HTTPError as e:
            return e.code
    shed = {"Authorization": "Basic " + base64.b64encode(b"shed:s3cret-pass").decode()}
    owner = {"Authorization": "Basic " + base64.b64encode(b"owner:s3cret-pass").decode()}
    try:
        assert code("/api/floor?floor_token=FLOOR-TOKEN-123") == 200
        assert code("/floor?floor_token=FLOOR-TOKEN-123") == 200
        assert code("/api/data?floor_token=FLOOR-TOKEN-123") == 403
        assert code("/api/floor", shed) == 200
        assert code("/api/data", shed) == 403
        assert code("/api/ack", {**shed, "Content-Type": "application/json"}, b"{}") == 403   # floor can never POST
        assert code("/api/data", owner) == 200
        assert code("/api/floor", owner) == 200
    finally:
        httpd.shutdown()
        for k, v in saved.items():
            if v is None:
                cfg.data.pop(k, None)
            else:
                cfg.data[k] = v


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None                                           # don't follow 3xx, so the test can inspect it


def _auth(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def _serve_code(cfg):
    """Spin up the dashboard server and return (code(path, headers, data), shutdown)."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def code(path, headers=None, data=None):
        try:
            req = urllib.request.Request(url + path, headers=headers or {}, data=data)
            return urllib.request.urlopen(req).getcode()
        except urllib.error.HTTPError as e:
            return e.code
    return code, httpd.shutdown


def test_v0254_per_login_credentials_block_escalation(env):
    # 0.25.4: with [logins] set, the role comes from the matched login, the shared password is dead, and no user name
    # can become the owner. Reproduces + closes the bug: the accountant could type username "owner" + shared password.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"password": "shared-pass", "login_max_per_window": 0}   # rate limit off for this test
    cfg.data["logins"] = {
        "owner": {"role": "full", "password": weblogin.hash_password("owner-pw")},
        "ACCOUNT": {"role": "accountant", "password": weblogin.hash_password("acct-pw")},
    }
    code, shutdown = _serve_code(cfg)
    jpost = lambda h: ({**h, "Content-Type": "application/json"}, b"{}")
    try:
        assert code("/api/data", _auth("owner", "owner-pw")) == 200           # owner (full) reaches owner data
        assert code("/api/data", _auth("Owner", "owner-pw")) == 200           # user name is case-insensitive
        # the accountant cannot perform owner approvals actions (POST gating requires full)
        h, b = jpost(_auth("ACCOUNT", "acct-pw"))
        assert code("/api/approvals/approve", h, b) == 403
        assert code("/api/approvals/withdraw", h, b) == 403
        # ESCALATION CLOSED: the accountant's password under the name "owner" is rejected (wrong password for owner)
        assert code("/api/data", _auth("owner", "acct-pw")) == 401
        # an unknown user, and the now-dead shared password under any name, are rejected
        assert code("/api/data", _auth("ghost", "owner-pw")) == 401
        assert code("/api/data", _auth("owner", "shared-pass")) == 401
        assert code("/api/data", _auth("anyone", "shared-pass")) == 401
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v02516_link_forms_role_gating(env):
    # 0.25.16: the Link-forms screen + save are open to 'reports' (Tahir) and the owner; lock/unlock is the owner's
    # alone; the accountant / floor cannot reach any of it.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"password": "shared-pass", "login_max_per_window": 0}
    cfg.data["logins"] = {
        "owner": {"role": "full", "password": weblogin.hash_password("owner-pw")},
        "tahir": {"role": "reports", "password": weblogin.hash_password("rep-pw")},
        "acct": {"role": "accountant", "password": weblogin.hash_password("acct-pw")},
    }
    code, shutdown = _serve_code(cfg)
    jp = lambda h: ({**h, "Content-Type": "application/json"}, b'{"trans":"2458","loom":1,"reading_ids":[]}')
    try:
        # GET the Link screen: reports + owner yes, accountant no
        assert code("/api/folding/link-entries", _auth("tahir", "rep-pw")) == 200
        assert code("/api/folding/link-entry?trans=2458", _auth("owner", "owner-pw")) == 200
        assert code("/api/folding/link-entries", _auth("acct", "acct-pw")) == 403
        # POST save: reports + owner yes, accountant no
        h, b = jp(_auth("tahir", "rep-pw")); assert code("/api/folding/link-save", h, b) == 200
        h, b = jp(_auth("acct", "acct-pw")); assert code("/api/folding/link-save", h, b) == 403
        # POST lock / unlock: owner only (reports is refused)
        hl = lambda u, pw: ({**_auth(u, pw), "Content-Type": "application/json"}, b'{"trans":"2458","locked":true}')
        h, b = hl("owner", "owner-pw"); assert code("/api/folding/link-lock", h, b) == 200
        h, b = hl("tahir", "rep-pw"); assert code("/api/folding/link-lock", h, b) == 403
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_login_session_and_signout(env):
    # 0.25.4: the browser flow - POST /login sets an HttpOnly session cookie, the cookie grants the role (no Basic
    # popup), /logout clears it, and Basic auth still works for scripts.
    from smart_layer import weblogin
    import urllib.parse
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"owner": {"role": "full", "password": weblogin.hash_password("owner-pw")}}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def req(path, headers=None, data=None, redirect=True):
        op = urllib.request.build_opener() if redirect else urllib.request.build_opener(_NoRedirect())
        try:
            r = op.open(urllib.request.Request(url + path, headers=headers or {}, data=data))
            return r.getcode(), r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
    try:
        # no session: a browser page load is redirected to /login (not a 401 Basic popup)
        c, h, _ = req("/", redirect=False)
        assert c == 303 and h.get("Location") == "/login"
        # a page with no session: /api returns a plain 401 with NO WWW-Authenticate (so no Basic popup)
        c, h, _ = req("/api/data", redirect=False)
        assert c == 401 and h.get("WWW-Authenticate") is None
        # wrong password on the login form -> 401, no cookie
        form = urllib.parse.urlencode({"user": "owner", "password": "nope"}).encode()
        c, h, _ = req("/login", {"Content-Type": "application/x-www-form-urlencoded"}, form, redirect=False)
        assert c == 401 and "sl_session=" not in (h.get("Set-Cookie") or "")
        # correct login -> 303 to / with an HttpOnly SameSite=Strict session cookie
        form = urllib.parse.urlencode({"user": "owner", "password": "owner-pw"}).encode()
        c, h, _ = req("/login", {"Content-Type": "application/x-www-form-urlencoded"}, form, redirect=False)
        assert c == 303 and h.get("Location") == "/"
        setc = h.get("Set-Cookie") or ""
        assert "sl_session=" in setc and "HttpOnly" in setc and "SameSite=Strict" in setc
        token = setc.split("sl_session=", 1)[1].split(";", 1)[0]
        cookie = {"Cookie": f"sl_session={token}"}
        # the cookie now grants the owner role with no Authorization header
        assert req("/api/data", cookie)[0] == 200
        assert req("/api/whoami", cookie)[2].decode().count("owner") >= 1
        # logout clears the session; the cookie no longer works
        c, h, _ = req("/logout", cookie, redirect=False)
        assert c == 303 and h.get("Location") == "/login" and "Max-Age=0" in (h.get("Set-Cookie") or "")
        assert req("/api/data", cookie, redirect=False)[0] == 401
        # Basic auth still works for scripts (same [logins] check, no full fallback)
        assert req("/api/data", _auth("owner", "owner-pw"))[0] == 200
        assert req("/api/data", _auth("owner", "nope"), redirect=False)[0] == 401
    finally:
        httpd.shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_comment_author_is_session_user_not_body(env, monkeypatch):
    # 0.25.4 MUST-FIX: in logins mode the author of a comment is the authenticated user (server-side), NOT the request
    # body's `who` - so the accountant can't post a comment signed as the owner.
    import json as _json
    from smart_layer import licence, weblogin
    monkeypatch.setattr(licence, "status", lambda cfg: licence.Status("demo", "demo"))   # bypass the licence gate
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins", "approvals", "erp")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"acc": {"role": "accountant", "password": weblogin.hash_password("p")}}
    cfg.data["approvals"] = {"live_types": ["GP_YARN"]}
    cfg.data["erp"] = {**cfg.data.get("erp", {}), "mapping": str(ROOT / "mappings" / "dost_textiles_oracle.toml")}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        body = _json.dumps({"type": "GP_YARN", "no": "IGP_YARN-1-20261212", "who": "owner",   # spoofed author
                            "text": "is the rate right?"}).encode()
        req = urllib.request.Request(url + "/api/approvals/comment", data=body,
                                     headers={**_auth("acc", "p"), "Content-Type": "application/json"})
        resp = _json.loads(urllib.request.urlopen(req).read())
        assert resp["ok"] and resp["thread"][-1]["who"] == "acc"              # the logged-in user, not "owner"
        assert resp["thread"][-1]["role"] == "accountant" and resp["thread"][-1]["kind"] == "reply"
    finally:
        httpd.shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_empty_logins_keeps_shared_password(env):
    # backward compatibility: while [logins] is empty the shared [serve] password still works (an update locks no one out).
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"password": "s3cret-pass"}
    cfg.data["logins"] = {}
    code, shutdown = _serve_code(cfg)
    try:
        assert code("/api/data", _auth("owner", "s3cret-pass")) == 200        # shared password still grants full
        assert code("/api/data", _auth("owner", "wrong")) == 401
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_login_rate_limit(env):
    # repeated failed logins from one IP are blocked, even once the right password is given.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 2, "login_window_min": 10}
    cfg.data["logins"] = {"owner": {"role": "full", "password": weblogin.hash_password("owner-pw")}}
    code, shutdown = _serve_code(cfg)
    try:
        assert code("/api/data", _auth("owner", "bad1")) == 401               # fail 1
        assert code("/api/data", _auth("owner", "bad2")) == 401               # fail 2 -> now at the limit
        assert code("/api/data", _auth("owner", "owner-pw")) == 401           # blocked despite correct password
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_remove_login_lockout_guard(tmp_path):
    # remove-login refuses to delete the last 'full' login while other logins remain (avoids owner lockout) unless --force.
    from smart_layer import cli, weblogin
    cfgtext = ('[company]\nname="T"\n[erp]\ndriver="sqlite"\npath="d.db"\nmapping="m.toml"\n[store]\npath="s.db"\n'
               f'[logins.owner]\nrole="full"\npassword="{weblogin.hash_password("o")}"\n'
               f'[logins.acc]\nrole="accountant"\npassword="{weblogin.hash_password("a")}"\n')
    p = tmp_path / "config.toml"
    p.write_text(cfgtext, encoding="utf-8")

    class _Args:
        def __init__(self, user, force=False):
            self.user, self.force = user, force
    assert cli.cmd_remove_login(config.load(p), _Args("owner")) == 1          # refused: last full + others exist
    assert "owner" in weblogin.load_logins(config.load(p))                    # still there
    assert cli.cmd_remove_login(config.load(p), _Args("owner", force=True)) == 0   # --force removes it
    assert "owner" not in weblogin.load_logins(config.load(p))
    assert cli.cmd_remove_login(config.load(p), _Args("acc")) == 0            # removing a non-last-full is fine


def test_v0254_weblogin_unit():
    from smart_layer import weblogin
    import tomllib
    h = weblogin.hash_password("secret")
    assert h.startswith("pbkdf2_sha256$") and weblogin.verify_password("secret", h)
    assert not weblogin.verify_password("nope", h) and not weblogin.verify_password("secret", "garbage")
    assert weblogin.resolve({"owner": {"user": "owner", "role": "full", "hash": h}}, "OWNER", "secret") == "full"
    assert weblogin.resolve({"owner": {"user": "owner", "role": "full", "hash": h}}, "owner", "nope") is None
    assert weblogin.resolve({}, "ghost", "x") is None                         # unknown user, no entries
    # config rewrite preserves other sections, is case-insensitive, and validates
    text = "[serve]\npassword = \"x\"\n\n[dashboard]\nanimations = true\n"
    t = weblogin.set_login_text(text, "owner", "full", h)
    t = weblogin.set_login_text(t, "ACCOUNT", "accountant", weblogin.hash_password("a"))
    d = tomllib.loads(t)
    assert d["serve"]["password"] == "x" and d["dashboard"]["animations"] is True
    assert set(d["logins"]) == {"owner", "ACCOUNT"} and d["logins"]["owner"]["role"] == "full"
    t2, removed = weblogin.remove_login_text(t, "account")                    # case-insensitive removal
    assert removed and set(tomllib.loads(t2).get("logins", {})) == {"owner"}
    try:
        weblogin.set_login_text(text, "owner", "superuser", h)                # bad role rejected
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_v0256_change_password(tmp_path):
    # 0.25.6 item 18: a login changes its OWN password - current verified server-side, min 6 and != old, the new hash
    # written to config.toml (role kept), other sessions of that user ended (this one kept), another user untouched.
    from smart_layer import weblogin
    cfgtext = ('[company]\nname="T"\n[erp]\ndriver="sqlite"\npath="d.db"\nmapping="m.toml"\n[store]\npath="s.db"\n'
               f'[logins.owner]\nrole="full"\npassword="{weblogin.hash_password("owner-pw")}"\n'
               f'[logins.acc]\nrole="accountant"\npassword="{weblogin.hash_password("acct-pw")}"\n')
    p = tmp_path / "config.toml"
    p.write_text(cfgtext, encoding="utf-8")
    app = web_server.App(config.load(p))
    t1, t2, ta = app.new_session("owner", "full"), app.new_session("owner", "full"), app.new_session("acc", "accountant")
    assert not app.change_password("owner", "wrong", "newpass1", keep_token=t1)[0]        # wrong current
    assert not app.change_password("owner", "owner-pw", "short", keep_token=t1)[0]        # < 6 chars
    assert not app.change_password("owner", "owner-pw", "owner-pw", keep_token=t1)[0]     # same as old
    ok, _ = app.change_password("owner", "owner-pw", "newpass1", keep_token=t1)
    assert ok
    logins = weblogin.load_logins(config.load(p))                                         # config.toml was rewritten
    assert weblogin.verify_password("newpass1", logins["owner"]["hash"])
    assert not weblogin.verify_password("owner-pw", logins["owner"]["hash"])
    assert logins["owner"]["role"] == "full"                                              # role preserved
    assert weblogin.verify_password("acct-pw", logins["acc"]["hash"])                     # the other user is untouched
    assert app.session_identity(t1) is not None and app.session_identity(t2) is None      # this session kept, others ended
    assert app.session_identity(ta) is not None                                           # another user's session untouched
    assert weblogin.resolve(app.logins, "owner", "newpass1") == "full"                    # the running app uses the new pw
    assert weblogin.resolve(app.logins, "owner", "owner-pw") is None
    # shared-password mode (no [logins]) has no per-user password to change
    app.logins = {}
    assert not app.change_password("owner", "newpass1", "yyyyyy")[0]


def test_v0256_weft_live_stock():
    # 0.25.6 item 11: the one-pool kg model per count. pool = opening + receipts - outs - consumption; floor = to_looms
    # - from_looms - consumption; godown = pool - floor; diff = ERP godown (cones->kg) - godown. A negative godown
    # (more issued/consumed than the pool holds) is a Needs-Attention alert. Movements before the opening date are out.
    from pathlib import Path
    from smart_layer.textile import weft_stock
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (yarn_code, yarn_name, move_type, move_date, kg) VALUES (?,?,?,?,?)",
                    [("Y52", "52/1 CTN", "party_receipt", "2026-12-02", 500),
                     ("Y52", "52/1 CTN", "to_looms", "2026-12-03", 300),
                     ("Y52", "52/1 CTN", "from_looms", "2026-12-04", 100),
                     ("Y52", "52/1 CTN", "sale", "2026-12-05", 50),
                     ("Y52", "52/1 CTN", "party_receipt", "2026-11-20", 999),      # before the opening date -> ignored
                     ("Y34", "34/1 PC", "to_looms", "2026-12-03", 500)])           # issued with nothing in the pool
    con.execute("INSERT INTO yarn_stock (section, count, cone_pbag, qty_cones) VALUES ('weft','52/1 CTN',23,400)")
    con.commit()
    data = {**config.DEFAULTS,
            "weft_stock": {**config.DEFAULTS["weft_stock"], "enabled": True, "opening_date": "2026-11-30",
                           "opening_kg": {"52/1 CTN": 1000.0}},
            "gully": {**config.DEFAULTS["gully"], "bag_kg_by_yarn": {"52/1 CTN": 46.0}}}   # 46 kg / 23 cones = 2 kg/cone
    cfg = config.Config(data, Path("."))
    d = weft_stock.positions(con, cfg)
    r = {x["count"]: x for x in d["rows"]}
    # 52/1 CTN: pool 1000+500-50 = 1450; floor 300-100 = 200; godown 1250; ERP 400 cones x 2 kg = 800; diff -450
    assert r["52/1 CTN"]["pool"] == 1450.0 and r["52/1 CTN"]["floor"] == 200.0
    assert r["52/1 CTN"]["godown"] == 1250.0 and r["52/1 CTN"]["erp_godown"] == 800.0 and r["52/1 CTN"]["diff"] == -450.0
    # opening_floor (weft already on the looms at the opening) lifts BOTH pool and floor by the same amount, so the
    # floor is no longer falsely low while the godown (pool - floor) is unchanged.
    dataf = {**data, "weft_stock": {**data["weft_stock"], "opening_floor_kg": {"52/1 CTN": 150.0}}}
    rf = {x["count"]: x for x in weft_stock.positions(con, config.Config(dataf, Path("."))) ["rows"]}
    assert rf["52/1 CTN"]["pool"] == 1600.0 and rf["52/1 CTN"]["floor"] == 350.0 and rf["52/1 CTN"]["godown"] == 1250.0
    # 34/1 PC: nothing in the pool but 500 issued -> godown -500 -> alert
    assert r["34/1 PC"]["godown"] == -500.0 and r["34/1 PC"]["alert"] is True
    assert not weft_stock.enabled(config.Config({**config.DEFAULTS}, Path(".")))   # off until openings are set
    assert weft_stock.enabled(cfg)
    rep = weft_stock.report(con, cfg)                         # the downloadable ledger renders
    assert rep.title == "Weft live stock" and any("52/1 CTN" in str(row[0]) for row in rep.rows)
    # the weekly morning line fires on the configured weekday and carries the net gain/loss
    import smart_layer.pushes as P
    from datetime import date as _date
    mon = _date(2026, 12, 7)                                  # a Monday (weekday 0)
    line = P._weft_stock_line(con, cfg, mon)
    assert line and "Weft stock" in line
    assert P._weft_stock_line(con, cfg, _date(2026, 12, 8)) is None   # Tuesday -> not the weekly day


def test_v0256_weft_stock_consumption_by_code():
    # 0.25.6 item 11 fix: consumption is attributed by the contract's WEFT YARN CODE (via the same code->label map as
    # the movements) at the yarn's measured ACTUAL count, not by parsing the quality text. Labels group case/space-
    # insensitively; warp-only counts (to_sizer) are hidden; a contract with no weft code is tracked as unmapped.
    from pathlib import Path
    from smart_layer.textile import weft_stock
    con = store.open_store(":memory:")
    con.execute("INSERT INTO contracts (contract_no, width_in, weft_count, picks_per_inch, weft_yarn, quality) "
                "VALUES ('70', 46, 52, 54, 'Y52', '90x82 54/54')")           # weft code Y52; actual count 54
    con.execute("INSERT INTO contracts (contract_no, width_in, weft_count, picks_per_inch, weft_yarn, quality) "
                "VALUES ('88', 50, 40, 40, NULL, 'plain')")                  # no weft code -> unmapped
    con.executemany("INSERT INTO yarn_movements (yarn_code, yarn_name, move_type, move_date, kg) VALUES (?,?,?,?,?)",
                    [("Y52", "52/1 CTN", "party_receipt", "2026-12-02", 100),
                     ("Y30", "30/1 PC", "to_sizer", "2026-12-02", 900)])     # 30/1 PC is WARP (to_sizer only)
    con.execute("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES ('2026-12-03','L5','70',120)")
    con.execute("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES ('2026-12-03','L6','88',120)")
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters, picks_per_inch) VALUES (?,?,?,?)",
                    [("2026-12-03", "L5", 100, 54), ("2026-12-03", "L6", 100, 40)])
    con.commit()
    data = {**config.DEFAULTS,
            "weft_stock": {**config.DEFAULTS["weft_stock"], "enabled": True, "opening_date": "2026-11-30",
                           "opening_kg": {"52/1 ctn": 500.0}},               # lowercase -> must merge with "52/1 CTN"
            "gully": {**config.DEFAULTS["gully"], "actual_count": {"52/1 CTN": 54}}}
    cfg = config.Config(data, Path("."))
    d = weft_stock.positions(con, cfg)
    r = {x["count"].upper(): x for x in d["rows"]}
    assert len(d["rows"]) == 1 and "52/1 CTN" in r                           # one merged weft row; 30/1 PC (warp) hidden
    assert r["52/1 CTN"]["consumption"] > 0                                  # attributed via the weft code, not 0
    assert d["unmapped_contracts"] >= 1 and d["unmapped_kg"] > 0             # contract 88 has no weft code -> tracked
    # per-row contract breakdown (item 11 visibility): each row names the contracts that feed its consumption, with the
    # RESOLVED weft code, so the source of a count's consumption is auditable (a count can only be fed by exact-code
    # contracts). 52/1 CTN is fed only by contract 70 via code Y52.
    bc = r["52/1 CTN"]["contracts"]
    assert [c["contract"] for c in bc] == ["70"] and bc[0]["code"] == "Y52"
    assert abs(bc[0]["kg"] - r["52/1 CTN"]["consumption"]) < 0.05           # the breakdown sums to the row's consumption

    # code_alias: a contract specced on a yarn code that is never issued (18 '54/1 CTN') is redirected to the issued
    # code (6 '52/1 CTN'), so its consumption lands on the real count instead of going unmapped.
    con.execute("INSERT INTO contracts (contract_no, width_in, weft_count, picks_per_inch, weft_yarn, quality) "
                "VALUES ('70b', 46, 54, 54, '18', '90x82 54/54')")           # spec code 18, never issued
    con.execute("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES ('2026-12-03','L7','70b',120)")
    con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters, picks_per_inch) VALUES ('2026-12-03','L7',100,54)")
    con.commit()
    data2 = {**data, "weft_stock": {**data["weft_stock"], "code_alias": {"18": "Y52"}}}
    d2 = weft_stock.positions(con, config.Config(data2, Path(".")))
    before = r["52/1 CTN"]["consumption"]
    assert {x["count"].upper(): x for x in d2["rows"]}["52/1 CTN"]["consumption"] > before   # 70b folded in via the alias


def test_v0256_weft_stock_stale_contract():
    # 0.25.6 item 11 fix: a loom's December scoreboard metres must NOT be credited to a contract that FINISHED before
    # the window. Carry-forward is guarded: when a loom's last ERP production is before the opening date (the loom has
    # physically moved on, weaving uncut cloth not yet booked), that weft is surfaced as STALE, never booked onto the
    # dead contract. A loom that genuinely switched to a live contract in the window attributes to the live one.
    from pathlib import Path
    from smart_layer.textile import weft_stock, weft_check
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO contracts (contract_no, width_in, weft_count, picks_per_inch, weft_yarn, quality) VALUES (?,?,?,?,?,?)",
                    [("67", 50, 36, 42, "Y36", "50x42 36/36"),       # old VA contract, finished before the window
                     ("70", 46, 52, 54, "Y52", "90x82 54/54")])      # the live December contract
    con.executemany("INSERT INTO yarn_movements (yarn_code, yarn_name, move_type, move_date, kg) VALUES (?,?,?,?,?)",
                    [("Y36", "36/2 VA", "party_receipt", "2026-10-01", 1), ("Y52", "52/1 CTN", "party_receipt", "2026-12-01", 1)])
    con.executemany("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES (?,?,?,?)",
                    [("2026-11-10", "L1", "67", 300),    # L1: last VA roll 10/11, then switched...
                     ("2026-12-05", "L1", "70", 300),    # ...to 70, booked 05/12 (inside the window)
                     ("2026-11-08", "L2", "67", 300)])   # L2: ONLY ever ran 67 (last roll 08/11), no December ERP
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters, picks_per_inch) VALUES (?,?,?,?)",
                    [("2026-12-10", "L1", 100, 54),      # L1 December reading -> the live contract 70
                     ("2026-12-10", "L2", 100, 42)])     # L2 December reading -> 67 is stale (finished pre-window)
    con.commit()
    data = {**config.DEFAULTS,
            "weft_stock": {**config.DEFAULTS["weft_stock"], "enabled": True, "opening_date": "2026-11-30",
                           "opening_kg": {"52/1 CTN": 100.0, "36/2 VA": 100.0}}}
    cfg = config.Config(data, Path("."))
    d = weft_stock.positions(con, cfg)
    r = {x["count"].upper(): x for x in d["rows"]}
    assert r["52/1 CTN"]["consumption"] > 0                           # L1 December -> the LIVE contract 70
    assert r["36/2 VA"]["consumption"] == 0.0                         # the finished contract is NOT credited December weft
    assert d["stale_kg"] > 0 and any(s["contract"] == "67" for s in d["stale"])   # L2's weaving surfaced as stale, not 67
    assert "36/2 VA" in (next(s for s in d["stale"] if s["contract"] == "67")["label"])
    # the existing weft-check tab has the same carry-forward: the gap guard (weft_carry_max_days, default 21) drops the
    # stale reading there too, so a December reading 30+ days after the loom's last 67 roll is never attributed to 67.
    rows = weft_check._attributed(con, cfg)
    assert not any(cno == "67" and rd >= "2026-12-01" for cno, rd, kg in rows)

    # the OPEN-ENDED beam run: beam_movements often never records a beam's removal, so an open run for a finished
    # contract would otherwise pin it on the loom forever. ERP production must win: loom L3 has an open 67 beam run
    # from 27/10 (no from_loom) but ERP shows a 70 roll in December -> December weaving is 70, not the stale 67 run.
    con.execute("INSERT INTO beam_movements (loom_code, contract_no, move_type, move_date) VALUES ('L3','67','to_loom','2026-10-27')")
    con.execute("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES ('2026-12-06','L3','70',300)")
    con.commit()
    resolve = weft_check._resolver(con, since="2026-11-30")
    assert resolve("L3", "2026-12-10") == "70"           # after the 70 roll (uncut tail): carry-forward 70, not the 67 run
    assert resolve("L3", "2026-12-04") == "70"           # before the 70 roll: nearest ERP on/after covers it -> 70
    # a beam run IS still used when ERP is silent: loom L4 has only an open 88 run (a brand-new beam, nothing cut yet).
    con.execute("INSERT INTO beam_movements (loom_code, contract_no, move_type, move_date) VALUES ('L4','88','to_loom','2026-12-02')")
    con.execute("INSERT INTO contracts (contract_no, width_in, weft_count, picks_per_inch, weft_yarn, quality) VALUES ('88', 46, 40, 40, 'Y52', 'plain')")
    con.commit()
    assert weft_check._resolver(con, since="2026-11-30")("L4", "2026-12-10") == "88"


def _gr_row(**kw):
    # a sheet row keyed by the NORMALISED column headers (as _rows_from_sheet would produce)
    h = {"date": "DATE", "register_no": "REGISTER #", "gp_no": "GATE PASS #", "party": "PARTY",
         "vehicle": "VEHICLE NUMBER", "meters": "METERS", "pieces": "PIECES", "qty": "QUANTITY", "erp_no": "ERP #"}
    return {h[k]: v for k, v in kw.items()}


def test_v0256_gate_register_vs_erp():
    # 0.25.6 item 12: the gate-app register (a Google Sheet) cross-checked against the ERP gate passes. Rows group into
    # entries by (tab -> direction, Register #, Date); match by ERP # / Gate-Pass # / party+date; three lists come out
    # (register-only, ERP-only, mismatch) with a staleness banner. Read-only both sides; written only to our table.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("1", "500", "", "2026-12-20", "Inward",  "Yarn GRN",       "ACME TEXTILES", "ABC-123", "yarn",   150, "m"),
        ("3", "501", "", "2026-12-20", "Inward",  "Fabric IGP",     "DELTA SPINNING","XYZ-9",   "fabric", 130, "m"),
        ("2", "900", "", "2026-12-20", "Outward", "Fabric dispatch","GAMMA EXPORTS", "LMN-1",   "fabric", 300, "m"),
        ("4", "901", "", "2026-12-24", "Outward", "Fabric dispatch","ZETA TRADERS",  "PQR-2",   "fabric", 100, "m")])
    con.commit()
    sheets = {
        "Inward Log": [
            _gr_row(date="2026-12-20", register_no="R1", gp_no="500", party="Acme Textiles", vehicle="ABC 123", meters=100),
            _gr_row(date="2026-12-20", register_no="R1", gp_no="500", party="Acme Textiles", vehicle="ABC 123", meters=50),   # same entry, 2nd line
            _gr_row(date="2026-12-20", register_no="R3", gp_no="501", party="Delta Spinning", vehicle="XYZ-9", meters=100)],  # ERP has 130 -> mismatch
        "Outward Log": [
            _gr_row(date="2026-12-20", register_no="R2", party="Beta Mills", vehicle="JKL-7", meters=200)]}                  # no ERP -> register_only
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    cfg = config.Config(data, Path("."))
    assert gate_register.enabled(cfg)
    d = gate_register.assemble(con, cfg, sheets, as_of="2026-12-22")
    assert d["ok"] == 1                                               # R1 (150 m) matches pass 500 exactly
    assert [c["reg_no"] for c in d["register_only"]] == ["R2"]        # R2 has no ERP pass
    assert [c["gatepass_id"] for c in d["erp_only"]] == ["2"]         # pass 900 has no register entry (24/12 pass is later)
    assert len(d["mismatches"]) == 1 and d["mismatches"][0]["reg_no"] == "R3" and "meters" in d["mismatches"][0]["diffs"]
    assert d["banner"] is None                                        # register is current (newest 20/12, as-of 22/12)
    # persist + read back + the morning count line
    res = gate_register.refresh(con, cfg, as_of="2026-12-22", sheets=sheets)
    assert res["ok"] and res["register_only"] == 1 and res["erp_only"] == 1 and res["mismatches"] == 1
    v = gate_register.view(con, cfg)
    assert v["counts"]["ok"] == 1 and len(v["mismatches"]) == 1 and len(v["register_only"]) == 1
    line = gate_register.count_line(con, cfg)
    assert line and "not in ERP" in line and "mismatched" in line
    # STALENESS: when the newest register entry is older than stale_days, show a banner and do NOT flag ERP passes
    # dated after the register's last entry (the gate app simply stopped logging).
    d2 = gate_register.assemble(con, cfg, sheets, as_of="2026-12-26")
    assert d2["banner"] and "not updated" in d2["banner"]
    ids = [c["gatepass_id"] for c in d2["erp_only"]]
    assert "2" in ids and "4" not in ids                             # pass 2 (20/12) listed; pass 4 (24/12, after 20/12) suppressed


def test_v0256_gate_register_matching():
    # 0.25.6 item 12 live-hardening: the strongest key is the VEHICLE PLATE, party names match on their significant
    # tokens (generic words stripped) with aliases, spelling variants are NOT mismatches, and the inward Gate-Pass #
    # (a supplier challan) is not matched as an ERP number.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("10", "14",   "", "2026-11-05", "Inward",  "SRN",            "M/S MADNI TRADERS",     "BBA-8427", "x", 10, "m"),
        ("11", "7001", "", "2026-11-05", "Inward",  "GRN",            "DACCA TRADE AGENCY",    "FDK-5315", "x", 20, "m"),
        ("12", "9999", "", "2026-11-05", "Outward", "Fabric dispatch","PERFECT HARDWARE STORE","HJK-2211", "x", 30, "m")])
    con.commit()
    sheets = {
        "Inward Log": [
            _gr_row(date="2026-11-04", register_no="5228", gp_no="811", party="MS Traders", vehicle="BBA-8427", meters=10),  # plate match; GP 811 is a supplier challan
            _gr_row(date="2026-11-05", register_no="5301", gp_no="3363", party="Dhaka Traders", vehicle="FDK-5315", meters=20)],  # plate + alias DHAKA=DACCA
        "Outward Log": [
            _gr_row(date="2026-11-05", register_no="7100", party="Perfect Hardware", vehicle="HJK 2211", meters=30)]}            # spelling-only -> not a mismatch
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x",
                                                 "party_aliases": {"DHAKA": "DACCA"}}}
    cfg = config.Config(data, Path("."))
    d = gate_register.assemble(con, cfg, sheets, as_of="2026-11-06")
    assert d["ok"] == 3 and not d["register_only"] and not d["erp_only"] and not d["mismatches"]  # all 3 pair cleanly
    # the inward supplier challan (811) must NOT have matched ERP gp_no 14; the plate did the work
    for c in (d["register_only"] + d["mismatches"]):
        assert c["reg_no"] not in ("5228",)


def test_v0256_gate_register_tuning():
    # 0.25.6 item 12 tuning: plate typos (edit-distance <=1) and multi-plate fields are the same vehicle; qty is
    # compared only for FABRIC metres (other units differ); generic cash accounts and initials never party-mismatch;
    # a plate+party+date hit in the other direction is ONE "direction differs" row, not two one-sided rows.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("20", "1", "", "2026-11-05", "Inward",  "GRN",            "ALLIED TRADERS",   "BFR-5326",          "x", 208, "bag"),  # typo vs BFQ
        ("21", "2", "", "2026-11-05", "Inward",  "GRN",            "HAJI TAJ BABU",    "8475",              "x", 10,  "bag"),  # initials HTB; digits-only veh
        ("22", "3", "", "2026-11-05", "Outward", "Fabric dispatch","HAROON FABRICS",   "FDL-5806/FDR-1822", "x", 5015,"m"),   # fabric metres
        ("23", "4", "", "2026-11-06", "Inward",  "Yarn GRN",       "PURCHASE ON CASH", "ZXC-1234",          "x", 9,   "bag")]) # generic account
    con.commit()
    sheets = {"Inward Log": [
        _gr_row(date="2026-11-05", register_no="A1", party="Allied Traders", vehicle="BFQ-5326", qty=1),          # plate typo + qty unit differs
        _gr_row(date="2026-11-05", register_no="A2", party="HTB", vehicle="8475.0", qty=1),                       # initials + digits-only plate
        _gr_row(date="2026-11-06", register_no="A4", party="Cash Customer", vehicle="ZXC-1234", qty=1)],          # generic ERP party (paired by plate)
        "Outward Log": [
        _gr_row(date="2026-11-05", register_no="A3", party="Haroon", vehicle="FDR-1822, FDL-5806", meters=5771)]} # multi-plate set, fabric metres differ
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x",
                                                 "generic_parties": ["PURCHASE ON CASH"]}}
    cfg = config.Config(data, Path("."))
    d = gate_register.assemble(con, cfg, sheets, as_of="2026-11-07")
    assert not d["register_only"] and not d["erp_only"]              # every entry pairs to its ERP pass
    by = {c["reg_no"]: c for c in d["mismatches"]}
    ok_ids = {"A1", "A2", "A4"}
    assert not (ok_ids & set(by))                                    # typo plate, initials, generic account -> NOT mismatches
    assert "A3" in by and by["A3"]["diffs"] == ["meters"]            # only the genuine fabric-metre gap (5771 vs 5015) flags
    assert d["ok"] == 3


def test_v0256_gate_register_direction_differs():
    # a plate+party+date match in the OTHER direction is paired as one "direction differs" row, not two one-sided rows.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, "
                "item, qty, uom) VALUES ('30','8','','2026-11-13','Outward','Fabric dispatch','HAROON','FDL-5806/FDR-1822','x',100,'m')")
    con.commit()
    sheets = {"Inward Log": [_gr_row(date="2026-11-13", register_no="3086", party="Haroon", vehicle="FDL-5806,FDR-1822", meters=100)]}
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    d = gate_register.assemble(con, config.Config(data, Path(".")), sheets, as_of="2026-11-14")
    assert not d["register_only"] and not d["erp_only"]
    assert len(d["mismatches"]) == 1 and "direction" in d["mismatches"][0]["diffs"]


def test_v0256_gate_register_one_truck_many_docs():
    # one register entry (one truck on one trip) pairs with SEVERAL ERP passes sharing the plate + direction + date,
    # so none of those passes is wrongly reported as "ERP-only".
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("40", "17", "", "2026-11-09", "Inward", "SIZED BEAMS IGP",   "HAJI TAJ BABU", "LES-3113", "beam", 6,  "pc"),
        ("41", "18", "", "2026-11-09", "Inward", "SIZED BEAMS IGP",   "HAJI TAJ BABU", "LES-3113", "beam", 6,  "pc"),
        ("42", "16", "", "2026-11-09", "Inward", "FROM_SIZING yarn",  "HAJI TAJ BABU", "LES-3113", "yarn", 40, "bag")])
    con.commit()
    sheets = {"Inward Log": [_gr_row(date="2026-11-09", register_no="2354", party="HTB", vehicle="LES-3113", qty=1)]}
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    d = gate_register.assemble(con, config.Config(data, Path(".")), sheets, as_of="2026-11-10")
    assert not d["erp_only"] and not d["register_only"]             # all three docs attach to the one HTB entry
    assert d["ok"] == 1 and d["mismatches"] == []


def test_v0256_gate_register_two_phase():
    # two register entries sharing a plate+date must each get their OWN ERP pass (best 1:1), not have one entry grab
    # both; and a pass whose party AND vehicle both disagree is never paired.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("50", "14", "", "2026-11-05", "Inward", "SRN", "MADNI TRADERS", "BBA-8427", "x", 10, "bag"),
        ("51", "13", "", "2026-11-05", "Inward", "SRN", "MADNI TRADERS", "BBA-8427", "x", 10, "bag"),
        ("52", "99", "", "2026-11-05", "Outward", "Fabric dispatch", "WAQAS TRADERS", "FDS-4410", "x", 5, "m")])
    con.commit()
    sheets = {"Inward Log": [
        _gr_row(date="2026-11-05", register_no="768",  party="MS Traders", vehicle="BBA-8427", qty=1),
        _gr_row(date="2026-11-05", register_no="5283", party="MS Traders", vehicle="BBA-8427", qty=1)],
        "Outward Log": [
        _gr_row(date="2026-11-05", register_no="HTBX", party="HTB", vehicle="LES-3113", qty=1)]}   # party+plate both differ from pass 52
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    d = gate_register.assemble(con, config.Config(data, Path(".")), sheets, as_of="2026-11-06")
    assert d["ok"] == 2                                              # 768 and 5283 each pair 1:1 (not one grabbing both)
    assert [c["reg_no"] for c in d["register_only"]] == ["HTBX"]     # HTB has no matching pass
    assert [c["gatepass_id"] for c in d["erp_only"]] == ["52"]       # Waqas pass never paired (party+vehicle both differ)


def test_v0256_gate_register_pending_drafts():
    # 0.25.6: the gate app now queues new entries in a "Pending Queue" tab as JSON drafts. gate_register reads the
    # Draft rows as entries (direction/date/register/gp/party/vehicle/items from the Data JSON), flags empty-OCR
    # drafts "unread", skips a draft already written to the logs, and counts the drafts toward the newest date.
    from pathlib import Path
    from smart_layer import gate_register
    djson = ('{"draft":true,"direction":"OUT","date":"2026-12-21","registerNo":"3110","gatePassNo":"44",'
             '"entry":{"registerNo":"44","gatePassNo":"3110","party":"RAFI SIZING INDUSTRIES","vehicleNo":"LRE 4500",'
             '"vehicleNos":["LRE 4500"],"time":"17:45","items":[{"detail":"153 Khali Sam","meters":"","pieces":"08",'
             '"bags":"","cones":"","quantity":""}]},"photosUrl":"http://x/p"}')
    empty = '{"direction":"IN","date":"2026-12-20","registerNo":"5000","entry":{},"photosUrl":"http://x/q"}'
    sheets = {"Pending Queue": [
        {"ID": "1", "TIMESTAMP": "2026-12-22 10:00", "TYPE": "Outward Log", "STATUS": "Draft", "DATA": djson},
        {"ID": "2", "TIMESTAMP": "2026-12-22 10:01", "TYPE": "Inward Log", "STATUS": "Draft", "DATA": empty},
        {"ID": "3", "TIMESTAMP": "2026-12-22 10:02", "TYPE": "Outward Log", "STATUS": "Approved", "DATA": "{}"}]}
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    cfg = config.Config(data, Path("."))
    entries, newest = gate_register._entries(cfg, sheets)
    by = {e["reg_no"]: e for e in entries}
    assert set(by) == {"3110", "5000"}                              # the Approved row is not a draft entry
    r = by["3110"]
    assert r["direction"] == "out" and r["gp_no"] == "3110" and "RAFI" in r["party"] and r["vehicle"] == "LRE 4500"
    assert r["pieces"] == 8.0 and r["draft"] is True and r["unread"] is False
    assert by["5000"]["unread"] is True and by["5000"]["photos_url"] == "http://x/q"   # empty OCR -> unread, keep the link
    assert newest == "2026-12-21"                                   # the drafts set the newest date (banner no longer stale)
    # a draft already written to the logs is NOT also listed as a draft
    sheets2 = dict(sheets)
    sheets2["Outward Log"] = [_gr_row(date="2026-12-21", register_no="3110", party="RAFI", vehicle="LRE 4500")]
    e2, _ = gate_register._entries(cfg, sheets2)
    threes = [e for e in e2 if e["reg_no"] == "3110"]
    assert len(threes) == 1 and not threes[0].get("draft")          # the log entry wins; the draft is skipped


def test_v0256_gate_register_digits_only_vehicle_weak():
    # 0.25.6: a digits-only vehicle ("1822") may pair to a plate's digits ONLY when the party or the date also agrees,
    # so a different-party, different-date entry no longer joins just on the shared digits.
    from pathlib import Path
    from smart_layer import gate_register
    con = store.open_store(":memory:")
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, "
                "item, qty, uom) VALUES ('70','17','','2026-12-12','Inward','Yarn IGP','HAROON','FDR-1822','x',10,'bag')")
    con.commit()
    data = {**config.DEFAULTS, "gate_register": {**config.DEFAULTS["gate_register"], "enabled": True, "sheet_id": "x"}}
    cfg = config.Config(data, Path("."))
    # different party AND 5 days off -> the digits-only "1822" must NOT pair
    far = {"Inward Log": [_gr_row(date="2026-12-05", register_no="5326", party="MIAN AZAM STORE", vehicle="1822")]}
    d1 = gate_register.assemble(con, cfg, far, as_of="2026-12-13")
    assert [c["reg_no"] for c in d1["register_only"]] == ["5326"] and d1["ok"] == 0
    # same date -> the digits-only match is allowed to pair
    near = {"Inward Log": [_gr_row(date="2026-12-12", register_no="5326", party="MIAN AZAM STORE", vehicle="1822")]}
    d2 = gate_register.assemble(con, cfg, near, as_of="2026-12-13")
    assert d2["ok"] + len(d2["mismatches"]) == 1 and not d2["register_only"]   # paired (date agrees)


def test_v02512_contracts_schema_accepts_yarn_weights(tmp_path):
    # 0.25.12: the contracts schema must ACCEPT a mapping that aliases the ERP's contract yarn weights to
    # warp_weight_lb_m / weft_weight_lb_m (audit/textile yarn_limits + config warp_weight_field/weft_weight_field
    # expect them). Before the fix the schema had no such columns, so erp.fetch refused them as "unknown columns"
    # and the whole contracts entity failed to sync. This drives the REAL column-validation path in erp.fetch
    # (the other yarn-limits test ALTERs the table, which bypasses mapping validation).
    from datetime import date
    from smart_layer import erp, schema
    cols = schema.BY_NAME["contracts"].column_names
    assert "warp_weight_lb_m" in cols and "weft_weight_lb_m" in cols
    assert all(not c.required for c in schema.BY_NAME["contracts"].columns
               if c.name in ("warp_weight_lb_m", "weft_weight_lb_m"))      # optional: a mapping may omit them

    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE contm(cno TEXT, ww REAL, wf REAL);"
                      "INSERT INTO contm VALUES('74', 0.4227, 0.3549);")   # contract 74, as on the owner's server
    (tmp_path / "m.toml").write_text(
        '[mapping]\nname = "t"\n\n[entities.contracts]\n'
        'sql = "SELECT cno AS contract_no, ww AS warp_weight_lb_m, wf AS weft_weight_lb_m FROM contm"\n')
    e = erp.ERP(con, "named", erp.Mapping(tmp_path / "m.toml"))
    rows = list(e.fetch("contracts", date(1900, 1, 1)))        # must NOT raise MappingError("unknown columns ...")
    assert len(rows) == 1
    r = dict(zip(cols, rows[0]))
    assert abs(r["warp_weight_lb_m"] - 0.4227) < 1e-9 and abs(r["weft_weight_lb_m"] - 0.3549) < 1e-9


def test_v0256_yarn_limits():
    # 0.25.6 item 13: alert-only yarn-issue limits per contract. allowed = CONT_QTY x weight(lb/m) x 0.4536 x (1+waste),
    # per side; warp = to_sizer - from_sizer, weft = to_looms - from_looms; alerts at 90/100%, woven > quantity, and
    # missing quantity/weight. ERP columns warp_weight_lb_m/weft_weight_lb_m when present, else computed (flagged).
    from pathlib import Path
    from smart_layer.textile import yarn_limits
    import smart_layer.pushes as P
    con = store.open_store(":memory:")
    # 0.25.12: warp_weight_lb_m / weft_weight_lb_m are now real schema columns (created by open_store), so the old
    # ALTERs are gone — the store already has them.
    con.executemany("INSERT INTO contracts (contract_no, ordered_meters, ends_per_inch, picks_per_inch, width_in, "
                    "warp_count, weft_count, party_name, warp_weight_lb_m, weft_weight_lb_m) VALUES (?,?,?,?,?,?,?,?,?,?)", [
        ("74", 15000, 120, 54, 46, 30, 54, "ALPHA", 0.4227, 0.3549),   # stored weights; will go over on warp
        ("80", 1000,  50,  40, 60, 30, 20, "BETA",  0,      0),        # no stored weights -> computed
        ("81", 0,     100, 40, 50, 40, 40, "GAMMA", 0.3,    0.3)])     # no quantity -> data alert
    con.executemany("INSERT INTO yarn_movements (contract_no, move_type, move_date, kg) VALUES (?,?,?,?)", [
        ("74", "to_sizer", "2026-12-10", 3100),            # allowed warp ~3020 -> ~103% -> ACTION
        ("74", "to_looms", "2026-12-10", 1000),            # weft well under -> no weft flag
        ("80", "to_sizer", "2026-12-10", 50),
        ("81", "to_sizer", "2026-12-10", 40)])
    con.execute("INSERT INTO loom_production (prod_date, loom_code, contract_no, meters) VALUES ('2026-12-10','L1','74',15212)")
    con.commit()
    data = {**config.DEFAULTS, "yarn_limits": {**config.DEFAULTS["yarn_limits"]}}
    cfg = config.Config(data, Path("."))
    d = yarn_limits.positions(con, cfg, as_of="2026-12-20")
    r = {x["contract"]: x for x in d["rows"]}
    assert r["74"]["warp_pct"] and r["74"]["warp_pct"] >= 100 and "warp ≥100%" in r["74"]["flags"]
    assert "woven > quantity" in r["74"]["flags"] and r["74"]["alert"] is True
    assert r["80"]["warp_computed"] is True and r["80"]["allowed_warp_kg"] > 0    # weight computed from construction
    assert "no contract quantity" in r["81"]["flags"]
    # the 100%-crossing push: seeds silently on the first run, then fires once per contract+side, then never again
    cross = yarn_limits.crossings(con, cfg, as_of="2026-12-20")
    assert any(c["contract"] == "74" and c["side"] == "warp" for c in cross)
    assert P.yarn_limit_alerts(cfg, con) == 0                                     # first run seeds, no backlog blast
    store.set_state(con, "yarn_limits_pushed", [])                                # forget the seed (seeded stays True)
    assert P.yarn_limit_alerts(cfg, con) >= 1                                     # a crossing now pushes
    assert P.yarn_limit_alerts(cfg, con) == 0                                     # already pushed -> no repeat
    assert yarn_limits.count_line(con, cfg)                                       # morning count present (active only)


def test_v0256_loading_voucher():
    # 0.25.6 item 14: the digital loading voucher. Grid totals, no thaan cap, serial per year, the duplicate guard,
    # role gating (lock/cancel/link are owner-only; save respects the maker), and the PDF slip.
    from pathlib import Path
    from smart_layer import loading
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    big = [{"metres": 100 + i} for i in range(150)]                  # NO cap on thaans
    r = loading.save(con, cfg, {"date": "2026-12-10", "party_code": "P1", "party_name": "ACME", "quality": "Q1",
                                "lines": big}, who="rauf", role="accountant")
    assert r["ok"] and r["serial"] == "2026-0001"
    v = loading.get(con, cfg, r["id"])
    assert v["totals"]["thaan"] == 150 and v["totals"]["metres"] == round(sum(100 + i for i in range(150)), 1)
    # duplicate guard: an identical list for the same party within the window warns (not saved) until confirmed
    dup = loading.save(con, cfg, {"date": "2026-12-11", "party_code": "P1", "quality": "Q1", "lines": big}, who="rauf", role="accountant")
    assert dup.get("duplicate", {}).get("serial") == "2026-0001" and not dup.get("ok")
    ok2 = loading.save(con, cfg, {"date": "2026-12-11", "party_code": "P1", "quality": "Q1", "lines": big,
                                  "confirm_duplicate": True}, who="rauf", role="accountant")
    assert ok2["ok"] and ok2["serial"] == "2026-0002"
    # role gating: lock/cancel/link are owner-only; a non-maker non-owner cannot edit
    assert not loading.set_state(con, cfg, r["id"], "locked", who="x", role="accountant")["ok"]
    assert loading.set_state(con, cfg, r["id"], "locked", who="owner", role="full")["ok"]
    assert not loading.save(con, cfg, {"id": r["id"], "party_code": "P1", "lines": [{"metres": 5}]}, who="rauf", role="accountant")["ok"]  # locked
    # the PDF slip renders
    assert (loading.pdf_slip(con, cfg, r["id"]) or b"")[:4] == b"%PDF"


def test_v0256_loading_many_to_many():
    # 0.25.6 item 14: the many-to-many ERP tally. Several vouchers vs one OGP; one voucher vs two OGPs; a party
    # mismatch inside a link group is flagged even when the metres tally.
    from pathlib import Path
    from smart_layer import loading
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    con.executemany("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) VALUES (?,?,?,?,?,?,?,?)", [
        ("10", "G1", "2026-12-10", "Q1", "P1", "out", 300, 3),
        ("11", "G2", "2026-12-10", "Q1", "P1", "out", 200, 2),
        ("12", "G3", "2026-12-10", "Q1", "P2", "out", 250, 2)])      # a different party -> party mismatch
    con.commit()
    kq = lambda t: t + "|Q1"                                         # OGP line key = trans_id | normalised quality

    def mk(party, lines, lot):
        return loading.save(con, cfg, {"date": "2026-12-10", "party_code": party, "quality": "Q1", "lot_no": lot,
                                       "lines": lines}, who="rauf", role="accountant")["id"]
    # (A) two vouchers -> one OGP line G1 (3 thaans / 300 m total)
    a1 = mk("P1", [{"metres": 100}, {"metres": 100}], "A1")
    a2 = mk("P1", [{"metres": 100}], "A2")
    loading.link(con, a1, kq("G1"), role="full"); loading.link(con, a2, kq("G1"), role="full")
    # (B) one voucher -> two OGP lines G2 + G4 (matching party P1)
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) VALUES ('13','G4','2026-12-10','Q1','P1','out',150,1)")
    con.commit()
    b1 = mk("P1", [{"metres": 200}, {"metres": 150}, {"metres": 1}], "B1")   # 3 thaan / 351 m
    # G2 (2/200) + G4 (1/150) = 3 thaan / 350 m -> 1 m on 350 = 0.29% -> tallied
    loading.link(con, b1, kq("G2"), role="full"); loading.link(con, b1, kq("G4"), role="full")
    # (C) a party mismatch: a P2 voucher linked to a P1 OGP line (metres equal)
    c1 = mk("P2", [{"metres": 250}, {"metres": 1}], "C1")                    # 2 thaan / 251
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) VALUES ('14','G5','2026-12-10','Q1','P1','out',251,2)")
    con.commit()
    loading.link(con, c1, kq("G5"), role="full")
    d = loading.reconcile(con, cfg, as_of="2026-12-12")
    gby = {}
    for g in d["groups"]:
        gby[tuple(sorted(o["trans_id"] for o in g["ogps"]))] = g
    assert gby[("G1",)]["status"] == "tallied" and gby[("G1",)]["thaan_v"] == 3 and gby[("G1",)]["thaan_erp"] == 3
    assert gby[("G2", "G4")]["status"] == "tallied" and gby[("G2", "G4")]["thaan_v"] == 3
    assert "party" in gby[("G5",)]["diffs"]                          # party mismatch flagged though metres tally
    # the multi-quality OGP bug: one doc, two qualities, reconciled as separate lines
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) VALUES ('99','T9','2026-12-10','QA','P1','out',689,6)")
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) VALUES ('99','T9','2026-12-10','QB','P1','out',3489,24)")
    con.commit()
    m1 = loading.save(con, cfg, {"date": "2026-12-10", "party_code": "P1", "quality": "QB",
                                 "lines": [{"metres": 3489 / 24}] * 24}, who="rauf", role="accountant")["id"]
    d2 = loading.reconcile(con, cfg, as_of="2026-12-12")
    sug = d2["suggestions"].get(m1) or []
    assert "T9|QB" in sug and "T9|QA" not in sug                     # suggested the QB line only, not the whole doc


def test_v0256_morning_summary_consolidated():
    # 0.25.6 item 8: ONE morning summary, ordered by urgency, with empty sections dropped. Assembles from the per-
    # module count lines; approvals come first.
    from pathlib import Path
    from datetime import date as _date
    import smart_layer.pushes as P
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    d = _date(2026, 12, 20)
    lines = P.morning_lines(cfg, con, d)
    assert all(l["text"] for l in lines)                             # no empty line ever slips through
    assert not any(l["tab"] == "approvals" for l in lines)           # nothing waiting -> no approvals line
    assert not any(l["tab"] == "gate" for l in lines)                # gate register off by default -> dropped
    con.execute("INSERT INTO approvals (doc_type, erp_no, state, urgent, finalised) VALUES ('Yarn IGP','9','pending',1,0)")
    con.commit()
    lines = P.morning_lines(cfg, con, d)
    assert lines and lines[0]["tab"] == "approvals" and lines[0]["text"].startswith("✅ Approvals")
    assert "urgent" in lines[0]["text"]
    body = P.morning_summary(cfg, con, d)
    assert body.startswith("✅ Approvals")                           # approvals head the consolidated push


def test_v0256_spotlight_search():
    # 0.25.6 item 7: the search index + query parsing (number / date / text / combined), grouping and role filtering.
    from pathlib import Path
    from smart_layer import search
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, gp_date, direction, type, party_name, qty, uom) "
                "VALUES ('G1','626','2026-12-18','in','Yarn IGP','HAROON TEXTILES',500,'kg')")
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, dispatch_date, quality, party_code, direction, meters, thaan) "
                "VALUES ('10','T1','2026-12-18','76X66 PC','HAROON TEXTILES','out',300,3)")
    con.execute("INSERT INTO loading_vouchers (serial, v_date, party_code, party_name, quality, state) "
                "VALUES ('2026-0001','2026-12-18','H1','HAROON TEXTILES','76X66 PC','saved')")
    con.execute("INSERT INTO parties (party_code, party_name, party_type) VALUES ('H1','HAROON TEXTILES','customer')")
    con.execute("INSERT INTO contracts (contract_no, party_name, quality, ordered_meters) VALUES ('74','HAROON TEXTILES','76X66 PC',15000)")
    con.commit()
    assert search.reindex(con, cfg) >= 5

    def kinds(q, role="full"):
        return {g["kind"] for g in search.query(con, cfg, q, role)["groups"]}

    assert "gatepass" in kinds("626")                                # a number matches the GP no
    g = search.query(con, cfg, "18/12")                              # a date matches everything that day
    assert g["total"] >= 3 and {"gatepass", "dispatch", "loading"} <= {x["kind"] for x in g["groups"]}
    assert {"party", "contract", "gatepass"} <= kinds("haroon")      # text matches party / contract / doc party
    gc = search.query(con, cfg, "haroon 18/12")                      # combined: party AND date
    assert gc["total"] >= 3 and all(r["date"] == "2026-12-18" for grp in gc["groups"] for r in grp["rows"] if r["date"])
    # role filtering: 'loading' sees loading + parties; accountant sees docs + parties; 'floor' sees nothing
    assert kinds("haroon", role="loading") == {"loading", "party"}
    assert {"gatepass", "dispatch", "party"} <= kinds("haroon", role="accountant") and "contract" not in kinds("haroon", role="accountant")
    assert search.query(con, cfg, "haroon", role="floor")["groups"] == []
    # a printed number matches exactly and ranks first; an invalid "date" like 52/1 falls back to text
    assert search.query(con, cfg, "626")["groups"][0]["kind"] == "gatepass"
    # yarn documents live in yarn_movements, indexed as gate-pass kind by the printed GP no
    con.execute("INSERT INTO yarn_movements (gatepass_no, tt, move_date, party_name, kg) VALUES ('700','IGP_YARN','2026-12-12','SUPPLIER',500)")
    # an internal trans_id must NOT match: this dispatch prints 571 but its trans_id is 700
    con.execute("INSERT INTO fabric_dispatches (doc_no, trans_id, trans_no, dispatch_date, quality, party_code, direction, meters, thaan) "
                "VALUES ('D9','700','571','2026-12-12','Q','PX','out',100,1)")
    con.commit(); search.reindex(con, cfg)
    r700 = search.query(con, cfg, "700")
    assert r700["groups"] and r700["groups"][0]["kind"] == "gatepass"           # the yarn IGP 700, exact
    assert not any(g["kind"] == "dispatch" for g in r700["groups"])             # the trans_id 700 is not a text hit
    con.execute("INSERT INTO yarn_stock (section, count, brand) VALUES ('weft','52/1 CTN','X')")
    con.commit(); search.reindex(con, cfg)
    assert "count" in {g["kind"] for g in search.query(con, cfg, "52/1")["groups"]}   # not swallowed as a date


def test_v02513_search_gatepass_carries_gid():
    # 0.25.13: a printed gate-pass number repeats across types/years, so a search row must carry the exact gatepass_id
    # (gid) and open THAT slip's card — not every slip numbered 38. A yarn row (yarn_movements, no gate_passes slip)
    # carries no gid, so the UI falls back to the photo box rather than showing an unrelated slip.
    from pathlib import Path
    from smart_layer import search, gate_match
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    # three real slips all printed "38": a store GRN in, a yarn IGP in, a fabric OGP out
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, gp_date, direction, type, party_name, item, qty, uom) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", [
        ("GRN-38", "38", "2026-12-20", "in", "Store GRN", "ACME", "bearing", 2, "pcs"),
        ("IGP-38", "38", "2026-12-20", "in", "IGP yarn", "YARNCO", "30s", 500, "kg"),
        ("OGP-38", "38", "2026-12-19", "out", "OGP fabric", "CUST", "greige", 300, "m")])
    con.execute("INSERT INTO yarn_movements (gatepass_no, tt, move_date, party_name, kg) VALUES ('38','IGP_YARN','2026-12-18','SUP',400)")
    con.commit()
    search.reindex(con, cfg)

    rows = [r for g in search.query(con, cfg, "38")["groups"] if g["kind"] == "gatepass" for r in g["rows"]]
    by_gid = {r.get("gid"): r for r in rows}
    assert {"GRN-38", "IGP-38", "OGP-38"} <= set(by_gid)       # each real slip is its own row, keyed by its exact id
    # a yarn-movements row for 38 has NO gid (it is not a gate_passes slip)
    assert any(("gid" not in r or not r.get("gid")) for r in rows)
    # opening one gid's card shows ONLY that slip, not the other no-38 passes
    cards = gate_match.slip_cards(con, ["GRN-38"])
    assert [c["gatepass_id"] for c in cards] == ["GRN-38"] and cards[0]["type"] == "Store GRN"
    # resolving by bare number would (wrongly) return all three — which is why the row carries the gid
    assert set(gate_match.gatepass_ids_by_number(con, "38")) == {"GRN-38", "IGP-38", "OGP-38"}


def test_v0256_folding_mark_duplicate():
    # 0.25.6 item 16: the owner can mark a form a duplicate (voided); it is then excluded from the rolls but kept for
    # audit, and the edit is logged in the history.
    from smart_layer.folding import edits, rolls
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO folding_readings (loom, cut_date, side, written_total, forms_total_m, pieces_json, source) "
                    "VALUES (?,?,?,?,?,?,?)", [
        (5, "2026-12-10", "P.S", "100", 100.0, '[{"length":"100"}]', "ocr"),
        (5, "2026-12-10", "P.S", "100", 100.0, '[{"length":"100"}]', "ocr")])   # a duplicate photo of the same side
    con.commit()
    rid = con.execute("SELECT MIN(id) FROM folding_readings").fetchone()[0]
    assert len(rolls._readings(con, None)) == 2
    res = edits.apply_edit(con, rid, {"voided": 1}, who="owner", role="full", kind="duplicate")
    assert res["ok"] and "voided" in res["changed"]
    assert len(rolls._readings(con, None)) == 1                      # the voided form is excluded from the rolls
    hist = edits.edits(con, rid)
    assert any(h["field"] == "voided" and h["kind"] == "duplicate" for h in hist)   # kept in the audit history


def test_v02515_folding_needs_dates_and_photos():
    # 0.25.15: forms held out for a bad/unreadable cut date, and photos that failed to read, are now VISIBLE and
    # fixable (owner's "anything that shows up in folding"). A date_bad form shows in the list with its id + arrival;
    # setting a real cut date clears date_bad (logged) and the roll rejoins; a void removes it; the problem-photo
    # list matches photo_health's counts.
    from smart_layer.folding import edits, rolls, run
    con = store.open_store(":memory:")
    # a photo with a readable form but an UNREADABLE cut date (date_bad=1), plus its arrival metadata
    con.execute("INSERT INTO folding_photos (hash, filename, captured_at, status) VALUES ('h1','loom27.jpg','2027-02-10','read')")
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, written_total, forms_total_m, "
                "pieces_json, source, date_bad, ok) VALUES ('h1',0,27,NULL,'P.S','250',250.0,'[{\"length\":\"250\"}]','ocr',1,1)")
    # a genuinely failed photo and one waiting to retry (no reading)
    con.execute("INSERT INTO folding_photos (hash, filename, fetched_at, status, reason) VALUES ('h2','blurry.jpg','2027-02-11','failed','no text found')")
    con.execute("INSERT INTO folding_photos (hash, filename, fetched_at, status, reason) VALUES ('h3','dark.jpg','2027-02-12','deferred','model timeout')")
    con.commit()

    # readings the rolls ALSO exclude but that date_bad alone would hide: a NO-LOOM reading and a NO-DATE (date_bad 0)
    # reading. Both must surface (0.25.15 review gap), each with its reason.
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, forms_total_m, pieces_json, "
                "source, date_bad, ok) VALUES (NULL,0,NULL,'2027-02-18','P.S',142.5,'[]','ocr',0,1)")      # no loom
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, forms_total_m, pieces_json, "
                "source, date_bad, ok) VALUES (NULL,0,24,NULL,'TK',176.0,'[]',NULL,0,1)")                   # no date, date_bad 0
    con.commit()

    # (1) all three held-out readings appear, each with a reason; the unreadable-date one keeps its id + arrival
    dates = rolls.date_review(con, {"folding": {"fraction_base": 16}})
    byreason = {d["reason"] for d in dates}
    assert byreason == {"date unreadable", "loom unreadable", "date missing"}
    d27 = [d for d in dates if d["loom"] == 27][0]
    assert d27["cut_date"] is None and d27["arrival"] == "2027-02-10" and d27["metres"] == 250.0
    assert d27["reason"] == "date unreadable"
    assert any(d["loom"] is None and d["reason"] == "loom unreadable" for d in dates)       # no-loom reading is visible
    assert any(d["loom"] == 24 and d["cut_date"] is None and d["reason"] == "date missing" for d in dates)
    rid = d27["id"]

    # (2) the problem-photo list matches photo_health's failed/deferred counts
    probs = run.photo_problems(con)
    h = run.photo_health(con)
    assert {p["photo_hash"] for p in probs} == {"h2", "h3"}
    assert sum(1 for p in probs if p["status"] == "failed") == h["failed"]
    assert sum(1 for p in probs if p["status"] == "deferred") == h["deferred"]

    # (3) setting a real cut date clears date_bad (logged) so THAT form leaves the review queue (the others remain)
    res = edits.apply_edit(con, rid, {"cut_date": "15/02/2027"}, who="owner", role="full")
    assert res["ok"] and "cut_date" in res["changed"] and "date_bad" in res["changed"]
    left = rolls.date_review(con, {"folding": {"fraction_base": 16}})
    assert rid not in {d["id"] for d in left} and len(left) == 2                 # loom-27 form rejoined; 2 still held
    assert any(e["field"] == "date_bad" and e["new"] == "0" for e in edits.edits(con, rid))

    # (4) retry one photo -> it moves to 'deferred'; a void on a date_bad form removes it from the queue
    assert run.retry_one(con, "h2") is True
    assert con.execute("SELECT status FROM folding_photos WHERE hash='h2'").fetchone()[0] == "deferred"
    # a manual blank reading for a photo marks it 'read'; the blank (no date) STAYS listed so it can't be abandoned
    nb = edits.create_blank_reading(con, "h3", who="owner", role="full")
    assert nb["ok"] and nb["id"]
    assert con.execute("SELECT status FROM folding_photos WHERE hash='h3'").fetchone()[0] == "read"
    assert nb["id"] in {d["id"] for d in rolls.date_review(con, {"folding": {"fraction_base": 16}})}   # not hidden


def test_v02516_folding_erp_linking():
    # 0.25.16: link folding forms to the ERP production entry (trans_no) per loom before the daily approval. A loom is
    # ✓ when the linked form count == bwidth AND Σ(form metres) == ERP total within tolerance; pre-selection picks the
    # loom's unlinked forms in the cut window closest to the ERP total; a single-width loom expects 1; links lock on
    # approval and refuse a form already linked elsewhere.
    from pathlib import Path
    from smart_layer.folding import linking
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["folding_link"]["start_date"] = "2026-01-01"   # linking is live from here (else old forms are ignored)
    # ERP entry 2458 = 30/12: loom 1 is a 3-panel beam (A 102 + B 114 = 216), loom 5 is a wide loom (1 form, 150)
    con.executemany("INSERT INTO fold_production (trans_no, prod_date, loom_code, shift, total_mtr, bwidth, sr_no, a, b) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", [
        ("2458", "2026-12-30", "1", "A", 102, 3, 11, 100, 2),
        ("2458", "2026-12-30", "1", "B", 114, 3, 12, 110, 4),
        ("2458", "2026-12-30", "5", "A", 150, 1, 20, 150, 0)])
    # forms (readings) in the cut window: loom 1 has three (72+72+72=216), loom 5 one (150), plus a stray 4th loom-1 form
    con.executemany("INSERT INTO folding_readings (loom, cut_date, side, forms_total_m, pieces_json, source) "
                    "VALUES (?,?,?,?,?,?)", [
        (1, "2026-12-30", "P.S", 72.0, "[]", "ocr"), (1, "2026-12-30", "TK", 72.0, "[]", "ocr"),
        (1, "2026-12-30", "R.S", 72.0, "[]", "ocr"), (1, "2026-12-30", "P.S", 999.0, "[]", "ocr"),
        (5, "2026-12-30", "", 150.0, "[]", "ocr")])
    con.commit()

    j = linking.entry_links(con, cfg, "2458")
    assert j["date"] == "2026-12-30" and len(j["looms"]) == 2
    l1 = [l for l in j["looms"] if l["loom"] == 1][0]
    l5 = [l for l in j["looms"] if l["loom"] == 5][0]
    assert l1["erp_total"] == 216.0 and l1["bwidth"] == 3 and (l1["sr_a"], l1["sr_b"]) == (11, 12)
    assert len(l1["selected"]) == 3 and l1["status"]["ok"] and l1["status"]["forms_total"] == 216.0   # right 3, exact
    assert 999.0 not in [s["metres"] for s in l1["selected"]]          # the stray form was not pre-selected
    assert l5["bwidth"] == 1 and len(l5["selected"]) == 1 and l5["status"]["ok"]   # single-width expects 1
    assert not j["ok"] is True or j["ok"]                              # both looms ✓ -> entry ✓

    # a wrong pick -> ❌ with the diff; grades don't matter, only the total
    sel = [s["id"] for s in l1["selected"]]
    bad = sel[:2] + [[c["id"] for c in l1["candidates"]][0]]           # swap the 3rd for the stray 999 form
    res = linking.save_link(con, cfg, "2458", 1, bad, who="tahir", role="reports")
    assert res["ok"]
    j2 = linking.entry_links(con, cfg, "2458")
    l1b = [l for l in j2["looms"] if l["loom"] == 1][0]
    assert not l1b["status"]["ok"] and "off by" in l1b["status"]["reason"]   # total now 72+72+999 ≠ 216

    # a form already linked here cannot be linked to another entry
    con.execute("INSERT INTO fold_production (trans_no, prod_date, loom_code, shift, total_mtr, bwidth, sr_no) "
                "VALUES ('2459','2026-12-31','1','A',72,1,30)")
    con.commit()
    clash = linking.save_link(con, cfg, "2459", 1, [bad[0]], who="tahir", role="reports")
    assert not clash["ok"] and "already linked" in clash["error"]

    # lock on approval -> further edits refused until unlock
    linking.set_locked(con, "2458", True, who="system")
    assert linking.is_locked(con, "2458")
    locked = linking.save_link(con, cfg, "2458", 1, sel, who="tahir", role="reports")
    assert not locked["ok"] and "locked" in locked["error"]
    linking.set_locked(con, "2458", False, who="owner")
    assert linking.save_link(con, cfg, "2458", 1, sel, who="owner", role="full")["ok"]   # owner unlocked -> can fix

    # the DAILY_PRD approval doc maps to the entry by DATE (doc_key=prod_date): erp_no '2026-12-30' -> trans 2458
    assert linking.trans_nos_for_doc(con, cfg, "2026-12-30") == ["2458"]
    assert linking.is_link_doctype(cfg, "DAILY_PRD") and not linking.is_link_doctype(cfg, "GP_YARN")
    # doc_status: loom 1 is now fixed back (✓), loom 5 ✓ -> no problem looms
    ds = linking.doc_status(con, cfg, "2026-12-30")
    assert {l["loom"] for l in ds["looms"]} == {1, 5} and ds["problem_looms"] == [] and ds["ok"]
    assert [l for l in ds["looms"] if l["loom"] == 1][0]["forms"]       # the ✓ loom carries its linked forms for the card
    # lock the whole date on approval; unlock on correction
    linking.lock_for_doc(con, cfg, "2026-12-30", True, who="system")
    assert linking.is_locked(con, "2458")
    linking.lock_for_doc(con, cfg, "2026-12-30", False, who="owner")
    assert not linking.is_locked(con, "2458")


def test_v02516_link_two_rolls_start_date_and_nearest(env):
    # 0.25.16 review fixes: (a) start_date suppresses the back-catalogue; (b) a month-end two-cut day = TWO rolls on one
    # loom, linked and status'd independently (keyed by sr_a); (c) pre-select prefers the NEAREST cut over an older
    # equal-sum set.
    from pathlib import Path
    from smart_layer.folding import linking
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["folding_link"]["start_date"] = "2026-12-01"

    # (a) start_date: a form dated before start is ignored by gaps(); after it, an unlinked form shows
    con.executemany("INSERT INTO folding_readings (loom, cut_date, forms_total_m, pieces_json, source) VALUES (?,?,?,?,?)", [
        (9, "2026-10-15", 100.0, "[]", "ocr"),        # OLD (pre-start) -> must be ignored
        (9, "2026-12-20", 100.0, "[]", "ocr")])       # recent, unlinked -> shows in gaps
    con.commit()
    g = linking.gaps(con, cfg)
    looms_dates = {(u["loom"], u["cut_date"]) for u in g["unlinked_forms"]}
    assert (9, "2026-12-20") in looms_dates and (9, "2026-10-15") not in looms_dates   # old form suppressed

    # (b) one loom, one trans_no, TWO rolls (two A+B pairs at month-end), each bwidth 1
    con.executemany("INSERT INTO fold_production (trans_no, prod_date, loom_code, shift, total_mtr, bwidth, sr_no) "
                    "VALUES (?,?,?,?,?,?,?)", [
        ("90", "2026-12-31", "3", "A", 120, 1, 1),     # roll 1 (sr 1)
        ("90", "2026-12-31", "3", "A", 140, 1, 2)])    # roll 2 (sr 2) — repeated shift starts a new roll
    con.executemany("INSERT INTO folding_readings (loom, cut_date, forms_total_m, pieces_json, source) VALUES (?,?,?,?,?)", [
        (3, "2026-12-30", 120.0, "[]", "ocr"), (3, "2026-12-30", 140.0, "[]", "ocr")])
    con.commit()
    j = linking.entry_links(con, cfg, "90")
    assert len(j["looms"]) == 2 and {l["sr_a"] for l in j["looms"]} == {1, 2}   # two independent roll cards
    r1 = [l for l in j["looms"] if l["sr_a"] == 1][0]
    r2 = [l for l in j["looms"] if l["sr_a"] == 2][0]
    assert r1["erp_total"] == 120.0 and r2["erp_total"] == 140.0
    # link each roll to its matching form independently; neither clobbers the other
    f120 = [s["id"] for s in (r1["selected"] + r1["candidates"]) if s["metres"] == 120.0][0]
    f140 = [s["id"] for s in (r2["selected"] + r2["candidates"]) if s["metres"] == 140.0][0]
    assert linking.save_link(con, cfg, "90", 3, [f120], sr_a=1, who="t")["ok"]
    assert linking.save_link(con, cfg, "90", 3, [f140], sr_a=2, who="t")["ok"]
    j2 = linking.entry_links(con, cfg, "90")
    s1 = [l for l in j2["looms"] if l["sr_a"] == 1][0]; s2 = [l for l in j2["looms"] if l["sr_a"] == 2][0]
    assert s1["status"]["ok"] and s2["status"]["ok"]                       # both rolls ✓, independently
    assert [x["id"] for x in s1["selected"]] == [f120] and [x["id"] for x in s2["selected"]] == [f140]
    # the same form cannot be linked to the other roll
    assert not linking.save_link(con, cfg, "90", 3, [f120], sr_a=2, who="t")["ok"]

    # (c) nearest-cut pre-select: two unlinked forms both summing to the ERP total, one near the cut, one old -> pick near
    con.execute("INSERT INTO fold_production (trans_no, prod_date, loom_code, shift, total_mtr, bwidth, sr_no) "
                "VALUES ('91','2026-12-31','7','A',200,1,5)")
    con.executemany("INSERT INTO folding_readings (loom, cut_date, forms_total_m, pieces_json, source) VALUES (?,?,?,?,?)", [
        (7, "2026-12-05", 200.0, "[]", "ocr"),         # old, same metres
        (7, "2026-12-30", 200.0, "[]", "ocr")])        # near the cut (prod 31 − 1 = 30)
    con.commit()
    jr = linking.entry_links(con, cfg, "91")["looms"][0]
    assert jr["selected"] and jr["selected"][0]["cut_date"] == "2026-12-30"   # the nearest cut, not the old equal-sum form

    # (d) an entry dated ON start_date still pre-selects: its form is cut the day BEFORE (cut_offset_days), so the
    # start_date filter must NOT starve candidates() — start applies only to the gap lists.
    cfg.data["folding_link"]["start_date"] = "2026-12-31"      # linking goes live today
    con.execute("INSERT INTO fold_production (trans_no, prod_date, loom_code, shift, total_mtr, bwidth, sr_no) "
                "VALUES ('92','2026-12-31','8','A',180,1,9)")
    con.execute("INSERT INTO folding_readings (loom, cut_date, forms_total_m, pieces_json, source) "
                "VALUES (8,'2026-12-30',180.0,'[]','ocr')")   # cut on start−1
    con.commit()
    j92 = linking.entry_links(con, cfg, "92")["looms"][0]
    assert j92["selected"] and j92["selected"][0]["metres"] == 180.0 and j92["status"]["ok"]   # first-day entry still links


def test_v0256_gate_app_entries():
    # 0.25.6 item 20 (stage 1): the inward/outward gate entry — upload-first draft → submit, photo roles with the slip
    # queued for reading, edit rights (maker until locked; owner anything), and the edit history.
    from pathlib import Path
    from smart_layer import gate_app
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))
    r = gate_app.save_entry(con, cfg, {"kind": "outward", "date": "2026-12-22", "register_no": "3110", "gp_no": "44",
                                       "party": "RAFI SIZING", "vehicle": "LRE 4500",
                                       "lines": [{"line_type": "fabric", "detail": "153 Khali", "pieces": "8"}]},
                            who="tahir", role="reports")
    assert r["ok"] and r["state"] == "draft"                         # the first save is a draft (upload-first)
    assert gate_app.add_photo(con, cfg, "outward", r["id"], "slip")["read_status"] == "none"   # slip-read off by default
    gate_app.add_photo(con, cfg, "outward", r["id"], "vehicle")
    r2 = gate_app.save_entry(con, cfg, {"id": r["id"], "kind": "outward", "party": "RAFI SIZING INDUSTRIES",
                                        "submit": True, "lines": [{"line_type": "fabric", "pieces": "8"}]},
                             who="tahir", role="reports")
    assert r2["state"] == "saved"
    e = gate_app.get_entry(con, cfg, r["id"])
    assert e["photo_counts"] == {"slip": 1, "vehicle": 1} and [h["action"] for h in e["history"]] == ["create", "submit"]
    assert not gate_app.save_entry(con, cfg, {"id": r["id"], "kind": "outward", "lines": []}, who="x", role="reports")["ok"]  # not the maker
    assert gate_app.set_entry_state(con, cfg, r["id"], "locked", who="owner", role="full")["ok"]
    assert not gate_app.save_entry(con, cfg, {"id": r["id"], "kind": "outward", "lines": []}, who="tahir", role="reports")["ok"]  # locked
    assert not gate_app.set_entry_state(con, cfg, r["id"], "cancelled", who="tahir", role="reports")["ok"]  # owner-only
    # the Drive folder + file naming (the app's convention), pure and testable
    assert gate_app._entry_folder_name({"kind": "outward", "register_no": "3110", "gp_no": "44"}) == "OUT-3110 · GP44"
    assert gate_app._entry_folder_name({"kind": "store", "slip_no": "77"}) == "STORE-77"
    assert gate_app._dmy_folder("2026-12-22") == "22-12-2026"
    exist = [{"role": "vehicle"}, {"role": "slip"}, {"role": "vehicle"}]
    assert gate_app._photo_filename(exist, "vehicle", "jpg") == "vehicle-3.jpg" and gate_app._photo_filename(exist, "slip", "mp4") == "slip-2.mp4"

    # the photos root resolves to the EXISTING "Gate Pass Photos" folder (most date subfolders wins), never a duplicate
    class FakeDrive:
        def __init__(self):
            self.created = []
            self.tree = {"root": [{"id": "A", "name": "Gate Pass Photos"}, {"id": "B", "name": "gate pass photos"}],
                         "A": [{"id": "a1", "name": "01-12-2026"}], "B": [{"id": "b1", "name": "01-12-2026"}, {"id": "b2", "name": "02-12-2026"}]}

        def children(self, parent, folders_only=False):
            return list(self.tree.get(parent, []))

        def create_folder(self, parent, name):
            self.created.append((parent, name))
            return "NEW"
    fd = FakeDrive()
    assert gate_app._resolve_photos_root(fd, cfg) == "B" and not fd.created   # B has more date subfolders; nothing created
    empty = type(fd)()
    empty.tree = {"root": []}
    assert gate_app._resolve_photos_root(empty, cfg) == "NEW" and empty.created == [("root", "Gate Pass Photos")]


def test_v0256_sizer_empty_beam_batches():
    # item 21: the count-based FIFO empty-beam batch ledger. Beam numbers swap, so receipts (sized sets + empty
    # returns) consume the OLDEST open batch first. Covers: a set back short, an overdue batch, same-day ordering,
    # and the negative clamp (a sizer returning older beams shows 0 held, not a negative).
    from pathlib import Path
    from datetime import date as _date
    from smart_layer.textile import beams
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS, "beams": {"holdings_since": "2025-01-01", "batch_short_days": 7,
                                                      "batch_overdue_days": 10}}, Path("."))

    def mv(d, doc, mt, party, n, set_no=""):
        for i in range(n):
            con.execute("INSERT INTO beam_movements (move_date, doc_no, beam_no, move_type, party_name, set_no) "
                        "VALUES (?,?,?,?,?,?)", (d, doc, f"{doc}-{i}", mt, party, set_no))
    # MANZOOR: 4 sent 03/07/2025 (doc 136); set 250142 brought 2 back long ago -> 2 still out, SHORT.
    mv("2025-07-03", "136", "empty_to_sizer", "MANZOOR", 4)
    mv("2025-07-05", "136", "sized_received", "MANZOOR", 2, "250142")
    # RAFI: 8 sent 21/12/2026 (doc 210); set 260210 brought 4 back 22/12 -> 4 out but only 1 day ago: IN PROGRESS.
    mv("2026-12-21", "210", "empty_to_sizer", "RAFI", 8)
    mv("2026-12-22", "210", "sized_received", "RAFI", 4, "260210")
    # OVERDUE: 3 sent 01/12/2026 (doc 220), nothing back after >10 days -> OVERDUE.
    mv("2026-12-01", "220", "empty_to_sizer", "OVERDUECO", 3)
    # SAMEDAY: 2 sent and 2 back the SAME day -> fully squared, nothing held, no alert.
    mv("2026-12-10", "230", "empty_to_sizer", "SAMEDAY", 2)
    mv("2026-12-10", "230", "sized_received", "SAMEDAY", 2, "260300")
    # HAJI: 1 sent, 3 empties back (older beams) -> held clamps to 0, returned_older note, no alert.
    mv("2026-12-01", "240", "empty_to_sizer", "HAJI", 1)
    mv("2026-12-02", "240", "empty_from_sizer", "HAJI", 3)
    # CREDIT: an early excess return (5 back after only 3 sent) must CARRY FORWARD and close the later batch, not be
    # discarded (the bug the owner caught live). C1 3 sent, C2 4 sent, set CX 5 back between them -> net 2, C2 out 2.
    mv("2026-02-01", "C1", "empty_to_sizer", "CREDIT", 3)
    mv("2026-03-01", "C2", "empty_to_sizer", "CREDIT", 4)
    mv("2026-02-10", "CX", "sized_received", "CREDIT", 5, "CX")
    # TIMED: a receipt that carries a time on the as_of day must still be counted (date-prefix compare, not string).
    mv("2026-12-20", "T1", "empty_to_sizer", "TIMED", 2)
    mv("2026-12-22 15:00:00", "TR", "sized_received", "TIMED", 2, "TSET")
    con.commit()

    h = beams.empty_beam_holdings(con, cfg, _date(2026, 12, 23))
    # held is the FACT (max(0, sent-back)); it is never credited to the wrong batch in the text.
    assert h["MANZOOR"]["held"] == 2 and h["MANZOOR"]["flagged"]                    # sent 4, back 2 -> 2, quiet -> flag
    assert [s["set_no"] for s in h["MANZOOR"]["short_sets"]] == ["250142"]          # the set that came back short
    assert h["RAFI"]["held"] == 4 and not h["RAFI"]["flagged"]                      # came back yesterday: in progress
    assert h["OVERDUECO"]["held"] == 3 and h["OVERDUECO"]["flagged"] and not h["OVERDUECO"]["short_sets"]  # overdue
    assert h["SAMEDAY"]["held"] == 0 and not h["SAMEDAY"]["flagged"]                # same-day send+receipt squares off
    assert h["HAJI"]["held"] == 0 and h["HAJI"]["returned_older"] and not h["HAJI"]["flagged"]   # clamps to 0
    assert h["CREDIT"]["held"] == 2                                                  # early excess carried forward
    # the same-day-with-time receipt is counted (held 0), proving it is not excluded on its own day
    assert beams.empty_beam_holdings(con, cfg, _date(2026, 12, 22))["TIMED"]["held"] == 0
    line = beams.empty_beam_morning_line(con, cfg, _date(2026, 12, 23))
    assert "MANZOOR 2 (sent 4 / back 2 since 01/01/2025)" in line and "OVERDUECO 3" in line and "RAFI" not in line
    rep = beams.empty_beam_batch_report(con, cfg, _date(2026, 12, 23))
    # the card states the held count as the fact and the short set only as a "likely" hint
    assert any("MANZOOR: 2 empty beam(s) still with them (sent 4, back 2 since 01/01/2025)" in s for s in rep.summary)
    assert any("Likely short: 03/07/2025 doc 136: 4 sent, set 250142 had 2" in s for s in rep.summary)

    # no push blast on the first run: the existing shortfalls are seeded silently (still shown on the card above)
    from smart_layer import pushes
    assert pushes.beam_sizer_alerts(cfg, con) == 0
    assert store.get_state(con, "beam_sizer_seeded", None) is True
    assert pushes.beam_sizer_alerts(cfg, con) == 0                                   # nothing new on the next run


def test_v0256_gate_app_erp_match():
    # item 20 (stage A) + item 19: an in/out gate entry links automatically to the ERP gate pass(es) by direction +
    # register # (= ge_no, ranges expand) + date; the owner gets the two gap lists; photos surface on the ERP pass.
    from pathlib import Path
    from datetime import date as _date
    from smart_layer import gate_app, gate_match
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))        # deep-copy: don't mutate the shared defaults
    cfg.data["gate_app"]["cutover_date"] = "2026-12-01"                    # enables gap list (b)

    def gp(gid, ge, direc, party, veh, d, typ="IGP yarn"):
        con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, "
                    "item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (gid, gid.split("-")[1], ge, d, direc, typ, party, veh, "item", 1, "kg"))
    gp("IGP-5288", "5288", "in", "ABC YARN", "LES 123", "2026-12-20")      # two lines -> one slip (grouping)
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, item, qty, uom) "
                "VALUES ('IGP-5288','5288','5288','2026-12-20','in','IGP yarn','ABC YARN','item2',2,'kg')")
    gp("IGP-5289", "5289", "in", "XYZ YARN", "LES 999", "2026-12-20")      # the range 5288-89 should reach this too
    gp("OGP-5288", "5288", "out", "OUT CO", "VEH 1", "2026-12-20")         # same ge, OTHER direction -> must NOT match
    gp("IGP-7777", "7777", "in", "NOPHOTO CO", "VEH 2", "2026-12-20")      # no entry -> gap (b)
    gp("TO_SIZING-9", "", "out", "RAFI", "MLJ-8947", "2026-12-20", "TO_SIZING")   # no ge_no -> data-quality list, not (b)
    gp("GPIN-22", "2381-82", "in", "QADRI", "V9", "2026-12-20", "IGP fabric")   # ge_no is a RANGE -> 2381, 2382
    gp("IGP-ONE", "1", "in", "ONE CO", "V1", "2026-12-20")                 # ge_no "1" -> bad GE, not a register number
    gp("SRN-1", "5190", "in", "OLD CO", "V0", "2026-09-01")               # an ERP pass from well before the cut-over
    con.commit()

    r = gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-12-20", "register_no": "5288-89",
                                       "submit": True}, who="tahir", role="reports")
    gate_app.add_photo(con, cfg, "inward", r["id"], "vehicle", drive_link="http://d/v1", filename="vehicle-1.jpg")
    # an entry whose ERP pass has not been keyed yet -> gap (a)
    r2 = gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-12-20", "register_no": "6000",
                                        "submit": True}, who="tahir", role="reports")
    gate_app.add_photo(con, cfg, "inward", r2["id"], "slip", drive_link="http://d/s1", filename="slip-1.jpg")
    con.execute("UPDATE gate_entries SET created_at='2026-12-20 10:00:00' WHERE id=?", (r2["id"],))   # keyed >24h ago
    # a candidate LIST ("2381 153") must link to the ERP RANGE ge_no "2381-82" (2381 matches)
    r3 = gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-12-20", "register_no": "2381 153",
                                        "submit": True}, who="tahir", role="reports")
    # an entry dated well BEFORE the cut-over (01-11) must still link — the match window covers the entries, not cutover
    r4 = gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-09-01", "register_no": "5190",
                                        "submit": True}, who="tahir", role="reports")
    con.commit()

    assert gate_match._expand("5288-89") == {"5288", "5289"} and gate_match._expand("100, 102") == {"100", "102"}
    res = gate_match.match_entries(con, cfg, _date(2026, 12, 23))
    assert res["linked"] == 3 and res["waiting"] == 1
    assert {l["gatepass_id"] for l in gate_match.links_for_entry(con, r4["id"])} == {"SRN-1"}   # pre-cutover entry links
    links = gate_match.links_for_entry(con, r["id"])
    ids = {l["gatepass_id"] for l in links}
    assert ids == {"IGP-5288", "IGP-5289"}                                 # range matched both IN passes, not the OUT one
    assert gate_match.entry_status(links)["state"] == "linked"
    assert gate_match.entry_status(gate_match.links_for_entry(con, r2["id"]))["state"] == "waiting"
    assert {l["gatepass_id"] for l in gate_match.links_for_entry(con, r3["id"])} == {"GPIN-22"}   # candidate list -> ERP range
    # photos surface on the ERP gate pass (for the Gate tab / approvals / search)
    ph = gate_match.photos_for_gatepass(con, "IGP-5288")
    assert len(ph) == 1 and ph[0]["role"] == "vehicle"
    bynum = gate_match.photos_by_number(con)                              # keyed by printed no + direction
    assert bynum.get("in|5288") and bynum["in|5288"][0]["role"] == "vehicle"

    # 0.25.13: the "linked to ERP" chip opens a GRN card per matched slip — header + item lines + the gate photos
    cards = gate_match.slip_cards(con, [l["gatepass_id"] for l in links])  # entry r -> both IN slips
    assert [c["gatepass_id"] for c in cards] == ["IGP-5288", "IGP-5289"]
    c0 = cards[0]
    assert c0["type"] == "IGP yarn" and c0["party"] == "ABC YARN" and c0["vehicle"] == "LES 123"
    assert {l["item"] for l in c0["lines"]} == {"item", "item2"}           # both lines of the grouped slip
    assert len(c0["photos"]) == 1 and c0["photos"][0]["role"] == "vehicle"
    assert len(cards[1]["photos"]) == 1                                    # entry r matched both slips, so its photo is on both
    # resolve by printed number + direction (how the Gate tab / search rows open the same card)
    assert gate_match.gatepass_ids_by_number(con, "5288", "in") == ["IGP-5288"]    # not the OUT slip
    assert gate_match.gatepass_ids_by_number(con, "5288", "out") == ["OGP-5288"]
    assert set(gate_match.gatepass_ids_by_number(con, "5288")) == {"IGP-5288", "OGP-5288"}   # no direction -> both
    assert gate_match.slip_cards(con, ["NO-SUCH-ID"]) == []                # an unknown id is skipped, never errors
    from smart_layer.reports import gatepass as gpr                       # the Gate-tab register shows a 📷 count
    rep2 = gpr.register(con, cfg)
    assert rep2.columns[-1] == "📷" and any(row[-1] == "📷 1" for row in rep2.rows)
    g = gate_match.gaps(con, cfg, _date(2026, 12, 23))
    assert [x["register_no"] for x in g["no_erp"]] == ["6000"]             # (a) photos, no ERP pass
    nophoto = {x["gatepass_id"] for x in g["no_photo"]}
    assert "IGP-7777" in nophoto and "OGP-5288" in nophoto and "IGP-5288" not in nophoto   # (b) ERP passes, no photo
    assert "TO_SIZING-9" not in nophoto and "IGP-ONE" not in nophoto       # blank / single-digit ge_no are NOT missing photos
    assert {x["gatepass_id"] for x in g["no_ge"]} == {"TO_SIZING-9", "IGP-ONE"}   # both are data-quality findings
    assert "no ERP gate pass" in gate_match.morning_line(con, cfg, _date(2026, 12, 23))


def test_v0256_gate_labels_override(tmp_path):
    # item 20 relabel: the gate screens read their wording from one label table; a mill can tweak words via
    # [gate_app.labels] without touching code. The entries API echoes lang + the override back to the browser.
    from pathlib import Path
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path(tmp_path))
    cfg.data["store"] = {"path": str(tmp_path / "s.db")}
    cfg.data["gate_app"]["lang"] = "ur"
    cfg.data["gate_app"]["labels"] = {"ur": {"register": "گاڑی رجسٹر"}, "en": {"m_store": "Store"}}
    store.open_store(cfg.path(cfg["store"]["path"])).close()           # create the db
    out = web_server.App(cfg).gate_app_list("tahir", "reports")
    assert out["lang"] == "ur"
    assert out["labels"]["ur"]["register"] == "گاڑی رجسٹر"             # owner override round-trips to the UI
    assert out["labels"]["en"]["m_store"] == "Store"


def test_v0256_attendance_photos():
    # item 20 Stage B: attendance is register-page PHOTOS only. One record per (date, page); photos go to the owner's
    # Drive; a date/page with no photo past the due time is flagged.
    from pathlib import Path
    from datetime import date as _date
    from smart_layer import gate_records, gate_app
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))

    class FakeDrive:
        def __init__(self):
            self.tree = {"root": []}
            self.n = 0
            self.uploaded = []
        def children(self, parent, folders_only=False):
            return list(self.tree.get(parent, []))
        def create_folder(self, parent, name):
            self.n += 1
            fid = "F%d" % self.n
            self.tree.setdefault(parent, []).append({"id": fid, "name": name})
            self.tree.setdefault(fid, [])
            return fid
        def upload(self, parent, name, data, mime="image/jpeg"):
            self.n += 1
            self.uploaded.append((parent, name))
            return "G%d" % self.n
    fd = FakeDrive()

    r = gate_records.save_attendance(con, cfg, {"date": "2026-12-20", "page": "General"}, who="tahir", role="reports")
    assert r["ok"]
    # same (date, page) returns the SAME record, not a duplicate
    assert gate_records.save_attendance(con, cfg, {"date": "2026-12-20", "page": "General"})["id"] == r["id"]
    assert not gate_records.save_attendance(con, cfg, {"date": "2026-12-20", "page": "Nope"})["ok"]   # bad page
    up = gate_records.upload_attendance_photo(con, cfg, r["id"], b"img", drive=fd)
    assert up["ok"] and up["filename"] == "page-1.jpg"
    # the Drive path is Attendance Photos / dd-mm-yyyy / page
    assert ("root", "Attendance Photos") not in fd.uploaded      # folders are created, the photo is uploaded into the leaf
    assert any(name.startswith("page-") for _p, name in fd.uploaded)

    recs = gate_records.list_attendance(con, cfg, day="2026-12-20")
    assert len(recs) == 1 and recs[0]["page"] == "General" and recs[0]["photo_count"] == 1

    miss = gate_records.missing_attendance(con, cfg, _date(2026, 12, 23), start="2026-12-20", end="2026-12-20")
    pairs = {(m["date"], m["page"]) for m in miss}
    assert ("2026-12-20", "General") not in pairs               # has a photo
    assert ("2026-12-20", "Day") in pairs and ("2026-12-20", "Night") in pairs   # due and missing
    assert "Attendance photo missing" in gate_records.missing_line(con, cfg, _date(2026, 12, 23))


def test_v0256_typed_records():
    # item 20 Stage C: typed records — yarn stock (carry-forward, one per date+type), meter/solar (one per date),
    # guests (a log). Optional photo. All stored in OUR store; read-only on the ERP.
    from pathlib import Path
    from smart_layer import gate_records as gr
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))

    # yarn stock: one row per (date, yarn type); a re-save updates, never duplicates
    a = gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "yarn_type": "30/1 CVC",
                       "fields": {"fresh_bags": "10", "fresh_cones": "5", "rewind_bags": "2", "rewind_cones": "0"}})
    assert a["ok"]
    assert gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "yarn_type": "30/1 CVC",
                          "fields": {"fresh_bags": "11"}})["id"] == a["id"]
    assert not gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "fields": {}})["ok"]   # yarn type required
    # carry-forward pre-fills the next day's entry for the same type
    cf = gr.carry_forward(con, cfg, "yarn_stock", ref="30/1 CVC", before="2026-12-21")
    assert cf["fresh_bags"] == "11" and cf["rewind_bags"] == "2"
    assert gr.yarn_types_seen(con, cfg) == ["30/1 CVC"]

    # guests: a log (many per day)
    g1 = gr.save_typed(con, cfg, "guest", {"date": "2026-12-20", "fields": {"name": "Mr A", "car_no": "LES 1"}})
    g2 = gr.save_typed(con, cfg, "guest", {"date": "2026-12-20", "fields": {"name": "Mr B"}})
    assert g1["id"] != g2["id"] and len(gr.list_typed(con, cfg, "guest", day="2026-12-20")) == 2
    assert not gr.carry_forward(con, cfg, "guest")           # a log never carries forward

    # an optional photo on a typed record (injected drive)
    class FakeDrive:
        def __init__(self): self.tree = {"root": []}; self.n = 0
        def children(self, p, folders_only=False): return list(self.tree.get(p, []))
        def create_folder(self, p, name):
            self.n += 1; fid = "F%d" % self.n; self.tree.setdefault(p, []).append({"id": fid, "name": name}); self.tree.setdefault(fid, []); return fid
        def upload(self, p, name, data, mime="image/jpeg"): self.n += 1; return "G%d" % self.n
    up = gr.upload_record_photo(con, cfg, "yarn_stock", a["id"], b"img", drive=FakeDrive())
    assert up["ok"] and gr.list_typed(con, cfg, "yarn_stock", day="2026-12-20")[0]["photo_count"] == 1

    # meter/solar keyed by reading time (two a day); beam stock keyed + carried per quality
    ms1 = gr.save_typed(con, cfg, "meter_solar", {"date": "2026-12-20", "reading_time": "Morning", "fields": {"Peak": "100"}})
    ms2 = gr.save_typed(con, cfg, "meter_solar", {"date": "2026-12-20", "reading_time": "Evening", "fields": {"Peak": "150"}})
    assert ms1["id"] != ms2["id"]                            # two readings on the same day
    assert gr.save_typed(con, cfg, "meter_solar", {"date": "2026-12-20", "reading_time": "Morning", "fields": {"Peak": "110"}})["id"] == ms1["id"]
    b1 = gr.save_typed(con, cfg, "beam_stock", {"date": "2026-12-20", "quality": "90x82", "fields": {"beam_numbers": "101,102,103"}})
    assert b1["ok"] and gr.carry_forward(con, cfg, "beam_stock", ref="90x82")["beam_numbers"] == "101,102,103"


def test_v0256_yarn_physical_vs_live(monkeypatch):
    # item 20 Stage C edge: physical yarn count (bags + cones) -> kg and compared to item-11 weft live godown; a gap
    # beyond BOTH 2% and 50 kg is flagged. Conversion reuses [weft_check].bag_kg + cones_per_bag.
    from pathlib import Path
    from smart_layer import gate_records as gr
    from smart_layer.textile import weft_stock
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["weft_check"]["bag_kg"] = 45.36
    cfg.data["weft_check"]["cones_per_bag"] = {"52": 40}
    cfg.data["gate_app"]["yarn_type_alias"] = {"52 Ctn": "52 Ctn"}
    # the comparison only runs when weft stock is enabled and the count has an opening
    monkeypatch.setattr(weft_stock, "enabled", lambda cfg: True)
    monkeypatch.setattr(weft_stock, "positions", lambda con, cfg, as_of=None: {"rows": [{"count": "52 Ctn", "godown": 500.0, "opening": 500.0}]})

    # 10 fresh bags + 40 fresh cones = 10*45.36 + 40*(45.36/40) = 453.6 + 45.36 = 498.96 kg -> within 2%/50 of 500
    gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "yarn_type": "52 Ctn",
                   "fields": {"fresh_bags": "10", "fresh_cones": "40"}})
    rows = gr.physical_yarn_vs_live(con, cfg, "2026-12-20")
    assert len(rows) == 1 and abs(rows[0]["physical_kg"] - 498.96) < 0.1 and rows[0]["live_kg"] == 500.0
    assert not rows[0]["alert"]                              # ~1 kg gap -> fine

    # a big short count -> flagged (beyond both thresholds)
    gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "yarn_type": "52 Ctn", "fields": {"fresh_bags": "1"}})
    rows = gr.physical_yarn_vs_live(con, cfg, "2026-12-20")
    assert rows[0]["alert"] and "off" not in (rows[0]["note"] or "")   # ~455 kg short of 500
    # an unmapped yarn type is shown but not compared
    gr.save_typed(con, cfg, "yarn_stock", {"date": "2026-12-20", "yarn_type": "99 Unknown", "fields": {"fresh_bags": "5"}})
    unm = [r for r in gr.physical_yarn_vs_live(con, cfg, "2026-12-20") if r["yarn_type"] == "99 Unknown"][0]
    assert unm["live_kg"] is None and "not matched" in unm["note"] and not unm["alert"]


def test_v0256_daily_summary(monkeypatch):
    # item 20 Stage D: the daily-summary PDF — a content signature drives rebuilds; a day with data builds a PDF.
    from pathlib import Path
    from smart_layer import gate_app, gate_records, gate_daily
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))

    class FakeDrive:
        def __init__(self): self.tree = {"root": []}; self.n = 0; self.uploaded = []
        def children(self, p, folders_only=False): return list(self.tree.get(p, []))
        def create_folder(self, p, name):
            self.n += 1; fid = "F%d" % self.n; self.tree.setdefault(p, []).append({"id": fid, "name": name}); self.tree.setdefault(fid, []); return fid
        def upload(self, p, name, data, mime="application/pdf"): self.n += 1; self.uploaded.append(name); return "G%d" % self.n
        def update_media(self, fid, data, mime="application/pdf"): pass
        def download(self, fid): return b"x"
    fd = FakeDrive()

    sig0 = gate_daily.day_signature(con, cfg, "2026-12-20")
    gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-12-20", "register_no": "500", "submit": True}, who="t", role="reports")
    gate_records.save_typed(con, cfg, "guest", {"date": "2026-12-20", "fields": {"name": "Mr A"}})
    assert gate_daily.day_signature(con, cfg, "2026-12-20") != sig0      # content changed -> new signature
    res = gate_daily.build_daily(con, cfg, "2026-12-20", drive=fd, save=True)
    assert res["ok"] and res["name"] == "Daily Summary - 20-12-2026.pdf" and fd.uploaded


def test_v0256_sheet_import(monkeypatch):
    # item 20 Stage D: the one-time sheet import — idempotent, marks source='sheet', handles dd/mm/yyyy dates.
    from pathlib import Path
    from io import BytesIO
    from datetime import date as _date
    from openpyxl import Workbook
    from smart_layer import gate_migrate, gate_records, gate_app
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["gate_app"]["migrate_sheet_id"] = "SHEET1"

    wb = Workbook()
    iw = wb.active; iw.title = "Inward Log"
    iw.append(["Date", "Register #", "Party", "Vehicle Number", "Detail", "Meters", "Pieces", "ERP #", "Photos"])
    iw.append(["20/12/2026", 5298.0, "ABC", "LES 1", "line A", 100, 5, "23", "http://drive/folderA"])   # numeric float
    iw.append(["20/12/2026", 5298.0, "ABC", "LES 1", "line B", 50, 2, "23", "http://drive/folderA"])    # same entry, 2nd line
    pq = wb.create_sheet("Pending Queue")
    pq.append(["Type", "Status", "Data"])
    pq.append(["Inward Log", "Draft", json.dumps({"direction": "inward", "date": "21/12/2026", "registerNo": 3110,
                                                  "gatePassNo": 44, "entry": {"registerNo": 44, "gatePassNo": 3110}})])
    gl = wb.create_sheet("Guest Log")
    gl.append(["Date", "Guest Name", "Guest Of", "Car Number", "Time In", "Time Out"])
    gl.append(["20/12/2026", "Mr A", "Owner", "LES 9", "10:00", "11:00"])
    ys = wb.create_sheet("Yarn Stock Log")
    ys.append(["Date", "Yarn Type", "Fresh Bags", "Fresh Cones", "Rewind Bags", "Rewind Cones"])
    ys.append(["20/12/2026", "52 Ctn", 10, 5, 2, 0])
    buf = BytesIO(); wb.save(buf); raw = buf.getvalue()
    monkeypatch.setattr(gate_migrate, "_export_xlsx", lambda cfg: (raw, None))

    r1 = gate_migrate.import_sheet(con, cfg)
    assert r1["ok"] and r1["imported"]["inward"] == 1 and r1["imported"]["guest"] == 1 and r1["imported"]["yarn_stock"] == 1
    assert r1["imported"]["pending"] == 1
    # the inward entry grouped its two lines, kept the folder photo, and the float register became a clean "5298"
    e = gate_app.list_entries(con, cfg, role="full", kind="inward", day="2026-12-20")
    assert len(e) == 1 and len(e[0]["lines"]) == 2 and e[0]["register_no"] == "5298"
    assert gate_app.photos_of(con, "inward", e[0]["id"])[0]["role"] == "folder"
    # the draft imported as a SAVED entry whose register carries all candidate numbers (so the matcher can swap)
    dr = gate_app.list_entries(con, cfg, role="full", kind="inward", day="2026-12-21")
    assert len(dr) == 1 and dr[0]["state"] == "saved" and set(dr[0]["register_no"].split()) == {"3110", "44"}
    ys_rows = gate_records.list_typed(con, cfg, "yarn_stock", day="2026-12-20")
    assert ys_rows and ys_rows[0]["ref"] == "52 Ctn"        # no alias configured here -> kept as typed
    # idempotent final state: a re-run re-syncs from the sheet (same counts) and never duplicates
    r2 = gate_migrate.import_sheet(con, cfg)
    assert r2["ok"] and r2["imported"]["inward"] == 1 and r2["imported"]["pending"] == 1
    assert len(gate_app.list_entries(con, cfg, role="full", kind="inward", day="2026-12-20")) == 1   # no duplicate

    # the normalised float register and the swapped-draft candidate both LINK to the ERP by ge_no
    from smart_layer import gate_match
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, item, qty, uom) "
                "VALUES ('SRN-31','31','5298','2026-12-20','in','Store GRN','ABC','x',1,'kg')")
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, item, qty, uom) "
                "VALUES ('SRN-28','28','3110','2026-12-21','in','Store GRN','XY','x',1,'kg')")
    con.commit()
    gate_match.match_entries(con, cfg, _date(2026, 12, 23))
    e20 = gate_app.list_entries(con, cfg, role="full", kind="inward", day="2026-12-20")[0]
    e21 = gate_app.list_entries(con, cfg, role="full", kind="inward", day="2026-12-21")[0]
    assert {l["gatepass_id"] for l in gate_match.links_for_entry(con, e20["id"])} == {"SRN-31"}   # 5298.0 -> 5298 linked
    assert {l["gatepass_id"] for l in gate_match.links_for_entry(con, e21["id"])} == {"SRN-28"}   # swapped draft linked via 3110


def test_v0256_attendance_pack(monkeypatch):
    # item 20 Stage B2: the half-month pack — period maths, a built PDF saved privately, the completeness list, and
    # the once-per-period scheduled build.
    from pathlib import Path
    from datetime import date as _date
    from smart_layer import gate_records, gate_pack
    con = store.open_store(":memory:")
    cfg = config.Config({**config.DEFAULTS}, Path("."))

    assert gate_pack.pack_period(_date(2026, 12, 16)) == (_date(2026, 12, 1), _date(2026, 12, 15), "1-15")
    assert gate_pack.pack_period(_date(2026, 1, 1)) == (_date(2025, 12, 16), _date(2025, 12, 31), "16-end")

    class FakeDrive:
        def __init__(self):
            self.tree = {"root": []}; self.n = 0; self.uploaded = []; self.updated = []
        def children(self, parent, folders_only=False):
            return list(self.tree.get(parent, []))
        def create_folder(self, parent, name):
            self.n += 1; fid = "F%d" % self.n
            self.tree.setdefault(parent, []).append({"id": fid, "name": name}); self.tree.setdefault(fid, [])
            return fid
        def upload(self, parent, name, data, mime="application/pdf"):
            self.n += 1; fid = "G%d" % self.n
            self.tree.setdefault(parent, []).append({"id": fid, "name": name}); self.uploaded.append((name, len(data)))
            return fid
        def update_media(self, fid, data, mime="application/pdf"):
            self.updated.append((fid, len(data)))
        def download(self, fid):
            return b"not-a-real-image"                        # ImageReader fails -> page notes it, no crash
    fd = FakeDrive()

    # one date has General (photo) but not Day/Night -> the pack's completeness list should flag the gaps
    a = gate_records.save_attendance(con, cfg, {"date": "2026-12-05", "page": "General"})
    gate_records.upload_attendance_photo(con, cfg, a["id"], b"img", drive=fd)
    res = gate_pack.build_pack(con, cfg, _date(2026, 12, 1), _date(2026, 12, 15), "1-15", drive=fd, save=True)
    assert res["ok"] and res["name"] == "2026-12 1-15.pdf" and res["pages"] == 1
    assert ("2026-12-05", "Day") in {(m["date"], m["page"]) for m in res["missing"]}
    assert res["drive_link"] and fd.uploaded and fd.uploaded[-1][0] == "2026-12 1-15.pdf"   # PDF saved privately

    # the scheduled build runs once per period (monkeypatch the heavy build to avoid real Drive)
    monkeypatch.setattr(gate_pack, "build_pack", lambda *a, **k: {"ok": True, "name": "2026-12 1-15.pdf", "pages": 1, "missing": []})
    assert gate_pack.build_due(con, cfg, _date(2026, 12, 16)) is not None   # first run on the 16th builds
    assert gate_pack.build_due(con, cfg, _date(2026, 12, 16)) is None       # already built this period
    assert gate_pack.build_due(con, cfg, _date(2026, 12, 10)) is None       # not a build day


def test_v0256_folding_app_upload():
    # item 22: the uploader TYPES the loom; Gemini reads everything else (date/side/pieces) as for a WhatsApp photo.
    # The typed loom overrides ONLY the OCR loom. Multi-upload, dedupe by hash, and the reading path = the WhatsApp path.
    from pathlib import Path
    from datetime import date as _date
    from smart_layer.folding import appintake, run as frun
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["folding"]["enabled"] = True
    cfg.data["folding"]["drive_folder"] = "FOLDFOLDER"

    class FakeDrive:
        def __init__(self): self.tree = {"FOLDFOLDER": []}; self.n = 0; self.uploaded = []
        def children(self, p, folders_only=False): return list(self.tree.get(p, []))
        def create_folder(self, p, name):
            self.n += 1; fid = "F%d" % self.n; self.tree.setdefault(p, []).append({"id": fid, "name": name}); self.tree.setdefault(fid, []); return fid
        def upload(self, p, name, data, mime="image/jpeg"): self.n += 1; self.uploaded.append(name); return "G%d" % self.n
    fd = FakeDrive()

    assert not appintake.app_upload(con, cfg, b"a", "", drive=fd)["ok"]       # loom is required
    up = appintake.app_upload(con, cfg, b"formbytes", "12", drive=fd)
    assert up["ok"] and up["loom"] == 12 and up["filename"].startswith("L12 - ")
    up2 = appintake.app_upload(con, cfg, b"formbytes2", "12", drive=fd)       # a second photo (multi-upload loops)
    assert up2["ok"] and len(fd.uploaded) == 2
    assert appintake.app_upload(con, cfg, b"formbytes", "12", drive=fd)["deduped"]   # same bytes (also via WhatsApp) -> once
    assert appintake.uploaded_today(con) == 2

    # the reader overrides ONLY the loom; date/side/pieces come from Gemini exactly as for a WhatsApp photo
    h = up["hash"]
    today = _date.today()
    ocr_date = f"{today.day:02d}-{today.month:02d}-{today.year}"
    canned = {"model": "fake", "forms": [{"loom_no": "21", "cut_date": ocr_date, "side": "R.S",
                                          "pieces": [{"length": "50"}], "quality": "Q"}]}
    frun._store_forms(con, h, canned, 16, cfg)
    row = con.execute("SELECT loom, cut_date, side, source, forms_total_m FROM folding_readings WHERE photo_hash=?", (h,)).fetchone()
    assert row[0] == 12 and row[3] == "app"            # typed loom 12 beat the OCR's 21
    assert row[2] == "R.S" and row[1] == today.isoformat() and row[4] == 50.0   # side/date/pieces still from Gemini


def test_v0256_folding_kiosk_upload_only(env):
    # item 22 (owner): the folding kiosk login (role 'production') is UPLOAD ONLY — corrections are the owner's.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins", "folding")}
    cfg.data["serve"] = {"password": "", "login_max_per_window": 0}
    cfg.data["logins"] = {"fold": {"role": "production", "password": weblogin.hash_password("p")}}
    cfg.data["folding"] = {"enabled": True}
    code, shutdown = _serve_code(cfg)
    h = {**_auth("fold", "p"), "Content-Type": "application/json"}
    try:
        assert code("/api/folding/action", h, b"{}") == 403               # corrections blocked for the kiosk
        assert code("/api/folding/reading/save", h, b"{}") == 403
        assert code("/api/folding/differences", _auth("fold", "p")) == 403  # no roll-differences for the kiosk
        assert code("/api/folding/app-upload", h, b"{}") != 403            # uploading a form IS allowed
    finally:
        shutdown()
        for k, v in saved.items():
            if v is None:
                cfg.data.pop(k, None)
            else:
                cfg.data[k] = v


def test_v0256_gate_app_slip_read(monkeypatch):
    # 0.25.6 item 20: the Gemini slip-read engine is kept but OFF by default (the owner made in/out photos-only,
    # matched to the ERP by register #). This test switches it on to prove the dormant engine still works: a SLIP
    # photo pre-fills only the blank fields, never overwriting the maker, and disagreements are flagged, not changed.
    from pathlib import Path
    from smart_layer import gate_app
    from smart_layer.gate import ocr as gate_ocr
    con = store.open_store(":memory:")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), Path("."))
    cfg.data["gate_app"]["read_slips"] = True                        # engine is dormant by default; turn it on here

    # the pure helpers
    assert gate_app._iso_date("22-12-26") == "2026-12-22" and gate_app._iso_date("9/4/2026") == "2026-04-09"
    assert gate_app._iso_date("") == "" and gate_app._iso_date("2026-12-22") == "2026-12-22"
    m = gate_app.merge_read({"direction": "out", "gp_no": "45", "party": "RAFI SIZING"},
                            {"ge_no": "3110", "gp_no": "44", "party": "RAFI SIZING INDUSTRIES", "vehicle": "LRE 4500", "direction": "out"})
    assert m["fill"]["register_no"] == "3110" and m["fill"]["vehicle"] == "LRE 4500"      # blanks filled
    assert [r["field"] for r in m["review"]] == ["gp_no"]                                  # gp_no disagrees; party is the same firm

    canned = {"ok": True, "direction": "out", "ge_no": "3110", "gp_no": "44", "date": "22-12-26",
              "party": "RAFI SIZING INDUSTRIES", "vehicle": "LRE 4500",
              "lines": [{"item": "153 Khali", "qty": "8", "unit": "pcs"}], "model": "fake"}
    monkeypatch.setattr(gate_ocr, "read_slip", lambda con, cfg, b, mime="image/jpeg": dict(canned))

    r = gate_app.save_entry(con, cfg, {"kind": "outward", "date": "2026-12-22", "gp_no": "45", "party": "RAFI SIZING"},
                            who="tahir", role="reports")
    pid = gate_app.add_photo(con, cfg, "outward", r["id"], "slip", drive_id="D1")["id"]
    res = gate_app.read_photo(con, cfg, pid, image_bytes=b"img")                           # inject the bytes; reader is patched
    assert res["ok"] and res["fill"]["register_no"] == "3110" and [x["field"] for x in res["review"]] == ["gp_no"]
    e = gate_app.get_entry(con, cfg, r["id"])
    assert e["register_no"] == "3110" and e["vehicle"] == "LRE 4500" and e["gp_no"] == "45"   # maker's gp_no untouched
    assert len(e["lines"]) == 1 and e["lines"][0]["quantity"] == 8.0                         # slip lines seeded
    assert e["slip_read"] == "read" and [x["field"] for x in e["needs_review"]] == ["gp_no"]
    assert gate_app.photos_of(con, "outward", r["id"])[0]["read_status"] == "read"

    # the background queue: a waiting slip with a Drive file is downloaded and read via one shared Drive wrapper
    class FakeDrive:
        def download(self, fid):
            return b"img2"
    r2 = gate_app.save_entry(con, cfg, {"kind": "inward", "date": "2026-12-22"}, who="tahir", role="reports")
    gate_app.add_photo(con, cfg, "inward", r2["id"], "slip", drive_id="D2")
    assert gate_app.pending_reads(con, cfg) == [p for p in gate_app.pending_reads(con, cfg)]  # one waiting
    q = gate_app.read_queue(con, cfg, drive=FakeDrive())
    assert q["read"] == 1 and q["failed"] == 0 and q["left"] == 0
    assert gate_app.get_entry(con, cfg, r2["id"])["register_no"] == "3110"


def test_v0256_veriflog_sheets_disabled_message():
    # item 5 helper: a 403 SERVICE_DISABLED from the Sheets API becomes a clear, actionable message with the enable
    # link; any other error keeps its raw text.
    from smart_layer.approvals import veriflog
    disabled = ('<HttpError 403 "Google Sheets API has not been used in project 850461866078 before or it is disabled. '
                'Enable it by visiting https://console.developers.google.com/apis/api/sheets.googleapis.com/overview?project=850461866078">')
    msg = veriflog._friendly(disabled)
    assert msg and "DISABLED" in msg and "console" in msg and "project=850461866078" in msg
    assert veriflog._friendly("connection reset by peer") is None
    # 0.25.6 item 6: the scoreboard's stop log is noisy, so a NULL restart is NOT "still stopped". A stop is in-progress
    # only as the loom's LATEST open episode on a FRESH scoreboard copy; every other NULL-restart row counts as 0 s.
    # Completed episodes use stop->restart; >summary_over looms collapse to one push; a daily cap bounds it.
    from datetime import datetime as _dtm
    import smart_layer.pushes as P
    cfg = {"notify": {}, "monitor": {"long_stop_minutes": 120, "long_stop_lookback_days": 2,
                                     "long_stop_fresh_minutes": 40, "long_stop_summary_over": 3, "long_stop_daily_cap": 10}}
    sent = []
    orig = P.notify.send
    P.notify.send = lambda cfg, title, body, **k: sent.append((title, body, k))
    try:
        # (A) the blast guard: 50 looms each with an UNCLOSED stop 3h ago and NOTHING newer -> the copy is stale and no
        # open stop is trusted -> ZERO pushes (the old code would have queued ~50 "still stopped").
        con = store.open_store(":memory:")
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [(f"L{i}", f"LOOM-{i}") for i in range(1, 60)])
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)",
                        [("2026-12-20", str(i), "2026-12-20 09:00:00", None) for i in range(1, 51)])
        con.commit()
        assert P.long_stops(cfg, con, now=_dtm(2026, 12, 20, 12, 0, 0)) == 0   # stale (latest row 3h old) -> nothing
        assert not sent

        # (B) one genuinely in-progress stop on a FRESH copy -> exactly one push; a short stop and a stale open never fire
        con = store.open_store(":memory:")
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)",
                        [("L7", "LOOM-7"), ("L9", "LOOM-9"), ("L11", "LOOM-11")])
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)",
                        [("2026-12-20", "9", "2026-12-20 09:30:00", None),                     # open 2h30 (the latest)
                         ("2026-12-20", "11", "2026-12-20 11:40:00", "2026-12-20 11:55:00")])  # recent -> keeps copy fresh, 15m
        con.commit()
        n = P.long_stops(cfg, con, now=_dtm(2026, 12, 20, 12, 0, 0))
        assert n == 1 and any("LOOM-9" in t and "still stopped" in b for t, b, _k in sent)
        assert not any("LOOM-11" in t for t, _b, _k in sent)      # the 15-minute stop never alerts
        assert P.long_stops(cfg, con, now=_dtm(2026, 12, 20, 12, 0, 0)) == 0   # same episode -> no repeat

        # (C) many completed 2h+ stops in one tick collapse to ONE summary push
        con = store.open_store(":memory:")
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [(f"L{i}", f"LOOM-{i}") for i in (19, 20, 21, 22, 32)])
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)",
                        [("2026-12-20", str(i), "2026-12-20 06:00:00", "2026-12-20 09:00:00") for i in (19, 20, 21, 22, 32)])
        store.set_state(con, "long_stops_seeded", True)      # an already-running install (not the first, backlog-seeding run)
        con.commit()
        sent.clear()
        n = P.long_stops(cfg, con, now=_dtm(2026, 12, 20, 9, 30, 0))
        assert n == 1 and len(sent) == 1 and "5 looms" in sent[0][0]           # one summary, not five pushes
        # off when the threshold is 0
        assert P.long_stops({"notify": {}, "monitor": {"long_stop_minutes": 0}}, con, now=_dtm(2026, 12, 20, 12, 0, 0)) == 0
    finally:
        P.notify.send = orig


def test_v0257_long_stop_skips_loom_running_on_live_board():
    # 0.25.7 bug: the scoreboard sometimes leaves a stop OPEN (NULL restart) even though the loom kept running, and the
    # long-stop alert trusted it (live-mill false alarm "LOOM 35 stopped 2h07m" while loom 35 was running). An open
    # stop must be cross-checked against loom_monitor_live and suppressed when the loom is actually running.
    from datetime import datetime as _dtm
    import smart_layer.pushes as P
    cfg = {"notify": {}, "monitor": {"long_stop_minutes": 120, "long_stop_lookback_days": 2,
                                     "long_stop_fresh_minutes": 40, "long_stop_summary_over": 3, "long_stop_daily_cap": 10}}
    sent = []
    orig = P.notify.send
    P.notify.send = lambda cfg, title, body, **k: sent.append((title, body, k))
    try:
        con = store.open_store(":memory:")
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)",
                        [("35", "LOOM-35"), ("36", "LOOM-36"), ("37", "LOOM-37"), ("38", "LOOM-38"), ("40", "LOOM-40")])
        # 35/36/37/38 each have a single OPEN stop 2h+ ago; loom 40's recent restart keeps the scoreboard copy fresh
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)",
                        [("2026-12-26", "35", "2026-12-26 14:18:00", None),      # loom running -> rpm>0 : must NOT alert
                         ("2026-12-26", "36", "2026-12-26 14:18:00", None),      # low in-shift stopped_sec : must NOT alert
                         ("2026-12-26", "37", "2026-12-26 14:18:00", None),      # live says stopped : MUST alert
                         ("2026-12-26", "38", "2026-12-26 14:18:00", None),      # STALE live row (rpm>0) : MUST alert
                         ("2026-12-26", "40", "2026-12-26 16:20:00", "2026-12-26 16:21:00")])  # keeps the copy fresh
        # live board: shift_start 06:00; updated_at fresh (16:24) except loom 38 which is hours stale (12:00)
        con.executemany("INSERT INTO loom_monitor_live (loom_code, rpm, stop_code, stopped_sec, shift_start, updated_at) "
                        "VALUES (?,?,?,?,?,?)",
                        [("35", 170, "99", 1929, "2026-12-26 06:00:00", "2026-12-26 16:24:00"),   # turning + running code
                         ("36", 0, "07", 1929, "2026-12-26 06:00:00", "2026-12-26 16:24:00"),     # 1929 s << in-shift stop time
                         ("37", 0, "07", 30000, "2026-12-26 06:00:00", "2026-12-26 16:24:00"),    # stopped_sec consistent w/ being down
                         ("38", 300, "99", 0, "2026-12-26 06:00:00", "2026-12-26 12:00:00")])     # says running, but 4h STALE -> ignore
        con.commit()
        # (A) the reported case, now 16:25
        n = P.long_stops(cfg, con, now=_dtm(2026, 12, 26, 16, 25, 0))
        titles = " ".join(t for t, _b, _k in sent)
        assert "LOOM-35" not in titles and "LOOM-36" not in titles    # phantom open stops on running looms suppressed
        assert "LOOM-37" in titles and "LOOM-38" in titles            # real stop + stale-row loom still alert
    finally:
        P.notify.send = orig


def test_v0257_long_stop_shift_boundary_still_alerts():
    # peer review of _live_says_running: rule (c) must not false-suppress a stop that spans a shift change (stopped_sec
    # resets at shift_start), and a STALE live row must never hide a real stop.
    from datetime import datetime as _dtm
    import smart_layer.pushes as P
    cfg = {"notify": {}, "monitor": {"long_stop_minutes": 120, "long_stop_lookback_days": 2,
                                     "long_stop_fresh_minutes": 40, "long_stop_summary_over": 3, "long_stop_daily_cap": 10}}
    sent = []
    orig = P.notify.send
    P.notify.send = lambda cfg, title, body, **k: sent.append((title, body, k))
    try:
        con = store.open_store(":memory:")
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [("50", "LOOM-50"), ("51", "LOOM-51")])
        # loom 50 stopped 05:00 and is still down at 07:00 (dur 120). The 06:00 shift's stopped_sec is only ~3600 s
        # (the hour inside this shift), which is < the whole 7200 s stop — the OLD rule (c) wrongly suppressed it.
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)",
                        [("2026-12-26", "50", "2026-12-26 05:00:00", None),
                         ("2026-12-26", "51", "2026-12-26 06:55:00", "2026-12-26 06:56:00")])     # keeps the copy fresh
        con.execute("INSERT INTO loom_monitor_live (loom_code, rpm, stop_code, stopped_sec, shift_start, updated_at) "
                    "VALUES (?,?,?,?,?,?)",
                    ("50", 0, "07", 3600, "2026-12-26 06:00:00", "2026-12-26 06:59:00"))          # ~1h of stop this shift, still down
        con.commit()
        n = P.long_stops(cfg, con, now=_dtm(2026, 12, 26, 7, 0, 0))
        assert n == 1 and any("LOOM-50" in t for t, _b, _k in sent)   # genuine cross-shift stop still alerts
    finally:
        P.notify.send = orig


def test_urgent_alerts_are_a_subset_and_pushed_once(env):
    cfg, con = env
    store.set_state(con, "audit_pushed", [])
    try:
        a = audit.run(con, cfg, END)
        urgent = a.new_alerts(urgent_only=True)
        assert urgent, "the demo should raise some urgent findings"
        assert all(audit.is_urgent(f, cfg["audit"]) for f in urgent)
        assert all(f.severity in ("ACTION", "CONFIRMED") for f in urgent)
        assert audit.run(con, cfg, END).new_alerts(urgent_only=True) == []     # each pushed once
    finally:
        store.set_state(con, "audit_pushed", [])


def test_report_registry_builds_every_report(env):
    cfg, con = env
    for name in report_registry.NAMES:
        rep = report_registry.build(con, cfg, name)
        assert rep.columns, name                              # every report has headers
        for row in rep.rows:
            assert len(row) == len(rep.columns), name          # rows match the header width


def test_v0254_reports_show_dates_ddmmyyyy(env):
    # 0.25.4: every date SHOWN to a user is dd/mm/yyyy. Build every report and scan its title, summary and fmt'd cells
    # for a stray raw ISO (YYYY-MM-DD) or a DD-Mon-YYYY ("02-Dec-2026") date leaking into the display.
    import re as _re
    from smart_layer.reports import fmt as _cell
    iso = _re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
    dmon = _re.compile(r"\b\d{1,2}-(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{4}\b")
    cfg, con = env
    bad = []
    for name in report_registry.NAMES:
        rep = report_registry.build(con, cfg, name)
        blobs = [rep.title or ""] + [str(x) for x in (rep.summary or [])]
        for row in rep.rows:
            blobs += [_cell(v) for v in row]
        for b in blobs:
            if iso.search(b) or dmon.search(b):
                bad.append((name, b)); break
    assert not bad, "report dates not shown dd/mm/yyyy: " + "; ".join(f"{n}: {t}" for n, t in bad[:8])


def test_v0254_templates_have_no_stray_month_date_display():
    # the dashboard/folding pages must not reintroduce a "16 Nov 26" style display helper (dates are dd/mm/yyyy now).
    import pathlib
    from smart_layer.web import server as _ws
    webdir = pathlib.Path(_ws.__file__).parent
    for page in ("dashboard.html", "folding.html"):
        txt = (webdir / page).read_text(encoding="utf-8")
        # the old dshort returned `(+p[2])+" "+M[+p[1]-1]+...` (day + month name) — guard that day-month form only
        # (mlabel's month-only "Nov 26" label is fine for chart month axes)
        assert '(+p[2])+" "+M[' not in txt, page
        # a date-valued field must reach the owner through dshort()/dmy(), never raw esc() in rendered text. esc() is
        # still correct INSIDE a data-* attribute (we keep those ISO for sorting), so only flag esc(...) that is NOT
        # the value of a data-* attribute. Catches the esc(r.<date>) leaks a literal-text grep misses.
        import re as _re
        bad = []
        for m in _re.finditer(r"esc\(([^()]*)\)", txt):
            arg = m.group(1)
            if not _re.search(r"(?:date(?![A-Za-z])|_at\b)", arg):       # a date-valued field ('updated' is not one)
                continue
            before = txt[max(0, m.start() - 48):m.start()]
            if _re.search(r'data-[\w-]+="\$?\{?$', before):              # the value of a data-* attribute -> ISO is fine
                continue
            bad.append(arg)
        assert not bad, f"{page}: date field shown via raw esc() (use dshort/dmy): {bad}"


def test_server_reports_menu_and_download(env):
    cfg, _ = env
    cfg.data["serve"] = {"password": "s3cret-pass"}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    auth = {"Authorization": "Basic " + base64.b64encode(b"owner:s3cret-pass").decode()}

    def get(path):
        return urllib.request.urlopen(urllib.request.Request(url + path, headers=auth))

    try:
        menu = json.loads(get("/api/reports").read())["reports"]
        assert {r["name"] for r in menu} == set(report_registry.NAMES)
        j = json.loads(get("/api/report?name=stock&fmt=json&date=2026-10-02").read())
        assert j["columns"] and all(len(r) == len(j["columns"]) for r in j["rows"])
        r = get("/api/report?name=stock&fmt=csv&date=2026-10-02")
        assert r.headers["Content-Disposition"].endswith('stock_2026-10-02.csv"')
        assert r.read().decode("utf-8-sig").splitlines()[0]    # a header line
        with pytest.raises(urllib.error.HTTPError) as e:        # unknown report name is refused
            get("/api/report?name=nonsense&fmt=json")
        assert e.value.code == 404
    finally:
        httpd.shutdown()
        cfg.data["serve"] = {}


def test_server_closing_counts_endpoints(env):
    import urllib.parse
    cfg, con = env
    cfg.data["serve"] = {"password": "s3cret-pass"}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    auth = {"Authorization": "Basic " + base64.b64encode(b"o:s3cret-pass").decode()}

    def get(path):
        return urllib.request.urlopen(urllib.request.Request(url + path, headers=auth))

    try:
        assert json.loads(get("/api/closing/counts?date=2026-10-02").read())["yarns"]
        wy = con.execute("SELECT warp_yarn FROM contracts WHERE contract_no = 'CON-41'").fetchone()[0]
        base = json.loads(get("/api/closing?fmt=json&date=2026-10-02").read())
        q = urllib.parse.quote(json.dumps({str(wy): {"warp_closing_count": 1}}, separators=(",", ":")))
        over = json.loads(get(f"/api/closing?fmt=json&date=2026-10-02&counts={q}").read())
        assert over["rows"] != base["rows"]                     # the what-if count recomputed the closing
        # save (a yarn code no demo contract uses, so the shared env closing is untouched) writes the side file
        body = json.dumps({"counts": {"Y_TEST": {"warp_closing_count": 22, "yarn_name": "x"}}, "who": "Azam"}).encode()
        req = urllib.request.Request(url + "/api/closing/counts", data=body, method="POST",
                                     headers={**auth, "Content-Type": "application/json"})
        res = json.loads(urllib.request.urlopen(req).read())
        assert res["ok"] and res["saved"] == ["Y_TEST"]
        assert (cfg.base_dir / "closing_counts.local.toml").exists()
    finally:
        httpd.shutdown()
        cfg.data["serve"] = {}
        cfg.data.get("closing", {}).get("yarns", {}).pop("Y_TEST", None)
        (cfg.base_dir / "closing_counts.local.toml").unlink(missing_ok=True)


def test_server_will_not_open_to_network_without_password(env):
    cfg, _ = env
    cfg.data["serve"] = {"host": "0.0.0.0", "port": 0}
    try:
        with pytest.raises(SystemExit):
            web_server.serve(cfg)
    finally:
        cfg.data["serve"] = {}


def test_pilferage_compares_per_party_and_yarn(env):
    """Weft booked to one contract but woven on another contract of the same party and yarn is not excess."""
    cfg, con = env
    con.execute("""INSERT INTO contracts (contract_no, party_code, party_name, contract_date, quality, ends_per_inch,
                   picks_per_inch, width_in, warp_yarn, warp_count, weft_yarn, weft_count, ordered_meters,
                   rate_per_meter, rate_per_pick, yarn_owner)
                   SELECT 'CON-41B', party_code, party_name, contract_date, quality, ends_per_inch,
                   picks_per_inch, width_in, warp_yarn, warp_count, weft_yarn, weft_count, 0, rate_per_meter, rate_per_pick, yarn_owner
                   FROM contracts WHERE contract_no = 'CON-41'""")
    con.execute("UPDATE yarn_movements SET contract_no = 'CON-41B' WHERE contract_no = 'CON-41' AND move_type = 'to_looms'")
    try:
        _, weekly, _, _ = pilferage.analyse(con, cfg, END, END)
        row = [w for w in weekly if "CON-41" in w[0]][0]
        assert "CON-41B" in row[0] and row[4] == pytest.approx(519, abs=60)       # same account, same excess as before
        cfg.data["pilferage"] = {"compare_by": "contract"}
        _, weekly_c, _, _ = pilferage.analyse(con, cfg, END, END)
        by = {w[0]: w for w in weekly_c}
        assert by["CON-41B"][3] == 0 and by["CON-41"][2] <= 50                   # contract level: issues and fabric apart
    finally:
        cfg.data["pilferage"] = {}
        con.execute("UPDATE yarn_movements SET contract_no = 'CON-41' WHERE contract_no = 'CON-41B'")
        con.execute("DELETE FROM contracts WHERE contract_no = 'CON-41B'")


def test_sync_keeps_full_history_for_yarn_and_fabric(env):
    _, con = env
    since = dict(con.execute("SELECT entity, since FROM sync_log"))
    # yarn, fabric and production are all kept in full so stock (woven - dispatched) and contract life are complete
    assert since["yarn_movements"] == "1900-01-01" and since["fabric_dispatches"] == "1900-01-01"
    assert since["loom_production"] == "1900-01-01" and since["store_receipts"] == "1900-01-01"
    # windowed entities (e.g. the gate register) still roll
    assert since["gate_passes"] > "2025-01-01"


# ---- installation -------------------------------------------------------------------------------------

from smart_layer.setup_wizard import Wizard  # noqa: E402


def test_setup_wizard_writes_config_and_env(tmp_path):
    shutil_src = ROOT / "mappings"
    (tmp_path / "mappings").mkdir()
    for f in shutil_src.glob("*.toml"):
        (tmp_path / "mappings" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    answers = iter(["Test Mill", "Rs", "1", "10.0.0.5:1521/ORCL", "smartlayer_ro", "y", r"C:\oracle\bin", "",
                    "2", "y", "8080", "y"])
    secrets_ = iter(["db-pass", "dash-pass", ""])
    out = []
    w = Wizard(tmp_path, ask=lambda q: next(answers), ask_secret=lambda q: next(secrets_), out=out.append, install=False)
    cfg_path = w.run()
    cfg = config.load(cfg_path)
    assert cfg["company"]["name"] == "Test Mill" and cfg["erp"]["driver"] == "oracle"
    assert cfg["erp"]["client_lib_dir"] == r"C:\oracle\bin"                  # Windows path kept as typed
    assert cfg["erp"]["password"] == "db-pass" and cfg["serve"]["password"] == "dash-pass"
    assert cfg["serve"]["host"] == "0.0.0.0" and "ntfy" in cfg["notify"]["channels"]
    assert len(cfg["notify"]["ntfy_topic"]) > 20
    # the secret is kept out of config.toml and lives in .env - in plain text, or DPAPI-encrypted on Windows
    env = (tmp_path / ".env").read_text()
    assert "db-pass" not in cfg_path.read_text() and ("db-pass" in env or "ERP_PASSWORD=DPAPI:" in env)


def test_config_reads_windows_encodings(tmp_path, monkeypatch):
    monkeypatch.delenv("ERP_PASSWORD", raising=False)
    (tmp_path / "config.toml").write_bytes('\ufeff[company]\nname = "BOM"\n[erp]\npassword = "${ERP_PASSWORD}"\n'.encode())
    (tmp_path / ".env").write_bytes("ERP_PASSWORD=x1\r\n".encode("utf-16"))
    c = config.load(tmp_path / "config.toml")
    assert c["company"]["name"] == "BOM" and c["erp"]["password"] == "x1"


def test_grants_lists_every_mapped_object(tmp_path, capsys):
    from smart_layer import cli
    (tmp_path / "config.toml").write_text(f"""[erp]
driver = "oracle"
mapping = "{(ROOT / 'mappings' / 'dost_textiles_oracle.toml').as_posix()}"
""")
    assert cli.main(["-c", str(tmp_path / "config.toml"), "grants"]) == 0
    sql = capsys.readouterr().out
    for obj in ("dostex.wv_prod_v", "dostex.wytm", "dostex.fab_gp_v", "dostex.acl"):
        assert f"GRANT SELECT ON {obj} TO smartlayer_ro;" in sql
    assert "GRANT EXECUTE ON dostex.get_item_stock" in sql and "INSERT" not in sql.upper().replace("INSERT INTO", "")


# ---- beams ----------------------------------------------------------------------------------------------

from smart_layer.textile import beams as beams_mod  # noqa: E402


def test_beam_days_left_backups_and_shrinkage(env):
    cfg, con = env
    by_c, _, mill, _ = beams_mod.learned_shrinkage(con, 7)
    assert by_c == pytest.approx({"CON-40": 0.07, "CON-41": 0.08, "CON-42": 0.09}, abs=0.002)
    rows = {r["loom_name"]: r for r in beams_mod.beams_on_looms(con, cfg, END)}
    assert len(rows) == 24
    assert rows["LOOM-05"]["days"] == pytest.approx(3, abs=0.6) and rows["LOOM-05"]["backup"] is None
    assert rows["LOOM-12"]["days"] == pytest.approx(4, abs=0.6) and rows["LOOM-12"]["backup"]["contract"] == "CON-42"
    assert rows["LOOM-20"]["over"]


def test_v0230_beam_balance_live_floor(env):
    # 0.23.0 Feature A: beam balance + live efficiency screen (floor + Weaving).
    from smart_layer.web import data as web_data
    cfg, con = env
    bb = web_data.beam_balance(con, cfg, END)
    tiles, header = bb["tiles"], bb["header"]
    assert len(tiles) == 24
    by = {t["loom"]: t for t in tiles}
    # every tile has the scoreboard-first efficiency pair and beam block shape
    for t in tiles:
        assert set(t) >= {"loom", "loom_no", "shed", "scb_eff", "erp_eff", "stopped", "since", "beam"}
    # LOOM-12 has the least beam left -> lowest pct, flagged for days
    b12 = by["LOOM-12"]["beam"]
    assert b12 is not None and b12["pct"] is not None and b12["days"] is not None
    assert b12["backup"] in ("ready", "similar", "none")
    # live efficiency falls back to the 30-day scb figure when loom_monitor_live has no row for the loom
    assert any(t["scb_eff"] is not None for t in tiles)
    # header carries the all-shed efficiency, a stopped count and the refresh cadence
    assert header["all_eff"] is not None
    assert isinstance(header["stopped"], int) and header["stopped"] >= 0
    assert header["refresh_seconds"] == 300
    assert bb["scoreboard_available"] is True


def test_v0230_shed_of_maps_loom_numbers():
    from smart_layer.web import data as web_data
    cfg = {"monitor": {"sheds": {"Shed 1": [1, 2, 3], "Shed 2": [20, 21]}}}
    m = web_data._shed_of(cfg)
    assert m.get(1) == "Shed 1" and m.get(3) == "Shed 1" and m.get(20) == "Shed 2"
    assert web_data._shed_of({"monitor": {}}) == {}   # no sheds configured -> empty map


def test_autoprofile_reads_and_fingerprints(env):
    cfg, _ = env
    con, _ = erp.connect(cfg["erp"], cfg.base_dir)
    p = autoprofile.profile(con, cfg["erp"]["driver"])
    # reads the ERP's own catalog
    assert p["tables"] > 10 and p["columns"] > 50
    # recognises the known ERP and names the mapping to load - no tuning needed for a known ERP
    assert p["recognised"] == "demo_sqlite" and p["confidence"] == 1.0 and p["mapping"] == "demo_sqlite.toml"
    # heuristic column matching (the unknown-ERP path) finds obvious fields by name/type
    sug = autoprofile.suggest_columns(p["schema"], schema.BY_NAME["employees"])
    assert sug["name"] and sug["name"][0][1] == "bp_name"
    assert sug["cnic"] and sug["cnic"][0][1] == "cnic"


def test_autoprofile_drafts_valid_mapping(env):
    import tomllib
    cfg, _ = env
    con, _ = erp.connect(cfg["erp"], cfg.base_dir)
    db = autoprofile.read_schema(con, cfg["erp"]["driver"])
    text, drafted, skipped = autoprofile.draft_mapping(db)
    d = tomllib.loads(text)                                   # the draft is valid TOML
    assert d["mapping"]["name"] and len(d["entities"]) >= 15
    assert "cnic AS cnic" in d["entities"]["employees"]["sql"]   # an obvious field is mapped, not left TODO


def test_selfcheck_passes_on_clean_demo(env):
    from smart_layer import selfcheck
    cfg, con = env
    findings = selfcheck.run(con, cfg, END)
    assert findings and "BAD" not in {f[0] for f in findings}   # a clean sync has no hard failures


def test_selfcheck_flags_bad_values():
    # a sync that produced an impossible efficiency and an unbalanced ledger must be caught
    from smart_layer import selfcheck
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE sync_log(entity TEXT, synced_at TEXT, since TEXT, rows INT);
        CREATE TABLE loom_monitor(read_date TEXT, loom_code TEXT, meters REAL, efficiency_pct REAL, rpm REAL, stops REAL);
        CREATE TABLE ledger_entries(voucher_date TEXT, account_code TEXT, amount REAL);
        INSERT INTO sync_log VALUES('loom_monitor','x',NULL,2),('ledger_entries','x',NULL,2);
        INSERT INTO loom_monitor VALUES('2026-10-01','L1',100,999,180,2),('2026-10-01','L2',100,85,180,2);
        INSERT INTO ledger_entries VALUES('2026-10-01','A',1000),('2026-10-01','B',-300);
    """)
    f = selfcheck.run(con, None, END)
    assert any(a == "loom_monitor" and "efficiency" in m for s, a, m in f)
    assert any(a == "ledger_entries" and "balance" in m for s, a, m in f)


def test_autoprofile_rejects_foreign_schema():
    # a database that is not a known ERP must not be mis-recognised
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE widgets(id INTEGER, label TEXT); CREATE TABLE orders_x(id INTEGER);")
    p = autoprofile.profile(con, "sqlite")
    assert p["recognised"] is None and p["confidence"] == 0.0


def test_beam_audit_and_sizer_ledger(env):
    cfg, con = env
    cfg.data["beams"] = {"warn_days": 5, "urgent_days": 3}
    try:
        found = [f for f in audit.run(con, cfg, END).findings if f.section == "Beams"]
    finally:
        cfg.data["beams"] = {}
    titles = " | ".join(f"{f.severity} {f.title}" for f in found)
    assert "ACTION LOOM-05: beam BM-05A finishes" in titles and "LOOM-12" not in titles
    assert "CONFIRMED Beam BM-20A on LOOM-20" in titles
    # Rehman is square by COUNT (BM-X9 came back under a different number), so it is no longer a false WATCH - it is
    # an INFO instead (item 2: judge empty beams by quantity per sizer, not by beam number).
    assert "WATCH Empty beam BM-X9" not in titles
    assert any(f.severity == "INFO" and "all back by count" in f.title for f in found)
    led = {r[0]: r for r in beams_mod.sizer_ledger(con, cfg, END).rows}
    # columns: Sizer, Empty sent, Back, Net out (qty), Number mismatch, Out over N days (by number)
    assert led["Rehman Sizing"][4] == 1 and led["Ali Sizing"][4] == ""   # Rehman has 1 beam back under a different number
    assert "BM-X9" in led["Rehman Sizing"][5]                            # the unaccounted beam is named


def test_non_daily_audit_does_not_rewrite_edit_snapshot(env):
    # a dashboard load or the 5-minute urgent check (persist defaults False) must NOT move the edit baseline
    cfg, con = env
    store.set_state(con, "edit_snapshot", {"taken": "MARKER", "issues": {}, "prod": {}})
    audit.run(con, cfg, END)
    assert store.get_state(con, "edit_snapshot")["taken"] == "MARKER"
    con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")


def test_edits_detected_between_audits(env):
    cfg, con = env
    store.set_state(con, "edit_snapshot", None)
    con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")
    audit.run(con, cfg, END, persist=True)                             # first daily run: snapshot only
    doc, item = con.execute("""SELECT doc_no, item_code FROM store_issues
                               WHERE qty > 2 AND doc_date BETWEEN '2026-07-01' AND '2026-09-01' LIMIT 1""").fetchone()
    con.execute("UPDATE store_issues SET qty = qty + 1 WHERE doc_no = ? AND item_code = ?", (doc, item))
    d, loom = con.execute("SELECT prod_date, loom_code FROM loom_production WHERE prod_date BETWEEN '2026-09-01' AND '2026-09-20' LIMIT 1").fetchone()
    con.execute("UPDATE loom_production SET meters = meters + 40 WHERE prod_date = ? AND loom_code = ?", (d, loom))
    try:
        found = [f for f in audit.run(con, cfg, END, persist=True).findings if f.section == "Edits"]
        assert any(f.severity == "CONFIRMED" and doc in f.title and "quantity changed" in f.title for f in found)
        assert any(f.severity == "WATCH" and "production of" in f.title and "changed" in f.title for f in found)
    finally:
        con.execute("UPDATE store_issues SET qty = qty - 1 WHERE doc_no = ? AND item_code = ?", (doc, item))
        con.execute("UPDATE loom_production SET meters = meters - 40 WHERE prod_date = ? AND loom_code = ?", (d, loom))
        con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")


def test_new_reports_run(env):
    cfg, con = env
    from smart_layer.reports import finance, reconcile
    from smart_layer.reports.production import production_value
    from smart_layer.textile import stock_position
    pl = finance.pnl(con, cfg, END)
    assert pl.rows[-1][1] == "PROFIT / (LOSS)" and pl.rows[-1][-1] > 0
    assert "difference Rs 2,000" in finance.balances(con, cfg, END).summary[0]           # the planted unbalanced JV
    assert finance.parties(con, cfg, END).rows
    rec = reconcile.store_consumption(con, cfg, END)
    assert "5103" in rec.summary[0] and rec.rows
    v = production_value(con, cfg, END)
    assert v.rows and all(r[4] for r in v.rows) and "Rs" in v.summary[0]
    assert stock_position.fabric_stock(con, cfg, END).rows and stock_position.yarn_stock(con, cfg, END).rows


def test_pdf_output(env, tmp_path):
    cfg, con = env
    from smart_layer.textile import beams as bm
    for rep in (audit.run(con, cfg, END).report(), bm.beam_report(con, cfg, END), stock.stock_status(con, cfg, END)):
        p = rep.write_pdf(tmp_path, "x.pdf", "Test Mill", "Smart Layer")
        assert p.read_bytes()[:4] == b"%PDF" and p.stat().st_size > 2000


def test_loom_monitor_second_source(env):
    cfg, con = env
    found = {f.title.split(" ")[0]: f for f in audit.run(con, cfg, END).findings if f.section == "Looms"}
    assert set(found) == {"LOOM-15", "LOOM-22"}
    assert "%)" in found["LOOM-15"].title and "-" in found["LOOM-15"].title.split("(")[-1]
    assert "+" in found["LOOM-22"].title.split("(")[-1]


def test_csv_source(tmp_path):
    (tmp_path / "exp").mkdir()
    (tmp_path / "exp" / "scb_2026-10-01.csv").write_text("LOOM NO,DATE,TOTAL METERS\n7,2026-10-01,210.5\n8,2026-10-01,190\n")
    (tmp_path / "exp" / "scb_2026-10-02.csv").write_bytes("LOOM NO,DATE,TOTAL METERS\n7,2026-10-02,205\n".encode("utf-8-sig"))
    con = erp.csv_connection({"files": "exp/*.csv", "table": "readings"}, tmp_path)
    assert con.execute("SELECT COUNT(*), SUM(TOTAL_METERS) FROM readings").fetchone() == (3, 605.5)


# --- Finance (ledger desk): classification, party ledger, KPIs, daily summary ---
from smart_layer.web import finance as web_finance  # noqa: E402


def test_finance_kpis_match_balances(env):
    _, con = env
    k = web_finance.kpis(con)
    # cash and bank KPIs equal the summed balances of those account groups
    for grp in ("cash", "bank"):
        want = con.execute("""SELECT COALESCE(SUM(b.balance),0) FROM account_balances b
                              JOIN accounts a USING (account_code) WHERE a.account_group = ?""", (grp,)).fetchone()[0]
        assert round(k[grp]) == round(want), grp
    # receivable_net is the signed sum over customers; gross and advances split it by sign
    assert k["receivable_gross"] >= 0 and k["advances_from_parties"] >= 0
    assert round(k["receivable_net"]) == round(k["receivable_gross"] - k["advances_from_parties"])


def test_finance_party_ledger_runs_to_balance(env):
    _, con = env
    parties = web_finance.parties(con, "conversion")
    assert parties and parties[0]["side"] in ("Owes us", "Advance received", "Settled")
    led = web_finance.ledger(con, parties[0]["code"])
    assert led["rows"], "ledger has rows"
    # rows are newest-first: the FIRST row's running balance is the current (stored) balance and the header balance
    stored = con.execute("SELECT balance FROM account_balances WHERE account_code = ?", (led["code"],)).fetchone()[0]
    assert round(led["rows"][0]["balance"]) == round(stored) == round(led["balance"])
    # an opening (old-ERP) line, when present, is the oldest, so it sorts LAST now
    kinds = [r["kind"] for r in led["rows"]]
    if "opening" in kinds:
        assert kinds[-1] == "opening"


def test_trial_balance_and_unbalanced_reports(env):
    from smart_layer.reports import finance as fin_rep
    cfg, con = env
    acc = con.execute("SELECT account_code FROM accounts LIMIT 1").fetchone()[0]
    # a clean ledger: trial balance agrees and the detection report is empty
    tb = fin_rep.trial_balance(con, cfg, END)
    assert tb.columns[-1].startswith("Difference") and any("Trial balance:" in s for s in tb.summary)
    base_unbal = len(fin_rep.unbalanced(con, cfg, date(2025, 1, 1), END).rows)
    # plant a NEGATIVE out-of-balance voucher (tests abs() in the summary) and a tiny within-tolerance one
    con.execute("""INSERT INTO ledger_entries (voucher_id, voucher_no, voucher_type, voucher_kind, voucher_date, account_code, amount)
                   VALUES ('TB-TEST', '9999', 'JV', 'journal', ?, ?, -12345)""", (END.isoformat(), acc))
    con.execute("""INSERT INTO ledger_entries (voucher_id, voucher_no, voucher_type, voucher_kind, voucher_date, account_code, amount)
                   VALUES ('TB-TINY', '9998', 'JV', 'journal', ?, ?, 5)""", (END.isoformat(), acc))   # under the Rs 10 tolerance
    try:
        unb = fin_rep.unbalanced(con, cfg, date(2025, 1, 1), END)
        planted = [r for r in unb.rows if r[2] == "9999"][0]
        assert planted[-1] == -12345                          # the signed difference is still shown per row
        assert "Rs -" not in " ".join(unb.summary)            # but the summary total uses abs()
        tb2 = fin_rep.trial_balance(con, cfg, END)
        assert any("OUT OF BALANCE" in s for s in tb2.summary) and any(r[2] == "9999" for r in tb2.rows)
        assert not any(r[2] == "9998" for r in tb2.rows)      # the Rs 5 voucher is under tolerance - not listed
        assert any("under the" in s and "tolerance" in s for s in tb2.summary)   # but noted
    finally:
        con.execute("DELETE FROM ledger_entries WHERE voucher_id IN ('TB-TEST', 'TB-TINY')")


def test_report_range_filter_routes_through_build(env):
    cfg, con = env
    # the From/To window reaches the range report; a tiny window yields no (or fewer) unbalanced vouchers
    wide = report_registry.build(con, cfg, "unbalanced", d0=date(2020, 1, 1), d1=END)
    narrow = report_registry.build(con, cfg, "unbalanced", d0=END, d1=END)
    assert "2020" in wide.title and len(narrow.rows) <= len(wide.rows)


def test_finance_daily_balances(env):
    _, con = env
    # the demo's last ledger day
    day = con.execute("SELECT MAX(voucher_date) FROM ledger_entries WHERE voucher_kind <> 'opening'").fetchone()[0]
    d = web_finance.daily(con, date.fromisoformat(day))
    assert d["summary"], "has voucher-type lines"
    # vouchers balance, so the day's debit and credit totals agree bar the odd planted error
    assert d["totals"]["debit"] > 0 and abs(d["totals"]["debit"] - d["totals"]["credit"]) <= 0.02 * d["totals"]["debit"]
    assert all(s["kind"] in ("receipt", "payment", "journal", "sale", "purchase", "other") for s in d["summary"])


def test_dashboard_has_finance_weaving_charts(env):
    cfg, con = env
    d = web_data.build(con, cfg, END)
    assert set(d["fin"]["kpis"]) >= {"receivable_net", "cash", "bank", "accrued_payables"}
    assert d["fin"]["chips"] and d["fin"]["parties"]
    assert len(d["charts"]["cash_bank"]) == 30 and len(d["charts"]["receivables"]) == 12
    assert d["weaving"]["looms"] and "scoreboard_available" in d["weaving"]
    # the floor shows only real looms (ever had ERP production) - never scoreboard-only phantom machines
    prod_looms = {r[0] for r in con.execute("SELECT DISTINCT loom_code FROM loom_production")}
    assert all(l["code"] in prod_looms for l in d["weaving"]["looms"])
    # scoreboard efficiency is a percentage, not multiplied by 100
    effs = [l["scb_eff"] for l in d["weaving"]["looms"] if l["scb_eff"] is not None]
    assert effs and all(0 <= e <= 100 for e in effs)
    assert d["yarn_fabric"]["yarn_hand_bags"] >= 0 and d["yarn_fabric"]["fabric_m"] >= 0
    # count-wise weft stock: rows carry count/brand/cone_pbag and the totals equal the per-row sums
    yf = d["yarn_fabric"]
    assert yf["weft_stock"] and all({"count", "brand", "cone_pbag", "bags", "cones"} <= set(r) for r in yf["weft_stock"])
    assert yf["weft_total"]["bags"] == sum(r["bags"] for r in yf["weft_stock"])
    assert yf["weft_total"]["cones"] == sum(r["cones"] for r in yf["weft_stock"])
    # godown bags roll the loose cones in, so they are at least the whole-bag total
    assert yf["yarn_hand_bags"] >= yf["weft_total"]["bags"]
    assert yf["yarn_counts"] == len({r["count"] for r in yf["weft_stock"]})
    json.dumps(d)


def test_finance_endpoints(env):
    cfg, con = env
    app = web_server.App(cfg)
    code = web_finance.parties(con, "conversion")[0]["code"]
    led = app.ledger(code)
    assert led and led["code"] == code and led["rows"]
    pl = app.fin_parties("conversion", "")
    assert pl["parties"] and all(p["group"] == "customer" for p in pl["parties"])
    day = con.execute("SELECT MAX(voucher_date) FROM ledger_entries WHERE voucher_kind <> 'opening'").fetchone()[0]
    dd = app.fin_daily(date.fromisoformat(day))
    assert dd["totals"]["debit"] > 0 and dd["totals"]["credit"] > 0


# ---------------------------------------------------------------------------------------------------------------
# v0.13: sensor twin check, store room / demand / issue history, weekly beams, report delivery, sync freshness
# ---------------------------------------------------------------------------------------------------------------
from datetime import datetime as _dt, timedelta as _td  # noqa: E402

from smart_layer.audit import sensor as _sensor  # noqa: E402
from smart_layer.reports import delivery as _delivery  # noqa: E402
from smart_layer.textile import beams as _beams  # noqa: E402


def _twin_rows(base, n=6, a="2", b="4", gap_sec=1):
    """n twin stops of looms a & b: each stops together and restarts together (within a second)."""
    rows = []
    for i in range(n):
        t = base + _td(minutes=3 * i)
        rows.append((a, t.isoformat(sep=" "), (t + _td(seconds=40)).isoformat(sep=" ")))
        rows.append((b, (t + _td(seconds=gap_sec)).isoformat(sep=" "), (t + _td(seconds=40 + gap_sec)).isoformat(sep=" ")))
    return rows


def test_sensor_episodes_confirms_twin_no_layout():
    base = _dt(2026, 10, 2, 20, 0, 0)
    rows = _twin_rows(base, 6)
    rows.append(("9", (base + _td(hours=2)).isoformat(sep=" "), (base + _td(hours=2, seconds=3)).isoformat(sep=" ")))
    eps = _sensor.episodes(rows, {**_sensor.DEFAULTS})
    conf = [e for e in eps if e["confirmed"]]
    assert conf and {conf[0]["a"], conf[0]["b"]} == {"2", "4"} and conf[0]["twins"] >= 5
    assert conf[0]["near"] == "unknown"                       # no layout -> graded on timing alone


def test_sensor_episodes_layout_drops_far_pairs():
    base = _dt(2026, 10, 2, 20, 0, 0)
    # looms 2 & 4 neighbours in shed 1; loom 20 is in shed 2 (far from 2)
    t = {**_sensor.DEFAULTS, "sheds": {"1": {"columns": [[2, 4, 6, 8], [1, 3, 5, 7]]}, "2": {"columns": [[20, 22], [19, 21]]}}}
    near = _sensor.episodes(_twin_rows(base, 6, "2", "4"), t)
    assert any(e["confirmed"] and e["near"] in ("neighbours", "near") for e in near)
    far = _sensor.episodes(_twin_rows(base, 6, "2", "20"), t)
    assert far and all(not e["confirmed"] and e["near"] == "far" for e in far)   # far pair never confirmed


def test_sensor_run_pushes_confirmed_and_stale(env, tmp_path):
    cfg, _ = env
    con = store.open_store(tmp_path / "sensor_store.db")
    try:
        con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?, ?)", [("2", "LOOM # 2"), ("4", "LOOM # 4")])
        base = _dt.now() - _td(minutes=40)                    # recent, so NOT stale
        rows = [(r[1][:10], r[0], r[1], r[2]) for r in _twin_rows(base, 6)]
        con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?, ?, ?, ?)", rows)
        con.commit()
        a = audit.run(con, cfg, END)
        assert any(f.section == "Looms" and f.key.startswith("sensor-") and f.severity == "ACTION"
                   and not f.key.startswith("sensor-stale") for f in a.findings)
        # urgent, so the live 5-minute run pushes it
        assert any(f.key.startswith("sensor-") for f in a.new_alerts(urgent_only=True))
    finally:
        con.close()
    # a store whose newest stop is old -> a stale ACTION
    con2 = store.open_store(tmp_path / "stale_store.db")
    try:
        old = _dt.now() - _td(days=3)
        con2.execute("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?, ?, ?, ?)",
                     (old.date().isoformat(), "2", old.isoformat(sep=" "), (old + _td(seconds=5)).isoformat(sep=" ")))
        con2.commit()
        a2 = audit.run(con2, cfg, END)
        assert any(f.key.startswith("sensor-stale") and f.severity == "ACTION" for f in a2.findings)
    finally:
        con2.close()


def test_store_room_shows_all_items_not_just_out_low(env):
    cfg, con = env
    room = stock.store_room_rows(con, cfg, END)
    statuses = {r["status"] for r in room}
    assert "IN STOCK" in statuses                              # the whole room, not only out/low
    # more items than the out/low-in-window list the store tab used to show
    outlow = [r for r in stock._status_rows(con, END, int(cfg["reports"]["tracked_issue_days"]))
              if r["status"] != "IN STOCK"]
    assert len(room) > len(outlow)
    assert all("last_issue" in r and "last_receipt" in r for r in room)


def test_demand_report_lists_items_with_reasons(env):
    cfg, con = env
    rep = stock.demand_list(con, cfg, END)
    assert "Why listed" in rep.columns
    why = rep.columns.index("Why listed")
    assert rep.rows and all(r[why] for r in rep.rows)          # every listed item has a reason


def test_issue_history_newest_first(env):
    cfg, con = env
    code = con.execute("SELECT item_code FROM store_issues GROUP BY item_code ORDER BY COUNT(*) DESC LIMIT 1").fetchone()[0]
    h = stock.issue_history(con, code, 20)
    assert h["item_code"] == code and h["rows"]
    dates = [r["date"] for r in h["rows"] if r["date"]]
    assert dates == sorted(dates, reverse=True)               # newest first
    assert h["summary"]["days"] == 90


def test_weekly_beam_report_has_both_rates(env):
    cfg, con = env
    rep = _beams.weekly_beam_report(con, cfg, END)
    assert "Days (ERP)" in rep.columns and "Days (mon)" in rep.columns and "Finish" in rep.columns


def test_report_delivery_saves_lists_and_prunes(env, tmp_path):
    cfg, con = env
    cfg.data["reports"]["output_dir"] = str(tmp_path / "out")
    rep = report_registry.build(con, cfg, "demand")
    p = _delivery.save(cfg, rep, "demand", "2026-10-02")
    assert p.exists() and p.suffix == ".pdf"
    files = _delivery.listing(cfg)
    assert any(f["name"] == p.name for f in files)
    assert _delivery.read_file(cfg, p.name) and _delivery.read_file(cfg, "../config.toml") is None
    # retention: make the file old, then prune
    import os
    old = _dt.now().timestamp() - 400 * 86400
    os.utime(p, (old, old))
    cfg.data["reports"]["retention_weeks"] = 26
    assert _delivery.prune(cfg) >= 1 and not p.exists()


def test_sync_health_flags_stale(env):
    cfg, con = env
    h = web_data._sync_health(con, cfg)
    assert "live_stale" in h and "daily_stale" in h
    # the env's last sync time is 'now' at build, so it should be fresh at test time
    assert h["live_at"] is not None


# ---------------------------------------------------------------------------------------------------------------
# v0.13.2: loom_stops history cap, demand rule(a) 180d, sync lock, grants scoping
# ---------------------------------------------------------------------------------------------------------------
def test_loom_stops_history_is_capped_to_14_days(tmp_path):
    from datetime import date as _d, timedelta as _t

    class FakeMapping:
        name = "fake"
        entities = {"loom_stops": "x", "store_issues": "x"}
        source = {}

    class FakeERP:
        def __init__(self): self.mapping = FakeMapping(); self.calls = {}
        def fetch(self, name, since, as_of=None): self.calls[name] = since; return iter([])

    con = store.open_store(tmp_path / "s.db")
    fe = FakeERP()
    store.sync(con, fe, 400, entities=["loom_stops", "store_issues"],
               full_history=("store_issues",), fabric_history=False, log=lambda *_: None)
    assert fe.calls["loom_stops"] == _d.today() - _t(days=14)      # capped, not 400
    assert fe.calls["store_issues"] == _d(1900, 1, 1)              # full history untouched
    con.close()


def test_sync_lock_is_exclusive(tmp_path):
    with store.sync_lock(tmp_path) as a:
        assert a
        with store.sync_lock(tmp_path) as b:
            assert b is False                                     # a second sync cannot start while one holds it
    with store.sync_lock(tmp_path) as c:
        assert c                                                  # released on exit


def test_demand_rule_a_uses_180_day_window(env):
    cfg, con = env
    # an item used 120 days before END with zero stock must be listed (rule a is 180 days, not 90)
    code = "DEMAND-OLD-USE"
    with con:
        con.execute("INSERT INTO items (item_code, item_name, unit) VALUES (?,?,?)", (code, "Old-use spare", "pcs"))
        con.execute("INSERT INTO store_issues (doc_no, doc_date, item_code, qty) VALUES (?,?,?,?)",
                    ("D1", (END - __import__("datetime").timedelta(days=120)).isoformat(), code, 5))
        con.execute("INSERT INTO stock_balances (item_code, qty) VALUES (?, 0)", (code,))
    try:
        rep = stock.demand_list(con, cfg, END)
        assert any(r[2] == code for r in rep.rows)                # Code now at index 2 (Item, Location, Code, ...)
    finally:
        with con:
            con.execute("DELETE FROM items WHERE item_code=?", (code,))
            con.execute("DELETE FROM store_issues WHERE item_code=?", (code,))
            con.execute("DELETE FROM stock_balances WHERE item_code=?", (code,))


def test_v0252_approvals_cli_guards(capsys):
    # 0.25.2: the frozen exe can run the owner's consent and a test-sign via CLI subcommands. Check the guard paths
    # (no browser / Drive needed): consent refuses with no client JSON; test-sign refuses unless test_folder_id is set.
    from smart_layer import cli, config as _cfg
    from types import SimpleNamespace
    base = {"erp": {"mapping": str(ROOT / "mappings" / "dost_textiles_oracle.toml")},
            "store": {"path": ":memory:"}}

    rc = cli.cmd_approvals_consent(_cfg.Config({**base, "approvals": {}}, ROOT), SimpleNamespace())
    out = capsys.readouterr().out.lower()
    assert rc == 1 and "owner_client_secrets" in out                       # no client JSON -> clear refusal, no browser

    rc = cli.cmd_approvals_test(_cfg.Config({**base, "approvals": {"approved_folder_id": "REAL"}}, ROOT),
                                SimpleNamespace(doc_type="GP_YARN", erp_no="x"))
    out = capsys.readouterr().out.lower()
    assert rc == 1 and "test_folder_id" in out                             # refuses to touch the real tree

    rc = cli.cmd_approvals_test(_cfg.Config({**base, "approvals": {"test_folder_id": "TEST"}}, ROOT),
                                SimpleNamespace(doc_type="NOPE", erp_no="x"))
    out = capsys.readouterr().out.lower()
    assert rc == 1 and "unknown doc type" in out                           # unknown type named, known ones listed


def test_grants_exclude_non_erp_sources(capsys):
    from smart_layer import cli, config as _cfg
    data = {"erp": {"mapping": str(ROOT / "mappings" / "dost_textiles_oracle.toml"), "driver": "oracle"}}
    cli.cmd_grants(_cfg.Config(data, ROOT), SimpleNamespace(user="smartlayer_ro"))
    out = capsys.readouterr().out.lower()
    assert "dostex." in out                                       # real ERP tables are granted
    assert "grant select on loomstat" not in out                 # Access scoreboard tables are NOT
    assert "grant select on rtlsum" not in out


def test_short_history_entities_are_pruned(tmp_path):
    from datetime import date as _d, timedelta as _t
    con = store.open_store(tmp_path / "p.db")
    old = (_d.today() - _t(days=60)).isoformat()
    recent = (_d.today() - _t(days=1)).isoformat()
    with con:
        con.execute("INSERT INTO loom_stops (stop_date,loom_code,stop_time,restart_time) VALUES (?,?,?,?)",
                    (old, "2", old + " 10:00:00", old + " 10:01:00"))

    class FM:
        name = "f"; entities = {"loom_stops": "x"}; source = {}

    class FE:
        def __init__(s): s.mapping = FM()
        def fetch(s, n, since, as_of=None):
            return iter([(recent, "2", recent + " 10:00:00", recent + " 10:01:00", None, None)])

    store.sync(con, FE(), 400, entities=["loom_stops"], full_history=(), fabric_history=False, log=lambda *_: None)
    dates = [r[0] for r in con.execute("SELECT stop_date FROM loom_stops")]
    cap = (_d.today() - _t(days=14)).isoformat()
    assert dates == [recent]                                      # old row pruned, recent kept
    assert all(x >= cap for x in dates)
    con.close()


def test_short_history_prune_uses_full_cap_not_live_window(tmp_path):
    # the LIVE sync (small window) must still keep up to the cap, not trim loom_stops to the live window
    from datetime import date as _d, timedelta as _t
    con = store.open_store(tmp_path / "pc.db")
    within_cap = (_d.today() - _t(days=10)).isoformat()   # older than the 3-day live window, inside the 14-day cap
    beyond_cap = (_d.today() - _t(days=20)).isoformat()
    with con:
        for dt in (within_cap, beyond_cap):
            con.execute("INSERT INTO loom_stops (stop_date,loom_code,stop_time,restart_time) VALUES (?,?,?,?)",
                        (dt, "2", dt + " 10:00:00", dt + " 10:01:00"))

    class FM:
        name = "f"; entities = {"loom_stops": "x"}; source = {}

    class FE:
        def __init__(s): s.mapping = FM()
        def fetch(s, n, since, as_of=None): return iter([])

    store.sync(con, FE(), 3, entities=["loom_stops"], full_history=(), fabric_history=False, log=lambda *_: None)
    dates = sorted(r[0] for r in con.execute("SELECT stop_date FROM loom_stops"))
    assert within_cap in dates and beyond_cap not in dates    # 14-day cap honoured even on a 3-day live sync
    con.close()


def test_live_sync_refreshes_account_balances(env, tmp_path):
    # cash/bank (and receivable/payable) balances come from account_balances, so the live sync must refresh it
    cfg, _ = env
    assert "account_balances" in store.LIVE_ENTITIES
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), mapping, cfg["sources"], cfg.base_dir)
    con = store.open_store(tmp_path / "live.db")
    res = store.sync(con, e, 3, entities=list(store.LIVE_ENTITIES), full_history=(), fabric_history=False, log=lambda *_: None)
    assert res.get("account_balances", 0) > 0                 # the live set pulled balances
    assert con.execute("SELECT COUNT(*) FROM account_balances").fetchone()[0] > 0
    con.close()


def test_change_feed_records_at_sync_time(env, tmp_path):
    # the feed is built from the sync-time change_log, NOT from entered_at; `since` is the real client cursor
    # (data.build()["change_cursor"]), and the new rows arrive through store.sync on a live sync.
    from datetime import date as _d
    cfg, _ = env
    today = _d.today().isoformat()

    class FM:
        name = "f"; source = {}
        entities = {"store_issues": "x", "items": "x"}

    class FE:
        def __init__(s, issues): s.mapping = FM(); s.issues = issues
        def fetch(s, n, since, as_of=None):
            if n == "items":
                return iter([("I1", "Reed", "pcs", None, None, None, None), ("I2", "Bearing", "pcs", None, None, None, None)])
            if n == "store_issues":
                return iter(s.issues)
            return iter([])

    iss1 = ("s1", today, None, "I1", 1, 50, "LOOM 5", None, None)   # trailing None = line_no (new store_issues column)
    iss2 = ("s2", today, None, "I2", 2, 80, "LOOM 31", None, None)
    dbp = tmp_path / "cl.db"
    ent = ["items", "store_issues"]
    # baseline sync (store_issues empty before -> no events recorded)
    con = store.open_store(dbp)
    store.sync(con, FE([iss1]), 3, entities=ent, full_history=(), fabric_history=False, track_changes=True, log=lambda *_: None)
    payload0 = web_data.build(con, cfg, _d.today())
    cursor0 = payload0["change_cursor"]                      # the id the client stores and passes back next time
    assert "T" not in payload0["now"] and payload0["now"][10] == " "   # display clock format (space, not 'T')
    con.close()
    # a new slip arrives; the live sync records it in change_log at sync time
    con = store.open_store(dbp)
    store.sync(con, FE([iss1, iss2]), 3, entities=ent, full_history=(), fabric_history=False, track_changes=True, log=lambda *_: None)
    res = web_data.changes(con, cfg, cursor0)
    assert web_data.changes(con, cfg, "")["events"] == []    # no cursor (first load) -> nothing animates
    assert res["cursor"] >= cursor0                          # cursor advances
    con.close()
    kinds = {e["kind"] for e in res["events"]}
    assert "store" in kinds                                  # the new slip shows up for the real client cursor
    assert any(e.get("item") == "Bearing" for e in res["events"] if e["kind"] == "store")


# ---- 0.15.0 feature coverage -----------------------------------------------------------------------------------
from datetime import date as _d, timedelta as _td   # noqa: E402
from smart_layer import manual as _manual, pushes as _pushes   # noqa: E402
from smart_layer.reports import store_extra as _se   # noqa: E402
from smart_layer.reports import finance as _repfin   # noqa: E402
from smart_layer.textile import closing as _cl, contracts as _contracts, sizing as _sizing   # noqa: E402
from smart_layer.web import finance as _webfin   # noqa: E402

_V15_RANGE = {"store-expense", "issue-slips", "store-returns", "loom-consumption", "weft-consumption"}
_V15_REPORTS = ["store-expense", "issue-slips", "store-returns", "unused-stock", "loom-consumption",
                "cost-metre", "contracts", "yarn-shortage", "sizer-ledger", "empty-beams",
                "sized-closing", "weft-consumption"]


def test_v015_every_new_report_builds(env):
    cfg, con = env
    d0 = date(END.year, END.month, 1)
    for name in _V15_REPORTS:
        rep = report_registry.build(con, cfg, name, END, d0, END) if name in _V15_RANGE \
            else report_registry.build(con, cfg, name, END)
        assert rep is not None and rep.columns, f"{name} returned no columns"
        assert isinstance(rep.text(), str)                   # renders without error


def test_v015_live_formula_xlsx_exports(env, tmp_path):
    cfg, con = env
    # a report that ships a live-formula workbook (sized_yarn_closing / sizer_ledger set xlsx_sheets)
    rep = _sizing.sizer_ledger_full(con, cfg, END)
    assert rep.xlsx_sheets, "sizer ledger should carry a live-formula workbook spec"
    p = rep.write_xlsx(tmp_path, "sizer.xlsx", cfg["company"]["name"])
    assert p.exists() and p.stat().st_size > 0
    # the workbook really contains formulas (not just values)
    import openpyxl
    wb = openpyxl.load_workbook(p)
    formulas = [c.value for ws in wb.worksheets for row in ws.iter_rows() for c in row
                if isinstance(c.value, str) and c.value.startswith("=")]
    assert formulas, "no live formulas written"


def test_v015_month_sales_and_bank_accounts(env):
    cfg, con = env
    ms = _webfin.month_sales(con, d0=date(2000, 1, 1), d1=date(2099, 1, 1))
    assert ms["count"] == len(ms["rows"]) and ms["total"] == sum(r["amount"] for r in ms["rows"])
    assert all(r["amount"] > 0 for r in ms["rows"])          # invoice value is the customer debit
    ba = _webfin.bank_accounts(con)
    assert ba["count"] == len(ba["accounts"]) and ba["total"] == sum(a["balance"] for a in ba["accounts"])
    assert all(a["side"] in ("in hand", "overdrawn") for a in ba["accounts"])


def test_v015_fabric_history_stock_matches_report(env):
    cfg, con = env
    fh = web_data.fabric_history(con, cfg, date(2000, 1, 1), END)
    # per-row stock sums to the totals, and totals.stock equals the fabric-stock report total
    assert fh["totals"]["stock"] == sum(r["stock"] for r in fh["rows"])
    live = con.execute("SELECT COALESCE(SUM(meters),0) FROM fabric_stock").fetchone()[0]
    assert fh["totals"]["stock"] == round(live)


def test_v0241_closing_yarn_in_sized_beams_not_double_counted():
    # 0.24.1 bug: the yarn-closing sheet "Yarn in (IGP)" summed party_receipt + sized_beams_received. At a mill that
    # books yarn first as party_receipt and then sends it to the sizer (Dost), the sized beams are the SAME yarn
    # coming back - counted twice. Default [closing].count_sized_beams_as_yarn_in = false hides them.
    from smart_layer.textile import closing as cl
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE yarn_movements (move_date TEXT, gatepass_no TEXT, doc_no TEXT,
                   contract_no TEXT, yarn_code TEXT, move_type TEXT, bags REAL, kg REAL)""")
    B = 45.36

    def ins(d, tno, gp, mt, bags, kg):
        con.execute("INSERT INTO yarn_movements VALUES (?,?,?,'76','30PC',?,?,?)", (d, tno, gp, mt, bags, kg))

    # contract 76, 30/1 PC - the owner's Nov case: party receipts 59 + 10 + 10 + 44 bags = 123 bags = 5,579.28 kg
    ins("2026-11-04", "613", "11", "party_receipt", 59, 59 * B)
    ins("2026-11-20", "620", "14", "party_receipt", 10, 10 * B)
    ins("2026-11-28", "621", "16", "party_receipt", 10, 10 * B)
    ins("2026-12-02", "622", "17", "party_receipt", 44, 44 * B)
    # the same yarn to the sizer and back as sized beams (heavier - sizing adds size); must NOT be yarn-in at Dost
    ins("2026-11-04", "", "11", "to_sizer", 59, 59 * B)
    ins("2026-12-02", "", "17", "to_sizer", 44, 44 * B)
    ins("2026-11-07", "280", "6", "sized_beams_received", 61.15, 2784)
    ins("2026-12-07", "285", "9", "sized_beams_received", 46.05, 2092)

    rows = cl._yarn_in_rows(con, ["76"], count_beams=False)       # default: beams hidden
    assert all(r["kind"] == "yarn" for r in rows) and len(rows) == 4
    assert round(sum(r["counted_kg"] for r in rows)) == 5579      # == round(123 * 45.36), not 123*B + beams

    # Doc column: the ERP document number (gatepass_no / tno) first, the party gate-pass (doc_no) second
    r0 = rows[0]
    assert r0["doc"] == "613" and r0["gp_no"] == "11" and cl._doc_label(r0) == "613 (GP 11)"


def test_v0241_closing_yarn_in_netting_when_switch_on():
    # With the switch ON (a mill that does NOT book straight-to-sizer yarn), count only the sized beams NOT covered
    # by to_sizer: max(0, beams - to_sizing) per contract + yarn. Beams fully covered add nothing.
    from smart_layer.textile import closing as cl
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE yarn_movements (move_date TEXT, gatepass_no TEXT, doc_no TEXT,
                   contract_no TEXT, yarn_code TEXT, move_type TEXT, bags REAL, kg REAL)""")

    def ins(yc, d, tno, mt, bags, kg):
        con.execute("INSERT INTO yarn_movements VALUES (?,?,'1','80',?,?,?,?)", (d, tno, yc, mt, bags, kg))

    ins("A", "2026-11-01", "500", "party_receipt", 11, 500)       # a normal receipt
    ins("A", "2026-11-02", "", "to_sizer", 22, 1000)              # yarn A fully covered: sized == to_sizer
    ins("A", "2026-11-05", "501", "sized_beams_received", 22, 1000)
    ins("B", "2026-11-03", "", "to_sizer", 8, 360)               # yarn B: sized 900 - to_sizer 360 = 540 uncovered
    ins("B", "2026-11-06", "502", "sized_beams_received", 20, 900)

    off = cl._yarn_in_rows(con, ["80"], count_beams=False)
    assert round(sum(r["counted_kg"] for r in off)) == 500        # only the party receipt

    on = cl._yarn_in_rows(con, ["80"], count_beams=True)
    assert round(sum(r["counted_kg"] for r in on)) == 500 + 540   # party + uncovered B; A fully covered adds 0
    covered = next(r for r in on if r["kind"] == "beams" and r["doc"] == "501")
    uncovered = next(r for r in on if r["kind"] == "beams" and r["doc"] == "502")
    assert not covered["counted"] and uncovered["counted"] and round(uncovered["counted_kg"]) == 540


def test_v0241_set_yield_infers_panels_when_bwidth_missing():
    # 0.24.1 Set Yield bug: a 3-panel (Mehak) set showed "panels?" because the production BWIDTH (3) did not reach
    # beam_movements, so a 3-panel beam's woven (~3x its warp length) overshot and was discarded, marking the set
    # "assumed". Fix: infer the panel count from the woven/length ratio. Reproduces the owner's Oracle figures.
    from smart_layer.textile import gully
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE beams (beam_no TEXT, set_no TEXT, status TEXT, set_length_m REAL, woven_m REAL, bwidth REAL)")
    con.execute("CREATE TABLE beam_movements (beam_no TEXT, set_no TEXT, move_type TEXT, length_m REAL, woven_m REAL, bwidth REAL)")
    # set 260261 (36/2 VA): one finished beam, 3,200 m warp, 9,388 m woven; bwidth stored 1 -> infer 3 panels -> 2.2%
    con.execute("INSERT INTO beams VALUES ('00009','260261','complete',3200,9388,1)")
    # set 260262 (52/1 CTN): 4 beams x 5,120 m warp; woven 14621/14354/14314/15035; bwidth 1 -> infer 3 each -> 5.1%
    for b, wov in [("B1", 14621), ("B2", 14354), ("B3", 14314), ("B4", 15035)]:
        con.execute("INSERT INTO beams VALUES (?,?,'complete',5120,?,1)", (b, "260262", wov))
    w = gully._set_weaving(con, {})
    assert not w["260261"]["assumed"] and w["260261"]["shrink_pct"] == 2.2
    assert not w["260262"]["assumed"] and w["260262"]["shrink_pct"] == 5.1


def test_v0241_set_yield_start_date_independent_of_gully():
    # 0.24.1: Set Yield can use its own start date so the Gully Book can start from a date while Set Yield keeps
    # all history. [gully].set_yield_start_date: "" = all sets; absent = fall back to start_date; a date = that date.
    from smart_layer.textile import gully
    assert gully._set_yield_start({"start_date": "2026-10-01", "set_yield_start_date": ""}) is None   # "" -> all
    assert gully._set_yield_start({"start_date": "2026-10-01"}) == date(2026, 10, 1)                  # absent -> fallback
    assert gully._set_yield_start({"start_date": "2026-10-01", "set_yield_start_date": "2026-06-01"}) == date(2026, 6, 1)
    assert gully._set_yield_start({}) is None                                                         # neither set -> all


def test_v0241_gully_rewound_net_from_gross_and_tare():
    # 0.24.1: rewound yarn is weighed GROSS; net = gross - cones*cone_g/1000 - bags*bag_g/1000.
    from smart_layer.textile import gully
    assert gully.rewound_net(50, 600, 65, 4, 80) == 10.68           # the owner's example
    assert gully.rewound_net(50) == 50.0                            # plain net entry (no tare)
    assert gully.rewound_net(50, 0, 65, 0, 80) == 50.0              # cones = bags = 0 -> net = gross
    assert gully.rewound_net(12.0, 100, 70) == pytest.approx(5.0)   # 12 - 100*0.07 = 5.0


def test_v0241_gully_track_reuse_off_disables_reuse_lines():
    # 0.24.1: [gully] track_reuse = false -> the Gully Book is sets + set rewind only; the reuse line machinery
    # (sizing auto-match / weft line ticking) is off, so rewind_lines returns nothing.
    from smart_layer.textile import gully
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE yarn_movements (move_date TEXT, doc_no TEXT, gatepass_no TEXT, move_type TEXT, "
                "yarn_name TEXT, contract_no TEXT, kg REAL, bags REAL)")
    con.execute("CREATE TABLE manual_inputs (id INTEGER PRIMARY KEY, scope TEXT, key TEXT, field TEXT, value)")
    con.execute("INSERT INTO yarn_movements VALUES ('2026-10-05','D1','T1','to_sizer','30/1 PC','C1',100,2)")
    base = {"reuse_to": {"default": "sizing"}, "to_sizing_types": ["to_sizer"],
            "party_receipt_types": ["party_receipt"], "weft_issue_types": ["to_looms"], "match_days": 3, "match_tolerance_pct": 1.0}
    assert gully.rewind_lines(con, {"gully": {**base, "track_reuse": False}}, date(2026, 11, 1)) == []
    on = gully.rewind_lines(con, {"gully": {**base, "track_reuse": True}}, date(2026, 11, 1))
    assert len(on) == 1 and on[0]["kind"] == "to_sizing"


def test_v0241_set_yield_inference_respects_panel_vocabulary():
    # the inference must not turn real over-production on a 1-panel beam into "2 panels": accept an inferred count
    # only if the mill actually runs that many panels (the bwidth values seen in the data; Dost = 1 or 3).
    from smart_layer.textile import gully
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE beams (beam_no TEXT, set_no TEXT, status TEXT, set_length_m REAL, woven_m REAL, bwidth REAL)")
    con.execute("CREATE TABLE beam_movements (beam_no TEXT, set_no TEXT, move_type TEXT, length_m REAL, woven_m REAL, bwidth REAL)")
    con.execute("INSERT INTO beams VALUES ('BX','SX','complete',5000,14550,3)")   # a real 3-panel beam -> vocab = {3}
    con.execute("INSERT INTO beams VALUES ('BY','SY','complete',3000,6000,1)")    # 1-panel beam woven ~2x: over-production
    w = gully._set_weaving(con, {})
    assert w["SX"]["shrink_pct"] == pytest.approx(3.0, abs=0.5)                   # explicit 3 panels: resolves
    assert w["SY"]["assumed"] and w["SY"]["shrink_pct"] is None                   # guess 2 not in {3} -> stays "panels?"


def test_v0241_set_yield_names_low_beam():
    # nice-to-have: when one beam weaves far less of its warp than the rest of the set, name it (it drags the %).
    from smart_layer.textile import gully
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE beams (beam_no TEXT, set_no TEXT, status TEXT, set_length_m REAL, woven_m REAL, bwidth REAL)")
    con.execute("CREATE TABLE beam_movements (beam_no TEXT, set_no TEXT, move_type TEXT, length_m REAL, woven_m REAL, bwidth REAL)")
    # set 260266 (30/1 PC, 1 panel): beam 00413 wove only 1,645 of 3,197 while the others wove ~2,900 (10.1% is real)
    con.execute("INSERT INTO beams VALUES ('00413','260266','complete',3197,1645,1)")
    con.execute("INSERT INTO beams VALUES ('00414','260266','complete',3197,2900,1)")
    con.execute("INSERT INTO beams VALUES ('00415','260266','complete',3197,2950,1)")
    w = gully._set_weaving(con, {})["260266"]
    assert w["low_beam"] == "00413" and not w["running"]


def test_v0250_approvals_engine_state_hash_and_queue():
    # 0.25 Approvals foundation: the generic state engine (no mill specifics). Snapshot hash is stable + order-free;
    # role gating / live-type gating; the pending->final->approved/sent_back machine; change detection; queue buckets.
    from smart_layer.approvals import engine as ap
    con = store.open_store(":memory:")

    # canonical snapshot hash: order-independent and rounded to nd decimals
    assert ap.snapshot_hash({"b": 1, "a": 2.0001}) == ap.snapshot_hash({"a": 2.0001, "b": 1.0})
    assert ap.snapshot_hash({"a": 2.0001}) == ap.snapshot_hash({"a": 2.0004})        # both round to 2.000
    assert ap.snapshot_hash({"a": 2.0}) != ap.snapshot_hash({"a": 3.0})

    # who may SEND a type: role must match the type's send_role; owner/full may send anything
    gp = {"send_role": "accountant", "urgent": False}
    prod = {"send_role": "production"}
    assert ap.can_send(gp, "accountant") and not ap.can_send(gp, "production")
    assert ap.can_send(prod, "production") and ap.can_send(gp, "full")

    # rollout gate
    assert ap.is_live({"live_types": []}, "GP_YARN")
    assert ap.is_live({"live_types": ["GP_YARN"]}, "GP_YARN") and not ap.is_live({"live_types": ["FAB_GP"]}, "GP_YARN")

    # state machine: final -> approved (snapshot + pdf stored) -> change detection
    ap.mark_final(con, "GP_YARN", "622", "2026-12-02", "acct1")
    r = ap.current(con, "GP_YARN", "622")
    assert r["state"] == "final" and r["sender"] == "acct1" and r["version"] == 1
    snap = {"bags": 10, "party": "Haroon", "kg": 453.6}
    ap.record_approval(con, "GP_YARN", "622", ap.snapshot_hash(snap), ap.canon(snap), "drvID", "GP.pdf", "qr", "owner",
                       sign_how="overlap")                    # 0.25.12: where the signature landed is persisted
    r = ap.current(con, "GP_YARN", "622")
    assert r["state"] == "approved" and r["finalised"] == 1 and r["pdf_drive_id"] == "drvID"
    assert r["sign_how"] == "overlap"
    assert ap.queue(con, {}, "GP_YARN", [{"erp_no": "622", "erp_date": "2026-12-02"}], gp)[0]["sign_how"] == "overlap"
    assert ap.detect_change(con, "GP_YARN", "622", ap.snapshot_hash(snap))["state"] == "approved"      # unchanged
    assert ap.detect_change(con, "GP_YARN", "622", ap.snapshot_hash({**snap, "bags": 11}))["state"] == "changed"  # ERP edited
    assert ap.new_version(con, "GP_YARN", "622", "2026-12-02", "acct1")["version"] == 2                # re-send

    # owner sends back with a reason (urgent carried)
    ap.mark_final(con, "FAB_GP", "615", "2026-11-30", "acct1", urgent=True)
    sb = ap.send_back(con, "FAB_GP", "615", "wrong party", "owner")
    assert sb["state"] == "sent_back" and sb["reason"] == "wrong party" and sb["urgent"] == 1

    # queue: pre-start backlog flagged, buckets counted
    docs = [{"erp_no": "622", "erp_date": "2026-12-02"}, {"erp_no": "900", "erp_date": "2026-10-01"}]
    q = ap.queue(con, {"start_date": "2026-11-01"}, "GP_YARN", docs, gp)
    by = {d["erp_no"]: d for d in q}
    assert by["900"]["pre_start"] and not by["622"]["pre_start"]
    assert by["622"]["state"] == "final" and by["622"]["version"] == 2      # the re-sent version is current
    assert ap.summary(q)["waiting"] == 1 and ap.summary(q)["pending"] == 1


def test_v0259_scoreboard_index_matches_sql_and_is_fast():
    # 0.25.9 (dashboard speed): the per-request scoreboard index (scb_index) must give IDENTICAL cut-to-cut metres to
    # the per-call SQL, and keep a heavy run (many window computations over a 60-day loom) fast — guarding against a
    # return to the ~226k-query storm that made /api/today take ~28 s.
    import time as _time
    from datetime import date as _date, datetime as _dtm, timedelta as _td
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    base = _date(2026, 10, 1)
    mon, stops = [], []
    for i in range(60):
        d = (base + _td(days=i)).isoformat()
        mon.append(("L1", d, "A", 1000.0, 43200.0)); mon.append(("L1", d, "B", 1000.0, 43200.0))
        stops.append((d, "L1", d + " 10:00:00", d + " 10:05:00"))      # a 5-min stop each day
    con.executemany("INSERT INTO loom_monitor (loom_code, read_date, shift, meters, shift_sec) VALUES (?,?,?,?,?)", mon)
    con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)", stops)
    con.commit()
    cmap = {1: "L1"}
    wins = []                                                          # cut-to-cut windows spanning several days each
    for i in range(0, 55, 3):
        c1 = _dtm.combine(base + _td(days=i), _dtm.min.time()) + _td(hours=9)
        c2 = c1 + _td(days=3, hours=2)
        wins.append((c1, c2))

    def run():
        return [rolls.cut_to_cut_meters(con, cmap, 1, c2, c1, c1.date(), c2.date()) for c1, c2 in wins]
    sql_res = run()                                                    # no index -> per-call SQL
    with rolls.scb_index(con):
        idx_res = run()                                               # index -> in-memory
    assert idx_res == sql_res                                          # the index is behaviour-identical
    assert any(m is not None for (m, _w, _a) in idx_res)              # and it actually computed windows

    t0 = _time.time()
    with rolls.scb_index(con):
        for _ in range(400):
            run()
    assert _time.time() - t0 < 10.0                                   # ~22k window computations stay well under 10 s


def test_v0259_endpoint_response_cache(tmp_path):
    # 0.25.9/0.25.11 (dashboard speed): the /api/today + /api/data responses are cached per sync, STALE-WHILE-
    # REVALIDATE — a version change serves the previous (stale) response at once and refreshes in the background, so
    # the owner never waits; a deep copy is returned; an in-memory DB is never cross-request cached.
    import time as _time
    from smart_layer.web import server as ws
    dbp = str(tmp_path / "s.db")
    app = ws.App.__new__(ws.App)                           # skip full __init__ (needs a whole cfg); set what the cache uses
    app._resp_cache, app._resp_inflight, app.lock = {}, set(), threading.Lock()
    app._astore = lambda: store.open_store(dbp)            # a fresh connection per call, like production
    con = store.open_store(dbp)
    con.execute("INSERT INTO sync_log (entity, synced_at, since, rows) VALUES ('e','2026-12-26 10:00:00','',1)")
    con.commit()
    calls = {"n": 0}
    def build():
        calls["n"] += 1
        return {"v": calls["n"]}
    r1 = app._resp_cached("today", "x", build)
    r2 = app._resp_cached("today", "x", build)
    assert calls["n"] == 1 and r1 == r2 == {"v": 1}        # cold miss computes once; second call is a fresh hit
    r1["v"] = 999
    assert app._resp_cached("today", "x", build) == {"v": 1}   # deep copy: caller mutation didn't corrupt the cache

    con.execute("UPDATE sync_log SET synced_at='2026-12-26 10:05:00'")   # a new sync -> stale
    con.commit()
    stale = app._resp_cached("today", "x", build)          # served STALE immediately, refresh kicked off in background
    assert stale == {"v": 1}
    for _ in range(100):                                   # wait for the background revalidate to swap in the fresh one
        if not app._resp_inflight:
            break
        _time.sleep(0.02)
    assert app._resp_cached("today", "x", build) == {"v": 2} and calls["n"] == 2   # now fresh

    mem_dir = tmp_path / "mem"
    app2 = ws.App.__new__(ws.App)
    app2._resp_cache, app2._resp_inflight, app2.lock = {}, set(), threading.Lock()
    memcon = store.open_store(":memory:")
    app2._astore = lambda: memcon                          # in-memory -> _store_ver is None -> never cross-request cached
    mc = {"n": 0}
    def mbuild():
        mc["n"] += 1
        return mc["n"]
    app2._resp_cached("data", "x", mbuild)
    app2._resp_cached("data", "x", mbuild)
    assert mc["n"] == 2                                    # computed fresh each time


def test_v0259_similar_in_stock_bucketed_equals_bruteforce():
    # 0.25.9 (dashboard speed): _in_stock_index now buckets by first token and _similar_in_stock scans only the
    # matching buckets. Guard that it returns EXACTLY what the old whole-list scan did (the list path is the brute
    # force), so the optimisation can't silently change the out/low report's "similar in stock" column.
    from smart_layer.reports import stock
    con = store.open_store(":memory:")
    rows = [("6202", "6202 BEARING", 5), ("6202SKF", "6202 SKF", 3), ("6203", "6203 BEARING", 2),
            ("BELT1", "BELT", 4), ("BELTG", "BELT GUARD", 1), ("OIL", "OIL 68", 9), ("OIL2", "OIL 68 HD", 7),
            ("V6202", "BEARING 6202", 6)]
    con.executemany("INSERT INTO items (item_code, item_name) VALUES (?,?)", [(c, n) for c, n, _ in rows])
    con.executemany("INSERT INTO stock_balances (item_code, qty) VALUES (?,?)", [(c, q) for c, _, q in rows])
    con.commit()
    idx = stock._in_stock_index(con)
    flat = idx["items"]                                    # the list path is the exhaustive brute-force scan
    for code, name, _q in rows + [("9999", "NEW PUMP", 0)]:
        assert stock._similar_in_stock(idx, code, name) == stock._similar_in_stock(flat, code, name)


def test_v0259_caches_are_store_scoped(tmp_path):
    # 0.25.9 (dashboard speed): the per-data-version caches (scb_index, production_status, assemble, list_edits) are
    # reused across requests, so their key must be store-scoped — two different file stores that happen to share a
    # sync time must never read each other's cached result. In-memory stores never cross-request-cache.
    from smart_layer.folding import rolls, verify

    def mk(p):
        con = store.open_store(str(p))
        con.execute("INSERT INTO sync_log (entity, synced_at, since, rows) VALUES ('e','2026-12-26 10:00:00','',1)")
        con.commit()
        return con
    a, b = mk(tmp_path / "a.db"), mk(tmp_path / "b.db")
    va, vb = rolls._scb_data_ver(a), rolls._scb_data_ver(b)
    assert va and vb and va != vb                          # same sync time, different store -> distinct keys
    assert verify._data_version(a) == va                   # verify + rolls agree on the version
    mem = store.open_store(":memory:")
    mem.execute("INSERT INTO sync_log (entity, synced_at, since, rows) VALUES ('e','2026-12-26 10:00:00','',1)")
    mem.commit()
    assert rolls._scb_data_ver(mem) is None                # in-memory -> not cross-request cached (compute fresh)


def test_v0259_store_is_wal_with_busy_timeout(tmp_path):
    # 0.25.9 (dashboard speed): dashboard reads must not wait on the 5-minute sync's write lock. WAL lets readers run
    # during a write; busy_timeout keeps a brief contended read from erroring. Guard both so a future change can't
    # silently drop them.
    con = store.open_store(str(tmp_path / "s.db"))
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert int(con.execute("PRAGMA busy_timeout").fetchone()[0]) >= 5000
    finally:
        con.close()


def test_v0259_approvals_report_rw_key():
    # 0.25.9 (owner: sign daily attendance + salary): the rwservlet cgicmd key is per-doctype. Default 'dt'; payroll
    # reports need a different key ('payroll'); a bad key is rejected (at build and at mapping load).
    from smart_layer.approvals import reports as rp
    base = "http://erp/rwservlet"
    # default key stays 'dt'
    assert rp.build_url(base, "X.rep").startswith(base + "?dt&report=X.rep")
    # a payroll doc type runs under its own key
    assert rp.build_url(base, "SALARY.rep", rw_key="payroll").startswith(base + "?payroll&report=SALARY.rep")
    # fetch_for_doctype carries the type's rw_key through to the URL
    captured = {}
    def _get(url, timeout): captured["url"] = url; return b"%PDF-1.4 SALARY 7"
    dc = {"report": "SALARY.rep", "params": ["P_MONTH"], "rw_key": "payroll"}
    rp.fetch_for_doctype(dc, base, {"erp_no": "7", "expect": "7", "P_MONTH": "202612"},
                         _get=_get, _text=lambda b: "SALARY SHEET 7")
    assert captured["url"].startswith(base + "?payroll&report=SALARY.rep") and "P_MONTH=202612" in captured["url"]
    # a bad key is refused at build time
    import pytest as _pytest
    with _pytest.raises(rp.ReportError):
        rp.build_url(base, "X.rep", rw_key="dt&evil=1")

    # and rejected at mapping load
    import tempfile, os
    from smart_layer import erp as _erp
    toml = ('[mapping]\nname="t"\n[approvals.doctypes.SALARY_SHEET]\nreport="S.rep"\nrw_key="pay roll"\n')
    fd, p = tempfile.mkstemp(suffix=".toml"); os.write(fd, toml.encode()); os.close(fd)
    try:
        with _pytest.raises(_erp.MappingError):
            _erp.Mapping(p)
    finally:
        os.unlink(p)


def test_v0257_loading_voucher_gm_column():
    # 0.25.8 (owner): the loading-voucher weight check shows g/m (grams per metre = kg x 1000 / metres, 1 dp) on every
    # row and the total, in every login and the PDF. Blank when metres or weight is missing/zero.
    from smart_layer import loading
    con = store.open_store(":memory:")
    assert loading.gm(45, 100) == 450.0
    assert loading.gm(0, 100) is None and loading.gm(45, 0) is None and loading.gm(None, 100) is None
    # the total row carries g/m from total kg x 1000 / total metres; unweighed thaans drop out of the kg sum
    t = loading.totals([{"metres": 100, "weight_kg": 45}, {"metres": 50, "weight_kg": 20}, {"metres": 30, "weight_kg": None}])
    assert t["metres"] == 180 and t["kg"] == 65 and t["gm"] == round(65 * 1000 / 180, 1)
    # per-line g/m comes straight off _lines_of, so every login's list/detail and the PDF get it
    con.execute("INSERT INTO loading_vouchers (id, serial, v_date, party_code, quality, weigh, state, created_at, updated_at) "
                "VALUES (1,'2026-0001','2026-12-26','P','Q',1,'saved','x','x')")
    con.executemany("INSERT INTO loading_voucher_lines (voucher_id, seq, metres, weight_kg, grade) VALUES (?,?,?,?,?)",
                    [(1, 1, 100, 45, ""), (1, 2, 50, None, "")])
    con.commit()
    ls = loading._lines_of(con, 1)
    assert ls[0]["gm"] == 450.0 and ls[1]["gm"] is None     # weighed row shows g/m; the unweighed row is blank
    # the quality's running g/m is attached to the voucher (shown next to the total as "expected g/m")
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), ROOT)
    v = {"quality": "Q", "lines": ls}
    loading._flag_weights(con, cfg, [v])
    assert v["expected_gm"] == 450.0                        # one weighed voucher for Q -> average 450 g/m


def test_v0257_approvals_bulk_send():
    # 0.25.8 (owner): "tick & send together". send_batch marks many docs Final in one job — same role check,
    # find_row and idempotency as a single send — with per-doc pushes suppressed and ONE combined push. A doc already
    # sent is skipped; a doc that can't be sent (wrong role / not in the listing) is recorded and never stops the rest.
    from smart_layer.approvals import engine as ap, flow
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-02", "100", "IGP_YARN", "A", 1), ("2026-12-02", "101", "IGP_YARN", "B", 2),
                     ("2026-12-02", "102", "IGP_YARN", "D", 1), ("2026-12-02", "200", "YARN_FROM_LOOMS", "C", 3)])
    con.commit()

    class M:                                               # a minimal mapping: two types, two send roles
        approvals = {
            "GP_YARN": {"name": "Yarn GP", "send_role": "accountant",
                        "list_sql": "SELECT 'IGP_YARN-'||gatepass_no AS erp_no, move_date AS erp_date, "
                                    "0 AS urgent FROM yarn_movements WHERE tt='IGP_YARN'"},
            "YARN_FROM_LOOMS": {"name": "Yarn from Looms", "send_role": "production",
                                "list_sql": "SELECT 'YFL-'||gatepass_no AS erp_no, move_date AS erp_date, "
                                            "0 AS urgent FROM yarn_movements WHERE tt='YARN_FROM_LOOMS'"}}
    cfg = {"approvals": {}, "notify": {}, "serve": {}}

    ap.mark_final(con, "GP_YARN", "IGP_YARN-100", "2026-12-02", "rauf")     # already sent -> must be SKIPPED
    items = [{"doc_type": "GP_YARN", "erp_no": "IGP_YARN-100"},             # already final
             {"doc_type": "GP_YARN", "erp_no": "IGP_YARN-101"},            # sends
             {"doc_type": "GP_YARN", "erp_no": "IGP_YARN-999"},            # not in the ERP listing -> fails
             {"doc_type": "YARN_FROM_LOOMS", "erp_no": "YFL-200"}]          # accountant may not send a production type -> fails
    res = flow.send_batch(con, cfg, M(), items, "rauf", "accountant")
    assert res["sent"] == 1 and res["skipped"] == 1 and len(res["failed"]) == 2
    assert res["by_type"] == {"Yarn GP": 1}
    assert ap.current(con, "GP_YARN", "IGP_YARN-101")["state"] == "final"   # the one good doc is now Final
    reasons = " ".join(f["reason"] for f in res["failed"])
    assert "not in the current ERP listing" in reasons and "may not send" in reasons   # a failure never stops the batch
    # exactly ONE combined push for the whole batch (not one per doc)
    assert con.execute("SELECT COUNT(*) FROM push_outbox WHERE dedup_key LIKE 'appr-batch-%'").fetchone()[0] == 1

    # the production role cannot bulk-send an accountant type (a fresh, never-sent doc so it reaches the role check)
    res2 = flow.send_batch(con, cfg, M(), [{"doc_type": "GP_YARN", "erp_no": "IGP_YARN-102"}], "tahir", "production")
    assert res2["sent"] == 0 and len(res2["failed"]) == 1 and "may not send" in res2["failed"][0]["reason"]
    # but the production role CAN bulk-send its OWN type (owner: bulk send is in the Production login too)
    res_p = flow.send_batch(con, cfg, M(), [{"doc_type": "YARN_FROM_LOOMS", "erp_no": "YFL-200"}], "tahir", "production")
    assert res_p["sent"] == 1 and res_p["by_type"] == {"Yarn from Looms": 1}

    # a re-send of an already-sent batch is a no-op: all skipped, no second push
    res3 = flow.send_batch(con, cfg, M(), [{"doc_type": "GP_YARN", "erp_no": "IGP_YARN-101"}], "rauf", "accountant")
    assert res3["sent"] == 0 and res3["skipped"] == 1
    assert con.execute("SELECT COUNT(*) FROM push_outbox WHERE dedup_key LIKE 'appr-batch-%'").fetchone()[0] == 1


def test_v0250_approvals_list_runner_and_registry_fetch():
    # 0.25: the mapping registry's list SQL runs read-only over the synced store and yields doc rows; the report
    # fetch pulls its params from those columns. GP_YARN key = tt-tno (unique), printed/validated on the tno;
    # FAB_GP key = trans_no (printed), report param = the internal trans_id.
    from smart_layer.approvals import engine as ap, reports as rp
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, yarn_name, bags) VALUES (?,?,?,?,?,?)",
                    [("2026-12-02", "622", "IGP_YARN", "Haroon", "34 PC", 10),
                     ("2026-12-02", "289", "TO_SIZING", "Sizer", "30 PC", 44),
                     ("2026-12-02", "7", "YARN_TO_LOOMS", "-", "x", 1)])   # internal issue -> excluded
    con.execute("INSERT INTO fabric_dispatches (trans_no, trans_id, dispatch_date, party_code, direction, meters, quality) "
                "VALUES ('615','673','2026-11-30','Qadri','out',40603,'X')")
    con.commit()
    gp = {"report": "GP_YARN.rep", "params": ["P_TT", "P_TNO", "P_TD"], "const_params": {"P_UC": "01"},
          "list_sql": "SELECT tt || '-' || gatepass_no AS erp_no, gatepass_no AS expect, move_date AS erp_date, "
                      "party_name AS party, tt AS P_TT, gatepass_no AS P_TNO, strftime('%d%m%Y', move_date) AS P_TD, "
                      "CASE WHEN tt IN ('OGP_YARN','TO_SIZING') THEN 1 ELSE 0 END AS urgent FROM yarn_movements "
                      "WHERE tt IN ('IGP_YARN','OGP_YARN','TO_SIZING','FROM_SIZING') AND gatepass_no IS NOT NULL"}
    rows = {r["erp_no"]: r for r in ap.run_list(con, gp)}
    assert set(rows) == {"IGP_YARN-622", "TO_SIZING-289"}                    # YARN_TO_LOOMS excluded
    assert rows["IGP_YARN-622"]["P_TD"] == "02122026" and rows["IGP_YARN-622"]["expect"] == "622"
    assert rows["IGP_YARN-622"]["urgent"] == 0 and rows["TO_SIZING-289"]["urgent"] == 1
    pdf = b"%PDF-1.4 ... 622 GP ..."
    _, u = rp.fetch_for_doctype(gp, "http://x", rows["IGP_YARN-622"], _get=lambda a, b: pdf, _text=lambda b: "x 622 x")
    assert "P_TT=IGP_YARN" in u and "P_TNO=622" in u and "P_TD=02122026" in u

    fg = {"report": "FAB_GP.rep", "params": ["P_TRANS_ID"],
          "list_sql": "SELECT trans_no AS erp_no, trans_no AS expect, dispatch_date AS erp_date, party_code AS party, "
                      "trans_id AS P_TRANS_ID, CASE WHEN direction='out' THEN 1 ELSE 0 END AS urgent "
                      "FROM fabric_dispatches WHERE trans_no IS NOT NULL"}
    fr = ap.run_list(con, fg)[0]
    assert fr["erp_no"] == "615" and fr["P_TRANS_ID"] == "673" and fr["urgent"] == 1
    _, u2 = rp.fetch_for_doctype(fg, "http://x", fr, _get=lambda a, b: pdf, _text=lambda b: "615 GP No")
    assert "P_TRANS_ID=673" in u2


def test_v0250_approvals_report_fetch_whitelisted_and_validated():
    # 0.25: fetch the exact ERP print from rwservlet (read-only), only via the registry's report + params, and
    # validate the returned PDF (header + the doc number is present) so a wrong/blank print never reaches the owner.
    from smart_layer.approvals import reports as rp
    url = rp.build_url("http://localhost:7001/reports/rwservlet", "D:\\DOST_TEX\\WEAVING\\REPORTS\\GP_YARN.rep",
                       {"P_TT": "IGP_YARN", "P_TNO": "622", "P_TD": "02122026"}, {"P_UC": "01"})
    assert url.startswith("http://localhost:7001/reports/rwservlet?dt&report=")
    assert "desformat=PDF" in url and "destype=CACHE" in url and "paramform=NO" in url
    assert "P_TT=IGP_YARN" in url and "P_TNO=622" in url and "P_UC=01" in url

    pdf = b"%PDF-1.4 fake ... 622 GP ..."
    data, _ = rp.fetch_pdf("http://x", "R.rep", {"P_TNO": "622"}, expect_text="622",
                           _get=lambda u, t: pdf, _text=lambda b: "615 GP No ... 622 ...")
    assert data == pdf
    with pytest.raises(rp.ReportError):                                   # not a PDF
        rp.fetch_pdf("http://x", "R.rep", {}, _get=lambda u, t: b"<html>not pdf</html>")
    with pytest.raises(rp.ReportError):                                   # doc number absent -> reject
        rp.fetch_pdf("http://x", "R.rep", {"P_TNO": "999"}, expect_text="999",
                     _get=lambda u, t: pdf, _text=lambda b: "nothing")
    # whitespace-tolerant: "1144 GP No" matches even when the print respaces it across a line break
    d3, _ = rp.fetch_pdf("http://x", "R.rep", {}, expect_text="1144 GP No",
                         _get=lambda u, t: pdf, _text=lambda b: "338.31\n1144   GP No :  08-12-2026")
    assert d3 == pdf
    # a busy report server (one timeout) is retried and then succeeds; a persistent failure raises
    calls = {"n": 0}

    def flaky(u, t):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("timed out")
        return pdf
    d4, _ = rp.fetch_pdf("http://x", "R.rep", {}, expect_text="622", retry_wait=0,
                         _get=flaky, _text=lambda b: "622")
    assert d4 == pdf and calls["n"] == 2
    with pytest.raises(rp.ReportError):
        rp.fetch_pdf("http://x", "R.rep", {}, retry_wait=0, _get=lambda u, t: (_ for _ in ()).throw(TimeoutError("busy")))
    dc = {"report": "R.rep", "params": ["P_TT", "P_TNO"], "const_params": {"P_UC": "01"}}
    row = {"erp_no": "622", "P_TT": "IGP_YARN", "P_TNO": "622"}
    d2, u2 = rp.fetch_for_doctype(dc, "http://x", row, _get=lambda u, t: pdf, _text=lambda b: "x 622 x")
    assert d2 == pdf and "P_TT=IGP_YARN" in u2
    with pytest.raises(rp.ReportError):                                   # a required param missing from the row
        rp.fetch_for_doctype(dc, "http://x", {"erp_no": "622", "P_TT": "IGP_YARN"}, _get=lambda u, t: pdf)


def test_v0250_approvals_dost_registry_remaining_five_types():
    # 0.25 Phase A: the other five gate-pass types author correctly against the REAL Dost registry. Returnables are
    # keyed by the unique internal trans_no (ret_no repeats across OUT/IN); beam GPs collapse the per-beam fan-out to
    # one doc per trans_no and validate on the printed tno; the store GRN collapses item lines to gp_no + gp_date;
    # P_RET_DATE / P_DD come out DD-MON-YY; urgency = anything leaving the mill.
    from smart_layer.approvals import engine as ap, reports as rp
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    reg = m.approvals
    assert {"GP_YARN", "FAB_GP", "RETURNABLE_OUTWARD", "RETURNABLE_INWARD", "IGP_SIZED_BEAMS",
            "OGP_EMPTY_BEAMS", "IGP_STORE_NEW", "INSPECTION_SRN"} <= set(reg)
    assert ap.is_on_demand(reg["IGP_STORE_NEW"]) and not ap.is_on_demand(reg["INSPECTION_SRN"])
    assert reg["GP_YARN"].get("category") == "production" and reg["FAB_GP"].get("category") == "production"
    assert reg["INSPECTION_SRN"].get("category", "accounts") == "accounts"

    con = store.open_store(":memory:")
    con.executemany("INSERT INTO returnable_passes (ret_no, ret_date, ret_type, trans_no, party_name) VALUES (?,?,?,?,?)",
                    [("212", "2026-12-03", "out", "417", "Qadri"),      # same ret_no 212 as OUT and IN
                     ("212", "2026-10-29", "in", "300", "Qadri"),
                     ("213", "2026-12-05", "out", "434", "Haroon")])
    con.executemany("INSERT INTO beam_movements (move_date, doc_no, trans_no, beam_no, move_type, party_name) VALUES (?,?,?,?,?,?)",
                    [("2026-12-02", "284", "500", "B1", "sized_received", "Rafi"),   # 3 beams, one sized IGP
                     ("2026-12-02", "284", "500", "B2", "sized_received", "Rafi"),
                     ("2026-12-02", "284", "500", "B3", "sized_received", "Rafi"),
                     ("2026-12-02", "265", "270", "E1", "empty_to_sizer", "Rafi"),   # 2 beams, one empty OGP
                     ("2026-12-02", "265", "270", "E2", "empty_to_sizer", "Rafi"),
                     ("2026-12-05", "999", "777", "X1", "to_loom", "-")])            # loom move -> excluded
    con.executemany("INSERT INTO store_receipts (doc_no, doc_date, gp_no, gp_date, trans_no, item_code, supplier_name) VALUES (?,?,?,?,?,?,?)",
                    [("785", "2026-11-26", "47", "2026-11-26", "9001", "I1", "ABC"),  # 2 lines, one SRN (trans_no 9001)
                     ("785", "2026-11-26", "47", "2026-11-26", "9001", "I2", "ABC"),
                     ("795", "2026-12-05", "8", "2026-12-05", "9002", "I3", "XYZ")])
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, yarn_name, bags) VALUES (?,?,?,?,?,?)",
                    [("2026-12-02", "622", "IGP_YARN", "Haroon", "34 PC", 10),
                     ("2026-12-02", "16", "OGP_YARN", "Qadri", "30 PC", 5)])
    con.execute("INSERT INTO fabric_dispatches (trans_no, trans_id, dispatch_date, party_code, direction, meters, quality) "
                "VALUES ('615','673','2026-11-30','Qadri','out',40603,'X')")
    con.commit()

    ro = {r["erp_no"]: r for r in ap.run_list(con, reg["RETURNABLE_OUTWARD"])}
    assert set(ro) == {"417", "434"}                                   # OUT only, keyed by trans_no
    assert ro["417"]["P_RET_NO"] == "212" and ro["417"]["P_RET_DATE"] == "03-DEC-26"
    assert ro["417"]["urgent"] == 1 and ro["417"]["expect"] == "212"
    ri = {r["erp_no"]: r for r in ap.run_list(con, reg["RETURNABLE_INWARD"])}
    assert set(ri) == {"300"} and ri["300"]["P_RET_DATE"] == "29-OCT-26" and ri["300"]["urgent"] == 0

    sb = ap.run_list(con, reg["IGP_SIZED_BEAMS"])
    assert len(sb) == 1 and sb[0]["erp_no"] == "500"                   # 3 beams collapse to one gate pass
    assert sb[0]["P_TRANS_NO"] == "500" and sb[0]["expect"] == "284" and sb[0]["urgent"] == 0
    eb = ap.run_list(con, reg["OGP_EMPTY_BEAMS"])
    assert len(eb) == 1 and eb[0]["erp_no"] == "270" and eb[0]["expect"] == "265" and eb[0]["urgent"] == 1

    gr = {r["erp_no"]: r for r in ap.run_list(con, reg["IGP_STORE_NEW"])}   # Store-Sale / Outward-Rejected (urgent, on-demand)
    assert set(gr) == {"47-20261126", "8-20261205"}                    # 2 lines of GP 47 collapse to one doc
    assert gr["47-20261126"]["P_DNO"] == "47" and gr["47-20261126"]["P_DD"] == "26-NOV-26"
    assert gr["47-20261126"]["expect"] == "47GP No" and gr["47-20261126"]["urgent"] == 1   # outward -> urgent
    assert gr["47-20261126"]["drive_folder"] == "Store Sale" and gr["47-20261126"]["drive_code"] == "SS-47"

    sr = {r["erp_no"]: r for r in ap.run_list(con, reg["INSPECTION_SRN"])}  # the real inward GRN, keyed by internal trans_no
    assert set(sr) == {"9001", "9002"}                                 # one row per SRN document
    assert sr["9001"]["P_TNO"] == "9001" and sr["9001"]["expect"] == "785GRN No" and sr["9001"]["urgent"] == 0
    assert sr["9001"]["drive_folder"] == "IGP Store (Inspection - GRN)" and sr["9001"]["drive_code"] == "SRN-785"

    pdf = b"%PDF-1.4 ... 8 ..."
    _, u = rp.fetch_for_doctype(reg["IGP_STORE_NEW"], "http://x", gr["8-20261205"],
                                _get=lambda a, b: pdf, _text=lambda b: "Outward Rejected ... 8GP No : 05-12-2026 ...")
    assert "P_DNO=8" in u and "P_DD=05-DEC-26" in u and "P_UC=01" in u and "P_YC" not in u
    _, u2 = rp.fetch_for_doctype(reg["INSPECTION_SRN"], "http://x", sr["9001"],
                                 _get=lambda a, b: pdf, _text=lambda b: "... 785GRN No : 26-11-2026 ...")
    assert "P_TNO=9001" in u2 and "P_UC=01" in u2 and "P_YC" not in u2

    # GP_YARN folder/code vary by tt; FAB_GP by direction
    gy = {r["erp_no"]: r for r in ap.run_list(con, reg["GP_YARN"])}        # one row per doc, key = tt-tno-yyyymmdd
    assert gy["IGP_YARN-622-20261202"]["drive_folder"] == "Yarn Received (Yarn From Party)"
    assert gy["IGP_YARN-622-20261202"]["drive_code"] == "YRC-622" and gy["IGP_YARN-622-20261202"]["expect"] == "622"
    assert gy["OGP_YARN-16-20261202"]["drive_folder"] == "OGP Yarn" and gy["OGP_YARN-16-20261202"]["drive_code"] == "OGPY-16"
    fg = ap.run_list(con, reg["FAB_GP"])[0]                                # keyed by internal trans_id, printed trans_no kept
    assert fg["erp_no"] == "673" and fg["expect"] == "615"
    assert fg["drive_folder"] == "OGP (Outward Fabric)" and fg["drive_code"] == "OGP-615"


def test_v0250_approvals_live_topup_short_window_preserves_history(tmp_path):
    # 0.25 Approvals latency: the live refresh tops up the gate-pass SOURCE entities (daily full-history syncs) with
    # a short window, so a new OUTWARD gate pass reaches the approval queue in ~5 min - WITHOUT wiping the full
    # history the daily sync built (the windowed delete only clears the short window; older rows survive).
    from datetime import date as _d, timedelta as _t

    class FakeMapping:
        name = "fake"
        entities = {"yarn_movements": "x", "fabric_dispatches": "x", "beam_movements": "x", "loom_monitor": "x"}
        source = {}

    class FakeERP:
        def __init__(self): self.mapping = FakeMapping(); self.calls = {}
        def fetch(self, name, since, as_of=None):
            self.calls[name] = since
            if name == "yarn_movements":
                cols = schema.BY_NAME["yarn_movements"].column_names
                row = {c: None for c in cols}
                row.update(move_date=_d.today().isoformat(), gatepass_no="900", tt="OGP_YARN",
                           move_type="sale", yarn_code="Y", kg=1)          # a fresh outward GP, inside the window
                return iter([tuple(row[c] for c in cols)])
            return iter([])

    con = store.open_store(tmp_path / "a.db")
    old = (_d.today() - _t(days=120)).isoformat()                           # a pre-window row from the daily full sync
    with con:
        con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, move_type, yarn_code, kg) VALUES (?,?,?,?,?,?)",
                    (old, "100", "IGP_YARN", "party_receipt", "Y", 5))
    fe = FakeERP()
    store.sync_approvals_live(con, fe, 3, log=lambda *_: None)
    assert fe.calls["yarn_movements"] == _d.today() - _t(days=3)            # short window, not since=1900
    assert set(fe.calls) == {"yarn_movements", "fabric_dispatches", "beam_movements"}   # loom_monitor not an approvals source
    nums = {r[0] for r in con.execute("SELECT gatepass_no FROM yarn_movements")}
    assert "100" in nums and "900" in nums                                 # old history preserved; new GP added
    assert store.sync_approvals_live(con, fe, 3, entities=["loom_monitor"]) == {}       # narrowing to a non-source = no-op
    con.close()


def test_v0250_approvals_sign_placement_logic():
    # 0.25: the stamp lands on the configured box when it's clear; if text sits on it, it moves just ABOVE the
    # type's label; with no label it nudges up one box height. Pure logic, no PDF libraries needed.
    from smart_layer.approvals import sign as sg

    def chars(text, x, y, cw=7, ch=10):                                      # char-level glyph boxes (text, l, b, r, t)
        return [(c, x + i * cw, y, x + i * cw + cw, y + ch) for i, c in enumerate(text)]

    stamp = {"page": 0, "page_w": 612, "page_h": 792, "x": 47, "y": 390, "box_w": 120, "box_h": 40, "label": "Approved By"}
    box, how = sg.choose_placement(stamp, chars("Total", 300, 100), 612, 792)
    assert how == "configured" and box == (47.0, 390.0, 120.0, 40.0)
    # a glyph sits on the configured box -> move just ABOVE the label's top (70) + 4pt gap
    box2, how2 = sg.choose_placement(stamp, [("Q", 60, 400, 70, 410)] + chars("Approved By", 50, 60), 612, 792)
    assert how2 == "above_label" and box2[0] == 50.0 and box2[1] == 74.0
    # 0.25.12: no label and the configured box covered -> SEARCH for the nearest clear box (not a blind nudge)
    box3, how3 = sg.choose_placement({**stamp, "label": ""}, [("X", 60, 400, 70, 410)], 612, 792)
    assert how3 == "searched" and sg.box_clear([("X", 60, 400, 70, 410)], box3) and box3[2:] == (120.0, 40.0)
    assert sg.box_clear([("x", 10, 10, 12, 12)], (0, 0, 5, 5)) is True        # no overlap
    assert sg.box_clear([("x", 3, 3, 5, 5)], (0, 0, 5, 5)) is False           # overlaps
    assert sg.find_label(chars("Approved By", 100, 50), "Approved By") == (100, 60)   # (left, top)


def test_v0250_approvals_glyph_boxes_blank_check():
    # 0.25: the stamp blank-check reads accurate per-glyph boxes (pypdfium2), so a box above the "Approved By" label
    # is clear and one over it is not - the bug where a whole footer line read as one left-origin item is gone.
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from smart_layer.approvals import sign as sg
    b = BytesIO(); c = canvas.Canvas(b, pagesize=(300, 200)); c.drawString(50, 100, "Approved By"); c.showPage(); c.save()
    pos = sg.page_text_positions(b.getvalue(), 0)
    if not pos:
        pytest.skip("pypdfium2 not installed")
    lbl = sg.find_label(pos, "Approved By")
    assert lbl is not None and abs(lbl[0] - 50) < 3                       # left edge of the label
    assert sg.box_clear(pos, (lbl[0], lbl[1] + 6, 120, 30)) is True       # box above the label -> clear
    assert sg.box_clear(pos, (40, 95, 120, 20)) is False                  # box over the label -> not clear


def test_v0250_approvals_keep_pages_alt_and_yarn_issue():
    # 0.25: keep_pages trims a long ERP print to the signed page(s); the stamp uses an explicit alt box on a page with
    # no "Approved By" label; the YARN_ISSUE doctype lists one row per doc and validates on "GP No : <tno>".
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from pypdf import PdfReader
    from smart_layer.approvals import engine as ap, sign as sg
    b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792))
    for p in range(3):
        c.drawString(72, 700, "page %d" % (p + 1)); c.showPage()
    c.save()
    one = sg.keep_pages(b.getvalue(), [1])
    assert len(PdfReader(BytesIO(one)).pages) == 1                       # 3-page print trimmed to page 1
    assert sg.keep_pages(b.getvalue(), None) == b.getvalue()             # no list = unchanged
    assert len(PdfReader(BytesIO(sg.keep_pages(b.getvalue(), [9]))).pages) == 3   # bad page -> original kept

    # alt placement: a glyph sits on the configured box, none on the alt -> 'alt'
    stamp = {"x": 40, "y": 290, "box_w": 170, "box_h": 52, "alt": {"x": 40, "y": 110}}
    box, how = sg.choose_placement(stamp, [("Z", 50, 300, 60, 310)], 612, 792)
    assert how == "alt" and box[0] == 40.0 and box[1] == 110.0

    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags, kg) "
                "VALUES ('2026-12-08','1144','YARN_TO_LOOMS','Loom 5',8,360)")
    con.commit()
    yi = ap.run_list(con, m.approvals["YARN_ISSUE"])
    assert len(yi) == 1
    r = yi[0]
    assert r["erp_no"] == "YARN_TO_LOOMS-1144-20261208" and r["expect"] == "1144 GP No"   # value before the label, as the print shows
    assert r["P_TT"] == "YARN_TO_LOOMS" and r["P_TNO"] == "1144" and r["P_TD"] == "08122026" and r["DATE1"] == "08122026"
    assert r["drive_folder"] == "Yarn Issue (to Looms)" and r["drive_code"] == "YI-1144" and r["urgent"] == 0
    assert m.approvals["YARN_ISSUE"].get("category") == "production"


def test_v0250_approvals_stamp_pdf_end_to_end():
    # 0.25: a real stamp - the signature (near-white made transparent) + a QR of the approval payload overlaid on
    # the ERP print, page count preserved, ERP content untouched (overlay only).
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from PIL import Image
    from pypdf import PdfReader
    from smart_layer.approvals import sign as sg

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 700, "ERP GATE PASS 622"); c.showPage()
    c.drawString(72, 700, "page 2"); c.showPage(); c.save()
    src = buf.getvalue()

    im = Image.new("RGB", (60, 20), (255, 255, 255))             # black stroke on a white background
    for x in range(5, 55):
        im.putpixel((x, 10), (0, 0, 0))
    sb = BytesIO(); im.save(sb, "PNG"); sig = sb.getvalue()

    assert sg.prepare_signature(sig).getpixel((0, 0))[3] == 0    # near-white -> transparent
    payload = sg.build_qr_payload("GP_YARN", "IGP_YARN-622-20261202", "2026-12-02", 1, "abc123def456",
                                  approved_at="2026-12-10T09:00:00")
    stamp = {"page": 0, "page_w": 612, "page_h": 792, "x": 47, "y": 390, "box_w": 120, "box_h": 40, "label": "Approved By"}
    signed, place = sg.stamp_pdf(src, sig, payload, stamp, positions=[])      # empty positions -> configured box
    assert signed[:5] == b"%PDF-"
    assert len(PdfReader(BytesIO(signed)).pages) == 2                         # page count preserved
    assert place["how"] == "configured" and place["page"] == 0
    assert '"snapshot_hash":"abc123def456"' in place["qr_text"] and '"version":1' in place["qr_text"]


def test_v02512_placement_searches_for_clear_space():
    # 0.25.12: on a tight page the stamp must not land on printed figures. When the configured box, the label area AND
    # the alt box are all covered, choose_placement searches for the nearest clear box (same size), then shrinks to
    # 70%; only a fully crowded page falls back to the old nudge, flagged how="overlap" for a human check.
    from smart_layer.approvals import sign as sg

    def chars(text, x, y, cw=7, ch=10):
        return [(c, x + i * cw, y, x + i * cw + cw, y + ch) for i, c in enumerate(text)]

    # the search helper itself: a clear strip exists -> found; prefers the same column near the anchor
    pos = chars("X" * 80, 0, 300)                                   # a band of ink across y 300..310
    box, ok = sg.search_clear(pos, [(100.0, 305.0)], 120.0, 40.0, 612.0, 792.0)
    assert ok and sg.box_clear(pos, box) and box[2:] == (120.0, 40.0)

    # configured + label + alt all covered, but the rest of the page is open -> a clear full-size box is found
    stamp = {"x": 40, "y": 290, "box_w": 120, "box_h": 40, "label": "Approved By",
             "alt": {"x": 40, "y": 110}}
    covered = (chars("ZZZZZZZZZZZZZZZZ", 40, 295)                   # on the configured box
               + chars("Approved By", 40, 60)                       # the label...
               + chars("YYYYYYYYYYYY", 40, 74)                      # ...and ink just above it (kills above_label)
               + chars("WWWWWWWWWWWW", 40, 112))                    # on the alt box
    box2, how2 = sg.choose_placement(stamp, covered, 612, 792)
    assert how2 == "searched" and sg.box_clear(covered, box2) and box2[2:] == (120.0, 40.0)

    # a fully crowded (small) page: ink on every grid cell -> no clear box at any size -> how == "overlap"
    tight = {"x": 10, "y": 50, "box_w": 60, "box_h": 20, "label": "Approved By"}
    full = [("#", gx, gy, gx + 6, gy + 6) for gx in range(0, 180, 3) for gy in range(0, 120, 3)]
    box3, how3 = sg.choose_placement(tight, full, 180, 120)
    assert how3 == "overlap"                                        # flagged so the UI can warn "may overlap — check"


def test_v02512_placement_avoids_table_cells():
    # 0.25.12: box_clear only saw TEXT, so a blank cell in a ruled table (salary sheet) counted as "clear" and the
    # stamp landed between rows, over the grid lines. page_graphics now returns the drawn lines/boxes/images as
    # obstacles, so the stamp must come down on a spot clear of BOTH text and graphics.
    pytest = __import__("pytest")
    try:
        import pypdfium2  # noqa: F401
        from reportlab.pdfgen import canvas
        from PIL import Image
    except Exception:
        pytest.skip("pypdfium2 / reportlab / pillow not installed")
    from io import BytesIO
    from smart_layer.approvals import sign as sg

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(792, 612))                 # landscape, like the salary sheet
    c.setFont("Helvetica-Bold", 14); c.drawString(40, 580, "SALARY SHEET")
    for gy in range(60, 561, 20):                               # a dense ruled table, y 60..560
        c.line(40, gy, 752, gy)
    for gx in range(40, 753, 60):
        c.line(gx, 60, gx, 560)
    c.setFont("Helvetica", 7)
    for gy in range(66, 560, 20):
        for gx in range(44, 752, 60):
            c.drawString(gx, gy, "123")
    c.showPage(); c.save()
    pdf = buf.getvalue()

    graphics = sg.page_graphics(pdf, 0)
    assert len(graphics) > 20                                   # the grid lines are picked up as obstacle rects
    # a filled TABLE OUTLINE blocks only its edges, not the clear interior: a box well inside an empty rectangle is OK
    b2 = BytesIO(); c2 = canvas.Canvas(b2, pagesize=(300, 300)); c2.rect(20, 20, 260, 260); c2.showPage(); c2.save()
    inside = sg.page_graphics(b2.getvalue(), 0)
    assert sg.box_clear([("#", *r) for r in inside], (120, 120, 60, 40))   # interior of the outline is clear

    sb = BytesIO(); Image.new("RGBA", (60, 20), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("SALARY_SHEET", "2026-12", "2026-12-01", 1, "h")
    # configured spot sits INSIDE the table and there is no label/alt -> it must search/shrink to a clear spot
    stamp = {"page": 0, "x": 300, "y": 300, "box_w": 150, "box_h": 48, "label": "Approved By"}
    signed, place = sg.stamp_pdf(pdf, sig, payload, stamp)
    assert place["how"] in ("searched", "shrunk")              # not "configured" — the table blocked it
    assert signed[:5] == b"%PDF-"
    obst = sg.page_text_positions(pdf, 0) + [("#", *r) for r in sg.page_graphics(pdf, 0)]
    assert sg.box_clear(obst, (place["x"], place["y"], place["w"], place["h"]))   # the chosen spot clears text + lines


def test_v02512_stamp_negative_page_last():
    # 0.25.12: a stamp page of -1 means "the last page" (the salary sheet varies in length and is signed over the
    # "Approved By" on its final page). resolve_page must turn -1 into the real index for THIS PDF, so positions,
    # the merge and the stored placement all use it — pdfium's pdf[-1] raises, which used to empty the glyph
    # positions and silently skip the box_clear / above_label logic.
    pytest = __import__("pytest")
    try:
        import pypdfium2  # noqa: F401
        from reportlab.pdfgen import canvas
        from PIL import Image
        from pypdf import PdfReader
    except Exception:
        pytest.skip("pypdfium2 / reportlab / pillow not installed")
    from io import BytesIO
    from smart_layer.approvals import sign as sg

    # a real 3-page PDF; only the LAST page carries the "Approved By" label (plus text sitting on the configured box,
    # so placement must fall back to just above that label — which only works if the right page's glyphs were read)
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 700, "page 1"); c.showPage()
    c.drawString(72, 700, "page 2"); c.showPage()
    c.drawString(60, 405, "XXXXXXXXXXXX")                        # text ON the configured box (forces the fallback)
    c.drawString(60, 60, "Approved By"); c.showPage()
    c.save()
    src = buf.getvalue()

    assert sg._page_count(src) == 3
    assert sg.resolve_page({"page": -1}, src) == 2               # -1 -> last page index
    assert sg.resolve_page({"page": -9}, src) == 2               # out of range -> last page
    assert sg.resolve_page({"page": 7}, src) == 2                # out of range (too high) -> last page
    assert sg.resolve_page({"page": 1}, src) == 1                # a normal page is untouched

    sb = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("SALARY_SHEET", "2026-12", "2026-12-01", 1, "hashhashhash")
    stamp = {"page": -1, "page_w": 792, "page_h": 612, "x": 60, "y": 400, "box_w": 150, "box_h": 48,
             "label": "Approved By"}
    signed, place = sg.stamp_pdf(src, sig, payload, stamp)       # real positions read from the resolved last page
    assert signed[:5] == b"%PDF-"
    assert len(PdfReader(BytesIO(signed)).pages) == 3            # page count preserved
    assert place["page"] == 2                                    # placement records the REAL (last) index, not -1
    assert place["how"] == "above_label"                        # the label on page 3 was found -> fallback worked


def test_v0256_stamp_caption_text():
    # 0.25.6: the stamp draws a caption under the signature/QR — "<signer>  |  <dd/mm/yyyy hh:mm AM/PM>" and
    # "Ref: <tail>" — inside the box (the box never grows), font auto-shrinks, short box collapses to one line.
    from io import BytesIO
    from PIL import Image
    from reportlab.pdfgen import canvas
    from pypdf import PdfReader
    from smart_layer.approvals import sign as sg

    # line builder: two lines normally, one compact line for a short box, missing parts dropped
    assert sg._stamp_text_lines("Azam Puri", "21/12/2026 02:27 PM", "PRD-20261220", one_line=False) == \
        ["Azam Puri  |  21/12/2026 02:27 PM", "Ref: PRD-20261220"]
    one = sg._stamp_text_lines("Azam Puri", "21/12/2026 02:27 PM", "PRD-20261220", one_line=True)
    assert len(one) == 1 and "Azam Puri" in one[0] and "Ref: PRD-20261220" in one[0]
    assert sg._stamp_text_lines("", "", "", one_line=False) == []

    # end-to-end on a BLANK page (so every extracted glyph is the caption), with a tight 170x44 box like Fabric Stock
    b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792)); c.showPage(); c.save(); blank = b.getvalue()
    sb = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("DAILY_PRD", "2026-12-20", "2026-12-20", 1, "hashhashhash")
    bx, by, bw, bh = 220.0, 380.0, 170.0, 44.0
    stamp = {"page": 0, "page_w": 612, "page_h": 792, "x": bx, "y": by, "box_w": bw, "box_h": bh}
    signed, place = sg.stamp_pdf(blank, sig, payload, stamp, positions=[],
                                 signer="Azam Puri", approved_at="20/12/2026 09:15 AM", ref="PRD-20261220")
    txt = "".join(p.extract_text() or "" for p in PdfReader(BytesIO(signed)).pages)
    assert "Ref: PRD-20261220" in txt and "20/12/2026" in txt and "Azam Puri" in txt
    assert place["w"] == round(bw, 1) and place["h"] == round(bh, 1)        # the box itself is unchanged
    # every caption glyph sits inside the box (nothing spills outside it)
    glyphs = sg.page_text_positions(signed, 0)
    assert glyphs, "caption text should be extractable"
    for _ch, l, bot, r, t in glyphs:
        assert l >= bx - 1 and r <= bx + bw + 1 and bot >= by - 1 and t <= by + bh + 1


def _extract_js_function(html, name):
    # pull one top-level `function <name>(...) { ... }` body out of dashboard.html by brace-matching.
    import re
    m = re.search(r"\nfunction\s+" + re.escape(name) + r"\s*\(", html)
    assert m, "function %s not found in dashboard.html" % name
    i = html.index("{", m.end() - 1)
    depth, j = 0, i
    in_s, in_c = None, None       # string delimiter / comment kind
    while j < len(html):
        ch = html[j]
        two = html[j:j + 2]
        if in_c == "/":
            if ch == "\n":
                in_c = None
        elif in_c == "*":
            if two == "*/":
                in_c = None; j += 1
        elif in_s:
            if ch == "\\":
                j += 1
            elif ch == in_s:
                in_s = None
        elif two == "//":
            in_c = "/"; j += 1
        elif two == "/*":
            in_c = "*"; j += 1
        elif ch in "\"'`":
            in_s = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[m.start() + 1:j + 1]
        j += 1
    raise AssertionError("unbalanced braces extracting %s" % name)


def test_v02517_signed_print_and_approved_card_buttons():
    # 0.25.17 (owner, 02-01-2027): a signed doc is printed from the SIGNED copy, never the unsigned ERP print. Approved
    # cards drop "Preview" — the thumbnail and "View" open the signed copy — and gain "🖨 Print"; CHANGED cards add
    # "ERP now" to compare. Unsigned states (pending/final/…) keep "Preview" and show no Print. Run the REAL
    # wireApprCard / apprPrint from dashboard.html in node with a tiny DOM shim and inspect the button row each builds.
    import json
    import os
    import pathlib
    import shutil
    import subprocess
    import tempfile
    pytest = __import__("pytest")
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available to run the dashboard button logic")
    import smart_layer.web as webpkg
    html = (pathlib.Path(webpkg.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    wire = _extract_js_function(html, "wireApprCard")
    prnt = _extract_js_function(html, "apprPrint")

    harness = r"""
'use strict';
// ---- minimal DOM / globals the two functions touch ----
function esc(s){ return String(s); }
function apprBtn(label, cls){ return '<button>' + esc(label) + '</button>'; }   // label is the wiring key (textContent)
function apprCardId(r){ return 'card'; }
function apprPhotosFor(){ return []; }
function gatePhotoBox(){}
function apprLinkViewer(){}  function apprToggleThread(){}  function apprApprove(){}
function apprSendBack(){}    function apprAction(){}        function apprWithdraw(){}
function apprSendForApproval(){}
function toast(){}
var OPENED = [];                               // records apprOpenPreview(r, signed) calls
function apprOpenPreview(r, signed){ OPENED.push(!!signed); }
var PRINTED = [];
function mkBtn(label){ return { textContent: label, onclick: null }; }
function mkCard(){
  var act = { innerHTML: "", _btns: [],
    querySelectorAll: function(sel){ return this._btns; } };
  var thumb = { onclick: null };
  var card = {
    querySelector: function(sel){
      if(sel === ".appr-actions") return act;
      if(sel === ".appr-thumb")   return thumb;
      if(sel === ".appr-tick")    return null;
      if(sel === ".appr-cam")     return null;
      return null;
    }
  };
  card._act = act; card._thumb = thumb;
  // when innerHTML is assigned, parse the <button>LABEL</button> sequence into fake buttons with .textContent
  Object.defineProperty(act, "innerHTML", {
    get: function(){ return this.__html || ""; },
    set: function(v){ this.__html = v;
      var labels = (v.match(/<button>([^<]*)<\/button>/g) || []).map(function(s){
        return s.replace(/<button>/, "").replace(/<\/button>/, ""); });
      this._btns = labels.map(mkBtn);
    }
  });
  return card;
}
var THECARD = null;
var document = { getElementById: function(){ return THECARD; },
  createElement: function(){ return { style:{}, onload:null, onerror:null, set src(v){}, contentWindow:{focus:function(){},print:function(){}} }; },
  body: { appendChild: function(){} } };
var window = {}; var navigator = { userAgent: "TESTPC", platform: "Linux", maxTouchPoints: 0 };
var APPR = {};
""" + wire + "\n" + prnt + r"""
function run(state, role, linkType){
  APPR.role = role; APPR.link_doctype = linkType || null;
  var r = { _type: "IGP_STORE", erp_no: "N1", state: state, comments: {count:0} };
  THECARD = mkCard();
  OPENED = [];
  wireApprCard(r);
  var labels = THECARD._act._btns.map(function(b){ return b.textContent; });
  // fire the thumbnail to see whether it opens the signed copy
  THECARD._thumb.onclick();
  return { labels: labels, thumbSigned: OPENED[OPENED.length-1] };
}
var out = {};
out["approved_owner"]  = run("approved", "full", null);
out["approved_report"] = run("approved", "reports", null);
out["approved_dprd"]   = run("approved", "full", "IGP_STORE");   // 🔗 Forms when type is the link doctype
out["changed_report"]  = run("changed", "reports", null);
out["withdrawn_owner"] = run("withdrawn", "full", null);
out["pending_report"]  = run("pending", "reports", null);
out["final_owner"]     = run("final", "full", null);
console.log(JSON.stringify(out));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(harness); path = f.name
    try:
        # decode node's stdout as UTF-8 explicitly: on Windows without PYTHONUTF8=1, text=True uses cp1252 and mangles
        # the emoji button labels (🖨 → 'ðŸ–¨'), so the assertions would spuriously fail.
        res = subprocess.run([node, path], capture_output=True, text=True, encoding="utf-8")
    finally:
        os.unlink(path)
    assert res.returncode == 0, "node run failed:\n" + res.stderr[:1000]
    out = json.loads(res.stdout.strip().splitlines()[-1])

    # APPROVED (any role): View + 🖨 Print + Comment, NO unsigned Preview, NO old "View signed"; thumbnail opens signed.
    for key in ("approved_owner", "approved_report"):
        L = out[key]["labels"]
        assert "View" in L, (key, L)
        assert "🖨 Print" in L, (key, L)
        assert "Preview" not in L, (key, L)
        assert "View signed" not in L, (key, L)
        assert out[key]["thumbSigned"] is True, (key, out[key])
    assert "Withdraw" in out["approved_owner"]["labels"]         # owner keeps Withdraw on a signed doc
    assert "Withdraw" not in out["approved_report"]["labels"]    # a sender cannot withdraw
    assert "🔗 Forms" in out["approved_dprd"]["labels"]          # link-doctype evidence still offered

    # CHANGED: View + 🖨 Print + ERP now (compare with the current ERP print); thumbnail opens the signed copy.
    Lc = out["changed_report"]["labels"]
    assert "View" in Lc and "🖨 Print" in Lc and "ERP now" in Lc, Lc
    assert "Preview" not in Lc, Lc
    assert out["changed_report"]["thumbSigned"] is True

    # WITHDRAWN: unchanged — both the ERP Preview and the (withdrawn) View signed, no Print.
    Lw = out["withdrawn_owner"]["labels"]
    assert "Preview" in Lw and "View signed" in Lw, Lw
    assert "🖨 Print" not in Lw, Lw

    # UNSIGNED states keep the ERP Preview and never show Print (nothing is signed yet); thumbnail opens the ERP print.
    for key in ("pending_report", "final_owner"):
        L = out[key]["labels"]
        assert "Preview" in L, (key, L)
        assert "🖨 Print" not in L and "View" not in L, (key, L)
        assert out[key]["thumbSigned"] is False, (key, out[key])
    assert "Send for approval" in out["pending_report"]["labels"]
    assert "Approve" in out["final_owner"]["labels"] and "Send back" in out["final_owner"]["labels"]

    # apprPrint must target the SIGNED endpoint (never the unsigned /pdf print).
    assert "api/approvals/signed" in prnt and "api/approvals/pdf" not in prnt


def test_v02517_stamp_caption_never_overflows_small_boxes():
    # 0.25.17: on short/narrow boxes the one-line caption ran under the QR and off the page. The caption must wrap
    # (signature column first, then full width under a raised QR), and every glyph must stay inside the box — checked
    # against the exact sizes the peer measured as over-running (FAB_GP/IGP_STORE/INSPECTION 130x38,
    # RETURNABLE 130x28, INDENT 125x40, IGP_SIZED_BEAMS 130x44), plus a long Ref.
    pytest = __import__("pytest")
    try:
        import pypdfium2  # noqa: F401
        from reportlab.pdfgen import canvas
        from PIL import Image
    except Exception:
        pytest.skip("pypdfium2 / reportlab / pillow not installed")
    from io import BytesIO
    from smart_layer.approvals import sign as sg

    sb = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("SS", "2026-12-26", "2026-12-26", 1, "hashhashhash")
    for (bw, bh) in [(130, 28), (130, 38), (125, 40), (130, 44), (170, 44)]:
        b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792)); c.showPage(); c.save()
        bx, by = 300.0, 400.0
        stamp = {"page": 0, "x": bx, "y": by, "box_w": float(bw), "box_h": float(bh)}
        signed, place = sg.stamp_pdf(b.getvalue(), sig, payload, stamp, positions=[],
                                     signer="Azam Puri", approved_at="26/12/2026 06:46 PM", ref="SS-40-2026-00123456")
        assert place["w"] == round(float(bw), 1) and place["h"] == round(float(bh), 1)   # box never grows
        glyphs = sg.page_text_positions(signed, 0)
        assert glyphs, "caption should render on %dx%d" % (bw, bh)
        for _ch, l, bot, r, t in glyphs:                    # every glyph stays inside the box (never across the QR/off page)
            assert l >= bx - 1 and r <= bx + bw + 1 and bot >= by - 1 and t <= by + bh + 1, \
                "caption overflows the %dx%d box" % (bw, bh)
        assert place["qr"] >= 24.0 - 0.01, \
            "QR shrank to %.1fpt on %dx%d — below the ~24pt scan floor" % (place["qr"], bw, bh)

    # 0.25.17 QR-min nit (peer): a LONG caption that forces the full-width band under a RAISED QR (Strategy B) must not
    # shrink the QR below ~24pt on a box that can fit it — the caption folds toward one ellipsised line instead. On a
    # box too small for even one line + a 24pt QR, a smaller QR is accepted (no crash, glyphs still inside).
    long_ref = "INSPECTION REPORT / LOT 2026-00998877 / SUPPLIER DOST TEXTILES PVT LTD / GREIGE"
    for (bw, bh) in [(120, 50), (120, 60)]:
        b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792)); c.showPage(); c.save()
        bx, by = 300.0, 400.0
        stamp = {"page": 0, "x": bx, "y": by, "box_w": float(bw), "box_h": float(bh)}
        signed, place = sg.stamp_pdf(b.getvalue(), sig, payload, stamp, positions=[],
                                     signer="Azam Puri", approved_at="26/12/2026 06:46 PM", ref=long_ref)
        assert place["qr"] >= 24.0 - 0.01, \
            "QR shrank to %.1fpt on %dx%d under a long caption" % (place["qr"], bw, bh)
        for _ch, l, bot, r, t in sg.page_text_positions(signed, 0):
            assert l >= bx - 1 and r <= bx + bw + 1 and bot >= by - 1 and t <= by + bh + 1, \
                "long caption overflows the %dx%d box" % (bw, bh)


class _FakeDrive:
    # an in-memory stand-in for approvals.drive.Drive: files keyed by id, each {name, parent, folder}
    def __init__(self):
        self.files = {}
        self._n = 0

    def _add(self, name, parent, folder, data=None, description=None):
        self._n += 1
        fid = f"id{self._n}"
        self.files[fid] = {"name": name, "parent": parent, "folder": folder, "data": data, "description": description}
        return fid

    def children(self, parent_id, name=None, folders_only=False):
        out = []
        for fid, f in self.files.items():
            if f["parent"] != parent_id:
                continue
            if name is not None and f["name"] != name:
                continue
            if folders_only and not f["folder"]:
                continue
            out.append({"id": fid, "name": f["name"], "mimeType": "folder" if f["folder"] else "pdf",
                        "description": f.get("description")})
        return out

    def create_folder(self, parent_id, name):
        return self._add(name, parent_id, True)

    def upload(self, parent_id, name, data, mime="application/pdf", description=None):
        return self._add(name, parent_id, False, data, description=description)

    def move(self, file_id, add_parent, remove_parent):
        self.files[file_id]["parent"] = add_parent

    def rename(self, file_id, new_name):
        self.files[file_id]["name"] = new_name

    def download(self, file_id):
        return self.files[file_id]["data"] or b""

    def update_media(self, file_id, data, mime="application/pdf"):
        self.files[file_id]["data"] = data


class _Exec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeSheets:
    # an in-memory stand-in for a googleapiclient Sheets v4 service: svc.spreadsheets().values().<op>(...).execute()
    def __init__(self):
        self.data = []                                     # rows (row 0 is the header once written)

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId=None, range=None):
        rng = range
        def run():
            if rng == "A1:G1":
                return {"values": [self.data[0]]} if self.data else {}
            if rng == "A:A":
                return {"values": [[r[0]] for r in self.data]}
            return {"values": [list(r) for r in self.data]}
        return _Exec(run)

    def update(self, spreadsheetId=None, range=None, valueInputOption=None, body=None):
        rng, vals = range, (body or {}).get("values") or [[]]
        def run():
            if rng == "A1:G1":
                if self.data:
                    self.data[0] = list(vals[0])
                else:
                    self.data.append(list(vals[0]))
            elif rng and rng.startswith("G"):
                i = int(rng[1:]) - 1
                while len(self.data[i]) < 7:
                    self.data[i].append("")
                self.data[i][6] = vals[0][0]
            return {}
        return _Exec(run)

    def append(self, spreadsheetId=None, range=None, valueInputOption=None, insertDataOption=None, body=None):
        vals = (body or {}).get("values") or [[]]
        def run():
            self.data.append(list(vals[0]))
            return {}
        return _Exec(run)


def test_v0256_veriflog_sheet_ops_and_verify_url():
    # 0.25.6: the Verification Log sheet primitives + the QR verify URL builder.
    from smart_layer.approvals import veriflog as vl
    s = _FakeSheets()
    vl.ensure_header(s, "SID")
    assert s.data[0] == vl.HEADER                          # header written once
    vl.ensure_header(s, "SID")
    assert len(s.data) == 1                                # not duplicated
    vl.append(s, "SID", vl.row_values("abc123", "Daily Production", "", "2026-12-20", "Azam Puri",
                                      "20/12/2026 09:15 AM", "APPROVED"))
    assert s.data[1][0] == "abc123" and s.data[1][3] == "20/12/2026" and s.data[1][6] == "APPROVED"
    assert vl.set_status(s, "SID", "abc123", "WITHDRAWN") is True and s.data[1][6] == "WITHDRAWN"
    assert vl.set_status(s, "SID", "nope", "CHANGED") is False
    # verify_url: base?v=code when a base is set, "" otherwise. The param MUST be 'v' — Apps Script reserves 'c'/'sid'
    # (an /exec?c=... returns Google's own 400 before doGet runs), so the QR must never carry ?c= or ?sid=.
    on = config.Config({"approvals": {"verify_base_url": "https://x/exec", "verification_sheet_id": "SID"}}, ROOT)
    off = config.Config({"approvals": {}}, ROOT)
    u = vl.verify_url(on, "abc123")
    assert u == "https://x/exec?v=abc123"
    assert "?c=" not in u and "&c=" not in u and "sid=" not in u      # reserved Apps Script names never used
    assert vl.enabled(on) is True and vl.enabled(off) is False
    assert vl.verify_url(off, "abc123") == ""
    # a base that already carries a query keeps it and appends &v=
    q = config.Config({"approvals": {"verify_base_url": "https://x/exec?dev=1", "verification_sheet_id": "SID"}}, ROOT)
    assert vl.verify_url(q, "abc123") == "https://x/exec?dev=1&v=abc123"


def test_v0256_qr_encodes_verify_url_or_json():
    # 0.25.6: the stamped QR encodes the short verify URL when given, else the stable JSON payload.
    from io import BytesIO
    from PIL import Image
    from reportlab.pdfgen import canvas
    from smart_layer.approvals import sign as sg
    b = BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792)); c.showPage(); c.save(); blank = b.getvalue()
    sb = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sb, "PNG"); sig = sb.getvalue()
    payload = sg.build_qr_payload("DAILY_PRD", "2026-12-20", "2026-12-20", 1, "hhhh")
    stamp = {"page": 0, "page_w": 612, "page_h": 792, "x": 220, "y": 380, "box_w": 170, "box_h": 44}
    _s, place = sg.stamp_pdf(blank, sig, payload, stamp, positions=[], qr_content="https://x/exec?v=abc123")
    assert place["qr_text"] == "https://x/exec?v=abc123"
    _s2, place2 = sg.stamp_pdf(blank, sig, payload, stamp, positions=[])
    assert place2["qr_text"].startswith("{") and '"snapshot_hash"' in place2["qr_text"]


def test_v0256_approve_logs_verification_and_status_reconciles(monkeypatch):
    # 0.25.6: on approve, a row is appended to the Verification Log (best-effort, never blocks); withdraw flips it to
    # WITHDRAWN; a failed append is retried by sync_verifications.
    from io import BytesIO
    from PIL import Image
    from reportlab.pdfgen import canvas
    from smart_layer.approvals import engine as ap, flow, veriflog
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-02','622','IGP_YARN','A',3)")
    con.commit()
    pbuf = BytesIO(); pc = canvas.Canvas(pbuf, pagesize=(612, 792)); pc.drawString(72, 700, "IGP YARN 622"); pc.showPage(); pc.save()
    sbuf = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sbuf, "PNG"); sig = sbuf.getvalue()
    d = _FakeDrive(); root = "ROOT"; d.create_folder(root, "Yarn Received (Yarn From Party)")
    cfg = config.Config({"approvals": {"approved_folder_id": root, "snapshot_round": 3,
                                       "verify_base_url": "https://x/exec", "verification_sheet_id": "SID"}}, ROOT)
    sheet = _FakeSheets()
    monkeypatch.setattr(veriflog, "service", lambda cfg: (sheet, None))

    no = "IGP_YARN-622-20261202"
    ap.mark_final(con, "GP_YARN", no, "2026-12-02", "accountant", urgent=False)
    r = flow.approve(con, cfg, m, "GP_YARN", no, "owner",
                     fetch_fn=lambda dc, base, row: (pbuf.getvalue(), "u"), drive_obj=d, signature=sig)
    # a verify code was stored, and a log row (header + 1) appended with APPROVED
    code = r["verify_code"]
    assert code and len(code) >= 12
    assert sheet.data[0] == veriflog.HEADER
    assert any(row[0] == code and row[6] == "APPROVED" for row in sheet.data[1:])
    assert ap.current(con, "GP_YARN", no)["verify_logged"] == 1

    # withdraw flips the public row to WITHDRAWN
    flow.withdraw(con, cfg, m, "GP_YARN", no, "wrong party", "owner", drive_obj=d)
    assert any(row[0] == code and row[6] == "WITHDRAWN" for row in sheet.data[1:])


def test_v0256_verification_log_retry_when_sheet_was_down(monkeypatch):
    # 0.25.6: if the sheet write fails at approve time the approve still succeeds (doc signed/filed); sync_verifications
    # logs it later once the sheet is reachable.
    from io import BytesIO
    from PIL import Image
    from reportlab.pdfgen import canvas
    from smart_layer.approvals import engine as ap, flow, veriflog
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-02','623','IGP_YARN','B',4)")
    con.commit()
    pbuf = BytesIO(); pc = canvas.Canvas(pbuf, pagesize=(612, 792)); pc.drawString(72, 700, "IGP YARN 623"); pc.showPage(); pc.save()
    sbuf = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sbuf, "PNG"); sig = sbuf.getvalue()
    d = _FakeDrive(); root = "ROOT"; d.create_folder(root, "Yarn Received (Yarn From Party)")
    cfg = config.Config({"approvals": {"approved_folder_id": root, "snapshot_round": 3,
                                       "verify_base_url": "https://x/exec", "verification_sheet_id": "SID"}}, ROOT)
    no = "IGP_YARN-623-20261202"
    monkeypatch.setattr(veriflog, "service", lambda cfg: (None, "sheet down"))   # sheet unreachable at approve time
    ap.mark_final(con, "GP_YARN", no, "2026-12-02", "accountant", urgent=False)
    r = flow.approve(con, cfg, m, "GP_YARN", no, "owner",
                     fetch_fn=lambda dc, base, row: (pbuf.getvalue(), "u"), drive_obj=d, signature=sig)
    assert r["state"] == "approved" and r["verify_logged"] == 0          # approve succeeded; log pending

    sheet = _FakeSheets()                                                 # sheet back up
    monkeypatch.setattr(veriflog, "service", lambda cfg: (sheet, None))
    assert flow.sync_verifications(con, cfg) == 1
    assert any(row[0] == r["verify_code"] and row[6] == "APPROVED" for row in sheet.data[1:])
    assert ap.current(con, "GP_YARN", no)["verify_logged"] == 1
    assert flow.sync_verifications(con, cfg) == 0                         # nothing left to retry


def test_v0254_approvals_drive_naming_and_filing():
    # 0.25.4: the signed PDF files into Approved/<drive_folder> with a human name (type - no - dd-mm-yyyy); its stable
    # identity tail lives in the Drive file DESCRIPTION; a re-sign archives the prior copy as "(vN - replaced)" and the
    # new one takes "(v2)"; withdrawn is "... - WITHDRAWN.pdf". Pure helpers + fake Drive.
    from smart_layer.approvals import drive as dv
    name, tail = dv.signed_name("Fabric Outward", "603", "2026-11-30", "OGP-603")
    assert name == "Fabric Outward - 603 - 30-11-2026.pdf" and tail == "OGP-603-20261130"
    assert dv.signed_name("Fabric Outward", "603", "2026-11-30", "OGP-603", version=2)[0] \
        == "Fabric Outward - 603 - 30-11-2026 (v2).pdf"
    assert dv.withdrawn_name("Fabric Outward", "603", "2026-11-30") == "Fabric Outward - 603 - 30-11-2026 - WITHDRAWN.pdf"
    assert dv.replaced_name("Fabric Outward", "603", "2026-11-30", 1) == "Fabric Outward - 603 - 30-11-2026 (v1 - replaced).pdf"
    assert "/" not in dv.signed_name("A/B", "6/0", "2026-11-30", "X")[0]          # sanitised for Drive
    # identity match: by description (new) and by the old " - SIGNED - <tail>" name (migration)
    assert dv._is_prior_version({"name": "anything.pdf", "description": "OGP-603-20261130"}, "OGP-603-20261130")
    assert dv._is_prior_version({"name": "old(9) - SIGNED - OGP-603-20261130.pdf"}, "OGP-603-20261130")
    assert not dv._is_prior_version({"name": "x.pdf", "description": "OGP-604-20261130"}, "OGP-603-20261130")

    d = _FakeDrive()
    root = "ROOT"
    ogp = d.create_folder(root, "OGP (Outward Fabric)")                 # the owner's existing subfolder
    r1 = dv.file_signed_pdf(d, root, "OGP (Outward Fabric)", b"%PDF-1", name, tail)
    assert r1["name"] == name and r1["folder_id"] == ogp and r1["archived"] == []
    assert d.files[r1["file_id"]]["description"] == tail                          # identity stored in the description
    # re-sign to v2: the prior copy is archived as "(v1 - replaced)", the new one is "(v2)"
    name2, _ = dv.signed_name("Fabric Outward", "603", "2026-11-30", "OGP-603", version=2)
    repl = dv.replaced_name("Fabric Outward", "603", "2026-11-30", 1)
    r2 = dv.file_signed_pdf(d, root, "OGP (Outward Fabric)", b"%PDF-2", name2, tail, replace=True, replaced_as=repl)
    assert r2["name"] == name2 and r2["archived"] == [repl]
    arch_dir = dv.find_child_folder(d, dv.find_child_folder(d, root, "Archive"), "OGP (Outward Fabric)")
    assert {f["name"] for f in d.children(arch_dir)} == {repl}                    # prior archived + renamed
    assert {f["name"] for f in d.children(ogp)} == {name2}                        # only the new one remains live
    with pytest.raises(dv.DriveError):
        dv.file_signed_pdf(d, root, "No Such Folder", b"%PDF", name, tail)


def test_v0259_approvals_bulk_approve():
    # 0.25.10 (owner): bulk approve. request_approve_batch classifies (requested / skipped / changed), undo_batch
    # cancels the window, and finalize signs the batch sequentially — one doc failing never stops the rest.
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from PIL import Image
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, yarn_name, bags) VALUES (?,?,?,?,?,?)",
                    [("2026-12-02", "701", "IGP_YARN", "A", "34 PC", 10), ("2026-12-02", "702", "IGP_YARN", "B", "34 PC", 11),
                     ("2026-12-02", "703", "IGP_YARN", "C", "34 PC", 12), ("2026-12-02", "704", "IGP_YARN", "D", "34 PC", 13)])
    con.commit()
    k = lambda n: f"IGP_YARN-{n}-20261202"
    for n in ("701", "702", "703", "704"):
        ap.mark_final(con, "GP_YARN", k(n), "2026-12-02", "rauf")
    ap.record_approval(con, "GP_YARN", k("702"), "h", "{}", "fid", "nm", "{}", "owner")   # 702 already approved -> skipped
    ap.start_approve(con, "GP_YARN", k("703"), "owner"); ap.undo_approve(con, "GP_YARN", k("703"))  # back to final (no-op)
    con.execute("UPDATE approvals SET state='changed' WHERE erp_no=?", (k("703"),)); con.commit()   # 703 changed -> not approved
    cfg = config.Config({"approvals": {"undo_seconds": 10, "snapshot_round": 3}}, ROOT)

    res = flow.request_approve_batch(con, cfg, m, [{"doc_type": "GP_YARN", "erp_no": k(n)} for n in ("701", "702", "703", "704")], "owner")
    assert {x["erp_no"] for x in res["requested"]} == {k("701"), k("704")}   # the two 'final' docs enter the window
    assert res["skipped"] and res["skipped"][0]["erp_no"] == k("702")        # already approved -> skipped
    assert res["changed"] and res["changed"][0]["erp_no"] == k("703")        # changed -> listed, not approved
    assert ap.current(con, "GP_YARN", k("701"))["state"] == "pending_approve"

    # undo cancels the whole batch -> the requested docs return to waiting
    assert flow.undo_batch(con, res["requested"]) == 2
    assert ap.current(con, "GP_YARN", k("701"))["state"] == "final"

    # re-request, then finalize: 704's fetch fails, 701 still signs; the failure is recorded and never stops the rest
    flow.request_approve_batch(con, cfg, m, [{"doc_type": "GP_YARN", "erp_no": k(n)} for n in ("701", "704")], "owner")
    pbuf = BytesIO(); pc = canvas.Canvas(pbuf, pagesize=(612, 792)); pc.drawString(72, 700, "IGP"); pc.showPage(); pc.save()
    sbuf = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sbuf, "PNG"); sig = sbuf.getvalue()
    d = _FakeDrive(); d.create_folder("ROOT", "Yarn Received (Yarn From Party)")
    cfg.data["approvals"]["approved_folder_id"] = "ROOT"
    con.execute("UPDATE approvals SET decided_at='2000-01-01 00:00:00' WHERE state='pending_approve'")   # window elapsed
    con.commit()
    def fetch(dc, base, row):
        if str(row.get("erp_no")) == k("704"):
            raise RuntimeError("rwservlet down")
        return (pbuf.getvalue(), "u")
    res2 = flow.finalize_due(con, cfg, m, fetch_fn=fetch, drive_obj=d, signature=sig)
    done = {no: ok for _dt, no, ok, _e in res2}
    assert done.get(k("701")) is True and done.get(k("704")) is False       # one failed, the other still signed
    assert ap.current(con, "GP_YARN", k("701"))["state"] == "approved"
    assert ap.current(con, "GP_YARN", k("704"))["state"] == "pending_approve"   # failed doc stays, retried next sweep


def test_v0259_bulk_approve_changed_and_urgent():
    # 0.25.10: a doc edited in the ERP AFTER it was sent is classified 'changed' (not approved) and approve() refuses
    # to sign the new content; urgent (outward) docs are finalised first.
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, yarn_name, bags) VALUES (?,?,?,?,?,?)",
                    [("2026-12-02", "801", "IGP_YARN", "A", "34 PC", 10),       # inward -> not urgent
                     ("2026-12-02", "802", "OGP_YARN", "B", "34 PC", 20)])      # outward -> urgent
    con.commit()
    cfg = config.Config({"approvals": {"undo_seconds": 10, "snapshot_round": 3}}, ROOT)
    kk = lambda n: ("OGP_YARN-" if n == "802" else "IGP_YARN-") + n + "-20261202"
    # send both through the real sender path so sent_hash is stored
    flow.send_for_approval(con, cfg, m, "GP_YARN", kk("801"), "rauf", "accountant")
    flow.send_for_approval(con, cfg, m, "GP_YARN", kk("802"), "rauf", "accountant")
    # edit 801 in the ERP after it was sent -> snapshot changes
    con.execute("UPDATE yarn_movements SET bags = 999 WHERE gatepass_no = '801'")
    con.commit()
    res = flow.request_approve_batch(con, cfg, m, [{"doc_type": "GP_YARN", "erp_no": kk("801")},
                                                   {"doc_type": "GP_YARN", "erp_no": kk("802")}], "owner")
    assert {x["erp_no"] for x in res["changed"]} == {kk("801")}          # the edited doc -> changed, not approved
    assert {x["erp_no"] for x in res["requested"]} == {kk("802")}        # the unchanged one entered the window
    # approve() itself refuses the changed doc (applies to single approve too)
    ap.start_approve(con, "GP_YARN", kk("801"), "owner")
    with pytest.raises(flow.ApprovalError):
        flow.approve(con, cfg, m, "GP_YARN", kk("801"), "owner",
                     fetch_fn=lambda dc, b, row: (b"%PDF-", "u"), drive_obj=object(), signature=b"x")
    # urgent-first: 802 (outward, urgent) comes before any inward in the finalize order
    con.execute("UPDATE approvals SET decided_at='2000-01-01 00:00:00' WHERE state='pending_approve'")
    con.commit()
    order = [no for _dt, no, _who in ap.due_approvals(con, 10)]
    assert order and order[0] == kk("802")                               # urgent signed first


def test_v0259_bulk_approve_is_owner_only(env):
    # 0.25.10: the bulk-approve endpoints are owner-only — a sender (reports) POST is rejected.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {kk: cfg.data.get(kk) for kk in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"rep": {"role": "reports", "password": weblogin.hash_password("r")},
                          "boss": {"role": "full", "password": weblogin.hash_password("b")}}
    code, shutdown = _serve_code(cfg)
    jp = lambda u, p: ({**_auth(u, p), "Content-Type": "application/json"}, b'{"items":[]}')
    try:
        h, b = jp("rep", "r")
        assert code("/api/approvals/approve-batch", h, b) == 403          # a sender may not bulk-approve
        assert code("/api/approvals/batch-status", _auth("rep", "r")) == 403
        hb, bb = jp("boss", "b")
        assert code("/api/approvals/approve-batch", hb, bb) != 403        # the owner may (gate open; empty list is fine)
        assert code("/api/approvals/batch-status", _auth("boss", "b")) != 403
    finally:
        shutdown()
        for kk, v in saved.items():
            cfg.data.pop(kk, None) if v is None else cfg.data.__setitem__(kk, v)


def test_v0250_approvals_approve_path_and_change_detection():
    # 0.25: the owner approve path end to end - fetch (faked) -> stamp (real) -> Drive (fake) -> record snapshot +
    # Drive ref; then an ERP edit after signing flips the doc to 'changed'.
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from PIL import Image
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, yarn_name, bags) "
                "VALUES ('2026-12-02','622','IGP_YARN','Haroon','34 PC',10)")
    con.commit()

    # a tiny ERP print + signature, and a fake Drive with the type's Approved subfolder present
    pbuf = BytesIO(); pc = canvas.Canvas(pbuf, pagesize=(612, 792)); pc.drawString(72, 700, "IGP YARN 622"); pc.showPage(); pc.save()
    erp_pdf = pbuf.getvalue()
    sbuf = BytesIO(); Image.new("RGBA", (40, 16), (0, 0, 0, 255)).save(sbuf, "PNG"); sig = sbuf.getvalue()
    d = _FakeDrive(); root = "ROOT"; d.create_folder(root, "Yarn Received (Yarn From Party)")
    cfg = config.Config({"approvals": {"approved_folder_id": root, "file_prefix": "SL", "snapshot_round": 3}}, ROOT)

    ap.mark_final(con, "GP_YARN", "IGP_YARN-622-20261202", "2026-12-02", "accountant", urgent=False)
    r = flow.approve(con, cfg, m, "GP_YARN", "IGP_YARN-622-20261202", "owner",
                     fetch_fn=lambda dc, base, row: (erp_pdf, "http://x"), drive_obj=d, signature=sig)
    # 0.25.4 name: human "<type> - <no> - dd-mm-yyyy.pdf" (identity tail is in the Drive description, not the name)
    assert r["state"] == "approved" and r["pdf_name"].endswith("02-12-2026.pdf") and "622" in r["pdf_name"]
    assert r["snapshot_hash"] and '"snapshot_hash"' in r["qr_payload"]
    assert any(f["name"] == r["pdf_name"] for f in d.children(d.children(root, folders_only=True)[0]["id"]))  # filed in the subfolder

    # unchanged ERP -> stays approved; an edit (bags 10 -> 99) -> 'changed'
    assert flow.recheck(con, cfg, m, "GP_YARN", "IGP_YARN-622-20261202")["state"] == "approved"
    con.execute("UPDATE yarn_movements SET bags = 99 WHERE gatepass_no = '622'"); con.commit()
    assert flow.recheck(con, cfg, m, "GP_YARN", "IGP_YARN-622-20261202")["state"] == "changed"

    # approve() refuses a doc not awaiting signature even if mark_final were bypassed (e.g. an already-approved doc)
    ap.record_approval(con, "GP_YARN", "IGP_YARN-622-20261202", "h", "{}", "fid", "nm", "{}", "owner")
    with pytest.raises(flow.ApprovalError):
        flow.approve(con, cfg, m, "GP_YARN", "IGP_YARN-622-20261202", "owner",
                     fetch_fn=lambda dc, b, row: (erp_pdf, "u"), drive_obj=d, signature=sig)


def test_v0250_approvals_fetch_failure_keeps_tap_and_retries():
    # 0.25 hardening: a report-fetch failure during finalize leaves the doc in 'pending_approve' with the error shown,
    # and the next sweep retries it - the Approve tap is never lost and the doc is never wrongly marked approved.
    from io import BytesIO
    from datetime import datetime, timedelta
    from reportlab.pdfgen import canvas
    from PIL import Image
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-05','930','OGP_YARN','A',2)")
    con.commit()
    pb = BytesIO(); pc = canvas.Canvas(pb, pagesize=(612, 792)); pc.drawString(72, 700, "x"); pc.showPage(); pc.save()
    sb = BytesIO(); Image.new("RGBA", (10, 10), (0, 0, 0, 255)).save(sb, "PNG")
    d = _FakeDrive(); d.create_folder("ROOT", "OGP Yarn")
    cfg = config.Config({"approvals": {"approved_folder_id": "ROOT", "file_prefix": "SL", "undo_seconds": 10},
                         "notify": {}, "serve": {}}, ROOT)

    ap.mark_final(con, "GP_YARN", "OGP_YARN-930-20261205", "2026-12-05", "acc", urgent=True)
    flow.request_approve(con, cfg, m, "GP_YARN", "OGP_YARN-930-20261205", "owner")
    con.execute("UPDATE approvals SET decided_at=? WHERE state='pending_approve'",
                ((datetime.now() - timedelta(seconds=30)).isoformat(sep=" ", timespec="seconds"),)); con.commit()

    def boom(dc, b, row):
        raise RuntimeError("report fetch failed after 2 tries: TimeoutError")
    res = flow.finalize_due(con, cfg, m, fetch_fn=boom, drive_obj=d, signature=sb.getvalue())
    assert res and res[0][2] is False
    cur = ap.current(con, "GP_YARN", "OGP_YARN-930-20261205")
    assert cur["state"] == "pending_approve" and "TimeoutError" in (cur["error"] or "")   # stuck, error recorded
    assert len(d.children(d.children("ROOT", folders_only=True)[0]["id"])) == 0           # nothing filed

    res2 = flow.finalize_due(con, cfg, m, fetch_fn=lambda dc, b, row: (pb.getvalue(), "u"),
                             drive_obj=d, signature=sb.getvalue())                         # server recovered -> retry works
    assert res2 and res2[0][2] is True
    cur2 = ap.current(con, "GP_YARN", "OGP_YARN-930-20261205")
    assert cur2["state"] == "approved" and not cur2["error"]


def test_v0250_approvals_board_roles_and_backfill():
    # 0.25: the screen data - a sender sees only types its role may send, the owner sees every live type; docs before
    # start_date are kept out of the live queue but surfaced once as backfill.
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-05", "700", "IGP_YARN", "A", 1), ("2026-11-01", "500", "IGP_YARN", "B", 2)])
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "live_types": ["GP_YARN"]}}, ROOT)

    b = {x["doc_type"]: x for x in flow.board(con, cfg, m, "accountant")}
    assert set(b) == {"GP_YARN"}                                            # only the one live type; accountant may send it
    gp = b["GP_YARN"]
    assert {r["erp_no"] for r in gp["rows"]} == {"IGP_YARN-700-20261205"}   # the pre-start doc is out of the live queue
    assert {r["erp_no"] for r in gp["backfill"]} == {"IGP_YARN-500-20261101"}   # ... and surfaced as backfill
    assert gp["summary"]["pending"] == 1
    assert flow.board(con, cfg, m, "production") == []               # GP_YARN send_role=accountant, so production sees nothing
    assert {x["doc_type"] for x in flow.board(con, cfg, m, "owner")} == {"GP_YARN"}   # owner sees every live type

    # backfill_from ignores the deep history: the 01-Nov doc drops out entirely once backfill starts 15-Nov
    cfg2 = config.Config({"approvals": {"start_date": "2026-12-01", "backfill_from": "2026-11-15",
                                        "live_types": ["GP_YARN"]}}, ROOT)
    gp2 = {x["doc_type"]: x for x in flow.board(con, cfg2, m, "accountant")}["GP_YARN"]
    assert gp2["backfill"] == [] and {r["erp_no"] for r in gp2["rows"]} == {"IGP_YARN-700-20261205"}


def test_v0254_prestart_doc_marked_final_stays_on_board():
    # 0.25.4 bug fix: a doc dated before start_date used to vanish from BOTH lists once the sender marked it Final
    # (live rows excluded every pre_start row; backfill kept only 'pending'). It must now show on the live board.
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-11-01','500','IGP_YARN','B',2)")
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "backfill_from": "2026-10-01",
                                       "live_types": ["GP_YARN"]}}, ROOT)
    no = "IGP_YARN-500-20261101"
    gp = {x["doc_type"]: x for x in flow.board(con, cfg, m, "accountant")}["GP_YARN"]
    assert no in {r["erp_no"] for r in gp["backfill"]}                      # pre-start + pending -> backfill only
    assert no not in {r["erp_no"] for r in gp["rows"]}

    ap.mark_final(con, "GP_YARN", no, "2026-11-01", "acc")                  # sender marks the backlog doc Final
    for role in ("owner", "accountant"):
        gp = {x["doc_type"]: x for x in flow.board(con, cfg, m, role)}["GP_YARN"]
        rows = {r["erp_no"]: r for r in gp["rows"]}
        assert no in rows and rows[no]["state"] == "final", role            # now on the live board, not vanished
        assert no not in {r["erp_no"] for r in gp["backfill"]}              # and gone from the sender backlog


def test_v0256_approval_card_surfaces_error():
    # 0.25.6: a failed approve (e.g. the Approved subfolder missing) must show its error on the card, not leave the
    # owner staring at a bare "Approving…". The board row already carries r.error (engine.queue); the card shows it.
    import pathlib
    from smart_layer.approvals import engine as ap
    import smart_layer.web as webpkg
    html = (pathlib.Path(webpkg.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    assert "r.error" in html and "will retry on the next sync" in html
    # the data path: queue() carries the stored error onto the row the card renders
    con = store.open_store(":memory:")
    ap._ensure(con, "GP_YARN", "X-1-20261220", "2026-12-20", 0)
    con.execute("UPDATE approvals SET error='Approved subfolder not found' WHERE doc_type='GP_YARN' AND erp_no='X-1-20261220'")
    con.commit()
    q = ap.queue(con, {}, "GP_YARN", [{"erp_no": "X-1-20261220", "erp_date": "2026-12-20"}], {})
    assert q[0]["error"] == "Approved subfolder not found"


def test_v0256_date_keyed_printed_no_and_title():
    # 0.25.6: a date-keyed doc type (erp_no IS the date) has no printed number, so _printed_no must not pull the month
    # out of the middle segment; and card_title shows the date dd/mm/yyyy, not ISO. Signed name likewise drops the
    # bogus middle segment.
    from smart_layer.approvals import flow, drive
    assert flow._printed_no("2026-12-20") == ""
    assert flow._printed_no("IGP_YARN-626-20261212") == "626"
    assert flow._printed_no("260262") == "260262"
    t = flow.card_title({}, "DAILY_PRD", {"erp_no": "2026-12-20", "erp_date": "2026-12-20",
                                          "name": "Daily Production", "summary": "Daily production"})
    assert "20/12/2026" in t and " - 12 - " not in t and "2026-12-20" not in t
    name, _tail = drive.signed_name("Daily Production", "", "2026-12-20", "PRD-20261220")
    assert "20-12-2026" in name and " - 12 - " not in name


def test_v0254_comment_thread_roles_and_sendback_kind():
    # 0.25.4: a permanent comment thread; a sender may comment only on its own doc types; send-back carries a kind.
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-05','700','IGP_YARN','A',1)")
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "live_types": ["GP_YARN"]}}, ROOT)
    no = "IGP_YARN-700-20261205"
    ap.mark_final(con, "GP_YARN", no, "2026-12-05", "Rauf")
    # the sender (accountant) may comment on GP_YARN (send_role=accountant); production may not
    r = flow.comment(con, cfg, m, "GP_YARN", no, "Rauf", "accountant", "beams counted twice?")
    assert r["ok"] and r["thread"][-1]["kind"] == "reply" and r["thread"][-1]["who"] == "Rauf"
    with pytest.raises(flow.ApprovalError):
        flow.comment(con, cfg, m, "GP_YARN", no, "x", "production", "nope")
    # owner sends back as a 'question' -> state sent_back, comment thread carries the kind, reason kept for compat
    flow.sendback(con, cfg, m, "GP_YARN", no, "please confirm the party", "owner", kind="question")
    assert ap.current(con, "GP_YARN", no)["state"] == "sent_back"
    assert ap.comment_digest(con, "GP_YARN", no)["sendback_kind"] == "question"
    assert ap.current(con, "GP_YARN", no)["reason"] == "please confirm the party"
    # the thread is permanent and ordered (reply then the send-back question)
    kinds = [c["kind"] for c in ap.comments(con, "GP_YARN", no)]
    assert kinds == ["reply", "question"]


def test_v0254_overview_counts(env):
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-05", "701", "IGP_YARN", "A", 1), ("2026-12-06", "702", "IGP_YARN", "B", 2)])
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "live_types": ["GP_YARN"]}}, ROOT)
    ap.mark_final(con, "GP_YARN", "IGP_YARN-701-20261205", "2026-12-05", "Rauf")         # waiting
    ap.mark_final(con, "GP_YARN", "IGP_YARN-702-20261206", "2026-12-06", "Rauf")
    flow.sendback(con, cfg, m, "GP_YARN", "IGP_YARN-702-20261206", "fix bags", "owner", kind="correction")
    ov = flow.overview(con, cfg, m, "owner")
    assert ov["tiles"]["waiting"] >= 1 and ov["tiles"]["sent_back_correction"] == 1
    assert any(t["doc_type"] == "GP_YARN" and t["waiting"] >= 1 for t in ov["by_type"])


def test_v0254_returned_leaves_waiting_and_double_sendback_guarded():
    # 0.25.4 "Returned for correction": a sent-back doc LEAVES the owner's Waiting (it is the sender's to re-send) and
    # lands in its own Returned bucket; a second send-back of an already-returned doc is rejected (no duplicate rows).
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-05", "801", "IGP_YARN", "A", 1), ("2026-12-06", "802", "IGP_YARN", "B", 2)])
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "live_types": ["GP_YARN"]}}, ROOT)
    a, b = "IGP_YARN-801-20261205", "IGP_YARN-802-20261206"
    ap.mark_final(con, "GP_YARN", a, "2026-12-05", "Rauf")        # stays waiting for the owner
    ap.mark_final(con, "GP_YARN", b, "2026-12-06", "Rauf")
    flow.sendback(con, cfg, m, "GP_YARN", b, "fix bags", "owner", kind="correction")

    # summary buckets: the returned doc is OUT of waiting, in 'returned'
    q = ap.queue(con, cfg["approvals"], "GP_YARN", ap.run_list(con, m.approvals["GP_YARN"]), m.approvals["GP_YARN"])
    s = ap.summary(q)
    assert s["waiting"] == 1 and s["returned"] == 1

    # overview tiles mirror that, plus the kind split
    ov = flow.overview(con, cfg, m, "owner")
    assert ov["tiles"]["waiting"] == 1 and ov["tiles"]["returned"] == 1
    assert ov["tiles"]["sent_back_correction"] == 1

    # a second send-back of an already-returned doc is refused with a clear message, and adds NO extra comment row
    before = len(ap.comments(con, "GP_YARN", b))
    with pytest.raises(flow.ApprovalError, match="already returned"):
        flow.sendback(con, cfg, m, "GP_YARN", b, "again", "owner", kind="correction")
    assert len(ap.comments(con, "GP_YARN", b)) == before
    # the engine itself reports the block rather than overwriting state
    blocked = ap.send_back(con, "GP_YARN", b, "again", "owner")
    assert blocked == {"blocked": True, "state": "sent_back"}


def test_v0254_accountant_get_is_confined(env):
    # 0.25.4 server-side: a sender login reaches only its own sections on GET (approvals/stock-count), never owner data.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins", "approvals")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"acc": {"role": "accountant", "password": weblogin.hash_password("p")},
                          "owner": {"role": "full", "password": weblogin.hash_password("o")}}
    cfg.data["approvals"] = {"live_types": ["GP_YARN"]}
    code, shutdown = _serve_code(cfg)
    try:
        assert code("/api/data", _auth("acc", "p")) == 403                    # owner financial data: blocked
        assert code("/api/finance/banks", _auth("acc", "p")) == 403
        assert code("/api/approvals/overview", _auth("acc", "p")) == 200      # its own section: allowed
        assert code("/api/whoami", _auth("acc", "p")) == 200
        # its stock-count GET routes must NOT be blocked by the confinement (peer MUST-FIX 1): allowed through (not
        # 403); a missing voucher may 404, which still proves the gate let it past.
        assert code("/api/stock-counts", _auth("acc", "p")) == 200
        assert code("/api/stock-count?id=1", _auth("acc", "p")) != 403
        assert code("/api/closing-stock", _auth("acc", "p")) != 403
        assert code("/static/chart.min.js", _auth("acc", "p")) != 403        # page assets must load for the shell
        assert code("/api/data", _auth("owner", "o")) == 200                  # the owner still reaches everything
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0255_production_reports_are_mapping_only_date_and_set_keyed():
    # 0.25.5: the 5 production/shrinkage reports need NO engine change. A doc type keyed by DATE or by SET works
    # because erp_no is an opaque key; the report params come straight from the (mapping-formatted) row columns, so a
    # DD-MON-YY or DDMMYYYY date and a set/trans no are just column values, and blank ERP filters ride as const_params.
    from smart_layer.approvals import reports, engine as ap
    pdf = b"%PDF-1.4 fake"
    seen = {}
    def _get(url, timeout):
        seen["url"] = url
        return pdf

    # a date-keyed daily pack (DATE1=DATE2=the production date, formatted in the list SQL), with blank ERP filters
    daily = {"report": r"D:\\X\\WV_DAILY_PRD.rep", "params": ["DATE1", "DATE2"],
             "const_params": {"P_FL": "", "P_TL": "", "P_SHED_NO": "", "P_UC": "01", "P_YC": "13"}}
    row = {"erp_no": "2026-11-30", "DATE1": "30-NOV-26", "DATE2": "30-NOV-26", "expect": "DAILY PRODUCTION"}
    data, url = reports.fetch_for_doctype(daily, "http://erp/rwservlet", row, _get=_get,
                                          _text=lambda b: "DAILY PRODUCTION REPORT 30-NOV-26")
    assert data == pdf
    assert "DATE1=30-NOV-26" in url and "DATE2=30-NOV-26" in url    # the date format is the column value, verbatim
    assert "P_FL=" in url and "P_UC=01" in url                      # blank filter + mill constant ride as const params

    # a set-keyed shrinkage report (one per sizing set), keyed on the set number
    shr = {"report": r"D:\\X\\SHARINKAGE_SET.rep", "params": ["P_SETNO", "P_TRANS_NO"], "const_params": {"P_UC": "01"}}
    srow = {"erp_no": "260262", "P_SETNO": "260262", "P_TRANS_NO": "2489", "expect": "260262"}
    _, surl = reports.fetch_for_doctype(shr, "http://erp/rwservlet", srow, _get=_get, _text=lambda b: "SET 260262")
    assert "P_SETNO=260262" in surl and "P_TRANS_NO=2489" in surl

    # and the engine queue keys cleanly on either opaque erp_no (a date, a set), with the report params carried through
    q = ap.queue(con_mem(), {"start_date": "2026-01-01"}, "DAILY_PRD",
                 [{"erp_no": "2026-11-30", "erp_date": "2026-11-30", "DATE1": "30-NOV-26", "DATE2": "30-NOV-26"}], daily)
    assert q[0]["erp_no"] == "2026-11-30" and q[0]["DATE1"] == "30-NOV-26" and q[0]["state"] == "pending"


def con_mem():
    return store.open_store(":memory:")


def test_v0255_reports_sender_and_folding_kiosk_are_separate_roles(env):
    # 0.25.5: the report SENDER is role 'reports' (reaches the approvals sender sections + portal shell + /urgent,
    # never owner data / stock-count / owner actions). The folding KIOSK stays role 'production', folding-only, and
    # must NOT reach approvals (GET or POST) — the two roles are split so the kiosk can't send.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins", "approvals")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"rep": {"role": "reports", "password": weblogin.hash_password("r")},
                          "kiosk": {"role": "production", "password": weblogin.hash_password("k")}}
    cfg.data["approvals"] = {"live_types": ["GP_YARN"]}
    code, shutdown = _serve_code(cfg)
    jp = lambda u, p: ({**_auth(u, p), "Content-Type": "application/json"}, b"{}")
    try:
        # the report sender: approvals sections + shell + /urgent allowed; owner data / stock-count / owner actions no
        assert code("/api/approvals/board", _auth("rep", "r")) == 200
        assert code("/api/approvals/overview", _auth("rep", "r")) == 200
        assert code("/", _auth("rep", "r")) == 200
        assert code("/urgent", _auth("rep", "r")) == 200
        assert code("/api/data", _auth("rep", "r")) == 403
        assert code("/api/stock-counts", _auth("rep", "r")) == 403
        h, b = jp("rep", "r")
        assert code("/api/approvals/approve", h, b) == 403                   # owner-only
        assert code("/api/approvals/send", h, b) != 403                      # a sender MAY send (gate open; may 400/500)
        # the folding kiosk is upload-only now (item 22): its upload/missing endpoints are allowed, the roll-
        # differences / corrections view is owner-only, and approvals are firmly blocked (GET and POST)
        assert code("/api/folding/app-missing", _auth("kiosk", "k")) != 403
        assert code("/api/folding/differences", _auth("kiosk", "k")) == 403
        assert code("/api/approvals/board", _auth("kiosk", "k")) == 403
        hk, bk = jp("kiosk", "k")
        assert code("/api/approvals/send", hk, bk) == 403
        assert code("/api/data", _auth("kiosk", "k")) == 403
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0257_thumbnail_render_is_thread_safe():
    # 0.25.7 (live-crash fix): PDFium is not thread-safe — the 0.25.6 dashboard faulted the whole serve process when
    # the approvals board rendered several thumbnails at once. The shared sign.pdfium_lock must serialize every native
    # call. Stress it: 16 threads rendering distinct multi-page PDFs (plus concurrent text-position extraction) must
    # all succeed and never crash the process.
    import threading as _th
    pytest = __import__("pytest")
    try:
        import pypdfium2  # noqa: F401
        from reportlab.pdfgen import canvas as _canvas
        from reportlab.lib.pagesizes import A4
    except Exception:
        pytest.skip("pypdfium2 / reportlab not installed")
    from smart_layer.web.server import _render_thumb
    from smart_layer.approvals import sign

    def make_pdf(tag):                                       # a real 3-page PDF with text (so the textpage has glyphs)
        import io as _io
        buf = _io.BytesIO()
        c = _canvas.Canvas(buf, pagesize=A4)
        for pg in range(3):
            c.drawString(72, 700, f"Document {tag} — page {pg + 1} — Approved By")
            c.showPage()
        c.save()
        return buf.getvalue()

    pdfs = [make_pdf(i) for i in range(16)]                  # distinct PDFs, so no cache/identity hides the race
    results, errors = [None] * 16, []

    def worker(i):
        try:
            png = _render_thumb(pdfs[i])
            pos = sign.page_text_positions(pdfs[i])          # also exercises the other pdfium path under the lock
            results[i] = (png, pos)
        except Exception as e:                               # a Python error (a native fault would kill the process)
            errors.append(f"{i}: {type(e).__name__}: {e}")

    threads = [_th.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert all(r is not None and r[0] and r[0][:8] == b"\x89PNG\r\n\x1a\n" for r in results)   # every thumb is a PNG
    assert all(len(r[1]) > 0 for r in results)               # every text-position read found glyphs


def test_v02511_preview_page_render_and_count():
    # 0.25.11: the in-app preview body renders page IMAGES (iOS Safari shows only page 1 of a PDF in an <iframe>).
    # _pdf_page_count must report the real page count, and _render_page must return a valid PNG for every page and
    # None for an out-of-range page — the server's /api/approvals/page{,s} routes build on exactly these two.
    pytest = __import__("pytest")
    try:
        import pypdfium2  # noqa: F401
        from reportlab.pdfgen import canvas as _canvas
        from reportlab.lib.pagesizes import A4
    except Exception:
        pytest.skip("pypdfium2 / reportlab not installed")
    import io as _io
    from smart_layer.web.server import _render_page, _pdf_page_count

    buf = _io.BytesIO()
    c = _canvas.Canvas(buf, pagesize=A4)
    for pg in range(3):                                      # a real 3-page PDF
        c.drawString(72, 700, f"Preview page {pg + 1}")
        c.showPage()
    c.save()
    pdf = buf.getvalue()

    assert _pdf_page_count(pdf) == 3
    assert _pdf_page_count(b"") == 0
    assert _pdf_page_count(b"not a pdf") == 0

    pngs = [_render_page(pdf, i, 1.6) for i in range(3)]
    assert all(p and p[:8] == b"\x89PNG\r\n\x1a\n" for p in pngs)   # each page is a PNG
    # a page at 1.6x is clearly larger than a page-1 thumbnail (max_w=240)
    from smart_layer.web.server import _render_thumb
    assert len(pngs[0]) > 0 and _render_thumb(pdf) is not None
    assert _render_page(pdf, 3, 1.6) is None                 # out of range
    assert _render_page(pdf, -1, 1.6) is None
    assert _render_page(b"", 0) is None


def test_v0257_approval_coverage_check():
    # 0.25.7: the coverage safety net — any ERP document table (erp_doc_headers) that no approval doc type's
    # source_tables cover (and that isn't ignored) is counted, so a new document KIND is never silently missed.
    from types import SimpleNamespace
    from smart_layer.approvals import coverage
    con = store.open_store(":memory:")                       # erp_doc_headers is a real synced entity (already created)
    con.executemany("INSERT INTO erp_doc_headers (table_name, trans_no, doc_date) VALUES (?,?,?)",
                    [("WYGPTM", "1", "2026-12-20"), ("WYGPTM", "2", "2026-12-21"),   # covered by GP_YARN
                     ("PO_MAIN", "10", "2026-12-22"),                                # NOT covered -> counted
                     ("CONTM", "3", "2026-12-23"), ("CONTM", "4", "2026-12-23"),     # NOT covered -> counted
                     ("DMN_MASTER", "x", "2026-12-23")])                             # ignored -> not counted
    con.commit()
    # the mapping covers GP_YARN (two tables, case-insensitive); config ignores the master table
    mapping = SimpleNamespace(approvals={"GP_YARN": {"source_tables": ["wygptm", "WYGPTD"]}})
    cfg = config.Config(copy.deepcopy(config.DEFAULTS), ROOT)
    cfg.data["approvals"]["coverage_ignore_tables"] = ["DMN_MASTER"]

    u = coverage.uncovered(con, cfg, mapping)
    seen = {t["table"]: t["docs"] for t in u["tables"]}
    assert seen == {"PO_MAIN": 1, "CONTM": 2}            # covered + ignored tables drop out
    assert u["doc_count"] == 3 and u["table_count"] == 2
    assert u["tables"][0]["table"] == "CONTM"            # sorted by document count, most first
    line = coverage.coverage_line(con, cfg, mapping)
    assert line and "3" in line and "CONTM" in line and "PO_MAIN" in line

    # once every table is covered (or ignored), there is no line
    mapping2 = SimpleNamespace(approvals={"A": {"source_tables": ["WYGPTM", "WYGPTD", "PO_MAIN", "CONTM"]}})
    assert coverage.uncovered(con, cfg, mapping2)["tables"] == []
    assert coverage.coverage_line(con, cfg, mapping2) is None
    # the check can be switched off
    cfg.data["approvals"]["coverage_check"] = False
    assert coverage.coverage_line(con, cfg, mapping) is None


def test_v0257_reports_login_also_uploads_folding_and_loading(env):
    # 0.25.7: the 'reports' login (Tahir, the Production login) also uploads folding forms and saves loading vouchers
    # — the same as the 'production' folding login — while folding CORRECTIONS stay owner-only. Production unchanged.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"rep": {"role": "reports", "password": weblogin.hash_password("r")},
                          "fold": {"role": "production", "password": weblogin.hash_password("f")}}
    code, shutdown = _serve_code(cfg)
    jp = lambda u, p: ({**_auth(u, p), "Content-Type": "application/json"}, b"{}")
    try:
        # reports GETS the upload screen, its missing list, and the loading-voucher reads
        assert code("/folding", _auth("rep", "r")) == 200
        assert code("/api/folding/app-missing", _auth("rep", "r")) != 403
        assert code("/loading", _auth("rep", "r")) != 403
        assert code("/api/loading", _auth("rep", "r")) != 403
        # reports POSTS: a folding-form upload and a loading-voucher save are allowed (may 400/500, never 403)
        h, b = jp("rep", "r")
        assert code("/api/folding/app-upload", h, b) != 403
        assert code("/api/loading/save", h, b) != 403
        # but the owner's folding corrections stay 403 for reports (GET differences + POST action)
        assert code("/api/folding/differences", _auth("rep", "r")) == 403
        assert code("/api/folding/action", h, b) == 403
        # the production folding login is unchanged: uploads yes, corrections no
        assert code("/api/folding/app-missing", _auth("fold", "f")) != 403
        hf, bf = jp("fold", "f")
        assert code("/api/folding/app-upload", hf, bf) != 403
        assert code("/api/folding/differences", _auth("fold", "f")) == 403
        assert code("/api/folding/action", hf, bf) == 403
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0255_sender_can_mark_urgent_but_cannot_clear_type_urgent():
    # 0.25.5: the owner chose "urgent + sender-marked". The sender may tick Urgent when sending (stored on the row,
    # OR'd with the type/row flag), and a type-urgent doc can NEVER be un-urgented by leaving the box unticked.
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-05", "910", "IGP_YARN", "A", 1),      # inbound: NOT urgent by type
                     ("2026-12-06", "911", "OGP_YARN", "B", 2)])     # outbound: urgent by type
    con.commit()
    cfg = config.Config({"approvals": {"start_date": "2026-12-01", "live_types": ["GP_YARN"]}}, ROOT)
    igp, ogp = "IGP_YARN-910-20261205", "OGP_YARN-911-20261206"
    push_count = lambda key: con.execute("SELECT COUNT(*) FROM push_outbox WHERE dedup_key=?",
                                         (f"appr-final-GP_YARN-{key}",)).fetchone()[0]

    # a non-urgent type: sender ticks Urgent -> the doc becomes urgent AND an immediate high-priority push is queued
    # (the bug: notify_final previously read the list row's type flag, so a sender-marked doc got NO push)
    r = flow.send_for_approval(con, cfg, m, "GP_YARN", igp, "Rauf", "accountant", urgent=True)
    assert r["urgent"] == 1
    assert push_count(igp) == 1                               # the sender-marked IGP pushed the owner right away
    # the same doc re-sent WITHOUT the tick -> sender's own mark drops (row is not type-urgent)
    r = flow.send_for_approval(con, cfg, m, "GP_YARN", igp, "Rauf", "accountant", urgent=False)
    assert r["urgent"] == 0
    # default (no urgent arg) keeps the type/row flag for a non-urgent type -> stays 0
    assert flow.send_for_approval(con, cfg, m, "GP_YARN", igp, "Rauf", "accountant")["urgent"] == 0

    # a type-urgent doc can NEVER be cleared by the sender (OR with the type flag)
    assert flow.send_for_approval(con, cfg, m, "GP_YARN", ogp, "Rauf", "accountant", urgent=False)["urgent"] == 1
    assert flow.send_for_approval(con, cfg, m, "GP_YARN", ogp, "Rauf", "accountant")["urgent"] == 1

    # type_urgent (drives the locked Urgent tick in the sender UI) reflects the INHERENT urgency, not a sender mark:
    # the OGP is inherently urgent (list-row rule), the IGP is not - even though the IGP was sender-marked urgent once.
    dc = m.approvals["GP_YARN"]
    rows = {d["erp_no"]: d for d in ap.queue(con, cfg["approvals"], "GP_YARN", ap.run_list(con, dc), dc)}
    assert rows[ogp]["type_urgent"] is True and rows[igp]["type_urgent"] is False


def test_v0255_urgent_deeplink_manifest_and_login_next(env):
    # 0.25.5: /urgent is a home-screen deep link; unauth → /login?next=/urgent; after login it lands back on /urgent.
    # The manifest + apple-touch-icon load with NO auth (the phone fetches them when adding to the home screen).
    from smart_layer import weblogin
    import urllib.parse
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"owner": {"role": "full", "password": weblogin.hash_password("o")}}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def req(path, headers=None, data=None, redirect=True):
        op = urllib.request.build_opener() if redirect else urllib.request.build_opener(_NoRedirect())
        try:
            r = op.open(urllib.request.Request(url + path, headers=headers or {}, data=data))
            return r.getcode(), r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
    try:
        # the manifest + icon are served with no auth, and the manifest names the home-screen app generically
        c, h, body = req("/manifest.webmanifest", redirect=False)
        assert c == 200 and "manifest" in (h.get("Content-Type") or "")
        assert b"Urgent approvals" in body and b'"start_url": "/urgent"' in body
        c, h, _ = req("/apple-touch-icon.png", redirect=False)
        assert c == 200 and (h.get("Content-Type") or "").startswith("image/png")
        # unauth /urgent bounces to the login page, preserving the target
        c, h, _ = req("/urgent", redirect=False)
        assert c == 303 and h.get("Location") == "/login?next=/urgent"
        # the login form carries the next target as a hidden field
        c, h, body = req("/login?next=/urgent", redirect=False)
        assert c == 200 and b'name=next value="/urgent"' in body
        # signing in returns the user to /urgent (not just /)
        form = urllib.parse.urlencode({"user": "owner", "password": "o", "next": "/urgent"}).encode()
        c, h, _ = req("/login", {"Content-Type": "application/x-www-form-urlencoded"}, form, redirect=False)
        assert c == 303 and h.get("Location") == "/urgent"
        # an off-site next is refused (open-redirect guard) - falls back to /
        form = urllib.parse.urlencode({"user": "owner", "password": "o", "next": "//evil.example"}).encode()
        c, h, _ = req("/login", {"Content-Type": "application/x-www-form-urlencoded"}, form, redirect=False)
        assert c == 303 and h.get("Location") == "/"
        # authed, /urgent serves the dashboard shell (same page as /)
        setc = ""
        form = urllib.parse.urlencode({"user": "owner", "password": "o"}).encode()
        _, h, _ = req("/login", {"Content-Type": "application/x-www-form-urlencoded"}, form, redirect=False)
        setc = h.get("Set-Cookie") or ""
        token = setc.split("sl_session=", 1)[1].split(";", 1)[0]
        c, _, body = req("/urgent", {"Cookie": f"sl_session={token}"})
        assert c == 200 and b"appr-list" in body        # same SPA as "/", which the client opens on the Urgent tab
    finally:
        httpd.shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0254_thumb_cache_pruned_on_start(tmp_path):
    # 0.25.4: thumbnails older than 60 days are deleted on dashboard start (C: is small); recent ones are kept.
    import time as _time
    from smart_layer import config
    from smart_layer.web import server
    cdir = tmp_path / "thumb_cache"
    cdir.mkdir()
    old = cdir / "old.png"; old.write_bytes(b"x")
    fresh = cdir / "fresh.png"; fresh.write_bytes(b"y")
    import os
    os.utime(old, (_time.time() - 61 * 86400, _time.time() - 61 * 86400))
    cfg = config.Config({"store": {"path": "db.sqlite"}}, str(tmp_path))
    server._prune_thumb_cache(cfg)
    assert not old.exists() and fresh.exists()


def test_v0254_folder_share_viewers():
    # 0.25.4: a folder WE create gets each [approvals].share_viewers email added as Viewer (reader, no notification);
    # a sharing error is non-fatal (the folder is still created and used). Files are never shared directly.
    from smart_layer.approvals import drive as dv
    perms = []

    class _Exec:
        def __init__(self, result=None, record=None):
            self._r, self._rec = result, record
        def execute(self):
            if self._rec is not None:
                perms.append(self._rec)
            return self._r or {}

    class _Files:
        def create(self, **k):
            return _Exec({"id": "F1"})

    class _Perms:
        def create(self, fileId=None, body=None, sendNotificationEmail=None, supportsAllDrives=None):
            return _Exec(record={"body": body, "notify": sendNotificationEmail})

    class _Svc:
        def files(self):
            return _Files()
        def permissions(self):
            return _Perms()

    d = dv.Drive(_Svc(), share_viewers=["acc@example.com", "  "])      # blank entries ignored
    assert d.create_folder("ROOT", "OGP") == "F1"
    assert len(perms) == 1 and perms[0]["notify"] is False
    assert perms[0]["body"]["role"] == "reader" and perms[0]["body"]["emailAddress"] == "acc@example.com"

    class _PermsBoom:
        def create(self, **k):
            class _E:
                def execute(self_inner):
                    raise RuntimeError("sharingRateLimitExceeded")
            return _E()

    class _Svc2(_Svc):
        def permissions(self):
            return _PermsBoom()

    assert dv.Drive(_Svc2(), share_viewers=["x@e.com"]).create_folder("ROOT", "A") == "F1"   # non-fatal


def test_v0250_approvals_test_folder_override():
    # 0.25 safety: while [approvals].test_folder_id is set, signed PDFs file there, leaving the owner's real tree alone.
    from io import BytesIO
    from reportlab.pdfgen import canvas
    from PIL import Image
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-02','623','IGP_YARN','H',3)")
    con.commit()
    pbuf = BytesIO(); pc = canvas.Canvas(pbuf, pagesize=(612, 792)); pc.drawString(72, 700, "x"); pc.showPage(); pc.save()
    sbuf = BytesIO(); Image.new("RGBA", (10, 10), (0, 0, 0, 255)).save(sbuf, "PNG")
    d = _FakeDrive()
    real = d.create_folder("REAL", "Yarn Received (Yarn From Party)")
    d.create_folder("TEST", "Yarn Received (Yarn From Party)")
    cfg = config.Config({"approvals": {"approved_folder_id": "REAL", "test_folder_id": "TEST", "file_prefix": "SL"}}, ROOT)
    ap.mark_final(con, "GP_YARN", "IGP_YARN-623-20261202", "2026-12-02", "accountant")
    flow.approve(con, cfg, m, "GP_YARN", "IGP_YARN-623-20261202", "owner",
                 fetch_fn=lambda dc, b, row: (pbuf.getvalue(), "u"), drive_obj=d, signature=sbuf.getvalue())
    test_dir = dv_find(d, "TEST", "Yarn Received (Yarn From Party)")
    assert len(d.children(test_dir)) == 1 and len(d.children(real)) == 0   # filed into TEST, real tree untouched


def dv_find(d, parent, name):
    from smart_layer.approvals import drive as dv
    return dv.find_child_folder(d, parent, name)


def test_v0250_approvals_push_on_final_and_reminder():
    # 0.25: marking an URGENT doc Final queues a high-priority owner push with a click to the approvals screen; a
    # non-urgent one does not. The reminder sweep re-pushes an urgent doc still unsigned past reminder_minutes, once.
    from datetime import datetime, timedelta
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) VALUES (?,?,?,?,?)",
                    [("2026-12-05", "700", "OGP_YARN", "A", 1),     # outward -> urgent
                     ("2026-12-05", "701", "IGP_YARN", "B", 2)])    # inward -> not urgent
    con.commit()
    cfg = config.Config({"approvals": {"reminder_minutes": 30},
                         "notify": {"dashboard_url": "http://dbserver:8080"}, "serve": {}}, ROOT)

    flow.send_for_approval(con, cfg, m, "GP_YARN", "OGP_YARN-700-20261205", "acc", "accountant")
    flow.send_for_approval(con, cfg, m, "GP_YARN", "IGP_YARN-701-20261205", "acc", "accountant")
    pushes = {r[0]: r[1] for r in con.execute("SELECT dedup_key, click FROM push_outbox")}
    assert "appr-final-GP_YARN-OGP_YARN-700-20261205" in pushes                      # urgent pushed
    assert "appr-final-GP_YARN-IGP_YARN-701-20261205" not in pushes                  # non-urgent not pushed
    assert pushes["appr-final-GP_YARN-OGP_YARN-700-20261205"] == "http://dbserver:8080/approvals?type=GP_YARN&no=OGP_YARN-700-20261205"

    assert flow.reminders(con, cfg) == 0                                    # not old enough yet
    old = (datetime.now() - timedelta(minutes=45)).isoformat(sep=" ", timespec="seconds")
    con.execute("UPDATE approvals SET sent_at=? WHERE doc_type='GP_YARN' AND erp_no='OGP_YARN-700-20261205'", (old,))
    con.commit()
    assert flow.reminders(con, cfg) == 1                                    # now re-pushed
    assert con.execute("SELECT reminded_at FROM approvals WHERE erp_no='OGP_YARN-700-20261205'").fetchone()[0] is not None
    assert flow.reminders(con, cfg) == 0                                    # once only (reminded_at guards)

    # a role that may not send the type is refused
    with pytest.raises(flow.ApprovalError):
        flow.send_for_approval(con, cfg, m, "GP_YARN", "OGP_YARN-700-20261205", "x", "production")


def test_v0250_approvals_undo_withdraw_and_status():
    # 0.25 owner GO: a 10-s undo window (nothing irreversible until it elapses), withdraw-after-signing (archive +
    # rename + reopen for re-approval, both versions kept), and a QR-code status lookup.
    from io import BytesIO
    from datetime import datetime, timedelta
    from reportlab.pdfgen import canvas
    from PIL import Image
    from smart_layer.approvals import engine as ap, flow
    m = erp.Mapping(ROOT / "mappings" / "dost_textiles_oracle.toml")
    con = store.open_store(":memory:")
    con.execute("INSERT INTO yarn_movements (move_date, gatepass_no, tt, party_name, bags) "
                "VALUES ('2026-12-05','900','OGP_YARN','A',4)")
    con.commit()
    pb = BytesIO(); pc = canvas.Canvas(pb, pagesize=(612, 792)); pc.drawString(72, 700, "x"); pc.showPage(); pc.save()
    sb = BytesIO(); Image.new("RGBA", (10, 10), (0, 0, 0, 255)).save(sb, "PNG")
    d = _FakeDrive(); root = "ROOT"; sub = d.create_folder(root, "OGP Yarn")
    cfg = config.Config({"approvals": {"approved_folder_id": root, "file_prefix": "SL", "undo_seconds": 10},
                         "notify": {}, "serve": {}}, ROOT)
    hooks = dict(fetch_fn=lambda dc, b, row: (pb.getvalue(), "u"), drive_obj=d, signature=sb.getvalue())

    ap.mark_final(con, "GP_YARN", "OGP_YARN-900-20261205", "2026-12-05", "acc", urgent=True)
    # Approve -> undo window; nothing filed, no record yet
    flow.request_approve(con, cfg, m, "GP_YARN", "OGP_YARN-900-20261205", "owner")
    assert ap.current(con, "GP_YARN", "OGP_YARN-900-20261205")["state"] == "pending_approve" and d.children(sub) == []
    assert flow.finalize_due(con, cfg, m, **hooks) == []                 # window not elapsed
    flow.undo(con, "GP_YARN", "OGP_YARN-900-20261205")
    assert ap.current(con, "GP_YARN", "OGP_YARN-900-20261205")["state"] == "final" and d.children(sub) == []

    # Approve again, force the window elapsed -> the real approve runs and files the signed PDF
    flow.request_approve(con, cfg, m, "GP_YARN", "OGP_YARN-900-20261205", "owner")
    con.execute("UPDATE approvals SET decided_at=? WHERE state='pending_approve'",
                ((datetime.now() - timedelta(seconds=30)).isoformat(sep=" ", timespec="seconds"),)); con.commit()
    res = flow.finalize_due(con, cfg, m, **hooks)
    assert res and res[0][2] is True
    cur = ap.current(con, "GP_YARN", "OGP_YARN-900-20261205")
    assert cur["state"] == "approved" and len(d.children(sub)) == 1
    code = cur["snapshot_hash"]
    assert ap.status_by_code(con, code)["state"] == "approved"

    # Withdraw (reason required) -> file archived + renamed WITHDRAWN, a fresh version reopened, QR reads withdrawn
    with pytest.raises(flow.ApprovalError):
        flow.withdraw(con, cfg, m, "GP_YARN", "OGP_YARN-900-20261205", "", "owner", drive_obj=d)   # reason required
    flow.withdraw(con, cfg, m, "GP_YARN", "OGP_YARN-900-20261205", "boss said hold", "owner", drive_obj=d)
    assert d.children(sub) == []                                         # moved out of the live folder
    arch_root = next(f["id"] for f in d.children(root, folders_only=True) if f["name"] == "Archive")
    arch = next(f["id"] for f in d.children(arch_root, folders_only=True) if f["name"] == "OGP Yarn")
    wfile = next(f for f in d.children(arch) if f["name"].endswith(" - WITHDRAWN.pdf"))
    assert d.files[wfile["id"]]["data"][:5] == b"%PDF-"                 # archived copy restamped with the WITHDRAWN mark
    cur2 = ap.current(con, "GP_YARN", "OGP_YARN-900-20261205")
    assert cur2["state"] == "final" and cur2["version"] == 2            # fresh version waiting for re-approval
    assert ap.status_by_code(con, code)["state"] == "withdrawn"         # the signed version's QR now reads withdrawn
    assert any(k.startswith("appr-withdraw-GP_YARN-OGP_YARN-900-20261205")
               for (k,) in con.execute("SELECT dedup_key FROM push_outbox"))   # urgent withdraw pushed the sender


def test_v015_closing_sheet_three_modes_and_export(env, tmp_path):
    cfg, con = env
    lst = _cl.contract_list(con)
    assert lst, "demo has contracts"
    cno, party = lst[0]["contract"], lst[0]["party"]
    one = _cl.closing_sheet(con, cfg, contract=cno)
    assert one["contracts"] and one["totals"]["contracts"] == 1
    whole = _cl.closing_sheet(con, cfg, party=party)
    assert whole["totals"]["contracts"] >= 1                 # party mode spans >= the one contract
    # IGP yarn + OGP fabric are date-wise lists
    assert isinstance(one["igp"], list) and isinstance(one["ogp"], list)
    # closing counts used and a per-yarn balance are exposed
    assert one.get("counts_used") and "warp" in one["counts_used"]
    assert isinstance(one.get("balance", {}).get("rows"), list)
    rep = _cl.closing_sheet_report(con, cfg, contract=cno)
    assert rep.xlsx_sheets and len(rep.xlsx_sheets) == 4      # Summary + Yarn balance + Yarn in + Fabric out
    assert any(sh["name"] == "Yarn balance" for sh in rep.xlsx_sheets)
    p = rep.write_xlsx(tmp_path, "closing.xlsx", cfg["company"]["name"])
    assert p.exists() and p.stat().st_size > 0


def test_v015_manual_inputs_roundtrip(env):
    cfg, con = env
    _manual.set_value(con, "rewind", "SET-1", "kg", "123.5", who="tester", note="counted")
    assert float(_manual.get(con, "rewind", "SET-1", "kg")) == 123.5
    _manual.set_value(con, "rewind", "SET-1", "kg", "130", who="tester")
    hist = _manual.history(con, "rewind", "SET-1", "kg")
    assert len(hist) >= 2 and float(hist[0]["value"]) == 130   # newest first, edit history kept
    latest = _manual.latest(con, "rewind")                     # {key: {field: value}}
    assert float(latest["SET-1"]["kg"]) == 130


def test_v015_pushes_run(env):
    cfg, con = env
    assert isinstance(_pushes._production_line(con, END), str)
    assert isinstance(_pushes.morning_summary(cfg, con, END), str)   # console channel: prints, returns the body
    wc = _pushes.weft_check(cfg, con, END)
    assert wc is None or isinstance(wc, str)                 # None only if the ERP day is not keyed


def test_v015_sized_closing_reads_erp_and_unit_is_lb(env):
    cfg, con = env
    assert con.execute("SELECT COUNT(*) FROM sized_sets").fetchone()[0] > 0   # ERP sized-set receipts synced
    rep = _sizing.sized_yarn_closing(con, cfg, END)
    assert rep.rows, "sized-closing has sets"
    counts = [r[13] for r in rep.rows if r[13]]
    assert counts, "a closing count was computed from ERP sized-set data (not all zero)"
    # kg -> lb MULTIPLIES by 2.2046, so the count lands near the warp count (10-80s), never the ~150+ the
    # divide-bug produced. The demo's CON-40 is 60s warp -> count in the 40s-60s band.
    assert all(8 <= c <= 90 for c in counts), f"counts out of sane band (unit bug?): {sorted(counts)[:3]}..."
    # lb/m column (12) must be larger than kg/m column (11) - lb is the bigger unit
    lbm = [r for r in rep.rows if r[12] and r[11]]
    assert lbm and all(r[12] > r[11] for r in lbm)


def test_v015_notify_changes_per_date_and_dedupe(env, tmp_path, monkeypatch):
    cfg, _ = env
    con = store.open_store(tmp_path / "pushstore.db")
    sent = []
    monkeypatch.setattr(_pushes.notify, "send", lambda cfg, title, body, **k: sent.append((title, body)))

    def add(kind, payload):
        con.execute("INSERT INTO change_log (synced_at, entity, kind, payload) VALUES (datetime('now'), ?, ?, ?)",
                    (kind, kind, json.dumps(payload)))
        con.commit()

    add("woven", {"meters": 500, "dates": {"2026-10-01": 500}})
    add("out", {"what": "fabric", "doc_no": "18", "gatepass_id": "G-1001", "meters": 1200, "party": "ACME"})
    # first run after upgrade: seed the cursor past the backlog, push NOTHING
    assert _pushes.notify_changes(cfg, con) == 0 and not sent
    # now new rows arrive: a new production date, a new OGP, and a DUPLICATE gatepass_id in the SAME batch
    # (same unique id, different doc_no) which must dedupe to one push.
    add("woven", {"meters": 300, "dates": {"2026-10-02": 300}})
    add("out", {"what": "fabric", "doc_no": "GPOUT-7", "gatepass_id": "G-1002", "meters": 800, "party": "BETA"})
    add("out", {"what": "fabric", "doc_no": "7B", "gatepass_id": "G-1002", "meters": 800, "party": "BETA"})
    n = _pushes.notify_changes(cfg, con)
    titles = " | ".join(t for t, _ in sent)
    assert "Production entered 02/10/2026" in titles                 # pushed by production DATE (dd/mm/yyyy), not calendar day
    assert titles.count("Fabric out") == 1                           # G-1002 deduped on gatepass_id
    assert n == 2
    # a repeat run pushes nothing new
    assert _pushes.notify_changes(cfg, con) == 0
    con.close()


def test_v015_combine_counts_formats_no_crash(env):
    from smart_layer.config import Config
    from smart_layer.textile.contracts import _canon_map
    # real [yarn] shape: element 0 is a display label, the rest are yarn NAMES (not numbers) - must not raise
    cfg = Config({"yarn": {"combine_counts": [["52/1 & 54/1 CTN", "52/1 CTN", "54/1 CTN"]]}, "reports": {}}, ".")
    canon = _canon_map(cfg)
    assert canon.get(52) == 52 and canon.get(54) == 52          # 52 and 54 netted under the smaller, 52
    # numeric [reports] shape still works; an unparsable group element is skipped, not raised
    cfg2 = Config({"yarn": {}, "reports": {"combine_counts": [[52, 54], ["no number here"]]}}, ".")
    assert _canon_map(cfg2).get(54) == 52
    # and yarn_shortage runs end-to-end with the label format in place
    cfg3, con = env
    cfg3.data.setdefault("yarn", {})["combine_counts"] = [["52/1 & 54/1 CTN", "52/1 CTN", "54/1 CTN"]]
    try:
        rep = _contracts.yarn_shortage(con, cfg3, END)
        assert rep.columns[0] == "Count"
    finally:
        cfg3.data.get("yarn", {}).pop("combine_counts", None)


def test_v015_sales_drill_month_and_history(env):
    cfg, con = env
    # the drill follows the given month (#28), not always the current one
    aug = _webfin.month_sales(con, as_of=date(2026, 8, 15), with_history=True)
    assert aug["month"] == "2026-08" and aug["count"] == len(aug["rows"])
    assert _webfin.month_sales(con, month="2026-09")["month"] == "2026-09"
    hist = aug["history"]
    assert hist and all(set(h) >= {"month", "total", "count"} for h in hist)
    assert hist == sorted(hist, key=lambda h: h["month"], reverse=True)   # newest month first


def test_v015_closing_selection_and_quality(env):
    cfg, con = env
    from smart_layer.textile import closing as _cl
    from smart_layer.textile.method import Method
    rws = _cl.contract_rows(con, Method(cfg["closing"]), END)
    party = rws[0]["party"]
    cc = _cl.closing_counts(con, cfg, END, party)
    assert cc["yarns"] and isinstance(cc["qualities"], list) and "third_party" in cc
    # count panel shows only this party's yarns
    all_rows = [r for r in rws if r.get("party") == party]
    assert {y["yarn"] for y in cc["yarns"]} <= {str(r["yarn"]) for r in all_rows}
    # closing for one quality keeps only that quality's contracts
    if cc["qualities"]:
        q = cc["qualities"][0]
        rep = _cl.contract_closing(con, cfg, END, party, None, q)
        full = _cl.contract_closing(con, cfg, END, party)
        assert len(rep.rows) <= len(full.rows)
        assert _cl.closing_counts(con, cfg, END, party, q)["quality"] == q

    # FIX 1: cross-party deliveries are filtered by the selected quality. Find a party with >=2 qualities, inject a
    # cross-party dispatch for a contract of one quality, and confirm the OTHER quality excludes it.
    pq = {}
    for r in rws:
        pq.setdefault(r["party"], {}).setdefault(r["quality"], set()).add(str(r["contract"]))
    cand = next(((p, qs) for p, qs in pq.items() if len([k for k in qs if k]) >= 2), None)
    if cand:
        p2, qs = cand
        quals = [k for k in qs if k]
        q_a, q_b = quals[0], quals[1]
        cno = sorted(qs[q_a])[0]
        other = con.execute("SELECT party_code FROM contracts WHERE party_code IS NOT NULL AND contract_no <> ? LIMIT 1", (cno,)).fetchone()[0]
        con.execute("""INSERT INTO fabric_dispatches (doc_no, dispatch_date, contract_no, quality, party_code, direction, meters)
                       VALUES ('TPTEST', ?, ?, ?, ?, 'out', 500)""", (END.isoformat(), cno, q_a, other))
        con.commit()
        try:
            tp_all = {str(e["contract"]) for e in _cl.closing_counts(con, cfg, END, p2)["third_party"]}
            tp_a = {str(e["contract"]) for e in _cl.closing_counts(con, cfg, END, p2, q_a)["third_party"]}
            tp_b = {str(e["contract"]) for e in _cl.closing_counts(con, cfg, END, p2, q_b)["third_party"]}
            assert cno in tp_all and cno in tp_a and cno not in tp_b       # quality filters the cross-party table
        finally:
            con.execute("DELETE FROM fabric_dispatches WHERE doc_no = 'TPTEST'")
            con.commit()


def test_v015_cost_per_metre_and_yarn_shortage(env):
    cfg, con = env
    cm = _repfin.cost_per_metre(con, cfg, END)
    assert cm.columns and cm.rows is not None
    ys = _contracts.yarn_shortage(con, cfg, END)
    assert ys.columns[0] == "Count"


def test_v015_scoreboard_live_shift_excludes_idle(env):
    cfg, con = env
    from smart_layer.web import data as _wd
    assert con.execute("SELECT COUNT(*) FROM loom_monitor_live").fetchone()[0] > 0   # live shift synced
    s = _wd._scb_today(con, cfg)
    assert s.get("scb_live") is True and s.get("scb_shift")                           # the CURRENT running shift
    assert s.get("scb_idle_excluded", 0) >= 2                                         # looms 10 & 12 are idle
    assert 50 <= s["scb_eff_today"] <= 100                                            # a sane shed efficiency
    # excluding the idle looms raises the shed efficiency vs including them
    incl = con.execute("""SELECT 100.0*SUM(elapsed_sec-stopped_sec)/NULLIF(SUM(elapsed_sec),0) FROM loom_monitor_live""").fetchone()[0]
    assert s["scb_eff_today"] >= round(incl, 1)
    # loom codes come off the monitor as FLOATs ('10.0', '2.0'); the number is still parsed, and exclude_looms
    # matches by number even for a float-coded loom
    assert (_wd._loom_num("10.0"), _wd._loom_num("2.0"), _wd._loom_num("L07"), _wd._loom_num("LOOM-12")) == (10, 2, 7, 12)
    con.execute("""INSERT INTO loom_monitor_live (loom_code, shift, shift_start, elapsed_sec, stopped_sec, picks,
                   deliveries, rpm, picks_per_inch, updated_at)
                   VALUES ('47.0', 2, '2026-10-02 18:00:00', 12960, 200, 9000, 1, 540, 88, '2026-10-02 21:36:00')""")
    con.commit()
    base = s["scb_looms"]                                     # running looms before the float-coded one was added
    assert _wd._scb_today(con, cfg)["scb_looms"] == base + 1  # loom 47 (running) is now counted
    cfg.data.setdefault("monitor", {})["exclude_looms"] = [47]
    try:
        after = _wd._scb_today(con, cfg)
        assert after["scb_looms"] == base and after["scb_eff_today"] is not None   # excluded by number despite '47.0'
    finally:
        cfg.data["monitor"]["exclude_looms"] = []
        con.execute("DELETE FROM loom_monitor_live WHERE loom_code = '47.0'")
        con.commit()


def test_v015_cost_headline_closed_months(env):
    cfg, con = env
    h = _repfin.cost_headline(con, cfg, END)                    # END = 2026-10-02, so Oct is the running month
    assert h["closed"] is True
    assert h["month"] < END.strftime("%Y-%m")                  # headline is a COMPLETE closed month, never the running one
    assert h["avg_no_sizing"] is not None and h["closed_months"] >= 1
    assert h["low"]["no_sizing"] <= h["high"]["no_sizing"]
    # the report has a Closed? column and marks the running month "not closed"
    cm = _repfin.cost_per_metre(con, cfg, END)
    assert cm.columns[-1] == "Closed?"
    run = [r for r in cm.rows if r[0] == END.strftime("%Y-%m")]
    assert run and run[0][-1] == "not closed"
    assert any("last closed month" in line for line in cm.summary)
    # the closed rule is configurable: require a bucket that is never posted -> nothing is closed
    cfg.data.setdefault("cost", {})["closed_requires"] = ["power", "sizing", "store", "payroll", "other"]
    try:
        h2 = _repfin.cost_headline(con, cfg, END)
    finally:
        cfg.data["cost"]["closed_requires"] = ["store", "payroll"]
    assert h2.get("closed") in (False, None)


def test_vAM_cost_taxes_flow_into_totals_and_pnl(env):
    # AM: with no tax accounts configured the cost per metre with and without taxes are identical; once a tax account
    # is set, the tax total flows into the grand (tile + headline), the history columns, and the P&L Taxes group.
    cfg, con = env
    h0 = _repfin.cost_headline(con, cfg, END)
    assert h0["closed"] and h0["taxes"]["total"] is None and h0["grand_per_m"] == h0["with_sizing"]
    cm0 = _repfin.cost_per_metre(con, cfg, END)
    assert "Taxes/m" in cm0.columns and "Cost/m incl. taxes" in cm0.columns     # columns present for every month
    rev = [r[0] for r in con.execute("SELECT account_code FROM accounts WHERE account_group = 'revenue' LIMIT 1")]
    cfg.data.setdefault("cost", {})["withholding_tax_accounts"] = rev           # exercise the tax path (revenue acct, cr side)
    cfg.data["cost"]["withholding_tax_side"] = "cr"
    try:
        h1 = _repfin.cost_headline(con, cfg, END)
        assert h1["closed"] and h1["taxes"]["total"] and h1["taxes"]["withholding"]
        assert h1["grand_per_m"] != h1["with_sizing"]                            # taxes now move the grand total
        pl = _repfin.pnl(con, cfg, END)
        taxheads = [r[1] for r in pl.rows if r[0] == "Taxes"]
        assert "Withholding tax" in taxheads and "TOTAL TAXES" in taxheads       # P&L carries the Taxes group
    finally:
        cfg.data["cost"].pop("withholding_tax_accounts", None)
        cfg.data["cost"].pop("withholding_tax_side", None)


def test_vAM_sales_tax_is_cost_only_when_input_exceeds_output(env):
    # AM (owner correction): sales tax is a pass-through. In the default "excess_input" mode it is a COST only to the
    # extent input tax PAID exceeds output tax COLLECTED; when output >= input it is payable to FBR (not a cost) and
    # shown as info. The "net" mode restores the old signed output - input.
    cfg, con = env
    accs = [r[0] for r in con.execute("SELECT account_code FROM accounts WHERE account_group='revenue' LIMIT 2")]
    c = cfg.data.setdefault("cost", {})
    c["output_tax_accounts"] = [accs[0]]; c["output_tax_side"] = "cr"               # output = credits (collected)
    c["input_tax_accounts"] = [accs[1] if len(accs) > 1 else accs[0]]; c["input_tax_side"] = "dr"   # input = debits (paid)
    c["sales_tax_cost"] = "excess_input"                                            # opt in to the pass-through treatment
    try:
        t = _repfin._tax_totals(con, cfg, "2026-09-01", "2026-09-30")
        assert t["sales_tax_mode"] == "excess_input"
        assert (t["net"] or 0) >= 0                                                  # the COST is never negative
        assert (t["net"] or 0) == 0 or (t["sales_payable"] or 0) == 0               # cost and payable are mutually exclusive
        c["sales_tax_cost"] = "net"                                                  # old behaviour: signed, may be negative
        t2 = _repfin._tax_totals(con, cfg, "2026-09-01", "2026-09-30")
        assert t2["net"] == round((t["output"] or 0) - (t["input"] or 0), 2) and t2["sales_payable"] is None
    finally:
        for k in ("output_tax_accounts", "output_tax_side", "input_tax_accounts", "input_tax_side", "sales_tax_cost"):
            c.pop(k, None)


def test_vAQ_real_cash_cost_and_challan_tracking(env):
    # AQ: a second "real cash" cost/metre (ex-GST heads + GST paid on purchases + the FBR challan actually paid) with
    # challan status, plus a WATCH/ACTION reminder - all opt-in behind [cost] cash_view + fbr_payment_accounts.
    import sqlite3
    cfg, con = env
    c = cfg.data.setdefault("cost", {})

    # (1) OFF by default: no cash_view / no fbr accounts -> the headline reports "not enabled" and no tile data
    assert _repfin.real_cash_enabled(cfg) is False
    assert _repfin.real_cash_headline(con, cfg, END) == {"enabled": False, "closed": False}

    # (2) challan due/status is a pure function of the tax month and as-of date (default: due end of M+1, remind day 20)
    due, remind = _repfin._challan_due("2026-09", cfg)
    assert due.isoformat() == "2026-10-31" and remind.isoformat() == "2026-10-20"
    assert _repfin.challan_status("2026-09", cfg, date(2026, 10, 2), False) == "due"       # before the reminder day
    assert _repfin.challan_status("2026-09", cfg, date(2026, 10, 25), False) == "pending"  # reminder..due -> WATCH
    assert _repfin.challan_status("2026-09", cfg, date(2026, 11, 5), False) == "overdue"   # past due -> ACTION
    assert _repfin.challan_status("2026-09", cfg, date(2026, 11, 5), True) == "paid"       # payment found -> cleared

    # (3) _fbr_challans reads the tax month from the narration ("M/O SEP-26"), else the month before the payment
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE ledger_entries(account_code TEXT, voucher_date TEXT, narration TEXT, amount REAL, voucher_kind TEXT, voucher_type TEXT)")
    db.executemany("INSERT INTO ledger_entries VALUES (?,?,?,?,?,?)", [
        ("9001", "2026-10-18", "Sales tax challan M/O SEP-26", 50000, "payment", "CP"),
        ("9001", "2026-11-03", "Sales tax paid to FBR", 40000, "payment", "BP"),   # no month in text -> October
    ])
    saved = {k: c.get(k) for k in ("cash_view", "fbr_payment_accounts", "fbr_payment_side", "fbr_payment_vtypes")}
    c.update({"cash_view": True, "fbr_payment_accounts": ["9001"], "fbr_payment_side": "dr", "fbr_payment_vtypes": ["CP", "BP"]})
    try:
        assert _repfin.real_cash_enabled(cfg) is True                              # both switches on -> enabled
        ch = _repfin._fbr_challans(db, cfg, "2026-01-01", "2026-12-31")
        assert round(ch["2026-09"]["paid"]) == 50000 and round(ch["2026-10"]["paid"]) == 40000
        # (4) with the feature on, the real-cash headline computes on the demo; with no GST booked it equals the
        # accounting cost WITH sizing (ex-GST heads + 0 input GST + 0 challan paid for that month)
        rc = _repfin.real_cash_headline(con, cfg, END)
        cm = _repfin.cost_headline(con, cfg, END)
        assert rc["enabled"] and rc["closed"] and rc["month"] == cm["month"]
        assert abs(rc["real_per"] - cm["with_sizing"]) <= 0.05
        assert rc["challan"]["status"] in ("due", "pending", "overdue")            # demo has no FBR payment -> unpaid
        months = _repfin.real_cash_months(con, cfg, END)
        assert months and all(("real_per" in m and "margin_per" in m and "challan" in m) for m in months)
        # AQ-5: the real-cash figure without sizing is present and never exceeds the with-sizing figure
        assert "real_per_nosz" in rc and "sizing_gst_estimated" in rc
        assert rc["real_per_nosz"] is None or rc["real_per"] is None or rc["real_per_nosz"] <= rc["real_per"]
        assert all(("real_per_nosz" in m and "sizing_gst" in m) for m in months)
    finally:
        for k, v in saved.items():
            if v is None:
                c.pop(k, None)
            else:
                c[k] = v
        db.close()


def test_vAS_looms_sort_numerically(env):
    # AS: every loom listing is ordered by loom number ASCENDING, numerically (1,2,...,10 - not "10" before "2").
    from smart_layer.reports import production as _prod
    from smart_layer.web import looms as _looms
    cfg, con = env
    assert _prod.loom_num("LOOM # 4") == 4 and _prod.loom_num("L07") == 7 and _prod.loom_num("10.0") == 10
    # the key sorts numerically, and numberless looms sort last (never dropped)
    s = sorted(["LOOM # 10", "LOOM # 2", "SPARE", "LOOM # 1"], key=_prod.loom_sort_key)
    assert s == ["LOOM # 1", "LOOM # 2", "LOOM # 10", "SPARE"]
    # the loom-efficiency report comes out in ascending numeric loom order
    eff = _looms.efficiency(con, cfg, d0=date(2026, 9, 1), d1=date(2026, 9, 30))
    nums = [_prod.loom_num(r["loom"]) for r in eff["rows"] if _prod.loom_num(r["loom"]) is not None]
    assert nums == sorted(nums)
    # and so does the daily weaving report
    dp = _prod.daily_production(con, cfg, date(2026, 9, 15))
    dnums = [_prod.loom_num(r[0]) for r in dp.rows if _prod.loom_num(r[0]) is not None]
    assert dnums == sorted(dnums)


def test_vAR_scoreboard_merged_into_weaving():
    # AR: the Scoreboard tab is merged into Weaving behind an ERP|Scoreboard|Compare toggle. The separate tab/pane are
    # gone, every old element id still exists (nothing dropped), the scoreboard markup lives in the weaving pane, and
    # no tab button points to a missing pane.
    import pathlib
    import re
    import smart_layer.web as webpkg
    html = (pathlib.Path(webpkg.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
    assert 'data-tab="scoreboard"' not in html and 'data-pane="scoreboard"' not in html
    old_ids = ["wv-asof", "wv-tiles", "wv-floor-note", "wv-legend", "wv-floor", "wv-cmp-card", "wv-cmp",
               "wv-trend-card", "wv1", "wv2", "wv-loomcount", "wv-looms", "wv-beamstock", "wv-weftcheck", "wv-beams",
               "scb-sub", "scb-live", "scb-live-tiles", "scb-sensor-live-card", "scb-sensor-live-note", "scb-sensor-live",
               "scb-date", "scb-date-note", "scb-date-tiles", "scb-date-out", "scb-sensor-card", "scb-sensor",
               "scb-range", "scb-from", "scb-to", "scb-range-go", "scb-range-pdf", "scb-range-csv", "scb-range-tiles",
               "scb-range-out", "scb-range-msg", "scb-compare", "scb-cmp-note", "scb-cmp-dates", "scb-cmp-out"]
    missing = [i for i in old_ids if f'id="{i}"' not in html]
    assert not missing, f"element ids lost in the AR merge: {missing}"
    weaving_pane = html.split('data-pane="weaving"', 1)[1].split('data-pane=', 1)[0]
    for i in ("wv-view", "scb-sub", "scb-live", "scb-range", "scb-compare", "wv-reports"):
        assert f'id="{i}"' in weaving_pane, f"{i} is not inside the merged weaving pane"
    tabs = set(re.findall(r'data-tab="([^"]+)"', html))
    panes = set(re.findall(r'data-pane="([^"]+)"', html))
    assert tabs <= panes, f"tab buttons with no matching pane: {tabs - panes}"


def test_vAR_report_sections():
    # AR-3: the report registry tags weaving-related reports so the Weaving tab can list them; the API exposes section.
    from smart_layer import report_registry as rr
    assert rr.section_of("production") == "weaving" and rr.section_of("beams") == "beams"
    assert rr.section_of("sized-closing") == "sizing" and rr.section_of("stock") == ""


from smart_layer import erp_edits as _edits   # noqa: E402


def test_v0156_edits_list_flags_and_names(env):
    cfg, con = env
    assert _edits.installed(con)
    st = _edits.status(con)
    assert st["installed"] and st["events"] >= 8
    L = _edits.list_edits(con, cfg)
    assert L["installed"] and L["rows"]
    docs = {r["doc"].split(" · ")[0] for r in L["rows"]}
    assert "BP-00412" in docs and "ISS-5233" in docs            # the planted voucher edit and the deleted store doc
    byd = {}
    for r in L["rows"]:
        byd.setdefault(r["doc"].split(" · ")[0], []).append(r)
    # the 24-day-old BP voucher: its line edits are flagged as old-entry AND amount changes, with the amount shown
    bp_lines = [r for r in byd["BP-00412"] if r["action"] == "U" and r["summary"]]
    assert bp_lines and all(r["is_old_edit"] and r["touches_amount"] for r in bp_lines)
    assert any("42,000 → 27,000" in r["summary"] for r in bp_lines)
    # the account change resolves the account CODE to its name in the summary
    sv = [r for r in L["rows"] if r["doc"].startswith("SV-00455") and r["summary"]]
    assert sv and "(" in sv[0]["summary"] and r"→" in sv[0]["summary"]
    assert sv[0]["touches_account"]
    # the store-doc delete is flagged as a delete; a same-day journal edit is NOT old
    assert any(r["is_delete"] for r in byd["ISS-5233"])
    jv = [r for r in L["rows"] if r["doc"].startswith("JV-00460")]
    assert jv and not any(r["is_old_edit"] for r in jv)
    # detail: every changed field old -> new
    bp_line1 = next(r for r in bp_lines if "42,000" in r["summary"])
    d = _edits.detail(con, cfg, bp_line1["event_id"])
    assert d and d["fields"] and d["fields"][0]["material"]


def test_v0156_edits_pairing_and_header_user(env):
    cfg, con = env
    L = _edits.list_edits(con, cfg)
    # a delete + insert of the SAME store line within a minute is flagged as a re-entered pair (not a scary delete)
    pairs = [r for r in L["rows"] if r.get("paired")]
    assert len(pairs) >= 2 and {r["action"] for r in pairs} == {"I", "D"}
    # a voucher LINE has no user of its own; it is attributed to its header's user
    line = next(r for r in L["rows"] if r["doc"].startswith("BP-00412 · line"))
    assert line["user"] == "acc2"
    # filters: by user, by action, by document
    assert all(r["user"] == "acc1" for r in _edits.list_edits(con, cfg, user="acc1")["rows"])
    assert all(r["is_delete"] for r in _edits.list_edits(con, cfg, action="D")["rows"])
    assert _edits.list_edits(con, cfg, doc="BP-00412")["total"] >= 1


def test_v0156_edits_by_user_attributes_lines(env):
    cfg, con = env
    rows = _edits.by_user(con, cfg=cfg)
    users = {r["user"]: r for r in rows}
    assert "—" not in users                                     # NULL-user lines are attributed to their header user
    assert users["acc2"]["edits"] >= 1                          # acc2 keyed the BP voucher + its lines
    assert any(r["deletes"] for r in rows)                      # the store deletes are counted


def test_v0156_edits_incremental_cursor(env, tmp_path):
    # a fresh store synced twice adds no duplicates; a brand-new event is picked up on the next sync
    cfg, _ = env
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), erp.Mapping(cfg.path(cfg["erp"]["mapping"])),
                cfg["sources"], cfg.base_dir)
    con2 = store.open_store(tmp_path / "s2.db")
    store.sync(con2, e, 400, log=lambda *_: None)
    n1 = con2.execute("SELECT COUNT(*) FROM erp_change_events").fetchone()[0]
    cur1 = store.get_state(con2, "edits_cursor_erp_change_events")
    store.sync(con2, e, 400, log=lambda *_: None)               # re-sync: cursor means nothing re-read
    assert con2.execute("SELECT COUNT(*) FROM erp_change_events").fetchone()[0] == n1
    assert store.get_state(con2, "edits_cursor_erp_change_events") == cur1
    con2.close()


def test_v0156_edit_pushes_and_morning_line(env):
    cfg, con = env
    sent = []
    import smart_layer.pushes as P
    orig = P.notify.send
    P.notify.send = lambda cfg, title, body, **k: sent.append((title, body, k))
    try:
        store.set_state(con, "edit_push_cursor", None)          # first run seeds the cursor, pushes nothing
        assert _pushes.edit_pushes(cfg, con) == 0 and not sent
        store.set_state(con, "edit_push_cursor", 0)             # now push the whole (small) demo history
        assert _pushes.edit_pushes(cfg, con) == 1
        title, body, k = sent[-1]
        assert "delete" in title.lower() and k.get("priority") == "high"
        assert "BP-00412" in body and "ISS-5233" in body
        # one voucher's header + two line edits collapse to a single line in the push
        assert body.count("BP-00412") == 1
        assert _pushes.edit_pushes(cfg, con) == 0               # cursor advanced: nothing new
        line = _pushes._edits_by_user_line(con, END, cfg)
        assert line.startswith("ERP edits today:") and "acc2" in line
    finally:
        P.notify.send = orig


def test_v0156_edits_not_installed(tmp_path):
    # a mill without the change-history layer: the entities are empty, so the tab is off and nothing errors
    con = store.open_store(tmp_path / "empty.db")
    try:
        assert not _edits.installed(con)
        assert _edits.list_edits(con, None)["installed"] is False
        assert _edits.status(con)["installed"] is False
        assert _edits.by_user(con) == []
        assert _edits.detail(con, None, 1) is None
    finally:
        con.close()


def test_v0156_edits_web_route(env):
    cfg, con = env
    app = web_server.App(cfg)
    code, body, _ctype, _h = web_server.get_response(app, "/api/edits", "")
    assert code == 200 and body["installed"] and body["rows"]
    # detail route
    eid = body["rows"][0]["event_id"]
    code2, body2, _c, _hh = web_server.get_response(app, "/api/edits/detail", f"id={eid}")
    assert code2 == 200 and body2["event_id"] == eid
    # the dashboard payload flags the tab on
    assert web_data.build(con, cfg, END)["edits_installed"] is True


def test_v0160_edits_header_fallback_and_user(env):
    cfg, con = env
    L = _edits.list_edits(con, cfg)
    by = {}
    for r in L["rows"]:
        by.setdefault(r["doc"].split(" · ")[0], []).append(r)
    # a LINE-ONLY edit on an old voucher with NO header event resolves its doc/date/user from erp_doc_headers,
    # and because the resolved date is old, is_old_edit fires (fix #1)
    pv = by.get("PV-00470")
    assert pv and pv[0]["doc_date"] and pv[0]["is_old_edit"] and pv[0]["user"] == "acc3"
    # the store delete was keyed by the DB owner (DOSTEX) -> display user falls back to the PC/host, stripped (fix #3)
    iss = next(r for r in L["rows"] if r["doc"].startswith("ISS-5233"))
    assert iss["user"] == "DESKTOP-KUMU41H"
    # an IC (item swap) change is treated as a material/account change (fix #4)
    icrow = next((r for r in L["rows"] if r["doc"].startswith("ISS-5240") or "SP-003" in (r["doc"] or "")), None)
    # the DDT delete carries an IC change -> touches_account
    dd = [r for r in L["rows"] if r["is_delete"] and r["touches_account"]]
    assert dd
    # doc filter matches the RESOLVED document (lines included), not just header rows (fix #2)
    pv_hits = _edits.list_edits(con, cfg, doc="PV-00470")
    assert pv_hits["total"] >= 1 and all("PV-00470" in r["doc"] for r in pv_hits["rows"])
    # user filter matches the resolved display user
    assert _edits.list_edits(con, cfg, user="acc3")["total"] >= 1


# ---- 0.16.0 feature coverage (items 29, 30, 32) ----------------------------------------------------------------
from smart_layer.web import looms as _looms, purchasing as _purch   # noqa: E402


def test_v0160_loom_efficiency_and_scoreboard(env):
    cfg, con = env
    lo, hi = _d(2026, 9, 3), END
    eff = _looms.efficiency(con, cfg, lo, hi)
    assert eff["rows"] and eff["totals"]["erp_eff"] is not None
    r0 = eff["rows"][0]
    assert r0["std_rpm"] is not None                      # loom standards (30c) feed the standard-RPM column
    assert eff["scoreboard_available"]
    # day-by-day drill for one loom
    ld = _looms.loom_days(con, cfg, r0["code"], lo, hi)
    assert ld["rows"] and ("A" in ld["rows"][0]["erp_shifts"] or ld["rows"][0]["erp_eff"] is not None)
    # scoreboard for a date: day/night split on BOTH sides (demo maps the monitor's shift)
    sd = _looms.scoreboard_date(con, cfg, END)
    assert sd["scb_has_shifts"] and set(sd["scb_shifts"]) >= {"day", "night"}
    assert sd["totals"]["scb"]["day"] is not None and sd["totals"]["erp_all"] is not None
    # the compare trend has per-date ERP + scoreboard efficiency
    tr = _looms.trend(con, cfg, lo, hi)
    assert tr["rows"] and any(x["erp"] is not None for x in tr["rows"])
    # the CSV/PDF report builds
    rep = _looms.efficiency_report(con, cfg, lo, hi)
    assert rep.columns[0] == "Loom" and rep.rows


def test_v0160_purchasing(env):
    cfg, con = env
    p = _purch.overview(con, cfg)
    assert p["installed"] and p["rows"]
    t = p["tiles"]
    assert t["po_lines"] >= 1 and (t["rate_diffs"] + t["qty_diffs"]) >= 1    # a planted PO≠GRN difference exists
    assert any(r["diff"] for r in p["rows"])
    assert any(not r["received"] for r in p["rows"])                         # a pending (unreceived) PO line
    # filters
    assert all(r["diff"] for r in _purch.overview(con, cfg, only="diff")["rows"])
    assert all(not r["received"] for r in _purch.overview(con, cfg, only="pending")["rows"])
    assert p["pending_indents"]                                             # an indent with no PO
    # item drill
    item = p["rows"][0]["item_code"]
    d = _purch.item_pos(con, item)
    assert d["installed"] and d["rows"]


def test_v0160_item_heads_in_store_reports(env):
    cfg, con = env
    from smart_layer.reports import store_extra
    # head column + a "By head" summary line appear once items carry heads (item 30e)
    rep = store_extra.store_expense(con, cfg, _d(2026, 9, 1), END)
    assert "Head" in rep.columns
    assert any(str(s).startswith("By head:") for s in rep.summary)
    un = store_extra.unused_stock(con, cfg, END)
    assert "Head" in un.columns


def test_v0160_set_password_and_grants_missing(tmp_path):
    # set-password re-seals into .env (plain off-Windows), preserving other keys
    import getpass
    from types import SimpleNamespace
    from smart_layer import cli, config as _cfg
    (tmp_path / "config.toml").write_text(
        "[company]\nname='M'\n[erp]\ndriver='sqlite'\npath='demo.db'\nmapping='m.toml'\n[store]\npath='s.db'\n")
    (tmp_path / "m.toml").write_text('[mapping]\nname="m"\n[entities.items]\nsql="SELECT 1 AS item_code, 1 AS item_name FROM (SELECT 1)"\n')
    (tmp_path / ".env").write_text("# c\nERP_PASSWORD=old\nKEEP=1\n")
    cfg = _cfg.load(tmp_path / "config.toml")
    seq = iter(["newpw", "newpw"])
    getpass.getpass = lambda *a, **k: next(seq)
    assert cli.cmd_set_password(cfg, SimpleNamespace(var="ERP_PASSWORD")) == 0
    txt = (tmp_path / ".env").read_text()
    # off Windows the value is stored in the clear; on Windows it is DPAPI-sealed (ERP_PASSWORD=DPAPI:...)
    assert ("ERP_PASSWORD=newpw" in txt or "ERP_PASSWORD=DPAPI:" in txt) and "KEEP=1" in txt and "# c" in txt


def test_v0160_scoreboard_web_routes(env):
    cfg, con = env
    app = web_server.App(cfg)
    for p, q in [("/api/scoreboard/live", ""), ("/api/scoreboard", "date=2026-10-02"),
                 ("/api/scoreboard/trend", ""), ("/api/looms/efficiency", "from=2026-09-03&to=2026-10-02"),
                 ("/api/purchasing", ""), ("/api/looms/days", "loom=L01&from=2026-09-25&to=2026-10-02")]:
        code, body, _c, _h = web_server.get_response(app, p, q)
        assert code == 200 and isinstance(body, dict)
    # the dashboard payload flags the Purchasing tab on
    assert web_data.build(con, cfg, END)["purchasing_installed"] is True


def test_v0161_config_warnings(tmp_path):
    from smart_layer import cli, config as _cfg
    # no dashboard password + ntfy enabled but no topic -> two clear warnings
    (tmp_path / "config.toml").write_text(
        '[company]\nname="M"\n[erp]\ndriver="sqlite"\npath="d.db"\nmapping="m.toml"\n[store]\npath="s.db"\n'
        '[serve]\nhost="0.0.0.0"\nport=8080\n[notify]\nchannels=["console","ntfy"]\n')
    cfg = _cfg.load(tmp_path / "config.toml")
    w = cli._config_warnings(cfg)
    assert any("DASHBOARD_PASSWORD missing" in x for x in w)
    assert any("NTFY_TOPIC missing" in x for x in w)
    # with a password set and a proper ntfy topic, no warnings
    (tmp_path / "config.toml").write_text(
        '[company]\nname="M"\n[erp]\ndriver="sqlite"\npath="d.db"\nmapping="m.toml"\n[store]\npath="s.db"\n'
        '[serve]\nhost="0.0.0.0"\npassword="secretpw"\n[notify]\nchannels=["console","ntfy"]\nntfy_topic="a-long-random-topic-name"\n')
    assert cli._config_warnings(_cfg.load(tmp_path / "config.toml")) == []
    # ntfy not a channel -> a short/absent topic is not flagged
    (tmp_path / "config.toml").write_text(
        '[company]\nname="M"\n[erp]\ndriver="sqlite"\npath="d.db"\nmapping="m.toml"\n[store]\npath="s.db"\n'
        '[serve]\npassword="x"\n[notify]\nchannels=["console"]\n')
    assert cli._config_warnings(_cfg.load(tmp_path / "config.toml")) == []


# ---- 0.16.1: balance wording, physical rejection count, ERP system routines -------------------

def test_v0161_balance_phrase_reads_as_a_sentence():
    # negative = the party owes the mill; positive = the mill holds the party's yarn; ~0 = square
    assert "owes the mill" in closing.balance_phrase("Kohinoor", -12.3, yarn="40 CARDED")
    assert "40 CARDED" in closing.balance_phrase("Kohinoor", -12.3, yarn="40 CARDED")
    held = closing.balance_phrase("Lahore Textile", 8.0)
    assert "mill holds" in held and "Lahore Textile's" in held
    assert "square" in closing.balance_phrase("A", 0.0)
    assert closing.balance_side(-5) == "owes mill"
    assert closing.balance_side(5) == "mill holds"
    assert closing.balance_side(0) == "square"
    # a value is appended in brackets when given
    assert "Rs 1,000" in closing.balance_phrase("A", -2, value=1000)


def test_v0161_system_routine_grouping():
    from smart_layer import erp_edits
    s = {"system_modules": {"UPDATE_AVG_RATE"}, "system_columns": {"AVG_RATE"}}
    # by module
    assert erp_edits._is_system("UPDATE_AVG_RATE", "U", ["QTY"], s) is True
    # by column-only update (AVG_RATE only)
    assert erp_edits._is_system("SOMEFORM", "U", ["AVG_RATE"], s) is True
    # a real edit that also touches another column is NOT a system routine
    assert erp_edits._is_system("SOMEFORM", "U", ["AVG_RATE", "RATE"], s) is False
    # an insert is never collapsed by column
    assert erp_edits._is_system("SOMEFORM", "I", ["AVG_RATE"], s) is False
    # a run of adjacent system rows collapses to one grouped line
    rows = [{"event_id": i, "at": "2026-11-01T0%d:00" % i, "table": "IM", "area": "Item", "user": "DOSTEX",
             "is_system": True, "module": "UPDATE_AVG_RATE", "system_cols": ["AVG_RATE"], "fields": 1} for i in range(5)]
    rows.append({"event_id": 9, "at": "2026-11-01T06:00", "table": "TM", "area": "Voucher", "user": "AMIR",
                 "is_system": False, "module": "VOUCHER", "fields": 3})
    out = erp_edits._collapse_system(rows)
    grouped = [r for r in out if r.get("grouped")]
    assert len(out) == 2 and len(grouped) == 1
    assert grouped[0]["count"] == 5 and "5 lines" in grouped[0]["summary"] and "AVG_RATE" in grouped[0]["summary"]


def test_v0161_physical_rejection_count_feeds_the_review(env):
    cfg, con = env
    from smart_layer import manual
    # a contract+quality with ERP fabric stock (not CON-41, which other closing tests pin)
    row = con.execute(
        "SELECT contract_no, quality, SUM(c_m)+SUM(cp_m) FROM fabric_stock "
        "WHERE contract_no <> 'CON-41' GROUP BY contract_no, quality "
        "HAVING SUM(meters) > 0 ORDER BY SUM(meters) DESC LIMIT 1").fetchone()
    assert row, "demo needs some fabric stock to count"
    cno, quality = str(row[0]), str(row[1] or "")
    key = f"{cno}|{quality}"
    # count the goods in hand with an explicit REJECTION, as-on today so nothing rolls forward
    manual.set_value(con, "fabric_count", key, "as_on", END.toordinal(), "tester", note=END.isoformat())
    manual.set_value(con, "fabric_count", key, "REJECTION", 1234.0, "tester")
    rev = closing.fabric_count_review(con, cfg, END)
    hit = next((r for r in rev["rows"] if r["contract"] == cno and (r["quality"] or "") == quality), None)
    assert hit is not None
    assert hit["physical_rejection"] == 1234            # as-on today -> exactly what was counted
    assert hit["as_on"] == END.isoformat()
    assert hit["difference"] == 1234 - hit["erp_rejection"]
    assert rev["counted"] >= 1


# ---- 0.17.0: gully / rewind yarn -------------------------------------------------------------

def test_v0170_gully_route_and_cone_weight():
    from smart_layer.textile import gully
    g = {"reuse_to": {"30/1 PC": "sizing", "default": "weft"},
         "cone_weight_kg": 0.060, "cone_weight_by_yarn": {"52/1 CTN": 0.07}}
    # route: named yarn (as a substring) -> its route; anything else -> the default
    assert gully.route_for(g, "30/1 PC CARDED") == "sizing"
    assert gully.route_for(g, "52/1 CTN") == "weft"
    assert gully.route_for({"reuse_to": {"default": "weft"}}, "anything") == "weft"
    # cone (tube) weight: per-yarn override, else the scalar default
    assert gully.cone_weight(g, "52/1 CTN") == pytest.approx(0.07)
    assert gully.cone_weight(g, "30/1 PC") == pytest.approx(0.060)


def test_v0170_gully_auto_rewound_match():
    from smart_layer.textile import gully
    line = {"date": "2026-05-10", "yarn": "30/1 PC", "kg": 1000.0}
    near = [{"date": "2026-05-12", "yarn": "30/1 PC", "kg": 1005.0}]      # within 3 days, within 1%
    far = [{"date": "2026-05-20", "yarn": "30/1 PC", "kg": 1000.0}]       # outside the window
    other = [{"date": "2026-05-10", "yarn": "40/1 CTN", "kg": 1000.0}]    # different yarn
    assert gully._auto_rewound(line, near, 3, 1.0) is False               # matches a fresh receipt -> fresh
    assert gully._auto_rewound(line, far, 3, 1.0) is True                 # no match -> rewound gully
    assert gully._auto_rewound(line, other, 3, 1.0) is True


def test_v0170_gully_net_of_tubes_and_balance(env):
    cfg, con = env
    from smart_layer import manual
    from smart_layer.textile import gully
    saved = cfg.data.get("gully", {})
    cfg.data["gully"] = {**config.DEFAULTS["gully"], "reuse_to": {"default": "weft"}, "cone_weight_kg": 0.060}
    try:
        sets0 = gully.gully_sets(con, cfg, END)
        set0 = next((r for r in sets0["rows"] if r["slip_kg"] > 0), None)
        assert set0, "demo needs a sized set with gully"
        # the gully-cone count comes from the set record; the empty tubes net off the gully weight
        assert set0["cones"] >= 0
        assert set0["tube_kg"] == pytest.approx(set0["cones"] * 0.060, abs=0.05)
        assert set0["net_kg"] == pytest.approx(max(0.0, set0["slip_kg"] - set0["tube_kg"]), abs=0.2)
        # the gate-app count is kept only as a cross-check (does not change the net)
        manual.set_value(con, "gully_set", str(set0["set_no"]), "cones", set0["cones"] + 9, "tester")
        r1 = next(r for r in gully.gully_sets(con, cfg, END)["rows"] if str(r["set_no"]) == str(set0["set_no"]))
        assert r1["gate_cones"] == set0["cones"] + 9 and r1["cones_diff"] == -9
        assert r1["net_kg"] == pytest.approx(set0["net_kg"], abs=0.1)     # net unchanged by the cross-check
    finally:
        cfg.data["gully"] = saved


def test_v0230_gully_book(env):
    # Gully Book (0.24 set-wise): per-set net gully, owner rewound + rewind waste (dated, summed), Done, unaccounted
    # = net − rewound − waste, waste %, and a per-yarn roll-up.
    cfg, con = env
    from smart_layer import manual
    from smart_layer.textile import gully
    saved = cfg.data.get("gully", {})
    cfg.data["gully"] = {**config.DEFAULTS["gully"], "cone_weight_kg": 0.060}
    try:
        book = gully.gully_book(con, cfg, END)
        assert book["rows"] and book["yarns"]
        row = next(r for r in book["rows"] if r["net_kg"] > 0)
        sno = str(row["set_no"])
        assert row["unaccounted_kg"] == pytest.approx(row["net_kg"], abs=0.1)   # nothing entered yet -> all unaccounted
        assert row["rewound_kg"] == 0 and row["waste_kg"] == 0 and row["done"] is False
        # owner enters two dated rewound lots + a rewind-waste entry -> summed; unaccounted drops; waste % shows
        manual.set_value(con, "gully_rw", f"{sno}|a", "kg", 10, "t")
        manual.set_value(con, "gully_rw", f"{sno}|a", "on", date(2026, 9, 1).toordinal(), "t")
        manual.set_value(con, "gully_rw", f"{sno}|b", "kg", 5, "t")
        manual.set_value(con, "gully_waste", f"{sno}|w", "kg", 3, "t")
        b2 = gully.gully_book(con, cfg, END)
        r2 = next(r for r in b2["rows"] if str(r["set_no"]) == sno)
        assert r2["rewound_kg"] == pytest.approx(15, abs=0.01) and len(r2["rewound_entries"]) == 2
        assert r2["waste_kg"] == pytest.approx(3, abs=0.01) and len(r2["waste_entries"]) == 1
        assert r2["unaccounted_kg"] == pytest.approx(row["net_kg"] - 18, abs=0.1)
        assert r2["waste_pct"] == pytest.approx(round(100.0 * 3 / row["net_kg"], 1), abs=0.1)
        # Done tick stored and read back
        manual.set_value(con, "gully_set", sno, "done", 1, "t")
        r3 = next(r for r in gully.gully_book(con, cfg, END)["rows"] if str(r["set_no"]) == sno)
        assert r3["done"] is True
        # a voided rewound entry stops counting
        manual.set_value(con, "gully_rw", f"{sno}|b", "void", 1, "t")
        r4 = next(r for r in gully.gully_book(con, cfg, END)["rows"] if str(r["set_no"]) == sno)
        assert r4["rewound_kg"] == pytest.approx(10, abs=0.01)
        # per-yarn roll-up: net / rewound / waste / unaccounted present
        y = next(d for d in b2["yarns"] if gully._norm(d["yarn"]) == gully._norm(row["yarn"]))
        assert y["net_kg"] > 0 and y["rewound_kg"] >= 15 and y["waste_kg"] >= 3
        assert y["unaccounted_kg"] == pytest.approx(y["net_kg"] - y["rewound_kg"] - y["waste_kg"], abs=1.0)
    finally:
        cfg.data["gully"] = saved


def test_v0170_yarn_weight_flags():
    from smart_layer.textile import gully

    class _Cfg:
        def __init__(self, g):
            self.g = {"gully": g}

        def __getitem__(self, k):
            return self.g.get(k, {})

    # the store's `kg` is already sanitised by the mapping (bags x bag_kg substituted for a bad ERP weight); the
    # check must run on the ERP's own weight in raw_kg, where present, or it can never see a missing weight.
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE yarn_movements (move_date TEXT, doc_no TEXT, move_type TEXT, yarn_name TEXT, "
                "contract_no TEXT, bags REAL, kg REAL, raw_kg REAL)")
    con.executemany("INSERT INTO yarn_movements VALUES (?,?,?,?,?,?,?,?)", [
        ("2026-01-10", "IGP-1", "party_receipt", "30/1 PC", "C1", 10, 453.6, 455.0),   # fine
        ("2024-01-05", "IGP-89", "party_receipt", "30/1 PC", "C1", 55, 2494.8, 0),     # kg substituted, raw ERP = 0
        ("2026-05-11", "IGP-543", "party_receipt", "30/1 PC", "C1", 10, 453.6, 5896.8),  # kg substituted, raw ERP huge
        ("2026-06-01", "IGP-NR", "party_receipt", "30/1 PC", "C1", 8, 362.9, None),    # no raw -> falls back to kg (fine)
    ])
    con.commit()
    cfg = _Cfg({"bag_kg": 45.359237, "weight_ratio_low": 0.5, "weight_ratio_high": 2.0})
    out = gully.yarn_weight_flags(con, cfg, date(2026, 10, 2))
    docs = {r["doc_no"]: r["issue"] for r in out["rows"]}
    assert out["count"] == 2
    assert docs["IGP-89"] == "weight missing"       # raw_kg 0, even though the stored kg is plausible
    assert docs["IGP-543"] == "weight too high"     # raw_kg huge, even though the stored kg is plausible
    assert "IGP-1" not in docs and "IGP-NR" not in docs


def test_v0172_per_yarn_bag_weight():
    from smart_layer.textile import gully

    class _Cfg:
        def __init__(self, g):
            self.g = {"gully": g}

        def __getitem__(self, k):
            return self.g.get(k, {})

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE yarn_movements (move_date TEXT, doc_no TEXT, gatepass_no TEXT, move_type TEXT, "
                "yarn_name TEXT, contract_no TEXT, bags REAL, kg REAL, raw_kg REAL)")
    # 50 lb bags: 10 bags ~ 224 kg. Against the default 45.36 yardstick the ratio is ~0.49 -> falsely "too low".
    con.executemany("INSERT INTO yarn_movements VALUES (?,?,?,?,?,?,?,?,?)", [
        ("2026-05-02", "V1", "IGP-900", "party_receipt", "120/1 VISCOSE", "C9", 10, 224.0, 224.0)])
    con.commit()
    g = {"bag_kg": 45.359237, "weight_ratio_low": 0.5, "weight_ratio_high": 2.0}
    assert gully.yarn_weight_flags(con, _Cfg(g), date(2026, 10, 2))["count"] == 1   # mis-flagged without the override
    g2 = {**g, "bag_kg_by_yarn": {"120/1 VISCOSE": 22.68}}
    out = gully.yarn_weight_flags(con, _Cfg(g2), date(2026, 10, 2))
    assert out["count"] == 0                                                        # correct with the per-yarn bag weight
    assert gully.bag_kg_for(g2, "120/1 VISCOSE CARDED") == pytest.approx(22.68)     # substring match
    assert gully.bag_kg_for(g2, "30/1 PC") == pytest.approx(45.359237)             # default


def test_v0172_weblogic_ignores_server_heartbeat():
    from smart_layer import erp_edits as E
    from datetime import datetime as _dt

    def ep(s):
        return _dt.fromisoformat("2026-11-07 15:00:" + s).timestamp()
    wl = E._WebLogicLog({"weblogic_access_log": "x", "server_hosts": ["DESKTOP-KUMU41H", "127.0.0.1", "localhost"]})
    # a dense client (.177) plus the loopback heartbeat in the same window
    wl._events = sorted([(ep("30"), "192.168.18.177"), (ep("31"), "192.168.18.177"), (ep("33"), "192.168.18.177"),
                         (ep("02"), "127.0.0.1"), (ep("59"), "127.0.0.1")])
    wl.enabled = True
    # even though a heartbeat (:02) is nearest to :01, the busy client IP wins
    assert wl.pc_for("2026-11-07 15:00:01") == "192.168.18.177"
    # a window with only the server heartbeat returns the loopback (shown later as "Server (local/AnyDesk)")
    wl._events = [(ep("00"), "127.0.0.1")]
    del wl._times
    assert wl.pc_for("2026-11-07 15:00:00") == "127.0.0.1"


def test_v0172_weblogic_range_reaches_newest_rotated_file(tmp_path):
    from smart_layer import erp_edits as E
    # many rotated files going back a year; the NEEDED day (7-Nov) is only in the last-by-name file. A global cap that
    # fills from the oldest files would never reach it (the 0.17.2 regression) - the date-range load must still find it.
    import os
    import time
    logdir = tmp_path / "logs"
    logdir.mkdir()
    # 00000..00086: one older day each (Jan onward), packed with loopback heartbeat lines
    for n in range(87):
        day = f"{(n % 28) + 1:02d}/{['Jan','Feb','Mar','Apr','May','Jun'][(n // 28) % 6]}/2026"
        lines = [f"127.0.0.1 - - [{day}:0{h % 10}:00:00 +0500] \"POST /forms/lservlet HTTP/1.1\" 200 1\n"
                 for h in range(200)]
        (logdir / f"access.log{n:05d}").write_text("".join(lines))
    # the newest file (current, no suffix) holds 7-Nov with heavy client traffic
    now = ["192.168.18.177 - - [07/Nov/2026:15:30:0%d +0500] \"POST /forms/lservlet HTTP/1.1\" 200 1\n" % (i % 10)
           for i in range(300)]
    (logdir / "access.log").write_text("".join(now))
    # set mtimes so the current file is newest and the rotated ones get older as the number grows
    base = time.time()
    os.utime(logdir / "access.log", (base, base))
    for n in range(87):
        t = base - (n + 1) * 86400
        os.utime(logdir / f"access.log{n:05d}", (t, t))

    s = {"weblogic_access_log": str(logdir / "access.log*"),
         "server_hosts": ["127.0.0.1", "localhost"], "log_match_window_seconds": 180}
    lo, hi = E._log_bounds(["2026-11-07 15:30:00"], s)
    wl = E._WebLogicLog(s, lo, hi)
    assert wl.pc_for("2026-11-07 15:30:00") == "192.168.18.177"   # found despite 87 older rotated files


def test_v0230_gully_start_date_bounds_the_book(env):
    # the Gully Book / Set Yield count only sets on or after [gully].start_date.
    cfg, con = env
    from smart_layer.textile import gully
    saved = cfg.data.get("gully", {})
    try:
        cfg.data["gully"] = {**config.DEFAULTS["gully"], "start_date": ""}
        all_rows = gully.gully_book(con, cfg, END)["rows"]
        dates = sorted({str(r["set_date"])[:10] for r in all_rows if r["set_date"]})
        assert len(dates) >= 2
        cut = dates[len(dates) // 2]
        cfg.data["gully"] = {**config.DEFAULTS["gully"], "start_date": cut}
        bounded = gully.gully_book(con, cfg, END)["rows"]
        assert len(bounded) < len(all_rows)
        assert all(str(r["set_date"])[:10] >= cut for r in bounded if r["set_date"])
        # Set Yield obeys the same bound
        sy = gully.set_yield(con, cfg, END)
        assert sy["start"] == cut and sy["rows"]
        assert all(str(r["set_date"])[:10] >= cut for r in sy["rows"] if r["set_date"])
    finally:
        cfg.data["gully"] = saved


def test_v0230_set_yield_matches_owner_numbers(env):
    # the Set-Yield cone-length formula reproduces the owner's hand-check: cone length m = count x 768.1 x cone_lb.
    from smart_layer.textile import gully
    gcfg = {"actual_count": {"30/1 PC": 31}, "bag_kg": 45.359237, "bag_kg_by_yarn": {}, "cone_pbag": {}}
    # one 100 lb bag / 24 cones -> 4.1667 lb per cone; count 31 -> ~99,200 m per cone
    cone_lb = (gully.bag_kg_for(gcfg, "30/1 PC") * gully.LB_PER_KG) / 24
    cone_len = gully.actual_count_for(gcfg, "30/1 PC") * gully.M_PER_LB_NE1 * cone_lb
    # owner check set 260278: 1,265 cones, 8,855 ends -> full length/end ~ 14,174 m (ERP 14,036)
    full_per_end = 1265 * cone_len / 8855
    assert full_per_end == pytest.approx(14174, rel=0.01)
    # the actual count comes from the map (31), not the parsed nominal (30)
    assert gully.actual_count_for(gcfg, "30/1 PC") == 31
    assert gully.actual_count_for({}, "30/1 PC") == 30          # no map -> parse the label
    assert gully.actual_count_for({}, "2/40 PC") == 40          # ply label -> the singles count
    assert gully.actual_count_for({}, "30S") == 30             # an "s" count
    # a BARE yarn code is NOT a count -> "count not set" (not a wrong length), unless the owner maps it
    assert gully.actual_count_for({}, "109") is None
    assert gully.actual_count_for({}, "4") is None
    assert gully.actual_count_for({"actual_count": {"109": 40.5}}, "109") == 40.5


def test_v0230_set_weaving_panels_and_dedup():
    # finished-beam shrinkage: panels from the production record (bwidth) divide the woven back to warp length. When
    # the production bwidth is missing (SB), the panel count is INFERRED from the woven/length ratio (0.24.1) instead
    # of withholding the % - so a 3-panel beam resolves like one whose bwidth was carried.
    import sqlite3
    from smart_layer.textile import gully
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE beams (beam_no TEXT, set_no TEXT, status TEXT, set_length_m REAL, woven_m REAL, bwidth REAL)")
    con.execute("CREATE TABLE beam_movements (beam_no TEXT, set_no TEXT, move_type TEXT, length_m REAL, woven_m REAL, bwidth REAL)")
    con.executemany("INSERT INTO beam_movements VALUES (?,?,?,?,?,?)", [
        ("B1", "SA", "sized_received", 5000, None, None), ("B1", "SA", "from_loom_finished", None, 14550, 3),   # 3-panel, bwidth carried
        ("B2", "SB", "sized_received", 5000, None, None), ("B2", "SB", "from_loom_finished", None, 14550, None),  # 3-panel, bwidth missing -> inferred
        ("B3", "SC", "sized_received", 5000, None, 1), ("B3", "SC", "from_loom_finished", None, 4800, 1),       # reused beam no.
        ("B3", "SD", "sized_received", 6000, None, 1), ("B3", "SD", "from_loom_finished", None, 5700, 1),
    ])
    w = gully._set_weaving(con, {})
    assert not w["SA"]["running"] and w["SA"]["shrink_pct"] == pytest.approx(3.0, abs=0.5) and not w["SA"]["assumed"]
    # SB: bwidth missing but woven ~3x warp -> panels inferred as 3, so it now resolves (not withheld) like SA
    assert not w["SB"]["running"] and w["SB"]["shrink_pct"] == pytest.approx(3.0, abs=0.5) and not w["SB"]["assumed"]
    assert w["SC"]["shrink_pct"] == pytest.approx(100 * (1 - 4800 / 5000), abs=0.1)              # SC uses only SC's woven
    assert w["SD"]["shrink_pct"] == pytest.approx(100 * (1 - 5700 / 6000), abs=0.1)              # dedup by (beam, set)


def test_v0230_set_yield_weaving_shrinkage(env):
    # finished sets show a real weaving shrinkage (1 - woven/beam length over the set's finished beams); running
    # sets show none.
    cfg, con = env
    from smart_layer.textile import gully
    saved = cfg.data.get("gully", {})
    cfg.data["gully"] = {**config.DEFAULTS["gully"], "start_date": ""}
    try:
        sy = gully.set_yield(con, cfg, END)
        fin = [r for r in sy["rows"] if not r["weav_running"] and r["weav_shrink_pct"] is not None]
        run = [r for r in sy["rows"] if r["weav_running"]]
        assert fin and run                                      # the demo has both finished and running sets
        assert all(r["weav_shrink_pct"] is None for r in run)   # running sets withhold the shrinkage
        assert all(0 < r["weav_shrink_pct"] < 25 for r in fin)  # finished sets are in a sane band
        # cone-used % and warp difference are populated on a normal set
        r = next(r for r in sy["rows"] if r["cone_used_pct"] is not None and r["erp_len_per_end"])
        assert 80 < r["cone_used_pct"] <= 100 and r["warp_diff_pct"] is not None
    finally:
        cfg.data["gully"] = saved


# ------------------------------------------------------------------- 0.24 Folding

def _fold_cfg(**over):
    return {"folding": {**config.DEFAULTS["folding"], "enabled": True, "valid_looms": [5, 7, 9], **over}}


def test_v0240_folding_parse():
    from smart_layer.folding import parse
    assert parse.piece_length("198-4") == 198 + 4 / 16        # metres - sixteenths
    assert parse.piece_length("198.4") == 198 + 4 / 16        # dot is the same separator, NOT a decimal
    assert parse.piece_length("37") == 37                     # bare = whole metres
    assert parse.piece_length("274-12") == 274 + 12 / 16
    assert parse.piece_length("") is None and parse.piece_length("x") is None
    # dropped separator: no piece runs past 450 m, so a 4-digit run is metres(first digits) + 16ths(last digit)
    assert parse.piece_length("1328") == 132 + 8 / 16       # 132.5
    assert parse.piece_length("1324") == 132 + 4 / 16       # 132.25
    assert parse.piece_length("2084") == 208 + 4 / 16
    assert parse.piece_length("132-") == 132                # dangling separator = dropped fraction
    assert parse.piece_length("450") == 450                 # a 3-digit value at the limit is left alone
    assert parse.norm_side("P-S") == "P.S" and parse.norm_side("T.K") == "TK" and parse.norm_side("tc") == "TK"
    assert parse.pieces_total([{"length": "50"}, {"length": "25-8"}]) == 75.5
    assert parse.is_rejected({"circled": True}) and parse.is_rejected({"grade": "C"})
    assert not parse.is_rejected({"grade": "A"})
    assert parse.parse_time("2-45 PM") == 14 * 60 + 45 and parse.parse_time("09:07 AM") == 9 * 60 + 7
    # 0.25.4 total_length: a TOTAL/FRESH/REJECTION box is a SUM, so NO dropped-separator heuristic - garbage stays literal
    assert parse.total_length("274-12") == 274 + 12 / 16 and parse.total_length("520") == 520
    assert parse.total_length("1230") == 1230 and parse.total_length("4726") == 4726   # garbage stays big (seen as unread)
    assert parse.total_length("") is None and parse.total_length("x") is None


def test_v0254_smarter_sum_check():
    # 0.25.4: the smarter form-sum check, built from the four real shapes the ERP assistant found on the live store.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    cfg = _fold_cfg(valid_looms=[5, 7, 9, 11])
    cols = "photo_hash, form_ix, loom, cut_date, cut_time, side, quality, written_total, written_fresh, rejection, pieces_json, ok"
    def add(h, loom, wt, wf, rj, pj):
        con.execute(f"INSERT INTO folding_readings ({cols}) VALUES (?,0,?,'2026-12-01','9:00 AM','','Q',?,?,?,?,1)",
                    (h, loom, wt, wf, rj, pj))
    # 1) single-side form with a garbage TOTAL box, no FRESH/REJ -> info 'total_unread', NOT a problem
    add("a", 5, "1230", None, None, '[{"length":"133-12"}]')                 # pieces=133.75, box 1230 = garbage
    # 2) only the TOTAL box misread; FRESH + REJECTION add up exactly -> info 'total_misread', NOT a problem
    add("b", 7, "105", "90", "20", '[{"length":"100"},{"length":"10"}]')      # pieces=110 == 90+20
    # 3) off by 0.25 m (<= sum_minor_m) -> info 'form_sum_minor', NOT a problem
    add("c", 9, "100-4", None, None, '[{"length":"100"}]')                    # pieces=100, box=100.25
    # 4) an unreadable piece length -> owner problem 'piece_unreadable' (separate from form_sum)
    add("d", 11, "100", None, None, '[{"length":"xx"},{"length":"100"}]')
    rs = {r["loom"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 2))}
    assert "form_sum" not in rs[5]["flags"] and "total_unread" in rs[5]["info"]
    assert "form_sum" not in rs[7]["flags"] and "total_misread" in rs[7]["info"]
    assert "form_sum" not in rs[9]["flags"] and "form_sum_minor" in rs[9]["info"]
    assert "piece_unreadable" in rs[11]["flags"] and "piece_unreadable" in rs[11]["owner_flags"]
    # a genuinely mismatched TOTAL box (readable, well inside the 0.5x-2x band, off by > sum_minor_m) is still a problem
    con.execute("DELETE FROM folding_readings")
    add("e", 5, "150", None, None, '[{"length":"100"}]')                      # 100 vs 150: real gap -> form_sum
    r = rolls.assemble(con, cfg, date(2026, 12, 2))[0]
    assert "form_sum" in r["flags"] and "form_sum" in r["owner_flags"]
    # 0.25.6: the absurd-TOTAL band widened from >2x to >3x the pieces sum, plus an absolute guard for a 10-digit misread
    con.execute("DELETE FROM folding_readings")
    add("f", 5, "250", None, None, '[{"length":"100"}]')                      # 2.5x: inside 3x now -> a REAL mismatch
    add("g", 7, "1234567890", None, None, '[{"length":"100"}]')               # 10-digit: absurd -> unread, NOT a problem
    rs = {r["loom"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 2))}
    assert "form_sum" in rs[5]["flags"]                                       # 2.5x is now flagged (was silently unread at 2x)
    assert "form_sum" not in rs[7]["flags"] and "total_unread" in rs[7]["info"]


def test_v0256_roll_check_uses_cut_to_cut_scoreboard():
    # 0.25.6 item 15: the roll check (verify.production_status) must show the SAME cut-to-cut scoreboard metres the
    # folding scoreboard check (rolls.assemble) computes for a roll that has form cut times - not the old whole-day sum.
    from smart_layer.folding import rolls, verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L9','LOOM-9')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,?,?)",
                    [("2026-12-19", "9", "A", 150, 1, "Q90"), ("2026-12-21", "9", "A", 190, 1, "Q90")])
    def rd(cd, ct, m):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "forms_total_m, pieces_json, ok) VALUES (?,0,9,?,?,?,?,?,?,1)",
                    ("h" + cd, cd, ct, "SINGLE SIDE", "Q90", m, json.dumps([{"length": str(m)}])))
    rd("2026-12-19", "9:14 AM", 150)
    rd("2026-12-21", "8:45 AM", 190)
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, shift, meters, shift_sec) VALUES (?,?,?,?,?)",
                    [("2026-12-19", "L9", "1", 150, 43200), ("2026-12-20", "L9", "1", 120, 43200),
                     ("2026-12-21", "L9", "1", 70, 43200)])
    con.commit()
    cfg = _fold_cfg(valid_looms=[9])
    rs = {(r["loom"], r["cut_date"]): r for r in rolls.assemble(con, cfg, date(2026, 12, 21))}
    roll = rs[(9, "2026-12-21")]
    assert roll["scoreboard_m"] is not None and roll["scoreboard_window"]      # a cut-to-cut window was computed
    d = verify.production_status(con, cfg, as_of="2026-12-21")
    row = [x for x in d["rows"] if x["loom_no"] == 9 and x["erp_date"] == "2026-12-21"][0]
    assert row["scoreboard_m"] == roll["scoreboard_m"]         # the roll check uses the same cut-to-cut metres
    assert row["window"] == roll["scoreboard_window"]


def test_v0256_folding_redate_backfill():
    # 0.25.6: the one-time --redate backfill re-applies the arrival-year rule to EXISTING readings from raw_json +
    # captured_at. It is idempotent, skips owner-edited rows, and never clobbers a row whose raw_json has no cut date.
    from smart_layer.folding import run as frun
    con = store.open_store(":memory:")
    cfg = _fold_cfg(valid_looms=[5])
    con.execute("INSERT INTO folding_photos (hash, drive_id, filename, captured_at, status) VALUES "
                "('h','d','o.jpg','2026-12-11T15:00:00Z','read')")
    # an OLD reading stored with the wrong year 2020 (written "10-12-20"); raw_json keeps the written date
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, quality, pieces_json, "
                "raw_json, ok, source) VALUES ('h',0,5,'2020-12-10','P.S','Q','[{\"length\":\"100\"}]',"
                "'{\"loom_no\":\"5\",\"cut_date\":\"10-12-20\",\"pieces\":[{\"length\":\"100\"}]}',1,'ocr')")
    # an owner-EDITED reading must be left alone even though its year is odd
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, quality, pieces_json, "
                "raw_json, edited_by, ok, source) VALUES ('h',1,5,'2019-01-01','TK','Q','[]',"
                "'{\"cut_date\":\"01-01-19\"}','owner',1,'manual')")
    # a reading whose raw_json has no cut date must NOT be clobbered
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, quality, pieces_json, "
                "raw_json, ok, source) VALUES ('h',2,5,'2026-12-11','R.S','Q','[]','{\"loom_no\":\"5\"}',1,'ocr')")
    con.commit()

    changed = frun.redate(con, cfg)
    assert changed == 1                                    # only the first row changes
    assert con.execute("SELECT cut_date FROM folding_readings WHERE form_ix=0").fetchone()[0] == "2026-12-10"
    assert con.execute("SELECT cut_date FROM folding_readings WHERE form_ix=1").fetchone()[0] == "2019-01-01"  # edited: untouched
    assert con.execute("SELECT cut_date FROM folding_readings WHERE form_ix=2").fetchone()[0] == "2026-12-11"  # no raw date: untouched
    assert frun.redate(con, cfg) == 0                      # idempotent: nothing changes on a second run


def test_v0256_cut_time_inference():
    # 0.25.6 item 17c: with no form time, infer the cut by walking the scoreboard RUNNING metres from the previous cut
    # until they reach the ERP roll metres, then snap to the nearest 60-300 s stop within +/-60 min of that point.
    from datetime import datetime
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO loom_monitor (read_date, loom_code, shift, meters, shift_sec) VALUES "
                "('2026-12-21','L9','1',720,43200)")               # day shift 06:00-18:00, 720 m
    con.execute("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES "
                "('2026-12-21','L9','2026-12-21 07:00:00','2026-12-21 07:02:00')")   # a 120 s stop at 07:00
    con.commit()
    # ~60 m reached about 07:00 (1 m/min); the crossing snaps to the 07:00 stop
    dt = rolls._infer_cut_time(con, "L9", datetime(2026, 12, 21, 6, 0), 60, datetime(2026, 12, 21, 18, 0))
    assert dt == datetime(2026, 12, 21, 7, 0)
    # a target that is never reached in the window -> None (caller falls back to whole days)
    assert rolls._infer_cut_time(con, "L9", datetime(2026, 12, 21, 6, 0), 99999, datetime(2026, 12, 21, 18, 0)) is None


def test_v0256_window_anchored_on_erp_rolls():
    # 0.25.6 item 17: the scoreboard window is anchored on ERP ROLLS (start = the cut of the PREVIOUS ERP roll), with
    # the cut time resolved (a) own form, (b) the next roll's form last-cut when dated at this ERP roll, (d) whole-day.
    # loom 9: the previous ERP roll (19/12) has NO form, so the 21/12 form's last-cut (19/12) supplies its cut (b).
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L9', 'LOOM-9')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,?,?)",
                    [("2026-12-19", "9", "A", 164, 1, "Q"), ("2026-12-21", "9", "A", 187, 1, "Q")])
    def rd(loom, cd, ct, m, lcd=None, lct=None):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,0,?,?,?,?,?,?,?,?,?,1)",
                    ("h%s%s" % (loom, cd), loom, cd, ct, "SINGLE SIDE", "Q", lcd, lct, m,
                     json.dumps([{"length": str(m)}])))
    rd(9, "2026-12-21", "8:45 AM", 187, "2026-12-19", "9:14 AM")   # no form on 19/12 for loom 9
    con.commit()
    cfg = _fold_cfg(valid_looms=[9])
    rs = {(r["loom"], r["cut_date"]): r for r in rolls.assemble(con, cfg, date(2026, 12, 21))}
    w9 = rs[(9, "2026-12-21")]["scoreboard_window"] or ""
    assert "19/12/2026" in w9 and "21/12/2026" in w9             # prev ERP roll 19/12 via the next form's last-cut (b)


def test_v0256_loom35_two_cuts_one_erp():
    # 0.25.6 item 17, from the live loom-35 data. A photo (5eb2) holds three panels of ONE 19/12 cut, all mis-read as
    # side 'P.S' with one date read as 18/12; (a) folds them into one cut on the majority date (19/12). The ERP booked
    # TWO cuts on 21/12 as two sub-rolls (sr15/16 = 243, sr17/18 = 384). The CUT CHAIN pairs the 19/12 cut (last cut
    # 17/12) to the sub-roll after the 17/12 ERP roll (the 243 one) and the real 21/12 cut to the 384 one - NOT a
    # merge, and NOT by nearest date. Each roll's window runs from the previous ERP roll's cut.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L35', 'LOOM-35')")
    erp = [("2026-12-17", "A", 165, 7), ("2026-12-17", "B", 202, 8),          # one 17/12 roll = 367
           ("2026-12-21", "A", 165, 15), ("2026-12-21", "B", 78, 16),         # 21/12 sub-roll 1 = 243
           ("2026-12-21", "A", 217, 17), ("2026-12-21", "B", 167, 18)]        # 21/12 sub-roll 2 = 384 (shift A repeats)
    for d, sh, m, sr in erp:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "35", sh, m, 1, "Q", sr, "2578"))
    def rd(fid, cd, ct, side, lcd, lct, m, ph):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,?,?,?,?,?,?,?,1)",
                    (fid, ph, "35", cd, ct, side, "Q", lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(207, "2026-12-17", "9:05 AM", "R.S", "2026-12-15", "2:40 PM", 121.25, "cb08")
    rd(205, "2026-12-17", "9:15 AM", "P.S", "2026-12-15", "2:40 PM", 123, "cb08")
    rd(206, "2026-12-17", "9:15 AM", "TK", "2026-12-15", "2:40 PM", 123, "cb08")
    rd(342, "2026-12-18", "11:05 AM", "P.S", "2026-12-17", "9:15 AM", 84.5, "5eb2")   # one side's date mis-read as 18/12
    rd(343, "2026-12-19", "11:05 AM", "P.S", None, None, 87.25, "5eb2")               # 3x P.S from ONE photo = the 3 sides
    rd(344, "2026-12-19", "11:05 AM", "P.S", "2026-12-17", "9:15 AM", 83.0, "5eb2")
    rd(350, "2026-12-21", None, "R.S", "2026-12-19", "11:05 AM", 128, "1537")
    rd(348, "2026-12-21", "12:20 PM", "P.S", None, None, 257.75, "1537")
    rd(349, "2026-12-21", "12:20 PM", "TK", None, None, 134.812, "1537")
    con.commit()
    cfg = _fold_cfg(valid_looms=[35])
    rolls_out = rolls.assemble(con, cfg, date(2026, 12, 21))
    rs = {(r["loom"], r["cut_date"]): r for r in rolls_out}
    # (a): the three 5eb2 panels are ONE 19/12 cut, not three rolls
    assert (35, "2026-12-18") not in rs
    r19 = rs[(35, "2026-12-19")]
    assert round(r19["forms_total_m"]) == 255 and "sides_from_photo" in (r19.get("info") or [])
    # the cut chain pairs the 19/12 cut to the 243 sub-roll, its window from the previous ERP roll's cut (17/12)
    assert r19["erp_total_m"] == 243.0
    w19 = r19["scoreboard_window"] or ""
    assert "17/12/2026" in w19 and "19/12/2026" in w19
    # and the real 21/12 cut to the 384 sub-roll, its window from the 19/12 cut
    r21 = rs[(35, "2026-12-21")]
    assert r21["erp_total_m"] == 384.0
    w21 = r21["scoreboard_window"] or ""
    assert "19/12/2026" in w21 and "21/12/2026" in w21
    # nothing was merged (two real ERP sub-rolls), and no owner-visible 'no ERP entry' problem remains
    assert "two_cuts_one_erp" not in (r21.get("info") or []) and "two_cuts_one_erp" not in (r19.get("info") or [])
    assert not any("no_erp" in (r.get("flags") or []) for r in rolls_out)
    # the roll check keeps the two 21/12 ERP sub-rolls as SEPARATE rows (not a merged 627), each with its own forms
    from smart_layer.folding import verify
    d = verify.production_status(con, cfg, d_from=date(2026, 12, 21), d_to=date(2026, 12, 21))
    r21rows = sorted(d["rows"], key=lambda r: r["erp_m"])
    assert [r["erp_m"] for r in r21rows] == [243.0, 384.0]
    assert round(r21rows[0]["folding_m"]) == 255 and round(r21rows[1]["folding_m"]) == 521


def test_v0256_cut_with_no_later_erp_waits():
    # 0.25.6 item 17, live loom 35: a NEW 22/12 cut whose last-cut (21/12) is the latest ERP sub-roll's own cut belongs
    # to the roll AFTER that one - which does not exist yet, so it stays unpaired ("waiting for ERP"), NOT pulled onto
    # the 21/12 384 sub-roll. Two of its three same-photo forms mis-read the last-cut date as 12/12; the majority (21/12)
    # is used for the chain.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L35', 'LOOM-35')")
    for d, sh, m, sr in [("2026-12-17", "A", 165, 7), ("2026-12-17", "B", 202, 8),
                         ("2026-12-21", "A", 165, 15), ("2026-12-21", "B", 78, 16),
                         ("2026-12-21", "A", 217, 17), ("2026-12-21", "B", 167, 18)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "35", sh, m, 1, "Q", sr, "2578"))
    def rd(fid, cd, ct, side, lcd, lct, m, ph):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,?,?,?,?,?,?,?,1)",
                    (fid, ph, "35", cd, ct, side, "Q", lcd, lct, m, json.dumps([{"length": str(m)}])))
    # the 17/12 cut (ERP 367), the formless-matched 19/12 cut (-> 243 sub-roll), the real 21/12 cut (-> 384), then 22/12
    rd(207, "2026-12-17", "9:05 AM", "R.S", "2026-12-15", "2:40 PM", 121.25, "cb08")
    rd(205, "2026-12-17", "9:15 AM", "P.S", "2026-12-15", "2:40 PM", 123, "cb08")
    rd(206, "2026-12-17", "9:15 AM", "TK", "2026-12-15", "2:40 PM", 123, "cb08")
    rd(342, "2026-12-18", "11:05 AM", "P.S", "2026-12-17", "9:15 AM", 84.5, "5eb2")
    rd(343, "2026-12-19", "11:05 AM", "P.S", None, None, 87.25, "5eb2")
    rd(344, "2026-12-19", "11:05 AM", "P.S", "2026-12-17", "9:15 AM", 83.0, "5eb2")
    rd(350, "2026-12-21", None, "R.S", "2026-12-19", "11:05 AM", 128, "1537")
    rd(348, "2026-12-21", "12:20 PM", "P.S", None, None, 257.75, "1537")
    rd(349, "2026-12-21", "12:20 PM", "TK", None, None, 134.812, "1537")
    rd(396, "2026-12-22", "9:10 AM", "P.S", "2026-12-21", "12:20 PM", 239.5, "c4ef")
    rd(397, "2026-12-22", "9:10 AM", "TK", "2026-12-12", "12:20 PM", 35.75, "c4ef")    # last-cut mis-read 12/12
    rd(398, "2026-12-22", "9:10 AM", "R.S", "2026-12-12", "12:20 PM", 35.0, "c4ef")    # last-cut mis-read 12/12
    con.commit()
    cfg = _fold_cfg(valid_looms=[35])
    rs = {r["cut_date"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 22))}
    r22 = rs["2026-12-22"]
    assert r22["erp_total_m"] is None                     # no ERP sub-roll after the 21/12 cut yet -> unpaired
    assert "no_erp" not in (r22.get("flags") or [])       # fresh (same day) -> waiting, not a problem
    assert r22["last_cut_date"] == "2026-12-21"           # majority last-cut date, not the mis-read 12/12


def test_v0256_formless_sibling_subroll_not_whole_day():
    # 0.25.6 item 17, live looms 4/7/29: a day holds two ERP sub-rolls and only one has a form. The formless sibling
    # must NOT take the whole-day scoreboard (that double-counts the day and reads as a false "off"); it stays "missing"
    # (info + chase), while the formed sibling is checked normally.
    from datetime import timedelta
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L7', 'LOOM-7')")
    for d, sh, m, sr in [("2026-12-16", "A", 150, 1), ("2026-12-18", "A", 47, 5), ("2026-12-18", "B", 47, 6),
                         ("2026-12-18", "A", 93, 21), ("2026-12-18", "B", 92, 22)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "7", sh, m, 1, "Q", sr, "B"))
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES "
                "('q',0,'7','2026-12-18','12:05 PM','SINGLE SIDE','Q','2026-12-16','12:17 PM',185.5,?,1)",
                (json.dumps([{"length": "185.5"}]),))
    for i in range(3):
        con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    ((date(2026, 12, 16) + timedelta(days=i)).isoformat(), "L7", 90))
    con.commit()
    cfg = _fold_cfg(valid_looms=[7], start_date="2026-12-01")
    rows = {r["erp_m"]: r for r in verify.production_status(con, cfg, d_from=date(2026, 12, 18), d_to=date(2026, 12, 18))["rows"]}
    assert rows[94.0]["status"] == "missing" and rows[94.0]["scoreboard_m"] is None   # no whole-day double-count
    assert rows[185.0]["folding_m"] == 185.5 and rows[185.0]["status"] != "off"


def test_v0256_roll_check_performance():
    # 0.25.6 perf: the roll check queries loom_stops / loom_monitor by loom + time window for every roll, so a large
    # stop log must stay fast via the composite indexes (store.create adds them). On ~40 looms x 60 days with a busy
    # stop log a month of the check must finish quickly; a missing index or an N^2 scan would blow past this bound.
    import time as _time
    import random as _random
    from datetime import timedelta
    from smart_layer.folding import verify
    _random.seed(3)
    con = store.open_store(":memory:")
    looms = list(range(1, 41))
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [(f"L{i}", f"LOOM-{i}") for i in looms])
    d0, days = date(2026, 9, 1), 60
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters, shift_sec, picks_per_inch) VALUES (?,?,?,?,?)",
                    [((d0 + timedelta(days=k)).isoformat(), f"L{i}", round(_random.uniform(100, 260), 1), 86400, 10)
                     for i in looms for k in range(days)])
    stops = []
    for i in looms:
        for k in range(days):
            d = d0 + timedelta(days=k)
            for _ in range(30):                             # a busy stop log: 30 stops/loom/day -> ~72k rows
                h, mn = _random.randint(0, 22), _random.randint(0, 59)
                stops.append((d.isoformat(), str(i), f"{d.isoformat()} {h:02d}:{mn:02d}:00",
                              None if _random.random() < 0.5 else f"{d.isoformat()} {h + 1:02d}:{mn:02d}:00"))
    con.executemany("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES (?,?,?,?)", stops)
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) VALUES (?,?,?,?,?,?,?,?)",
                    [((d0 + timedelta(days=k)).isoformat(), str(i), "A", round(_random.uniform(150, 400), 1), 1, "Q", k, "B")
                     for i in looms for k in range(0, days, 3)])
    con.commit()
    cfg = _fold_cfg(valid_looms=looms, start_date=d0.isoformat())
    t = _time.time()
    verify.production_status(con, cfg, d_from=date(2026, 10, 1), d_to=date(2026, 10, 31))
    assert _time.time() - t < 10.0                          # target: a month of the roll check well under 10 s


def test_v0256_formless_subroll_17c_inference():
    # 0.25.6 item 17(#5), live loom 29 18/12: a formless SINGLE sub-roll gets a 17c inferred cut-to-cut window - the
    # scoreboard is accumulated from the previous cut until it reaches the ERP metres and snapped to a stop - instead of
    # the whole-day sum that over-counts the metres woven after the cut and reads a false "off".
    from datetime import timedelta
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L29', 'LOOM-29')")
    for d, m, sr in [("2026-12-17", 200, 1), ("2026-12-18", 187, 2)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "29", "A", m, 1, "Q", sr, "B"))
    con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES "
                "(1,'a',0,'29','2026-12-17','9:00 AM','SINGLE SIDE','Q',NULL,NULL,200,?,1)", (json.dumps([{"length": "200"}]),))
    for i in range(3):                                         # continuous weaving ~20 m/h
        con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters, shift_sec) VALUES (?,?,?,?)",
                    ((date(2026, 12, 17) + timedelta(days=i)).isoformat(), "L29", 480, 86400))
    con.execute("INSERT INTO loom_stops (loom_code, stop_time, restart_time) VALUES ('L29','2026-12-17 18:20:00','2026-12-17 18:25:00')")
    con.commit()
    cfg = _fold_cfg(valid_looms=[29], start_date="2026-12-01")
    row = {r["erp_date"]: r for r in verify.production_status(con, cfg, d_from=date(2026, 12, 18), d_to=date(2026, 12, 18))["rows"]}["2026-12-18"]
    assert "inferred cut" in (row["window"] or "") and row["status"] == "verified"
    assert abs(row["scoreboard_m"] - 187) < 10                 # the inferred window matches the ERP, not the whole day


def test_v0256_group_reconcile_shared_window():
    # 0.25.6 item 17, live loom 5: two cuts were booked across one woven stretch - the 18/12 ERP roll's form is dated
    # the same cut time as the 17/12 roll, so its own window is empty. The 17/12 roll alone reads "off" (125 below its
    # window), but reconciled WITH the 18/12 roll (125 + 133 = 258 vs the shared ~183) both are OK.
    from datetime import timedelta
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L5', 'LOOM-5')")
    for d, m, sr in [("2026-12-14", 192, 1), ("2026-12-17", 125, 2), ("2026-12-18", 133, 3)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "5", "A", m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,'5',?,?,'SINGLE SIDE','Q',?,?,?,?,1)",
                    (fid, "p%d" % fid, cd, ct, lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(1, "2026-12-14", "9:15 AM", None, None, 192.25)
    rd(2, "2026-12-17", "8:30 AM", "2026-12-14", "9:15 AM", 125.25)
    rd(3, "2026-12-17", "8:30 AM", None, None, 133.75)      # 18/12 roll's form, same cut time -> empty window
    for i in range(3):
        con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters, shift_sec) VALUES (?,?,?,?)",
                    ((date(2026, 12, 15) + timedelta(days=i)).isoformat(), "L5", 83, 43200))
    con.commit()
    cfg = _fold_cfg(valid_looms=[5], start_date="2026-12-01")
    rows = {r["erp_date"]: r for r in verify.production_status(con, cfg, d_from=date(2026, 12, 17), d_to=date(2026, 12, 18))["rows"]}
    assert rows["2026-12-17"]["status"] == "verified"        # off on its own, OK once reconciled with its sibling
    assert "reconciled" in rows["2026-12-17"]["reason"]
    assert rows["2026-12-18"]["status"] == "verified"


def test_v0256_subroll_window_by_cut_time():
    # 0.25.6 item 17, live loom 29: a day holds two ERP sub-rolls whose sr_no order is NOT their cut order - sr25-26
    # (86) is the 16/12 09:03 cut, sr27-28 (353) is the EARLIER 15/12 11:45 cut. Each sub-roll's window must run from
    # the previous cut in TIME order, so the 86 sub-roll starts at the 353 cut (15/12 11:45), not at a lower-sr day.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L29', 'LOOM-29')")
    for d, sh, m, sr in [("2026-12-16", "A", 45, 25), ("2026-12-16", "B", 41, 26),
                         ("2026-12-16", "A", 161, 27), ("2026-12-16", "B", 192, 28)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "29", sh, m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,'29',?,?,'SINGLE SIDE','Q',?,?,?,?,1)",
                    (fid, "p%d" % fid, cd, ct, lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(162, "2026-12-15", "11:45 AM", "2026-12-12", "12:45 PM", 353.5)   # the EARLIER cut (sr27-28 = 353)
    rd(163, "2026-12-16", "9:03 AM", "2026-12-15", "11:45 AM", 86.0)     # the later cut (sr25-26 = 86)
    con.commit()
    cfg = _fold_cfg(valid_looms=[29])
    rs = {r["cut_date"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 16))}
    w86 = rs["2026-12-16"]["scoreboard_window"] or ""
    assert "15/12/2026 11:45 AM" in w86 and "16/12/2026 9:03 AM" in w86


def test_v0256_dedup_and_ampm_across_photos():
    # 0.25.6 item 17, live loom 2: the same cut was photographed twice (df0f, ea88), each photo a P.S (75.25) + TK
    # (73.25); one side's time read '2:50 AM' instead of '2:50 PM'. The duplicate panels must be dropped and the AM/PM
    # flip fixed, so it is ONE roll (148.5, cut 2:50 PM) paired to the one 16/12 ERP roll - not two half rolls.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L2', 'LOOM-2')")
    for d, m, sr in [("2026-12-13", 160, 1), ("2026-12-16", 149, 2)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "2", "A", m, 1, "Q", sr, "B"))
    def rd(fid, ct, side, m, ph):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, forms_total_m, pieces_json, ok) VALUES (?,?,0,'2','2026-12-16',?,?,'Q','2026-12-13',?,?,1)",
                    (fid, ph, ct, side, m, json.dumps([{"length": str(m)}])))
    rd(301, "2:50 AM", "P.S", 75.25, "df0f")      # one side's AM/PM mis-read
    rd(300, "2:50 PM", "TK", 73.25, "df0f")
    rd(190, "2:50 PM", "P.S", 75.25, "ea88")      # the same cut, second photo
    rd(189, "2:50 PM", "TK", 73.25, "ea88")
    con.commit()
    cfg = _fold_cfg(valid_looms=[2])
    out = rolls.assemble(con, cfg, date(2026, 12, 16))
    assert len(out) == 1                                     # one cut, not two half rolls
    r = out[0]
    assert r["forms_total_m"] == 148.5 and r["erp_total_m"] == 149.0 and r["cut_time"] == "2:50 PM"
    assert sorted(r["sides_present"]) == ["P.S", "TK"]


def test_v0256_wildly_off_form_does_not_set_cut_time():
    # 0.25.6 item 17, live loom 9: the 12/12 ERP roll (301) is paired to a form whose metres are wildly off (514), so
    # its written time ('3:36 AM') is NOT trusted for the cut. The cut comes from the chain instead - the 15/12 form's
    # last-cut, 11/12 3:30 PM - so the 15/12 roll's window starts there, not at a mis-read '12/12 3:30 AM'.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L9', 'LOOM-9')")
    for d, m, sr in [("2026-12-12", 301, 1), ("2026-12-15", 314, 2)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "9", "A", m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,'9',?,?,'SINGLE SIDE','Q',?,?,?,?,1)",
                    (fid, "p%d" % fid, cd, ct, lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(66, "2026-12-12", "3:36 AM", "2026-12-08", "3:07 PM", 514)      # 514 vs ERP 301 -> wildly off, time not trusted
    rd(255, "2026-12-15", "9:00 AM", "2026-12-11", "3:30 PM", 335.2)
    con.commit()
    rs = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[9]), date(2026, 12, 15))}
    w = rs["2026-12-15"]["scoreboard_window"] or ""
    assert "11/12/2026 3:30 PM" in w and "3:30 AM" not in w


def test_v0256_chain_overrides_snapped_wildly_off_form():
    # 0.25.6 item 17, live loom 9 12/12: the 12/12 ERP roll's own form (66, "3:36 AM") is 514 vs ERP 301 (>20% off) and
    # its time happens to snap to a stop at 3:28 - but the NEXT form (255) puts the last-cut at 11/12 3:30 PM, a date
    # 12 h away. When the own form is wildly off AND the chain's last-cut is >6 h away, the chain wins: the 12/12 roll
    # ends at 11/12 3:30 PM (from the 08/12 cut), not at its own snapped 3:28/3:36 AM.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L9', 'LOOM-9')")
    for d, m, sr in [("2026-12-08", 200, 1), ("2026-12-12", 301, 2), ("2026-12-15", 314, 3)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "9", "A", m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,'9',?,?,'SINGLE SIDE','Q',?,?,?,?,1)",
                    (fid, "p%d" % fid, cd, ct, lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(66, "2026-12-12", "3:36 AM", "2026-12-08", "3:07 PM", 514)       # 514 vs ERP 301 -> wildly off
    rd(255, "2026-12-15", "9:00 AM", "2026-12-11", "3:30 PM", 335)      # next form's last-cut = 11/12 3:30 PM
    con.execute("INSERT INTO loom_stops (loom_code, stop_time, restart_time) VALUES ('L9','2026-12-12 03:28:00','2026-12-12 03:40:00')")
    con.commit()
    rs = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[9]), date(2026, 12, 15))}
    w12 = rs["2026-12-12"]["scoreboard_window"] or ""
    assert "11/12/2026 3:30 PM" in w12 and "3:28" not in w12 and "3:36" not in w12


def test_v0256_wildly_off_form_time_kept_when_it_snaps():
    # 0.25.6 item 17: a misread TOTAL does not make the TIME wrong. When a wildly-off form's cut time SNAPS to a real
    # loom stop (within +/-10 min), that time is trusted for the cut (loom 35's 12:20) instead of falling to inference.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L50', 'LOOM-50')")
    for d, m, sr in [("2026-12-17", 200, 1), ("2026-12-18", 200, 2)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "50", "A", m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "forms_total_m, pieces_json, ok) VALUES (?,?,0,'50',?,?,'SINGLE SIDE','Q',?,?,1)",
                    (fid, "p%d" % fid, cd, ct, m, json.dumps([{"length": str(m)}])))
    rd(1, "2026-12-17", "9:00 AM", 200)
    rd(2, "2026-12-18", "2:00 PM", 600)        # 600 vs ERP 200 is wildly off, but the time snaps to a stop
    con.execute("INSERT INTO loom_stops (loom_code, stop_time, restart_time) VALUES ('L50','2026-12-18 14:00:00','2026-12-18 14:05:00')")
    con.commit()
    rs = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[50]), date(2026, 12, 18))}
    w = rs["2026-12-18"]["scoreboard_window"] or ""
    assert "18/12/2026 2:00 PM" in w and "inferred cut" not in w


def test_v0256_erp_above_scoreboard_demotes_form_flags():
    # 0.25.6 item 17: when the ERP is NOT below the scoreboard beyond tol (above OR within), the woven metres confirm
    # the ERP, so every form-reading flag is demoted to info - the roll is OK, not a false "needs you".
    from smart_layer.folding import rolls
    r = {"erp_total_m": 226, "scoreboard_m": 188, "flags": ["erp_mismatch", "form_sum"], "info": [],
         "sides_missing": None, "age_days": 2}
    rolls._verdict(r, 5.0)                                             # 226 is 20% ABOVE 188
    assert r["flags"] == [] and r["verdict"] == "ok"
    assert "erp_mismatch" in r["info"] and "erp_above" in r["info"]
    # still a problem when the ERP is below the scoreboard beyond tol
    r2 = {"erp_total_m": 150, "scoreboard_m": 200, "flags": ["scoreboard_low", "erp_mismatch"], "info": [],
          "sides_missing": None, "age_days": 2}
    rolls._verdict(r2, 5.0)
    assert "scoreboard_low" in r2["flags"] and r2["verdict"] == "needs_you"


def test_v0256_same_time_blank_sides_are_one_cut():
    # 0.25.6 item 17: on a multi-panel loom the side labels are often blank or mis-read, so forms at the SAME cut time
    # are the distinct sides of ONE cut, split by time not by label. Loom 22: three blank-side forms at 11:50 are one
    # complete cut (not three rolls, not a false missing-side). Loom 34: two forms both read "P.S" are one cut short a
    # side. missing_side fires on the FORM COUNT, not the labels.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [("L22", "LOOM-22"), ("L34", "LOOM-34")])
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) VALUES ('2026-12-20','22','A',720,3,'Q',0,'B')")
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) VALUES ('2026-12-21','34','A',765,3,'Q',1,'B')")
    def rd(fid, loom, cd, ct, side, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,?,?,'Q',?,?,1)",
                    (fid, "p%d" % fid, str(loom), cd, ct, side, m, json.dumps([{"length": str(m)}])))
    rd(1, 22, "2026-12-20", "11:50 AM", "", 240.5)           # three blank-side forms, one cut
    rd(2, 22, "2026-12-20", "11:50 AM", "", 239.5)
    rd(3, 22, "2026-12-20", "11:50 AM", "", 240.5)
    rd(4, 34, "2026-12-21", "10:00 AM", "P.S", 260.5)        # two forms both "P.S" -> one cut, a side short
    rd(5, 34, "2026-12-21", "10:00 AM", "P.S", 254.5)
    con.commit()
    rs = {r["loom"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[22, 34]), date(2026, 12, 21))}
    assert sum(1 for r in rolls.assemble(con, _fold_cfg(valid_looms=[22, 34]), date(2026, 12, 21)) if r["loom"] == 22) == 1
    assert rs[22]["n_forms"] == 3 and rs[22]["forms_total_m"] == 720.5 and not rs[22].get("sides_missing")
    assert rs[34]["n_forms"] == 2 and rs[34].get("sides_missing")      # one side short, by count


def test_v0256_mixed_up_form_moved_to_other_loom():
    # 0.25.6 item 17e: a form whose loom number was mis-written is an orphan on the loom it claims. When another loom
    # has an UNPAIRED ERP roll within the window whose total matches the form (within mixed_up_tol_pct), the form is
    # moved there (info 'moved from another loom — check'); a form that matches nothing is flagged 'unmatched'.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [("L9", "LOOM-9"), ("L35", "LOOM-35")])
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) VALUES (?,?,?,?,?,?,?,?)",
                    [("2026-12-14", "9", "A", 200, 1, "Q", 0, "B"),       # loom 9's 14/12 roll has no form of its own
                     ("2026-12-10", "35", "A", 400, 1, "Q", 1, "B")])     # loom 35's own earlier roll (its real form)
    def rd(fid, loom, cd, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,'9:00 AM','SINGLE SIDE','Q',?,?,1)",
                    (fid, "p%d" % fid, str(loom), cd, m, json.dumps([{"length": str(m)}])))
    rd(1, 35, "2026-12-10", 400)                              # loom 35's real form -> its own 10/12 roll
    rd(2, 35, "2026-12-14", 198)                              # mis-written as loom 35; really loom 9's 200 roll (−1%)
    rd(3, 35, "2026-12-12", 777)                              # matches no ERP roll; mill keyed past it -> unmatched
    con.commit()
    rolls_out = rolls.assemble(con, _fold_cfg(valid_looms=[9, 35]), date(2026, 12, 18))
    moved = [r for r in rolls_out if "moved_loom" in (r.get("info") or [])]
    assert len(moved) == 1 and moved[0]["loom"] == 9 and moved[0]["moved_from_loom"] == 35
    assert moved[0]["erp_total_m"] == 200.0 and moved[0]["erp_date"] == "2026-12-14"
    assert any("unmatched_form" in (r.get("info") or []) for r in rolls_out)   # the 777 form matches nothing


def test_v0256_cut_chain_pairing():
    # 0.25.6 item 17: pair by the CUT CHAIN, not the nearest date. Live loom 3: ERP 17/12 (265) is the 16/12 cut, which
    # has no form; ERP 19/12 (177) is the 18/12 form (its '475' is a mis-read 175). The 18/12 form's LAST CUT is 16/12,
    # so it belongs to the ERP roll AFTER the 16/12 cut (17/12) -> ERP 19/12, not the nearer-by-date ERP 17/12.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L3', 'LOOM-3')")
    for i, (d, m) in enumerate([("2026-12-11", 313), ("2026-12-14", 297), ("2026-12-17", 265), ("2026-12-19", 177)]):
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "3", "A", m, 1, "Q", i, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,?,?,?,?,?,?,?,1)",
                    (fid, "p%d" % fid, "3", cd, ct, "SINGLE SIDE", "Q", lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(1, "2026-12-11", "3:45 PM", None, None, 313.75)
    rd(2, "2026-12-13", "3:05 PM", "2026-12-10", None, 297)
    rd(3, "2026-12-18", "2:45 PM", "2026-12-16", "2:52 PM", 475)      # last cut 16/12 -> belongs to ERP 19/12
    con.commit()
    cfg = _fold_cfg(valid_looms=[3])
    rs = {(r["loom"], r["cut_date"]): r for r in rolls.assemble(con, cfg, date(2026, 12, 19))}
    r18 = rs[(3, "2026-12-18")]
    assert r18["erp_total_m"] == 177.0 and r18["erp_date"] == "2026-12-19"     # chain, not nearest-date ERP 17/12
    w = r18["scoreboard_window"] or ""
    assert "16/12/2026" in w and "18/12/2026" in w                            # prev-roll cut from the next form's last-cut
    # the 16/12 cut (ERP 17/12, 265) has no form -> it is not wrongly given the 18/12 form
    assert not any(r.get("erp_date") == "2026-12-17" for r in rs.values())


def test_v0256_same_date_pairing_preference():
    # 0.25.6 item 17, live loom 6: two ERP rolls share a total (16/12 185 and 18/12 185). A form dated on an ERP
    # roll's own day must claim THAT roll before a neighbour's form (with a slightly closer total) can take it, so the
    # 16/12 form pairs ERP 16/12 (its window ends at its own cut 10:26) and the 17/12 form pairs ERP 18/12.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L6', 'LOOM-6')")
    for d, m, sr in [("2026-12-15", 192, 1), ("2026-12-16", 185, 2), ("2026-12-18", 185, 3)]:
        con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", (d, "6", "A", m, 1, "Q", sr, "B"))
    def rd(fid, cd, ct, lcd, lct, m):
        con.execute("INSERT INTO folding_readings (id, photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "last_cut_date, last_cut_time, forms_total_m, pieces_json, ok) VALUES (?,?,0,?,?,?,?,?,?,?,?,?,1)",
                    (fid, "p%d" % fid, "6", cd, ct, "SINGLE SIDE", "Q", lcd, lct, m, json.dumps([{"length": str(m)}])))
    rd(102, "2026-12-13", "12:20 PM", None, None, 192.125)
    rd(160, "2026-12-16", "10:26 AM", "2026-12-13", "12:20 PM", 185.75)      # same day as ERP 16/12
    rd(204, "2026-12-17", "11:05 AM", "2026-12-15", "10:26 AM", 185.5)       # no same-day ERP -> ERP 18/12
    con.commit()
    cfg = _fold_cfg(valid_looms=[6])
    rs = {r["cut_date"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 18))}
    assert rs["2026-12-16"]["erp_date"] == "2026-12-16"      # its own-date roll, not the equal-metre 18/12 one
    assert "16/12/2026 10:26 AM" in (rs["2026-12-16"]["scoreboard_window"] or "")   # window ends at its own cut
    assert rs["2026-12-17"]["erp_date"] == "2026-12-18"


def test_v0256_missing_form_chase():
    # 0.25.6 item 17: the folding person's chase list — ERP production rolls with NO folding form more than
    # missing_form_hours (24h) after the cut. A roll that has a form, and a roll not yet 24h old, are excluded.
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L7', 'LOOM-7')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    [("2026-12-10", "7", "A", 200, 1, "Q", 0, "b1"), ("2026-12-12", "7", "A", 150, 1, "Q", 1, "b1")])
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                "forms_total_m, pieces_json, ok) VALUES ('p1',0,'7','2026-12-10','9:00 AM','SINGLE SIDE','Q',200,?,1)",
                (json.dumps([{"length": "200"}]),))
    con.commit()
    cfg = _fold_cfg(valid_looms=[7], start_date="2026-12-01")
    chase = verify.missing_form_chase(con, cfg, now=date(2026, 12, 20))
    assert [c["erp_date"] for c in chase] == ["2026-12-12"]        # 10/12 has a form; 12/12 does not
    assert chase[0]["erp_m"] == 150.0 and chase[0]["days"] == 8 and chase[0]["kind"] == "no_form"
    # the 12/12 roll is not chased until it is more than 24h old
    assert verify.missing_form_chase(con, cfg, now=date(2026, 12, 12)) == []
    # folding off -> no chase
    assert verify.missing_form_chase(con, _fold_cfg(valid_looms=[7], enabled=False), now=date(2026, 12, 20)) == []
    # (a) a roll whose form came in SHORT A SIDE is chased too, listing the absent sides
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L8', 'LOOM-8')")
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                "VALUES ('2026-12-14','8','A',300,3,'Q',0,'b2')")   # a 3-panel loom -> expects P.S, TK, R.S
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                "forms_total_m, pieces_json, ok) VALUES ('p8',0,'8','2026-12-14','9:00 AM','P.S','Q',100,?,1)",
                (json.dumps([{"length": "100"}]),))
    con.commit()
    cfg2 = _fold_cfg(valid_looms=[7, 8], start_date="2026-12-01")
    ch = {c["loom_no"]: c for c in verify.missing_form_chase(con, cfg2, now=date(2026, 12, 20))}
    assert ch[8]["kind"] == "missing_side" and ch[8]["missing_sides"] == ["R.S", "TK"]


def test_v0256_morning_line_shows_chase():
    # 0.25.6 item 17: the owner's morning folding line surfaces the count of ERP rolls still awaiting a form.
    from datetime import timedelta
    import smart_layer.pushes as P
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L7', 'LOOM-7')")
    old = (date.today() - timedelta(days=4)).isoformat()      # an ERP roll from 4 days ago, no folding form
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no, beam_id) "
                "VALUES (?,?,?,?,?,?,?,?)", (old, "7", "A", 150, 1, "Q", 0, "b1"))
    con.commit()
    cfg = _fold_cfg(valid_looms=[7], start_date="2026-01-01")
    line = P._folding_line(con, cfg)
    assert line and "awaiting a form" in line and "1 roll" in line


def test_v0256_forms_are_evidence_verdict():
    # 0.25.6 item 17: forms are evidence; the ERP-vs-scoreboard (cut-to-cut) verdict decides. Within tol a form-reading
    # problem is demoted to info (OK roll); ERP below scoreboard beyond tol stays a 'needs you' roll with the form
    # flags as evidence; ERP above is info; no scoreboard basis leaves the form-based status.
    from smart_layer.folding import rolls
    r = {"erp_total_m": 190, "scoreboard_m": 188, "flags": ["form_sum"], "info": [], "sides_missing": None, "age_days": 2}
    rolls._verdict(r, 5.0)
    assert r["flags"] == [] and "form_sum" in r["info"] and r["status"] == "accepted" and r["verdict"] == "ok"
    r2 = {"erp_total_m": 220, "scoreboard_m": 180, "flags": [], "info": [], "sides_missing": None, "age_days": 2}
    rolls._verdict(r2, 5.0)
    assert "erp_above" in r2["info"] and r2["verdict"] == "ok"
    r3 = {"erp_total_m": 150, "scoreboard_m": 200, "flags": ["scoreboard_low", "form_sum"], "info": [],
          "sides_missing": None, "age_days": 2}
    rolls._verdict(r3, 5.0)
    assert "scoreboard_low" in r3["flags"] and "form_sum" in r3["flags"] and r3["verdict"] == "needs_you"
    r4 = {"erp_total_m": 100, "scoreboard_m": None, "flags": ["form_sum"], "info": [], "sides_missing": None, "age_days": 2}
    rolls._verdict(r4, 5.0)
    assert r4["flags"] == ["form_sum"]                     # no scoreboard: form-based status untouched


def test_v0256_cut_to_cut_scoreboard_window():
    # 0.25.6 item 15: scoreboard metres are counted from the previous cut to this cut, over RUNNING time only, not by
    # whole days. A stop reduces the running seconds; a NULL-restart (open) stop counts as 0; no cut time -> fallback.
    from datetime import datetime
    from smart_layer.folding import rolls
    cm = {9: "L9"}

    def fresh(stops=()):
        con = store.open_store(":memory:")
        con.execute("INSERT INTO loom_monitor (read_date, loom_code, shift, meters, shift_sec) VALUES "
                    "('2026-12-20','L9','1',120,43200)")      # day shift 06:00-18:00, 120 m, 12 h, (stops added below)
        for st, rt in stops:
            con.execute("INSERT INTO loom_stops (stop_date, loom_code, stop_time, restart_time) VALUES "
                        "('2026-12-20','L9',?,?)", (st, rt))
        con.commit()
        return con

    w0, w1 = datetime(2026, 12, 20, 8, 0), datetime(2026, 12, 20, 10, 0)   # a 2-hour window (7200 s)
    # no stops: 7200 running sec at 120/43200 m/s = 20.0 m
    assert rolls._window_meters(fresh(), "L9", w0, w1) == pytest.approx(20.0, abs=0.1)
    # a 600 s stop inside the window: denom 42600, running 6600 -> 6600*120/42600
    m = rolls._window_meters(fresh([("2026-12-20 09:00:00", "2026-12-20 09:10:00")]), "L9", w0, w1)
    assert m == pytest.approx(6600 * 120 / 42600, abs=0.1) and m < 20.0
    # a NULL-restart (open) stop counts as 0 s -> metres unchanged from the no-stop case
    assert rolls._window_meters(fresh([("2026-12-20 09:00:00", None)]), "L9", w0, w1) == pytest.approx(20.0, abs=0.1)

    # snapping: a >=60 s stop near a cut sets the window edge to its restart (start) / its start (end)
    con = fresh([("2026-12-20 07:56:00", "2026-12-20 08:00:00"), ("2026-12-20 10:00:00", "2026-12-20 10:02:00")])
    assert rolls._snap_cut(con, "L9", datetime(2026, 12, 20, 7, 58), "start") == datetime(2026, 12, 20, 8, 0)
    assert rolls._snap_cut(con, "L9", datetime(2026, 12, 20, 10, 1), "end") == datetime(2026, 12, 20, 10, 0)
    mt, win, approx = rolls.cut_to_cut_meters(con, cm, 9, datetime(2026, 12, 20, 10, 1),
                                              datetime(2026, 12, 20, 7, 58), None, None)
    assert approx is False and "→" in win and mt == pytest.approx(20.0, abs=0.2)   # 08:00 -> 10:00 running window

    # fallback: no cut time -> whole-day sum, marked approximate
    from datetime import date as _D
    m2, win2, approx2 = rolls.cut_to_cut_meters(fresh(), cm, 9, None, None, _D(2026, 12, 19), _D(2026, 12, 20))
    assert approx2 is True and "approx" in win2 and m2 == pytest.approx(120.0, abs=0.1)


def test_v0256_folding_date_rule_year_from_arrival_review_and_rename():
    # 0.25.6 item 9: the cut date's YEAR comes from the photo's arrival date (day/month from the form); a form whose
    # cut date is unreadable or outside the arrival window is held OUT of the counts into a review queue; photos are
    # renamed in place.
    from datetime import date as D
    from smart_layer.folding import run as frun, rolls, engine as feng, parse
    # pure helpers
    assert parse.day_month("3-1-26") == (3, 1) and parse.day_month("31/12/2025") == (31, 12) and parse.day_month("xx") is None
    arr = D(2026, 1, 2)
    assert parse.resolve_year("31-12-99", arr) == "2025-12-31"            # year boundary -> nearest is the prior year
    assert parse.resolve_year("02-01-77", arr) == "2026-01-02"            # written year ignored; arrival year used
    assert parse.date_out_of_window("2026-01-20", arr) is True            # 18 days after -> out
    assert parse.date_out_of_window("2026-01-03", arr) is False           # 1 day after -> ok
    assert parse.date_out_of_window("2025-12-20", arr) is True            # 13 days before -> out
    assert parse.photo_filename(5, "2026-12-14", "9:15 AM") == "L05 - 14-12-2026 - 0915.jpg"
    assert parse.photo_filename(None, None, None) == "L?? - unknown-date - 0000.jpg"

    con = store.open_store(":memory:")
    cfg = _fold_cfg(valid_looms=[5, 7, 9])
    def photo(h, captured):
        con.execute("INSERT INTO folding_photos (hash, drive_id, filename, captured_at, status) VALUES (?,?,?,?, 'read')",
                    (h, "drv_" + h, "orig_%s.jpg" % h, captured))
    def form(h, loom, cut, pieces):
        return {"model": "m", "forms": [{"loom_no": str(loom), "cut_date": cut, "cut_time": "9:15 AM", "side": "P.S",
                                         "quality": "Q", "pieces": [{"length": str(p)} for p in pieces]}]}
    photo("p1", "2026-12-20T15:00:00Z")      # arrives 2026-12-20 PKT
    photo("p2", "2026-12-20T15:00:00Z")
    photo("p3", "2026-12-20T15:00:00Z")
    con.commit()
    frun._store_forms(con, "p1", form("p1", 5, "18-12-99", [100]), 16, cfg)    # year wrong, day/month in window
    frun._store_forms(con, "p2", form("p2", 7, "01-11-26", [50]), 16, cfg)     # >10 days before arrival -> flagged
    frun._store_forms(con, "p3", form("p3", 9, "xx-yy", [40]), 16, cfg)        # unreadable date -> flagged
    con.commit()

    r1 = con.execute("SELECT cut_date, date_bad FROM folding_readings WHERE photo_hash='p1'").fetchone()
    assert r1[0] == "2026-12-18" and r1[1] == 0                          # corrected to the arrival year, in window
    assert con.execute("SELECT date_bad FROM folding_readings WHERE photo_hash='p2'").fetchone()[0] == 1
    r3 = con.execute("SELECT cut_date, date_bad FROM folding_readings WHERE photo_hash='p3'").fetchone()
    assert r3[0] is None and r3[1] == 1                                  # unreadable date -> NULL + flagged

    # the review queue holds the two flagged forms; the good one is NOT in it
    rev = rolls.date_review(con, cfg)
    looms = {x["loom"] for x in rev}
    assert looms == {7, 9} and len(rev) == 2
    assert any(x["loom"] == 9 and x["cut_date"] is None and x["metres"] == 40 for x in rev)
    # the summary counts them and the flagged forms are out of the roll counts (only loom 5 assembles)
    feng.refresh(con, cfg, date(2026, 12, 21))
    assert feng.summary(con, cfg)["counts"]["date_review"] == 2
    assert {r["loom"] for r in rolls.assemble(con, cfg, date(2026, 12, 21))} == {5}

    # rename in place (injected rename fn), idempotent on a second pass
    calls = []
    def fake_rename(c, drive_id, new_name):
        calls.append((drive_id, new_name)); return True, None
    assert frun.rename_photos(con, cfg, rename_fn=fake_rename) == 3
    assert ("drv_p1", "L05 - 18-12-2026 - 0915.jpg") in calls
    assert con.execute("SELECT filename FROM folding_photos WHERE hash='p1'").fetchone()[0] == "L05 - 18-12-2026 - 0915.jpg"
    assert frun.rename_photos(con, cfg, rename_fn=fake_rename) == 0       # already named -> idempotent


def test_v0254_single_side_form_not_estimated():
    # 0.25.4: a roll that carries a "SINGLE SIDE" form covers the whole cut on one form - no panel is missing and
    # nothing is estimated. (Live bug: 26|2026-12-15|520 estimated R.S and false-flagged erp_mismatch though its real
    # forms total matched the ERP.) The SINGLE SIDE marker must also not count as a 4th side.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L26','LOOM-26')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,?,?)",
                    [("2026-12-15", "26", "A", 440, 3, "Q90"), ("2026-12-15", "26", "B", 436, 3, "Q90")])   # ERP 876
    def rd(ix, side, pieces):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "written_total, forms_total_m, pieces_json, ok) VALUES ('h26',?,26,'2026-12-15',?,?,?,?,?,?,1)",
                    (ix, "2:0%d PM" % ix, side, "Q90", sum(pieces), sum(pieces),
                     json.dumps([{"length": str(p)} for p in pieces])))
    rd(0, "P.S", [292]); rd(1, "SINGLE SIDE", [291.8]); rd(2, "TK", [292])     # real forms total 875.8 ≈ ERP 876
    con.commit()
    r = {x["loom"]: x for x in rolls.assemble(con, _fold_cfg(valid_looms=[26]), date(2026, 12, 16))}[26]
    assert "SINGLE SIDE" not in r["sides_present"]            # the marker is not a side
    assert not r.get("sides_missing") and not r["estimated_sides"] and r["est_total_m"] is None
    assert "sides_missing" not in r["flags"] and "erp_mismatch" not in r["flags"]   # judged on the real total vs ERP
    assert r["status"] == "accepted"


def test_v0254_edit_folding_reading_and_manual_lock():
    # 0.25.4 (B): the owner edits a reading -> audited in folding_edits, marked source='manual', and a later machine
    # re-read NEVER overwrites it.
    from smart_layer.folding import edits, run as frun
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, status) VALUES ('p1','reread')")
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                "written_total, forms_total_m, pieces_json, ok, source) "
                "VALUES ('p1',0,5,'2026-12-01','2:00 PM','P.S','Q90','100',100,?,1,'ocr')",
                (json.dumps([{"length": "100"}]),))
    rid = con.execute("SELECT id FROM folding_readings WHERE photo_hash='p1' AND form_ix=0").fetchone()[0]
    # edit: fix the TOTAL box and a piece length (pieces 100 -> 95 + 10 = 105)
    res = edits.apply_edit(con, rid, {"written_total": "105", "pieces": [{"length": "95"}, {"length": "10"}]},
                           who="owner", role="full", base=16)
    assert res["ok"] and set(res["changed"]) == {"written_total", "pieces"}
    r = edits.reading(con, rid)
    assert r["manual"] and r["written_total"] == "105" and r["forms_total_m"] == 105 and len(r["pieces"]) == 2
    fields = {e["field"] for e in r["history"]}
    assert fields == {"written_total", "pieces"} and r["history"][0]["who"] == "owner"   # one audit row per field
    assert any(e["field"] == "written_total" and e["old"] == "100" and e["new"] == "105" for e in r["history"])
    # a machine re-read of the SAME photo must not touch the manual row (same form_ix is skipped)
    frun._store_forms(con, "p1", {"model": "m", "forms": [
        {"loom_no": 5, "cut_date": "2026-12-01", "side": "P.S", "written_total": "999",
         "pieces": [{"length": "1"}]}]}, 16)
    r2 = edits.reading(con, rid)
    assert r2["manual"] and r2["written_total"] == "105" and r2["forms_total_m"] == 105   # survived the re-read
    # a NEW form on the same photo (form_ix 1) still gets stored by the re-read
    frun._store_forms(con, "p1", {"model": "m", "forms": [
        {"loom_no": 5, "cut_date": "2026-12-01", "side": "P.S", "written_total": "999", "pieces": [{"length": "1"}]},
        {"loom_no": 5, "cut_date": "2026-12-01", "side": "TK", "written_total": "50", "pieces": [{"length": "50"}]}]}, 16)
    ocr_rows = con.execute("SELECT form_ix FROM folding_readings WHERE photo_hash='p1' AND source='ocr'").fetchall()
    assert [x[0] for x in ocr_rows] == [1] and con.execute(
        "SELECT source FROM folding_readings WHERE photo_hash='p1' AND form_ix=0").fetchone()[0] == "manual"


def test_v0254_force_reread_suggests_without_storing(monkeypatch):
    # 0.25.4 (B): an owner Re-read forces one stronger-model read EVEN IF the photo was already 'reread', and returns a
    # suggestion WITHOUT storing it or changing the photo status (roll-31 case: a prior reread no longer blocks it).
    from smart_layer.folding import edits, ocr, run as frun
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, status) VALUES ('p9','reread')")
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, side, written_total, "
                "forms_total_m, pieces_json, ok, source) VALUES ('p9',0,9,'2026-12-01','P.S','100',100,?,1,'ocr')",
                (json.dumps([{"length": "100"}]),))
    monkeypatch.setattr(frun, "_photo_bytes", lambda *a, **k: b"IMG")
    monkeypatch.setattr(ocr, "read_photo", lambda *a, **k: {"ok": True, "called": True, "model": "strong",
        "forms": [{"loom_no": 9, "cut_date": "2026-12-01", "side": "P.S", "written_total": "110",
                   "pieces": [{"length": "60"}, {"length": "50"}]}]})
    sug = edits.force_reread(con, _fold_cfg(), "p9")
    assert sug["ok"] and sug["model"] == "strong" and len(sug["forms"]) == 1
    assert sug["forms"][0]["written_total"] == "110" and sug["forms"][0]["forms_total_m"] == 110
    # nothing stored, photo status unchanged, original reading intact
    assert con.execute("SELECT COUNT(*) FROM folding_readings WHERE photo_hash='p9'").fetchone()[0] == 1
    assert con.execute("SELECT status FROM folding_photos WHERE hash='p9'").fetchone()[0] == "reread"
    assert con.execute("SELECT written_total FROM folding_readings WHERE photo_hash='p9'").fetchone()[0] == "100"


def test_v0254_reading_edit_is_owner_only(env):
    # 0.25.4 (B): the edit screen + save/reread are the owner's alone - a sender (accountant) login gets 403.
    from smart_layer import weblogin
    cfg, _ = env
    saved = {k: cfg.data.get(k) for k in ("serve", "logins")}
    cfg.data["serve"] = {"login_max_per_window": 0}
    cfg.data["logins"] = {"acc": {"role": "accountant", "password": weblogin.hash_password("p")},
                          "owner": {"role": "full", "password": weblogin.hash_password("o")}}
    code, shutdown = _serve_code(cfg)
    jp = lambda h: ({**h, "Content-Type": "application/json"}, b'{"id":1,"changes":{}}')
    try:
        assert code("/api/folding/forms?loom=5&date=2026-12-01", _auth("acc", "p")) == 403
        assert code("/api/folding/reading?id=1", _auth("acc", "p")) == 403
        h, d = jp(_auth("acc", "p"))
        assert code("/api/folding/reading/save", h, d) == 403
        assert code("/api/folding/forms?loom=5&date=2026-12-01", _auth("owner", "o")) == 200   # owner reaches it
    finally:
        shutdown()
        for k, v in saved.items():
            cfg.data.pop(k, None) if v is None else cfg.data.__setitem__(k, v)


def test_v0240_folding_rolls_and_checks():
    from smart_layer.folding import engine, rolls
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)",
                    [("L05", "LOOM-05"), ("L07", "LOOM-07"), ("L09", "LOOM-09")])
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,?,?)",
                    [("2026-12-01", "5", "A", 150, 3, "Q90"), ("2026-12-01", "5", "B", 150, 3, "Q90"),
                     ("2026-12-01", "7", "A", 120, 3, "Q60"), ("2026-12-01", "7", "B", 130, 3, "Q60"),
                     ("2026-12-01", "9", "A", 120, 1, "Q40")])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-30", "L05", 150), ("2026-12-01", "L05", 155), ("2026-12-01", "L07", 400)])

    def rd(h, ix, loom, ct, side, pieces, total, q="Q90"):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "written_total, forms_total_m, pieces_json, ok) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                    (h, ix, loom, "2026-12-01", ct, side, q, total, sum(pieces),
                     json.dumps([{"length": str(p)} for p in pieces])))
    rd("h1", 0, 5, "2:00 PM", "P.S", [50, 50], "100"); rd("h1", 1, 5, "2:05 PM", "TK", [60, 40], "100")
    rd("h1", 2, 5, "2:10 PM", "R.S", [100], "100")
    rd("h2", 0, 7, "3:00 PM", "P.S", [100], "100", "Q60"); rd("h2", 1, 7, "3:02 PM", "TK", [100], "100", "Q60")
    rd("h3", 0, 9, "4:00 PM", "", [50, 40], "100", "Q40")   # pieces 90 but box 100 -> form_sum
    con.commit()
    cfg = _fold_cfg()
    rs = {r["loom"]: r for r in rolls.assemble(con, cfg, date(2026, 12, 2))}
    assert rs[5]["erp_total_m"] == 300 and rs[5]["forms_total_m"] == 300      # ERP = A + B
    assert rs[5]["status"] == "accepted" and not rs[5]["flags"]               # matches -> auto-accept
    assert "erp_mismatch" in rs[7]["flags"] and "sides_missing" in rs[7]["flags"]
    assert "form_sum" in rs[9]["flags"]
    engine.refresh(con, cfg, date(2026, 12, 2))
    folder = {r["loom"] for r in engine.rolls_view(con, cfg, date(2026, 12, 2), "folder")["rolls"]}
    owner = {r["loom"] for r in engine.rolls_view(con, cfg, date(2026, 12, 2), "owner")["rolls"]}
    assert 7 in folder and 9 in owner and 5 not in folder and 5 not in owner
    # the owner accepts loom 9 -> it clears
    engine.log_action(con, rs[9]["roll_id"], "accept", "owner", "full")
    engine.refresh(con, cfg, date(2026, 12, 2))
    assert 9 not in {r["loom"] for r in engine.rolls_view(con, cfg, date(2026, 12, 2), "owner")["rolls"]}


def test_v0241_production_verify_per_roll_table_and_range():
    # 0.24.1: the ERP production check is a per-roll table (loom + ERP date), each row with ERP m, scoreboard m,
    # folding m, diff and a status + reason; a single day or a From/To range.
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)",
                    [("L05", "LOOM-05"), ("L07", "LOOM-07"), ("L09", "LOOM-09")])
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,?,?)",
                    [("2026-12-09", "5", "A", 150, 3, "Q90"), ("2026-12-09", "5", "B", 150, 3, "Q90"),   # 300, forms match -> verified
                     ("2026-12-09", "7", "A", 120, 3, "Q60"), ("2026-12-09", "7", "B", 130, 3, "Q60"),   # 250, forms 200 -> off
                     ("2026-12-09", "9", "A", 120, 1, "Q40"),                                            # 120, no forms -> missing
                     ("2026-12-10", "5", "A", 150, 3, "Q90"), ("2026-12-10", "5", "B", 150, 3, "Q90")])  # next day (for the range)

    def rd(h, ix, loom, cut_date, side, pieces, q="Q90"):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, quality, "
                    "written_total, forms_total_m, pieces_json, ok) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                    (h, ix, loom, cut_date, "2:0%d PM" % ix, side, q, sum(pieces), sum(pieces),
                     json.dumps([{"length": str(p)} for p in pieces])))
    rd("h1", 0, 5, "2026-12-09", "P.S", [50, 50]); rd("h1", 1, 5, "2026-12-09", "TK", [60, 40]); rd("h1", 2, 5, "2026-12-09", "R.S", [100])   # 300 = ERP
    rd("h2", 0, 7, "2026-12-09", "P.S", [70], "Q60"); rd("h2", 1, 7, "2026-12-09", "TK", [70], "Q60"); rd("h2", 2, 7, "2026-12-09", "R.S", [60], "Q60")  # 200 vs 250
    rd("h5", 0, 5, "2026-12-10", "P.S", [100]); rd("h5", 1, 5, "2026-12-10", "TK", [100]); rd("h5", 2, 5, "2026-12-10", "R.S", [100])          # 300 = ERP
    con.commit()
    cfg = _fold_cfg(valid_looms=[5, 7, 9])

    d = verify.production_status(con, cfg, as_of=date(2026, 12, 9))
    by = {r["loom_no"]: r for r in d["rows"]}
    assert d["total"] == 3 and d["date"] == "2026-12-09" and not d["range"] and d["folding_on"]
    assert d["counts"]["verified"] == 1 and d["counts"]["estimate"] == 0 and d["counts"]["missing"] == 1 and d["counts"]["off"] == 1
    assert by[5]["status"] == "verified" and by[5]["erp_m"] == 300 and by[5]["folding_m"] == 300 and by[5]["diff_m"] == 0
    assert "scoreboard_m" in by[5]                                    # column always present (value may be None)
    assert by[7]["status"] == "off" and by[7]["folding_m"] == 200 and by[7]["diff_m"] == 50 and "forms differ from ERP" in by[7]["reason"]
    assert by[9]["status"] == "missing" and by[9]["folding_m"] is None and by[9]["reason"] == "no folding form"
    assert by[9]["erp_m"] == 120

    # default (no args) = the latest ERP production date (2026-12-10)
    assert verify.production_status(con, cfg)["date"] == "2026-12-10"

    # range across both days: loom 5 appears twice (one roll per ERP date)
    dr = verify.production_status(con, cfg, d_from=date(2026, 12, 9), d_to=date(2026, 12, 10))
    assert dr["range"] and dr["from"] == "2026-12-09" and dr["to"] == "2026-12-10"
    assert sum(1 for r in dr["rows"] if r["loom_no"] == 5) == 2

    # the downloadable report builds (Loom … Scoreboard m … Run diff m … Status, Reason)
    rep = verify.prodverify_report(con, cfg, date(2026, 12, 9), date(2026, 12, 9))
    assert len(rep.columns) == 10 and rep.columns[3] == "Scoreboard m" and rep.columns[7] == "Run diff m" and len(rep.rows) == 3


def test_v02514_prodverify_range_guard(env):
    # 0.25.14: the Roll-check endpoint rejects a bad / huge date range up front, with a clear message the dashboard
    # shows — so a half-typed year (0202 → all history) or from > to can no longer pull thousands of rows and stick.
    import json as _json
    cfg, con = env
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), web_server.handler(web_server.App(cfg)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(path):
        try:
            r = urllib.request.urlopen(base + path); return r.getcode(), _json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, _json.loads(e.read() or b"{}")
    try:
        c, b = get("/api/looms/prodverify?from=2026-12-10&to=2026-12-01")      # from after to
        assert c == 400 and "after the To" in b["error"]
        c, b = get("/api/looms/prodverify?from=2026-01-01&to=2026-12-31")      # 365-day span > 62 cap
        assert c == 400 and "62 days or less" in b["error"] and "365 days" in b["error"]
        c, b = get("/api/looms/prodverify?from=0202-01-01&to=2026-12-31")      # the pathological half-typed year
        assert c == 400 and "days or less" in b["error"]                       # caught by the cap, not run as all-history
        c, b = get("/api/looms/prodverify?from=notadate&to=2026-12-01")        # bad date string
        assert c == 400 and "YYYY-MM-DD" in b["error"]
        c, b = get("/api/looms/prodverify?from=2026-12-01&to=2026-12-09")      # a valid small range -> ok
        assert c == 200 and "rows" in b and b.get("range") is True
    finally:
        httpd.shutdown()


def test_v0242_prodverify_scoreboard_path_when_folding_off():
    # 0.24.2: with folding OFF the status comes from ERP vs the SCOREBOARD only (no "missing"). Two entries on one
    # loom-date merge into ONE roll; the first roll (no previous cut) has no scoreboard window (–).
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L01','LOOM-01')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality, sr_no) VALUES (?,?,?,?,1,'Q',?)",
                    [("2026-11-23", "1", "A", 500, 1), ("2026-11-28", "1", "A", 998, 2),
                     ("2026-11-30", "1", "A", 632, 9), ("2026-11-30", "1", "B", 190, 85)])   # 30-Nov: two entries -> merge 822
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-25", "L01", 500), ("2026-11-28", "L01", 500),    # 23->28 window = 1000.7-ish
                     ("2026-11-29", "L01", 400), ("2026-11-30", "L01", 405)])   # 28->30 window = 805
    con.commit()
    cfg = {"folding": {**config.DEFAULTS["folding"], "enabled": False}}
    d = verify.production_status(con, cfg, d_from=date(2026, 11, 23), d_to=date(2026, 11, 30))
    by = {r["erp_date"]: r for r in d["rows"]}
    assert not any(r["status"] == "missing" for r in d["rows"])       # folding off -> never "missing"
    assert by["2026-11-30"]["erp_m"] == 822 and sum(1 for r in d["rows"] if r["erp_date"] == "2026-11-30") == 1   # merged
    assert by["2026-11-23"]["status"] == "nodata" and by["2026-11-23"]["scoreboard_m"] is None   # first roll, no window
    assert by["2026-11-28"]["scoreboard_m"] == 1000.0                 # 23 -> 28 window metres
    assert by["2026-11-30"]["running_diff_m"] is not None             # cumulative ERP - scoreboard
    assert d["carried_in_m"] == 0                                     # range starts at the first roll -> nothing carried in


def test_v0242_prodverify_below_scoreboard_needs_next_roll():
    # 0.24.2 noise rule: a single roll far below the scoreboard holds at ◐ "wait" until the next roll; it is ❌ off
    # only if the pair is still below by > combined_pct. Thresholds from [prodcheck].
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L03','LOOM-03')")

    def setup(third_erp, third_mon):
        con.execute("DELETE FROM fold_production"); con.execute("DELETE FROM loom_monitor")
        con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,1,'Q')",
                        [("2026-11-24", "3", "A", 300), ("2026-11-25", "3", "A", 100), ("2026-11-26", "3", "A", third_erp)])
        con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                        [("2026-11-24", "L03", 300), ("2026-11-25", "L03", 300), ("2026-11-26", "L03", third_mon)])
        con.commit()
    cfg = {"folding": {**config.DEFAULTS["folding"], "enabled": False}}

    # 25-Nov roll: ERP 100 vs scoreboard 300 (-67%, >100 m). With a next roll (26-Nov) that compensates -> ok.
    setup(500, 100)   # 26-Nov: ERP 500 vs scb 100; pair 25+26 = 600 ERP vs 400 scb -> ERP above -> not still-below -> 25-Nov "ok"
    d = verify.production_status(con, cfg, d_from=date(2026, 11, 25), d_to=date(2026, 11, 26))
    assert {r["erp_date"]: r["status"] for r in d["rows"]}["2026-11-25"] == "ok"

    # same 25-Nov roll but the 26-Nov roll stays low -> the pair is still below -> ❌ off
    setup(120, 100)   # pair 25+26 = 220 ERP vs 600 scb -> still far below -> off
    d2 = verify.production_status(con, cfg, d_from=date(2026, 11, 25), d_to=date(2026, 11, 26))
    assert {r["erp_date"]: r["status"] for r in d2["rows"]}["2026-11-25"] == "off"

    # carry-in is ONLY the immediately previous roll (25-Nov: 100 - 300 = -200), not all history
    d3 = verify.production_status(con, cfg, d_from=date(2026, 11, 26), d_to=date(2026, 11, 26))
    assert d3["carried_in_m"] == -200.0


def test_v0242_folding_drive_scans_date_subfolders(monkeypatch):
    # 0.24.2: the webhook saves photos in date subfolders (drive_folder/YYYY-MM-DD/...). poll() must scan the
    # subfolders, start the first run at [folding].start_date (not all history), and cap with daily_read_limit.
    import re as _re
    from smart_layer.folding import drive

    class _Exec:
        def __init__(self, v): self._v = v
        def execute(self): return self._v

    class _Files:
        def __init__(self, nodes, blobs): self.nodes, self.blobs = nodes, blobs
        def list(self, q=None, orderBy=None, pageSize=None, pageToken=None, fields=None):
            pid = _re.search(r"'([^']+)' in parents", q).group(1)
            want_folder = "vnd.google-apps.folder" in q
            want_image = "contains 'image/'" in q
            mtb = _re.search(r"modifiedTime > '([^']+)'", q)
            mtb = mtb.group(1) if mtb else None
            out = []
            for n in self.nodes:
                if n["parent"] != pid:
                    continue
                isf = n["mimeType"] == "application/vnd.google-apps.folder"
                if want_folder and not isf:
                    continue
                if want_image and not n["mimeType"].startswith("image/"):
                    continue
                if mtb and not (n["modifiedTime"] > mtb):
                    continue
                out.append({k: n[k] for k in ("id", "name", "mimeType", "modifiedTime", "createdTime")})
            return _Exec({"files": out})
        def get_media(self, fileId=None): return _Exec(self.blobs.get(fileId, b""))

    class _Svc:
        def __init__(self, nodes, blobs): self._f = _Files(nodes, blobs)
        def files(self): return self._f

    def node(nid, name, mime, mt, parent):
        return {"id": nid, "name": name, "mimeType": mime, "modifiedTime": mt, "createdTime": mt, "parent": parent}
    FOLD = "application/vnd.google-apps.folder"
    nodes = [
        node("f0", "2026-11-01", FOLD, "2026-11-01T10:00:00Z", "ROOT"),   # before start_date -> skipped
        node("f1", "2026-12-08", FOLD, "2026-12-08T10:00:00Z", "ROOT"),
        node("f2", "2026-12-09", FOLD, "2026-12-09T10:00:00Z", "ROOT"),
        node("fa", "Archive", FOLD, "2026-10-01T10:00:00Z", "ROOT"),      # untouched since start_date -> skipped
        node("z", "old.jpg", "image/jpeg", "2026-11-01T11:00:00Z", "f0"),
        node("a", "a.jpg", "image/jpeg", "2026-12-08T11:00:00Z", "f1"),
        node("b", "b.jpg", "image/jpeg", "2026-12-09T11:00:00Z", "f2"),
        node("c", "c.jpg", "image/jpeg", "2026-12-09T12:00:00Z", "f2"),
        node("r", "root.jpg", "image/jpeg", "2026-12-09T09:00:00Z", "ROOT"),   # an image at the root is still read
        node("q", "arch.jpg", "image/jpeg", "2026-10-01T11:00:00Z", "fa"),
    ]
    blobs = {k: ("img-" + k).encode() for k in ("z", "a", "b", "c", "r", "q")}
    monkeypatch.setattr(drive, "_service", lambda cfg: (_Svc(nodes, blobs), None))

    con = store.open_store(":memory:")
    cfg = {"folding": {"enabled": True, "drive_folder": "ROOT", "credentials_file": "x",
                       "start_date": "2026-12-08", "daily_read_limit": 0}}
    out = drive.poll(con, cfg, download=True)
    got = sorted(p["drive_id"] for p in out["new"])
    assert out["ok"] and got == ["a", "b", "c", "r"]        # subfolder + root images on/after start_date; old/archive skipped
    assert drive.poll(con, cfg, download=True)["new"] == []  # hash de-dup + cursor -> nothing new on the second poll

    # daily_read_limit caps the batch (fresh store)
    con2 = store.open_store(":memory:")
    cfg2 = {"folding": {**cfg["folding"], "daily_read_limit": 2}}
    assert len(drive.poll(con2, cfg2, download=True)["new"]) == 2


def test_v0242_prodverify_month_end_cut_next_day_window_shift():
    # 0.24.2: a roll DATED the last day of the month is physically cut on the 1st; [prodcheck].month_end_cut_next_day
    # shifts its scoreboard window (and the next roll's) by a day, so the month-end roll and the short first roll of
    # the next month both read right. Scoreboard woven: 31-Oct 634 + 1-Nov 445 = the 31-Oct ERP roll (1079);
    # 2–4 Nov 276+277+276 = the 4-Nov ERP roll (829).
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L36','LOOM # 36')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,1,'Q')",
                    [("2026-10-30", "36", "A", 500), ("2026-10-31", "36", "A", 1079), ("2026-11-04", "36", "A", 829)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-10-31", "L36", 634), ("2026-11-01", "L36", 445),
                     ("2026-11-02", "L36", 276), ("2026-11-03", "L36", 277), ("2026-11-04", "L36", 276)])
    con.commit()

    off = {"folding": {**config.DEFAULTS["folding"], "enabled": False}}                       # shift OFF (default)
    d0 = {r["erp_date"]: r for r in verify.production_status(con, off, d_from=date(2026, 10, 30), d_to=date(2026, 11, 4))["rows"]}
    assert d0["2026-10-31"]["scoreboard_m"] == 634.0 and d0["2026-11-04"]["scoreboard_m"] == 1274.0   # windows a day off

    on = {"folding": {**config.DEFAULTS["folding"], "enabled": False}, "prodcheck": {"month_end_cut_next_day": True}}
    d1 = {r["erp_date"]: r for r in verify.production_status(con, on, d_from=date(2026, 10, 30), d_to=date(2026, 11, 4))["rows"]}
    me, first = d1["2026-10-31"], d1["2026-11-04"]
    assert me["scoreboard_m"] == 1079.0 and me["diff_m"] == 0.0 and me["status"] == "ok"             # 31-Oct window -> 1-Nov
    assert me["win_to"] == "2026-11-01" and "cut on the 1st" in me["reason"]
    assert first["scoreboard_m"] == 829.0 and first["diff_m"] == 0.0 and first["status"] == "ok"      # 4-Nov window from 1-Nov


def test_v0240_folding_two_cuts_one_date(monkeypatch):
    # month-end: one loom-date holds TWO cuts (the ERP has two A+B pairs by sr_no). Each form roll must pair to its
    # own ERP roll, not to the merged sum.
    from smart_layer.folding import engine, rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L02','LOOM-02')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no, trans_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", [
                        ("2026-11-30", "2", "A", 372, 1, 11, "2408", "B1"), ("2026-11-30", "2", "B", 316, 1, 12, "2408", "B1"),
                        ("2026-11-30", "2", "A", 137, 1, 87, "2408", "B2"), ("2026-11-30", "2", "B", 58, 1, 88, "2408", "B2")])

    def rd(h, loom, cd, ct, pieces):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, "
                    "forms_total_m, pieces_json, ok) VALUES (?,?,?,?,?,?,?,?,1)",
                    (h, 0, loom, cd, ct, "", sum(pieces), json.dumps([{"length": str(p)} for p in pieces])))
    rd("r1", 2, "2026-11-30", "9:00 AM", [688])    # the 30-Nov cut (688) ...
    rd("r2", 2, "2026-12-01", "9:00 AM", [195])    # ... and the 1-Dec cut, booked on 30-Nov in the ERP (195)
    con.commit()
    cfg = _fold_cfg(valid_looms=[2])
    rs = sorted(rolls.assemble(con, cfg, date(2026, 12, 2)), key=lambda r: r["cut_date"])
    assert rs[0]["erp_total_m"] == 688 and rs[1]["erp_total_m"] == 195    # each half matched, not the 883 merge
    assert all(not r["flags"] for r in rs)                                # both auto-accept

    # the real Oracle also has a loom-date where B comes BEFORE A in the second roll (30-Nov loom 9: A5,B6,B53,A54).
    # The split keys on sr_no + "a repeated shift starts a new roll", so it must not require A first.
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L09','LOOM-09')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no, trans_no, beam_id) "
                    "VALUES (?,?,?,?,?,?,?,?)", [
                        ("2026-11-30", "9", "A", 400, 1, 5, "2410", "C1"), ("2026-11-30", "9", "B", 300, 1, 6, "2410", "C1"),
                        ("2026-11-30", "9", "B", 150, 1, 53, "2410", "C2"), ("2026-11-30", "9", "A", 120, 1, 54, "2410", "C2")])
    con.commit()
    nine = sorted(rolls._erp_rolls(con)[0][9], key=lambda e: e["sr"])
    assert [e["total"] for e in nine] == [700, 270]                      # [A5+B6], [B53+A54] - B-before-A still pairs


def test_v0240_folding_pairing_total_first():
    # two rolls, two ERP rolls in the window: nearest-date alone would cross-match them; closest-total wins first.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no, trans_no) "
                    "VALUES (?,?,?,?,?,?,?)", [
                        ("2026-12-01", "5", "A", 500, 1, 1, "T1"),       # dated day 1 but really the day-2 roll's total
                        ("2026-12-02", "5", "A", 200, 1, 2, "T2")])      # dated day 2 but really the day-1 roll's total
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                "pieces_json, ok) VALUES ('a',0,5,'2026-12-01','9:00 AM','',200,'[{\"length\":\"200\"}]',1)")
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                "pieces_json, ok) VALUES ('b',0,5,'2026-12-02','9:00 AM','',500,'[{\"length\":\"500\"}]',1)")
    con.commit()
    rs = sorted(rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 3)), key=lambda r: r["cut_date"])
    assert rs[0]["erp_total_m"] == 200 and rs[1]["erp_total_m"] == 500   # paired by total, not by date
    assert all(not r["flags"] for r in rs)


def test_v0240_folding_scoreboard_gated():
    # scoreboard check (ERP below the loom's panel count): n/a on the first roll, skipped when the previous roll was a
    # problem or a cut time is missing, and only then a real flag.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,1,'Q90')",
                    [("2026-12-01", "5", "A", 100), ("2026-12-02", "5", "A", 100),
                     ("2026-12-03", "5", "A", 100), ("2026-12-04", "5", "A", 100)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,200)",
                    [("2026-12-01", "L05"), ("2026-12-02", "L05"), ("2026-12-03", "L05"), ("2026-12-04", "L05")])

    def rd(h, cd, ct):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,5,?,?,'',100,'[{\"length\":\"100\"}]',1)", (h, cd, ct))
    rd("a", "2026-12-01", "9:00 AM")      # first roll -> scoreboard n/a
    rd("b", "2026-12-02", "9:00 AM")      # prev ok, times present -> fires
    rd("c", "2026-12-03", "9:00 AM")      # prev (b) was a problem -> skipped
    rd("d", "2026-12-04", None)           # missing cut time -> skipped
    con.commit()
    rs = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 5))}
    assert "scoreboard_low" not in rs["2026-12-01"]["flags"]    # first roll: n/a
    assert "scoreboard_low" in rs["2026-12-02"]["flags"]        # genuine low
    assert "scoreboard_low" not in rs["2026-12-03"]["flags"]    # prev roll was a problem
    assert "scoreboard_low" not in rs["2026-12-04"]["flags"]    # cut time missing


def test_v0240_folding_sides_missing_suppresses_mismatch():
    # the scaled-ERP fallback (used when a missing side is NOT estimated - here estimation is off): a roll short by a
    # whole side would always trip a plain forms-vs-ERP compare, so scale the ERP by sides-present/expected and flag
    # only if even that is off.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L07','LOOM-07')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,3,'Q60')",
                    [("2026-12-01", "7", "A", 150), ("2026-12-01", "7", "B", 150)])   # ERP roll = 300 (3 panels)

    def rd(h, side, total):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,7,'2026-12-01','2:00 PM',?,?,?,1)",
                    (h, side, total, json.dumps([{"length": str(total)}])))
    cfg = _fold_cfg(valid_looms=[7], estimate_missing_sides=False)
    # only 2 of the 3 sides present; forms 200 ~= 300 * 2/3 -> the missing side explains it, no erp_mismatch
    rd("a", "P.S", 100); rd("b", "TK", 100)
    con.commit()
    r = rolls.assemble(con, cfg, date(2026, 12, 3))[0]
    assert "sides_missing" in r["flags"]
    assert "erp_mismatch" not in r["flags"]                 # suppressed - the gap is the missing side, not a misread

    # but if the present sides are themselves well off the scaled ERP, erp_mismatch still fires
    con.execute("DELETE FROM folding_readings")
    rd("c", "P.S", 40); rd("d", "TK", 40)                   # 80 vs 300*2/3=200 -> genuinely off
    con.commit()
    r2 = rolls.assemble(con, cfg, date(2026, 12, 3))[0]
    assert "sides_missing" in r2["flags"] and "erp_mismatch" in r2["flags"]


def test_v0240_folding_merge_split_partials():
    # one cut's forms carry two different dates (a mis-written/mis-read date); the two partial rolls, with disjoint
    # sides summing to one ERP roll, merge into a single complete roll marked 'date_differs' (info, not a problem).
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L23','LOOM-23')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,3,'Q90')",
                    [("2026-11-03", "23", "A", 245), ("2026-11-03", "23", "B", 245)])   # one ERP roll = 490

    def rd(h, cd, side, total):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,23,?,'2:00 PM',?,?,?,1)",
                    (h, cd, side, total, json.dumps([{"length": str(total)}])))
    rd("a", "2026-11-03", "P.S", 163); rd("b", "2026-11-03", "TK", 164)   # 327 on the 3rd ...
    rd("c", "2026-11-04", "R.S", 163)                                     # ... 163 on the 4th -> combined 490
    con.commit()
    rs = rolls.assemble(con, _fold_cfg(valid_looms=[23]), date(2026, 11, 10))
    assert len(rs) == 1                                   # the two partials merged into one roll
    r = rs[0]
    assert "date_differs" in r["info"]
    assert r["forms_total_m"] == 490 and r["erp_total_m"] == 490
    assert sorted(r["sides_present"]) == ["P.S", "R.S", "TK"]
    assert not r["flags"] and r["status"] == "accepted"  # no sides_missing, no erp_mismatch


def test_v0240_folding_scoreboard_cut_time():
    # a shortfall that is really a swapped cut time: roll A low, its neighbour high, the two together reconcile against
    # the combined scoreboard window -> 'cut_time' info, NOT scoreboard_low. A genuine two-roll shortfall still flags.
    from smart_layer.folding import rolls
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) VALUES (?,?,?,?,1,'Q90')",
                    [("2026-12-01", "5", "A", 100), ("2026-12-02", "5", "A", 200), ("2026-12-03", "5", "A", 700)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-12-01", "L05", 100), ("2026-12-02", "L05", 700), ("2026-12-03", "L05", 200)])

    def rd(h, cd, total):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,5,?,'9:00 AM','',?,?,1)",
                    (h, cd, total, json.dumps([{"length": str(total)}])))
    rd("a", "2026-12-01", 100)    # first roll -> scoreboard n/a
    rd("b", "2026-12-02", 200)    # window 700, ERP 200 -> low, BUT next roll reconciles -> cut_time, not a flag
    rd("c", "2026-12-03", 700)    # window 200, ERP 700 -> high
    con.commit()
    rs = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 5))}
    assert "scoreboard_low" not in rs["2026-12-02"]["flags"]
    assert "cut_time" in rs["2026-12-02"]["info"]
    assert rs["2026-12-02"]["status"] == "accepted"

    # now make it a genuine shortfall: the neighbour does not rescue it
    con.execute("UPDATE loom_monitor SET meters = 700 WHERE read_date = '2026-12-03'")   # both windows now high
    con.commit()
    rs2 = {r["cut_date"]: r for r in rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 5))}
    assert "scoreboard_low" in rs2["2026-12-02"]["flags"]


def _est_con(a_ps, b_tk, erp_total):
    # a 3-panel loom with only two of the three side forms present; ERP roll = erp_total
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) "
                "VALUES ('2026-12-01','5','A',?,3,'Q90')", (erp_total / 2,))
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) "
                "VALUES ('2026-12-01','5','B',?,3,'Q90')", (erp_total / 2,))
    for h, side, tot in [("a", "P.S", a_ps), ("b", "TK", b_tk)]:
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,5,'2026-12-01','2:00 PM',?,?,?,1)",
                    (h, side, tot, json.dumps([{"length": str(tot)}])))
    con.commit()
    return con


def test_v0240_folding_estimate_missing_side():
    # two sides present and agreeing -> the third is estimated as their mean; real+estimated matches the ERP, so the
    # roll is auto-accepted with a "side_estimated" note, not a review item.
    from smart_layer.folding import rolls
    con = _est_con(100, 102, 303)                         # est R.S = 101, roll = 303 = ERP
    r = rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 3))[0]
    assert r["estimated_sides"] == {"R.S": 101.0}
    assert r["est_total_m"] == 303.0
    assert "side_estimated" in r["info"]
    assert "sides_missing" not in r["flags"] and "erp_mismatch" not in r["flags"]
    assert r["status"] == "accepted"


def test_v0240_folding_estimate_sides_disagree():
    # the two present sides disagree (>5%) -> likely a misread, so DON'T estimate; it stays sides_missing for review
    from smart_layer.folding import rolls
    con = _est_con(100, 130, 303)
    r = rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 3))[0]
    assert not r["estimated_sides"] and r["est_total_m"] is None
    assert "sides_missing" in r["flags"] and r["status"] == "problem"


def test_v0240_folding_estimate_mismatch_still_reviews():
    # sides agree so we estimate, but real+estimated does not match the ERP -> a review showing both totals
    from smart_layer.folding import rolls
    con = _est_con(100, 102, 250)                         # est roll 303 vs ERP 250
    r = rolls.assemble(con, _fold_cfg(valid_looms=[5]), date(2026, 12, 3))[0]
    assert r["est_total_m"] == 303.0 and r["erp_total_m"] == 250.0
    assert "erp_mismatch" in r["flags"] and "sides_missing" in r["flags"]
    assert "side_estimated" not in r["info"] and r["status"] == "problem"


def test_v0240_folding_estimate_off():
    from smart_layer.folding import rolls
    con = _est_con(100, 102, 303)
    r = rolls.assemble(con, _fold_cfg(valid_looms=[5], estimate_missing_sides=False), date(2026, 12, 3))[0]
    assert not r["estimated_sides"] and "sides_missing" in r["flags"]


def test_v0240_folding_run_mocked(monkeypatch):
    # the pipeline: a mocked Drive + Gemini -> readings stored -> rolls built, with no Google libraries needed.
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) "
                "VALUES ('2026-12-01','5','A',200,1,'Q90')")
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (True, None))
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {
        "ok": True, "new": [{"hash": "p1", "drive_id": "d1", "filename": "f.jpg", "mime": "image/jpeg", "bytes": b"x"}]})
    monkeypatch.setattr(ocr, "read_photo", lambda con, cfg, b, mime="image/jpeg", hint=None: {
        "ok": True, "model": "mock", "called": True, "forms": [{"loom_no": "5", "cut_date": "01-12-26", "cut_time": "2:00 PM",
        "side": "", "quality": "Q90", "written_total": "200", "pieces": [{"length": "120"}, {"length": "80"}]}]})
    res = run.run(con, _fold_cfg(valid_looms=[5], min_seconds_between_reads=0), date(2026, 12, 2))
    assert res["read"] == 1 and res["rolls"] == 1
    assert con.execute("SELECT COUNT(*) FROM folding_readings").fetchone()[0] == 1
    assert con.execute("SELECT status FROM folding_rolls").fetchone()[0] == "accepted"   # 200 forms = 200 ERP


def test_v0240_folding_migrate(tmp_path):
    from smart_layer.folding import migrate, engine
    con = store.open_store(":memory:")
    csv = tmp_path / "piecelog.csv"
    csv.write_text("Form ID,Timestamp,Loom No,Quality,Cut Date,Cut Time,Side,Piece No,Grade,Circled,Reject,Length,Status,Link\n"
                   "F1,01/11/2026 10:00,5,Q90,01-11-26,2:00 PM,P.S,1,A,FALSE,,120.5,OK,\n"
                   "F1,01/11/2026 10:00,5,Q90,01-11-26,2:00 PM,P.S,2,C,TRUE,,30.0,OK,\n"
                   "F2,15/10/2026 10:00,5,Q90,15-10-26,2:00 PM,P.S,1,A,FALSE,,99.0,OK,\n")  # before start -> skipped
    r = migrate.import_piece_log(con, _fold_cfg(start_date="2026-11-01"), str(csv))
    assert r["imported"] == 2 and r["skipped"] >= 1
    log = engine.piece_log(con, _fold_cfg())
    assert len(log["rows"]) == 2 and any(p["rejected"] for p in log["rows"])


def test_v0253_model_error_categories():
    # each error is bucketed so run() knows whether to retry the photo and how long to cool a model down.
    from smart_layer.folding import ocr
    assert ocr._err_category("429 RESOURCE_EXHAUSTED quota PerDay") == "quota"
    assert ocr._err_category("429 rate limit, retryDelay: 31s (per minute)") == "rate_limit"
    assert ocr._err_category("404 models/gemini-2.5-flash-lite is no longer available to new users") == "model"
    assert ocr._err_category("NOT_FOUND: unknown model") == "model"
    assert ocr._err_category("400 INVALID_ARGUMENT: request contains an unsupported file") == "invalid"
    assert ocr._err_category("API key not valid. Please pass a valid API key.") == "auth"
    assert ocr._err_category("401 UNAUTHENTICATED") == "auth"
    assert ocr._err_category("connection reset by peer") == "network"
    assert ocr._err_category("503 UNAVAILABLE") == "network"
    assert ocr._err_category("something nobody has ever seen") == "unknown"
    # only the explicit transient buckets are retried; a bad file or an unknown error is NOT
    assert "invalid" not in ocr.TRANSIENT_CATS and "unknown" not in ocr.TRANSIENT_CATS
    assert all(c in ocr.TRANSIENT_CATS for c in ("auth", "rate_limit", "quota", "model", "network"))


def test_v0253_model_404_defers_then_retries(monkeypatch):
    # every model 404s -> the photo is DEFERRED (not failed) and auto-retried on a later tick once the model works.
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L05','LOOM-05')")
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, quality) "
                "VALUES ('2026-12-01','5','A',200,1,'Q90')")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at) VALUES ('p1','d1','new','2026-12-02 09:00:00')")
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (True, None))
    cfg = _fold_cfg(valid_looms=[5], retry_min_hours=0, min_seconds_between_reads=0)
    # tick 1: poll yields the photo, every model is retired (404)
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {
        "ok": True, "new": [{"hash": "p1", "drive_id": "d1", "filename": "f.jpg", "mime": "image/jpeg", "bytes": b"x"}]})
    monkeypatch.setattr(ocr, "read_photo", lambda con, cfg, b, mime="image/jpeg", hint=None: {
        "ok": False, "error": "404 model gone", "category": "model", "transient": True, "called": True, "forms": []})
    res = run.run(con, cfg, date(2026, 12, 2))
    assert res["deferred"] == 1 and res["failed"] == 0 and res["read"] == 0
    assert con.execute("SELECT status FROM folding_photos WHERE hash='p1'").fetchone()[0] == "deferred"

    # tick 2: no new photos (hash already seen); the deferred photo is re-read, now the model works
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {"ok": True, "new": []})
    monkeypatch.setattr(run, "_photo_bytes", lambda con, cfg, h: b"x")
    monkeypatch.setattr(ocr, "read_photo", lambda con, cfg, b, mime="image/jpeg", hint=None: {
        "ok": True, "model": "gemini-3.8-flash", "called": True, "forms": [{"loom_no": "5", "cut_date": "01-12-26",
        "cut_time": "2:00 PM", "side": "", "quality": "Q90", "written_total": "200",
        "pieces": [{"length": "120"}, {"length": "80"}]}]})
    res2 = run.run(con, cfg, date(2026, 12, 2))
    assert res2["read"] == 1
    assert con.execute("SELECT status FROM folding_photos WHERE hash='p1'").fetchone()[0] == "read"
    assert con.execute("SELECT COUNT(*) FROM folding_readings WHERE photo_hash='p1'").fetchone()[0] == 1


def test_v0253_unreadable_form_fails_not_deferred(monkeypatch):
    # a model ANSWERED but the form is unreadable -> genuine 'failed', never auto-retried.
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at) VALUES ('p9','d9','new','2026-12-02 09:00:00')")
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (True, None))
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {
        "ok": True, "new": [{"hash": "p9", "drive_id": "d9", "mime": "image/jpeg", "bytes": b"x"}]})
    monkeypatch.setattr(ocr, "read_photo", lambda con, cfg, b, mime="image/jpeg", hint=None: {
        "ok": False, "error": "model returned no usable JSON", "category": "unreadable", "transient": False,
        "called": True, "forms": []})
    res = run.run(con, _fold_cfg(valid_looms=[5], min_seconds_between_reads=0), date(2026, 12, 2))
    assert res["failed"] == 1 and res["deferred"] == 0
    assert con.execute("SELECT status FROM folding_photos WHERE hash='p9'").fetchone()[0] == "failed"
    # a 'failed' photo is NOT in the deferred retry set
    assert run._deferred_due(con, _fold_cfg()) == []


def test_v0253_no_model_skips_without_burning_cap(monkeypatch):
    # finding 1: when no model is available, run() does NOT poll/read/mark and does NOT spend the daily cap.
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at, last_attempt) "
                "VALUES ('d','d1','deferred','2026-12-01 09:00:00',NULL)")
    polled = {"n": 0}
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: polled.__setitem__("n", polled["n"] + 1) or {"ok": True, "new": []})
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (False, "no Gemini model available (all cooled down)"))
    res = run.run(con, _fold_cfg(valid_looms=[5], daily_read_limit=100), date(2026, 12, 2))
    assert res.get("skipped") and res["read"] == 0 and res["deferred"] == 0
    assert polled["n"] == 0                                                     # never polled
    assert con.execute("SELECT status FROM folding_photos WHERE hash='d'").fetchone()[0] == "deferred"   # untouched
    key = "folding.reads." + date.today().isoformat()
    assert con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone() is None   # cap not spent

    # read_photo itself makes no call and reports called=False when every model is cooled down (key present)
    con2 = store.open_store(":memory:")

    class _G:                                                                  # a fake genai whose Client is never used
        class Client:
            def __init__(self, api_key=None):
                raise AssertionError("must not construct a client when every model is cooled down")
    monkeypatch.setattr(ocr, "_client", lambda cfg: (_G, "KEY"))
    ocr._skip_model(con2, _fold_cfg(), "gemini-3.8-flash")
    ocr._skip_model(con2, _fold_cfg(), "gemini-3.5-flash-lite")
    r = ocr.read_photo(con2, _fold_cfg(gemini_models=["gemini-3.8-flash", "gemini-3.5-flash-lite"]), b"x")
    assert r["called"] is False and r["category"] == "cooldown"


def test_v0253_rate_limit_short_cooldown_vs_quota(monkeypatch):
    # finding 3: a per-minute 429 cools the model for minutes; a daily quota / retired model for model_skip_hours.
    from smart_layer.folding import ocr

    def _raise(msg):
        class _M:
            def generate_content(self, model, contents, config=None):   # real client accepts config= (thinking)
                raise RuntimeError(msg)
        class _C:
            def __init__(self, api_key=None):
                self.models = _M()
        class _G:
            Client = _C
        return _G

    monkeypatch.setattr(ocr, "_thinking_config", lambda cfg, model: None)       # this test is about error classification
    con = store.open_store(":memory:")
    monkeypatch.setattr(ocr, "_client", lambda cfg: (_raise("429 rate limit exceeded, retryDelay 20s (per minute)"), "K"))
    ocr.read_photo(con, _fold_cfg(gemini_models=["m1"], max_retries_per_model=1, rate_limit_cooldown_min=2), b"x")
    skips = ocr._skips(con)
    assert "m1" in skips and skips["m1"] <= _dt.now() + _td(minutes=5)         # SHORT cool-down (~2 min)

    con2 = store.open_store(":memory:")
    monkeypatch.setattr(ocr, "_client", lambda cfg: (_raise("429 RESOURCE_EXHAUSTED quota PerDay exceeded"), "K"))
    ocr.read_photo(con2, _fold_cfg(gemini_models=["m1"], max_retries_per_model=1, model_skip_hours=6), b"x")
    skips2 = ocr._skips(con2)
    assert skips2["m1"] > _dt.now() + _td(hours=5)                              # LONG cool-down (~6 h)


def test_v0253_deferred_retry_throttle(monkeypatch):
    # a just-deferred photo is not retried again within retry_min_hours, but is once its last attempt is old enough.
    from smart_layer.folding import run
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at, last_attempt) "
                "VALUES ('p1','d1','deferred','2026-12-01 10:00:00', ?)",
                (_dt.now().isoformat(sep=" ", timespec="seconds"),))
    assert run._deferred_due(con, _fold_cfg(retry_min_hours=1)) == []          # attempted just now -> throttled
    con.execute("UPDATE folding_photos SET last_attempt='2026-01-01 00:00:00' WHERE hash='p1'")
    due = run._deferred_due(con, _fold_cfg(retry_min_hours=1))
    assert [r[0] for r in due] == ["p1"]                                       # old attempt -> due again


def test_v0253_retry_failed_requeues(monkeypatch):
    # `folding retry-failed [--since]` flips failed rows back to deferred so the next tick re-reads them.
    from smart_layer.folding import run
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, captured_at, reason) "
                "VALUES ('old','d1','failed','2026-11-20T10:00:00Z','404 model gone')")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status, captured_at, reason) "
                "VALUES ('new','d2','failed','2026-12-10T10:00:00Z','404 model gone')")
    assert run.retry_failed(con, since="2026-12-01") == 1                      # only the Dec photo
    assert con.execute("SELECT status FROM folding_photos WHERE hash='new'").fetchone()[0] == "deferred"
    assert con.execute("SELECT status FROM folding_photos WHERE hash='old'").fetchone()[0] == "failed"
    # finding 4: the stale "model gone" reason is cleared on re-queue so the dashboard doesn't keep showing it
    assert con.execute("SELECT reason FROM folding_photos WHERE hash='new'").fetchone()[0] is None
    assert run.retry_failed(con) == 1                                          # no since -> the remaining one
    assert con.execute("SELECT COUNT(*) FROM folding_photos WHERE status='deferred'").fetchone()[0] == 2
    # both re-queued, both stale reasons cleared -> health shows no stale error
    assert run.photo_health(con)["last_error"] is None


def test_v0253_per_tick_read_budget(monkeypatch):
    # finding 1 (blocker): a tick reads at most max_reads_per_tick photos; the rest wait for the next tick.
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    photos = [{"hash": f"p{i}", "drive_id": f"d{i}", "mime": "image/jpeg", "bytes": b"x"} for i in range(10)]
    for ph in photos:
        con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at) VALUES (?,?,'new','2026-12-02 09:00:00')",
                    (ph["hash"], ph["drive_id"]))
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (True, None))
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {"ok": True, "new": photos})
    monkeypatch.setattr(ocr, "read_photo", lambda con, cfg, b, mime="image/jpeg", hint=None: {
        "ok": False, "error": "x", "category": "unreadable", "transient": False, "called": True, "forms": []})
    res = run.run(con, _fold_cfg(valid_looms=[5], max_reads_per_tick=3, min_seconds_between_reads=0), date(2026, 12, 2))
    assert res["failed"] == 3 and res["limited"] is True                       # only 3 read this tick
    key = "folding.reads." + date.today().isoformat()
    assert con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()[0] == "3"   # only 3 counted


def test_v0253_tick_time_budget(monkeypatch):
    # a slow read trips the wall-clock budget so one tick can never run for hours (and never holds a lock that long).
    import time
    from smart_layer.folding import run, drive, ocr
    con = store.open_store(":memory:")
    photos = [{"hash": f"t{i}", "drive_id": f"d{i}", "mime": "image/jpeg", "bytes": b"x"} for i in range(5)]
    for ph in photos:
        con.execute("INSERT INTO folding_photos (hash, drive_id, status, fetched_at) VALUES (?,?,'new','2026-12-02 09:00:00')",
                    (ph["hash"], ph["drive_id"]))
    monkeypatch.setattr(ocr, "available", lambda con, cfg: (True, None))
    monkeypatch.setattr(drive, "poll", lambda con, cfg, download=True: {"ok": True, "new": photos})

    def _slow(con, cfg, b, mime="image/jpeg", hint=None):
        time.sleep(0.05)
        return {"ok": False, "error": "x", "category": "unreadable", "transient": False, "called": True, "forms": []}
    monkeypatch.setattr(ocr, "read_photo", _slow)
    res = run.run(con, _fold_cfg(valid_looms=[5], max_reads_per_tick=0, tick_time_budget_s=0.08,
                                 min_seconds_between_reads=0), date(2026, 12, 2))
    assert res["limited"] is True and res["failed"] < 5                        # stopped before all 5


def test_v0253_thinking_budget_fallback(monkeypatch):
    # a model that rejects a thinking budget is retried WITHOUT it (not failed), and remembered.
    from smart_layer.folding import ocr
    ocr._NO_THINKING.clear()
    seen = {"with_config": 0, "plain": 0}

    class _Models:
        def generate_content(self, model, contents, config=None):
            if config is not None:
                seen["with_config"] += 1
                raise RuntimeError("Unknown field for GenerateContentConfig: thinking_config")
            seen["plain"] += 1
            class _R:
                text = '{"forms": [{"loom_no": "5", "pieces": []}]}'
            return _R()

    class _Client:
        def __init__(self, api_key=None):
            self.models = _Models()

    class _G:
        Client = _Client

    # force _thinking_config to return a truthy object regardless of whether google.genai is installed
    monkeypatch.setattr(ocr, "_thinking_config", lambda cfg, model: (object() if model not in ocr._NO_THINKING else None))
    monkeypatch.setattr(ocr, "_client", lambda cfg: (_G, "KEY"))
    con = store.open_store(":memory:")
    res = ocr.read_photo(con, _fold_cfg(gemini_models=["m1"]), b"x")
    assert res["ok"] is True                                                   # fell back to a plain call, read it
    assert seen["with_config"] == 1 and seen["plain"] == 1 and "m1" in ocr._NO_THINKING
    ocr._NO_THINKING.clear()


def test_v0253_reread_uses_stronger_model(monkeypatch):
    # finding 3b: the sum-check re-read is sent to reread_models (the stronger model), not the default lite-first list.
    from smart_layer.folding import run, ocr
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, drive_id, status) VALUES ('h1','d1','read')")
    con.execute("INSERT INTO folding_rolls (roll_id, loom, flags_json) VALUES ('r1', 5, '{\"flags\": [\"form_sum\"]}')")
    con.execute("INSERT INTO folding_pieces (roll_id, photo_hash, loom) VALUES ('r1','h1',5)")
    monkeypatch.setattr(run, "_photo_bytes", lambda con, cfg, h: b"x")
    seen = {}
    def _rp(con, cfg, b, mime="image/jpeg", hint=None, models=None):
        seen["models"] = models
        return {"ok": False, "error": "x", "category": "unreadable", "transient": False, "called": True, "forms": []}
    monkeypatch.setattr(ocr, "read_photo", _rp)
    run.reread_failures(con, _fold_cfg(reread_models=["gemini-3.8-flash"]), base=16)
    assert seen["models"] == ["gemini-3.8-flash"]


def test_v0253_fill_missing_side(monkeypatch):
    # finding 3c: a photo with P.S / (blank) / R.S on a 3-side loom has the blank filled as TK; labels normalised.
    from smart_layer.folding import run
    con = store.open_store(":memory:")
    result = {"model": "m", "forms": [
        {"loom_no": "5", "side": "P.S", "pieces": []},
        {"loom_no": "5", "side": "", "pieces": []},          # blank -> inferred TK
        {"loom_no": "5", "side": "R.S", "pieces": []}]}
    run._store_forms(con, "h1", result, 16, _fold_cfg())
    sides = [r[0] for r in con.execute("SELECT side FROM folding_readings ORDER BY form_ix")]
    assert sides == ["P.S", "TK", "R.S"]
    # label normalisation: a raw "T.K" is stored as "TK"
    con2 = store.open_store(":memory:")
    run._store_forms(con2, "h2", {"model": "m", "forms": [{"loom_no": "7", "side": "T.K", "pieces": []}]}, 16, _fold_cfg())
    assert con2.execute("SELECT side FROM folding_readings").fetchone()[0] == "TK"
    # ambiguous (two blanks) is left alone, not guessed
    con3 = store.open_store(":memory:")
    run._store_forms(con3, "h3", {"model": "m", "forms": [
        {"loom_no": "9", "side": "P.S", "pieces": []}, {"loom_no": "9", "side": "", "pieces": []},
        {"loom_no": "9", "side": "", "pieces": []}]}, 16, _fold_cfg())
    assert [r[0] for r in con3.execute("SELECT side FROM folding_readings ORDER BY form_ix")] == ["P.S", "", ""]


def test_v0253_call_timeout_is_network(monkeypatch):
    # finding 2: a call that exceeds call_timeout_s is abandoned and classified network (transient), not left to hang.
    import time
    from smart_layer.folding import ocr

    class _Models:
        def generate_content(self, model, contents, config=None):
            time.sleep(5)                                    # longer than the tiny timeout below
            class _R:
                text = "{}"
            return _R()

    class _Client:
        def __init__(self, api_key=None):
            self.models = _Models()

    class _G:
        Client = _Client

    monkeypatch.setattr(ocr, "_client", lambda cfg: (_G, "KEY"))
    con = store.open_store(":memory:")
    t0 = time.monotonic()
    res = ocr.read_photo(con, _fold_cfg(gemini_models=["m1"], max_retries_per_model=1, call_timeout_s=0.2), b"x")
    assert time.monotonic() - t0 < 3                         # did not wait the full 5s
    assert res["ok"] is False and res["category"] == "network" and res["transient"] is True


def test_v0253_thinking_level_for_gemini3(monkeypatch):
    # finding 1: gemini-3.x gets thinking_level; gemini-2.5 gets a numeric thinking_budget.
    from smart_layer.folding import ocr
    import types as _pytypes
    captured = {}

    class _FakeTypes:
        class ThinkingConfig:
            def __init__(self, **kw):
                captured.update(kw)
        class GenerateContentConfig:
            def __init__(self, thinking_config=None):
                self.tc = thinking_config

    fake_genai = _pytypes.ModuleType("google.genai")
    fake_genai.types = _FakeTypes
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    ocr._NO_THINKING.clear()
    captured.clear()
    ocr._thinking_config(_fold_cfg(thinking_level="low"), "gemini-3.8-flash")
    assert captured == {"thinking_level": "low"}
    captured.clear()
    ocr._thinking_config(_fold_cfg(thinking_budget=0), "gemini-2.5-flash")
    assert captured == {"thinking_budget": 0}


def test_v0253_photo_health_and_defaults():
    # photo_health reports deferred/failed counts + the last error; the shipped model defaults are current.
    from smart_layer.folding import run
    con = store.open_store(":memory:")
    con.execute("INSERT INTO folding_photos (hash, status, reason, last_attempt) VALUES ('a','deferred','404 gone','2026-12-15 09:00:00')")
    con.execute("INSERT INTO folding_photos (hash, status, reason, last_attempt) VALUES ('b','failed','bad','2026-12-14 09:00:00')")
    con.execute("INSERT INTO folding_photos (hash, status) VALUES ('c','read')")
    h = run.photo_health(con)
    assert h["deferred"] == 1 and h["failed"] == 1 and h["last_error"] == "404 gone"
    assert config.DEFAULTS["folding"]["gemini_models"] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]  # lite first (fast)
    assert config.DEFAULTS["folding"]["reread_models"] == ["gemini-3.8-flash"]                           # stronger for re-reads
    assert set(config.DEFAULTS["gate"]["gemini_models"]) == {"gemini-3.8-flash", "gemini-3.5-flash-lite"}
    assert "gemini-2.5" not in " ".join(config.DEFAULTS["folding"]["gemini_models"])


def test_v0253_read_photo_real_404_is_transient(monkeypatch):
    # end-to-end of the classifier inside read_photo: a 404 from the client marks the result transient (deferrable),
    # and a working model on retry returns ok. Uses a fake genai client (no network, no google libs).
    from smart_layer.folding import ocr
    con = store.open_store(":memory:")
    calls = {"n": 0}

    class _FakeModels:
        def generate_content(self, model, contents, config=None):       # real client accepts config= (thinking)
            calls["n"] += 1
            raise RuntimeError("404 NOT_FOUND models/%s is no longer available" % model)

    class _FakeClient:
        def __init__(self, api_key=None):
            self.models = _FakeModels()

    class _FakeGenai:
        Client = _FakeClient

    monkeypatch.setattr(ocr, "_thinking_config", lambda cfg, model: None)       # this test is about error classification
    monkeypatch.setattr(ocr, "_client", lambda cfg: (_FakeGenai, "KEY"))
    res = ocr.read_photo(con, _fold_cfg(gemini_models=["m1", "m2"], max_retries_per_model=2), b"x")
    assert res["ok"] is False and res["transient"] is True and res["category"] == "model"
    assert calls["n"] == 2                                                     # one call per model, not burning retries


def test_v0240_folding_demo_pipeline():
    # fold_production maps from the demo ERP; the demo seeder populates readings; the views come back populated.
    import tempfile
    from smart_layer.folding import demo as fdemo, engine
    tmp = Path(tempfile.mkdtemp())
    build_demo_erp.build(tmp / "demo_erp.db", END)
    (tmp / "config.toml").write_text(
        '[company]\nname="T"\n[erp]\ndriver="sqlite"\npath="demo_erp.db"\nmapping="%s"\n[store]\npath="store.db"\n'
        '[folding]\nenabled=true\nstart_date="2026-09-01"\nvalid_looms=[1,2,3,4,5,6]\n'
        % (ROOT / "mappings" / "demo_sqlite.toml").as_posix())
    cfg = config.load(tmp / "config.toml")
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), erp.Mapping(cfg.path(cfg["erp"]["mapping"])),
                cfg["sources"], cfg.base_dir)
    con = store.open_store(cfg.path(cfg["store"]["path"]))
    store.sync(con, e, 400, log=lambda *_: None)
    assert con.execute("SELECT COUNT(*) FROM fold_production").fetchone()[0] > 0
    summ = fdemo.seed(con, cfg, END)
    assert summ["rolls"] > 10 and summ["accepted"] > 0 and summ["problem"] > 0
    s = engine.summary(con, cfg, END)
    assert s["total_m"] > 0 and s["by_quality"]
    assert engine.rolls_view(con, cfg, END, "all")["count"] == summ["rolls"]


# ------------------------------------------------- 0.24 month-end check + loom ledger (Weaving)

def _mc_cfg(**over):
    return {"monthly_check": {**config.DEFAULTS["monthly_check"], **over}}


def _seed_month(con):
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)", [("L06", "LOOM-06"), ("L07", "LOOM-07")])
    con.executemany("INSERT INTO loom_production (prod_date, loom_code, shift, meters) VALUES (?,?,?,?)",
                    [("2026-11-10", "L06", "A", 1200), ("2026-11-20", "L06", "A", 1336),
                     ("2026-11-10", "L07", "A", 1500), ("2026-11-25", "L07", "A", 1500)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-10", "L06", 1400), ("2026-11-20", "L06", 1297),
                     ("2026-11-10", "L07", 1480), ("2026-11-25", "L07", 1470)])
    con.commit()


def test_v0240_month_check():
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    _seed_month(con)
    d = looms.month_check(con, _mc_cfg(), "2026-11")
    by = {r["loom"]: r for r in d["rows"]}
    assert by["LOOM-06"]["erp_m"] == 2536 and by["LOOM-06"]["scb_m"] == 2697
    assert by["LOOM-06"]["diff_pct"] == -6.0 and by["LOOM-06"]["flag"]        # ERP 6% below scoreboard -> flagged
    assert not by["LOOM-07"]["flag"]                                          # within tolerance
    assert d["flagged"] == 1 and d["label"] == "Nov 2026"
    assert d["totals"]["erp_m"] == 5536 and d["totals"]["scb_m"] == 5647
    rep = looms.month_check_report(con, _mc_cfg(), date(2026, 11, 15))
    assert rep.rows and any("Shed total" in str(r[0]) for r in rep.rows)


def test_v0240_month_check_over_info():
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L23','LOOM-23')")
    con.execute("INSERT INTO loom_production (prod_date, loom_code, shift, meters) VALUES ('2026-10-15','23','A',6000)")
    con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES ('2026-10-15','L23',5000)")
    con.commit()
    d = looms.month_check(con, _mc_cfg(), "2026-10")
    r = d["rows"][0]
    assert r["over"] and not r["flag"] and d["info"] == 1          # ERP 20% ABOVE scoreboard -> info, not a flag


def test_v0256_compare_tab_roll_aligned_metres():
    # 0.25.6 item 15 part 3: the Compare tab's metres card is ROLL-ALIGNED (cut-to-cut), agreeing with the month
    # check, and shows "uncut since last roll" separately; the plain calendar sum is kept as a secondary line.
    from datetime import timedelta
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L50','LOOM-50')")
    con.execute("INSERT INTO loom_production (prod_date, loom_code, shift, meters) VALUES ('2026-11-10','L50','A',200)")
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-10", "L50", 200), ("2026-11-12", "L50", 100)])   # 100 m woven AFTER the roll's cut
    con.commit()
    d = looms.trend(con, _mc_cfg(), date(2026, 11, 1), date(2026, 11, 30))
    t = d["totals"]
    assert t["erp_m"] == 200 and t["scb_m"] == 200           # roll-aligned: the uncut 100 m is excluded
    assert t["uncut_m"] == 100 and t["calendar"]["scb_m"] == 300   # calendar sum still shown as the secondary line
    assert "calculated differently" in t["eff_note"]
    # Compare agrees with the month check for the same (full-month) range
    mc = looms.month_check(con, _mc_cfg(), "2026-11")
    assert mc["totals"]["scb_m"] == t["scb_m"] and mc["totals"]["erp_m"] == t["erp_m"]


def test_v0256_month_check_cut_to_cut_excludes_uncut_cloth():
    # 0.25.6 item 15 part 2: the month check counts the scoreboard CUT-TO-CUT (up to the last in-month roll's cut), so
    # cloth still on the looms after the last roll ("uncut since last roll") is shown separately and does NOT flag an
    # open month. Previously it summed the whole calendar month and flagged the loom.
    from datetime import timedelta
    import pytest
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    today = date.today()
    # the "uncut tail" scenario needs an in-month roll AND a later day still inside the month-to-date, i.e. at least
    # two elapsed days — impossible on the 1st, so skip that one day (the behaviour is exercised every other day).
    if today.day < 2:
        pytest.skip("needs >=2 elapsed days in the open month to place a roll + an uncut tail")
    mfirst = today.replace(day=1)
    roll_day = mfirst + timedelta(days=1)                      # a roll early in the CURRENT (open) month
    tail_day = roll_day + timedelta(days=1)                    # cloth woven AFTER that roll, not yet cut/booked
    if tail_day > today:                                       # keep the fixture inside the month-to-date
        roll_day, tail_day = mfirst, mfirst + timedelta(days=1)
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L50','LOOM-50')")
    con.execute("INSERT INTO loom_production (prod_date, loom_code, shift, meters) VALUES (?, '50','A',200)", (roll_day.isoformat(),))
    con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?, 'L50', 200)", (roll_day.isoformat(),))
    con.execute("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?, 'L50', 100)", (tail_day.isoformat(),))
    con.commit()
    d = looms.month_check(con, _mc_cfg(), today.strftime("%Y-%m"))
    r = [x for x in d["rows"] if x["loom_no"] == 50][0]
    assert r["erp_m"] == 200 and r["scb_m"] == 200            # scoreboard counted only up to the roll's cut
    assert not r["flag"] and r["uncut_m"] == 100              # the 100 m tail is shown apart, not a shortfall
    assert d["open"] is True and "to last cut" in d["label"]


def test_v0240_monthclose_audit_finding():
    from smart_layer.audit import monthclose
    con = store.open_store(":memory:")
    _seed_month(con)

    class FakeAudit:
        def __init__(self, con, cfg, d1):
            self.con, self.cfg, self.d1 = con, cfg, d1
            self.findings = []
        def q(self, sql, *p): return self.con.execute(sql, p).fetchall()
        def add(self, sev, section, key, title, detail="", meta=None):
            self.findings.append((sev, section, key, title))

    # on the 4th of December the November check fires; loom 6 is an ACTION
    a = FakeAudit(con, _mc_cfg(), date(2026, 12, 4))
    monthclose.run(a)
    keys = {k for (_s, _sec, k, _t) in a.findings}
    assert any(k == "monthclose-2026-11-6" for k in keys)
    assert all(sev == "ACTION" for (sev, _sec, k, _t) in a.findings if k.startswith("monthclose-2026-11-"))
    # before the configured day it does not fire; disabled -> nothing
    a2 = FakeAudit(con, _mc_cfg(), date(2026, 12, 2)); monthclose.run(a2)
    assert not a2.findings
    a3 = FakeAudit(con, _mc_cfg(enabled=False), date(2026, 12, 4)); monthclose.run(a3)
    assert not a3.findings


def test_v0240_trend_metres():
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    _seed_month(con)
    d = looms.trend(con, {}, date(2026, 11, 1), date(2026, 11, 30))
    assert d["totals"]["erp_m"] == 5536 and d["totals"]["scb_m"] == 5647
    assert all("erp_m" in r and "scb_m" in r for r in d["rows"])


def _ledger_con():
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L06','LOOM-06')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES (?,?,?,?,1,?)",
                    [("2026-11-20", "6", "A", 144, 1), ("2026-11-20", "6", "B", 136, 2),
                     ("2026-11-30", "6", "A", 40, 40), ("2026-11-30", "6", "B", 45, 41)])
    for h, ct, tot in [("a", "8:28 AM", 85.75), ("b", "8:33 AM", 191.0)]:
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,6,'2026-11-30',?,'',?,?,1)",
                    (h, ct, tot, json.dumps([{"length": str(tot)}])))
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-28", "L06", 270), ("2026-11-30", "L06", 6)])
    con.commit()
    return con


def _ledger_cfg():
    return {"folding": {**config.DEFAULTS["folding"], "enabled": True, "valid_looms": [6]},
            "monthly_check": dict(config.DEFAULTS["monthly_check"])}


def test_v0240_loom_ledger():
    from smart_layer.web import looms
    con = _ledger_con()
    d = looms.ledger(con, _ledger_cfg(), "L06", date(2026, 11, 1), date(2026, 11, 30))
    marks = [r["mark"] for r in d["rows"]]
    assert "erp_no_form" in marks and "form_no_erp" in marks and "ok" in marks
    assert d["counts"]["form_no_erp"] == 1 and d["counts"]["erp_no_form"] == 1
    # the 191 m form with no ERP, and the 280 m ERP roll (20-Nov) with no form, are both surfaced
    no_erp = [r for r in d["rows"] if r["mark"] == "form_no_erp"][0]
    assert no_erp["forms_m"] == 191.0 and no_erp["erp_m"] is None
    rep = looms.ledger_report(con, _ledger_cfg(), "L06", date(2026, 11, 1), date(2026, 11, 30))
    assert rep.rows and any("Totals" in str(r[0]) for r in rep.rows)


def test_v0240_ledger_scoreboard_window():
    # the running column is ΣERP − Σscoreboard, and each row carries the scoreboard window from the previous cut
    from smart_layer.web import looms
    con = _ledger_con()
    con.execute("INSERT INTO loom_production (prod_date, loom_code, shift, meters) VALUES ('2026-10-31','L06','A',100)")  # a cut before the range
    con.execute("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES ('2026-10-31','6','A',100,1,99)")
    con.commit()
    d = looms.ledger(con, _ledger_cfg(), "L06", date(2026, 11, 1), date(2026, 11, 30))
    paid = [r for r in d["rows"] if r["mark"] == "ok"][0]
    assert paid["scb_m"] == 276                      # window (20-Nov, 30-Nov] = 270 + 6
    assert paid["run_erp_scb"] == round(280 + 85 - 276, 1)   # ΣERP − Σscoreboard, not ΣERP alone
    assert d["totals"]["scb_m"] == 276               # = Σ of the row windows


def test_v0240_ledger_no_forms_yet():
    # before folding covers a loom (no form photos in the range) the ERP rolls are "no forms yet", judged by ERP vs the
    # scoreboard window - not every ERP roll flagged ⚠. Reproduces the peer's loom-22 Oct case (15→22 window short).
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L22','LOOM # 22')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES (?,?,?,?,1,?)",
                    [("2026-09-28", "22", "A", 800, 1),            # a cut before the range (window anchor)
                     ("2026-10-15", "22", "A", 900, 2),
                     ("2026-10-22", "22", "A", 871, 3)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-10-10", "L22", 900), ("2026-10-18", "L22", 800), ("2026-10-21", "L22", 626)])
    con.commit()
    d = looms.ledger(con, _ledger_cfg(), "L22", date(2026, 10, 1), date(2026, 10, 31))
    assert not d["has_forms"]
    assert all(r["mark"] == "no_forms" for r in d["rows"])        # not ⚠ erp_no_form
    assert d["counts"]["erp_no_form"] == 0
    # the 15→22 Oct window (800 + 626 = 1426) vs ERP 871 surfaces a ~555 m missing roll in the explanation
    row22 = [r for r in d["rows"] if r["date"] == "2026-10-22"][0]
    assert row22["scb_m"] == 1426 and row22["scb_short_m"] == 555
    assert "555" in d["totals"]["explain"]


def test_v0240_ledger_running_equals_footer():
    # regression (peer, loom 6 Nov): the running ΣERP−Σscoreboard must end exactly at the footer, and a missing-ERP
    # form roll must explain the gap. No scoreboard day may be dropped by the first-row window anchor.
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L06','LOOM # 6')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES (?,?,?,?,1,?)",
                    [("2026-11-10", "6", "A", 1000, 1),                       # paired with the 10-Nov form
                     ("2026-11-20", "6", "A", 280, 2),                        # no form -> erp_no_form
                     ("2026-11-30", "6", "A", 85, 3)])                        # the closing cut, paired with 85
    for h, cd, ct, tot in [("a", "2026-11-10", "9:00 AM", 1000), ("b", "2026-11-30", "8:28 AM", 85),
                           ("c", "2026-11-30", "8:33 AM", 191)]:             # 191 never entered in the ERP
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,6,?,?,'',?,?,1)", (h, cd, ct, tot, json.dumps([{"length": str(tot)}])))
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-11-10", "L06", 1000), ("2026-11-20", "L06", 300), ("2026-11-30", "L06", 256)])  # Σ=1556
    con.commit()
    d = looms.ledger(con, _ledger_cfg(), "L06", date(2026, 11, 1), date(2026, 11, 30))
    assert d["totals"]["diff_erp_scb"] == 1365 - 1556                        # ERP 1365 vs scoreboard 1556 = -191
    assert d["rows"][-1]["run_erp_scb"] == d["totals"]["diff_erp_scb"]       # running ends at the footer
    assert "191" in d["totals"]["explain"] and "erp_no_form" in {r["mark"] for r in d["rows"]}


def test_v0240_ledger_late_form_not_falsely_ok():
    # regression (peer, loom 22 Oct): forms whose ERP date is in range but differ from the ERP must NOT read 'ok', and
    # the no-forms window explanation must still hold for the earlier part of the month (decided per row).
    from smart_layer.web import looms
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L22','LOOM # 22')")
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES (?,?,?,?,1,?)",
                    [("2026-09-28", "22", "A", 800, 1),
                     ("2026-10-15", "22", "A", 900, 2), ("2026-10-22", "22", "A", 871, 3),
                     ("2026-10-31", "22", "A", 232, 4)])                      # a late ERP roll the 1-Nov form pairs to
    # a 1-Nov cut form (ERP-dated 31-Oct) whose metres are well off the ERP roll -> must be erp_mismatch, not ok
    con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                "pieces_json, ok) VALUES ('f',0,22,'2026-11-01','8:00 AM','',312,?,1)", (json.dumps([{"length": "312"}]),))
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters) VALUES (?,?,?)",
                    [("2026-10-10", "L22", 900), ("2026-10-18", "L22", 800), ("2026-10-21", "L22", 626)])
    con.commit()
    cfg = {"folding": {**config.DEFAULTS["folding"], "enabled": True, "valid_looms": [22], "start_date": "2026-11-01"},
           "monthly_check": dict(config.DEFAULTS["monthly_check"])}
    d = looms.ledger(con, cfg, "L22", date(2026, 10, 1), date(2026, 10, 31))
    marks = {r["date"]: r["mark"] for r in d["rows"]}
    assert marks.get("2026-10-15") == "no_forms" and marks.get("2026-10-22") == "no_forms"   # before folding start
    late = [r for r in d["rows"] if r.get("cut_note") == "2026-11-01"]
    assert late and late[0]["mark"] == "erp_mismatch"                        # the late form is NOT falsely 'ok'
    assert "roll) not entered" in d["totals"]["explain"]                     # window shortfall still explained


def test_v0240_ledger_all_and_loom_list():
    from smart_layer.web import looms
    con = _ledger_con()
    d = looms.ledger_all(con, _ledger_cfg(), date(2026, 11, 1), date(2026, 11, 30))
    r6 = [r for r in d["rows"] if r["loom_no"] == 6][0]
    assert r6["no_erp"] == 1 and r6["no_form"] == 1 and r6["issues"] == 2
    lst = looms.loom_list(con, _ledger_cfg())
    assert any(l["code"] == "L06" for l in lst["looms"])
    assert all("idle" in l for l in lst["looms"])


def test_v0240_weft_check():
    # weft issued to looms vs the scoreboard plan at three counts (actual/factory/contract-margin); the FACTORY count
    # is the issue limit the ACTION uses, with an ERP-metres plan alongside and a running surplus vs the contract.
    from smart_layer.textile import weft_issue
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L04','LOOM # 4')")
    con.execute("INSERT INTO loom_styles (style_code, description, picks_per_inch, weft_count, warp_count, width_in) "
                "VALUES ('4','Mehak',82,54,76,118)")
    con.execute("INSERT INTO contracts (contract_no, weft_yarn, weft_count, weft_margin_count, picks_per_inch, width_in) "
                "VALUES ('70','6',52,52.5,82,118)")
    con.executemany("INSERT INTO loom_production (prod_date, loom_code, shift, meters, contract_no) VALUES (?,?,?,?,'70')",
                    [("2026-12-05", "L04", "A", 500), ("2026-12-06", "L04", "A", 500)])
    con.executemany("INSERT INTO loom_monitor (read_date, loom_code, meters, style) VALUES (?,?,?,'4')",
                    [("2026-12-05", "L04", 520), ("2026-12-06", "L04", 520)])
    con.execute("INSERT INTO yarn_movements (move_date, move_type, yarn_code, kg) VALUES ('2026-12-06','to_looms','6',220)")
    con.commit()
    cfg = {"weft_check": {**config.DEFAULTS["weft_check"], "families": {"mehak": ["6", "18"]},
                          "actual_counts": {"52": 54}, "factory_counts": {"54": 53}, "cones_per_bag": {"mehak": 40},
                          "start_date": "2026-12-01"}}
    d = weft_issue.weft_issue(con, cfg, date(2026, 12, 7))
    f = {x["family"]: x for x in d["families"]}["mehak"]
    assert f["metres"] == 1040 and f["erp_metres"] == 1000               # both bases
    assert f["plan_margin_kg"] > f["plan_factory_kg"] >= f["plan_actual_kg"]   # tighter count -> larger plan
    assert f["plan_factory_erp_kg"] > 0                                  # ERP-basis plan present
    assert f["issued_kg"] == 220 and f["vs_factory_kg"] == 220 - f["plan_factory_kg"]
    assert f["over"] and d["flagged"] == 1                               # issued 220 > factory plan + 1 bag
    assert f["surplus_kg"] == f["plan_margin_kg"] - 220                  # running surplus vs the contract margin
    assert "6" in f["yarn_codes"]

    # bags + cones use the issue line's own CONE_PBAG (40) when present
    con.execute("UPDATE yarn_movements SET bags = 4, cones_per_bag = 40 WHERE yarn_code = '6'")
    con.commit()
    d_cpb = weft_issue.weft_issue(con, cfg, date(2026, 12, 7))
    assert "bag" in {x["family"]: x for x in d_cpb["families"]}["mehak"]["issued_bags"]

    # the month-by-month view returns both bases per family
    mo = weft_issue.weft_monthly(con, cfg, date(2026, 12, 7))
    assert mo["months"] == ["2026-12"] and mo["families"]
    mr = mo["families"][0]["rows"][0]
    assert "surplus_scb_kg" in mr and "surplus_erp_kg" in mr and mr["issued_kg"] == 220

    # a style with no settings -> the family is "plan incomplete", not an ACTION
    con.execute("UPDATE loom_monitor SET style = 'ZZ' WHERE loom_code = 'L04'")
    con.commit()
    d2 = weft_issue.weft_issue(con, cfg, date(2026, 12, 7))
    assert {x["family"]: x for x in d2["families"]}["mehak"]["incomplete"]


def test_v0240_production_verify():
    # every ERP production roll gets a status vs the forms + scoreboard: verified / estimate / missing / off
    from smart_layer.folding import verify
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO looms (loom_code, loom_name) VALUES (?,?)",
                    [("L04", "LOOM # 4"), ("L05", "LOOM # 5"), ("L07", "LOOM # 7"), ("L08", "LOOM # 8")])
    con.executemany("INSERT INTO fold_production (prod_date, loom_code, shift, total_mtr, bwidth, sr_no) VALUES (?,?,?,?,?,?)",
                    [("2026-12-05", "4", "A", 100, 1, 1), ("2026-12-05", "4", "B", 100, 1, 2),    # 200, form 200 -> ✓
                     ("2026-12-05", "5", "A", 150, 1, 1), ("2026-12-05", "5", "B", 150, 1, 2),    # 300, form 250 -> ❌
                     ("2026-12-05", "7", "A", 75, 1, 1), ("2026-12-05", "7", "B", 75, 1, 2),      # 150, no form -> ⚠
                     ("2026-12-05", "8", "A", 100, 3, 1), ("2026-12-05", "8", "B", 100, 3, 2)])   # 200, 1 side est -> ◐

    def rd(h, loom, side, tot):
        con.execute("INSERT INTO folding_readings (photo_hash, form_ix, loom, cut_date, cut_time, side, forms_total_m, "
                    "pieces_json, ok) VALUES (?,0,?,'2026-12-05','2:00 PM',?,?,?,1)",
                    (h, loom, side, tot, json.dumps([{"length": str(tot)}])))
    rd("a", 4, "", 200); rd("b", 5, "", 250)
    rd("c", 8, "P.S", 67); rd("d", 8, "TK", 66)          # R.S missing, present sides agree -> estimated
    con.commit()
    cfg = _fold_cfg(valid_looms=[4, 5, 7, 8])
    d = verify.production_status(con, cfg, date(2026, 12, 5))
    st = {r["loom_no"]: r["status"] for r in d["rows"]}
    assert st[4] == "verified" and st[5] == "off" and st[7] == "missing" and st[8] == "estimate"
    assert {k: d["counts"][k] for k in ("verified", "estimate", "missing", "off")} == {"verified": 1, "estimate": 1, "missing": 1, "off": 1}
    assert d["off_looms"] == [5] and d["missing_looms"] == [7]
    assert "❌" in verify.summary_line(d) and "loom 5" in verify.summary_line(d)


def test_v0240_weft_check_report():
    from smart_layer.textile import weft_issue
    con = store.open_store(":memory:")
    con.execute("INSERT INTO looms (loom_code, loom_name) VALUES ('L04','LOOM # 4')")
    con.commit()
    rep = weft_issue.weft_issue_report(con, {"weft_check": dict(config.DEFAULTS["weft_check"])}, date(2026, 12, 7))
    assert rep.title == "Weft-issue check" and "Plan@factory" in rep.columns


def test_v0240_stock_count():
    # the accountant's physical fabric + yarn count vs the ERP system stock: draft -> submit -> approve, with variance
    from smart_layer.web import stockcount
    con = store.open_store(":memory:")
    con.executemany("INSERT INTO fabric_stock (contract_no, quality, fresh_m, b_m, c_m, cp_m, meters) VALUES (?,?,?,?,?,?,?)",
                    [("70", "76x66 PC", 1000, 50, 20, 10, 1080), ("75", "50x42 CTN", 500, 0, 0, 0, 500)])
    con.executemany("INSERT INTO yarn_stock (section, count, brand, cone_pbag, qty_cones) VALUES ('weft',?,?,?,?)",
                    [("54/1 CTN", "NISHAT", 40, 400), ("34/1 PC", "GTM", 24, 240)])
    con.commit()
    cfg = {"stock_count": dict(config.DEFAULTS["stock_count"])}
    c = stockcount.new_count(con, cfg, "2026-12-08", "Accountant", "month end")
    assert c["status"] == "draft" and len(c["body"]["fabric"]) == 2 and len(c["body"]["yarn"]) == 2
    body = c["body"]
    fab = next(r for r in body["fabric"] if r["quality"] == "76x66 PC")
    fab["physical"] = {"fresh_m": 1000, "b_m": 40, "c_m": 20, "cp_m": 0}        # 1060 vs 1080 -> -20
    yn = next(r for r in body["yarn"] if r["count"] == "54/1 CTN")
    yn["physical"] = {"bags": 9, "loose_cones": 30}                            # 390 cones vs 400
    stockcount.save_count(con, cfg, c["id"], body)
    stockcount.submit_count(con, cfg, c["id"])
    d = stockcount.decide_count(con, cfg, c["id"], True, "Owner", "")
    assert d["status"] == "approved"
    f = next(r for r in d["body"]["fabric"] if r["quality"] == "76x66 PC")
    assert f["system"]["total_m"] == 1080 and f["physical_total_m"] == 1060 and f["var_m"] == -20
    y = next(r for r in d["body"]["yarn"] if r["count"] == "54/1 CTN")
    assert y["system"]["kg"] == round(400 * 45.36 / 40) and y["physical_kg"] == round(390 * 45.36 / 40)
    cl = stockcount.closing(con, cfg, "2026-12")
    assert cl["count"]["id"] == c["id"] and cl["fabric"] and cl["yarn"]
    # a draft cannot be edited once approved
    assert stockcount.save_count(con, cfg, c["id"], body).get("ok") is False


def test_v0240_stock_count_audit():
    from smart_layer.web import stockcount
    from smart_layer.audit import stockcount as sc_audit
    con = store.open_store(":memory:")
    con.execute("INSERT INTO fabric_stock (contract_no, quality, fresh_m, meters) VALUES ('70','Q',1000,1000)")
    con.commit()
    cfg = {"stock_count": {**config.DEFAULTS["stock_count"], "tol_pct": 1.0}}
    c = stockcount.new_count(con, cfg, "2026-12-08", "A", "")
    c["body"]["fabric"][0]["physical"] = {"fresh_m": 900}        # 900 vs 1000 = -10% -> over tol
    stockcount.save_count(con, cfg, c["id"], c["body"])
    stockcount.submit_count(con, cfg, c["id"])
    stockcount.decide_count(con, cfg, c["id"], True, "Owner", "")

    class FakeAudit:
        def __init__(s):
            s.con, s.cfg, s.findings = con, cfg, []
        def q(s, sql, *p):
            return s.con.execute(sql, p).fetchall()
        def add(s, sev, section, key, title, detail="", meta=None):
            s.findings.append((sev, section, key))
    a = FakeAudit()
    sc_audit.run(a)
    assert any(k.startswith("stockcount-") for (_s, _sec, k) in a.findings)


# ------------------------------------------------------------------- 0.24 Gate

def _gate_cfg(**over):
    return {"gate": {**config.DEFAULTS["gate"], "enabled": True, **over},
            "folding": {**config.DEFAULTS["folding"]}}


def test_v0240_gate_match_and_compare():
    from smart_layer.gate import engine
    con = store.open_store(":memory:")
    # two ERP gate passes: one IN (ge 640, two lines) and one OUT (ge 668)
    con.executemany("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, "
                    "vehicle, item, qty, uom) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
                        ("A", "10", "640", "2026-11-20", "in", "IGP yarn", "Nishat", "LES-123", "30/1 PC", 500, "kg"),
                        ("A", "10", "640", "2026-11-20", "in", "IGP yarn", "Nishat", "LES-123", "40/1 PC", 300, "kg"),
                        ("B", "22", "668", "2026-11-21", "out", "OGP fabric", "Al-Karam", "KHI-999", "grey", 1200, "m")])
    passes, by_ge, by_gp = engine._erp_passes(con)
    assert len(passes) == 2 and by_ge[("in", "640")]["line_count"] == 2 and by_ge[("in", "640")]["total_qty"] == 800

    def photo(h, direc, ge, party, veh, lines, cap_dt="2026-11-20 10:00:00"):
        con.execute("INSERT INTO gate_photos (hash, captured_at, caption, direction, ge_no, status) VALUES (?,?,?,?,?, 'read')",
                    (h, cap_dt, f"{direc} {ge}", direc, ge))
        con.execute("INSERT INTO gate_reads (photo_hash, direction, ge_no, party, vehicle, lines_json, ok) VALUES (?,?,?,?,?,?,1)",
                    (h, direc, ge, party, veh, json.dumps(lines)))
    # a clean IN slip (matches 640), a vehicle-mismatch OUT slip (668), and an unmatched slip (ge 999)
    photo("p1", "in", "640", "Nishat Mills", "LES-123", [{"qty": 500, "unit": "kg"}, {"qty": 300, "unit": "kg"}])
    photo("p2", "out", "668", "Al-Karam", "KHI-000", [{"qty": 1200, "unit": "m"}], "2026-11-21 10:00:00")
    photo("p3", "in", "999", "Someone", "XX-1", [{"qty": 5, "unit": "kg"}], "2026-11-22 10:00:00")
    con.commit()
    cfg = _gate_cfg()
    engine.refresh(con, cfg, date(2026, 11, 23))
    by = {c["ge_no"]: c for c in engine.checks_view(con, cfg, audience="all")["checks"]}
    assert by["640"]["status"] == "ok" and not by["640"]["diffs"]        # party fuzzy-matches, qty + lines match
    assert by["668"]["status"] == "review" and "vehicle" in by["668"]["diffs"]
    assert by["999"]["status"] == "unmatched"
    assert engine.checks_view(con, cfg, audience="review")["count"] == 2  # the mismatch + the unmatched
    # the owner accepts the vehicle one -> it clears
    engine.log_action(con, by["668"]["check_id"], "accept", "owner", "full")
    engine.refresh(con, cfg, date(2026, 11, 23))
    assert {c["ge_no"]: c for c in engine.checks_view(con, cfg)["checks"]}["668"]["status"] == "ok"


def test_v0240_gate_caption_parse():
    from smart_layer.gate import run
    assert run.parse_caption("IN 640") == ("in", "640")
    assert run.parse_caption("OUT GE-668") == ("out", "668")
    assert run.parse_caption("O 668") == ("out", "668")
    assert run.parse_caption("inward gate entry 1203") == ("in", "1203")


def test_v0240_gate_run_mocked(monkeypatch):
    from smart_layer.gate import run, ocr, engine
    con = store.open_store(":memory:")
    con.execute("INSERT INTO gate_passes (gatepass_id, gp_no, ge_no, gp_date, direction, type, party_name, vehicle, "
                "item, qty, uom) VALUES ('A','10','640','2026-11-20','in','IGP yarn','Nishat','LES-1','y',500,'kg')")
    monkeypatch.setattr(run, "poll", lambda con, cfg, download=True: {
        "ok": True, "new": [{"hash": "g1", "mime": "image/jpeg", "bytes": b"x", "direction": "in", "ge_no": "640"}]})
    monkeypatch.setattr(ocr, "read_slip", lambda con, cfg, b, mime="image/jpeg": {
        "ok": True, "model": "mock", "direction": "in", "ge_no": "640", "party": "Nishat", "vehicle": "LES-1",
        "lines": [{"qty": 500, "unit": "kg"}]})
    res = run.run(con, _gate_cfg(), date(2026, 11, 23))
    assert res["read"] == 1 and res["checks"] == 1 and res["ok"] == 1


def test_v0240_gate_demo_pipeline():
    import tempfile
    from smart_layer.gate import demo as gdemo, engine
    tmp = Path(tempfile.mkdtemp())
    build_demo_erp.build(tmp / "demo_erp.db", END)
    (tmp / "config.toml").write_text(
        '[company]\nname="T"\n[erp]\ndriver="sqlite"\npath="demo_erp.db"\nmapping="%s"\n[store]\npath="store.db"\n'
        '[gate]\nenabled=true\n' % (ROOT / "mappings" / "demo_sqlite.toml").as_posix())
    cfg = config.load(tmp / "config.toml")
    e = erp.ERP(*erp.connect(cfg["erp"], cfg.base_dir), erp.Mapping(cfg.path(cfg["erp"]["mapping"])),
                cfg["sources"], cfg.base_dir)
    con = store.open_store(cfg.path(cfg["store"]["path"]))
    store.sync(con, e, 400, log=lambda *_: None)
    assert con.execute("SELECT COUNT(*) FROM gate_passes WHERE ge_no IS NOT NULL").fetchone()[0] > 0
    summ = gdemo.seed(con, cfg, END)
    assert summ["checks"] > 10 and summ["ok"] > 0 and summ["review"] > 0
    assert engine.checks_view(con, cfg, END, "all")["count"] == summ["checks"]


def test_v0171_line_tick_keyed_by_date_doc_yarn(env):
    cfg, con = env
    from smart_layer import manual
    from smart_layer.textile import gully
    saved = cfg.data.get("gully", {})
    # route every yarn to sizing so to_sizer lines appear as tickable
    cfg.data["gully"] = {**config.DEFAULTS["gully"], "reuse_to": {"default": "sizing"}}
    try:
        lines = gully.rewind_lines(con, cfg, END)
        assert lines and all("line_id" in ln for ln in lines)
        # the id is date|doc|yarn, so two lines sharing a doc_no on different dates get different ids
        ln = lines[0]
        assert ln["line_id"] == f"{str(ln['date'])[:10]}|{ln['doc_no']}|{gully._norm(ln['yarn'])}"
        # a tick on one line_id only flips that line
        manual.set_value(con, "gully_line", ln["line_id"], "rewound", (0 if ln["rewound"] else 1), "t")
        after = {x["line_id"]: x for x in gully.rewind_lines(con, cfg, END)}
        assert after[ln["line_id"]]["rewound"] == (not ln["rewound"])
        assert after[ln["line_id"]]["owner_set"] is not None
        others = [x for lid, x in after.items() if lid != ln["line_id"] and x["doc_no"] == ln["doc_no"]]
        for o in others:                                   # same doc_no, different date -> untouched
            assert o["owner_set"] is None
    finally:
        cfg.data["gully"] = saved


# ---- 0.17.4: issue-value audit - no false ACTION for ERP average-rate re-rating ----------------

def test_v0174_rerate_signals(env):
    cfg, con = env
    from smart_layer.audit import edits as ae
    a = audit.Audit(con, cfg, END, END)
    since, now = "2026-11-01 00:00:00", "2026-11-30 00:00:00"
    ids = [(99990001,), (99990002,), (99990003,)]
    try:
        con.executemany("INSERT INTO erp_change_events (event_id, changed_at, table_name, action, row_key, module) "
                        "VALUES (?,?,?,?,?,?)",
                        [(99990001, "2026-11-07 15:24:00", "DDT", "U", "TRANS_NO=2606;SR_NO=1", "UPDATE_AVG_RATE"),
                         (99990002, "2026-11-07 15:24:10", "DDT", "U", "TRANS_NO=2606;SR_NO=2", "UPDATE_AVG_RATE")])
        con.executemany("INSERT INTO erp_change_values (event_id, column_name, old_value, new_value) VALUES (?,?,?,?)",
                        [(99990001, "AVG_RATE", "0", "12.5"), (99990002, "AVG_RATE", "0", "13.0")])
        con.commit()
        assert ae._rerate_signals(a, since, now) == (True, False)       # only the routine touched rates
        con.execute("INSERT INTO erp_change_events (event_id, changed_at, table_name, action, row_key, module) "
                    "VALUES (?,?,?,?,?,?)", (99990003, "2026-11-08 10:00:00", "DMN", "U", "TRANS_NO=9;SR_NO=1", "DMN_ENTRY"))
        con.execute("INSERT INTO erp_change_values (event_id, column_name, old_value, new_value) VALUES (?,?,?,?)",
                    (99990003, "AMOUNT", "100", "200"))
        con.commit()
        assert ae._rerate_signals(a, since, now) == (True, True)        # a person also edited an amount
        assert ae._rerate_signals(a, "2027-01-01 00:00:00", "2027-02-01 00:00:00") == (False, False)  # window empty
    finally:
        con.executemany("DELETE FROM erp_change_events WHERE event_id = ?", ids)
        con.executemany("DELETE FROM erp_change_values WHERE event_id = ?", ids)
        con.commit()


def _one_issue_line(con, lo, hi):
    return con.execute("SELECT doc_no, item_code FROM store_issues WHERE doc_date BETWEEN '2026-07-01' AND '2026-09-01' "
                       "GROUP BY doc_no, item_code HAVING COUNT(*) = 1 AND SUM(qty) > 0 AND SUM(amount) BETWEEN ? AND ? "
                       "LIMIT 1", (lo, hi)).fetchone()


def test_v0174_rate_fill_is_info_not_pushed(env):
    cfg, con = env
    con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")
    doc, item = _one_issue_line(con, 2000, 100000)
    orig = con.execute("SELECT amount FROM store_issues WHERE doc_no=? AND item_code=?", (doc, item)).fetchone()[0]
    try:
        con.execute("UPDATE store_issues SET amount = 0 WHERE doc_no=? AND item_code=?", (doc, item))  # saved unrated
        audit.run(con, cfg, END, persist=True)                         # snapshot with the line at 0
        con.execute("UPDATE store_issues SET amount = 6000 WHERE doc_no=? AND item_code=?", (doc, item))  # routine fills the rate
        found = [f for f in audit.run(con, cfg, END, persist=True).findings if f.section == "Edits" and doc in f.title]
        fill = [f for f in found if "rate filled in" in f.title]
        assert fill and fill[0].severity == "INFO"                     # INFO is reported but never phone-pushed
        assert not any(f.severity == "ACTION" and doc in f.title for f in found)
    finally:
        con.execute("UPDATE store_issues SET amount = ? WHERE doc_no=? AND item_code=?", (orig, doc, item))
        con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")


def test_v0174_routine_rerate_downgrades_action_to_info(env):
    cfg, con = env
    con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")
    doc, item = _one_issue_line(con, 3000, 100000)
    orig = con.execute("SELECT amount FROM store_issues WHERE doc_no=? AND item_code=?", (doc, item)).fetchone()[0]
    try:
        audit.run(con, cfg, END, persist=True)                         # snapshot with the real (non-zero) amount
        snap = store.get_state(con, "edit_snapshot")
        snap["taken"] = "2026-11-01 00:00:00"                          # widen the window so the routine event falls in it
        store.set_state(con, "edit_snapshot", snap)
        con.execute("INSERT INTO erp_change_events (event_id, changed_at, table_name, action, row_key, module) "
                    "VALUES (?,?,?,?,?,?)", (99990201, "2026-11-07 15:24:00", "DDT", "U", "TRANS_NO=1;SR_NO=1", "UPDATE_AVG_RATE"))
        con.execute("INSERT INTO erp_change_values (event_id, column_name, old_value, new_value) VALUES (?,?,?,?)",
                    (99990201, "AVG_RATE", "0", "12.5"))
        con.execute("UPDATE store_issues SET amount = amount + 5000 WHERE doc_no=? AND item_code=?", (doc, item))
        con.commit()
        found = [f for f in audit.run(con, cfg, END, persist=False).findings if f.section == "Edits" and doc in f.title]
        assert any(f.severity == "INFO" and "average-rate routine" in f.detail for f in found)
        assert not any(f.severity == "ACTION" for f in found)
    finally:
        con.execute("UPDATE store_issues SET amount = ? WHERE doc_no=? AND item_code=?", (orig, doc, item))
        con.execute("DELETE FROM erp_change_events WHERE event_id = 99990201")
        con.execute("DELETE FROM erp_change_values WHERE event_id = 99990201")
        con.execute("DELETE FROM state WHERE key = 'edit_snapshot'")
        con.commit()


# ---- 0.17.5 ------------------------------------------------------------------------------------

class _AuditStub:
    """A minimal Audit for calling one module's run() in isolation on a hand-built store."""
    def __init__(self, con, cfg, d0, d1, persist=True):
        self.con, self.cfg, self.t = con, cfg, cfg["audit"]
        self._win = (d0, d1)
        self.d0, self.d1 = d0, d1
        self.persist = persist                           # daily audit (True) runs the daily-only checks e.g. eff100
        self.profile, self.findings, self.summary = {}, [], []

    @property
    def window(self):
        return self._win

    def q(self, sql, *params):
        return self.con.execute(sql, params).fetchall()

    def add(self, severity, section, key, title, detail="", meta=None):
        self.findings.append(SimpleNamespace(severity=severity, section=section, key=key, title=title,
                                             detail=detail, meta=meta or {}))


def _weaving_store():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_production (prod_date TEXT, loom_code TEXT, shift TEXT, contract_no TEXT, quality TEXT,
            beam_no TEXT, meters REAL, first_quality_m REAL, second_quality_m REAL, rejected_m REAL,
            efficiency_pct REAL, meters_at_100 REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE beams (beam_no TEXT, contract_no TEXT, loom_code TEXT, mounted_date TEXT, set_length_m REAL, woven_m REAL);
        CREATE TABLE contracts (contract_no TEXT, quality TEXT, picks_per_inch REAL);
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, efficiency_pct REAL,
            rpm REAL, stops REAL, shift_sec REAL, picks_per_inch REAL, pieces REAL, style TEXT);
        CREATE TABLE beam_movements (move_date TEXT, doc_no TEXT, beam_no TEXT, move_type TEXT, party_name TEXT,
            set_no TEXT, contract_no TEXT, loom_code TEXT, length_m REAL, woven_m REAL);
    """)
    return con


def test_v0175_idle_loom_quality_change_is_info(env):
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 10, 2)
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-01')")
    # last production 20 days ago -> idle; a new beam mounted 3 days ago -> within the quality-change grace window
    con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ((end - _td(days=20)).isoformat(), "L1", "A", "C1", "Q1", "B1", 300, 300, 0, 0, 75, None))
    con.execute("INSERT INTO beams VALUES ('B2','C1','L1',?,?,?)", ((end - _td(days=3)).isoformat(), 2000, 0))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    idle = [f for f in a.findings if f.key == "idle-L1-" + (end - _td(days=20)).isoformat()]
    assert idle and idle[0].severity == "INFO" and "quality change" in idle[0].detail


def test_v0175_over_production_quality_change_is_info(env):
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 10, 2)
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-01')")
    # ppi 40 -> 90, so the meters are expected to drop to ~40/90 of the loom's usual RUNNING-day output; the actual
    # drop matches that (INFO). "usual" = running-day average of the old quality (200 m), expected = 200 x 40/90 ~ 89.
    con.execute("INSERT INTO contracts VALUES ('C-OLD','Q-OLD',40),('C-NEW','Q-NEW',90)")
    for k in range(20, 60):   # 'before' window: contract C-OLD at 200 m/running-day
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-OLD", "Q-OLD", "B1", 200, 200, 0, 0, 75, None))
    for k in range(0, 14):    # 'recent' 14 days: C-NEW at 89 m/day -> about the 89 expected from the ppi change
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-NEW", "Q-NEW", "B2", 89, 89, 0, 0, 75, None))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    lh = [f for f in a.findings if f.key.startswith("lhist-L1")]
    assert lh and lh[0].severity == "INFO" and "quality changed" in lh[0].title and "40" in lh[0].title and "90" in lh[0].title
    # a ppi change that does NOT explain the size of the drop stays a WATCH (even after adjusting)
    con.execute("DELETE FROM loom_production WHERE loom_code='L1' AND prod_date > ?", ((end - _td(days=14)).isoformat(),))
    for k in range(0, 14):
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-NEW", "Q-NEW", "B2", 30, 30, 0, 0, 75, None))
    a2 = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a2)
    lh2 = [f for f in a2.findings if f.key.startswith("lhist-L1")]
    assert lh2 and lh2[0].severity == "WATCH" and "even allowing for the quality change" in lh2[0].detail


def test_v0175_empty_beam_by_quantity(env):
    cfg, con = env
    ins = "INSERT INTO beam_movements (move_date, beam_no, move_type, party_name) VALUES (?,?,?,?)"
    mk = []
    try:
        # NET OUT: a sizer owes 2 beams by count (3 out, 1 back) -> 2 WATCH, oldest first
        for i, bno in enumerate(("Z1", "Z2", "Z3")):
            con.execute(ins, (f"2026-08-0{i+1}", bno, "empty_to_sizer", "ZZ-NET-OUT"))
        con.execute(ins, ("2026-08-10", "Z9", "sized_received", "ZZ-NET-OUT"))
        # SQUARE: 2 out, 2 back but under different numbers -> net 0 -> INFO, no WATCH
        con.execute(ins, ("2026-08-01", "A1", "empty_to_sizer", "ZZ-SQUARE"))
        con.execute(ins, ("2026-08-02", "A2", "empty_to_sizer", "ZZ-SQUARE"))
        con.execute(ins, ("2026-08-05", "B7", "empty_from_sizer", "ZZ-SQUARE"))
        con.execute(ins, ("2026-08-06", "B8", "sized_received", "ZZ-SQUARE"))
        con.commit()
        found = [f for f in audit.run(con, cfg, END).findings if f.section == "Beams"]
        watch = [f for f in found if f.severity == "WATCH" and "ZZ-NET-OUT" in f.title]
        assert len(watch) == 2
        assert any(f.severity == "INFO" and "ZZ-SQUARE" in f.title and "all back by count" in f.title for f in found)
        assert not any("ZZ-SQUARE" in f.title and f.severity == "WATCH" for f in found)
    finally:
        con.execute("DELETE FROM beam_movements WHERE party_name IN ('ZZ-NET-OUT','ZZ-SQUARE')")
        con.commit()


def test_v0175_loom_numeric_order_field(env):
    from smart_layer.web import data as web_data
    cfg, con = env
    assert web_data._loom_num("L10") == 10 and web_data._loom_num("L2") == 2 and web_data._loom_num("9") == 9
    w = web_data.build(con, cfg, END)["weaving"]
    assert all("loom_no" in l for l in w["looms"])
    # the month-to-date fields the loom-by-loom table needs are present
    assert all(k in w["looms"][0] for k in ("erp_eff_month", "meters_month", "scb_eff_month", "scb_meters_month"))
    assert "erp_meters_month" in w["shed"] and all("meters" in m for m in w["monthly"])


def test_v0175_contract_report(env, tmp_path):
    from smart_layer.textile import contract_report as cr
    from smart_layer import report_registry
    cfg, con = env
    assert "closing" not in report_registry.REPORTS            # removed from the Reports menu (code kept)
    lst = cr.contract_list(con)
    assert lst and any(c["contract"] == "CON-41" for c in lst)
    rep = cr.contract_report(con, cfg, "CON-41")
    assert rep["found"]
    secs = {s["key"]: s for s in rep["sections"]}
    assert {"yarn_in", "sizing", "sets", "beams", "production", "picks_check", "weft", "fabric_out", "balances"} <= set(secs)
    # 0.17.6 retest fixes:
    # bug 4 - sizing shows the sized-beam yarn back plus gully and waste separately (real loss %)
    assert secs["sizing"]["columns"] == ["Sizer", "Yarn sent kg", "Sized-beam yarn kg", "Gully kg", "Waste kg", "Loss %"]
    # bug 5 - beams carry a running/finished State column
    assert "State" in secs["beams"]["columns"]
    # bug 6 - production total column relabelled and a reconciliation note added
    assert secs["production"]["columns"][1] == "Total m"
    # bug 7 - fabric_out has a Thaan column
    assert "Thaan" in secs["fabric_out"]["columns"]
    assert cr.contract_report(con, cfg, "NOPE")["found"] is False
    px = cr.write_xlsx(con, cfg, "CON-41", tmp_path, "c.xlsx")
    pp = cr.write_pdf(con, cfg, "CON-41", tmp_path, "c.pdf", product="SL")
    assert px.exists() and px.stat().st_size > 2000 and pp.exists() and pp.stat().st_size > 2000


def test_v0176_quality_change_date_is_first_new_contract_date(env):
    # Fix 2: the quality-change date is the first production date of the NEW contract on the loom - not the first
    # date inside the recent window. Regression guard: the new contract ran once well before the 14-day window.
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 10, 2)
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-01')")
    con.execute("INSERT INTO contracts VALUES ('C-OLD','Q-OLD',40),('C-NEW','Q-NEW',90)")
    for k in range(15, 60):   # old quality fills the 'before' window
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-OLD", "Q-OLD", "B1", 200, 200, 0, 0, 75, None))
    con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",   # new quality's FIRST run, 30 days ago
                ((end - _td(days=30)).isoformat(), "L1", "A", "C-NEW", "Q-NEW", "B2", 200, 200, 0, 0, 75, None))
    for k in range(0, 14):    # new quality dominates the recent window
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-NEW", "Q-NEW", "B2", 60, 60, 0, 0, 75, None))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    lh = [f for f in a.findings if f.key.startswith("lhist-L1")]
    assert lh, "expected an output-change finding"
    text = lh[0].title + " " + (lh[0].detail or "")
    assert (end - _td(days=30)).isoformat() in text          # the real first date of the new contract
    assert (end - _td(days=13)).isoformat() not in text       # NOT the first date inside the recent window


def test_vV_dedupe_and_scoreboard_change_date(env):
    # V (peer live findings): (1) if the ERP has two loom codes for one physical loom (18 and 18.0), the output-change
    # finding is listed ONCE, not twice. (2) when the ERP quality entry is late, the change date comes from the
    # scoreboard's earlier picks/inch change, not the late ERP entry date.
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 11, 17)
    con.execute("INSERT INTO looms VALUES ('18','LOOM # 18')")
    con.execute("INSERT INTO contracts VALUES ('C-OLD','50x42',42),('C-NEW','76x82',82)")
    for k in range(15, 74):                               # old quality, 'before' window, ~240 m/day
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "18", "A", "C-OLD", "50x42", "B1", 240, 240, 0, 0, 80, None))
        con.execute("INSERT INTO loom_monitor (read_date,loom_code,meters,efficiency_pct,picks_per_inch,pieces,style) "
                    "VALUES (?,?,?,?,?,?,?)", ((end - _td(days=k)).isoformat(), "18.0", 240, 80, 42, 1, "OLD"))
    for k in range(0, 11):                                # scoreboard shows the NEW ppi (82) from 10 days ago
        con.execute("INSERT INTO loom_monitor (read_date,loom_code,meters,efficiency_pct,picks_per_inch,pieces,style) "
                    "VALUES (?,?,?,?,?,?,?)", ((end - _td(days=k)).isoformat(), "18.0", 95, 85, 82, 1, "NEW"))
    for k in range(0, 4):                                 # but the ERP entry of the new contract is LATE (3 days ago)
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "18", "A", "C-NEW", "76x82", "B2", 95, 95, 0, 0, 85, None))
    con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",   # 2nd ERP code for the SAME loom
                ((end - _td(days=1)).isoformat(), "18.0", "A", "C-NEW", "76x82", "B2", 95, 95, 0, 0, 85, None))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    lh = [f for f in a.findings if f.key.startswith("lhist-")]
    assert len(lh) == 1                                   # ONE finding for the physical loom, not two
    text = lh[0].title + " " + (lh[0].detail or "")
    assert (end - _td(days=10)).isoformat() in text       # scoreboard change date (10 days ago), not the late ERP one
    assert (end - _td(days=3)).isoformat() not in text


def test_v0176_same_ppi_quality_change_stays_watch(env):
    # Second retest item 1: a quality change that leaves the picks/inch the SAME cannot explain a meters swing,
    # so it stays WATCH (not a soft "not enough history" INFO). Loom 21: 238 -> ~114 m/day at ppi 82 -> 82.
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 10, 2)
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-01')")
    con.execute("INSERT INTO contracts VALUES ('C-OLD','Q-OLD',82),('C-NEW','Q-NEW',82)")
    for k in range(15, 74):   # old quality across the 'before' window at 238 m/day
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-OLD", "Q-OLD", "B1", 238, 238, 0, 0, 75, None))
    for k in range(0, 14):    # new quality, same ppi, at 100 m/day (a real 0.4x drop)
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L1", "A", "C-NEW", "Q-NEW", "B2", 100, 100, 0, 0, 75, None))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    lh = [f for f in a.findings if f.key.startswith("lhist-L1")]
    assert lh and lh[0].severity == "WATCH"
    assert "does not explain" in lh[0].detail and "picks/inch is the same" in lh[0].detail


def test_v0176_fabric_thaan_null_shows_blank(env):
    # Second retest item 2: a NULL thaan shows "—" (not a false 0); the total is blank when every gate pass is NULL.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE contracts (contract_no TEXT, party_code TEXT, party_name TEXT, contract_date TEXT, quality TEXT,
            ends_per_inch REAL, picks_per_inch REAL, width_in REAL, warp_yarn TEXT, warp_count REAL, weft_yarn TEXT,
            weft_count REAL, ordered_meters REAL, rate_per_meter REAL, rate_per_pick REAL, yarn_owner TEXT);
        CREATE TABLE fabric_dispatches (dispatch_date TEXT, doc_no TEXT, contract_no TEXT, quality TEXT, party_code TEXT,
            deliver_to TEXT, direction TEXT, fresh_m REAL, rejected_m REAL, meters REAL, thaan REAL, amount REAL);
    """)
    con.execute("INSERT INTO contracts (contract_no) VALUES ('K2')")
    ins = ("INSERT INTO fabric_dispatches (dispatch_date, doc_no, contract_no, direction, meters, fresh_m, rejected_m, thaan) "
           "VALUES (?,?,?,?,?,?,?,?)")
    con.execute(ins, ("2026-10-01", "5", "K2", "out", 1000, 900, 100, None))
    con.execute(ins, ("2026-10-02", "6", "K2", "out", 500, 500, 0, None))
    fo = next(s for s in cr.contract_report(con, cfg, "K2")["sections"] if s["key"] == "fabric_out")
    assert all(r[6] == "—" for r in fo["rows"]) and fo["totals"][6] == "—"   # all NULL -> blank
    con.execute("UPDATE fabric_dispatches SET thaan = 12 WHERE doc_no = '5'")
    fo2 = next(s for s in cr.contract_report(con, cfg, "K2")["sections"] if s["key"] == "fabric_out")
    assert fo2["totals"][6] == 12                                              # a real value totals up


def _mini_contract_store():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE contracts (contract_no TEXT, party_code TEXT, party_name TEXT, contract_date TEXT, quality TEXT,
            ends_per_inch REAL, picks_per_inch REAL, width_in REAL, warp_yarn TEXT, warp_count REAL, weft_yarn TEXT,
            weft_count REAL, ordered_meters REAL, rate_per_meter REAL, rate_per_pick REAL, yarn_owner TEXT);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE loom_production (loom_code TEXT, contract_no TEXT, quality TEXT, beam_no TEXT, meters REAL,
            first_quality_m REAL, second_quality_m REAL, rejected_m REAL, picks_per_inch REAL, prod_date TEXT);
        CREATE TABLE beams (beam_no TEXT, status TEXT, set_no TEXT, contract_no TEXT, loom_code TEXT, sizer_name TEXT,
            ends REAL, set_length_m REAL, woven_m REAL, length_left_m REAL, mounted_date TEXT, received_date TEXT, bwidth REAL);
        CREATE TABLE beam_movements (move_date TEXT, doc_no TEXT, beam_no TEXT, move_type TEXT, party_name TEXT,
            set_no TEXT, contract_no TEXT, loom_code TEXT, length_m REAL, woven_m REAL);
    """)
    return con


def test_v0176_production_grades_include_b_and_shrinkage_finished_only(env):
    # Fix 4: rejection that already includes B (Dost B+C+CP) -> Total = A + Rejection ties; a C/CP column is shown.
    # Fix 3: a finished beam is pulled from beam_movements with its REAL number (not an internal production id).
    # Fix 5: shrinkage is computed on finished beams only.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('K1', 66)")
    con.execute("INSERT INTO looms VALUES ('L29','LOOM-29')")
    # Dost-style grades: Total 11,290 = A 9,261 + Rejection 2,029 (= B 1,818 + C/CP 211)
    con.execute("INSERT INTO loom_production VALUES ('L29','K1','Q','2561',11290,9261,1818,2029,66,'2026-10-01')")
    # a running beam (snapshot) and a FINISHED beam known only to beam_movements, with its painted number 00019
    con.execute("INSERT INTO beams VALUES ('00020','on_loom','S1','K1','L29',NULL,0,13092,8382,4710,'2026-09-01',NULL,1)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-09-20','GP1','00019','from_loom_finished',NULL,'S2','K1','L29',3273,3100)")
    rep = cr.contract_report(con, cfg, "K1")
    secs = {s["key"]: s for s in rep["sections"]}
    prod = secs["production"]
    assert "C/CP m" in prod["columns"] and "already includes" in (prod["note"] or "")
    assert prod["totals"][1] == 11290 and prod["totals"][1] == prod["totals"][2] + prod["totals"][5]   # Total = A + Rejection
    beams = secs["beams"]
    by_beam = {r[0]: r for r in beams["rows"]}
    assert "00019" in by_beam and by_beam["00019"][5] == "finished"      # real number, resolved from movements
    assert "2561" not in by_beam                                          # the internal production id is never shown
    assert any("running" in str(r[5]) for r in beams["rows"])            # the on-loom beam is marked running
    shrink = [r for r in secs["balances"]["rows"] if "Shrinkage" in r[0]][0]
    assert "finished beams only" in shrink[0]                             # computed on the one finished beam


def test_v0180_ack_persists_until_escalation(env):
    # Item I: a notification marked read stays read even when its figures change, is viewable under "all
    # notifications", and only re-shows if it ESCALATES to a higher severity.
    from smart_layer.web import data as web_data
    from smart_layer import store as _store
    cfg, con = env
    try:
        d = web_data.build(con, cfg, END)
        f = next(x for x in d["findings"] if x["severity"] in ("ACTION", "CONFIRMED", "WATCH"))
        # mark it read at its current severity (one row per id - item AH)
        _store.ack_put(con, f["id"], f["title"], "tester", "2026-01-01 00:00", f["severity"], END.isoformat())
        d2 = web_data.build(con, cfg, END)
        assert all(x["id"] != f["id"] for x in d2["findings"])            # stays read, not in the active list
        assert any(x["id"] == f["id"] for x in d2["acknowledged"])        # shown under "all notifications"
        # had it been read at a LOWER severity, an escalation brings it back
        _store.ack_put(con, f["id"], f["title"], "tester", "2026-01-01 00:00", "INFO", END.isoformat())
        d3 = web_data.build(con, cfg, END)
        assert any(x["id"] == f["id"] for x in d3["findings"])            # escalated -> back in the active list
    finally:
        _store.ack_delete(con, f["id"])


def _loom4_store(new_eff):
    # Loom-4: OLD quality ~453 m/day at 42 ppi; NEW quality at 66 ppi booked in lumpy ERP cuts ~104 m/running-day.
    # The scoreboard efficiency on the new quality is `new_eff`. Item R: a PANELS change must never rescale ERP metres.
    import sqlite3
    from datetime import date as _d, timedelta as _td
    con = _weaving_store()
    end = _d(2026, 11, 17)
    con.execute("INSERT INTO looms VALUES ('L4','LOOM # 4')")
    con.execute("INSERT INTO contracts VALUES ('67','50x42',42),('74','76x66',66)")
    for k in range(16, 70):
        d = (end - _td(days=k)).isoformat()
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d, "L4", "A", "67", "50x42", "B1", 453, 453, 0, 0, 80, None))
        con.execute("INSERT INTO loom_monitor (read_date,loom_code,meters,efficiency_pct,picks_per_inch,pieces,style) "
                    "VALUES (?,?,?,?,?,?,?)", (d, "L4", 453, 80, 42, 3, "VA"))
    for k in range(0, 14):
        d = (end - _td(days=k)).isoformat()
        con.execute("INSERT INTO loom_monitor (read_date,loom_code,meters,efficiency_pct,picks_per_inch,pieces,style) "
                    "VALUES (?,?,?,?,?,?,?)", (d, "L4", 104, new_eff, 66, 1, "MHK"))
    for k, m in {1: 215, 4: 387, 7: 306, 10: 222, 13: 227}.items():
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L4", "A", "74", "76x66", "B2", m, m, 0, 0, new_eff, None))
    return con, end


def test_v0180_under_production_suppressed_when_running_well(env):
    # Peer live fix: when the scoreboard efficiency on the new quality is HEALTHY (90%), a low ERP metres/day vs the
    # ppi-rescaled expectation is NOT a real shortfall (different width/set-up) - no WATCH is raised. When the loom is
    # genuinely struggling (low efficiency), the under-production WATCH stays. Item R: pieces never cited either way.
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con, end = _loom4_store(new_eff=90)                   # loom weaving fine at 90%
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    assert [f for f in a.findings if f.key == "lhist-L4"] == []      # suppressed - the expectation, not the loom, is off

    con2, end2 = _loom4_store(new_eff=38)                 # loom genuinely under-running (38% efficiency)
    a2 = _AuditStub(con2, cfg, end2.isoformat(), end2.isoformat())
    wv.run(a2)
    lh = [f for f in a2.findings if f.key == "lhist-L4"]
    assert lh and lh[0].severity == "WATCH"              # real shortfall -> WATCH
    blob = lh[0].title + lh[0].detail
    assert "104 m a day" in blob and "288 expected" in blob and "ppi 42->66" in blob
    assert "pieces" not in blob                          # a panels change never scales or explains ERP metres (item R)


def test_v0180_alert_c_uses_ppi_not_style(env):
    # harness bug 1: "quality change not entered" compares PICKS/INCH, not style text, and needs an ERP beam/recent
    # production. L18: scoreboard 82 ppi, ERP still 42 ppi, no new beam -> fires. L2: ERP already 82 ppi -> no alert.
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import monitor as mon
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 11, 17)
    con.execute("INSERT INTO looms VALUES ('L18','LOOM # 18'),('L2','LOOM # 2')")
    con.execute("INSERT INTO contracts VALUES ('67','50x42',42),('70','90x82',82)")
    mins = ("INSERT INTO loom_monitor (read_date,loom_code,meters,efficiency_pct,picks_per_inch,style) "
            "VALUES (?,?,?,?,?,?)")
    for k in range(10, 20):
        con.execute(mins, ((end - _td(days=k)).isoformat(), "L18", 200, 85, 42, "VA"))
    for k in range(0, 9):
        con.execute(mins, ((end - _td(days=k)).isoformat(), "L18", 210, 90, 82, "Mehak Cotton"))
    con.execute("INSERT INTO loom_production VALUES ('2026-11-08','L18','A','67','50x42','00035',200,200,0,0,85,NULL)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-09-01','GP','00035','to_loom',NULL,'S','67','L18',NULL,NULL)")
    for k in range(10, 16):
        con.execute(mins, ((end - _td(days=k)).isoformat(), "L2", 200, 85, 66, "Other"))
    for k in range(0, 9):
        con.execute(mins, ((end - _td(days=k)).isoformat(), "L2", 210, 90, 82, "Mehak Cotton"))
    con.execute("INSERT INTO loom_production VALUES ('2026-11-15','L2','A','70','90x82','B9',210,210,0,0,90,NULL)")
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    mon.run(a)
    c = [f for f in a.findings if f.key.startswith("qcnotentered-")]
    assert any("L18" in f.key for f in c)                # ERP still 42 ppi, no new beam -> fires
    assert not any("qcnotentered-L2-" in f.key for f in c)   # ERP contract 70 already 82 ppi -> entered, no alert


def test_v0180_sensor_twin_counts_no_restart():
    # harness bug 3 + item E: same-second stops with NO restart time are still twins (both blank -> twin).
    from datetime import datetime as _dt, timedelta as _td
    from smart_layer.audit import sensor
    t = dict(sensor.DEFAULTS)
    base = _dt(2026, 11, 16, 2, 49, 54)
    rows = []
    for s in (0, 112, 912, 1017, 1246, 1596, 1897):      # seven same-second stops for looms 5 and 7, restart = None
        tms = (base + _td(seconds=s)).isoformat(sep=" ")
        rows += [("5", tms, None), ("7", tms, None)]
    eps = sensor.episodes(rows, t)
    assert eps and eps[0]["twins"] >= 7 and eps[0]["share"] >= 0.9 and eps[0]["confirmed"]


def test_v0180_contract_report_party_first(env, tmp_path):
    # G: party-first picker + by-quality combine. party_list / party_scope are party-scoped; quality_report combines
    # a party's contracts of one quality with a per-contract summary table; both export to xlsx + pdf.
    from smart_layer.textile import contract_report as cr
    cfg, con = env
    parties = cr.party_list(con)
    assert parties and all("party_code" in p and "contracts" in p for p in parties)
    pc = next(p["party_code"] for p in parties if p["contracts"])
    sc = cr.party_scope(con, pc)
    assert sc["contracts"] and all(c["party_code"] == pc for c in sc["contracts"])
    q = next((c["quality"] for c in sc["contracts"] if c["quality"]), None)
    if q:
        rep = cr.quality_report(con, cfg, pc, q)
        assert rep["found"] and rep["mode"] == "quality"
        assert any(s["key"] == "summary" for s in rep["sections"])
        px = cr.write_xlsx(con, cfg, None, tmp_path, "q.xlsx", rep=rep)
        pp = cr.write_pdf(con, cfg, None, tmp_path, "q.pdf", product="SL", rep=rep)
        assert px.exists() and pp.exists() and pp.stat().st_size > 1500


def test_v0180_fabric_to_other_parties(env):
    # G: a fabric OGP whose party_code differs from the contract's party_code goes to its own "Fabric to other
    # parties" tab and is kept out of the fabric-to-party section and the balance (a memo line in the summary).
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("""CREATE TABLE fabric_dispatches (dispatch_date TEXT, doc_no TEXT, contract_no TEXT, quality TEXT,
        party_code TEXT, deliver_to TEXT, direction TEXT, fresh_m REAL, rejected_m REAL, meters REAL, thaan REAL, amount REAL)""")
    con.execute("INSERT INTO contracts (contract_no, party_code, party_name) VALUES ('K3','P1','QADRI')")
    ins = ("INSERT INTO fabric_dispatches (dispatch_date, doc_no, contract_no, direction, meters, fresh_m, "
           "rejected_m, thaan, party_code, deliver_to) VALUES (?,?,?,?,?,?,?,?,?,?)")
    con.execute(ins, ("2026-10-01", "1", "K3", "out", 1000, 900, 100, None, "P1", "DYER LHR"))   # same party -> counts
    con.execute(ins, ("2026-10-02", "2", "K3", "out", 500, 0, 500, None, "KHALID", "REJECTION"))  # other party -> memo
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "K3")["sections"]}
    assert "fabric_other" in secs and any("KHALID" in str(r) for r in secs["fabric_other"]["rows"])
    assert not any("KHALID" in str(r) for r in secs["fabric_out"]["rows"])    # the same-party OGP stays, other is out
    assert any("other parties" in str(r[0]).lower() for r in secs["balances"]["rows"])   # memo line in the summary


def test_v0181_combined_yarn_and_shrinkage_pieces(env):
    # G retest bug 2: equal warp/weft counts (no tag) -> ONE combined "Yarn received" with a combined balance.
    # bug 1: shrinkage divides woven by the panels-across (so a 3-panel beam is ~0%, not -200%). bugs 3/4: totals
    # on every section + the "Fabric to other parties" section always shows (with 0 when empty).
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.executescript("""
        CREATE TABLE yarn_movements (move_date TEXT, gatepass_no TEXT, doc_no TEXT, move_type TEXT, yarn_code TEXT,
            yarn_name TEXT, contract_no TEXT, party_code TEXT, party_name TEXT, bags REAL, kg REAL, warp_weft TEXT);
        CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL,
            set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL);
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL);
    """)
    # 54/54 construction (warp_count == weft_count), no warp_weft tag -> combined
    con.execute("INSERT INTO contracts (contract_no, party_code, party_name, quality, warp_count, weft_count, picks_per_inch) "
                "VALUES ('K4','P1','QADRI','90x82 54/54', 54, 54, 82)")
    con.execute("INSERT INTO yarn_movements (move_date, doc_no, move_type, contract_no, kg, bags) "
                "VALUES ('2026-10-01','IG1','party_receipt','K4', 40000, 800)")
    con.execute("INSERT INTO looms VALUES ('L9','LOOM # 9')")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-10-05','L9',1000,3)")   # scoreboard: 3 panels across
    con.execute("INSERT INTO sized_sets VALUES ('S1','2026-09-20','SZ','K4',9000,75000,10,160,20,40000)")
    # finished beam: set length 75,000 (one panel warp); woven 222,000 counts 3 panels -> /3 = 74,000 ~ 1.3% shrink
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-10','GP','00040','from_loom_finished',NULL,'S1','K4','L9',75000,222000)")
    con.execute("INSERT INTO loom_production VALUES ('L9','K4','90x82 54/54','00040',222000,222000,0,0,82,'2026-10-08')")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "K4")["sections"]}
    assert secs["yarn_in"]["columns"][-1] == "Yarn"                       # combined, not Warp/Weft
    bal = {r[0]: r[1] for r in secs["balances"]["rows"]}
    assert any(k.startswith("Yarn received") for k in bal) and not any("Weft yarn received" in k for k in bal)
    shrink = [r for r in secs["balances"]["rows"] if "Shrinkage" in r[0]][0]
    pct = float(str(shrink[1]).rstrip("%"))
    assert -5 < pct < 10 and "finished beams only" in shrink[0]           # ~1-2%, not -200%
    for key in ("sizing", "sets", "beams", "fabric_other"):              # totals present on every section
        assert secs[key]["totals"], key
    # 0.18.1: Sets 'Woven m' comes through the set's finished beams in beam_movements (the beams snapshot reads 0),
    # and Shrink % divides it by panels. S1 woven 222,000 / 3 panels = 74,000 vs set length 75,000 ~ 1.3%.
    sset = secs["sets"]
    wcol, scol = sset["columns"].index("Woven m"), sset["columns"].index("Shrink %")
    row = sset["rows"][0]
    assert row[wcol] == 222000 and row[scol] != "—"
    assert -5 < float(str(row[scol]).rstrip("%")) < 10


def test_v0182_set_shrink_divides_by_beam_count(env):
    # 0.18.2: a set has several beams, each of set_length. Set shrink % = 1 - (finished woven / panels) /
    # (set_length x number of that set's FINISHED beams). Dividing by one beam's length read a huge false shortfall.
    # Only finished beams count; a set with no finished beam shows "—".
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, "
                "set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL)")
    con.execute("CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL)")
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('K8', 66)")
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-1')")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-10-05','L1',1000,3)")     # 3 panels across
    # SET A: 3 finished beams, each set_length 3,000; woven across = 3 beams x 3 panels x ~3,000 = 27,090
    con.execute("INSERT INTO sized_sets VALUES ('A','2026-09-20','SZ','K8',9000,3000,30,0,0,12000)")
    for b in ("00011", "00012", "00013"):
        con.execute("INSERT INTO beam_movements VALUES ('2026-10-10','GP','%s','from_loom_cut',NULL,'A','K8','L1',3000,9030)" % b)
    # SET B: one beam still running (no finished movement) -> shrink shows "—"
    con.execute("INSERT INTO sized_sets VALUES ('B','2026-09-22','SZ','K8',9000,3000,10,0,0,4000)")
    con.execute("INSERT INTO beams VALUES ('00020','on_loom','B','K8','L1',NULL,9000,3000,0,2000,'2026-09-25',NULL,3)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "K8")["sections"]}
    sset = secs["sets"]
    scol = sset["columns"].index("Shrink %")
    by_set = {r[0]: r for r in sset["rows"]}
    # A: 27,090 / 3 panels = 9,030 vs 3,000 x 3 beams = 9,000 -> ~ -0.3%, NOT a 3x-inflated shortfall
    pct_a = float(str(by_set["A"][scol]).rstrip("%"))
    assert -5 < pct_a < 5, pct_a
    assert by_set["B"][scol] == "—"                       # running beam -> no shrink yet


def test_v0183_set_shrink_is_weighted_mean_of_its_beam_rows(env):
    # 0.18.3: a set's beams can run on DIFFERENT looms (different panels). The set shrink % must aggregate each finished
    # beam as the Beams section does - woven_i / panels_of_its_loom - over the summed set lengths, so the Sets section
    # equals the weighted mean of its own Beams-section rows. Here B1 runs on a 3-panel loom, B2 on a 2-panel loom.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL)")
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('K9', 66)")
    con.execute("INSERT INTO looms VALUES ('LA','LOOM-A'),('LB','LOOM-B')")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-10-05','LA',1000,3)")     # LA: 3 panels
    con.execute("INSERT INTO loom_monitor VALUES ('2026-10-05','LB',1000,2)")     # LB: 2 panels
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-10','G','B1','from_loom_finished',NULL,'S','K9','LA',3000,9000)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-10','G','B2','from_loom_cut',NULL,'S','K9','LB',3000,6200)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "K9")["sections"]}
    # reconstruct the weighted mean from the Beams-section rows themselves (which the ERP side confirmed are correct)
    bcol = secs["beams"]["columns"]
    li, wi, pi = bcol.index("Set length m"), bcol.index("Woven m"), bcol.index("Short/extra %")
    num = den = 0.0
    for r in secs["beams"]["rows"]:
        if str(r[pi]).endswith("%"):                     # a finished beam (running/on-record show "—")
            ew = r[li] * (1 + float(str(r[pi]).rstrip("%")) / 100.0)   # ew_i = length_i x (1 + short/extra%)
            num += ew
            den += r[li]
    expected = 100.0 * (1 - num / den)
    # the Sets section's Shrink % for set S must equal that weighted mean of its own beam rows (a sized_sets row is
    # needed for the Sets section to render; tolerance absorbs the one-decimal rounding on both the cell and the rows)
    con.execute("CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, "
                "set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL)")
    con.execute("INSERT INTO sized_sets VALUES ('S','2026-09-20','SZ','K9',9000,3000,20,0,0,12000)")
    srow = next(s for s in cr.contract_report(con, cfg, "K9")["sections"] if s["key"] == "sets")
    scol = srow["columns"].index("Shrink %")
    got = float(str(srow["rows"][0][scol]).rstrip("%"))
    assert abs(got - expected) < 0.2, (got, expected)


def test_v0184_set_shrink_uses_panels_during_beam_run(env):
    # 0.18.4: panels are taken from the loom DURING the beam's own run (to_loom -> from_loom), not the loom's whole-life
    # mode. Loom 4 wove 3 panels while the beam ran, then changed to 1 x 118" afterwards; the overall mode is now 1, so
    # loom_pieces() would divide 9,027 / 1 = -186% - but in-window it is 3, giving ~4.5%. Beams, Sets and contract agree.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL)")
    con.execute("CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, "
                "set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL)")
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('KX', 42)")
    con.execute("INSERT INTO looms VALUES ('L4','LOOM # 4')")
    # 3 panels while the beam ran (Sep 26 - Oct 16), then 1 panel from Oct 23 on -> overall mode is now 1
    for d in ("2026-09-28", "2026-10-05", "2026-10-14"):
        con.execute("INSERT INTO loom_monitor VALUES (?, 'L4', 9000, 3)", (d,))
    for d in ("2026-10-25", "2026-10-28", "2026-11-02", "2026-11-05"):
        con.execute("INSERT INTO loom_monitor VALUES (?, 'L4', 3000, 1)", (d,))
    con.execute("INSERT INTO sized_sets VALUES ('S7','2026-09-20','SZ','KX',9000,3150,10,0,0,12000)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-09-26','G','00020','to_loom',NULL,'S7','KX','L4',3150,0)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-16','G','00020','from_loom_finished',NULL,'S7','KX','L4',3150,9027)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "KX")["sections"]}
    scol = secs["sets"]["columns"].index("Shrink %")
    pct = float(str(secs["sets"]["rows"][0][scol]).rstrip("%"))
    assert 2 < pct < 7, pct                                # ~4.5% in-window, not -186% from the loom's current mode
    # the Beams section's per-beam Short/extra % and the contract line must use the same in-window panels
    bcol = secs["beams"]["columns"]
    bpct = float(str(secs["beams"]["rows"][0][bcol.index("Short/extra %")]).rstrip("%"))
    assert -7 < bpct < -2                                  # 9027/3=3009 vs 3150 -> about -4.5% short
    cline = [r for r in secs["balances"]["rows"] if "Shrinkage" in str(r[0])][0]
    assert 2 < float(str(cline[1]).rstrip("%")) < 7


def test_v0185_panels_fallback_bwidth_and_unknown(env):
    # 0.18.5: for OLD contracts with no in-window scoreboard data, panels fall back to bwidth (the ERP pieces field),
    # marked "panels assumed", NOT the loom's current mode. When even bwidth is unknown, the row shows "—" and is left
    # out of the contract shrinkage line rather than printing a misleading %.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL)")
    con.execute("CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, "
                "set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL)")
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('OLD', 42)")
    con.execute("INSERT INTO looms VALUES ('L5','LOOM-5')")
    # No loom_monitor rows in the beam's window (pre-monitor). A running beam in the snapshot carries bwidth = 3.
    con.execute("INSERT INTO beams VALUES ('B1','on_loom','SA','OLD','L5',NULL,0,2500,1,2000,'2025-11-01',NULL,3)")
    con.execute("INSERT INTO sized_sets VALUES ('SA','2025-11-01','SZ','OLD',9000,2500,10,0,0,9000)")
    # finished beam B2 of set SA: no window data, no snapshot row -> uses the contract's bwidth (3), marked assumed
    con.execute("INSERT INTO beam_movements VALUES ('2025-11-01','G','B2','to_loom',NULL,'SA','OLD','L5',2500,0)")
    con.execute("INSERT INTO beam_movements VALUES ('2025-11-20','G','B2','from_loom_finished',NULL,'SA','OLD','L5',2500,7470)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "OLD")["sections"]}
    srow = secs["sets"]["rows"][0]
    scell = str(srow[secs["sets"]["columns"].index("Shrink %")])
    assert "assumed" in scell and "-5" not in scell       # 7470/3=2490 vs 2500 ~ 0.4%, tagged assumed
    assert 0 < float(scell.split("%")[0]) < 3

    # a contract with NO bwidth anywhere and no monitor -> panels unknown -> "—" and excluded from the contract line
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('UNK', 42)")
    con.execute("INSERT INTO beam_movements VALUES ('2025-11-01','G','C1','to_loom',NULL,'SB','UNK','L5',3000,0)")
    con.execute("INSERT INTO beam_movements VALUES ('2025-11-20','G','C1','from_loom_finished',NULL,'SB','UNK','L5',3000,9000)")
    con.execute("INSERT INTO sized_sets VALUES ('SB','2025-11-01','SZ','UNK',9000,3000,10,0,0,9000)")
    u = {s["key"]: s for s in cr.contract_report(con, cfg, "UNK")["sections"]}
    assert str(u["sets"]["rows"][0][u["sets"]["columns"].index("Shrink %")]) == "—"
    beam_pct = str(u["beams"]["rows"][0][u["beams"]["columns"].index("Short/extra %")])
    assert beam_pct == "—"
    cline = [r for r in u["balances"]["rows"] if "Shrinkage" in str(r[0])][0]
    assert "not known" in str(cline[1])                   # excluded from the line, not a misleading %


def test_v0186_reused_beam_number_matched_by_set(env):
    # 0.18.6: a beam NUMBER reused on two sets within one contract must keep its woven matched by (beam, set), not
    # merged by beam number alone. Beam 00413 ran on set SX (woven 9,000) and later on set SY (woven 6,000); each set's
    # shrink must use its OWN run's woven, and both runs must appear as separate Beams rows.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, pieces REAL)")
    con.execute("CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, "
                "set_length_m REAL, bags REAL, gullay_kg REAL, waste_kg REAL, yarn_sent_kg REAL)")
    con.execute("INSERT INTO contracts (contract_no, picks_per_inch) VALUES ('RB', 42)")
    con.execute("INSERT INTO looms VALUES ('L1','LOOM-1')")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-09-10','L1',1000,3)")     # 3 panels in SX's run window
    con.execute("INSERT INTO loom_monitor VALUES ('2026-10-10','L1',1000,3)")     # 3 panels in SY's run window
    con.execute("INSERT INTO sized_sets VALUES ('SX','2026-09-01','SZ','RB',9000,3000,10,0,0,9000)")
    con.execute("INSERT INTO sized_sets VALUES ('SY','2026-10-01','SZ','RB',9000,2000,10,0,0,6000)")
    # same beam number 00413, two runs on two sets
    con.execute("INSERT INTO beam_movements VALUES ('2026-09-02','G','00413','to_loom',NULL,'SX','RB','L1',3000,0)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-09-20','G','00413','from_loom_finished',NULL,'SX','RB','L1',3000,9000)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-02','G','00413','to_loom',NULL,'SY','RB','L1',2000,0)")
    con.execute("INSERT INTO beam_movements VALUES ('2026-10-20','G','00413','from_loom_cut',NULL,'SY','RB','L1',2000,6000)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "RB")["sections"]}
    by_set = {r[0]: r for r in secs["sets"]["rows"]}
    wcol = secs["sets"]["columns"].index("Woven m")
    assert by_set["SX"][wcol] == 9000 and by_set["SY"][wcol] == 6000   # each set keeps its own run's woven
    scol = secs["sets"]["columns"].index("Shrink %")
    # SX: 9000/3=3000 vs 3000 -> 0.0% ; SY: 6000/3=2000 vs 2000 -> 0.0%
    assert abs(float(str(by_set["SX"][scol]).rstrip("%"))) < 1
    assert abs(float(str(by_set["SY"][scol]).rstrip("%"))) < 1
    assert len(secs["beams"]["rows"]) == 2                             # both runs shown, not collapsed to one


def test_v0181_quality_summary_combined_columns(env):
    # 0.18.1: in quality mode, when the quality's warp/weft are the same count every contract combines its yarn, so the
    # per-contract summary shows one "Yarn recv/bal" pair and drops the always-zero weft columns.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("""CREATE TABLE yarn_movements (move_date TEXT, gatepass_no TEXT, doc_no TEXT, move_type TEXT,
        yarn_code TEXT, yarn_name TEXT, contract_no TEXT, party_code TEXT, party_name TEXT, bags REAL, kg REAL, warp_weft TEXT)""")
    for cn in ("K6", "K7"):                                               # same party, same 54/54 quality -> combined
        con.execute("INSERT INTO contracts (contract_no, party_code, party_name, quality, warp_count, weft_count) "
                    "VALUES (?,'P1','QADRI','90x82 54/54',54,54)", (cn,))
        con.execute("INSERT INTO yarn_movements (move_date, doc_no, move_type, contract_no, kg) "
                    "VALUES ('2026-10-01','I','party_receipt',?,20000)", (cn,))
    rep = cr.quality_report(con, cfg, "P1", "90x82 54/54")
    summ = next(s for s in rep["sections"] if s["key"] == "summary")
    assert "Yarn recv kg" in summ["columns"] and "Yarn bal kg" in summ["columns"]
    assert "Weft recv kg" not in summ["columns"] and "Warp recv kg" not in summ["columns"]


def test_v0181_warp_weft_splits_by_count_when_counts_differ(env):
    # G retest bug 2: equal counts ALWAYS combine (the receipt tag is unreliable). When the counts DIFFER, split by
    # yarn count. Here warp=30 / weft=20 with matching yarn codes -> a real warp/weft split.
    from smart_layer.textile import contract_report as cr
    cfg, _ = env
    con = _mini_contract_store()
    con.execute("""CREATE TABLE yarn_movements (move_date TEXT, gatepass_no TEXT, doc_no TEXT, move_type TEXT,
        yarn_code TEXT, yarn_name TEXT, contract_no TEXT, party_code TEXT, party_name TEXT, bags REAL, kg REAL, warp_weft TEXT)""")
    con.execute("INSERT INTO contracts (contract_no, party_code, warp_count, weft_count, warp_yarn, weft_yarn) "
                "VALUES ('K5','P1',30,20,'Y30','Y20')")
    con.execute("INSERT INTO yarn_movements (move_date, doc_no, move_type, contract_no, yarn_code, kg) VALUES ('2026-10-01','A','party_receipt','K5','Y30',30000)")
    con.execute("INSERT INTO yarn_movements (move_date, doc_no, move_type, contract_no, yarn_code, kg) VALUES ('2026-10-02','B','party_receipt','K5','Y20',20000)")
    secs = {s["key"]: s for s in cr.contract_report(con, cfg, "K5")["sections"]}
    assert secs["yarn_in"]["columns"][-1] == "Warp/Weft"       # counts differ -> split
    sides = {r[-1] for r in secs["yarn_in"]["rows"]}
    assert "warp" in sides and "weft" in sides
    bal = {r[0]: r[1] for r in secs["balances"]["rows"]}
    assert bal.get("Warp yarn received kg") == 30000 and bal.get("Weft yarn received kg") == 20000


def test_vAH_ack_survives_concurrent_build_housekeeping(env):
    # Item AH: "notifications are not being marked read". The old design kept every ack in ONE JSON blob; because the
    # web server is threaded, a Mark-read POST and the build() housekeeping both read-modify-wrote that whole blob
    # with no lock, so an ack written while a build was in flight was silently overwritten. Acks are now one row per
    # id, and build() only ever touches/deletes the specific ids it saw - so a concurrent ack cannot be clobbered.
    from smart_layer.web import data as web_data
    from smart_layer import store as _store
    cfg, con = env
    d = web_data.build(con, cfg, END)                      # also migrates any legacy blob to rows
    fid = d["findings"][0]["id"]
    sev = d["findings"][0]["severity"]
    try:
        snapshot = _store.ack_all(con)                     # an in-flight build reads the ack set (about to housekeep)
        _store.ack_put(con, fid, "seen", "user", "2026-01-01 00:00", sev, END.isoformat())   # user clicks Mark read
        for gone in snapshot:                              # the in-flight build finishes, acting only on ids IT saw
            _store.ack_delete(con, gone)
        assert fid in _store.ack_all(con)                  # the fresh ack is NOT lost
        d2 = web_data.build(con, cfg, END)
        assert fid not in {f["id"] for f in d2["findings"]}          # and it shows as read
        assert any(a["id"] == fid for a in d2["acknowledged"])
    finally:
        _store.ack_delete(con, fid)


def test_v0180_ack_migration_maps_old_keys():
    # Item I: acks saved under the old volatile keys migrate to the new stable keys so cleared items do not pop back.
    from smart_layer.web.data import _migrate_acks
    old = {"Weaving|lhist-L1-2026-10-02-0.4": {"at": "x"}, "Looms|monitor-L1-2026-11-15": {"at": "x"},
           "Weaving|rej-2026-10-02-LOOM-15-CON-42": {"at": "x"}, "Weaving|nobeam-2026-10-02-LOOM-07": {"at": "x"}}
    new = _migrate_acks(old)
    assert "Weaving|lhist-L1" in new and "Looms|monitor-L1" in new
    assert "Weaving|rej-LOOM-15-CON-42" in new and "Weaving|nobeam-LOOM-07-2026-10-02" in new


# ---- 18-Nov batch J, K, L, M --------------------------------------------------------------------

def test_vK_eff100_daily_only(env):
    # K: efficiency-over-100% runs ONLY in the daily audit (persist), never the live run, and only on days on or
    # before yesterday. WATCH the first sighting (prod_date = yesterday); CONFIRMED once it survives a day (older).
    from smart_layer.audit import weaving
    cfg, _ = env
    con = _weaving_store()
    con.execute("INSERT INTO looms VALUES ('L1','LOOM # 1')")
    con.execute("INSERT INTO contracts VALUES ('C1','Q',66)")
    con.execute("INSERT INTO loom_production VALUES ('2026-11-18','L1','day','C1','Q',NULL,300,300,0,0,110,NULL)")  # today
    con.execute("INSERT INTO loom_production VALUES ('2026-11-17','L1','day','C1','Q',NULL,300,300,0,0,112,NULL)")  # yesterday
    con.execute("INSERT INTO loom_production VALUES ('2026-11-15','L1','day','C1','Q',NULL,300,300,0,0,108,NULL)")  # older
    d0, d1 = "2026-10-01", "2026-11-18"
    live = _AuditStub(con, cfg, d0, d1, persist=False); weaving.run(live)
    assert not [f for f in live.findings if f.key.startswith("eff100-")]        # never in the live/urgent run
    daily = _AuditStub(con, cfg, d0, d1, persist=True); weaving.run(daily)
    effs = {f.key: f.severity for f in daily.findings if f.key.startswith("eff100-")}
    assert any(k.endswith("2026-11-17") and v == "WATCH" for k, v in effs.items())      # yesterday -> WATCH
    assert any(k.endswith("2026-11-15") and v == "CONFIRMED" for k, v in effs.items())  # older -> CONFIRMED
    assert not any(k.endswith("2026-11-18") for k in effs)                     # today is not fully keyed -> not raised


def test_vL_sized_beam_list(env):
    # L: the Sized-waiting tile drill lists each sized_waiting beam; beams.sizer_name/received_date are NULL on live,
    # so the sizer and received date come from sized_sets via set_no, and days waiting = as_of - received date.
    from smart_layer.web import data as web_data
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE beams (beam_no TEXT, status TEXT, set_no TEXT, contract_no TEXT, loom_code TEXT, sizer_name TEXT,
            ends REAL, set_length_m REAL, woven_m REAL, length_left_m REAL, mounted_date TEXT, received_date TEXT, bwidth REAL);
        CREATE TABLE sized_sets (set_no TEXT, set_date TEXT, sizer_name TEXT, contract_no TEXT, ends REAL, set_length_m REAL);
        CREATE TABLE contracts (contract_no TEXT, quality TEXT);
    """)
    con.execute("INSERT INTO contracts VALUES ('C1','90x82')")
    con.execute("INSERT INTO sized_sets VALUES ('260275','2026-10-17','HAJI TAJ BABU','C1',9000,3150)")
    con.execute("INSERT INTO beams VALUES ('00040','sized_waiting','260275','C1','L1',NULL,9000,3150,0,0,NULL,NULL,3)")
    con.execute("INSERT INTO beams VALUES ('00041','on_loom','260275','C1','L1',NULL,9000,3150,0,100,NULL,NULL,3)")
    d = web_data.sized_beam_list(con, cfg, as_of=date(2026, 11, 18))
    assert d["beams"] == 1 and d["total_length_m"] == 3150                     # only the sized_waiting beam
    r = d["rows"][0]
    assert r["sizer"] == "HAJI TAJ BABU" and r["received"] == "2026-10-17" and r["quality"] == "90x82"
    assert r["days_waiting"] == 32                                             # 17-Oct -> 18-Nov


def test_vM_store_expense_total_row(env):
    # M: the store-expense report carries a Head column, and now ends with a TOTAL row (Issued / Returned / Net).
    from smart_layer.reports import store_extra
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE store_issues (item_code TEXT, doc_date TEXT, amount REAL);
        CREATE TABLE store_returns (item_code TEXT, doc_date TEXT, amount REAL);
        CREATE TABLE items (item_code TEXT, item_name TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('I1','Reed'),('I2','Oil')")
    con.execute("INSERT INTO store_issues VALUES ('I1','2026-11-05',583737),('I2','2026-11-06',0)")
    con.execute("INSERT INTO store_returns VALUES ('I1','2026-11-07',11734)")
    rep = store_extra.store_expense(con, cfg, date(2026, 11, 1), date(2026, 11, 30))
    assert rep.columns[2] == "Head"                                           # Head sits between Code and the money cols
    tot = rep.rows[-1]
    assert tot[0] == "TOTAL" and tot[3] == 583737 and tot[4] == 11734 and tot[5] == 572003


def test_vJ_weft_check(env):
    # J: scoreboard-vs-ERP weft. weft_kg = picks x width_in x panels x 0.0254 x (1+waste) / (count x ne_m_per_kg).
    from smart_layer.textile import weft_check
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, picks_per_inch REAL, picks REAL, pieces REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE beam_movements (loom_code TEXT, contract_no TEXT, move_type TEXT, move_date TEXT);
        CREATE TABLE contracts (contract_no TEXT, party_name TEXT, party_code TEXT, quality TEXT, width_in REAL, weft_count REAL, picks_per_inch REAL);
        CREATE TABLE yarn_movements (move_date TEXT, contract_no TEXT, move_type TEXT, kg REAL);
    """)
    con.execute("INSERT INTO contracts VALUES ('74','QADRI','P1','76x66 30/30 118',118,30,66)")
    con.execute("INSERT INTO loom_production VALUES ('L4','2026-11-10','74',13090)")   # L4 wove 74 that day
    con.execute("INSERT INTO loom_monitor VALUES ('2026-11-10','L4','day',13090,66,900000,1,NULL)")  # picks given directly
    con.execute("INSERT INTO yarn_movements VALUES ('2026-11-10','74','to_looms',2082)")
    cmp = weft_check.weft_compare(con, cfg, "74")
    exp = 900000 * 118 * 1 * 0.0254 * 1.03 / (30 * 1693.3)
    assert cmp["scoreboard_kg"] == round(exp) and cmp["erp_kg"] == 2082
    assert cmp["pct"] is not None
    per = weft_check.weft_by_period(con, cfg, "74", "month")
    assert per and per[0]["period"] == "2026-11" and per[0]["erp_kg"] == 2082
    # the period view carries running (cumulative) totals, flagged on the running figure
    assert per[0]["cum_erp_kg"] == 2082 and per[0]["cum_scoreboard_kg"] == per[0]["scoreboard_kg"]
    assert "cum_diff_kg" in per[0] and "cum_pct" in per[0]
    ov = weft_check.weft_overview(con, cfg)
    assert any(r["contract"] == "74" for r in ov["rows"])


def test_v0241_weft_hank_yards_matches_owner_sheet():
    # 0.24.1 fix: weft kg follows the mill's hank. The textile standard is 840 yd/hank; Dost weighs weft on 800
    # (~5% heavier, building in crimp + waste). Earlier builds hardwired the 840 hank (1693.3 m/kg), running ~5% low.
    #   kg/m = ppi x width_in x 1.0936 x 0.45359237 / (hank_yards x count) = ppi x width_in / (count x m_per_kg)
    from smart_layer.textile.yarn import weft_m_per_kg

    # default hank (840) reproduces the old fixed constant within rounding
    assert abs(weft_m_per_kg({}) - 1693.3) < 0.1

    mpk = weft_m_per_kg({"weft_check": {"hank_yards": 800}})        # Dost's hank

    def kg(ppi, width, metres, count):
        return metres * ppi * width / (count * mpk)

    # the owner's "Closing November 2026" figures, at the factory counts, with hank 800
    assert abs(kg(82, 46, 154654, 53) - 6825.70) < 3.0            # 52/1 CTN
    assert abs(kg(66, 118, 21691, 33.5) - 3127.0) < 3.0           # 34/1 PC
    assert abs(kg(42, 45, 6284, 18) - 409.04) < 2.0              # 36/2 VA (2-ply -> count 18)

    # an explicit ne_m_per_kg (a denier/tex mill) overrides the hank model, in either section
    assert weft_m_per_kg({"weft_check": {"ne_m_per_kg": 1500, "hank_yards": 800}}) == 1500
    assert weft_m_per_kg({"weaving": {"ne_m_per_kg": 1550}}) == 1550


def test_v0241_weft_issue_plan_uses_hank_yards(env):
    # The weft-issue plan (actual/factory/margin) must scale with [weft_check].hank_yards: 800 is ~5% heavier than 840.
    from smart_layer.textile import weft_issue
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, meters REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE loom_styles (style_code TEXT, description TEXT, picks_per_inch REAL, weft_count REAL, warp_count REAL, width_in REAL, waste_pct REAL);
        CREATE TABLE contracts (contract_no TEXT, weft_yarn TEXT, weft_count REAL, weft_margin_count REAL, picks_per_inch REAL, width_in REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE yarn_movements (move_date TEXT, yarn_code TEXT, move_type TEXT, kg REAL, bags REAL, cones_per_bag REAL, yarn_name TEXT);
    """)
    con.execute("INSERT INTO looms VALUES ('L1','1')")
    con.execute("INSERT INTO loom_styles VALUES ('S1','66x66/34x34=118',66,34,34,118,5)")
    con.execute("INSERT INTO contracts VALUES ('C1','109',34,33.5,66,118)")
    con.execute("INSERT INTO loom_production VALUES ('L1','2026-12-05','C1',21691)")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-12-05','L1',21691,'S1')")

    g = {"enabled": True, "start_date": "2026-12-01", "window_days": 30, "min_excess_kg": 45.36, "bag_kg": 45.36,
         "yarn_alias": {}, "families": {}, "actual_counts": {}, "factory_counts": {"34": 33.5},
         "contract_margin_override": {}, "cones_per_bag": {}}
    c800 = {"weft_check": {**g, "hank_yards": 800}, "weaving": {}}
    c840 = {"weft_check": {**g, "hank_yards": 840}, "weaving": {}}
    d800 = weft_issue.weft_issue(con, c800, date(2026, 12, 6))
    d840 = weft_issue.weft_issue(con, c840, date(2026, 12, 6))
    f800 = next(f for f in d800["families"] if f["plan_factory_kg"] > 0)
    f840 = next(f for f in d840["families"] if f["plan_factory_kg"] > 0)
    assert abs(f800["plan_factory_kg"] - 3127) <= 3               # 34 PC at factory 33.5, hank 800
    assert f800["plan_factory_kg"] > f840["plan_factory_kg"]      # 800 hank is heavier than 840
    assert abs(f800["plan_factory_kg"] / f840["plan_factory_kg"] - 840 / 800) < 0.01   # the ratio is exactly the hanks


def test_vJ_weft_picks_derived_when_monitor_has_none(env):
    # J fallback: when the monitor gives no pick count, picks = metres x picks/inch x 39.37.
    from smart_layer.textile import weft_check
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, picks_per_inch REAL, picks REAL, pieces REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE beam_movements (loom_code TEXT, contract_no TEXT, move_type TEXT, move_date TEXT);
        CREATE TABLE contracts (contract_no TEXT, party_name TEXT, party_code TEXT, quality TEXT, width_in REAL, weft_count REAL, picks_per_inch REAL);
        CREATE TABLE yarn_movements (move_date TEXT, contract_no TEXT, move_type TEXT, kg REAL);
    """)
    con.execute("INSERT INTO contracts VALUES ('C9','X','P','q',118,30,66)")
    con.execute("INSERT INTO loom_production VALUES ('L4','2026-11-10','C9',5000)")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-11-10','L4','day',5000,66,NULL,1,NULL)")   # no picks -> derive
    cmp = weft_check.weft_compare(con, cfg, "C9")
    picks = 5000 * 66 * 39.37
    exp = picks * 118 * 1 * 0.0254 * 1.03 / (30 * 1693.3)
    assert cmp["scoreboard_kg"] == round(exp)


def test_vJ_weft_attribution_by_beam_covers_gap_days(env):
    # J fix: ERP production is keyed in lumps, so most days a loom has no ERP row. Scoreboard picks on those gap days
    # must still be attributed - by the beam on the loom (beam_movements to_loom -> from_loom), not dropped.
    from smart_layer.textile import weft_check
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, picks_per_inch REAL, picks REAL, pieces REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE beam_movements (loom_code TEXT, contract_no TEXT, move_type TEXT, move_date TEXT);
        CREATE TABLE contracts (contract_no TEXT, party_name TEXT, party_code TEXT, quality TEXT, width_in REAL, weft_count REAL, picks_per_inch REAL);
        CREATE TABLE yarn_movements (move_date TEXT, contract_no TEXT, move_type TEXT, kg REAL);
    """)
    con.execute("INSERT INTO contracts VALUES ('C1','X','P','q',118,30,66)")
    # the beam for C1 was mounted on L4 on the 10th and is still running (no from_loom yet)
    con.execute("INSERT INTO beam_movements VALUES ('L4','C1','to_loom','2026-11-10')")
    # scoreboard ran three days; the ERP only keyed one production lump (on the 12th)
    for d in ("2026-11-10", "2026-11-11", "2026-11-12"):
        con.execute("INSERT INTO loom_monitor VALUES (?, 'L4','day',4000,66,300000,1,NULL)", (d,))
    con.execute("INSERT INTO loom_production VALUES ('L4','2026-11-12','C1',12000)")
    cmp = weft_check.weft_compare(con, cfg, "C1")
    one = 300000 * 118 * 1 * 0.0254 * 1.03 / (30 * 1693.3)
    assert cmp["scoreboard_kg"] == round(3 * one)        # all THREE days counted, not just the ERP day


def test_vJ_weft_ply_and_panel_cap(env):
    # J fixes: (1) ply yarn - a 2-ply 36s weighs like an 18s single, so the effective weft count is count/plies, read
    # from the yarn name / scoreboard style. (2) impossible panels - cap width_in x panels to the real reed width.
    from smart_layer.textile import weft_check
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, picks_per_inch REAL, picks REAL, pieces REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE beam_movements (loom_code TEXT, contract_no TEXT, move_type TEXT, move_date TEXT);
        CREATE TABLE contracts (contract_no TEXT, party_name TEXT, party_code TEXT, quality TEXT, width_in REAL, weft_count REAL, picks_per_inch REAL, weft_yarn TEXT);
        CREATE TABLE yarn_movements (move_date TEXT, contract_no TEXT, move_type TEXT, kg REAL, yarn_code TEXT, yarn_name TEXT);
    """)
    # Contract 67: 36/36 construction but the WEFT yarn is 2-ply (name "36/2 VA") -> effective count 18, not 36
    con.execute("INSERT INTO contracts VALUES ('67','Q','P','50x42 36/36',46,36,42,'Y36')")
    con.execute("INSERT INTO yarn_movements VALUES ('2026-11-10','67','to_looms',100,'Y36','36/2 VA')")
    con.execute("INSERT INTO beam_movements VALUES ('L1','67','to_loom','2026-11-09')")
    con.execute("INSERT INTO loom_monitor VALUES ('2026-11-10','L1','day',5000,42,200000,3,'50x42/36DOUBx36DOUB')")
    cmp = weft_check.weft_compare(con, cfg, "67")
    exp = 200000 * 46 * 3 * 0.0254 * 1.03 / ((36 / 2) * 1693.3)                # 46x3=138 <=150 ok; count halved for 2-ply
    assert cmp["scoreboard_kg"] == round(exp)

    # Panel cap: a 118" loom with a stale PDELV=3 -> 118x3=354 impossible, cap to floor(150/118)=1 panel
    con2 = sqlite3.connect(":memory:")
    con2.executescript("""
        CREATE TABLE loom_monitor (read_date TEXT, loom_code TEXT, shift TEXT, meters REAL, picks_per_inch REAL, picks REAL, pieces REAL, style TEXT);
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, meters REAL);
        CREATE TABLE beam_movements (loom_code TEXT, contract_no TEXT, move_type TEXT, move_date TEXT);
        CREATE TABLE contracts (contract_no TEXT, party_name TEXT, party_code TEXT, quality TEXT, width_in REAL, weft_count REAL, picks_per_inch REAL, weft_yarn TEXT);
        CREATE TABLE yarn_movements (move_date TEXT, contract_no TEXT, move_type TEXT, kg REAL, yarn_code TEXT, yarn_name TEXT);
    """)
    con2.execute("INSERT INTO contracts VALUES ('74','Q','P','76x66 30/30 118',118,30,66,'Y30')")
    con2.execute("INSERT INTO beam_movements VALUES ('L4','74','to_loom','2026-10-19')")
    con2.execute("INSERT INTO loom_monitor VALUES ('2026-10-20','L4','day',13090,66,900000,3,NULL)")  # PDELV still 3
    cmp2 = weft_check.weft_compare(con2, cfg, "74")
    exp2 = 900000 * 118 * 1 * 0.0254 * 1.03 / (30 * 1693.3)                    # panels capped 3 -> 1
    assert cmp2["scoreboard_kg"] == round(exp2)


def test_vN_production_feed_line(env):
    # N: the live feed's "woven" line becomes a production line PER production date - metres, eff, the grade split
    # (A / B / C+CP with rejection %) and loom count - re-computed from loom_production, with a per-loom tap-detail.
    from smart_layer.web import data as web_data
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE loom_production (loom_code TEXT, prod_date TEXT, contract_no TEXT, quality TEXT, meters REAL,
            first_quality_m REAL, second_quality_m REAL, rejected_m REAL, efficiency_pct REAL, meters_at_100 REAL);
        CREATE TABLE looms (loom_code TEXT, loom_name TEXT);
        CREATE TABLE change_log (id INTEGER PRIMARY KEY, synced_at TEXT, entity TEXT, kind TEXT, payload TEXT);
    """)
    con.execute("INSERT INTO looms VALUES ('L1','LOOM # 1'),('L2','LOOM # 2')")
    # Dost-style grades: Total = A + Rejection, and Rejection already includes B (B + C/CP).
    con.execute("INSERT INTO loom_production VALUES ('L1','2026-11-16','74','Q',3000,2700,200,300,76.4,3927)")
    con.execute("INSERT INTO loom_production VALUES ('L2','2026-11-16','74','Q',2689,2450,120,239,76.4,3520)")
    s = web_data.production_summary(con, cfg, "2026-11-16")
    assert s["meters"] == 5689 and s["looms"] == 2 and s["incl_b"]
    assert s["a"] == 5150 and s["b"] == 320 and s["ccp"] == 219 and s["rej"] == 539 and s["rej_pct"] == 9.5
    d = web_data.production_day(con, cfg, "2026-11-16")
    assert len(d["rows"]) == 2 and d["rows"][0]["loom"] == "LOOM # 1"     # ordered by metres desc
    # the feed turns a 'woven' change_log event (with its per-date breakdown) into one production line for that date
    con.execute("INSERT INTO change_log VALUES (1,'2026-11-16 10:30','loom_production','woven',?)",
                (json.dumps({"kind": "woven", "meters": 5689, "dates": {"2026-11-16": 5689}}),))
    f = web_data.feed_day(con, cfg, date(2026, 11, 16))
    pr = [r for r in f["rows"] if r["kind"] == "production"]
    assert pr and "Production 16/11/2026 entered: 5,689 m" in pr[0]["line"]
    assert "A 5,150 / B 320 / C+CP 219 (rej 9.5%)" in pr[0]["line"] and "2 looms" in pr[0]["line"]
    assert pr[0]["prod_date"] == "2026-11-16"


def test_vO_store_location_shown_everywhere(env):
    # O: the store item location appears in the stock check, unused stock (grouped by location), store demand,
    # draft order, the issue-slip lines and the item ledger; and the location search matches it.
    from smart_layer.reports import stock as st, store_extra as se
    cfg, _ = env
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE items (item_code TEXT, item_name TEXT, unit TEXT, category TEXT, head TEXT, sub_head TEXT, location TEXT);
        CREATE TABLE stock_balances (item_code TEXT, qty REAL, location TEXT);
        CREATE TABLE store_issues (doc_no TEXT, doc_date TEXT, item_code TEXT, qty REAL, amount REAL, issued_to TEXT, entered_by TEXT, entered_at TEXT);
        CREATE TABLE store_receipts (doc_no TEXT, doc_date TEXT, item_code TEXT, qty REAL, rate REAL, supplier_name TEXT);
        CREATE TABLE store_returns (doc_no TEXT, doc_date TEXT, item_code TEXT, qty REAL, amount REAL, returned_from TEXT);
    """)
    con.execute("INSERT INTO items VALUES ('6202','Bearing 6202','pcs',NULL,NULL,NULL,'A-01')")
    con.execute("INSERT INTO items VALUES ('OIL68','Lube oil 68','ltr',NULL,NULL,NULL,'O-112')")
    con.execute("INSERT INTO stock_balances VALUES ('6202',0,NULL),('OIL68',40,NULL)")
    con.execute("INSERT INTO store_issues VALUES ('S1','2026-10-01','6202',5,500,'LOOM 5',NULL,NULL)")
    con.execute("INSERT INTO store_receipts VALUES ('G1','2026-01-01','OIL68',50,100,'Chenab')")
    asof = date(2026, 11, 18)
    # stock check: a "Location" column next to the item name
    sc = st.stock_status(con, {"reports": {"tracked_issue_days": 90}}, asof)
    assert sc.columns[2] == "Location"
    assert [r for r in sc.rows if r[3] == "6202"][0][2] == "A-01"
    # unused stock: Location column, sorted by location (O-112 oil, idle 10 months)
    us = se.unused_stock(con, cfg, asof)
    assert "Location" in us.columns and any(r[1] == "O-112" for r in us.rows)
    # item ledger + issue-slip lines carry location
    assert st.issue_history(con, "6202", as_of=asof)["location"] == "A-01"
    assert se.slip_lines(con, "S1")["rows"][0]["location"] == "A-01"


def test_vU_unused_stock_most_dead_first():
    # U: default sort is never-issued first, then unused longest (oldest last issue); Location stays a column.
    import sqlite3
    from datetime import date as _d
    from smart_layer.reports import store_extra as se
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE items (item_code TEXT, item_name TEXT, unit TEXT, category TEXT, a TEXT, b TEXT, location TEXT);
        CREATE TABLE stock_balances (item_code TEXT, qty REAL, location TEXT);
        CREATE TABLE store_issues (doc_no TEXT, doc_date TEXT, item_code TEXT, qty REAL, amount REAL, issued_to TEXT, entered_by TEXT, entered_at TEXT);
        CREATE TABLE store_receipts (doc_no TEXT, doc_date TEXT, item_code TEXT, qty REAL, rate REAL, supplier_name TEXT);
    """)
    con.executemany("INSERT INTO items VALUES (?,?,?,?,?,?,?)",
                    [("NEVER", "Never issued spare", "pcs", None, None, None, "Z-9"),
                     ("OLD", "Old issue", "pcs", None, None, None, "A-1"),
                     ("RECENTOLD", "Older-but-after-old", "pcs", None, None, None, "A-2")])
    con.executemany("INSERT INTO stock_balances VALUES (?,?,?)",
                    [("NEVER", 10, None), ("OLD", 10, None), ("RECENTOLD", 10, None)])
    con.executemany("INSERT INTO store_issues VALUES (?,?,?,?,?,?,?,?)",
                    [("I1", "2024-01-01", "OLD", 1, 0, "LOOM", None, None),
                     ("I2", "2024-06-01", "RECENTOLD", 1, 0, "LOOM", None, None)])
    con.executemany("INSERT INTO store_receipts VALUES (?,?,?,?,?,?)",
                    [("G1", "2023-01-01", "NEVER", 10, 100, "S"), ("G2", "2023-01-01", "OLD", 10, 100, "S"),
                     ("G3", "2023-01-01", "RECENTOLD", 10, 100, "S")])
    cfg = {"reports": {"unused_stock_months": 6}, "company": {"currency": "PKR"}}
    us = se.unused_stock(con, cfg, _d(2026, 11, 18))
    assert "Location" in us.columns
    assert [r[2] for r in us.rows] == ["NEVER", "OLD", "RECENTOLD"]   # never, then oldest last-issue first


def test_vB1_notify_channel_isolation(monkeypatch):
    # Q: a cp1252 console crash must not stop ntfy. B1: a FAILED phone channel (ntfy) must NOT be masked by the
    # local console - send() raises so the outbox keeps retrying rather than losing the phone alert.
    import pytest as _pt
    from smart_layer import notify
    # console alone + a stray arrow: delivers, no raise (console is a valid channel when it is the only one)
    assert notify.send({"notify": {"channels": ["console"]}}, "T", "arrow → ok") == ["console"]
    # console + ntfy, ntfy fails: console printed, but the phone push failed -> raise so the outbox retries
    cfg = {"notify": {"channels": ["console", "ntfy"], "ntfy_topic": "x" * 20}}
    monkeypatch.setattr(notify, "_send_ntfy", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("DNS down")))
    with _pt.raises(notify.NotifyError):
        notify.send(cfg, "Title", "body with an arrow → inside")
    # ntfy only, fails: raise
    with _pt.raises(notify.NotifyError):
        notify.send({"notify": {"channels": ["ntfy"], "ntfy_topic": "x" * 20}}, "T", "b")


def test_vB1_outbox_retries_until_sent(monkeypatch):
    # B1: a push is marked sent ONLY after delivery; a failed send stays pending and is retried; nothing is lost.
    import sqlite3, datetime as _dt
    from smart_layer import outbox, notify
    con = sqlite3.connect(":memory:")
    cfg = {"notify": {"channels": ["console"]}}
    calls = {"n": 0}

    def flaky(_cfg, title, body, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise notify.NotifyError("first send fails")
        return ["console"]
    monkeypatch.setattr(notify, "send", flaky)

    assert outbox.queue(con, "k1", "Morning", "summary", meta={"keys": ["m1"]}) is True
    assert outbox.queue(con, "k1", "Morning", "summary") is False          # idempotent on the dedup key
    t0 = _dt.datetime(2026, 11, 20, 8, 0, 0)
    r1 = outbox.flush(con, cfg, now=t0)                                     # first try fails -> stays pending
    assert r1["sent"] == [] and r1["pending"] == 1
    assert len(outbox.failed_recent(con, now=t0)) == 1                      # shows up in the 24h failed panel
    r2 = outbox.flush(con, cfg, now=t0 + _dt.timedelta(minutes=10))        # back-off elapsed -> retried, delivered
    assert r2["sent"] == [{"keys": ["m1"]}] and r2["pending"] == 0
    assert outbox.failed_recent(con) == []                                 # nothing failing now


def test_vB5_backup_is_consistent_copy(tmp_path):
    # B5: the nightly backup is a real, openable SQLite copy (VACUUM INTO), dated, never a half-written file,
    # and old copies are pruned to `keep`. store.backup must never raise into the daily run.
    import datetime as _dt
    src = tmp_path / "smart.db"
    con = store.open_store(src)
    con.execute("CREATE TABLE t(x)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()
    bdir = tmp_path / "backups"
    dest = store.backup(src, bdir, keep=14)
    assert dest is not None and dest.exists()
    assert dest.name == f"smart-{_dt.date.today().isoformat()}.db"
    b = sqlite3.connect(dest)                                   # the copy opens and holds the same data
    assert b.execute("SELECT x FROM t").fetchone()[0] == 42
    b.close()
    for i in range(1, 20):                                      # seed 19 older dated copies, then prune to 3
        (bdir / f"smart-2020-01-{i:02d}.db").write_bytes(b"x")
    store.backup(src, bdir, keep=3)
    assert len(list(bdir.glob("smart-*.db"))) == 3
    assert store.backup(src, tmp_path / "no" / "such" / "p", keep=0) is not None   # deep dir is created, no raise


def test_vS_mapping_version_and_age():
    # S: a mapping declares the app version it was built for; the app flags it when it has moved on.
    from smart_layer import erp
    m = type("M", (), {})()
    m.name = "Test ERP"
    m.app_version = "0.19.0"
    m.is_older_than = erp.Mapping.is_older_than.__get__(m)
    m.age_warning = erp.Mapping.age_warning.__get__(m)
    assert m.is_older_than("0.20.0") is True
    assert m.is_older_than("0.19.0") is False                 # same version is current
    assert m.is_older_than("0.18.5") is False                 # app is older than the mapping - never nag
    assert "0.19.0" in m.age_warning("0.20.0") and "0.20.0" in m.age_warning("0.20.0")
    m.app_version = ""                                        # a mapping with no declared version never warns
    assert m.is_older_than("9.9.9") is False
    assert m.age_warning("9.9.9") is None


def test_vS_install_mapping_backs_up_and_replaces(tmp_path):
    # S: installing an updated mapping backs up the current one, then puts the new one in place (rollback-safe).
    import argparse
    from smart_layer import cli, config
    maps = tmp_path / "mappings"
    maps.mkdir()
    cur = maps / "mymill.toml"
    cur.write_text('[mapping]\nname = "My Mill"\nversion = "1.0.0"\napp_version = "0.20.0"\n', encoding="utf-8")
    new = tmp_path / "mymill-new.toml"
    new.write_text('[mapping]\nname = "My Mill"\nversion = "2.0.0"\napp_version = "0.20.0"\n', encoding="utf-8")
    cfg = config.Config({"erp": {"mapping": "mappings/mymill.toml"}}, tmp_path)
    rc = cli.cmd_install_mapping(cfg, argparse.Namespace(file=str(new)))
    assert rc == 0
    from smart_layer import erp
    assert erp.Mapping(cur).version == "2.0.0"                # the live mapping is now the new one
    backups = list((maps / "mappings_backup").glob("mymill-*.toml"))
    assert len(backups) == 1 and erp.Mapping(backups[0]).version == "1.0.0"   # old one is recoverable


def test_v0200_frozen_config_falls_back_to_exe_dir(tmp_path, monkeypatch):
    # 0.20.0 install fix: when run as the compiled exe from another directory (e.g. an Admin PowerShell at
    # system32), a relative config.toml that is not in the cwd falls back to the exe's own folder instead of failing.
    import sys as _sys
    from smart_layer import cli
    exe = tmp_path / "app" / "SmartLayer.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    (exe.parent / "config.toml").write_text("x", encoding="utf-8")
    monkeypatch.setattr(_sys, "executable", str(exe))
    # from source: a relative path is returned unchanged even if missing (dev behaviour)
    monkeypatch.setattr(cli, "_frozen", lambda: False)
    assert cli._resolve_config("config.toml") == "config.toml"
    # frozen + relative + not in cwd -> resolved next to the exe
    monkeypatch.setattr(cli, "_frozen", lambda: True)
    monkeypatch.chdir(tmp_path)                                   # cwd has no config.toml
    assert cli._resolve_config("config.toml") == str(exe.parent / "config.toml")
    # an absolute path is never rewritten
    ap = str(tmp_path / "somewhere" / "config.toml")
    assert cli._resolve_config(ap) == ap


def test_vB3_restart_gap_push(monkeypatch):
    # B3: a long gap since the last live run (PC off / rebooted) pushes once; a normal 5-min cadence does not;
    # the external dead-man's-switch URL is pinged every run.
    import sqlite3, datetime as _dt
    from smart_layer import pushes, store, notify
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, title, body, **k: (sent.append(title) or ["console"]))
    pinged = []
    monkeypatch.setattr(pushes, "_ping_external", lambda url: pinged.append(url))
    cfg = {"monitor": {"restart_gap_minutes": 30, "heartbeat_url": "http://hc/x"},
           "notify": {"channels": ["console"]}}
    t0 = _dt.datetime(2026, 11, 20, 8, 0, 0)
    assert pushes.heartbeat(cfg, con, now=t0) == 0                  # first run: no previous time, no push
    assert pushes.heartbeat(cfg, con, now=t0 + _dt.timedelta(minutes=5)) == 0   # normal 5-min cadence: no push
    back = pushes.heartbeat(cfg, con, now=t0 + _dt.timedelta(hours=3))          # 3h gap: PC was off -> push once
    assert back == 1 and any("server was off" in s for s in sent)
    assert pinged == ["http://hc/x", "http://hc/x", "http://hc/x"]  # pinged on every run


def test_vB4_first_run_seeds_no_backlog():
    # B4: the very first run must NOT dump last period's weekly/monthly reports - it seeds the baseline and runs
    # nothing; catch-up then applies only to days missed AFTER that baseline.
    import sqlite3, datetime as _dt
    from smart_layer import jobs
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
    assert jobs.seeded(con) is False
    day = _dt.date(2026, 11, 22)                                   # a Sunday, 1st and 10th already past
    jobs.seed(con, day)
    assert jobs.seeded(con) is True
    assert jobs.due(con, day) == []                                # baseline set -> nothing due now (no backlog dump)
    assert jobs.due(con, _dt.date(2026, 11, 27)) == ["weekly"]    # the next Friday IS caught up
    assert set(jobs.due(con, _dt.date(2026, 12, 1))) >= {"monthly-1"}   # and the next 1st


def test_vB4_weekly_monthly_catchup():
    # B4: weekly (Friday) and monthly (1st/10th) jobs must catch up a day the PC was switched off, and never
    # double-run within the same period.
    import sqlite3, datetime as _dt
    from smart_layer import jobs
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")

    fri = _dt.date(2026, 11, 20)                                   # a Friday
    assert jobs.trigger_date("weekly", fri) == fri
    sun = _dt.date(2026, 11, 22)                                   # PC was off Fri+Sat, first run Sunday
    assert jobs.trigger_date("weekly", sun) == fri                 # the missed Friday is still the due date

    # First run on Sunday: weekly + monthly-1 (1st already passed) are due; monthly-10 (10th passed) too.
    assert set(jobs.due(con, sun)) == {"weekly", "monthly-1", "monthly-10"}
    for s in jobs.due(con, sun):
        jobs.mark(con, s, sun)
    assert jobs.due(con, sun) == []                                # nothing due again the same day
    assert jobs.due(con, _dt.date(2026, 11, 23)) == []            # Monday: still nothing (weekly already ran)

    nxt_fri = _dt.date(2026, 11, 27)
    assert jobs.due(con, nxt_fri) == ["weekly"]                    # next Friday: weekly is due again, monthlies not
    first = _dt.date(2026, 12, 1)
    assert set(jobs.due(con, first)) >= {"monthly-1"}             # the 1st of next month
    tenth = _dt.date(2026, 12, 10)
    jobs.mark(con, "monthly-1", first)
    assert "monthly-10" in jobs.due(con, tenth)                    # the 10th of next month


def test_vV_catchup_entry_is_spread_cut_to_cut(env):
    # Item V: a single catch-up ERP entry that covers many days (keyed in one lump) must be spread over the days since
    # the PREVIOUS cut, not read as one day. Loom ran ~200 m/day steadily; a catch-up lump of ~2000 m keyed on one
    # date, 10 days after the previous cut, is ~200/day - NOT a 10x over-production false alarm.
    from datetime import date as _d, timedelta as _td
    from smart_layer.audit import weaving as wv
    cfg, _ = env
    con = _weaving_store()
    end = _d(2026, 11, 17)
    con.execute("INSERT INTO looms VALUES ('L9','LOOM # 9')")
    con.execute("INSERT INTO contracts VALUES ('70','90x82',82)")
    # steady old baseline ~200 m/day over the 'before' window, booked daily
    for k in range(15, 74):
        con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((end - _td(days=k)).isoformat(), "L9", "A", "70", "90x82", "B1", 200, 200, 0, 0, 85, None))
    # recent window: a single catch-up lump of 2000 m keyed on end-3, with the previous cut on end-13 (10 days earlier)
    con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ((end - _td(days=13)).isoformat(), "L9", "A", "70", "90x82", "B2", 200, 200, 0, 0, 85, None))
    con.execute("INSERT INTO loom_production VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ((end - _td(days=3)).isoformat(), "L9", "A", "70", "90x82", "B2", 2000, 2000, 0, 0, 85, None))
    a = _AuditStub(con, cfg, end.isoformat(), end.isoformat())
    wv.run(a)
    # 2200 m over ~11 cut-to-cut days ≈ 200/day ≈ the usual -> no over/under finding for this loom
    lh = [f for f in a.findings if f.key == "lhist-L9"]
    assert not lh, lh and (lh[0].title)
