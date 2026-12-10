"""The approval ACTION path: tie the pure state engine to the ERP print (reports), the signature/QR stamp (sign) and
the owner's Drive (drive). Kept out of engine.py so the engine stays pure state.

On Approve: fetch the EXACT ERP print read-only, stamp the signature + a QR of the approval snapshot, upload the
signed PDF to the owner's Drive, then record the snapshot hash + Drive reference and finalise the version. On a later
sync, recheck() re-hashes the live ERP fields and flips an approved doc to 'changed' if the ERP was edited after
signing. Every outward effect (ERP fetch, stamp, Drive) is injectable, so the whole path is unit-tested offline."""

from . import engine, reports, sign, drive as drivemod


class ApprovalError(Exception):
    pass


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
    row = find_row(con, doctype_cfg, erp_no)
    if not row:
        raise ApprovalError(f"{doc_type} {erp_no}: not in the current ERP listing")

    version = int(cur["version"] or 1)
    nd = int(acfg.get("snapshot_round", 3) or 3)
    snap = snapshot_fields(row)
    snap_hash = engine.snapshot_hash(snap, nd)
    snap_json = engine.canon(snap, nd)
    erp_date = str(row.get("erp_date") or "")[:10]

    # 1. the exact ERP print, read-only (whitelisted to this type's report + params)
    base = acfg.get("rwservlet_base") or ""
    pdf, _url = (fetch_fn or reports.fetch_for_doctype)(doctype_cfg, base, row)

    # 2. stamp signature + QR
    if signature is None:
        sigfile = acfg.get("signature_file") or ""
        if not sigfile:
            raise ApprovalError("no [approvals].signature_file configured")
        from pathlib import Path
        signature = Path(cfg.path(sigfile) if hasattr(cfg, "path") else sigfile).read_bytes()
    payload = sign.build_qr_payload(doc_type, erp_no, erp_date, version, snap_hash)
    signed, _placement = (stamp_fn or sign.stamp_pdf)(pdf, signature, payload, dict(doctype_cfg.get("stamp") or {}))

    # 3. file into the owner's Drive
    dv = drive_obj
    if dv is None:
        dv, err = drivemod.service(cfg)
        if dv is None:
            raise ApprovalError(f"owner Drive not available: {err}")
    root_id = acfg.get("test_folder_id") or acfg.get("approved_folder_id") or ""   # test_folder_id overrides while set
    if not root_id:
        raise ApprovalError("no [approvals].approved_folder_id configured")
    folder = str(row.get("drive_folder") or "")
    code = str(row.get("drive_code") or f"{doc_type}-{erp_no}")
    name, tail = drivemod.signed_name(acfg.get("file_prefix") or "SL", cur["id"], code, erp_date)
    res = drivemod.file_signed_pdf(dv, root_id, folder, signed, name, tail,
                                   archive_folder=(acfg.get("archive_folder") or "Archive"),
                                   replace=(version > 1))

    # 4. record the snapshot + Drive ref, finalise this version
    return engine.record_approval(con, doc_type, erp_no, snap_hash, snap_json,
                                  res["file_id"], res["name"], sign.qr_text(payload), who)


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
        live_rows = [r for r in rows if not r.get("pre_start")]
        backfill = [r for r in rows if r.get("pre_start") and r.get("state") == "pending"]
        out.append({"doc_type": doc_type, "category": str(dc.get("category") or "accounts"),
                    "send_role": dc.get("send_role"), "urgent": engine.is_urgent(dc),
                    "on_demand": engine.is_on_demand(dc), "rows": live_rows,
                    "summary": engine.summary(live_rows), "backfill": backfill})
    return out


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
    return engine.detect_change(con, doc_type, erp_no, engine.snapshot_hash(snapshot_fields(row), nd))
