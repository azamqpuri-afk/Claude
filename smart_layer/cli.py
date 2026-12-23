"""
Command line for Project Smart Layer by Azam Puri.

  python -m smart_layer setup                    first-time setup: asks questions, writes config.toml and .env
  python -m smart_layer status                   health of this installation (last sync, dashboard, tasks)
  python -m smart_layer grants [--user NAME] [--missing]  SQL for the read-only DB user (--missing: only tables not yet granted)
  python -m smart_layer set-password [--var ERP_PASSWORD]  re-enter the ERP password (hidden) and seal it into .env (DPAPI)
  python -m smart_layer machine-id               this server's ID (send it to get a licence)
  python -m smart_layer licence show|install|check [file or code] [--push]
  python -m smart_layer check                    test the ERP connection and mapping
  python -m smart_layer sync                     refresh the local store from the ERP
  python -m smart_layer report <name> [--date D]  (stock, zero, reorder, production, closing, pilferage, beams, sizers, ...) [--csv] [--push]
  python -m smart_layer audit [--date D | --month YYYY-MM] [--csv] [--push]
  python -m smart_layer ask ["question"]         ask the ERP (interactive without a question)
  python -m smart_layer serve                    owner dashboard + chat on http://<server>:8080
  python -m smart_layer dashboard [--date D]     save the dashboard as one HTML file (no chat)
  python -m smart_layer schema                   print the standard data model

Use -c to point at a config file (default config.toml).
"""

import argparse
import calendar
import os
import sys
from datetime import date, timedelta

from . import PRODUCT, __version__, config, erp, notify, schema, store, weblogin
from .dates import dmy, dmy_time


def _open_erp(cfg):
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    con, style = erp.connect(cfg["erp"], cfg.base_dir)
    return erp.ERP(con, style, mapping, cfg["sources"], cfg.base_dir)


def _frozen():
    """True when running as the compiled product (Nuitka standalone / a frozen exe), not from source."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def _resolve_config(path):
    """Find config.toml. From source, a relative path is resolved against the current directory as usual. In the
    compiled product the config lives next to SmartLayer.exe, but a task or an Admin PowerShell may run the exe from
    another directory (e.g. C:\\Windows\\system32) - so for a relative path that is not in the current directory,
    fall back to the exe's own folder instead of failing with 'config.toml not found'."""
    from pathlib import Path
    p = Path(path)
    if p.is_absolute() or p.exists() or not _frozen():
        return path
    return str(Path(sys.executable).resolve().parent / p.name)


def _store(cfg):
    return store.open_store(cfg.path(cfg["store"]["path"]))


def cmd_check(cfg, args):
    e = _open_erp(cfg)
    print(f"Mapping: {e.mapping.name}")
    since = date.today() - timedelta(days=30)
    ok = True
    for ent in schema.ENTITIES:
        if ent.name not in e.mapping.entities:
            print(f"  {ent.name:<17} not mapped")
            continue
        try:
            # edit-history entities are read by a numeric event_id cursor, not a date window - probe from 0
            probe = 0 if ent.name in store.CURSOR_ENTITIES else since
            n = sum(1 for _ in e.fetch(ent.name, probe))
            src = e.mapping.source.get(ent.name, "erp")
            windowed = ent.date_column and ":since" in e.mapping.entities[ent.name]   # only claim a window the SQL applies
            print(f"  {ent.name:<17} ok ({n:,} rows{' in the last 30 days' if windowed else ''})"
                  + (f"  [source: {src}]" if src != "erp" else ""))
        except Exception as ex:                      # report every entity, not just the first failure
            # an optional edit-history entity whose source tables do not exist yet is "not installed", not a failure
            # (the mill has not installed the ERP change-history layer) - it must not make `check` report an error.
            msg = str(ex)
            if ent.name in store.CURSOR_ENTITIES and any(
                    s in msg for s in ("ORA-00942", "no such table", "does not exist", "Invalid object name",
                                       "doesn't exist", "Unknown table", "relation", "not found")):
                print(f"  {ent.name:<17} not installed (ERP change-history layer not present)")
                continue
            ok = False
            print(f"  {ent.name:<17} FAILED: {ex}")
    if getattr(args, "deep", False):                 # also validate the VALUES in the local store, not just the SQL
        from . import selfcheck
        con = _store(cfg)
        print("\n" + selfcheck.summary(selfcheck.run(con, cfg)))
    for w in _config_warnings(cfg):
        print(f"  WARNING: {w}")
    return 0 if ok else 1


def cmd_autoprofile(cfg, args):
    """Read the ERP's own catalogue and identify it - the one-time install analysis (pure Python, offline)."""
    from . import autoprofile, erp as _erp
    con, _ = _erp.connect(cfg["erp"], cfg.base_dir)
    p = autoprofile.profile(con, cfg["erp"].get("driver", "sqlite"))
    print(f"ERP driver     : {p['driver']}")
    print(f"Tables / views : {p['tables']}")
    print(f"Columns        : {p['columns']}")
    if p["recognised"]:
        print(f"\nRecognised ERP : {p['label']}")
        print(f"  confidence   : {p['confidence']:.0%}  (signature tables found: {', '.join(p['signature_found'])})")
        print(f"  use mapping  : mappings/{p['mapping']}")
        print("\nThis ERP is known - its mapping applies, so reports work without hand-tuning.")
    else:
        print("\nUnknown ERP - no profile matches. Drafting best-guess column matches per entity;")
        print("fields with no confident match need a one-time confirm:\n")
        for ent in schema.ENTITIES:
            sug = autoprofile.suggest_columns(p["schema"], ent, top=1)
            weak = [c for c, cands in sug.items() if not cands or cands[0][2] < 0.5]
            best = {c: cands[0] for c, cands in sug.items() if cands and cands[0][2] >= 0.5}
            print(f"  {ent.name:<17} {len(best)}/{len(ent.columns)} matched"
                  + (f"  · confirm: {', '.join(weak)}" if weak else "  · all matched"))
    if getattr(args, "write_draft", None):
        from pathlib import Path
        text, drafted, skipped = autoprofile.draft_mapping(p["schema"])
        Path(args.write_draft).write_text(text, encoding="utf-8")
        print(f"\nDraft mapping written to {args.write_draft}")
        print(f"  {len(drafted)} entities drafted, {len(skipped)} with no candidate table.")
        print("  Edit the TODOs, add joins/filters and confirm business rules, then point config.toml at it.")
    return 0


def cmd_sync(cfg, args):
    data_dir = cfg.path(cfg["store"]["path"]).parent
    with store.sync_lock(data_dir) as got:
        if not got:
            print("A sync is already running (dashboard or another task) - skipping this one.")
            return 0
        rc = _cmd_sync(cfg, args)
    # Folding/Gate run AFTER the ERP sync lock is released (live sync only), each under its OWN lock, so a slow Gemini
    # read can never hold the sync lock and make the next 5-minute ERP sync skip. The ERP data is already in by here.
    if getattr(args, "live", False):
        _folding_tick(cfg)
        _gate_tick(cfg)
        _gate_register_tick(cfg)
        _gate_app_read_tick(cfg)
        _gate_app_match_tick(cfg)
    _search_reindex(cfg)
    return rc


def _gate_app_match_tick(cfg):
    """item 20 (stage A): re-link in/out gate entries to the ERP gate passes by register # + date. Own lock; silent
    no-op when off or there are no entries; never breaks the sync."""
    try:
        from . import gate_app, gate_match
        if not gate_app.enabled(cfg):
            return
        data_dir = cfg.path(cfg["store"]["path"]).parent
        with store.sync_lock(data_dir, name="gate_app.lock") as got:
            if not got:
                return
            con = _store(cfg)
            if not con.execute("SELECT 1 FROM gate_entries WHERE kind IN ('inward','outward') LIMIT 1").fetchone():
                return
            res = gate_match.match_entries(con, cfg)
            if res.get("linked") or res.get("waiting"):
                print(f"Gate match: {res.get('linked', 0)} entry(ies) linked to the ERP, {res.get('waiting', 0)} waiting.")
            try:                                             # Stage B2: build the half-month attendance pack on the 1st/16th
                from . import gate_pack
                pk = gate_pack.build_due(con, cfg)
                if pk and pk.get("ok"):
                    print(f"Attendance pack built: {pk['name']} ({pk.get('pages', 0)} photos, {len(pk.get('missing', []))} missing).")
            except Exception as e:
                print(f"Attendance pack skipped: {str(e)[:120]}")
            try:                                             # Stage D: rebuild the daily-summary PDF for any changed day
                from . import gate_daily
                days = gate_daily.build_due(con, cfg)
                if days:
                    print(f"Daily summary rebuilt for: {', '.join(days)}.")
            except Exception as e:
                print(f"Daily summary skipped: {str(e)[:120]}")
    except Exception as e:
        print(f"Gate-app match skipped: {str(e)[:120]}")


def _gate_app_read_tick(cfg):
    """0.25.6 item 20 (stage 2c): read the gate screens' waiting SLIP photos with Gemini and pre-fill their drafts.
    Own lock; silent no-op when off or nothing is waiting; never breaks the sync."""
    try:
        from . import gate_app
        if not gate_app.enabled(cfg):
            return
        data_dir = cfg.path(cfg["store"]["path"]).parent
        with store.sync_lock(data_dir, name="gate_app.lock") as got:   # own lock: never holds the ERP sync lock
            if not got:
                return
            con = _store(cfg)
            if not gate_app.pending_reads(con, cfg, 1):
                return
            res = gate_app.read_queue(con, cfg, int(cfg["gate_app"].get("read_queue_limit", 20) or 20))
            if res.get("read") or res.get("failed"):
                print(f"Gate app: read {res.get('read', 0)} slip(s), {res.get('failed', 0)} failed, {res.get('left', 0)} left.")
    except Exception as e:
        print(f"Gate-app slip read skipped: {str(e)[:120]}")


def _search_reindex(cfg):
    """0.25.6 item 7: rebuild the Spotlight search index after a sync. Silent no-op on any error - never breaks sync."""
    try:
        from . import search
        if search.enabled(cfg):
            search.reindex(_store(cfg), cfg)
    except Exception as e:
        print(f"Search reindex skipped: {str(e)[:120]}")


def _folding_tick(cfg):
    """0.24 Folding: one pipeline tick on the live sync (poll Drive, read new forms, rebuild rolls). Silent no-op
    when the module is off or its libraries/keys are not set - it must never break the sync."""
    try:
        from . import folding
        if not folding.enabled(cfg):
            return
        data_dir = cfg.path(cfg["store"]["path"]).parent
        with store.sync_lock(data_dir, name="folding.lock") as got:   # own lock: never holds the ERP sync lock
            if not got:
                print("Folding tick skipped: a previous folding tick is still running.")
                return
            con = _store(cfg)
            res = folding.run.run(con, cfg)
            if res.get("read") or res.get("failed") or res.get("deferred"):
                print(f"Folding: read {res.get('read', 0)}, deferred {res.get('deferred', 0)}, "
                      f"{res.get('problem', 0)} roll(s) need review.")
    except Exception as e:                                # folding problems never fail the sync
        print(f"Folding tick skipped: {str(e)[:120]}")


def _gate_tick(cfg):
    """0.24 Gate: one pipeline tick on the live sync (poll Drive, read new gate slips, rebuild the checks). Silent
    no-op when off or unconfigured; never breaks the sync."""
    try:
        from . import gate
        if not gate.enabled(cfg):
            return
        data_dir = cfg.path(cfg["store"]["path"]).parent
        with store.sync_lock(data_dir, name="gate.lock") as got:      # own lock: never holds the ERP sync lock
            if not got:
                print("Gate tick skipped: a previous gate tick is still running.")
                return
            res = gate.run.run(_store(cfg), cfg)
            if res.get("read") or res.get("failed"):
                print(f"Gate: read {res.get('read', 0)} slip(s), {res.get('review', 0)} need review.")
    except Exception as e:
        print(f"Gate tick skipped: {str(e)[:120]}")


def _gate_register_tick(cfg):
    """0.25.6 item 12: re-read the gate-register sheet (Drive export, read-only) and rebuild the register-vs-ERP
    checks. Silent no-op when off or unconfigured; never breaks the sync. Throttled by [gate_register].poll_seconds."""
    try:
        from . import gate_register
        if not gate_register.enabled(cfg):
            return
        data_dir = cfg.path(cfg["store"]["path"]).parent
        with store.sync_lock(data_dir, name="gate_register.lock") as got:   # own lock: never holds the ERP sync lock
            if not got:
                return
            con = _store(cfg)
            st = store.get_state(con, gate_register.STATE_KEY, {}) or {}
            poll = int(cfg["gate_register"].get("poll_seconds", 900) or 900)
            from datetime import datetime
            last = st.get("at")
            if last:
                try:
                    if (datetime.now() - datetime.fromisoformat(str(last).replace("T", " ")[:19])).total_seconds() < poll:
                        return                                 # read recently enough - skip this tick
                except Exception:
                    pass
            res = gate_register.refresh(con, cfg)
            if res.get("ok"):
                print(f"Gate register: {res.get('register_only', 0)} not in ERP, {res.get('erp_only', 0)} not in "
                      f"register, {res.get('mismatches', 0)} mismatched.")
            elif res.get("reason"):
                print(f"Gate register tick: {res['reason']}")
    except Exception as e:
        print(f"Gate register tick skipped: {str(e)[:120]}")


def cmd_gate(cfg, args):
    from . import gate
    con = _store(cfg)
    if getattr(args, "seed_demo", False):
        from .gate import demo as gdemo
        print("Seeding demo gate reads:", gdemo.seed(con, cfg))
        return 0
    if not gate.enabled(cfg):
        print("Gate is off. Set [gate] enabled = true (and drive_folder / credentials_file / the Gemini key).")
        return 0
    print(gate.run.run(con, cfg))
    return 0


def cmd_gate_app(cfg, args):
    from . import gate_app
    if not gate_app.enabled(cfg):
        print("The gate app is off ([gate_app].enabled = false).")
        return 0
    con = _store(cfg)
    if args.action == "import-sheet":
        from . import gate_migrate
        res = gate_migrate.import_sheet(con, cfg, force=getattr(args, "force", False))
        if not res.get("ok"):
            print("Import failed:", res.get("error"))
            if res.get("needs_force"):
                print("  (re-run with --force to override)")
            return 1
        print("Imported from the old sheet:", res["imported"], "- total", res["total"],
              f"(preserved {res.get('preserved', 0)} rows edited/locked in Smart Layer; re-run is safe).")
        return 0
    if args.action == "daily":
        from . import gate_daily
        from datetime import date as _date
        day = getattr(args, "date", None) or _date.today().isoformat()
        res = gate_daily.build_daily(con, cfg, day)
        print(("Built " + res.get("name", "") + (" -> " + res["drive_link"] if res.get("drive_link") else "")) if res.get("ok")
              else ("Could not build: " + res.get("error", "")))
        return 0 if res.get("ok") else 1
    return 0


def cmd_folding(cfg, args):
    from . import folding
    con = _store(cfg)
    if getattr(args, "seed_demo", False):
        from .folding import demo as fdemo
        print("Seeding demo folding readings:", fdemo.seed(con, cfg))
        return 0
    if getattr(args, "import_sheet", None):
        from .folding import migrate
        print(migrate.import_piece_log(con, cfg, args.import_sheet))
        return 0
    if getattr(args, "reclassify", False):
        # re-run the checks over the readings already in the store (no photo reads, no Gemini) - used on upgrade so a
        # smarter check re-classifies the existing rolls at once, without waiting for the next read tick.
        print("Reclassified rolls (no reads):", folding.refresh(con, cfg))
        return 0
    if getattr(args, "redate", False):
        # 0.25.6: re-apply the arrival-year date rule to existing readings (idempotent; skips owner-edited rows).
        print("Re-dated folding readings (changed):", folding.run.redate(con, cfg))
        return 0
    if getattr(args, "retry_failed", False):
        n = folding.run.retry_failed(con, getattr(args, "since", None))
        since = getattr(args, "since", None)
        print(f"Re-queued {n} failed photo(s)" + (f" captured on/after {since}" if since else "")
              + " as 'deferred'; the next folding tick will read them again.")
        return 0
    if not folding.enabled(cfg):
        print("Folding is off. Set [folding] enabled = true (and drive_folder / credentials_file / the Gemini key).")
        return 0
    res = folding.run.run(con, cfg)
    print(res)
    return 0


def _cmd_sync(cfg, args):
    e = _open_erp(cfg)
    short = {"loom_stops": int(cfg["sync"].get("loom_stops_days", 14))}   # cap the huge raw stop log
    if args.live:                                    # the 5-minute refresh: only the fast, window-safe entities
        days = int(cfg["sync"].get("live_days", 3))  # (LIVE_ENTITIES) - ledgers, attendance and month-end history
        ent = [x for x in args.entities if x in store.LIVE_ENTITIES] if args.entities else list(store.LIVE_ENTITIES)
        if args.entities and not ent:                # asked for entities, none are live-safe -> do nothing (never "all")
            print("Nothing to sync: none of the named data sets are refreshed by the live sync.")
            return 0
        print(f"Live sync from {e.mapping.name} (last {days} days: {', '.join(ent)})")  # rest are left to the daily sync
        st = _store(cfg)
        res = store.sync(st, e, days, entities=ent, full_history=(), fabric_history=False,
                         short_history=short, track_changes=True)
        if not args.entities:                            # 0.25 Approvals: top up outward GPs for ~5-min approval latency
            store.sync_approvals_live(st, e, days, log=lambda *_: None)
            if cfg["approvals"].get("enabled"):          # 0.25: re-push urgent docs still unsigned after reminder_minutes
                try:
                    from .approvals import flow as _aflow
                    from . import outbox as _outbox
                    if _aflow.reminders(st, cfg):
                        _outbox.flush(st, cfg)
                    _aflow.sync_verifications(st, cfg)       # 0.25.6: retry any Verification Log rows that failed to append
                except Exception as _ex:
                    print(f"approvals reminder skipped: {type(_ex).__name__}: {_ex}"[:120])
        return _sync_exit(res)                           # 0.25.3: Folding/Gate ticks run in cmd_sync AFTER this lock frees
    print(f"Syncing from {e.mapping.name} (last {cfg['sync']['history_days']} days; full history for yarn and fabric)")
    res = store.sync(_store(cfg), e, cfg["sync"]["history_days"], entities=args.entities,
                     full_history=cfg["sync"].get("full_history", store.FULL_HISTORY), short_history=short)
    _nightly_backup(cfg)                               # item B5: a consistent copy once a day, after the daily sync
    return _sync_exit(res)


def _nightly_backup(cfg):
    """Item B5: keep a dated, power-loss-safe copy of the store after each daily sync. Off by default; the mill turns
    it on with [reports] backup = true. Never blocks the day's work (store.backup swallows its own errors)."""
    rep = cfg.get("reports", {}) if hasattr(cfg, "get") else cfg["reports"]
    if not rep.get("backup", False):
        return
    store_path = cfg.path(cfg["store"]["path"])
    bdir = rep.get("backup_dir")
    bdir = cfg.path(bdir) if bdir else store_path.parent / "backups"
    dest = store.backup(store_path, bdir, keep=int(rep.get("backup_keep", 14)))
    print(f"Backup written to {dest}" if dest else "Backup could not be made (the daily sync still succeeded).")


def _sync_exit(res):
    """0 = everything synced, 2 = SOME data sets failed (the day's work still runs on the data we have), 1 = EVERY
    data set failed (treat as a hard failure - usually the ERP is unreachable or the login is wrong)."""
    failed = res.get("_failed") or []
    done = [k for k, v in res.items() if k != "_failed" and v is not None]
    if not failed:
        return 0
    return 1 if not done else 2


def cmd_report(cfg, args):
    from . import report_registry
    from .reports import stock
    con = _store(cfg)
    day = date.fromisoformat(args.date) if args.date else None
    d0 = date.fromisoformat(args.from_) if getattr(args, "from_", None) else None
    d1 = date.fromisoformat(args.to) if getattr(args, "to", None) else None
    if args.name == "contract":                          # the closing report (own module, not a day report)
        from .textile import contract_report as cr
        contract = getattr(args, "contract", None)
        quality = getattr(args, "quality", None)
        party = getattr(args, "party", None)
        if quality:                                      # by quality: all of one party's contracts of that quality
            if not party:
                print("For a by-quality closing give the party too: report contract --party <code> --quality <q>")
                return 2
            rep = cr.quality_report(con, cfg, party, quality)
            contract = f"{party}_{quality}"
        elif contract:
            rep = cr.contract_report(con, cfg, contract)
        else:
            print("Give a contract (report contract --contract <no>) or a party + quality "
                  "(report contract --party <code> --quality <q>)")
            return 2
        if not rep.get("found"):
            print("Nothing found for that selection.")
            return 1
        h = rep["header"]
        print(f"Contract {h.get('contract')} - {h.get('party')} - {h.get('quality') or ''}")
        for s in rep["sections"]:
            print(f"\n== {s['title']} ==")
            if s["rows"]:
                print("  " + " | ".join(str(c) for c in s["columns"]))
                for row in s["rows"][:200]:
                    print("  " + " | ".join(str(v) for v in row))
                if s.get("totals"):
                    print("  " + " | ".join(str(v) for v in s["totals"]))
            else:
                print("  (none)")
            if s.get("note"):
                print("  ! " + s["note"])
        out_dir = cfg.output_dir()
        import re as _re
        base = "contract_" + _re.sub(r"[^A-Za-z0-9_.-]+", "_", str(contract))[:50]
        if getattr(args, "xlsx", False):
            print("\nSaved", cr.write_xlsx(con, cfg, None, out_dir, f"{base}.xlsx", rep=rep))
        if args.pdf:
            print("Saved", cr.write_pdf(con, cfg, None, out_dir, f"{base}.pdf", product="Smart Layer", rep=rep))
        return 0
    if args.name == "zero":                              # the baseline moves only AFTER the alert is queued (item B1)
        rep = stock.new_zero(con, cfg, day, remember=False)
    else:
        rep = report_registry.build(con, cfg, args.name, day, d0, d1)
    print(rep.text())
    tag = report_registry.report_day(args.name, d1 or day).isoformat()
    from .reports import delivery
    out_dir = cfg.output_dir()
    pdf_path = None
    if args.csv:
        print("\nSaved", rep.write_csv(out_dir, f"{args.name}_{tag}.csv"))
    if getattr(args, "xlsx", False):
        print("Saved", rep.write_xlsx(out_dir, f"{args.name}_{tag}.xlsx", cfg["company"]["name"]))
    if args.pdf:
        pdf_path = delivery.save(cfg, rep, args.name, tag)
        delivery.prune(cfg)
        print("Saved", pdf_path)
    if args.name == "zero" and args.push:                # route through the durable outbox, THEN move the baseline (B1)
        from . import outbox
        if rep.rows:
            body = "\n".join(rep.summary) + "\n\n" + rep.text(limit=15)
            outbox.queue(con, f"zero-{tag}", rep.title, body)
            outbox.flush(con, cfg)
        stock.commit_zero_baseline(con, cfg, day)        # the alert is now safely queued -> safe to advance the baseline
    elif args.push and (rep.rows or args.name != "zero"):
        body = "\n".join(rep.summary)
        attach = pdf_path.read_bytes() if (pdf_path and delivery.attach_enabled(cfg, args.name)) else None
        notify.send(cfg, rep.title, body, attach=attach, filename=(pdf_path.name if attach else None))
    return 0


def cmd_audit(cfg, args):
    from . import audit
    if args.month:
        y, m = map(int, args.month.split("-"))
        d0, d1 = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    else:
        d0 = d1 = date.fromisoformat(args.date) if args.date else date.today() - timedelta(days=1)
    persist = bool(getattr(args, "push", False) and not getattr(args, "urgent", False))  # only the daily summary
    a = audit.run(_store(cfg), cfg, d0, d1, persist=persist)
    rep = a.report()
    print(rep.text())
    if args.csv:
        print("\nSaved", rep.write_csv(cfg.output_dir(), f"audit_{d0}_{d1}.csv"))
    if args.pdf:
        print("Saved", rep.write_pdf(cfg.output_dir(), f"audit_{d0}_{d1}.pdf", cfg["company"]["name"], PRODUCT))
    if args.push and args.urgent:                    # the 5-minute task: each urgent finding, once, with a tap-to-open link
        from . import outbox
        for f in a.new_alerts(remember=False, urgent_only=True):   # mark pushed only AFTER delivery (item B1)
            outbox.queue(a.con, f"urgent-{f.key}", f"{f.section}: {f.title[:80]}",
                         (f.title + ("\n" + f.detail if f.detail else "")), priority="urgent",
                         click=_dashboard_link(cfg, f), meta={"keys": [f.key]})
        res = outbox.flush(a.con, cfg)
        a.mark_pushed([k for m in res["sent"] for k in m.get("keys", [])])
    elif args.push:                                  # the daily summary: everything else new, batched
        from . import outbox
        fresh = a.new_alerts(remember=False)
        if fresh:
            keys = [f.key for f in fresh]
            body = "\n".join(f"[{f.severity}] {f.title}" for f in fresh[:25])
            if len(fresh) > 25:
                body += f"\n... and {len(fresh) - 25} more in the report"
            outbox.queue(a.con, f"audit-{d1}-{min(keys)}-{len(keys)}", f"ERP audit {dmy(d1)}: {len(fresh)} new", body,
                         priority="high", meta={"keys": keys},
                         click=(cfg["notify"].get("dashboard_url") or cfg["serve"].get("url") or None))
        res = outbox.flush(a.con, cfg)
        a.mark_pushed([k for m in res["sent"] for k in m.get("keys", [])])
    return 0


# Item B4: which reports each weekly/monthly slot runs. Kept here (not in run_daily.cmd) so a missed Friday/1st/10th
# catches up automatically. The plain reports are saved only; the push flag below marks the ones the owner gets pushed.
_SLOT_REPORTS = {
    "weekly": [("stock", False), ("reorder", False), ("demand", False), ("sized-closing", False), ("pilferage", False),
               ("sizers", False), ("yarn-stock", False), ("fabric-stock", False), ("weekly-beams", True)],
    "monthly-1": [("pnl", False), ("balances", False), ("parties", False), ("store-recon", False)],
}


def _report_ns(name, push):
    return argparse.Namespace(name=name, date=None, from_=None, to=None, csv=True, pdf=True, xlsx=False,
                              push=push, contract=None, quality=None, party=None)


def _run_slot(cfg, slot, push):
    """Run one scheduled slot's reports. One report failing never stops the rest (nor the catch-up marker)."""
    if slot in _SLOT_REPORTS:
        for name, pushed in _SLOT_REPORTS[slot]:
            try:
                cmd_report(cfg, _report_ns(name, push and pushed))
            except Exception as ex:                       # a single bad report must not sink the whole weekly run
                print(f"  ! {name} report failed: {ex}")
    elif slot == "monthly-10":                            # the previous-month ERP audit
        prev = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        try:
            cmd_audit(cfg, argparse.Namespace(month=prev, date=None, csv=True, pdf=True, push=push, urgent=False))
        except Exception as ex:
            print(f"  ! previous-month audit failed: {ex}")


def cmd_run_scheduled(cfg, args):
    """Run every weekly/monthly job that is due today, including any whose trigger day was missed while the PC was off
    (item B4). Idempotent: a job that already ran this period is skipped."""
    from . import jobs
    con = _store(cfg)
    today = date.fromisoformat(args.date) if getattr(args, "date", None) else date.today()
    if not jobs.seeded(con):                              # first ever run: set the baseline, run nothing (item B4)
        jobs.seed(con, today)
        print("First run - recorded the weekly/monthly schedule baseline; jobs will run on their next due date.")
        return 0
    slots = jobs.due(con, today)
    if not slots:
        print("No weekly/monthly jobs are due today.")
        return 0
    for slot in slots:
        trig = jobs.trigger_date(slot, today)
        extra = f" - CATCH-UP for the one due {dmy(trig)}" if trig < today else ""
        print(f"Running {jobs.SLOTS[slot]}{extra}")
        _run_slot(cfg, slot, bool(getattr(args, "push", False)))
        jobs.mark(con, slot, today)                        # mark done so it will not run again until its next due date
    return 0


def cmd_install_mapping(cfg, args):
    """Item S: install an updated ERP mapping package. Backs up the current mapping (both the plain .toml and the
    sealed .map for this mill), then puts the new file in its place, so an update never loses the working mapping and
    can be rolled back from mappings_backup/. Accepts a .map (what a mill is sent) or a .toml (in-house)."""
    import datetime
    import shutil
    from pathlib import Path
    src = Path(args.file)
    if not src.exists():
        print(f"No such mapping file: {src}")
        return 1
    if src.suffix not in (".toml", ".map"):
        print("The mapping file must be a .toml or a sealed .map")
        return 2
    target = cfg.path(cfg["erp"]["mapping"])
    folder, stem = target.parent, target.stem
    old_ver = _mapping_version_of(target)
    bdir = folder / "mappings_backup"
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backed = []
    for ext in (".toml", ".map"):                          # back up, then clear, BOTH forms so only the new one is used
        cur = folder / (stem + ext)
        if cur.exists():
            dest = bdir / f"{stem}-{old_ver or 'prev'}-{ts}{ext}"
            shutil.copy2(cur, dest)
            cur.unlink()
            backed.append(dest.name)
    shutil.copy2(src, folder / (stem + src.suffix))        # the new mapping takes the mill's configured name
    new_ver = _mapping_version_of(folder / (stem + src.suffix))
    print(f"Installed mapping '{stem}{src.suffix}'  (was version {old_ver or '?'}, now {new_ver or '?'}).")
    if backed:
        print(f"Previous mapping backed up to mappings_backup/ ({', '.join(backed)}).")
    w = _mapping_age_warning(cfg)
    if w:
        print("WARNING: " + w)
    print("Run  SmartLayer.exe check  to confirm every entity still reads from the ERP.")
    return 0


def _mapping_version_of(path):
    try:
        m = erp.Mapping(path)
        return m.version or (m.app_version and f"app {m.app_version}") or ""
    except Exception:
        return ""


def _dashboard_link(cfg, f):
    """Dashboard URL that opens the record a finding is about (needs [notify] dashboard_url or [serve] url)."""
    import re
    base = (cfg["notify"].get("dashboard_url") or cfg["serve"].get("url") or "").rstrip("/")
    if not base:
        return None
    m = re.search(r"\b([A-Z][A-Z0-9]*-[A-Z0-9]+|LOOM[-\s]?\w+)\b", f.title)
    return base + ("/#q=" + m.group(1) if m else "/")


def cmd_ask(cfg, args):
    from .ask import Assistant
    bot = Assistant(cfg)
    show = (lambda sql: print(f"  [query] {' '.join(sql.split())[:160]}")) if args.show_sql else None
    questions = [" ".join(args.question)] if args.question else None
    if not questions:
        print(f"{PRODUCT} - ask about your mill (empty line to quit)")
    while True:
        q = questions.pop(0) if questions is not None else input("\nYou: ").strip()
        if not q:
            return 0
        answer, _ = bot.ask(q, on_sql=show)
        print(f"\n{answer}")
        if questions is not None and not questions:
            return 0


def cmd_serve(cfg, args):
    from .web.server import serve
    serve(cfg)
    return 0


def _push_day(args):
    return date.fromisoformat(args.date) if getattr(args, "date", None) else None


def cmd_notify_changes(cfg, args):
    from . import pushes
    con = _store(cfg)
    try:
        pushes.heartbeat(cfg, con)                        # item B3: data-gap push + external dead-man's-switch ping
        n = (pushes.notify_changes(cfg, con) + pushes.edit_pushes(cfg, con) + pushes.long_stops(cfg, con)
             + pushes.yarn_limit_alerts(cfg, con) + pushes.beam_sizer_alerts(cfg, con))
        print(f"{n} push(es)")
    finally:
        con.close()
    return 0


def cmd_morning(cfg, args):
    from . import pushes
    con = _store(cfg)
    try:
        pushes.morning_summary(cfg, con, _push_day(args))
    finally:
        con.close()
    return 0


def cmd_night_sensor(cfg, args):
    from . import pushes
    con = _store(cfg)
    try:
        pushes.night_sensor(cfg, con, _push_day(args))
    finally:
        con.close()
    return 0


def cmd_weft_check(cfg, args):
    from . import pushes
    con = _store(cfg)
    try:
        pushes.weft_check(cfg, con, _push_day(args))
    finally:
        con.close()
    return 0


def cmd_dashboard(cfg, args):
    from .web import static_page
    day = date.fromisoformat(args.date) if args.date else None
    out = cfg.path(args.out or (cfg.output_dir() / "dashboard.html"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(static_page(_store(cfg), cfg, day), encoding="utf-8")
    print("Saved", out)
    return 0


def _unreadable_tables(cfg, tables):
    """Of the schema-qualified tables the mapping reads, the ones the configured ERP user CANNOT currently SELECT
    (missing grant, or the table not created yet). Probes each with a 0-row SELECT through the ERP connection."""
    unreadable = []
    try:
        con, _style = erp.connect(cfg["erp"], cfg.base_dir)
    except Exception as ex:
        print(f"-- Could not connect to the ERP to check grants ({ex}); listing all mapped tables instead.")
        return list(tables)
    try:
        cur = con.cursor()
        for t in tables:
            try:
                cur.execute(f"SELECT * FROM {t} WHERE 1=0")   # validates access without reading any rows
                cur.fetchall()
            except Exception:
                unreadable.append(t)
    finally:
        try:
            con.close()
        except Exception:
            pass
    return unreadable


def cmd_approvals_consent(cfg, args):
    """0.25.2: the owner's ONE-TIME Google Drive consent, run interactively on this PC. Reads the owner's OAuth
    client JSON ([approvals].owner_client_secrets), runs the loopback consent in the browser, seals the refresh token
    to owner_token_file, then verifies by reading the Approved (or test) folder. No token is ever printed."""
    from .approvals import drive as dv
    a = cfg["approvals"]
    cs = a.get("owner_client_secrets") or ""
    if not cs:
        print("No [approvals].owner_client_secrets set. Put the owner's Desktop-app OAuth client JSON there.")
        return 1
    cs_path = cfg.path(cs)
    if not cs_path.exists():
        print(f"OAuth client file not found: {cs_path}")
        return 1
    tok = cfg.path(a.get("owner_token_file") or "approvals_owner.token")
    print("Opening the browser for the owner to sign in and allow Drive access ...")
    try:
        dv.owner_consent_flow(str(cs_path), str(tok), open_browser=True)
    except Exception as e:
        print(f"Consent failed: {type(e).__name__}: {str(e)[:200]}")
        return 1
    print(f"Refresh token sealed to {tok}.")
    svc, err = dv.service(cfg)
    if svc is None:
        print(f"Token saved, but the Drive check failed: {err}")
        return 1
    root = a.get("test_folder_id") or a.get("approved_folder_id") or ""
    which = "test_folder_id" if a.get("test_folder_id") else "approved_folder_id"
    if not root:
        print("Consent OK and token saved. (Set approved_folder_id / test_folder_id to verify the folder.)")
        return 0
    try:
        name = svc.svc.files().get(fileId=root, fields="name", supportsAllDrives=True).execute().get("name")
        subs = svc.children(root, folders_only=True)
        print(f"Consent OK. Drive reachable: {which} '{name}' ({len(subs)} subfolders).")
        return 0
    except Exception as e:
        print(f"Token saved, but could not read the {which} folder {root!r}: {type(e).__name__}: {str(e)[:200]}")
        return 1


def cmd_approvals_test(cfg, args):
    """0.25.2: sign ONE document into test_folder_id end-to-end (fetch -> stamp -> Drive), for the live check. Refuses
    unless test_folder_id is set, so the owner's real Approved tree is never touched."""
    from .approvals import flow
    a = cfg["approvals"]
    if not a.get("test_folder_id"):
        print("Refusing: set [approvals].test_folder_id first so the real Approved tree is untouched.")
        return 1
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    dt, no = args.doc_type, args.erp_no
    doctype_cfg = (getattr(mapping, "approvals", {}) or {}).get(dt)
    if not doctype_cfg:
        print(f"Unknown doc type {dt!r}. Known: {', '.join(sorted(getattr(mapping, 'approvals', {}) or {}))}")
        return 1
    con = store.open_store(cfg.path(cfg["store"]["path"]))
    try:
        row = flow.find_row(con, doctype_cfg, no)
        if not row:
            print(f"{dt} {no} is not in the current synced listing (sync first, or check the number).")
            return 1
        cur = flow.engine.current(con, dt, no)
        if cur and cur["state"] == "approved":
            print(f"Already signed: {cur['pdf_name']} in '{row.get('drive_folder')}'. Withdraw it to re-test.")
            return 0
        flow.engine.mark_final(con, dt, no, str(row.get("erp_date") or "")[:10], "consent-test",
                               urgent=bool(row.get("urgent")))
        try:
            r = flow.approve(con, cfg, mapping, dt, no, "consent-test")
        except Exception as e:
            print(f"Approve failed: {type(e).__name__}: {str(e)[:200]}")
            return 1
        print(f"Signed into the TEST folder: '{r['pdf_name']}'  ->  '{row.get('drive_folder')}'  (drive id {r['pdf_drive_id']})")
        return 0
    finally:
        con.close()


def cmd_grants(cfg, args):
    """SQL for the mill's IT person: a read-only database user that can see only what the mapping reads."""
    import re
    mapping = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
    # ONLY the entities that read the main ERP connection - not a second source (e.g. the MS Access loom
    # scoreboard: LOOMSTAT / RTLSUM), whose tables are not in this database and would fail with ORA-00942.
    erp_sql = "\n".join(s for name, s in mapping.entities.items() if mapping.source.get(name, "erp") == "erp")
    found = {m.lower() for m in re.findall(r"(?:FROM|JOIN)\s+([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)", erp_sql, re.I)
             if m.lower() != "dual"}
    tables = sorted(t for t in found if "." in t)          # schema-qualified objects only (grantable with certainty)
    unqualified = sorted(t for t in found if "." not in t)  # CTE/derived aliases or same-schema objects - note, don't grant
    user, driver = args.user, cfg["erp"].get("driver", "oracle")
    # A <prefix>.<name>( is a package function only when <prefix> is a real SCHEMA (it owns a table in a FROM/JOIN,
    # e.g. dostex.get_item_stock). When the prefix is a table alias it is a column reference (e.g. emp.sec_code) and
    # must NOT become a GRANT EXECUTE line.
    schemas = {t.split(".")[0].lower() for t in tables}
    funcs = sorted({m.lower() for m in re.findall(r"\b([A-Za-z_]\w*\.[A-Za-z_]\w*)\s*\(", erp_sql)
                    if "." in m and m.split(".")[0].lower() in schemas})
    if getattr(args, "missing", False):                    # print ONLY the GRANT SELECT lines the user still needs
        missing = _unreadable_tables(cfg, tables)
        if not missing:
            print(f"-- All {len(tables)} mapped table(s) are already readable by {user} - no grants needed.")
            return 0
        print(f"-- {len(missing)} of {len(tables)} mapped table(s) are NOT yet readable by {user} - grant these:")
        q = "'%s'@'%%'" % user if driver == "mysql" else user
        for t in missing:
            print(f"GRANT SELECT ON {t} TO {q};")
        return 0
    print(f"-- Read-only user for {PRODUCT} ({mapping.name})")
    print("-- Run as a database administrator. Replace the password; put the same one in .env as ERP_PASSWORD.")
    print("-- Grants are generated only for the main-ERP entities (a second source such as an MS Access loom")
    print("-- scoreboard is read directly from its own file, not through this database user).")
    if unqualified:
        print(f"-- NOTE: these objects are not schema-qualified in the mapping - qualify them with the owning schema")
        print(f"--       if they are real tables (ignore CTE / subquery aliases): {', '.join(unqualified)}")
    if driver == "oracle" and any(t.split(".")[0] != "dostex" and "." in t for t in tables):
        print("-- NOTE: where a DOSTEX view reads another schema's tables (e.g. PAYROLL), either grant SELECT on the")
        print("--       base tables below, or have that schema grant them to DOSTEX WITH GRANT OPTION, or selecting")
        print("--       the view as this read-only user fails.")
    if driver == "oracle":
        print(f'CREATE USER {user} IDENTIFIED BY "ChangeThisPassword";\nGRANT CREATE SESSION TO {user};')
        for t in tables:
            print(f"GRANT SELECT ON {t} TO {user};")
        for f in funcs:
            print(f"GRANT EXECUTE ON {f} TO {user};")
    elif driver == "mssql":
        print(f"CREATE LOGIN {user} WITH PASSWORD = 'ChangeThisPassword';\nCREATE USER {user} FOR LOGIN {user};")
        for t in tables:
            print(f"GRANT SELECT ON {t} TO {user};")
    elif driver == "mysql":
        print(f"CREATE USER '{user}'@'%' IDENTIFIED BY 'ChangeThisPassword';")
        for t in tables:
            print(f"GRANT SELECT ON {t if '.' in t else cfg['erp'].get('database', 'erp') + '.' + t} TO '{user}'@'%';")
    elif driver == "postgres":
        print(f"CREATE ROLE {user} LOGIN PASSWORD 'ChangeThisPassword';")
        for t in tables:
            print(f"GRANT SELECT ON {t} TO {user};")
    else:
        print("-- SQLite files have no users: give the service read access to the file only.")
    return 0


def cmd_set_password(cfg, args):
    """Ask for the ERP password with hidden typing and seal it into .env with DPAPI (machine-bound on Windows), so
    the owner can re-seal it himself after it was entered in plain text. Off Windows it is written as-is (demo/dev).
    Only the one variable line is touched; the rest of .env (comments, other keys) is preserved."""
    import getpass
    from . import secret
    var = (getattr(args, "var", None) or "ERP_PASSWORD").strip()
    base = (cfg.source_path.parent if cfg.source_path else cfg.base_dir)
    env_path = base / ".env"
    pw = getpass.getpass(f"Enter the ERP password for {var} (typing is hidden): ")
    if not pw:
        print("No password entered - nothing changed.")
        return 1
    if getpass.getpass("Re-enter to confirm: ") != pw:
        print("The two entries did not match - nothing changed.")
        return 1
    sealed = secret.seal_secret(pw)
    lines = []
    if env_path.exists():
        from .config import read_text_any
        lines = read_text_any(env_path).splitlines()
    out, replaced = [], False
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == var:
            out.append(f"{var}={sealed}")
            replaced = True
        else:
            out.append(ln)
    if not replaced:
        out.append(f"{var}={sealed}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    where = "sealed with DPAPI (machine-bound)" if (os.name == "nt" and sealed.startswith("DPAPI:")) else "written (plain - not on Windows)"
    print(f"{var} {where} in {env_path}.")
    if os.name == "nt":
        print("The scheduled tasks and the dashboard will use it on their next run.")
    return 0


def _config_path(cfg):
    """The config.toml this run was loaded from (for set-login / remove-login to edit it in place)."""
    return cfg.source_path if cfg.source_path else (cfg.base_dir / "config.toml")


def cmd_set_login(cfg, args):
    """0.25.4: create or update a dashboard login — a role plus a salted password hash written into config.toml under
    [logins.<user>]. The password is typed twice (hidden) and never stored or printed in plain text. The config is
    backed up and validated (tomllib) before and after the edit. Once any login exists the shared [serve] password is
    disabled, so the first login must include the owner (--role full) or nobody has full access."""
    import getpass
    from .config import read_text_any
    user, role = args.user.strip(), args.role
    if not weblogin.valid_username(user):
        print("The user name may use letters, digits, space and _.@- (max 64 characters).")
        return 1
    path = _config_path(cfg)
    if not path.exists():
        print(f"{path} not found - run setup first.")
        return 1
    text = read_text_any(path)
    existing = weblogin.load_logins(cfg)
    pw = getpass.getpass(f"Password for dashboard login '{user}' (role {role}; typing is hidden): ")
    if not pw:
        print("No password entered - nothing changed.")
        return 1
    if getpass.getpass("Re-enter to confirm: ") != pw:
        print("The two entries did not match - nothing changed.")
        return 1
    try:
        new_text = weblogin.set_login_text(text, user, role, weblogin.hash_password(pw))
    except ValueError as e:
        print(f"Could not set the login: {e}")
        return 1
    backup = path.with_suffix(path.suffix + ".bak")
    backup.write_text(text, encoding="utf-8")             # keep the previous config.toml as .bak before writing
    path.write_text(new_text, encoding="utf-8")
    print(f"Dashboard login '{user}' set to role '{role}'. (Previous config saved to {backup.name}.)")
    has_full = role == "full" or any(e["role"] == "full" for u, e in existing.items() if u != user.lower())
    if not has_full:
        print("WARNING: no 'full' (owner) login exists yet. The shared password is now disabled, so add the owner "
              "login before relying on this:  SmartLayer.exe set-login owner --role full")
    print("The dashboard uses it on its next start. Device tokens (floor / folding) are unaffected.")
    return 0


def cmd_list_logins(cfg, args):
    """0.25.4: list the dashboard logins (names + roles only - never the hashes)."""
    rows = weblogin.list_logins(cfg)
    if not rows:
        print("No per-user logins set. The shared [serve] password is in use (set one with set-login).")
        return 0
    print(f"{len(rows)} dashboard login(s):")
    for user, role in rows:
        print(f"  {user:<24} {role}")
    return 0


def cmd_remove_login(cfg, args):
    """0.25.4: remove a dashboard login from config.toml (backed up + validated first)."""
    from .config import read_text_any
    user = args.user.strip()
    path = _config_path(cfg)
    if not path.exists():
        print(f"{path} not found.")
        return 1
    text = read_text_any(path)
    current = weblogin.load_logins(cfg)
    if user.lower() not in current:
        print(f"No login named '{user}' - nothing changed.")
        return 1
    # guard against lockout: removing the last 'full' (owner) login while other logins remain disables full access
    fulls = [u for u, e in current.items() if e["role"] == "full"]
    if current[user.lower()]["role"] == "full" and fulls == [user.lower()] and len(current) > 1 \
            and not getattr(args, "force", False):
        print(f"Refusing: '{user}' is the only owner (full) login, and other logins exist - removing it would lock "
              f"everyone out of full access (the shared password is disabled while logins exist). Add another "
              f"full login first, or pass --force if you really mean to.")
        return 1
    new_text, removed = weblogin.remove_login_text(text, user)
    if not removed:
        print(f"No login named '{user}' - nothing changed.")
        return 1
    backup = path.with_suffix(path.suffix + ".bak")
    backup.write_text(text, encoding="utf-8")
    path.write_text(new_text, encoding="utf-8")
    print(f"Removed dashboard login '{user}'. (Previous config saved to {backup.name}.)")
    if not weblogin.load_logins(config.load(path)):
        print("No logins remain - the shared [serve] password is active again.")
    return 0


def cmd_licence(cfg, args):
    from . import licence
    if args.action == "install":
        if not args.value:
            print("Paste the licence code (one line), then press Enter:")
            args.value = input().strip()
        st = licence.install(cfg, args.value)
        print(("Installed. " if st.allowed else "Not installed: ") + st.message)
        return 0 if st.allowed else 1
    st = licence.status(cfg)
    if args.action == "check" and args.push and (st.warning or not st.allowed):
        notify.send(cfg, "Smart Layer licence", st.message, priority="high")
    print(f"{st.state}: {st.message}")
    print(f"This server's ID: {licence.machine_id()}")
    return 0 if st.allowed else 1


def _config_warnings(cfg):
    """Plain-language warnings about .env / config gaps that otherwise only show up deep inside the dashboard loop:
    a missing dashboard password (the dashboard refuses to serve on a network host) and a missing/short ntfy topic
    when push alerts are on (pushes silently fail). Returns a list of one-line strings (empty when all is well)."""
    out = []
    sv = cfg["serve"]
    host = str(sv.get("host") or "127.0.0.1")
    if not str(sv.get("password") or ""):
        where = "network" if host not in ("127.0.0.1", "localhost") else "local-only"
        out.append(f"DASHBOARD_PASSWORD missing in .env - the dashboard has no password ({where} host '{host}'); "
                   f"it will refuse to serve on a network host. Set DASHBOARD_PASSWORD in .env (or [serve] password).")
    n = cfg["notify"]
    if "ntfy" in (n.get("channels") or []) and len(str(n.get("ntfy_topic") or "")) < 16:
        out.append("NTFY_TOPIC missing (or too short) in .env - push alerts are enabled but will fail, so pushes are "
                   "disabled. Set NTFY_TOPIC in .env to a long random name (or remove 'ntfy' from [notify] channels).")
    mw = _mapping_age_warning(cfg)                        # item S: mill mapping older than the app
    if mw:
        out.append(mw)
    return out


def _mapping_age_warning(cfg):
    """Item S: warn when the mill's ERP mapping was built for an older Smart Layer release than the one running."""
    try:
        m = erp.Mapping(cfg.path(cfg["erp"]["mapping"]))
        return m.age_warning(__version__)
    except Exception:                                     # never let a mapping-load hiccup hide the real warnings
        return None


def cmd_status(cfg, args):
    import os
    import subprocess
    from . import licence
    print(f"{PRODUCT} - {cfg['company']['name']}")
    lic = licence.status(cfg)
    print(f"  Licence     : {lic.state} - {lic.message}")
    print(f"  Server ID   : {licence.machine_id()}")
    print(f"  ERP mapping : {cfg['erp'].get('mapping')}  ({cfg['erp'].get('driver')})")
    db = cfg.path(cfg["store"]["path"])
    if db.exists():
        con = store.open_store(db)
        rows = con.execute("SELECT entity, MAX(synced_at), rows FROM sync_log GROUP BY entity ORDER BY MIN(rowid)").fetchall()
        last = max((r[1] for r in rows), default=None)
        print(f"  Last sync   : {last or 'never'}  ({db.stat().st_size / 1e6:,.1f} MB)")
        for e, when, n in rows:
            print(f"      {e:<17} {n:>9,} rows")
    else:
        print("  Last sync   : never - run  python -m smart_layer sync")
    sv = cfg["serve"]
    print(f"  Dashboard   : http://{'<this server>' if sv.get('host') == '0.0.0.0' else sv.get('host')}:{sv.get('port')}"
          f"  password {'set' if sv.get('password') else 'NOT set'}")
    print(f"  Alerts      : {', '.join(cfg['notify'].get('channels', []))}")
    chat = bool(os.environ.get("ANTHROPIC_API_KEY"))
    print(f"  Chat        : {'ready' if chat else 'not set up (no ANTHROPIC_API_KEY in .env)'}")
    if os.name == "nt":
        import ctypes
        try:
            is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        for task in ("Smart Layer Daily", "Smart Layer Morning", "Smart Layer Live", "Smart Layer Dashboard"):
            r = subprocess.run(["schtasks", "/query", "/tn", task, "/fo", "list"], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout:
                state = next((ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if ln.startswith("Status")), "unknown")
            elif not is_admin:
                # the tasks run at Highest level, so a non-elevated query cannot see them - don't cry "not installed"
                state = "can't check - run 'status' as administrator"
            else:
                state = "not installed"
            print(f"  Task        : {task} - {state}")
    for w in _config_warnings(cfg):
        print(f"  WARNING     : {w}")
    return 0


def _start_windows_tasks(cfg_path):
    """After setup (config.toml written), start the compiled product's scheduled tasks. Only for the compiled
    install, where install_tasks.ps1 sits next to config.toml; a no-op otherwise (e.g. run-from-source)."""
    import os
    if os.name != "nt":
        return
    import subprocess
    app_dir = cfg_path.parent
    script = app_dir / "install_tasks.ps1"
    if not script.exists():
        return
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                        "-AppDir", str(app_dir), "-Start"], timeout=120)
        print("Started the dashboard and the live sync (scheduled tasks).")
    except Exception as e:
        print(f"(Could not start the scheduled tasks automatically: {e})")


def main(argv=None):
    notify.force_utf8_stdout()                            # item Q: a redirected cp1252 console must not crash a push
    p = argparse.ArgumentParser(prog="smart_layer", description=PRODUCT)
    p.add_argument("-c", "--config", default="config.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    ck = sub.add_parser("check")
    ck.add_argument("--deep", action="store_true", help="also check the synced values look sane (balances, ranges, blanks)")
    s = sub.add_parser("sync")
    s.add_argument("--entities", nargs="*")
    s.add_argument("--live", action="store_true", help="quick refresh: all modules, last few days only (for the 5-minute task)")
    from . import report_registry
    r = sub.add_parser("report")
    r.add_argument("name", choices=report_registry.NAMES + ["contract"])
    r.add_argument("--contract", help="for 'report contract': the contract number")
    r.add_argument("--party", help="for 'report contract' by quality: the party code")
    r.add_argument("--quality", help="for 'report contract' by quality: combine the party's contracts of this quality")
    r.add_argument("--date")
    r.add_argument("--from", dest="from_", metavar="YYYY-MM-DD", help="range start (for period reports)")
    r.add_argument("--to", metavar="YYYY-MM-DD", help="range end / as-of date")
    r.add_argument("--csv", action="store_true")
    r.add_argument("--pdf", action="store_true")
    r.add_argument("--xlsx", action="store_true", help="also save an Excel workbook (live formulas where the report has them)")
    r.add_argument("--push", action="store_true")
    a = sub.add_parser("audit")
    a.add_argument("--date")
    a.add_argument("--month")
    a.add_argument("--csv", action="store_true")
    a.add_argument("--pdf", action="store_true")
    a.add_argument("--push", action="store_true")
    a.add_argument("--urgent", action="store_true", help="push only the urgent send-once alerts (for the 5-minute task)")
    q = sub.add_parser("ask")
    q.add_argument("question", nargs="*")
    q.add_argument("--show-sql", action="store_true")
    rs = sub.add_parser("run-scheduled")                 # item B4: weekly/monthly jobs with catch-up
    rs.add_argument("--date", help="treat this as 'today' (for testing / a manual catch-up)")
    rs.add_argument("--push", action="store_true")
    im = sub.add_parser("install-mapping")               # item S: back up + replace the mill's ERP mapping
    im.add_argument("file", help="the new mapping package (.map that the mill was sent, or a .toml)")
    sub.add_parser("serve")
    sub.add_parser("notify-changes")                     # live-sync pushes: new production + OGP fabric
    fo = sub.add_parser("folding")                        # 0.24 Folding: run the pipeline / seed demo / import the sheet
    fo.add_argument("--seed-demo", action="store_true", dest="seed_demo", help="seed synthetic demo readings")
    fo.add_argument("--import", dest="import_sheet", help="one-time import of the approved Piece Log (xlsx/csv export)")
    fo.add_argument("--retry-failed", action="store_true", dest="retry_failed",
                    help="re-queue photos marked 'failed' so the next tick reads them again (e.g. after a model change)")
    fo.add_argument("--since", help="with --retry-failed: only photos captured on or after this date (YYYY-MM-DD)")
    fo.add_argument("--reclassify", action="store_true", dest="reclassify",
                    help="re-run the checks over the existing readings and rebuild the rolls (no photo reads / no Gemini)")
    fo.add_argument("--redate", action="store_true", dest="redate",
                    help="re-apply the arrival-year date rule to existing readings (idempotent; skips owner-edited rows)")
    ga = sub.add_parser("gate")                           # 0.24 Gate: run the pipeline / seed demo
    ga.add_argument("--seed-demo", action="store_true", dest="seed_demo", help="seed synthetic demo gate reads")
    gapp = sub.add_parser("gate-app")                     # item 20: the gate-app one-time sheet import / daily PDF
    gapp.add_argument("action", choices=["import-sheet", "daily"], help="import-sheet = one-time import of the old sheet; daily = build today's PDF")
    gapp.add_argument("--date")
    gapp.add_argument("--force", action="store_true", help="re-import even after the cut-over date")
    mg = sub.add_parser("morning")
    mg.add_argument("--date")
    ns = sub.add_parser("night-sensor")
    ns.add_argument("--date")
    wc = sub.add_parser("weft-check")
    wc.add_argument("--date")
    d = sub.add_parser("dashboard")
    d.add_argument("--date")
    d.add_argument("--out")
    sub.add_parser("schema")
    sub.add_parser("check-ocr")                           # 0.24: verify the Folding/Gate Google libs are bundled
    sub.add_parser("check-drive")                         # 0.25.1: verify the Drive service builds offline (discovery doc bundled)
    apr = sub.add_parser("autoprofile")
    apr.add_argument("--write-draft", metavar="PATH", help="write a draft mapping .toml (for an ERP with no known profile)")
    sub.add_parser("setup")
    sub.add_parser("machine-id")
    lt = sub.add_parser("logtrim")
    lt.add_argument("path")
    lt.add_argument("--max-mb", type=float, default=5)
    lt.add_argument("--keep-mb", type=float, default=1)
    lc = sub.add_parser("licence")
    lc.add_argument("action", choices=["show", "install", "check"])
    lc.add_argument("value", nargs="?", help="licence file or code (install)")
    lc.add_argument("--push", action="store_true")
    sub.add_parser("status")
    g = sub.add_parser("grants")
    g.add_argument("--user", default="smartlayer_ro")
    g.add_argument("--missing", action="store_true", help="print only GRANT lines for tables the ERP user cannot yet read")
    spw = sub.add_parser("set-password")
    spw.add_argument("--var", default="ERP_PASSWORD", help="the .env variable to set (default ERP_PASSWORD)")
    sub.add_parser("approvals-consent")                   # 0.25.2: the owner's one-time Drive OAuth consent on this PC
    at = sub.add_parser("approvals-test")                 # 0.25.2: sign one doc into test_folder_id (live check)
    at.add_argument("doc_type")
    at.add_argument("erp_no")
    sl = sub.add_parser("set-login")                      # 0.25.4: per-user dashboard login (role + hashed password)
    sl.add_argument("user")
    sl.add_argument("--role", required=True, choices=list(weblogin.ROLES))
    sub.add_parser("list-logins")                         # 0.25.4: list dashboard logins (names + roles only)
    rl = sub.add_parser("remove-login")
    rl.add_argument("user")
    rl.add_argument("--force", action="store_true", help="allow removing the last owner (full) login (risks lockout)")
    args = p.parse_args(argv)
    args.config = _resolve_config(args.config)
    if args.cmd == "schema":
        print(schema.describe())
        return 0
    if args.cmd == "machine-id":
        from .licence import machine_id
        print(machine_id())
        return 0
    if args.cmd == "check-ocr":                           # 0.24: confirm the frozen exe bundles the Folding/Gate libs
        missing = []
        for mod in ("google.genai", "google.oauth2.service_account", "googleapiclient.discovery"):
            try:
                __import__(mod)
            except Exception as ex:                        # noqa: BLE001 - report any import failure
                missing.append(f"{mod} ({type(ex).__name__}: {ex})")
        if missing:
            print("OCR libraries MISSING: " + "; ".join(missing))
            return 1
        print("OCR libraries OK: google.genai, google.oauth2, googleapiclient all import.")
        return 0
    if args.cmd == "check-drive":                        # 0.25.1: the Drive service must CONSTRUCT offline in the
        try:                                             # frozen exe - build() needs the bundled discovery doc
            from googleapiclient.discovery import build   # (googleapiclient/discovery_cache/documents/drive.v3.json).
            build("drive", "v3", developerKey="dummy", static_discovery=True, cache_discovery=False)
        except Exception as ex:                          # noqa: BLE001 - any failure means the doc is not bundled
            print(f"Drive service FAILED to build offline: {type(ex).__name__}: {ex}")
            return 1
        print("Drive service OK: built drive v3 offline from the bundled discovery document.")
        return 0
    if args.cmd == "logtrim":                            # no config needed: logs exist before setup runs
        from .logs import trim_log
        trim_log(args.path, int(args.max_mb * 1024 * 1024), int(args.keep_mb * 1024 * 1024))
        return 0
    if args.cmd == "setup":
        from pathlib import Path

        from .setup_wizard import run
        cfg_path = run(Path(args.config).resolve().parent)
        cfg = config.load(cfg_path)
        print("\nAnalysing the ERP (reading its tables once) ...")
        try:
            from . import autoprofile, erp as _erp
            con, _ = _erp.connect(cfg["erp"], cfg.base_dir)
            pr = autoprofile.profile(con, cfg["erp"].get("driver", "sqlite"))
            if pr["recognised"]:
                print(f"  Recognised: {pr['label']} ({pr['confidence']:.0%}). Using mappings/{pr['mapping']} - no tuning needed.")
            else:
                print(f"  New ERP ({pr['tables']} tables). To start a mapping:  SmartLayer.exe autoprofile --write-draft mymill.toml")
        except Exception as ex:
            print(f"  (Auto-profile skipped: {ex})")
        print("\nTesting the connection to the ERP ...")
        rc = cmd_check(cfg, args)
        if rc == 0:                                      # ERP reachable: do the first sync now so the dashboard has data
            print("\nDoing the first sync from the ERP (this can take a few minutes) ...")
            try:
                from .licence import require
                require(cfg)
                cmd_sync(cfg, argparse.Namespace(live=False, entities=None))
                print("\nSetup complete. Open the dashboard:  http://localhost:8080")
            except SystemExit as e:                      # usually: licence not installed yet
                print(f"\nFirst sync not done yet: {e}")
                print("Open the dashboard (http://localhost:8080), install the licence, then run:  SmartLayer.exe sync")
            except Exception as e:
                print(f"\nFirst sync could not finish: {e}\nYou can run it later with:  SmartLayer.exe sync")
        _start_windows_tasks(cfg_path)                   # config.toml now exists - start the dashboard + live sync
        input("\nPress Enter to close this window.")      # keep the console open so the owner can read the result
        return rc
    cfg = config.load(args.config)
    if args.cmd in ("sync", "report", "audit", "ask", "notify-changes", "morning", "night-sensor", "weft-check",
                    "run-scheduled", "folding", "gate"):
        from .licence import require                      # licence can be installed from its own Licence screen
        require(cfg)
    return {"check": cmd_check, "sync": cmd_sync, "report": cmd_report, "audit": cmd_audit, "ask": cmd_ask, "serve": cmd_serve,
            "dashboard": cmd_dashboard, "autoprofile": cmd_autoprofile, "notify-changes": cmd_notify_changes,
            "morning": cmd_morning, "night-sensor": cmd_night_sensor, "weft-check": cmd_weft_check,
            "run-scheduled": cmd_run_scheduled, "folding": cmd_folding, "gate": cmd_gate, "gate-app": cmd_gate_app,
            "status": cmd_status, "grants": cmd_grants, "licence": cmd_licence,
            "install-mapping": cmd_install_mapping,
            "approvals-consent": cmd_approvals_consent, "approvals-test": cmd_approvals_test,
            "set-login": cmd_set_login, "list-logins": cmd_list_logins, "remove-login": cmd_remove_login,
            "set-password": cmd_set_password}[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
