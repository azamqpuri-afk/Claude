"""
Local store: a SQLite copy of the standard entities, refreshed from the ERP.

Reports, audits and "ask the ERP" read only this copy, so they never load the
live ERP and never depend on its SQL dialect. Claude's queries run here too,
on a read-only connection.

Sync: entities with a date column are re-pulled for a rolling window
(sync.history_days), replacing what was there, so corrections keyed later in
the ERP (backdated edits) are picked up. Other entities are replaced whole.
"""

import contextlib
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from . import schema


@contextlib.contextmanager
def sync_lock(data_dir, stale_sec=1800, name="sync.lock"):
    """A cross-process guard so a manual 'Sync now' (dashboard process) and the scheduled sync (a separate process)
    never run at once. Yields True when the lock was taken (release on exit), False when another holder has it. A
    lock older than stale_sec is treated as abandoned (a crashed run) and reclaimed. `name` picks the lock file, so
    the slow Folding/Gate reads can take their OWN lock and never hold the ERP sync's lock (which would skip a sync)."""
    lock = Path(data_dir) / name
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        if lock.exists() and (time.time() - lock.stat().st_mtime) >= stale_sec:
            lock.unlink()                                 # stale: a previous run died holding it
    except OSError:
        pass
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        yield False
        return
    except OSError:
        yield True                                        # cannot lock (read-only fs etc.) - don't block the sync
        return
    try:
        os.write(fd, f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}".encode())
        os.close(fd)
    except OSError:
        pass
    try:
        yield True
    finally:
        try:
            lock.unlink()
        except OSError:
            pass

SQL_TYPES = {"TEXT": "TEXT", "REAL": "REAL", "DATE": "TEXT", "DATETIME": "TEXT"}


def open_store(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)            # wait, don't error, if another process is writing
    con.execute("PRAGMA journal_mode=WAL")             # readers (the dashboard) never block the 5-minute sync
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA synchronous=FULL")             # item B5: the mill PC loses power often - FULL (not WAL's
    #                                                    default NORMAL) stops a recent commit being rolled back
    create(con)
    return con


def backup(path, backups_dir, keep=14):
    """A safe nightly backup using SQLite's own backup (VACUUM INTO) - a consistent copy even while the store is in
    use, never a raw file copy (item B5). Writes <store>-YYYY-MM-DD.db into backups_dir and keeps the last `keep`.
    Returns the backup path, or None if it could not be made (never raises into the daily run)."""
    import datetime
    try:
        path = Path(path)
        bdir = Path(backups_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        dest = bdir / f"{path.stem}-{datetime.date.today().isoformat()}.db"
        if dest.exists():
            dest.unlink()                                # VACUUM INTO refuses an existing target; replace today's
        con = sqlite3.connect(path, timeout=30)
        try:
            con.execute("VACUUM INTO ?", (str(dest),))   # atomic, consistent copy of the live store
        finally:
            con.close()
        kept = sorted(bdir.glob(f"{path.stem}-*.db"))
        for old in kept[:-int(keep)] if keep else []:
            try:
                old.unlink()
            except OSError:
                pass
        return dest
    except Exception:
        return None


def open_read_only(path, deny_functions=(), timeout_sec=None):
    """Read-only connection that also refuses anything except reading (for Claude's SQL).

    deny_functions: SQL functions to block outright (e.g. randomblob/zeroblob, which can allocate huge blobs and
    hang or exhaust memory). timeout_sec: abort any query that runs longer than this, so one bad question cannot peg
    the server (via a progress handler - pure wall-clock, no thread)."""
    con = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=30)
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    deny = {str(f).lower() for f in (deny_functions or ())}

    def authorizer(action, arg1, arg2, *_):
        if action == sqlite3.SQLITE_FUNCTION and arg2 and str(arg2).lower() in deny:
            return sqlite3.SQLITE_DENY                 # a blocked function (e.g. randomblob) - refuse the whole query
        return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY

    con.set_authorizer(authorizer)
    if timeout_sec:
        import time
        deadline = time.monotonic() + float(timeout_sec)
        con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)   # abort a runaway query
    return con


def create(con):
    for e in schema.ENTITIES:
        cols = ", ".join(f"{c.name} {SQL_TYPES[c.type]}" for c in e.columns)
        con.execute(f"CREATE TABLE IF NOT EXISTS {e.name} ({cols})")
        have = [r[1] for r in con.execute(f"PRAGMA table_info({e.name})")]
        if have != e.column_names:                   # a newer version added columns: rebuild the table in schema order
            keep = [c for c in e.column_names if c in have]
            con.execute(f"ALTER TABLE {e.name} RENAME TO _old_{e.name}")
            con.execute(f"CREATE TABLE {e.name} ({cols})")
            if keep:
                con.execute(f"INSERT INTO {e.name} ({', '.join(keep)}) SELECT {', '.join(keep)} FROM _old_{e.name}")
            con.execute(f"DROP TABLE _old_{e.name}")
        if e.date_column:
            con.execute(f"CREATE INDEX IF NOT EXISTS ix_{e.name}_date ON {e.name} ({e.date_column})")
    for t, c in (("store_receipts", "item_code"), ("store_issues", "item_code"), ("store_returns", "item_code"),
                 ("ledger_entries", "voucher_id"), ("ledger_entries", "account_code"),
                 ("loom_production", "loom_code"), ("loom_production", "contract_no"),
                 ("yarn_movements", "contract_no"), ("fabric_dispatches", "contract_no"),
                 ("beam_movements", "beam_no"), ("loom_monitor", "loom_code"),
                 ("sized_sets", "set_no"), ("sized_sets", "contract_no"),
                 ("loom_stops", "loom_code"), ("loom_stops", "stop_time"),
                 ("erp_change_events", "event_id"), ("erp_change_events", "changed_at"),
                 ("erp_change_events", "table_name"), ("erp_change_events", "erp_user"),
                 ("erp_change_values", "event_id"),
                 ("purchase_indents", "item_code"), ("purchase_orders", "item_code"),
                 ("purchase_orders", "po_no"), ("loom_standards", "loom_code")):
        con.execute(f"CREATE INDEX IF NOT EXISTS ix_{t}_{c} ON {t} ({c})")
    con.execute("CREATE TABLE IF NOT EXISTS sync_log (entity TEXT, synced_at TEXT, since TEXT, rows INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)")
    # Acknowledged "needs attention" findings: ONE ROW PER FINDING id (item AH). This replaces an older design that
    # kept them all in a single JSON blob under state['acked']; because the web server is threaded, a mark-read and
    # the daily housekeeping both read-modify-wrote that whole blob with no lock, so a click could be silently lost
    # (the "notifications are not being marked read" bug). One row per id means an ack INSERT and a housekeeping
    # DELETE never clobber each other.
    con.execute("CREATE TABLE IF NOT EXISTS acks "
                "(id TEXT PRIMARY KEY, title TEXT, by TEXT, at TEXT, severity TEXT, last_seen TEXT)")
    # the dashboard "what changed" feed: new/changed rows recorded at sync time (see smart_layer/changes.py).
    # The client follows a monotonic `id` cursor (not a timestamp), so a refresh landing mid-sync never skips rows.
    have_cl = [r[1] for r in con.execute("PRAGMA table_info(change_log)")]
    if have_cl and "id" not in have_cl:                  # migrate an older (idless) change_log - it is transient
        con.execute("DROP TABLE change_log")
    con.execute("CREATE TABLE IF NOT EXISTS change_log "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, synced_at TEXT, entity TEXT, kind TEXT, payload TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_change_log_at ON change_log (synced_at)")
    # Month-end fabric stock, read straight from the ERP's own stock view as of each month-end (never recomputed).
    con.execute("CREATE TABLE IF NOT EXISTS fabric_stock_history (month TEXT PRIMARY KEY, meters REAL, captured_on TEXT)")
    # Manual inputs the ERP does not hold (e.g. a set's yarn-rewind weight), kept only in Smart Layer, with history.
    # scope = what the value is about (e.g. "set"), key = its id (set number), field = which value, with who/when/note.
    con.execute("CREATE TABLE IF NOT EXISTS manual_inputs "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, key TEXT, field TEXT, value REAL, "
                " note TEXT, who TEXT, at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_manual_inputs_k ON manual_inputs (scope, key, field)")
    # 0.24 Folding: the paper folding forms read from photos, assembled into rolls and reconciled vs the ERP. All of
    # this lives ONLY in Smart Layer (never written back to the ERP or the owner's sheet). One photo can hold several
    # forms (P.S / TK / R.S of a loom), so readings key on (photo hash, form index); a hash blocks the same photo twice.
    con.execute("CREATE TABLE IF NOT EXISTS folding_photos "
                "(hash TEXT PRIMARY KEY, drive_id TEXT, filename TEXT, captured_at TEXT, fetched_at TEXT, "
                " status TEXT, roll_id TEXT, reason TEXT, last_attempt TEXT)")
    _pcols = [r[1] for r in con.execute("PRAGMA table_info(folding_photos)")]
    if "last_attempt" not in _pcols:                      # migrate a pre-0.25.3 store
        con.execute("ALTER TABLE folding_photos ADD COLUMN last_attempt TEXT")
    # 0.25.6 item 22: a photo uploaded through the in-app folding screen carries its metadata (loom, cut date/time,
    # side, last cut), which OVERRIDES the OCR; via='app' marks it (the WhatsApp intake leaves these blank, via NULL).
    for _c in ("via", "cut_date", "cut_time", "side", "last_cut_date", "last_cut_time"):
        if _c not in _pcols:
            con.execute(f"ALTER TABLE folding_photos ADD COLUMN {_c} TEXT")
    if "app_loom" not in _pcols:
        con.execute("ALTER TABLE folding_photos ADD COLUMN app_loom INTEGER")
    con.execute("CREATE TABLE IF NOT EXISTS folding_readings "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, photo_hash TEXT, form_ix INTEGER, model TEXT, read_at TEXT, "
                " loom INTEGER, cut_date TEXT, cut_time TEXT, side TEXT, quality TEXT, last_cut_date TEXT, "
                " last_cut_time TEXT, written_total TEXT, written_fresh TEXT, rejection TEXT, lp_np TEXT, "
                " folding_meters REAL, forms_total_m REAL, pieces_json TEXT, box_json TEXT, raw_json TEXT, "
                " ok INTEGER, note TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_readings_p ON folding_readings (photo_hash)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_readings_l ON folding_readings (loom, cut_date)")
    # 0.25.6 perf (item 17/roll check): the scoreboard windows query loom_stops and loom_monitor by loom + a time
    # range, so composite indexes make each window lookup an index seek instead of a scan of the loom's whole history.
    con.execute("CREATE INDEX IF NOT EXISTS ix_loom_stops_lt ON loom_stops (loom_code, stop_time)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_loom_monitor_lr ON loom_monitor (loom_code, read_date)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_fold_production_lp ON fold_production (loom_code, prod_date)")
    _rcols = [r[1] for r in con.execute("PRAGMA table_info(folding_readings)")]
    for _c in ("source", "edited_by", "edited_at"):       # 0.25.4: owner edits to a reading mark it source='manual'
        if _c not in _rcols:
            con.execute(f"ALTER TABLE folding_readings ADD COLUMN {_c} TEXT")
    if "date_bad" not in _rcols:                          # 0.25.6: 1 = the form's cut date is unreadable or out of the
        con.execute("ALTER TABLE folding_readings ADD COLUMN date_bad INTEGER DEFAULT 0")   # arrival window -> review
    if "voided" not in _rcols:                            # 0.25.6 item 16: owner marked the form a duplicate -> excluded
        con.execute("ALTER TABLE folding_readings ADD COLUMN voided INTEGER DEFAULT 0")     # from rolls, kept for audit
    # 0.25.4: full audit of every owner edit to a folding reading (one row per changed field), never deleted
    con.execute("CREATE TABLE IF NOT EXISTS folding_edits "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, reading_id INTEGER, field TEXT, old_value TEXT, "
                " new_value TEXT, who TEXT, role TEXT, kind TEXT, at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_edits_r ON folding_edits (reading_id)")
    con.execute("CREATE TABLE IF NOT EXISTS folding_rolls "
                "(roll_id TEXT PRIMARY KEY, loom INTEGER, cut_date TEXT, cut_time TEXT, prev_cut_date TEXT, "
                " quality TEXT, bwidth_expected INTEGER, sides_present TEXT, sides_missing TEXT, forms_total_m REAL, "
                " erp_total_m REAL, erp_date TEXT, scoreboard_m REAL, flags_json TEXT, status TEXT, "
                " created_at TEXT, updated_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_rolls_l ON folding_rolls (loom, cut_date)")
    con.execute("CREATE TABLE IF NOT EXISTS folding_pieces "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id TEXT, loom INTEGER, cut_date TEXT, side TEXT, "
                " quality TEXT, seq INTEGER, length_m REAL, grade TEXT, rejected INTEGER, source TEXT, photo_hash TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_pieces_r ON folding_pieces (roll_id)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_pieces_l ON folding_pieces (loom, cut_date, quality)")
    # 0.25.16: link the folding forms to the ERP production entry (fold_production.trans_no) per loom, before the daily
    # production approval. One row per (trans_no, loom): the shift A/B sr_no pair, the linked form readings + photos,
    # who/when, and whether it is locked (locked once the DAILY_PRD approval is sent; the owner can unlock).
    con.execute("CREATE TABLE IF NOT EXISTS folding_erp_links "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, trans_no TEXT, loom INTEGER, sr_a REAL, sr_b REAL, "
                " reading_ids TEXT, photo_hashes TEXT, who TEXT, at TEXT, locked INTEGER DEFAULT 0, "
                " UNIQUE(trans_no, loom, sr_a))")   # a month-end two-cut day = two rolls on one loom -> keyed by sr_a too
    con.execute("CREATE INDEX IF NOT EXISTS ix_folding_erp_links_t ON folding_erp_links (trans_no)")
    con.execute("CREATE TABLE IF NOT EXISTS folding_link_history "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, trans_no TEXT, loom INTEGER, action TEXT, detail TEXT, "
                " who TEXT, role TEXT, at TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS folding_actions "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, role TEXT, roll_id TEXT, action TEXT, detail TEXT)")
    # 0.24 Gate: the gate-pass slip photos, what the OCR read off them, and how they compare to the ERP gate pass.
    # Store-only, never written to the ERP. A hash blocks the same photo twice; photos within a few minutes are one pass.
    con.execute("CREATE TABLE IF NOT EXISTS gate_photos "
                "(hash TEXT PRIMARY KEY, drive_id TEXT, filename TEXT, captured_at TEXT, fetched_at TEXT, caption TEXT, "
                " direction TEXT, ge_no TEXT, check_id TEXT, status TEXT, reason TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_reads "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, photo_hash TEXT, model TEXT, read_at TEXT, direction TEXT, "
                " ge_no TEXT, gp_no TEXT, slip_date TEXT, party TEXT, vehicle TEXT, lines_json TEXT, raw_json TEXT, "
                " ok INTEGER, note TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_reads_p ON gate_reads (photo_hash)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_checks "
                "(check_id TEXT PRIMARY KEY, direction TEXT, ge_no TEXT, gp_no TEXT, gp_date TEXT, type TEXT, "
                " party TEXT, vehicle TEXT, erp_party TEXT, erp_vehicle TEXT, erp_lines INTEGER, read_lines INTEGER, "
                " erp_qty REAL, read_qty REAL, diffs_json TEXT, photo_hashes TEXT, status TEXT, "
                " created_at TEXT, updated_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_checks_k ON gate_checks (direction, ge_no)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_actions "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, role TEXT, check_id TEXT, action TEXT, detail TEXT)")
    # 0.25.6 item 12: the gate-app register (a Google Sheet, read-only via Drive export) cross-checked against the ERP
    # gate passes. kind = register_only | erp_only | mismatch | ok. Store-only, separate from the photo pipeline's
    # gate_checks; nothing is written to the sheet or the ERP.
    con.execute("CREATE TABLE IF NOT EXISTS gate_register_checks "
                "(check_id TEXT PRIMARY KEY, kind TEXT, direction TEXT, reg_no TEXT, gp_no TEXT, erp_no TEXT, "
                " gatepass_id TEXT, entry_date TEXT, gp_date TEXT, party TEXT, erp_party TEXT, vehicle TEXT, "
                " erp_vehicle TEXT, reg_meters REAL, erp_meters REAL, reg_pieces REAL, reg_qty REAL, erp_qty REAL, "
                " type TEXT, diffs_json TEXT, created_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_reg_kind ON gate_register_checks (kind, entry_date)")
    # 0.25.6 item 14: the digital loading voucher (packing slip). Entered on a phone, stored HERE only (never the ERP),
    # and reconciled against the ERP fabric outward passes. state = draft|saved|locked|cancelled.
    con.execute("CREATE TABLE IF NOT EXISTS loading_vouchers "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT, v_date TEXT, party_code TEXT, party_name TEXT, "
                " quality TEXT, contract_no TEXT, lot_no TEXT, vehicle_no TEXT, remarks TEXT, weigh INTEGER DEFAULT 0, "
                " state TEXT DEFAULT 'saved', made_by TEXT, made_role TEXT, cancel_reason TEXT, "
                " created_at TEXT, updated_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_loadv_date ON loading_vouchers (v_date, party_code, quality)")
    con.execute("CREATE TABLE IF NOT EXISTS loading_voucher_lines "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_id INTEGER, seq INTEGER, metres REAL, weight_kg REAL, grade TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_loadvl_v ON loading_voucher_lines (voucher_id)")
    con.execute("CREATE TABLE IF NOT EXISTS loading_voucher_links "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_id INTEGER, ogp_doc_no TEXT, linked_by TEXT, linked_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_loadvlink_v ON loading_voucher_links (voucher_id)")
    # 0.25.6 item 7: Spotlight search index (documents + entities), rebuilt at sync. Read-only; the link opens the
    # record's own screen. text is the lowercased haystack (no, party, quality, item, ...) for contains/prefix match.
    con.execute("CREATE TABLE IF NOT EXISTS search_index "
                "(kind TEXT, skey TEXT, doc_date TEXT, party TEXT, title TEXT, fig TEXT, tab TEXT, arg TEXT, "
                " text TEXT, pno TEXT)")   # pno = the exact printed numbers (space-joined) for exact-match ranking
    _si_cols = [r[1] for r in con.execute("PRAGMA table_info(search_index)")]
    if "pno" not in _si_cols:
        con.execute("ALTER TABLE search_index ADD COLUMN pno TEXT")
    if "gid" not in _si_cols:                                       # 0.25.13: gatepass_id for gate_passes rows, so a
        con.execute("ALTER TABLE search_index ADD COLUMN gid TEXT")  # gate-pass hit opens the exact slip (numbers repeat)
    con.execute("CREATE INDEX IF NOT EXISTS ix_search_text ON search_index (text)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_search_date ON search_index (doc_date)")
    con.execute("CREATE TABLE IF NOT EXISTS loading_voucher_history "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_id INTEGER, at TEXT, who TEXT, role TEXT, action TEXT, detail TEXT)")
    # 0.25.6 item 20: the gate screens inside Smart Layer. Entered by the gate login, stored HERE (with photos on the
    # owner's Drive); the ERP is never written. gate_entries = inward/outward + store; one history table for every edit.
    con.execute("CREATE TABLE IF NOT EXISTS gate_entries "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, direction TEXT, e_date TEXT, register_no TEXT, "
                " gp_no TEXT, erp_no TEXT, party_code TEXT, party TEXT, vehicle TEXT, e_time TEXT, received_by TEXT, "
                " caption TEXT, slip_no TEXT, disposition TEXT, notes TEXT, drive_folder TEXT, state TEXT DEFAULT 'draft', "
                " made_by TEXT, made_role TEXT, created_at TEXT, updated_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_entries_k ON gate_entries (kind, e_date, direction)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_entry_lines "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER, seq INTEGER, line_type TEXT, detail TEXT, "
                " meters REAL, pieces REAL, quantity REAL, bags REAL, cones REAL)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_entry_lines_e ON gate_entry_lines (entry_id)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_app_photos "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, entry_kind TEXT, entry_id INTEGER, role TEXT, drive_id TEXT, "
                " drive_link TEXT, filename TEXT, caption TEXT, read_status TEXT, read_json TEXT, created_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_app_photos_e ON gate_app_photos (entry_kind, entry_id)")
    con.execute("CREATE TABLE IF NOT EXISTS gate_entry_history "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, entry_kind TEXT, entry_id INTEGER, at TEXT, who TEXT, role TEXT, "
                " field TEXT, old_value TEXT, new_value TEXT, action TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_entry_history_e ON gate_entry_history (entry_kind, entry_id)")
    # item 20 (stage A): the auto match of a gate entry to the ERP gate pass(es), by direction + register # (= ge_no)
    # + date. One row per (entry, matched ERP slip); rebuilt each sync. Read-only on the ERP - just a link table here.
    con.execute("CREATE TABLE IF NOT EXISTS gate_erp_links "
                "(entry_id INTEGER, gatepass_id TEXT, gp_no TEXT, ge_no TEXT, gp_type TEXT, direction TEXT, "
                " party TEXT, vehicle TEXT, gp_date TEXT, matched_at TEXT, PRIMARY KEY (entry_id, gatepass_id))")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_erp_links_gp ON gate_erp_links (gatepass_id)")
    # the other gate screens (attendance / guest / meter / yarn-stock / beam-stock) - one row per record, body in JSON
    con.execute("CREATE TABLE IF NOT EXISTS gate_records "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, r_date TEXT, page TEXT, ref TEXT, body_json TEXT, "
                " state TEXT DEFAULT 'saved', made_by TEXT, made_role TEXT, created_at TEXT, updated_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_records_k ON gate_records (kind, r_date, page)")
    # item 20 Stage D: one-time import from the old sheet. source marks imported rows; src_key makes the import
    # idempotent (re-run = no duplicates). Added by migration so existing stores pick them up.
    for _t in ("gate_entries", "gate_records"):
        _cols = {r[1] for r in con.execute(f"PRAGMA table_info({_t})")}
        if "source" not in _cols:
            con.execute(f"ALTER TABLE {_t} ADD COLUMN source TEXT DEFAULT ''")
        if "src_key" not in _cols:
            con.execute(f"ALTER TABLE {_t} ADD COLUMN src_key TEXT DEFAULT ''")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_entries_src ON gate_entries (source, src_key)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_gate_records_src ON gate_records (source, src_key)")
    # 0.24 Stock count: the accountant's physical fabric + yarn count vouchers, compared with the ERP's system stock.
    # Draft -> submitted -> approved/rejected. The body (fabric-by-quality grades + yarn-by-count lines, each with the
    # system figure captured at the count date and the typed physical figure) is a JSON blob. Never written to the ERP.
    con.execute("CREATE TABLE IF NOT EXISTS stock_counts "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, count_date TEXT, counter TEXT, note TEXT, status TEXT, "
                " body_json TEXT, reason TEXT, decided_by TEXT, decided_at TEXT, created_at TEXT, updated_at TEXT)")
    # 0.25 Approvals: one row per (doc_type, erp_no, version). state = pending|final|approved|sent_back|changed. The
    # approved snapshot (canonical ERP field hash + json) detects a later ERP edit; the signed PDF lives on the owner's
    # Drive (pdf_drive_id/pdf_name). Everything here is Smart Layer's own - the ERP is never written to.
    con.execute("CREATE TABLE IF NOT EXISTS approvals "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, doc_type TEXT, erp_no TEXT, erp_date TEXT, version INTEGER DEFAULT 1, "
                " state TEXT, urgent INTEGER DEFAULT 0, sender TEXT, sent_at TEXT, decided_by TEXT, decided_at TEXT, reason TEXT, "
                " snapshot_hash TEXT, snapshot_json TEXT, pdf_drive_id TEXT, pdf_name TEXT, qr_payload TEXT, "
                " finalised INTEGER DEFAULT 0, reminded_at TEXT, error TEXT, created_at TEXT, updated_at TEXT, "
                " UNIQUE(doc_type, erp_no, version))")
    _appr_cols = [r[1] for r in con.execute("PRAGMA table_info(approvals)")]
    if "error" not in _appr_cols:                                   # migrate a pre-0.25.0 store
        con.execute("ALTER TABLE approvals ADD COLUMN error TEXT")
    if "verify_code" not in _appr_cols:                             # 0.25.6: random public verify code (QR -> Sheet page)
        con.execute("ALTER TABLE approvals ADD COLUMN verify_code TEXT")
    if "verify_logged" not in _appr_cols:                           # 0.25.6: 1 once the verify row reached the log sheet
        con.execute("ALTER TABLE approvals ADD COLUMN verify_logged INTEGER DEFAULT 0")
    if "verify_type" not in _appr_cols:                             # 0.25.6: display name + printed no for the log row,
        con.execute("ALTER TABLE approvals ADD COLUMN verify_type TEXT")   # kept so a retried append reads the same identity
    if "verify_no" not in _appr_cols:
        con.execute("ALTER TABLE approvals ADD COLUMN verify_no TEXT")
    if "sent_hash" not in _appr_cols:                               # 0.25.10: the ERP snapshot hash AT SEND, so approve
        con.execute("ALTER TABLE approvals ADD COLUMN sent_hash TEXT")   # can refuse a doc whose ERP changed since it was sent
    if "sign_how" not in _appr_cols:                                # 0.25.12: where the signature landed (configured/
        con.execute("ALTER TABLE approvals ADD COLUMN sign_how TEXT")    # above_label/alt/searched/shrunk/overlap) -> UI flag
    # 0.25.4: a permanent comment thread per document (send-back correction/question, approve notes, sender replies).
    # Kept across re-approval versions and withdrawals - never deleted - so it is keyed by (doc_type, erp_no), not version.
    con.execute("CREATE TABLE IF NOT EXISTS approval_comments "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, doc_type TEXT, erp_no TEXT, version INTEGER, "
                " who TEXT, role TEXT, kind TEXT, text TEXT, created_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_approval_comments ON approval_comments (doc_type, erp_no, id)")
    con.commit()


FULL_HISTORY = ("yarn_movements", "fabric_dispatches", "beam_movements",     # contract closing needs each contract's whole life
                "loom_production",                                           # fabric stock = all-time woven - all-time dispatched; a window makes old contracts show negative
                "store_receipts",                                            # the reorder list shows each item's LAST purchase party/rate - slow-moving spares were often last bought > a year ago
                "store_issues",                                              # the store room's "last issue" + the item issue-history drill-down need each item's whole issue trail, not just the window
                "store_returns",                                             # store expense is netted over history; returns are few but span the whole period
                "sized_sets",                                                # the sized-yarn closing count is per set over the contract's life, not a short window

                "ledger_entries",                                            # party ledgers show the opening (old-ERP) balance and full running balance
                "employee_loans",                                            # a loan given years ago can still be open; its balance = amount - all-time salary deductions
                "purchase_indents", "purchase_orders",                       # "pending" lists need each indent/PO's whole life, not a recent window
                "yarn_contracts")                                            # a running yarn contract can be old (the Dost ones are from 2022)

# The 5-minute live refresh touches ONLY these fast-changing, window-safe entities. Everything else (ledgers and
# other entities that carry an all-time "opening" row, attendance, the month-end fabric history) is left to the
# daily full sync: windowing an entity whose query also returns opening rows would re-insert those opening rows
# every run (they fall outside the delete window), duplicating balances. Snapshots here are replaced wholesale.
# ERP edit-history entities are synced INCREMENTALLY by event_id (a cursor), not by date window and not by
# wholesale replace: each run pulls only events newer than the highest event_id already stored, so the full
# history is kept and a huge audit table is never re-read. They sync on BOTH the live and the daily run.
CURSOR_ENTITIES = ("erp_change_events", "erp_change_values")

LIVE_ENTITIES = ("loom_production", "loom_monitor", "loom_monitor_live", "loom_stops", "gate_passes", "stock_balances",
                 "fold_production",                            # 0.24 Folding: current production for roll reconciliation
                 "returnable_passes",                          # 0.25 Approvals: new returnable GPs reach the queue in 5 min (window-safe, no opening rows)
                 "store_issues", "store_receipts", "store_returns", "yarn_stock", "fabric_stock",
                 "erp_change_events", "erp_change_values", "erp_doc_headers",   # edits appear within 5 min and drive the edit pushes
                 "purchase_indents", "purchase_orders",        # indents/POs refresh through the day
                 # account_balances is a whole-ledger snapshot (replaced entirely each sync, no date window and no
                 # 'opening' rows), so it is safe to refresh live - this keeps the Overview cash / bank / receivable
                 # / payable balances current every 5 minutes instead of only after the daily sync.
                 "account_balances")


# 0.25 Approvals latency: the gate-pass SOURCE entities below are daily full-history syncs (contract closing and
# fabric stock need each contract's whole life), so a brand-new OUTWARD gate pass would otherwise not reach the
# approval queue - and so could not be pushed on Final - until the next daily sync. The live refresh therefore TOPS
# THESE UP with a short window too, via sync_approvals_live(): a plain windowed pull with full_history overridden to
# (), so only the last few days are deleted and re-inserted and the full history from the daily sync is left intact.
# It is a SEPARATE call (not LIVE_ENTITIES) so the change feed and the month-end fabric history are untouched.
APPROVALS_LIVE_ENTITIES = ("yarn_movements", "fabric_dispatches", "beam_movements")


def sync_approvals_live(con, erp, days, entities=None, log=print):
    """Top up the gate-pass source entities with a short window on the live refresh (0.25 approvals latency), so a
    new outward gate pass appears within ~5 minutes. Windowed (full_history=()), change-feed and fabric-history off,
    so the full history the daily sync builds is preserved. `entities` None = all approvals sources; a list narrows
    to those that are approvals sources (anything else is ignored). Returns the per-entity row counts."""
    want = [x for x in (entities or APPROVALS_LIVE_ENTITIES) if x in APPROVALS_LIVE_ENTITIES]
    if not want:
        return {}
    return sync(con, erp, days, entities=want, full_history=(), fabric_history=False, track_changes=False, log=log)


# Entities whose history is capped SHORTER than the main window, no matter how large history_days is: the raw
# loom stop log is huge (~1M rows at 400 days) and the twin check only needs the last few days. The cap is
# min(history_days, N), so the live sync (small window) still pulls even less. Override N via [sync] loom_stops_days.
SHORT_HISTORY = {"loom_stops": 14}


def sync(con, erp, history_days, entities=None, log=print, full_history=FULL_HISTORY, fabric_history=True,
         short_history=None, track_changes=False):
    from . import changes as _changes                 # record what changed, at sync time (live syncs only)
    window = date.today() - timedelta(days=int(history_days))
    short_history = SHORT_HISTORY if short_history is None else short_history
    now = datetime.now().isoformat(sep=" ", timespec="seconds")
    result, failed = {}, []
    for e in schema.ENTITIES:
        if entities is not None and e.name not in entities:   # None = every entity; [] = none (never "all")
            continue
        if e.name not in erp.mapping.entities:
            log(f"  {e.name:<17} skipped (not in mapping)")
            continue
        if e.name in CURSOR_ENTITIES:
            try:
                n = _sync_cursor(con, erp, e, now)
                result[e.name] = n
                log(f"  {e.name:<17} {n:>8,} new rows (incremental)")
            except Exception as exc:                      # AUDIT_HIST not installed yet, or a bad SQL: keep going
                log(f"  {e.name:<17} FAILED ({str(exc).splitlines()[0][:80]}) - kept the previous data")
                result[e.name] = None
                failed.append(e.name)
            continue
        if e.name in full_history:
            since = date(1900, 1, 1)
        elif e.name in short_history:
            since = date.today() - timedelta(days=min(int(history_days), int(short_history[e.name])))
        else:
            since = window
        try:
            rows = list(erp.fetch(e.name, since))
        except Exception as exc:                          # one bad mapping must not lose every other entity's data
            log(f"  {e.name:<17} FAILED ({str(exc).splitlines()[0][:80]}) - kept the previous data")
            result[e.name] = None
            failed.append(e.name)
            continue
        before = _changes.snapshot(con, e.name) if track_changes else None   # state before we replace the window
        if e.date_column:
            # a windowed sync only OWNS rows inside its window; drop any the query returned that fall before it
            # (e.g. all-time 'opening' rows) - the delete below only clears the window, so inserting them would
            # duplicate them on every run. The daily full-history sync (since = 1900) keeps everything.
            di = e.column_names.index(e.date_column)
            s = since.isoformat()
            rows = [r for r in rows if r[di] is None or str(r[di]) >= s]
        with con:
            if e.date_column:
                con.execute(f"DELETE FROM {e.name} WHERE {e.date_column} >= ?", (since.isoformat(),))
            else:
                con.execute(f"DELETE FROM {e.name}")
            marks = ", ".join("?" * len(e.columns))
            con.executemany(f"INSERT INTO {e.name} VALUES ({marks})", rows)
            # short-history entities (e.g. the huge raw loom stop log) are PRUNED to their CAP, not to this sync's
            # window: the live sync's window is only a few days, so pruning to `since` would trim the whole log to
            # ~3 days every 5 minutes. Prune to today - the cap (e.g. 14 days) so the daily and live syncs agree.
            if e.date_column and e.name in short_history:
                cap_since = date.today() - timedelta(days=int(short_history[e.name]))
                con.execute(f"DELETE FROM {e.name} WHERE {e.date_column} < ?", (cap_since.isoformat(),))
            if track_changes:                                 # record new/changed rows for the dashboard feed
                _changes.record(con, e.name, before, now)
            con.execute("INSERT INTO sync_log VALUES (?, ?, ?, ?)",
                        (e.name, now, since.isoformat() if e.date_column else None, len(rows)))
        result[e.name] = len(rows)
        log(f"  {e.name:<17} {len(rows):>8,} rows")
    if track_changes:
        with con:
            _changes.prune(con, int((getattr(erp, "change_log_days", None)) or 2))
    if fabric_history:
        _sync_fabric_history(con, erp, now, log, entities)
    set_state(con, "synced_mapping", getattr(erp, "mapping", None) and erp.mapping.name)   # for the demo-licence guard
    if failed:
        log(f"  WARNING: {len(failed)} data set(s) did not sync and still hold OLD data: {', '.join(failed)}")
    result["_failed"] = failed
    return result


def _cursor_key(entity_name):
    return f"edits_cursor_{entity_name}"


def _sync_cursor(con, erp, entity, now):
    """Incrementally pull an edit-history entity by its event_id cursor. Rows are APPENDED (never a window delete):
    event_id only grows, so `event_id > cursor` never returns a row already stored. The mapping's SELECT reads the
    bound :since as the numeric cursor (e.g. WHERE event_id > :since). Returns the number of new rows."""
    cursor = get_state(con, _cursor_key(entity.name), 0) or 0
    rows = list(erp.fetch(entity.name, cursor))
    eid = entity.column_names.index("event_id")
    maxc = cursor
    for r in rows:
        v = r[eid]
        if v is not None and v > maxc:
            maxc = v
    with con:
        marks = ", ".join("?" * len(entity.columns))
        con.executemany(f"INSERT INTO {entity.name} VALUES ({marks})", rows)
        con.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (_cursor_key(entity.name), json.dumps(maxc)))
        con.execute("INSERT INTO sync_log VALUES (?, ?, ?, ?)", (entity.name, now, f"event_id>{cursor}", len(rows)))
    return len(rows)


def _month_ends(n=12, today=None):
    import calendar
    today = today or date.today()
    out = []
    for i in range(n - 1, -1, -1):
        yy, mm = divmod(today.year * 12 + today.month - 1 - i, 12)
        mm += 1
        out.append(date(yy, mm, calendar.monthrange(yy, mm)[1]))
    return out


def _sync_fabric_history(con, erp, now, log, entities, months=12):
    """Read the ERP's own fabric-stock view as of each of the last `months` month-ends and store the total.
    The month-end figure comes straight from the ERP (bound as-of that date); we never recompute it."""
    if (entities and "fabric_stock" not in entities) or "fabric_stock" not in erp.mapping.entities:
        return
    mi = schema.BY_NAME["fabric_stock"].column_names.index("meters")
    try:
        today = date.today()
        for me in _month_ends(months):
            as_of = min(me, today)                        # the current month shows stock as of today, not a future date
            total = sum((r[mi] or 0) for r in erp.fetch("fabric_stock", date(1900, 1, 1), as_of=as_of))
            with con:
                con.execute("INSERT OR REPLACE INTO fabric_stock_history VALUES (?, ?, ?)",
                            (me.strftime("%Y-%m"), round(total, 2), now))
    except Exception as exc:
        log(f"  fabric_stock_history FAILED ({str(exc).splitlines()[0][:80]})")


def get_state(con, key, default=None):
    row = con.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_state(con, key, value):
    with con:
        con.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, json.dumps(value)))


# ---- acknowledged findings, one row per id (item AH) ----------------------------------------------------------
def _ensure_acks(con):
    """Create the acks table if an older store predates it. Silent on a read-only store (e.g. a cloud view)."""
    try:
        con.execute("CREATE TABLE IF NOT EXISTS acks "
                    "(id TEXT PRIMARY KEY, title TEXT, by TEXT, at TEXT, severity TEXT, last_seen TEXT)")
    except sqlite3.OperationalError:
        pass


def _migrate_acked(con):
    """One-time: lift the legacy state['acked'] JSON blob into per-id rows, then drop the blob so nothing races on
    it again. By 0.22.0 the keys are already the stable section|key form (migrated in 0.21.0), so we copy as-is."""
    row = con.execute("SELECT value FROM state WHERE key = 'acked'").fetchone()
    if not row:
        return
    try:
        blob = json.loads(row[0]) or {}
    except (ValueError, TypeError):
        blob = {}
    try:
        with con:
            for fid, v in blob.items():
                v = v if isinstance(v, dict) else {}
                con.execute("INSERT OR IGNORE INTO acks VALUES (?, ?, ?, ?, ?, ?)",
                            (fid, str(v.get("title", ""))[:200], str(v.get("by", ""))[:60],
                             str(v.get("at", "")), str(v.get("severity", "WATCH"))[:12],
                             str(v.get("last_seen") or v.get("at") or "")[:10]))
            con.execute("DELETE FROM state WHERE key = 'acked'")
    except sqlite3.OperationalError:
        pass                                              # read-only store: leave the blob, build() still reads rows below


def ack_all(con):
    """Every acknowledged finding as {id: {title, by, at, severity, last_seen}}."""
    _ensure_acks(con)
    _migrate_acked(con)
    out = {}
    try:
        for fid, title, by, at, sev, ls in con.execute(
                "SELECT id, title, by, at, severity, last_seen FROM acks"):
            out[fid] = {"title": title, "by": by, "at": at, "severity": sev, "last_seen": ls}
    except sqlite3.OperationalError:
        pass
    return out


def ack_put(con, fid, title, by, at, severity, last_seen):
    """Mark a finding read (INSERT OR REPLACE a single row - never a whole-dict rewrite, so it can't be clobbered)."""
    _ensure_acks(con)
    with con:
        con.execute("INSERT OR REPLACE INTO acks VALUES (?, ?, ?, ?, ?, ?)",
                    (fid, str(title)[:200], str(by)[:60], str(at), str(severity)[:12], str(last_seen)[:10]))


def ack_touch(con, fid, last_seen):
    """Reset a still-present finding's forget clock. Best-effort: a read-only store just keeps the old date."""
    try:
        with con:
            con.execute("UPDATE acks SET last_seen = ? WHERE id = ?", (str(last_seen)[:10], fid))
    except sqlite3.OperationalError:
        pass


def ack_delete(con, fid):
    """Restore a finding to unread (undo), or forget one the audit has long stopped raising."""
    try:
        with con:
            con.execute("DELETE FROM acks WHERE id = ?", (fid,))
    except sqlite3.OperationalError:
        pass


def ack_count(con):
    _ensure_acks(con)
    try:
        return con.execute("SELECT COUNT(*) FROM acks").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
