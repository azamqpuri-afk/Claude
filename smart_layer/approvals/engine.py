"""The 0.25 Approvals state engine.

Generic: a "doc type" is just a key (GP_YARN, FAB_GP, ...); its listing SQL, Oracle Reports template, param map, send
role, urgent flag and stamp position all live in the mill MAPPING under [approvals.doctypes.<TYPE>]. This module only
tracks each document's approval state in Smart Layer's own store (never the ERP), hashes a canonical snapshot of the
ERP fields so a later edit is detected, gates who may send a type, and assembles the sender / owner queues.

State: pending -> final (sender marks it for approval) -> approved (owner signs) | sent_back (owner, with a reason).
A later ERP edit of an approved doc flips it to 'changed'; the sender re-sends as a new version."""

import hashlib
import json
from datetime import datetime

STATES = ("pending", "final", "approved", "sent_back", "changed", "pending_approve", "withdrawn")


def _now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _dicts(cur):
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---- canonical snapshot + hash ---------------------------------------------------------------

def _round(v, nd):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f == int(f) else round(f, nd)


def canon(fields, nd=3):
    """A stable canonical string for an ERP snapshot: keys sorted, numbers rounded to nd decimals, None -> null. Two
    ERP states equal to nd decimals canonicalise the same, so the 'changed after signing' / 're-signed (OK)' compare
    is reliable across re-fetches."""
    if hasattr(fields, "keys"):
        norm = {str(k): _round(fields[k], nd) for k in sorted(fields, key=str)}
    else:
        norm = fields
    return json.dumps(norm, sort_keys=True, separators=(",", ":"), default=str)


def snapshot_hash(fields, nd=3):
    return hashlib.sha256(canon(fields, nd).encode("utf-8")).hexdigest()[:12]


# ---- doc-type gating (from the mapping registry) ---------------------------------------------

def can_send(doctype_cfg, role):
    """A login may SEND a doc type when its role matches the type's send_role (owner/full may send anything). The
    owner approves, never sends. send_role lets the mill split types - e.g. accountant sends gate passes, the
    production login sends only the production/shrinkage reports."""
    sr = str((doctype_cfg or {}).get("send_role") or "").strip()
    return role in ("full", "owner") or (sr != "" and role == sr)


def is_urgent(doctype_cfg):
    return bool((doctype_cfg or {}).get("urgent"))


def is_on_demand(doctype_cfg):
    """A type the sender creates by hand rather than one auto-listed from the sync (e.g. the Store-Sale / Outward-
    Rejected pass: the ERP has no column that flags which SRNs need one). The sender screen offers these per source
    doc instead of filling the waiting queue with every candidate."""
    return bool((doctype_cfg or {}).get("on_demand"))


def is_live(acfg, doc_type):
    """Rollout gate: [approvals].live_types lists the types switched on (gate passes first); empty = every type."""
    live = (acfg or {}).get("live_types") or []
    return (not live) or (doc_type in live)


# ---- state store -----------------------------------------------------------------------------

def current(con, doc_type, erp_no):
    """The latest version row for a document, or None."""
    cur = con.execute("SELECT * FROM approvals WHERE doc_type=? AND erp_no=? ORDER BY version DESC LIMIT 1",
                      (str(doc_type), str(erp_no)))
    rows = _dicts(cur)
    return rows[0] if rows else None


def _ensure(con, doc_type, erp_no, erp_date, urgent):
    r = current(con, doc_type, erp_no)
    if r:
        return r
    now = _now()
    with con:
        con.execute("INSERT INTO approvals (doc_type, erp_no, erp_date, version, state, urgent, created_at, updated_at) "
                    "VALUES (?,?,?,1,'pending',?,?,?)",
                    (str(doc_type), str(erp_no), erp_date, 1 if urgent else 0, now, now))
    return current(con, doc_type, erp_no)


def mark_final(con, doc_type, erp_no, erp_date, who, urgent=False, sent_hash=None):
    """The sender marks a doc Final (ready for the owner). Records the send time (for the urgent reminder) and, when
    given, the ERP snapshot hash AT SEND (so approve() can refuse a doc whose ERP content changed afterwards). Refuses
    a doc already signed or mid-approval; returns the row unchanged on refusal."""
    r = _ensure(con, doc_type, erp_no, erp_date, urgent)
    if r["state"] in ("approved", "pending_approve"):
        return r
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='final', sender=?, sent_at=?, urgent=?, reason=NULL, reminded_at=NULL, "
                    "sent_hash=?, updated_at=? WHERE id=?",
                    (who, now, 1 if urgent else 0, sent_hash, now, r["id"]))
    return current(con, doc_type, erp_no)


def mark_pending(con, doc_type, erp_no, erp_date, who, urgent=False):
    """The sender parks a doc as Pending (not yet for approval)."""
    r = _ensure(con, doc_type, erp_no, erp_date, urgent)
    with con:
        con.execute("UPDATE approvals SET state='pending', sender=?, updated_at=? WHERE id=?", (who, _now(), r["id"]))
    return current(con, doc_type, erp_no)


def new_verify_code():
    """A short, unguessable public verification code for a signed version (printed in the QR as ?c=<code>). NOT the
    readable Ref and not derived from the ERP number — a scanner must not be able to guess another document's code."""
    import secrets
    return secrets.token_urlsafe(12)


def record_approval(con, doc_type, erp_no, snap_hash, snap_json, pdf_drive_id, pdf_name, qr_payload, who,
                    verify_code=None, sign_how=None):
    """The owner signed: finalise this version, store the ERP snapshot (to detect a later edit), the signed PDF ref and
    the public verify code (generated here when not supplied, so every approved version always has one). sign_how is
    where the signature landed (configured/above_label/alt/searched/shrunk/overlap) so the UI can flag a risky stamp."""
    r = current(con, doc_type, erp_no)
    if not r:
        return None
    now = _now()
    code = str(verify_code or "").strip() or new_verify_code()
    with con:
        con.execute("UPDATE approvals SET state='approved', finalised=1, decided_by=?, decided_at=?, snapshot_hash=?, "
                    "snapshot_json=?, pdf_drive_id=?, pdf_name=?, qr_payload=?, verify_code=?, sign_how=?, "
                    "reason=NULL, error=NULL, updated_at=? WHERE id=?",
                    (who, now, snap_hash, snap_json, pdf_drive_id, pdf_name, qr_payload, code, sign_how, now, r["id"]))
    return current(con, doc_type, erp_no)


def send_back(con, doc_type, erp_no, reason, who, kind="correction", role="full"):
    """The owner sent it back. kind = 'correction' (fix in the ERP and re-send) or 'question' (the sender only needs
    to answer). The reason is kept on the row (compat) AND added to the permanent comment thread with its kind.

    Only a doc still awaiting the owner (final / pending_approve / changed) can be sent back. A doc already
    'sent_back' is NOT sent back again (that would pile up duplicate comment rows); the caller is told instead."""
    r = current(con, doc_type, erp_no)
    if not r:
        return None
    if r["state"] not in ("final", "pending_approve", "changed"):
        return {"blocked": True, "state": r["state"]}      # already returned / signed / withdrawn - nothing to do
    kind = kind if kind in ("correction", "question") else "correction"
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='sent_back', decided_by=?, decided_at=?, reason=?, updated_at=? WHERE id=?",
                    (who, now, reason, now, r["id"]))
    add_comment(con, doc_type, erp_no, who, role, kind, reason, version=r["version"])
    return current(con, doc_type, erp_no)


COMMENT_KINDS = ("correction", "question", "note", "reply", "link_reason")   # 0.25.16: a per-loom production-link reason


def add_comment(con, doc_type, erp_no, who, role, kind, text, version=None):
    """Append one comment to a document's permanent thread. Kept forever, across re-approval versions and withdrawals
    (keyed by doc_type + erp_no). kind: correction / question (a send-back), note (an approve note), reply (a sender
    reply). Returns the stored row. An empty text is ignored (returns None)."""
    text = str(text or "").strip()
    if not text:
        return None
    kind = kind if kind in COMMENT_KINDS else "reply"
    now = _now()
    with con:
        cur = con.execute("INSERT INTO approval_comments (doc_type, erp_no, version, who, role, kind, text, created_at) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (str(doc_type), str(erp_no), version, str(who or "")[:60], str(role or "")[:20],
                           kind, text[:2000], now))
    return {"id": cur.lastrowid, "who": str(who or "")[:60], "role": role, "kind": kind, "text": text[:2000],
            "created_at": now}


def comments(con, doc_type, erp_no):
    """The full comment thread for a document, oldest first: [{id, who, role, kind, text, created_at}]."""
    return [{"id": r[0], "who": r[1], "role": r[2], "kind": r[3], "text": r[4], "created_at": r[5]}
            for r in con.execute("SELECT id, who, role, kind, text, created_at FROM approval_comments "
                                 "WHERE doc_type=? AND erp_no=? ORDER BY id", (str(doc_type), str(erp_no)))]


def comment_digest(con, doc_type, erp_no):
    """A small summary for a card: {count, last, sendback_kind}. last = the newest comment (or None); sendback_kind =
    the kind of the most recent correction/question (for the 'sent back' badge and the overview split)."""
    rows = comments(con, doc_type, erp_no)
    sb = [c for c in rows if c["kind"] in ("correction", "question")]
    return {"count": len(rows), "last": (rows[-1] if rows else None),
            "sendback_kind": (sb[-1]["kind"] if sb else None)}


def new_version(con, doc_type, erp_no, erp_date, who):
    """After a correction: open a fresh version at 'final' for re-approval, keeping the old finalised row as history."""
    r = current(con, doc_type, erp_no)
    v = (r["version"] + 1) if r else 1
    now = _now()
    with con:
        con.execute("INSERT INTO approvals (doc_type, erp_no, erp_date, version, state, urgent, sender, sent_at, "
                    "created_at, updated_at) VALUES (?,?,?,?, 'final', ?, ?, ?, ?, ?)",
                    (str(doc_type), str(erp_no), erp_date, v, (r["urgent"] if r else 0), who, now, now, now))
    return current(con, doc_type, erp_no)


def set_error(con, doc_type, erp_no, message):
    """Record (or clear with None) the last fetch/sign error on the current version, for the owner screen. The doc is
    left in its waiting/approving state so the next finalize sweep retries it - a failed fetch never loses the tap."""
    r = current(con, doc_type, erp_no)
    if not r:
        return None
    with con:
        con.execute("UPDATE approvals SET error=?, updated_at=? WHERE id=?",
                    (str(message)[:300] if message else None, _now(), r["id"]))
    return current(con, doc_type, erp_no)


def start_approve(con, doc_type, erp_no, who):
    """Owner tapped Approve: enter the undo window (state 'pending_approve'). NOTHING irreversible happens yet - no
    Drive upload, no push, no record. finalize_due() runs the real approve after [approvals].undo_seconds; undo_approve()
    cancels it. Only a doc currently waiting (final/sent_back/changed) can enter the window."""
    r = current(con, doc_type, erp_no)
    if not r or r["state"] not in ("final", "sent_back", "changed"):
        return None
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='pending_approve', decided_by=?, decided_at=?, reason=NULL, "
                    "error=NULL, updated_at=? WHERE id=?", (who, now, now, r["id"]))
    return current(con, doc_type, erp_no)


def undo_approve(con, doc_type, erp_no):
    """Undo within the window: a 'pending_approve' doc returns to waiting ('final'); nothing was signed or uploaded."""
    r = current(con, doc_type, erp_no)
    if not r or r["state"] != "pending_approve":
        return r
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='final', decided_by=NULL, decided_at=NULL, updated_at=? WHERE id=?",
                    (now, r["id"]))
    return current(con, doc_type, erp_no)


def release_failed(con, doc_type, erp_no):
    """After the retries are exhausted, return a stuck 'pending_approve' doc to 'final' (awaiting) but KEEP its error,
    so the owner sees the failure on the card ('Signing failed: <reason> — tap Approve to retry') instead of a
    permanent 'Approving…'. decided_at is cleared so finalize won't pick it up again until the owner re-approves."""
    r = current(con, doc_type, erp_no)
    if not r or r["state"] != "pending_approve":
        return r
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='final', decided_at=NULL, updated_at=? WHERE id=?", (now, r["id"]))
    return current(con, doc_type, erp_no)


def due_approvals(con, undo_seconds):
    """The (doc_type, erp_no, decided_by) of docs whose undo window has elapsed - ready for the real approve."""
    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(seconds=int(undo_seconds or 0))).isoformat(sep=" ", timespec="seconds")
    cur = con.execute("SELECT doc_type, erp_no, decided_by FROM approvals WHERE state='pending_approve' "
                      "AND decided_at IS NOT NULL AND decided_at <= ? "
                      "ORDER BY COALESCE(urgent,0) DESC, COALESCE(erp_date,'') ASC, decided_at ASC",  # urgent (outward) first
                      (cutoff,))
    return [(r[0], r[1], r[2]) for r in cur.fetchall()]


def withdraw(con, doc_type, erp_no, reason, who, archived_name):
    """Withdraw an already-approved doc (reason required): mark the current signed version 'withdrawn', keep its
    snapshot/QR and point pdf_name at the archived WITHDRAWN copy. The caller then opens a fresh version (via
    new_version / send_back) for possible re-approval, so both versions are kept. Never deletes anything."""
    r = current(con, doc_type, erp_no)
    if not r or r["state"] != "approved":
        return None
    now = _now()
    with con:
        con.execute("UPDATE approvals SET state='withdrawn', reason=?, decided_by=?, decided_at=?, pdf_name=?, "
                    "updated_at=? WHERE id=?", (reason, who, now, archived_name, now, r["id"]))
    return current(con, doc_type, erp_no)


def status_by_code(con, code):
    """Resolve a QR verification code (the signed version's snapshot_hash) to its status, for the gate / status
    lookup: the matching version's doc_type, erp_no, version, state, decided_at and reason, or None."""
    if not str(code or "").strip():
        return None
    cur = con.execute("SELECT doc_type, erp_no, version, state, decided_at, reason FROM approvals "
                      "WHERE snapshot_hash=? ORDER BY version DESC LIMIT 1", (str(code),))
    rows = _dicts(cur)
    return rows[0] if rows else None


def detect_change(con, doc_type, erp_no, current_hash):
    """Compare the live ERP snapshot hash with the approved one; flip approved -> changed when they differ (the ERP
    was edited after signing). Returns the (possibly updated) row."""
    r = current(con, doc_type, erp_no)
    if not r or r["state"] != "approved" or not r["snapshot_hash"] or not current_hash:
        return r
    if current_hash != r["snapshot_hash"]:
        with con:
            con.execute("UPDATE approvals SET state='changed', updated_at=? WHERE id=?", (_now(), r["id"]))
        return current(con, doc_type, erp_no)
    return r


# ---- queue assembly --------------------------------------------------------------------------

def queue(con, acfg, doc_type, docs, doctype_cfg=None):
    """Merge the ERP docs of a type (each a dict with at least erp_no + erp_date, listed read-only from the sync via
    the mapping) with their approval state. Honours [approvals].start_date (a doc dated before it is flagged pre_start
    so a backlog is shown, not lost) and marks urgency from the type's registry."""
    start = str((acfg or {}).get("start_date") or "")[:10] or None
    backfill_from = str((acfg or {}).get("backfill_from") or "")[:10] or None
    live = is_live(acfg, doc_type)
    urgent_default = is_urgent(doctype_cfg)
    out = []
    for d in docs:
        erp_no = str(d.get("erp_no"))
        erp_date = str(d.get("erp_date") or "")[:10]
        r = current(con, doc_type, erp_no)
        # ignore the deep history: a doc dated before backfill_from that no one has acted on is dropped entirely
        # (so the whole ERP back-catalogue is never pulled into the queue). One already acted on is kept.
        if backfill_from and erp_date and erp_date < backfill_from and not r:
            continue
        out.append({**d, "doc_type": doc_type, "erp_no": erp_no, "erp_date": erp_date,
                    "state": (r["state"] if r else "pending"), "version": (r["version"] if r else 0),
                    "urgent": bool(r["urgent"]) if r else urgent_default,
                    # type_urgent = inherently urgent by the list-row CASE or the type default (NOT a prior sender mark);
                    # the sender UI uses this to lock the Urgent tick on docs that are always urgent.
                    "type_urgent": bool(d.get("urgent")) or urgent_default,
                    "pre_start": bool(start and erp_date and erp_date < start),
                    "signed_at": (r["decided_at"] if r else None), "pdf_name": (r["pdf_name"] if r else None),
                    "sign_how": (r["sign_how"] if r else None),   # 0.25.12: where the signature landed (UI overlap flag)
                    "reason": (r["reason"] if r else None), "error": (r["error"] if r else None), "live": live})
    return out


def run_list(con, doctype_cfg):
    """Run a doc type's list SQL (from the mapping registry) over the synced store - READ-ONLY (SELECT only is
    enforced) - and return the doc rows as dicts (erp_no, erp_date, the report params, urgent, summary, ...)."""
    sql = (doctype_cfg or {}).get("list_sql")
    if not sql:
        return []
    from ..erp import check_select
    cur = con.execute(check_select(sql))
    return _dicts(cur)


def summary(rows):
    """Owner-screen buckets: waiting (final/pending_approve), returned (sent_back), signed (approved), changed; plus
    still-pending. A sent-back doc leaves 'waiting' the moment it is returned - it is the SENDER's to act on, not the
    owner's - and lands in its own 'returned' bucket until the sender re-sends."""
    c = {"waiting": 0, "returned": 0, "signed": 0, "changed": 0, "pending": 0}
    for r in rows:
        s = r.get("state")
        if s == "approved":
            c["signed"] += 1
        elif s == "changed":
            c["changed"] += 1
        elif s == "sent_back":
            c["returned"] += 1
        elif s in ("final", "pending_approve"):
            c["waiting"] += 1
        else:
            c["pending"] += 1
    return c
