"""The approval ACTION path: tie the pure state engine to the ERP print (reports), the signature/QR stamp (sign) and
the owner's Drive (drive). Kept out of engine.py so the engine stays pure state.

On Approve: fetch the EXACT ERP print read-only, stamp the signature + a QR of the approval snapshot, upload the
signed PDF to the owner's Drive, then record the snapshot hash + Drive reference and finalise the version. On a later
sync, recheck() re-hashes the live ERP fields and flips an approved doc to 'changed' if the ERP was edited after
signing. Every outward effect (ERP fetch, stamp, Drive) is injectable, so the whole path is unit-tested offline."""

import re

from . import engine, reports, sign, drive as drivemod, veriflog

_DATE_KEY = re.compile(r"^\d{4}-\d{2}-\d{2}$")             # an erp_no that is itself a date (date-keyed doc types)


def _dmy(iso):
    """A YYYY-MM-DD date shown dd/mm/yyyy (owner date rule); anything else is returned unchanged."""
    s = str(iso or "")[:10]
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else str(iso or "")


def _approve_stamp_time():
    """The approve time for the stamp caption: 'dd/mm/yyyy hh:mm AM/PM' in Asia/Karachi (the mill's clock)."""
    from datetime import datetime
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Asia/Karachi"))
    except Exception:
        now = datetime.now()
    return now.strftime("%d/%m/%Y %I:%M %p")


class ApprovalError(Exception):
    pass


def _today():
    from datetime import date
    return date.today().isoformat()


# ---- owner push (reuse Smart Layer's existing ntfy channel via the outbox) -------------------

def _dash_url(cfg, doc_type=None, erp_no=None):
    """The approvals screen URL for the push click, opening on one doc when given. Uses the same dashboard_url the
    other Smart Layer pushes use; None when none is configured (the push still goes, just without a click)."""
    base = str((cfg["notify"].get("dashboard_url") if hasattr(cfg["notify"], "get") else "")
               or (cfg["serve"].get("url") if hasattr(cfg["serve"], "get") else "") or "").rstrip("/")
    if not base:
        return None
    u = base + "/approvals"
    if doc_type and erp_no is not None:
        from urllib.parse import quote
        u += f"?type={quote(str(doc_type))}&no={quote(str(erp_no))}"
    return u


def notify_final(con, cfg, doc_type, erp_no, row):
    """When an URGENT (outward) doc is marked Final, push the owner high-priority with a click that opens the
    approvals screen on it. Idempotent on the doc (outbox dedup). Returns True if a push was queued."""
    if not row or not row.get("urgent"):
        return False
    from .. import outbox
    code = row.get("drive_code") or f"{doc_type} {erp_no}"
    body = (str(row.get("summary") or "").strip() or f"{doc_type} {erp_no}") + " - tap to review and approve."
    return outbox.queue(con, f"appr-final-{doc_type}-{erp_no}", f"Approval needed: {code}", body,
                        priority="high", click=_dash_url(cfg, doc_type, erp_no), tags="pencil")


def reminders(con, cfg):
    """Sweep for URGENT docs still at 'final' longer than [approvals].reminder_minutes since they were sent, and
    re-push once (reminded_at guards a second). Called on the live sync tick. Returns the number pushed."""
    from datetime import datetime, timedelta
    from .. import outbox
    mins = int(cfg["approvals"].get("reminder_minutes", 30) or 30)
    cutoff = (datetime.now() - timedelta(minutes=mins)).isoformat(sep=" ", timespec="seconds")
    rows = con.execute("SELECT doc_type, erp_no, sent_at FROM approvals WHERE state='final' AND urgent=1 "
                       "AND reminded_at IS NULL AND sent_at IS NOT NULL AND sent_at <= ?", (cutoff,)).fetchall()
    n = 0
    for doc_type, erp_no, sent_at in rows:
        if outbox.queue(con, f"appr-remind-{doc_type}-{erp_no}", f"Still waiting: {doc_type} {erp_no}",
                        f"An urgent approval sent {sent_at} is still unsigned.", priority="high",
                        click=_dash_url(cfg, doc_type, erp_no), tags="hourglass"):
            with con:
                con.execute("UPDATE approvals SET reminded_at=? WHERE doc_type=? AND erp_no=? AND state='final'",
                            (datetime.now().isoformat(sep=" ", timespec="seconds"), doc_type, erp_no))
            n += 1
    return n


def send_for_approval(con, cfg, mapping, doc_type, erp_no, who, role, final=True, urgent=None, notify=True):
    """Sender action: mark a doc Final (ready for the owner) or Pending. Enforces the send role, carries the urgent
    flag, and on a Final of an urgent doc queues the owner push. Returns the approval row.

    urgent: the sender may tick "Urgent" when sending (owner's choice: urgent = type/row-urgent OR sender-marked). It
    is OR'd with the type/row flag, so a type-urgent doc can never be un-urgented by leaving the box unticked; passing
    None (the default) just keeps the type/row flag.
    notify: a single send pushes immediately (default); a bulk send passes notify=False and sends ONE combined push
    for the whole batch instead of one per doc."""
    doctype_cfg = _doctype(mapping, doc_type)
    if not engine.can_send(doctype_cfg, role):
        raise ApprovalError(f"role {role!r} may not send {doc_type}")
    row = find_row(con, doctype_cfg, erp_no)
    if not row:
        raise ApprovalError(f"{doc_type} {erp_no}: not in the current ERP listing")
    erp_date = str(row.get("erp_date") or "")[:10]
    urgent = bool(row.get("urgent")) or bool(urgent)       # OR: never clears a type/row-urgent doc
    if final:
        cur = engine.current(con, doc_type, erp_no)
        if cur and cur["state"] in ("approved", "pending_approve"):
            raise ApprovalError(f"{doc_type} {erp_no} is already approved - withdraw it first to re-send")
        nd = int(cfg["approvals"].get("snapshot_round", 3) or 3)            # the ERP snapshot AT SEND, to catch later edits
        sent_hash = engine.snapshot_hash(snapshot_fields(row), nd)
        r = engine.mark_final(con, doc_type, erp_no, erp_date, who, urgent=urgent, sent_hash=sent_hash)
        if notify:
            notify_final(con, cfg, doc_type, erp_no, {**row, "urgent": urgent})   # push on the EFFECTIVE flag (sender-marked too)
        return r
    return engine.mark_pending(con, doc_type, erp_no, erp_date, who, urgent=urgent)


def send_batch(con, cfg, mapping, items, who, role, urgent=None):
    """Bulk send: mark many docs Final in ONE server-side job, in order, each through the same send_for_approval path
    (same role check, find_row, urgent OR, idempotency) as a single send — but with per-doc pushes suppressed and ONE
    combined owner push at the end. items = [{doc_type|type, erp_no|no}, ...]. A doc already final/awaiting/approved is
    SKIPPED (idempotent, so a double-click is a no-op); a doc that errors is recorded under 'failed' and never stops the
    rest. Returns {ok, total, sent, skipped, failed:[{doc_type,erp_no,reason}], skipped_detail:[...], by_type:{name:n}}."""
    sent, skipped, failed, by_type = [], [], [], {}
    any_urgent = False
    seen = set()
    for it in items or []:
        dt = str((it.get("doc_type") if isinstance(it, dict) else "") or (it.get("type") if isinstance(it, dict) else "")).strip()
        no = str((it.get("erp_no") if isinstance(it, dict) else "") or (it.get("no") if isinstance(it, dict) else "")).strip()
        key = dt + "|" + no
        if not dt or not no or key in seen:                # ignore blanks and duplicate entries in the same request
            continue
        seen.add(key)
        name = doctype_name((getattr(mapping, "approvals", {}) or {}).get(dt), dt)
        try:
            cur = engine.current(con, dt, no)
            if cur and cur["state"] in ("final", "pending_approve", "approved"):
                skipped.append({"doc_type": dt, "erp_no": no, "reason": "already sent"})
                continue
            r = send_for_approval(con, cfg, mapping, dt, no, who, role, final=True, urgent=urgent, notify=False)
            sent.append({"doc_type": dt, "erp_no": no})
            by_type[name] = by_type.get(name, 0) + 1
            if r and r.get("urgent"):
                any_urgent = True
        except ApprovalError as e:
            failed.append({"doc_type": dt, "erp_no": no, "reason": str(e)})
        except Exception as e:                             # one bad doc never stops the batch
            failed.append({"doc_type": dt, "erp_no": no, "reason": f"{type(e).__name__}: {e}"[:200]})
    if sent:
        _notify_batch(con, cfg, who, by_type, len(sent), any_urgent)
    return {"ok": True, "total": len(seen), "sent": len(sent), "skipped": len(skipped),
            "failed": failed, "skipped_detail": skipped, "by_type": by_type}


def _notify_batch(con, cfg, who, by_type, n, any_urgent):
    """ONE combined owner push for a bulk send: 'Rauf sent 30 documents for approval: 12 IGP Store, 10 Yarn Issue, …'.
    Priority high when any doc in the batch is urgent. Each batch gets its own dedup key (a re-sent batch skips every
    doc, so no second push fires)."""
    from .. import outbox
    parts = ", ".join(f"{c} {nm}" for nm, c in sorted(by_type.items(), key=lambda kv: -kv[1]))
    sender = str(who or "").strip() or "A sender"
    title = f"{sender} sent {n} document{'s' if n != 1 else ''} for approval"
    body = (parts + " - tap to review and approve.") if parts else "Tap to review and approve."
    key = "appr-batch-" + engine._now().replace(" ", "T").replace(":", "")   # per-batch, time-based
    return outbox.queue(con, key, title, body,
                        priority=("high" if any_urgent else "default"), click=_dash_url(cfg), tags="pencil")


def snapshot_fields(row):
    """The ERP fields whose change (after signing) means the doc was edited. The WHOLE list row is hashed, summary
    included: the summary string carries the doc's quantities (bags, metres, item count ...), so a correction to the
    ERP changes it and is caught. erp_no / drive_* are stable, so they never trigger a false 'changed'."""
    return dict(row or {})


def find_row(con, doctype_cfg, erp_no):
    """The current ERP listing row for one document (its params, expect, dates, drive_folder/code), or None."""
    for r in engine.run_list(con, doctype_cfg):
        if str(r.get("erp_no")) == str(erp_no):
            return r
    return None


def _doctype(mapping, doc_type):
    cfg = (getattr(mapping, "approvals", {}) or {}).get(doc_type)
    if not cfg:
        raise ApprovalError(f"unknown doc type {doc_type!r}")
    return cfg


def approve(con, cfg, mapping, doc_type, erp_no, who, *,
            fetch_fn=None, stamp_fn=None, drive_obj=None, signature=None):
    """Owner approves one document. Returns the updated approval row. Hooks (default to the real modules):
      fetch_fn(doctype_cfg, base, row) -> (pdf_bytes, url)
      stamp_fn(pdf, sig_png, payload, stamp_cfg) -> (signed_bytes, placement)
      drive_obj = an approvals.drive.Drive (or in-memory fake)
      signature = signature PNG bytes (else read from [approvals].signature_file)."""
    acfg = cfg["approvals"]
    doctype_cfg = _doctype(mapping, doc_type)
    cur = engine.current(con, doc_type, erp_no)
    if not cur:
        raise ApprovalError(f"{doc_type} {erp_no}: nothing to approve (no approval row)")
    if cur["state"] not in ("final", "pending_approve"):   # only a doc awaiting signature may be signed - never re-sign
        raise ApprovalError(f"{doc_type} {erp_no}: not awaiting signature (state {cur['state']})")
    row = find_row(con, doctype_cfg, erp_no)
    if not row:
        raise ApprovalError(f"{doc_type} {erp_no}: not in the current ERP listing")

    version = int(cur["version"] or 1)
    nd = int(acfg.get("snapshot_round", 3) or 3)
    snap = snapshot_fields(row)
    snap_hash = engine.snapshot_hash(snap, nd)
    snap_json = engine.canon(snap, nd)
    erp_date = str(row.get("erp_date") or "")[:10]
    sent_hash = cur.get("sent_hash")                       # 0.25.10: refuse to sign content that changed after it was sent
    if sent_hash and sent_hash != snap_hash:
        raise ApprovalError(f"{doc_type} {erp_no}: changed since sent — open it")

    # 1. the exact ERP print, read-only (whitelisted to this type's report + params); keep only the signed page(s)
    base = acfg.get("rwservlet_base") or ""
    if fetch_fn:
        pdf, _url = fetch_fn(doctype_cfg, base, row)
    else:
        pdf, _url = reports.fetch_for_doctype(doctype_cfg, base, row,
                                              timeout=int(acfg.get("fetch_timeout", 90) or 90))
    pdf = sign.keep_pages(pdf, doctype_cfg.get("keep_pages"))

    # 2. stamp signature + QR
    if signature is None:
        sigfile = acfg.get("signature_file") or ""
        if not sigfile:
            raise ApprovalError("no [approvals].signature_file configured")
        from pathlib import Path
        signature = Path(cfg.path(sigfile) if hasattr(cfg, "path") else sigfile).read_bytes()
    payload = sign.build_qr_payload(doc_type, erp_no, erp_date, version, snap_hash)
    # identity for the signed file + the stamp caption's Ref (tail = '<drive_code>-<yyyymmdd>', same as the Drive desc)
    code = str(row.get("drive_code") or f"{doc_type}-{erp_no}")
    display = row_name(doctype_cfg, doc_type, row)                   # per-row doc_name / type name
    printed = str(row.get("doc_no") or row.get("printed_no") or _printed_no(erp_no) or "")
    name, tail = drivemod.signed_name(display, printed, erp_date, code, version=version)
    # a random public verify code for this signed version; the QR points at the public verify page when configured
    vcode = engine.new_verify_code()
    stamp_time = _approve_stamp_time()
    signed, _placement = (stamp_fn or sign.stamp_pdf)(
        pdf, signature, payload, dict(doctype_cfg.get("stamp") or {}),
        signer=str(acfg.get("signer_name") or ""), approved_at=stamp_time, ref=tail,
        qr_content=(veriflog.verify_url(cfg, vcode) or None))
    _sign_how = (_placement or {}).get("how") if isinstance(_placement, dict) else None

    # 3. file into the owner's Drive
    dv = drive_obj
    if dv is None:
        dv, err = drivemod.service(cfg)
        if dv is None:
            raise ApprovalError(f"owner Drive not available: {err}")
    root_id = _root_id(acfg)                                         # test_folder_id overrides approved_folder_id while set
    if not root_id:
        raise ApprovalError("no [approvals].approved_folder_id configured")
    folder = str(row.get("drive_folder") or "")
    replaced_as = drivemod.replaced_name(display, printed, erp_date, version - 1) if version > 1 else None
    res = drivemod.file_signed_pdf(dv, root_id, folder, signed, name, tail,
                                   archive_folder=(acfg.get("archive_folder") or "Archive"),
                                   replace=(version > 1), replaced_as=replaced_as)

    # 4. record the snapshot + Drive ref + the verify code, finalise this version (qr_payload keeps the full JSON)
    r = engine.record_approval(con, doc_type, erp_no, snap_hash, snap_json,
                               res["file_id"], res["name"], sign.qr_text(payload), who, verify_code=vcode,
                               sign_how=_sign_how)
    # 5. best-effort: append a row to the public Verification Log sheet. A failure MUST NOT undo the approve (the doc
    #    is signed + filed); sync_pending() retries unlogged rows on the next sync.
    _log_verification(con, cfg, doc_type, erp_no, display, printed, erp_date, who, stamp_time, vcode, "APPROVED")
    # 0.25.16: once the daily production approval is signed, LOCK its form links (re-linking was open until now).
    try:
        from ..folding import linking as _flink
        if _flink.is_link_doctype(cfg, doc_type):
            _flink.lock_for_doc(con, cfg, erp_no, True, who=who, role="system")
    except Exception:
        pass
    return r


def _log_verification(con, cfg, doc_type, erp_no, display, printed, erp_date, who, approved_at, vcode, status):
    """Append one approved row to the owner's Verification Log sheet, best-effort. Marks verify_logged=1 on success;
    on any failure it is swallowed and left for sync_pending() to retry. No-op when the feature is not configured."""
    # keep the display name + printed no on the row so a retried append logs the SAME identity a scanner expects (not
    # the raw doc_type / a blank number). Stored even when the feature is off, so turning it on later still has them.
    with con:
        con.execute("UPDATE approvals SET verify_type=?, verify_no=? WHERE doc_type=? AND erp_no=? AND verify_code=?",
                    (display, printed, doc_type, erp_no, vcode))
    if not veriflog.enabled(cfg):
        return
    try:
        svc, err = veriflog.service(cfg)
        if not svc:
            return
        veriflog.ensure_header(svc, cfg["approvals"].get("verification_sheet_id"))
        veriflog.append(svc, cfg["approvals"].get("verification_sheet_id"),
                        veriflog.row_values(vcode, display, printed, erp_date, who, approved_at, status))
        with con:
            con.execute("UPDATE approvals SET verify_logged=1 WHERE doc_type=? AND erp_no=? AND verify_code=?",
                        (doc_type, erp_no, vcode))
    except Exception:
        pass                                               # never block the approve; sync_verifications() will retry


def _dmy_time(iso):
    """A stored ISO timestamp shown 'dd/mm/yyyy hh:mm AM/PM' (owner date rule), for a reconstructed log row."""
    from datetime import datetime
    s = str(iso or "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:len("2026-12-20 09:15:00")], fmt).strftime("%d/%m/%Y %I:%M %p")
        except ValueError:
            continue
    return _dmy(iso)


def sync_verifications(con, cfg):
    """Retry the Verification Log append for approved rows whose earlier write failed (verify_logged=0). Best-effort,
    bounded; returns the count newly logged. No-op when the feature is off. It reuses the display name + printed no
    stored on the row at approve time (verify_type / verify_no), so a retried row reads the same identity as a
    first-try one (falling back to the doc_type only if those were never stored)."""
    if not veriflog.enabled(cfg):
        return 0
    rows = con.execute("SELECT doc_type, erp_no, verify_code, decided_by, decided_at, erp_date, verify_type, verify_no "
                       "FROM approvals WHERE state='approved' AND COALESCE(verify_logged,0)=0 AND verify_code IS NOT NULL "
                       "AND verify_code!='' ORDER BY id LIMIT 50").fetchall()
    if not rows:
        return 0
    svc, _err = veriflog.service(cfg)
    if not svc:
        return 0
    sid = cfg["approvals"].get("verification_sheet_id")
    try:
        veriflog.ensure_header(svc, sid)
    except Exception:
        return 0
    n = 0
    for dt, no, vcode, who, decided_at, erp_date, vtype, vno in rows:
        try:
            veriflog.append(svc, sid, veriflog.row_values(vcode, (vtype or dt), (vno or ""), erp_date, who,
                                                          _dmy_time(decided_at), "APPROVED"))
            with con:
                con.execute("UPDATE approvals SET verify_logged=1 WHERE doc_type=? AND erp_no=? AND verify_code=?",
                            (dt, no, vcode))
            n += 1
        except Exception:
            break                                          # sheet is down; stop and retry on the next sync
    return n


def _reconcile_status(cfg, verify_code, status):
    """Best-effort: set a signed version's row in the Verification Log to WITHDRAWN / CHANGED. Swallows every error
    (the status in the sheet is a convenience; the signed PDF and the approve record are the source of truth)."""
    if not (veriflog.enabled(cfg) and str(verify_code or "").strip()):
        return
    try:
        svc, err = veriflog.service(cfg)
        if svc:
            veriflog.set_status(svc, cfg["approvals"].get("verification_sheet_id"), verify_code, status)
    except Exception:
        pass


def board(con, cfg, mapping, role):
    """The screen data for a login. For each LIVE doc type the role may see (sender = a type whose send_role matches;
    owner/full = every live type), returns {doc_type, category, send_role, urgent, on_demand, rows, summary,
    backfill}. rows = the merged ERP listing + approval state (engine.queue); summary buckets them (waiting / signed /
    changed / pending); backfill = unsigned docs dated before [approvals].start_date (the pre-start backlog, shown
    once so it is not lost). An on_demand type (Store-Sale) is returned too, flagged, so the sender UI offers it per
    source doc rather than filling the queue."""
    acfg = cfg["approvals"]
    reg = getattr(mapping, "approvals", {}) or {}
    owner = role in ("full", "owner")
    out = []
    for doc_type, dc in reg.items():
        if not engine.is_live(acfg, doc_type):
            continue
        if not (owner or engine.can_send(dc, role)):
            continue
        rows = engine.queue(con, acfg, doc_type, engine.run_list(con, dc), dc)
        # pre_start only groups the SENDER's untouched backlog. Once a pre-start doc is acted on (Final, sent back,
        # approved, changed, withdrawn, awaiting), it must show on the live board for everyone (esp. the owner) - else
        # it would vanish from both lists. So live = anything not pre_start OR any pre_start row past 'pending';
        # backfill = only the still-'pending' pre_start rows (shown once so the sender can send them).
        live_rows = [r for r in rows if not r.get("pre_start") or r.get("state") != "pending"]
        backfill = [r for r in rows if r.get("pre_start") and r.get("state") == "pending"]
        name = doctype_name(dc, doc_type)
        for r in (live_rows + backfill):                  # enrich each card: a readable title + its comment digest
            r["name"] = row_name(dc, doc_type, r)         # per-row doc_name (GP_YARN/FAB_GP) else the type name
            r["title"] = card_title(dc, doc_type, r)
            r["comments"] = engine.comment_digest(con, doc_type, r["erp_no"])
        out.append({"doc_type": doc_type, "name": name, "category": str(dc.get("category") or ""),
                    "send_role": dc.get("send_role"), "urgent": engine.is_urgent(dc),
                    "on_demand": engine.is_on_demand(dc), "rows": live_rows,
                    "summary": engine.summary(live_rows), "backfill": backfill})
    return out


def doctype_name(dc, doc_type):
    """The human display name for a doc type: the mapping's `name`, else a tidied form of the key (GP_YARN -> Gp Yarn)."""
    return str((dc or {}).get("name") or str(doc_type).replace("_", " ").title())


def row_name(dc, doc_type, row):
    """The display name for ONE document: the per-row doc_name from the list SQL when present (e.g. GP_YARN rows are
    'Yarn Received' / 'Yarn Outward' / ...), else the doc type's mapping name, else a tidied key."""
    return str((row or {}).get("doc_name") or "").strip() or doctype_name(dc, doc_type)


def card_title(dc, doc_type, row):
    """A full readable card title from generic fields: '<name> - <printed no> - <date> - <summary>'. The date is kept
    ISO here; the UI (and the dd/mm/yyyy pass) formats it. Missing parts are simply left out."""
    no = str(row.get("doc_no") or row.get("printed_no") or _printed_no(row.get("erp_no")) or "").strip()
    parts = [row_name(dc, doc_type, row)]
    if no:
        parts.append(no)
    if row.get("erp_date"):
        parts.append(_dmy(row["erp_date"]))               # dd/mm/yyyy (owner date rule), not ISO, inside the title
    if row.get("summary"):
        parts.append(str(row["summary"]))
    return " - ".join(parts)


def _printed_no(erp_no):
    """Pull the human document number out of an erp_no like 'IGP_YARN-626-20261212' -> '626' (middle segment). For a
    DATE-KEYED doc type the erp_no IS a date (2026-12-20); it has no printed number, so return '' rather than wrongly
    picking the month out of the middle segment."""
    s = str(erp_no or "")
    if _DATE_KEY.match(s):
        return ""
    bits = s.split("-")
    return bits[1] if len(bits) >= 3 else (bits[0] if bits else "")


def comment(con, cfg, mapping, doc_type, erp_no, who, role, text):
    """Add a comment to a document's thread. The owner (full) may comment on any doc; a sender only on doc types its
    role may send (enforced here, server-side). The owner's free comment is a 'note'; a sender's is a 'reply'. Returns
    the new comment and the full thread. Allowed in any state, including after signing (the thread is permanent)."""
    dc = _doctype(mapping, doc_type)
    owner = role in ("full", "owner")
    if not owner and not engine.can_send(dc, role):
        raise ApprovalError(f"role {role!r} may not comment on {doc_type}")
    if not str(text or "").strip():
        raise ApprovalError("a comment is required")
    cur = engine.current(con, doc_type, erp_no)
    kind = "note" if owner else "reply"
    c = engine.add_comment(con, doc_type, erp_no, who, role, kind, text, version=(cur["version"] if cur else None))
    return {"ok": bool(c), "comment": c, "thread": engine.comments(con, doc_type, erp_no)}


def sendback(con, cfg, mapping, doc_type, erp_no, reason, who, kind="correction"):
    """Owner action (gated server-side): send a doc back as a 'correction' (fix in the ERP + re-send) or a 'question'
    (the sender only answers). A reason is required; it is recorded on the row and in the permanent thread."""
    _doctype(mapping, doc_type)
    if not str(reason or "").strip():
        raise ApprovalError("a reason is required to send back")
    r = engine.send_back(con, doc_type, erp_no, str(reason)[:500], who, kind=kind, role="full")
    if not r:
        raise ApprovalError(f"{doc_type} {erp_no}: nothing to send back")
    if isinstance(r, dict) and r.get("blocked"):
        if r.get("state") == "sent_back":
            raise ApprovalError(f"{doc_type} {erp_no}: already returned — waiting for the sender to re-send")
        raise ApprovalError(f"{doc_type} {erp_no}: cannot be sent back now (state {r.get('state')})")
    try:    # 0.25.16: a rejected/returned production doc leaves its form links UNLOCKED so they can be fixed
        from ..folding import linking as _flink
        if _flink.is_link_doctype(cfg, doc_type):
            _flink.lock_for_doc(con, cfg, erp_no, False, who=who, role="system")
    except Exception:
        pass
    return r


def overview(con, cfg, mapping, role):
    """Approvals overview for a login: count tiles, a by-doc-type table, and the urgent (outward) items on top. A
    sender sees only their own doc types. Dates kept ISO; the UI formats them dd/mm/yyyy."""
    from datetime import date, timedelta
    b = board(con, cfg, mapping, role)
    today = date.today()
    wk, mo = (today - timedelta(days=7)).isoformat(), today.replace(day=1).isoformat()
    tiles = {"waiting": 0, "waiting_urgent": 0, "returned": 0, "pending": 0, "sent_back_correction": 0,
             "sent_back_question": 0, "changed": 0, "signed_today": 0, "signed_week": 0, "signed_month": 0,
             "withdrawn": 0}
    by_type, urgent = [], []
    for t in b:
        per = {"doc_type": t["doc_type"], "name": t["name"], "waiting": 0, "pending": 0, "signed_month": 0,
               "oldest_waiting": None}
        for r in t["rows"]:
            s, when = r.get("state"), str(r.get("signed_at") or "")[:10]
            # Waiting = still the owner's to sign (final / in the undo window). A sent-back doc has LEFT waiting: it is
            # the sender's to re-send, and shows under Returned instead.
            if s in ("final", "pending_approve"):
                tiles["waiting"] += 1
                per["waiting"] += 1
                if r.get("urgent"):
                    tiles["waiting_urgent"] += 1
                    urgent.append({"doc_type": t["doc_type"], "name": t["name"], "title": r.get("title"),
                                   "erp_no": r["erp_no"], "erp_date": r.get("erp_date"), "state": s})
                od = str(r.get("erp_date") or "")[:10]
                if od and (per["oldest_waiting"] is None or od < per["oldest_waiting"]):
                    per["oldest_waiting"] = od
            if s == "sent_back":
                tiles["returned"] += 1
                kind = (r.get("comments") or {}).get("sendback_kind")
                tiles["sent_back_question" if kind == "question" else "sent_back_correction"] += 1
            elif s == "pending":
                tiles["pending"] += 1
                per["pending"] += 1
            elif s == "changed":
                tiles["changed"] += 1
            elif s == "withdrawn":
                tiles["withdrawn"] += 1
            elif s == "approved":
                if when >= mo:
                    tiles["signed_month"] += 1
                    per["signed_month"] += 1
                if when >= wk:
                    tiles["signed_week"] += 1
                if when == today.isoformat():
                    tiles["signed_today"] += 1
        by_type.append(per)
    urgent.sort(key=lambda u: str(u.get("erp_date") or ""))
    return {"ok": True, "role": role, "tiles": tiles, "by_type": by_type, "urgent": urgent}


def _root_id(acfg):
    return acfg.get("test_folder_id") or acfg.get("approved_folder_id") or ""


# ---- 10-second undo window -------------------------------------------------------------------

def request_approve(con, cfg, mapping, doc_type, erp_no, who):
    """Owner tapped Approve: enter the undo window (no Drive, no push, no record yet). The server schedules the real
    approve after [approvals].undo_seconds; undo() cancels it. Returns the row (state 'pending_approve')."""
    _doctype(mapping, doc_type)
    r = engine.start_approve(con, doc_type, erp_no, who)
    if not r:
        raise ApprovalError(f"{doc_type} {erp_no}: not in a state that can be approved")
    return r


def undo(con, doc_type, erp_no):
    """Tap Undo within the window: the doc returns to waiting; nothing was signed or uploaded."""
    return engine.undo_approve(con, doc_type, erp_no)


def request_approve_batch(con, cfg, mapping, items, who):
    """0.25.10 (owner): bulk approve. Enter the undo window for many awaiting docs at once. Each goes through the same
    start_approve path as a single tap (the heavy fetch/stamp/Drive still happens later, once, per doc, in
    finalize_due). Rules: an already approved / sent_back / withdrawn doc is skipped; a 'changed' doc is NOT approved
    and is listed for the owner to open individually; a doc already in the window (pending_approve) counts as
    requested. Returns {ok, requested:[...], skipped, changed, failed, by_type} — all fast DB updates, no Drive."""
    reg = getattr(mapping, "approvals", {}) or {}
    requested, skipped, changed, failed, by_type = [], [], [], [], {}
    seen = set()
    for it in items or []:
        dt = str((it.get("doc_type") if isinstance(it, dict) else "") or (it.get("type") if isinstance(it, dict) else "")).strip()
        no = str((it.get("erp_no") if isinstance(it, dict) else "") or (it.get("no") if isinstance(it, dict) else "")).strip()
        k = dt + "|" + no
        if not dt or not no or k in seen:
            continue
        seen.add(k)
        name = doctype_name(reg.get(dt), dt)
        try:
            if dt not in reg:
                raise ApprovalError(f"unknown doc type {dt!r}")
            cur = engine.current(con, dt, no)
            st = (cur or {}).get("state")
            if st in ("approved", "sent_back", "withdrawn"):
                skipped.append({"doc_type": dt, "erp_no": no, "reason": "already " + st})
                continue
            if st == "changed":
                changed.append({"doc_type": dt, "erp_no": no, "reason": "changed since sent — open it"})
                continue
            sh = (cur or {}).get("sent_hash")              # a 'final'/'pending' doc whose ERP changed since send
            if sh:
                row = find_row(con, reg.get(dt), no)
                if row is not None:
                    nd = int(cfg["approvals"].get("snapshot_round", 3) or 3)
                    if engine.snapshot_hash(snapshot_fields(row), nd) != sh:
                        changed.append({"doc_type": dt, "erp_no": no, "reason": "changed since sent — open it"})
                        continue
            if st == "pending_approve":                    # already in the window -> count it, no-op
                requested.append({"doc_type": dt, "erp_no": no})
                by_type[name] = by_type.get(name, 0) + 1
                continue
            r = engine.start_approve(con, dt, no, who)
            if not r:
                failed.append({"doc_type": dt, "erp_no": no, "reason": "not in a state that can be approved"})
                continue
            requested.append({"doc_type": dt, "erp_no": no})
            by_type[name] = by_type.get(name, 0) + 1
        except ApprovalError as e:
            failed.append({"doc_type": dt, "erp_no": no, "reason": str(e)})
        except Exception as e:
            failed.append({"doc_type": dt, "erp_no": no, "reason": f"{type(e).__name__}: {e}"[:200]})
    return {"ok": True, "requested": requested, "skipped": skipped, "changed": changed,
            "failed": failed, "by_type": by_type}


def undo_batch(con, items):
    """Cancel a bulk approve during the undo window: every still-pending_approve doc in the list returns to waiting.
    Returns the number actually undone (docs already finalised can't be undone and are left alone)."""
    n = 0
    for it in items or []:
        dt = str((it.get("doc_type") if isinstance(it, dict) else "") or (it.get("type") if isinstance(it, dict) else "")).strip()
        no = str((it.get("erp_no") if isinstance(it, dict) else "") or (it.get("no") if isinstance(it, dict) else "")).strip()
        if not dt or not no:
            continue
        r = engine.current(con, dt, no)
        if r and r.get("state") == "pending_approve":
            engine.undo_approve(con, dt, no)
            n += 1
    return n


def finalize_due(con, cfg, mapping, **hooks):
    """Run the real approve() for every doc whose undo window has elapsed. Returns [(doc_type, erp_no, ok, error)].
    Used both by the server's delayed job and by a sweep on start (so a restart within the window still completes)."""
    secs = int(cfg["approvals"].get("undo_seconds", 10) or 10)
    out = []
    for doc_type, erp_no, who in engine.due_approvals(con, secs):
        try:
            approve(con, cfg, mapping, doc_type, erp_no, who or "owner", **hooks)
            out.append((doc_type, erp_no, True, None))
        except Exception as exc:
            msg = str(exc)[:140]
            engine.set_error(con, doc_type, erp_no, msg)   # show on the owner screen; the doc stays pending_approve,
            out.append((doc_type, erp_no, False, msg))     # so the next finalize sweep retries it - the tap is never lost
    return out


# ---- withdraw an approved doc ----------------------------------------------------------------

def notify_withdraw(con, cfg, doc_type, erp_no, reason):
    from .. import outbox
    return outbox.queue(con, f"appr-withdraw-{doc_type}-{erp_no}-{_wd_seq(con, doc_type, erp_no)}",
                        f"Withdrawn: {doc_type} {erp_no}", f"{(reason or '').strip()}", priority="high",
                        click=_dash_url(cfg, doc_type, erp_no), tags="rotating_light")


def _wd_seq(con, doc_type, erp_no):
    r = engine.current(con, doc_type, erp_no)
    return (r or {}).get("version", 0)


def withdraw(con, cfg, mapping, doc_type, erp_no, reason, who, *, to_sender=False, drive_obj=None):
    """Withdraw an approved doc (reason required). Moves the signed PDF to Approved/<archive>/<folder> renamed
    WITHDRAWN, marks the signed version 'withdrawn' (keeping its snapshot/QR), then reopens a fresh version for
    re-approval - waiting for the owner, or sent back to the sender with the reason. History keeps who/when/reason and
    both versions; nothing is deleted. Pushes the sender for an urgent doc. Returns the new current row."""
    if not str(reason or "").strip():
        raise ApprovalError("a reason is required to withdraw")
    doctype_cfg = _doctype(mapping, doc_type)
    cur = engine.current(con, doc_type, erp_no)
    if not cur or cur["state"] != "approved":
        raise ApprovalError(f"{doc_type} {erp_no}: only an approved doc can be withdrawn")
    acfg = cfg["approvals"]
    row = find_row(con, doctype_cfg, erp_no) or {}
    folder = str(row.get("drive_folder") or "")
    code = str(row.get("drive_code") or f"{doc_type}-{erp_no}")
    erp_date = str(cur["erp_date"] or row.get("erp_date") or "")[:10]
    display = row_name(doctype_cfg, doc_type, row)
    printed = str(row.get("doc_no") or row.get("printed_no") or _printed_no(erp_no) or "")
    wname = drivemod.withdrawn_name(display, printed, erp_date)

    dv = drive_obj
    if dv is None:
        dv, err = drivemod.service(cfg)
        if dv is None:
            raise ApprovalError(f"owner Drive not available: {err}")
    if cur["pdf_name"]:
        banner = f"WITHDRAWN {_today()} - {str(reason).strip()}"
        restamped = None                                            # best-effort visible WITHDRAWN mark on the archived copy
        try:
            if cur["pdf_drive_id"]:
                restamped = sign.stamp_withdrawn(dv.download(cur["pdf_drive_id"]), banner)
        except Exception:
            restamped = None                                        # a download/stamp hiccup must not block the withdrawal
        drivemod.withdraw_file(dv, _root_id(acfg), folder, acfg.get("archive_folder") or "Archive",
                               cur["pdf_name"], wname, new_bytes=restamped)

    engine.withdraw(con, doc_type, erp_no, reason, who, wname)       # mark the signed version withdrawn (kept as history)
    _reconcile_status(cfg, cur.get("verify_code"), "WITHDRAWN")      # best-effort: flip the public verify row
    engine.new_version(con, doc_type, erp_no, erp_date, who)         # reopen a clean version for re-approval
    if to_sender:
        engine.send_back(con, doc_type, erp_no, reason, who)
    if row.get("urgent"):
        notify_withdraw(con, cfg, doc_type, erp_no, reason)
    try:    # 0.25.16: a withdrawn production doc reopens for correction -> UNLOCK its form links so Tahir can re-link
        from ..folding import linking as _flink
        if _flink.is_link_doctype(cfg, doc_type):
            _flink.lock_for_doc(con, cfg, erp_no, False, who=who, role="system")
    except Exception:
        pass
    return engine.current(con, doc_type, erp_no)


def recheck(con, cfg, mapping, doc_type, erp_no):
    """Re-hash the live ERP fields of an approved doc and flip it to 'changed' if they differ from the signed
    snapshot (the ERP was edited after signing). Returns the (possibly updated) approval row."""
    doctype_cfg = (getattr(mapping, "approvals", {}) or {}).get(doc_type)
    if not doctype_cfg:
        return engine.current(con, doc_type, erp_no)
    row = find_row(con, doctype_cfg, erp_no)
    if not row:
        return engine.current(con, doc_type, erp_no)
    nd = int(cfg["approvals"].get("snapshot_round", 3) or 3)
    before = engine.current(con, doc_type, erp_no)
    r = engine.detect_change(con, doc_type, erp_no, engine.snapshot_hash(snapshot_fields(row), nd))
    if r and r.get("state") == "changed" and (before or {}).get("state") == "approved":
        _reconcile_status(cfg, r.get("verify_code"), "CHANGED")      # ERP edited after signing: flag it on the public row
    return r
