"""
Owner dashboard server (Python standard library only).

    python -m smart_layer serve            then open http://<server>:8080 on a phone or PC

  GET  /             the dashboard page
  GET  /api/data     dashboard data (?date=YYYY-MM-DD, default yesterday)
  POST /api/ask      {"question": "...", "session": "..."} -> {"answer": "...", "queries": [...]}

Access needs the password from config [serve] (HTTP basic auth, any user name).
The server refuses to listen beyond this computer without a password.
The Claude API key stays on the server; browsers never see it.
"""

import base64
import hmac
import json
import re
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote as _quote, unquote_plus as _unquote

from .. import store, weblogin
from . import data

PAGE = Path(__file__).with_name("dashboard.html")
FLOOR_PAGE = Path(__file__).with_name("floor.html")      # item AU: the always-on factory-floor display page
FOLDING_PAGE = Path(__file__).with_name("folding.html")  # 0.24: the production "Roll differences" screen
APPROVALS_PAGE = Path(__file__).with_name("approvals.html")  # 0.25: sender + owner approval screens (mobile)
MAX_SESSIONS = 50
PRODVERIFY_MAX_DAYS = 62      # 0.25.14: the Roll-check date range cap (matches the dashboard's PV_MAX_DAYS)


def _render_thumb(pdf_bytes, max_w=240):
    """Render page 1 of a PDF to a small PNG (pypdfium2, already a dependency). None if it can't be rendered."""
    if not pdf_bytes:
        return None
    try:
        import io
        import pypdfium2 as pdfium       # type: ignore
        from ..approvals.sign import pdfium_lock
        # PDFium is NOT thread-safe: concurrent renders from the ThreadingHTTPServer threads faulted the whole serve
        # process (0.25.6). Serialize every native call on the one shared lock, and close page BEFORE doc (a page that
        # outlives a closed document double-frees when its finalizer runs).
        with pdfium_lock:
            doc = page = bitmap = None
            try:
                doc = pdfium.PdfDocument(pdf_bytes)
                page = doc[0]
                w = page.get_width() or 612
                bitmap = page.render(scale=max(0.2, min(1.5, max_w / float(w))))
                pil = bitmap.to_pil().convert("RGB")       # copies pixels into PIL, so the native bitmap can be freed
            finally:
                for obj in (bitmap, page, doc):
                    try:
                        if obj is not None:
                            obj.close()
                    except Exception:
                        pass
        buf = io.BytesIO()
        pil.save(buf, "PNG", optimize=True)
        return buf.getvalue()
    except Exception as e:
        print(f"[approvals] thumbnail render failed: {type(e).__name__}: {e}"[:160], flush=True)
        return None


def _render_page(pdf_bytes, page_index, scale=1.6):
    """Render ONE page (0-based) of a PDF to a phone-readable PNG at `scale`× (72dpi base). None if it can't render.
    iOS Safari shows only page 1 of a PDF in an <iframe> (and is blank in standalone), so the in-app viewer stacks
    these page images instead. Same pdfium_lock discipline as _render_thumb (PDFium is not thread-safe)."""
    if not pdf_bytes:
        return None
    try:
        import io
        import pypdfium2 as pdfium       # type: ignore
        from ..approvals.sign import pdfium_lock
        with pdfium_lock:
            doc = page = bitmap = None
            try:
                doc = pdfium.PdfDocument(pdf_bytes)
                if page_index < 0 or page_index >= len(doc):
                    return None
                page = doc[page_index]
                bitmap = page.render(scale=max(0.5, min(3.0, float(scale))))
                pil = bitmap.to_pil().convert("RGB")
            finally:
                for obj in (bitmap, page, doc):
                    try:
                        if obj is not None:
                            obj.close()
                    except Exception:
                        pass
        buf = io.BytesIO()
        pil.save(buf, "PNG", optimize=True)
        return buf.getvalue()
    except Exception as e:
        print(f"[approvals] page render failed: {type(e).__name__}: {e}"[:160], flush=True)
        return None


def _pdf_page_count(pdf_bytes):
    """Number of pages in a PDF (0 if it can't be opened). Serialized on the pdfium lock like every other native call."""
    if not pdf_bytes:
        return 0
    try:
        import pypdfium2 as pdfium       # type: ignore
        from ..approvals.sign import pdfium_lock
        with pdfium_lock:
            doc = None
            try:
                doc = pdfium.PdfDocument(pdf_bytes)
                return len(doc)
            finally:
                try:
                    if doc is not None:
                        doc.close()
                except Exception:
                    pass
    except Exception:
        return 0


def _prune_thumb_cache(cfg, max_age_days=60):
    """Delete thumbnail PNGs older than max_age_days (C: is small). Best-effort; never raises."""
    import time as _t
    try:
        cdir = Path(cfg.path(cfg["store"]["path"])).parent / "thumb_cache"
        if not cdir.is_dir():
            return
        cutoff = _t.time() - max_age_days * 86400
        for fp in cdir.glob("*.png"):
            try:
                if fp.stat().st_mtime < cutoff:
                    fp.unlink()
            except Exception:
                pass
    except Exception:
        pass


def _login_html(company="Smart Layer", error=False, next_path=""):
    import html
    err = '<p class="err">Wrong name or password.</p>' if error else ""
    nxt = ('<input type=hidden name=next value="' + html.escape(next_path, quote=True) + '">') if next_path else ""
    return (("<!doctype html><html lang=en><head><meta charset=utf-8>"
             "<meta name=viewport content='width=device-width,initial-scale=1'>"
             "<title>Sign in</title><style>"
             "body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:0;background:#f5f6f8;color:#1a1a1a}"
             ".card{max-width:360px;margin:12vh auto;background:#fff;border-radius:14px;padding:28px 24px;"
             "box-shadow:0 2px 16px rgba(0,0,0,.08)}h1{font-size:19px;margin:0 0 4px}.sub{color:#778;font-size:13px;margin:0 0 18px}"
             "label{display:block;font-size:13px;color:#556;margin:12px 0 4px}"
             "input{width:100%;box-sizing:border-box;padding:11px;border:1px solid #cdd3da;border-radius:9px;font-size:16px}"
             "button{width:100%;margin-top:18px;padding:12px;border:0;border-radius:9px;background:#0d7a68;color:#fff;"
             "font-size:16px;font-weight:600;cursor:pointer}.err{color:#b42318;font-size:13px;margin:10px 0 0}"
             "</style></head><body><div class=card>"
             f"<h1>{html.escape(company)}</h1><p class=sub>Sign in to continue</p>"
             '<form method=post action="/login" autocomplete=off>'
             f'{nxt}'
             '<label for=u>User</label><input id=u name=user autocapitalize=none autocorrect=off autofocus>'
             '<label for=p>Password</label><input id=p name=password type=password>'
             f'<button type=submit>Sign in</button>{err}</form>'
             "</div></body></html>").encode("utf-8"))

ENTITY_LABELS = {
    "items": "Store items", "stock_balances": "Stock balances", "store_receipts": "Store receipts (GRN)",
    "store_issues": "Store issues", "parties": "Parties", "accounts": "Accounts", "ledger_entries": "Ledger entries",
    "account_balances": "Account balances", "looms": "Looms", "loom_production": "Loom production",
    "contracts": "Contracts", "yarn_movements": "Yarn movements", "fabric_dispatches": "Fabric dispatches",
    "beams": "Beams", "beam_movements": "Beam movements", "loom_monitor": "Loom monitor",
    "employees": "Employees", "payroll": "Payroll", "employee_loans": "Employee loans", "gate_passes": "Gate passes",
    "yarn_stock": "Yarn stock (count-wise)", "fabric_stock": "Fabric stock", "attendance": "Attendance (last present)",
    "empty_beam_stock": "Empty beams at sizers",
}


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.password = str(cfg["serve"].get("password") or "")
        # item AU: the floor display is view-only. Basic-auth users listed in [dashboard] floor_users get the floor
        # role, and a device token ([floor] token / [dashboard] floor_token) lets a kiosk open the floor with no
        # password. A floor role may reach ONLY /floor and /api/floor; every other route returns 403.
        self.floor_users = set(str(u) for u in (cfg["dashboard"].get("floor_users") or []))
        self.floor_token = str(cfg["floor"].get("token") or cfg["dashboard"].get("floor_token") or "")
        # 0.24 Folding: the production user "FOLDING" gets the production role (the view-only "Roll differences"
        # screen) - metres only, no finance or names, can POST only his folder actions.
        self.production_users = set(str(u) for u in ((cfg["folding"].get("users") or [])
                                                     + (cfg["dashboard"].get("production_users") or [])))
        self.production_token = str(cfg["folding"].get("token") or "")
        self.accountant_users = set(str(u) for u in ((cfg["stock_count"] or {}).get("accountant_users") or []))
        # 0.25.4 per-login credentials: each [logins.<name>] has a role + salted hash. While this is empty the legacy
        # shared password + user-name roles apply; once non-empty the shared password is disabled and only these count.
        self.logins = weblogin.load_logins(cfg)
        self.owner_user = str(cfg["serve"].get("owner_user") or "owner")
        try:
            self.login_max = int(cfg["serve"].get("login_max_per_window", 10) or 0)
        except (TypeError, ValueError):
            self.login_max = 10
        try:
            self.login_window = float(cfg["serve"].get("login_window_min", 10) or 10) * 60.0
        except (TypeError, ValueError):
            self.login_window = 600.0
        self._login_fails = {}                              # ip -> [monotonic timestamps] of failed logins (rate limit)
        try:
            self.session_ttl = float(cfg["serve"].get("session_hours", 12) or 12) * 3600.0
        except (TypeError, ValueError):
            self.session_ttl = 12 * 3600.0
        self._auth_sessions = {}                            # 0.25.4: cookie token -> {"user","role","last"} (login sessions)
        self.sessions = {}
        self.lock = threading.Lock()
        self._syncing = False
        self._sync_info = {"running": False, "kind": None, "finished_at": None, "error": None}
        self._amap = None                                   # 0.25 Approvals: cached doctype-registry mapping
        self._resp_cache = {}                               # 0.25.9: cached GET responses (/api/today,/api/data) per sync
        self._resp_inflight = set()                         # 0.25.11: keys whose stale-while-revalidate refresh is running
        self._finalize_lock = threading.Lock()              # 0.25.10: serialize approve finalization (never parallel Drive)
        self._appr_batch = None                             # 0.25.10: the current bulk-approve job {items, undo_until}

    def _store_ver(self, con):
        """Store-scoped data version = (db path, latest sync time). None for an in-memory DB (no cross-request cache)."""
        try:
            path = ""
            for _s, nm, fn in con.execute("PRAGMA database_list"):
                if nm == "main":
                    path = fn or ""
            if not path:
                return None
            row = con.execute("SELECT MAX(synced_at) FROM sync_log").fetchone()
            v = (row[0] if row else None) or None
            return (path, v) if v else None
        except Exception:
            return None

    def _resp_cached(self, name, variant, build):
        """Serve a heavy GET's JSON from a per-sync cache, STALE-WHILE-REVALIDATE: when a 5-minute sync changes the
        data version, keep serving the previous response and recompute the fresh one in the background, swapping it in
        when ready — so the owner never waits on the post-sync recompute. `build()` opens its OWN store connection,
        computes, and returns the response (safe to call from the background thread). Only a genuine COLD miss (no
        cached value at all, e.g. just after a restart before the warm thread fills it) computes on the request. A
        deep copy is returned. No sync_log / in-memory DB -> computed fresh (tests unaffected). These endpoints are
        pure reads (no pushes), so caching them has no side effects."""
        import copy as _copy
        con = self._astore()
        try:
            ver = self._store_ver(con)
        finally:
            con.close()
        if ver is None:
            return build()
        key = (name, variant)
        with self.lock:
            entry = self._resp_cache.get(key)
            fresh = entry is not None and entry.get("ver") == ver
            start_bg = entry is not None and not fresh and key not in self._resp_inflight
            if start_bg:
                self._resp_inflight.add(key)
        if entry is not None:
            if start_bg:                                    # stale -> refresh in the background, serve the stale copy now
                def _bg():
                    try:
                        data_ = build()
                        with self.lock:
                            self._resp_cache[key] = {"ver": ver, "data": data_}
                    except Exception:
                        pass
                    finally:
                        with self.lock:
                            self._resp_inflight.discard(key)
                threading.Thread(target=_bg, daemon=True).start()
            return _copy.deepcopy(entry["data"])
        res = build()                                       # cold miss: nothing cached yet -> compute on the request once
        with self.lock:
            self._resp_cache[key] = {"ver": ver, "data": res}
            if len(self._resp_cache) > 24:
                self._resp_cache.pop(next(iter(self._resp_cache)))
        return _copy.deepcopy(res)

    def login_blocked(self, ip):
        """True when `ip` has too many recent failed logins (brute-force guard)."""
        if not self.login_max:
            return False
        import time as _t
        with self.lock:
            xs = [t for t in self._login_fails.get(ip, []) if t > _t.monotonic() - self.login_window]
            self._login_fails[ip] = xs
            return len(xs) >= self.login_max

    def record_login_fail(self, ip, user):
        """Record a failed login for the rate limit and log it as user + ip + time — never the password."""
        import time as _t
        with self.lock:
            self._login_fails.setdefault(ip, []).append(_t.monotonic())
        print(f"[login] failed user={str(user)[:40]!r} ip={ip} at {date.today().isoformat()}", flush=True)

    def new_session(self, user, role):
        """Open a login session and return its opaque cookie token."""
        import secrets
        import time as _t
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._auth_sessions[token] = {"user": user, "role": role, "last": _t.monotonic()}
        return token

    def session_identity(self, token):
        """{'user','role'} for a live session token (refreshing its idle clock), or None when missing/expired."""
        import time as _t
        if not token:
            return None
        with self.lock:
            s = self._auth_sessions.get(token)
            if not s:
                return None
            if _t.monotonic() - s["last"] > self.session_ttl:
                self._auth_sessions.pop(token, None)
                return None
            s["last"] = _t.monotonic()                      # sliding idle timeout
            return {"user": s["user"], "role": s["role"]}

    def drop_session(self, token):
        with self.lock:
            self._auth_sessions.pop(token, None)

    def change_password(self, user, current, new, keep_token=None):
        """0.25.6 item 18: change the signed-in user's OWN dashboard password. Verifies the current password, rewrites
        config.toml with a new salted hash (same role), reloads the in-memory logins and ends the user's OTHER login
        sessions (keep_token stays). Only works in per-login mode. Returns (ok, message)."""
        if not self.logins:
            return False, "This dashboard uses a single shared password set in config.toml; ask the owner to add per-user logins first."
        key = str(user or "").lower()
        entry = self.logins.get(key)
        if not entry or not weblogin.verify_password(current, entry["hash"]):
            return False, "The current password is not correct."
        new = str(new or "")
        if len(new) < 6:
            return False, "The new password must be at least 6 characters."
        if weblogin.verify_password(new, entry["hash"]):
            return False, "The new password must be different from the current one."
        path = self.cfg.source_path if getattr(self.cfg, "source_path", None) else (self.cfg.base_dir / "config.toml")
        if not path or not path.exists():
            return False, "The configuration file could not be found on the server."
        from ..config import read_text_any
        new_hash = weblogin.hash_password(new)
        try:
            text = read_text_any(path)
            new_text = weblogin.set_login_text(text, entry["user"], entry["role"], new_hash)
        except (ValueError, OSError) as e:
            return False, f"Could not prepare the new password: {e}"
        try:
            path.with_suffix(path.suffix + ".bak").write_text(text, encoding="utf-8")   # keep the old config as .bak
            path.write_text(new_text, encoding="utf-8")
        except OSError as e:
            return False, f"Could not write the configuration file: {e}"
        with self.lock:
            self.logins[key] = {"user": entry["user"], "role": entry["role"], "hash": new_hash}
            for tok in [t for t, s in self._auth_sessions.items()
                        if str(s.get("user", "")).lower() == key and t != keep_token]:
                self._auth_sessions.pop(tok, None)            # sign the user out everywhere else
        return True, "Your password has been changed."

    # ---- 0.25 Approvals ------------------------------------------------------------------------
    def _mapping(self):
        if self._amap is None:
            from .. import erp as _erp
            self._amap = _erp.Mapping(self.cfg.path(self.cfg["erp"]["mapping"]))
        return self._amap

    def _astore(self):
        return store.open_store(self.cfg.path(self.cfg["store"]["path"]))

    def approvals_board(self, role):
        from ..approvals import flow
        con = self._astore()
        try:
            return {"ok": True, "role": role, "board": flow.board(con, self.cfg, self._mapping(), role),
                    "link_doctype": (self.cfg["folding_link"].get("doctype") or "DAILY_PRD")}   # 0.25.16: form-linked doctype
        finally:
            con.close()

    def approvals_send(self, doc_type, erp_no, who, role, final=True, urgent=None, link_reasons=None):
        from ..approvals import flow, engine
        from .. import outbox
        con = self._astore()
        try:
            # 0.25.16: the daily production doc warns (never blocks) on an unlinked / ❌ loom, but a reason PER problem
            # loom is required. Store each as a comment (kind "link_reason") so the owner's card shows it in red.
            from ..folding import linking as _flink
            if _flink.is_link_doctype(self.cfg, doc_type):
                ds = _flink.doc_status(con, self.cfg, erp_no)
                reasons = {str(k): str(v).strip() for k, v in (link_reasons or {}).items() if str(v).strip()}
                missing = [l for l in ds["problem_looms"] if str(l) not in reasons]
                if missing:
                    return {"ok": False, "needs_reasons": True, "problem_looms": ds["problem_looms"],
                            "error": "A reason is needed for loom(s) " + ", ".join(str(m) for m in missing)
                                     + " (not linked or the forms don't match the ERP)."}
                for loom in ds["problem_looms"]:
                    engine.add_comment(con, doc_type, erp_no, who, role, "link_reason",
                                       "Loom %s: %s" % (loom, reasons.get(str(loom), "")),
                                       version=(engine.current(con, doc_type, erp_no) or {}).get("version"))
            r = flow.send_for_approval(con, self.cfg, self._mapping(), doc_type, erp_no, who, role,
                                       final=bool(final), urgent=(None if urgent is None else bool(urgent)))
            outbox.flush(con, self.cfg)
            return {"ok": True, "state": r["state"]}
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()

    def approvals_link_status(self, erp_no):
        """0.25.16: the per-loom link status (✓/❌ + form photos + reasons) behind a DAILY_PRD approval doc — for the
        sender's send screen and the owner's approval card/viewer."""
        from ..folding import linking as _flink
        con = self._astore()
        try:
            return _flink.doc_status(con, self.cfg, erp_no)
        finally:
            con.close()

    def approvals_send_batch(self, items, who, role, urgent=None):
        """Bulk send (item: owner's 'send all / tick & send together'). Runs the sends sequentially in one job and
        returns the summary; a per-doc push is suppressed and ONE combined push is queued for the batch."""
        from ..approvals import flow
        from .. import outbox
        con = self._astore()
        try:
            res = flow.send_batch(con, self.cfg, self._mapping(), items, who, role,
                                  urgent=(None if urgent is None else bool(urgent)))
            outbox.flush(con, self.cfg)
            return res
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()

    def approvals_approve(self, doc_type, erp_no, who, note=""):
        """Enter the undo window now; the real approve runs after undo_seconds via a server-side delayed job. An
        optional note is kept in the document's comment thread (NOT printed on the PDF)."""
        from ..approvals import engine, flow
        con = self._astore()
        try:
            flow.request_approve(con, self.cfg, self._mapping(), doc_type, erp_no, who)
            if str(note or "").strip():
                engine.add_comment(con, doc_type, erp_no, who, "full", "note", note,
                                   version=(engine.current(con, doc_type, erp_no) or {}).get("version"))
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()
        secs = int(self.cfg["approvals"].get("undo_seconds", 10) or 10)
        threading.Timer(secs + 0.5, self._approvals_finalize).start()
        return {"ok": True, "state": "pending_approve", "undo_seconds": secs}

    def _approvals_finalize(self, _retry=0):
        """Run the real approve for every undo window that has elapsed (the delayed job, and a restart backstop). The
        finalize lock serializes this so a bulk approve and any single approve never fetch/stamp/Drive in parallel
        (the owner's rule, and it keeps rwservlet + the pdfium lock + Drive strictly one-at-a-time). A doc that fails
        is retried a couple of times 60 s apart; if it still fails it is returned to 'awaiting' with the error visible
        on the card, so the owner never sees a permanent 'Approving…'."""
        from ..approvals import flow, engine
        from .. import outbox
        failed = []
        with self._finalize_lock:
            con = self._astore()
            try:
                res = flow.finalize_due(con, self.cfg, self._mapping())
                if res:
                    outbox.flush(con, self.cfg)
                for dt, no, ok, err in res or []:
                    if not ok:
                        print(f"[approvals] finalize {dt} {no} FAILED: {err}"[:200], flush=True)
                        failed.append((dt, no))
                if failed and _retry >= 2:                  # retries exhausted -> un-stick: back to awaiting, error shown
                    for dt, no in failed:
                        try:
                            engine.release_failed(con, dt, no)
                        except Exception:
                            pass
            except Exception as e:
                print(f"[approvals] finalize error {type(e).__name__}: {e}"[:200], flush=True)
            finally:
                con.close()
        if failed and _retry < 2:                           # retry outside the lock, 60 s apart (max 2 retries)
            threading.Timer(60.0, lambda: self._approvals_finalize(_retry + 1)).start()

    def approvals_approve_batch(self, items, who):
        """0.25.10 (owner): bulk approve. Enter the undo window for all approvable docs now (fast), then one delayed
        job signs them sequentially via _approvals_finalize. Returns the classification summary + undo_seconds."""
        from ..approvals import flow
        con = self._astore()
        try:
            res = flow.request_approve_batch(con, self.cfg, self._mapping(), items, who)
        except Exception as e:
            con.close()
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
        con.close()
        secs = int(self.cfg["approvals"].get("undo_seconds", 10) or 10)
        reqd = res.get("requested") or []
        if reqd:
            import time as _t
            self._appr_batch = {"items": reqd, "undo_until": _t.time() + secs, "total": len(reqd)}
            threading.Timer(secs + 0.5, self._approvals_finalize).start()   # ONE job finalizes the whole batch
        res["undo_seconds"] = secs
        res["requested_count"] = len(reqd)
        return res

    def approvals_approve_batch_undo(self):
        """Cancel the current bulk approve during its undo window: every still-pending doc returns to waiting."""
        from ..approvals import flow
        b = self._appr_batch
        if not b:
            return {"ok": True, "undone": 0}
        con = self._astore()
        try:
            n = flow.undo_batch(con, b["items"])
        finally:
            con.close()
        self._appr_batch = None
        return {"ok": True, "undone": n}

    def approvals_batch_status(self):
        """Progress of the current bulk approve, for the owner's progress bar. Counts the batch's docs by live state:
        signed (approved), pending (still in the window / mid-sign), failed (an error was recorded)."""
        from ..approvals import engine
        b = self._appr_batch
        if not b:
            return {"ok": True, "active": False}
        con = self._astore()
        try:
            signed = pending = 0
            failed_items = []
            for it in b["items"]:
                r = engine.current(con, it["doc_type"], it["erp_no"]) or {}
                st = r.get("state")
                err = r.get("error")
                if st == "approved":
                    signed += 1
                elif err:                                   # an error is recorded -> failed (still retrying, or released)
                    failed_items.append({"doc_type": it["doc_type"], "erp_no": it["erp_no"], "reason": str(err)[:200]})
                elif st == "pending_approve":
                    pending += 1
                # state 'final' with no error = undone by the owner; not counted
        finally:
            con.close()
        import time as _t
        total = b.get("total", len(b["items"]))
        failed = len(failed_items)
        return {"ok": True, "active": True, "total": total, "signed": signed, "pending": pending,
                "failed": failed, "failed_items": failed_items, "done": (signed + failed) >= total and pending == 0,
                "undo_left": max(0, int(b["undo_until"] - _t.time()))}

    def approvals_undo(self, doc_type, erp_no):
        from ..approvals import flow
        con = self._astore()
        try:
            r = flow.undo(con, doc_type, erp_no)
            return {"ok": True, "state": (r or {}).get("state")}
        finally:
            con.close()

    def approvals_withdraw(self, doc_type, erp_no, reason, who, to_sender=False):
        from ..approvals import flow
        from .. import outbox
        con = self._astore()
        try:
            r = flow.withdraw(con, self.cfg, self._mapping(), doc_type, erp_no, reason, who, to_sender=bool(to_sender))
            outbox.flush(con, self.cfg)
            return {"ok": True, "state": r["state"]}
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()

    def approvals_sendback(self, doc_type, erp_no, reason, who, kind="correction"):
        from ..approvals import flow
        con = self._astore()
        try:
            r = flow.sendback(con, self.cfg, self._mapping(), doc_type, erp_no, str(reason)[:500], who, kind=kind)
            return {"ok": bool(r), "state": (r or {}).get("state")}
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()

    def approvals_comment(self, doc_type, erp_no, who, role, text):
        """Add a comment to a document's permanent thread (owner any doc; sender only its own types - checked in flow)."""
        from ..approvals import flow
        con = self._astore()
        try:
            return flow.comment(con, self.cfg, self._mapping(), doc_type, erp_no, who, role, text)
        except flow.ApprovalError as e:
            return {"ok": False, "error": str(e)}
        finally:
            con.close()

    def approvals_thread(self, doc_type, erp_no, role):
        """The full comment thread for one document. The owner may read any; a sender only its own doc types."""
        from ..approvals import engine, flow
        con = self._astore()
        try:
            dc = self._mapping().approvals.get(doc_type)
            if not dc:
                return {"ok": False, "error": "unknown doc type"}
            if role not in ("full", "owner") and not engine.can_send(dc, role):
                return {"ok": False, "error": "not your document"}
            return {"ok": True, "thread": engine.comments(con, doc_type, erp_no)}
        finally:
            con.close()

    def approvals_overview(self, role):
        from ..approvals import flow
        con = self._astore()
        try:
            return flow.overview(con, self.cfg, self._mapping(), role)
        finally:
            con.close()

    def approvals_pdf(self, doc_type, erp_no):
        """The exact ERP print for the owner-screen preview (read-only). Bytes, or None if unknown/unavailable."""
        from ..approvals import flow, reports, sign
        con = self._astore()
        try:
            dc = self._mapping().approvals.get(doc_type)
            if not dc:
                return None
            row = flow.find_row(con, dc, erp_no)
            if not row:
                return None
            data, _ = reports.fetch_for_doctype(dc, self.cfg["approvals"].get("rwservlet_base") or "", row)
            return sign.keep_pages(data, dc.get("keep_pages"))   # preview shows the same page(s) that get signed
        except Exception as e:
            print(f"[approvals] pdf fetch failed: {type(e).__name__}: {e}"[:200], flush=True)
            return None
        finally:
            con.close()

    def approvals_thumb(self, doc_type, erp_no, role):
        """A small PNG of page 1 of the ERP print, for a card. Each render is one rwservlet report run, so it is cached
        on DISK (persists across restarts) keyed by the doc + its snapshot hash, with a ~1h refresh for unsigned docs.
        Role-checked: the owner any type, a sender only its own doc types. None when unavailable. The UI only requests
        thumbnails for the small set of waiting/pending/sent-back cards, so this never sweeps the whole month."""
        import hashlib
        import time as _t
        from pathlib import Path
        from ..approvals import engine
        dc = self._mapping().approvals.get(doc_type)
        if not dc or (role not in ("full", "owner") and not engine.can_send(dc, role)):
            return None
        con = self._astore()
        try:
            cur = engine.current(con, doc_type, erp_no)
        finally:
            con.close()
        marker = (cur or {}).get("snapshot_hash") or "live"          # stable once signed; "live" (TTL'd) before that
        key = hashlib.sha1(f"{doc_type}|{erp_no}|{marker}".encode()).hexdigest()[:20]
        try:
            cdir = Path(self.cfg.path(self.cfg["store"]["path"])).parent / "thumb_cache"
            cdir.mkdir(parents=True, exist_ok=True)
            fp = cdir / f"{key}.png"
            fresh_for = 3600 if marker == "live" else None          # a signed doc's thumbnail never goes stale
            if fp.exists() and (fresh_for is None or (_t.time() - fp.stat().st_mtime) < fresh_for):
                return fp.read_bytes()
        except Exception:
            fp = None
        pdf = self.approvals_pdf(doc_type, erp_no)
        png = _render_thumb(pdf) if pdf else None
        if png is not None and fp is not None:
            try:
                fp.write_bytes(png)
            except Exception:
                pass
        return png

    def approvals_signed_view(self, doc_type, erp_no, role):
        """The SIGNED PDF (what went to Approved/), read-only, for the owner or a sender of this doc type. Returns bytes
        or None. The accountant already has Drive Viewer on Approved/*, so this just mirrors it inside the portal."""
        from ..approvals import engine
        dc = self._mapping().approvals.get(doc_type)
        if not dc or (role not in ("full", "owner") and not engine.can_send(dc, role)):
            return None
        con = self._astore()
        try:
            r = engine.current(con, doc_type, erp_no)
            fid = r.get("pdf_drive_id") if r else None
        finally:
            con.close()
        if not fid:
            return None
        try:
            from ..approvals import drive as adrive
            dv, _err = adrive.service(self.cfg)
            return dv.download(fid) if dv else None
        except Exception as e:
            print(f"[approvals] signed view failed: {type(e).__name__}: {e}"[:200], flush=True)
            return None

    def _approvals_pdf_bytes(self, doc_type, erp_no, signed, role):
        """Fetch the preview PDF ONCE and disk-cache the bytes, so the page count and every page render reuse a single
        rwservlet run / Drive download (the fetch is the slow part). Role-checked like the thumb. Returns bytes|None."""
        import hashlib
        import time as _t
        from pathlib import Path
        from ..approvals import engine
        dc = self._mapping().approvals.get(doc_type)
        if not dc or (role not in ("full", "owner") and not engine.can_send(dc, role)):
            return None
        con = self._astore()
        try:
            cur = engine.current(con, doc_type, erp_no)
        finally:
            con.close()
        marker = (cur or {}).get("snapshot_hash") or "live"
        tag = "signed" if signed else "pdf"
        key = hashlib.sha1(f"{doc_type}|{erp_no}|{marker}|{tag}".encode()).hexdigest()[:20]
        fp = None
        try:
            cdir = Path(self.cfg.path(self.cfg["store"]["path"])).parent / "thumb_cache"
            cdir.mkdir(parents=True, exist_ok=True)
            fp = cdir / f"{key}.pdf"
            fresh_for = 3600 if marker == "live" else None     # a signed doc never changes; an unsigned one TTLs
            if fp.exists() and (fresh_for is None or (_t.time() - fp.stat().st_mtime) < fresh_for):
                return fp.read_bytes()
        except Exception:
            fp = None
        pdf = self.approvals_signed_view(doc_type, erp_no, role) if signed else self.approvals_pdf(doc_type, erp_no)
        if pdf and fp is not None:
            try:
                fp.write_bytes(pdf)
            except Exception:
                pass
        return pdf

    def approvals_pages(self, doc_type, erp_no, role, signed=False):
        """How many pages the in-app viewer should stack. One cached fetch; 0 when unavailable / not permitted."""
        pdf = self._approvals_pdf_bytes(doc_type, erp_no, signed, role)
        return _pdf_page_count(pdf) if pdf else 0

    def approvals_page(self, doc_type, erp_no, page, role, signed=False):
        """A phone-readable PNG of page `page` (1-based) at ~1.6×, for the in-app viewer. Disk-cached per
        (doc, snapshot, signed, page) under the same thumb_cache + pdfium lock as thumbnails. None when unavailable."""
        import hashlib
        import time as _t
        from pathlib import Path
        from ..approvals import engine
        dc = self._mapping().approvals.get(doc_type)
        if not dc or (role not in ("full", "owner") and not engine.can_send(dc, role)):
            return None
        try:
            p = int(page)
        except Exception:
            return None
        if p < 1:
            return None
        con = self._astore()
        try:
            cur = engine.current(con, doc_type, erp_no)
        finally:
            con.close()
        marker = (cur or {}).get("snapshot_hash") or "live"
        tag = "signed" if signed else "pdf"
        key = hashlib.sha1(f"{doc_type}|{erp_no}|{marker}|{tag}|p{p}|s16".encode()).hexdigest()[:20]
        fp = None
        try:
            cdir = Path(self.cfg.path(self.cfg["store"]["path"])).parent / "thumb_cache"
            cdir.mkdir(parents=True, exist_ok=True)
            fp = cdir / f"{key}.png"
            fresh_for = 3600 if marker == "live" else None
            if fp.exists() and (fresh_for is None or (_t.time() - fp.stat().st_mtime) < fresh_for):
                return fp.read_bytes()
        except Exception:
            fp = None
        pdf = self._approvals_pdf_bytes(doc_type, erp_no, signed, role)
        png = _render_page(pdf, p - 1, 1.6) if pdf else None
        if png is not None and fp is not None:
            try:
                fp.write_bytes(png)
            except Exception:
                pass
        return png

    def approvals_sweep(self):
        """On server start: complete any undo window left open by a restart."""
        if self.cfg["approvals"].get("enabled"):
            threading.Timer(2.0, self._approvals_finalize).start()

    def kick_first_sync(self):
        """After a licence is installed from the dashboard, pull the first data in the background if the store is
        still empty - so the owner sees figures without waiting to run `sync` by hand. Runs at most once at a time."""
        with self.lock:
            if self._syncing:
                return False
            try:
                con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
                try:
                    synced = con.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0]
                finally:
                    con.close()
            except Exception:
                synced = 0
            if synced:
                return False                              # already has data; nothing to kick
            self._syncing = True
        threading.Thread(target=self._first_sync, daemon=True).start()
        return True

    def _first_sync(self):
        try:
            from .. import erp as _erp
            mapping = _erp.Mapping(self.cfg.path(self.cfg["erp"]["mapping"]))
            e = _erp.ERP(*_erp.connect(self.cfg["erp"], self.cfg.base_dir), mapping, self.cfg["sources"], self.cfg.base_dir)
            con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
            try:
                store.sync(con, e, self.cfg["sync"]["history_days"],
                           full_history=self.cfg["sync"].get("full_history", store.FULL_HISTORY),
                           log=lambda *_: None)
            finally:
                con.close()
        except Exception:
            pass                                          # best-effort; the owner can always run `sync` by hand
        finally:
            with self.lock:
                self._syncing = False

    def data(self, day):
        def build():
            con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
            try:
                return data.build(con, self.cfg, day)
            finally:
                con.close()
        return self._resp_cached("data", str(day), build)

    def changes(self, since):
        """What changed since the client's last refresh (for the Overview animations)."""
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return data.changes(con, self.cfg, since)
        finally:
            con.close()

    def issue_history(self, item, limit=20):
        """The last issues of one store item (feature 4 drill-down), newest first."""
        from ..reports.stock import issue_history
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return issue_history(con, item, limit)
        finally:
            con.close()

    def _store_drill(self, fn, *a):
        from ..reports import store_extra
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return getattr(store_extra, fn)(con, *a)
        finally:
            con.close()

    def rates_audit(self, item, d0, d1):
        return self._store_drill("rates_audit", self.cfg, item, d0, d1)

    def slip_lines(self, doc):
        return self._store_drill("slip_lines", doc)

    def loom_lines(self, loom, d0, d1):
        return self._store_drill("loom_lines", loom, d0, d1)

    def feed(self, day=None):
        """The Overview live-feed panel: the whole day's change_log, newest first."""
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return data.feed_day(con, self.cfg, day)
        finally:
            con.close()

    def production_day(self, day):
        """Per-loom production for one date - the feed production line's tap-detail (item N)."""
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return data.production_day(con, self.cfg, day)
        finally:
            con.close()

    def contracts_all(self):
        """Parties (for the party-first dropdown) and every contract (each carries its party_code + quality, so the
        contract and quality dropdowns are filtered to the picked party client-side)."""
        from ..textile import contract_report as cr
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"contracts": cr.contract_list(con), "parties": cr.party_list(con)}
        finally:
            con.close()

    def _report(self, con, mode, key, party):
        from ..textile import contract_report as cr
        if mode == "quality":
            return cr.quality_report(con, self.cfg, party, key)
        return cr.contract_report(con, self.cfg, key)

    def contract_report(self, mode, key, party=""):
        from ..textile import contract_report as cr   # noqa: F401 (kept for the import side-effect / clarity)
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return self._report(con, mode, key, party)
        finally:
            con.close()

    def contract_report_file(self, mode, key, party, fmt):
        """The report as a downloadable PDF or Excel (one sheet per section), by contract or by quality."""
        import re as _re
        import tempfile
        from .. import PRODUCT
        from ..textile import contract_report as cr
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            rep = self._report(con, mode, key, party)
            base = _re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{mode}_{key}")[:60]
            with tempfile.TemporaryDirectory() as tmp:
                if fmt in ("xlsx", "excel"):
                    p = cr.write_xlsx(con, self.cfg, None, tmp, f"{base}.xlsx", rep=rep)
                    ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                else:
                    p = cr.write_pdf(con, self.cfg, None, tmp, f"{base}.pdf", product=PRODUCT, rep=rep)
                    ctype = "application/pdf"
                return Path(p).read_bytes(), ctype, Path(p).name
        finally:
            con.close()

    def fabric_history(self, d0=None, d1=None):
        """Fabric-in-stock history drill (#24): produced / dispatched / returned / rejection / stock per contract."""
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return data.fabric_history(con, self.cfg, d0, d1)
        finally:
            con.close()

    def dispatches_month(self, day=None):
        """Item AL: this month's fabric dispatches (date, gate pass, party, quality, meters)."""
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return data.dispatches_month(con, self.cfg, day)
        finally:
            con.close()

    def month_sales(self, d0=None, d1=None, day=None, month=None, history=False):
        """Sales tile drill (#1/#28): a month's sale vouchers (the Overview month `day`, or an explicit `month`),
        optionally with the 12-month sales history for the drill's month list."""
        from . import finance as _fin
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _fin.month_sales(con, as_of=day, d0=d0, d1=d1, month=month, with_history=history)
        finally:
            con.close()

    def bank_accounts(self):
        """Bank tile drill (#2): each bank account's current balance."""
        from . import finance as _fin
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _fin.bank_accounts(con)
        finally:
            con.close()

    def cost_metre(self, day=None):
        """Cost-per-metre headline (last closed month + 12-closed-month average) and the historic table (#25)."""
        from ..reports import finance as _rf
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            h = _rf.cost_headline(con, self.cfg, day)
            rep = _rf.cost_per_metre(con, self.cfg, day)
            return {"headline": h, "columns": rep.columns, "rows": rep.rows, "summary": rep.summary}
        finally:
            con.close()

    def floor_data(self):
        """Item AU: the factory-floor display payload (no finance, no party names)."""
        from . import data as _data
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _data.floor_payload(con, self.cfg)
        finally:
            con.close()

    def beam_balance(self):
        """0.23.0: the live beam-balance + efficiency screen (shared by the floor display and the Weaving tab)."""
        from . import data as _data
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _data.beam_balance(con, self.cfg)
        finally:
            con.close()

    def real_cost(self, day=None):
        """Item AQ: real cash cost/metre - headline (last closed month) + the per-month real-cash table (ex-GST
        heads + GST on purchases + the FBR challan actually paid), with each month's challan status and real margin."""
        from ..reports import finance as _rf
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"headline": _rf.real_cash_headline(con, self.cfg, day),
                    "months": _rf.real_cash_months(con, self.cfg, day)}
        finally:
            con.close()

    def manual_list(self, scope, field=None):
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"values": manual.latest(con, scope, field or None)}
        finally:
            con.close()

    def manual_history(self, scope, key, field=None):
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"history": manual.history(con, scope, key, field or None)}
        finally:
            con.close()

    def manual_set(self, scope, key, field, value, who="", note=""):
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            manual.set_value(con, scope, key, field, value, who, note)
            return {"ok": True, "value": manual.get(con, scope, key, field)}
        finally:
            con.close()

    def reports_files(self):
        """Saved report files (PDF/CSV) in output_dir, for the Reports page's download list."""
        from ..reports import delivery
        return {"files": delivery.listing(self.cfg), "folder": str(self.cfg.output_dir())}

    def report_file(self, name):
        """Bytes of one saved file for download (only inside output_dir; no path traversal), or None."""
        from ..reports import delivery
        return delivery.read_file(self.cfg, name)

    def sync_now(self, full=False):
        """Run a sync now, in the background (the 'Sync now' / 'Full sync' buttons). At most one runs at a time; the
        dashboard polls /api/sync/status to know when it finished (or failed)."""
        with self.lock:
            if self._syncing:
                return {"started": False, "busy": True}
            self._syncing = True
            self._sync_info = {"running": True, "kind": "full" if full else "live", "finished_at": None, "error": None}
        threading.Thread(target=self._do_sync, args=(bool(full),), daemon=True).start()
        return {"started": True, "full": bool(full)}

    def sync_status(self):
        """Progress of a manual sync, for the dashboard to poll after the button is pressed."""
        info = dict(getattr(self, "_sync_info", {}) or {})
        info["running"] = bool(self._syncing)
        return info

    def _do_sync(self, full=False):
        from datetime import datetime
        err = None
        try:
            from .. import erp as _erp
            data_dir = self.cfg.path(self.cfg["store"]["path"]).parent
            with store.sync_lock(data_dir) as got:
                if not got:
                    err = "A scheduled sync is already running; try again in a moment."
                    return
                mapping = _erp.Mapping(self.cfg.path(self.cfg["erp"]["mapping"]))
                e = _erp.ERP(*_erp.connect(self.cfg["erp"], self.cfg.base_dir), mapping, self.cfg["sources"], self.cfg.base_dir)
                con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
                try:
                    if full:                              # the deep daily sync: all history + month-end fabric
                        res = store.sync(con, e, int(self.cfg["sync"]["history_days"]),
                                         full_history=self.cfg["sync"].get("full_history", store.FULL_HISTORY), log=lambda *_: None)
                    else:                                 # the light live sync: fast-changing entities, last few days
                        live_days = int(self.cfg["sync"].get("live_days", 3))
                        res = store.sync(con, e, live_days, entities=list(store.LIVE_ENTITIES),
                                         full_history=(), fabric_history=False, log=lambda *_: None, track_changes=True)
                        store.sync_approvals_live(con, e, live_days, log=lambda *_: None)  # 0.25: new outward GPs reach the queue in ~5 min
                        if self.cfg["approvals"].get("enabled"):      # 0.25: retry stuck approvals + re-push reminders
                            try:
                                from ..approvals import flow as _aflow
                                from .. import outbox as _outbox
                                _aflow.finalize_due(con, self.cfg, self._mapping())   # retry any approve whose fetch failed/timed out
                                if _aflow.reminders(con, self.cfg):
                                    _outbox.flush(con, self.cfg)
                            except Exception:
                                pass
                    failed = res.get("_failed") or []
                    if failed:
                        err = "Some data sets did not sync: " + ", ".join(failed)
                finally:
                    con.close()
        except Exception as ex:
            err = f"{type(ex).__name__}: {ex}"[:200]
        finally:
            with self.lock:
                self._syncing = False
                self._sync_info = {"running": False, "kind": "full" if full else "live",
                                   "finished_at": datetime.now().strftime("%H:%M"), "error": err}

    def report(self, name, day, d0=None, d1=None):
        """A built report plus the day it is actually for (so the file name and on-screen title agree). d0/d1 are an
        optional From/To filter; the To date (or `day`) is the report's as-of."""
        from .. import report_registry
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return report_registry.build(con, self.cfg, name, day, d0, d1), report_registry.report_day(name, d1 or day)
        finally:
            con.close()

    def entities(self):
        """Every data set in the local copy, with a friendly label and its row count, for the Browse tab."""
        from .. import schema
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            out = []
            for e in schema.ENTITIES:
                try:
                    n = con.execute(f"SELECT COUNT(*) FROM {e.name}").fetchone()[0]
                except Exception:
                    n = 0
                out.append({"name": e.name, "label": ENTITY_LABELS.get(e.name, e.name.replace("_", " ").title()),
                            "rows": n, "columns": e.column_names})
            return out
        finally:
            con.close()

    def browse(self, entity, q="", sort="", direction="desc", limit=200, offset=0):
        """Rows of one canonical data set, filtered by a search term across its text columns. Read-only."""
        from .. import schema
        if entity not in schema.BY_NAME:
            return None
        e = schema.BY_NAME[entity]
        cols = e.column_names
        where, params = "", []
        if q:
            text_cols = [c.name for c in e.columns if c.type in ("TEXT", "DATE", "DATETIME")] or cols
            where = "WHERE " + " OR ".join(f"CAST({c} AS TEXT) LIKE ?" for c in text_cols)
            params = [f"%{q}%"] * len(text_cols)
        order = ""
        if sort in cols:
            order = f"ORDER BY {sort} {'ASC' if str(direction).lower() == 'asc' else 'DESC'}"
        elif e.date_column:
            order = f"ORDER BY {e.date_column} DESC"
        limit = max(1, min(int(limit), 1000))
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            total = con.execute(f"SELECT COUNT(*) FROM {entity} {where}", params).fetchone()[0]
            rows = con.execute(f"SELECT {', '.join(cols)} FROM {entity} {where} {order} LIMIT ? OFFSET ?",
                               [*params, limit, int(offset)]).fetchall()
            return {"entity": entity, "columns": cols, "rows": [list(r) for r in rows],
                    "total": total, "limit": limit, "offset": int(offset)}
        finally:
            con.close()

    def closing(self, day, party, overrides, quality=None):
        """The contract-closing report, optionally for one quality across the party's contracts, and optionally
        recomputed with per-yarn what-if closing counts (not saved)."""
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return cl.contract_closing(con, self.cfg, day, party or None, overrides or None, quality or None)
        finally:
            con.close()

    def closing_contracts(self, party):
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"contracts": cl.contract_list(con, party or None)}
        finally:
            con.close()

    def closing_sheet(self, party, contract, quality):
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return cl.closing_sheet(con, self.cfg, party or None, contract or None, quality or None)
        finally:
            con.close()

    def closing_sheet_report(self, party, contract, quality):
        """The closing sheet as a downloadable Report (PDF / CSV / live-formula xlsx)."""
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return cl.closing_sheet_report(con, self.cfg, party or None, contract or None, quality or None)
        finally:
            con.close()

    def fabric_count_review(self, day=None):
        """ERP vs the last physical fabric count per contract+quality (item 3 review)."""
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return cl.fabric_count_review(con, self.cfg, day)
        finally:
            con.close()

    def fabric_counts(self):
        """The saved physical counts (latest per contract+quality), to prefill the entry panel."""
        from .. import manual
        from datetime import date as _date
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            out = {}
            for key, fields in manual.latest(con, "fabric_count").items():
                cno, _, q = str(key).partition("|")
                rec = {"contract": cno, "quality": q, "grades": {}, "as_on": None}
                for f, v in fields.items():
                    if f == "as_on":
                        try:
                            rec["as_on"] = _date.fromordinal(int(v)).isoformat()
                        except (TypeError, ValueError, OverflowError):
                            pass
                    elif v is not None:
                        rec["grades"][str(f).upper()] = v
                out[key] = rec
            return {"counts": list(out.values())}
        finally:
            con.close()

    def save_fabric_count(self, contract, quality, as_on, grades, who=""):
        """Save a physical fabric count for one contract+quality: the 'as on' date and the meters per grade, into
        manual_inputs (append-only, with who/when/history), like the closing counts."""
        from datetime import date as _date

        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            key = f"{str(contract).strip()}|{str(quality or '').strip()}"
            saved = []
            try:
                ord_ = _date.fromisoformat(str(as_on)[:10]).toordinal() if as_on else None
            except ValueError:
                ord_ = None
            if ord_:
                manual.set_value(con, "fabric_count", key, "as_on", ord_, who, note=str(as_on)[:10])
            for g, v in (grades or {}).items():
                if v in (None, ""):
                    continue
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    continue
                manual.set_value(con, "fabric_count", key, str(g).upper().strip()[:20], val, who)
                saved.append(str(g).upper())
            return {"ok": True, "contract": contract, "quality": quality, "as_on": as_on, "saved": saved}
        finally:
            con.close()

    def import_fabric_counts(self, csv_text, who=""):
        """Bulk import physical counts from a simple CSV: header row then `contract, quality, grade, meters` (an
        optional 'as_on' column, or a date in any row, sets the count date). Tolerant of column order by header."""
        import csv
        import io
        from datetime import date as _date

        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            rdr = csv.reader(io.StringIO(csv_text))
            rows = [r for r in rdr if any(str(c).strip() for c in r)]
            if not rows:
                return {"ok": False, "error": "empty CSV"}
            hdr = [str(c).strip().lower() for c in rows[0]]
            idx = {name: hdr.index(name) for name in ("contract", "quality", "grade", "meters", "as_on") if name in hdr}
            if "contract" not in idx or "grade" not in idx or "meters" not in idx:
                return {"ok": False, "error": "need columns: contract, quality, grade, meters (optional as_on)"}
            n, seen_asof = 0, {}
            for r in rows[1:]:
                def cell(name):
                    return str(r[idx[name]]).strip() if name in idx and idx[name] < len(r) else ""
                cno, q, grade, meters = cell("contract"), cell("quality"), cell("grade"), cell("meters")
                if not cno or not grade:
                    continue
                key = f"{cno}|{q}"
                if "as_on" in idx and cell("as_on") and key not in seen_asof:
                    try:
                        manual.set_value(con, "fabric_count", key, "as_on",
                                         _date.fromisoformat(cell("as_on")[:10]).toordinal(), who, note=cell("as_on")[:10])
                        seen_asof[key] = True
                    except ValueError:
                        pass
                try:
                    manual.set_value(con, "fabric_count", key, grade.upper()[:20], float(meters.replace(",", "")), who)
                    n += 1
                except (TypeError, ValueError):
                    continue
            return {"ok": True, "rows": n}
        finally:
            con.close()

    # ---- Gully Book + Set Yield (item: gully tracking) -----------------------------------------
    def gully_book(self, day=None):
        from ..textile import gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gully.gully_book(con, self.cfg, day)
        finally:
            con.close()

    def set_yield(self, day=None):
        from ..textile import gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gully.set_yield(con, self.cfg, day)
        finally:
            con.close()

    def gully_sets(self, day=None):
        from ..textile import gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gully.gully_sets(con, self.cfg, day)
        finally:
            con.close()

    def gully_lines(self, day=None):
        from ..textile import gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"lines": gully.rewind_lines(con, self.cfg, day)}
        finally:
            con.close()

    def gully_quality(self, day=None):
        from ..textile import gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gully.yarn_weight_flags(con, self.cfg, day)
        finally:
            con.close()

    def save_gully_set(self, set_no, gate_kg, cones, who=""):
        """The owner's figures for one sized set: the gully weighed at the gate (kg) and/or the gully-cone (tube)
        count. Either may be given; a blank is not recorded."""
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            key = str(set_no).strip()
            if gate_kg not in (None, ""):
                manual.set_value(con, "gully_set", key, "gate_kg", gate_kg, who)
            if cones not in (None, ""):
                manual.set_value(con, "gully_set", key, "cones", cones, who)
            return {"ok": True}
        finally:
            con.close()

    def _save_gully_entry(self, scope, set_no, seq, kg, on, loom=None, void=None, who="",
                          gross=None, cones=None, cone_g=None, bags=None, bag_g=None):
        """One owner dated ledger entry (rewound yarn, or weft used) for a set, kept only in Smart Layer under the
        key '{set_no}|{seq}'. kg + date (+ optional loom); void=1 removes an entry. Dates stored as ordinals.
        A rewound entry may instead be weighed GROSS with a tare (gross, cones, cone_g, bags, bag_g): Smart Layer
        computes the net and stores it as kg, keeping the breakdown so the chip can show 'net X (gross Y)'."""
        from datetime import date as _date
        from .. import manual
        from ..textile import gully as _gully
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            key = (str(set_no).strip() + "|" + str(seq).strip())[:120]
            if void:
                manual.set_value(con, scope, key, "void", 1, who)
                return {"ok": True}
            if gross not in (None, ""):                      # gross/tare rewound entry -> compute & store the net
                net = _gully.rewound_net(gross, cones, cone_g, bags, bag_g)
                manual.set_value(con, scope, key, "kg", net, who)
                for fld, val in (("gross", gross), ("cones", cones), ("cone_g", cone_g), ("bags", bags), ("bag_g", bag_g)):
                    if val not in (None, ""):
                        manual.set_value(con, scope, key, fld, val, who)
            elif kg not in (None, ""):
                manual.set_value(con, scope, key, "kg", kg, who)
            if on:
                try:
                    manual.set_value(con, scope, key, "on", _date.fromisoformat(str(on)[:10]).toordinal(), who,
                                     note=str(on)[:10])
                except ValueError:
                    pass
            if loom not in (None, ""):
                manual.set_value(con, scope, key, "loom", loom, who)
            return {"ok": True}
        finally:
            con.close()

    def save_gully_done(self, set_no, done, who=""):
        """The owner's Done tick on a set (1 = fully rewound/closed, independent of pending reaching 0)."""
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            manual.set_value(con, "gully_set", str(set_no).strip(), "done", (1 if done else 0), who)
            return {"ok": True}
        finally:
            con.close()

    def save_gully_line(self, line_id, rewound, who=""):
        """The owner's rewound/fresh tick on one movement line (1 = rewound gully, 0 = fresh yarn). line_id is the
        composite 'date|doc_no|yarn' key (doc numbers repeat across dates, so a doc_no alone would collide)."""
        from .. import manual
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            manual.set_value(con, "gully_line", str(line_id).strip()[:120], "rewound", (1 if rewound else 0), who)
            return {"ok": True}
        finally:
            con.close()

    # ---- 0.24 Folding -------------------------------------------------------------------------
    def folding_rolls(self, audience="all", day=None, loom=None):
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.engine.rolls_view(con, self.cfg, day, audience=audience, loom=loom)
        finally:
            con.close()

    def folding_pieces(self, roll_id):
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.engine.pieces(con, str(roll_id)[:120])
        finally:
            con.close()

    def folding_summary(self, day=None):
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            out = folding.engine.summary(con, self.cfg, day)
            try:
                out["chase"] = folding.verify.missing_form_chase(con, self.cfg)   # 0.25.6: ERP rolls still awaiting a form
            except Exception:
                out["chase"] = []
            return out
        finally:
            con.close()

    def folding_piece_log(self, loom=None, quality=None, start=None, end=None):
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.engine.piece_log(con, self.cfg, loom=loom, quality=quality, start=start, end=end)
        finally:
            con.close()

    def save_folding_action(self, roll_id, action, who="", role="", detail=""):
        """An owner or folder action on a roll (accept / dispute / corrected / form_resent / remove_form / reread).
        Only logged in Smart Layer; the roll clears on its own at the next sync when the ERP matches."""
        from .. import folding
        allowed_owner = {"accept", "remove_form", "reread", "corrected"}
        allowed_folder = {"corrected", "dispute", "form_resent"}
        allowed = allowed_folder if role == "production" else (allowed_owner | allowed_folder)
        if action not in allowed:
            return {"ok": False, "error": "not allowed"}
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.engine.log_action(con, str(roll_id)[:120], action, who, role, str(detail)[:500])
        finally:
            con.close()

    # ---- 0.25.4 owner edits to a folding reading ------------------------------------------------
    def folding_forms(self, loom, cut_date):
        """The per-form readings for a loom's cut (id, side, fields, pieces, who last edited) - the owner edit list."""
        from .. import folding
        cols = folding.edits._READ_COLS
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            out = []
            for row in con.execute(
                    f"SELECT {','.join(cols)} FROM folding_readings WHERE loom = ? AND cut_date = ? "
                    "ORDER BY form_ix", (folding.edits._loom(loom), folding.edits._iso(cut_date))):
                d = dict(zip(cols, row))
                try:
                    d["pieces"] = json.loads(d.pop("pieces_json") or "[]")
                except (ValueError, TypeError):
                    d["pieces"] = []
                d["manual"] = (d.get("source") == "manual")
                out.append(d)
            lo, cd = folding.edits._loom(loom), folding.edits._iso(cut_date)
            # the production folder's marker on this cut (dispute / corrected / form_resent), shown on the owner's screen
            fa = con.execute("SELECT action, who, at FROM folding_actions WHERE roll_id LIKE ? "
                             "AND action IN ('dispute','corrected','form_resent') ORDER BY id DESC LIMIT 1",
                             (f"{lo}|{cd}|%",)).fetchone()
            note = {"action": fa[0], "who": fa[1], "at": fa[2]} if fa else None
            # item 16: the cut's footer tally - forms metres vs ERP vs the cut-to-cut scoreboard (summed over the rolls)
            tr = con.execute("SELECT COALESCE(SUM(forms_total_m),0), COALESCE(SUM(erp_total_m),0), "
                             "COALESCE(SUM(scoreboard_m),0) FROM folding_rolls WHERE loom=? AND cut_date=?",
                             (lo, cd)).fetchone()
            tally = {"forms_m": round(tr[0] or 0, 2), "erp_m": round(tr[1] or 0, 2), "scb_m": round(tr[2] or 0, 2)} if tr else None
            return {"loom": lo, "cut_date": cd, "forms": out, "folder_note": note, "tally": tally}
        finally:
            con.close()

    def folding_reading(self, reading_id):
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            r = folding.edits.reading(con, reading_id)
            return r if r else {"error": "not found"}
        finally:
            con.close()

    def folding_reading_save(self, reading_id, changes, who="", role=""):
        """Apply the owner's corrections to a reading, then refresh so the roll/summary recompute. Owner only."""
        from .. import folding
        base = int(self.cfg["folding"].get("fraction_base", 16) or 16)
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            res = folding.edits.apply_edit(con, reading_id, changes or {}, who=who, role=role, base=base,
                                           kind=(changes or {}).get("_kind") or "edit")
            if res.get("ok") and res.get("changed"):
                folding.engine.refresh(con, self.cfg)
            return res
        finally:
            con.close()

    def folding_reading_reread(self, photo_hash):
        """Owner-forced re-read of a form photo with the stronger model; returns a suggestion (not stored). Owner only."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.edits.force_reread(con, self.cfg, str(photo_hash)[:80])
        finally:
            con.close()

    def folding_needs(self):
        """0.25.15: everything in folding that needs a person, so nothing hides behind a count — the date-review queue
        (forms whose cut date was unreadable / out of window, held out of the rolls) and the photos that failed or are
        waiting to retry. Owner screen ('full'). The owner fixes a date in the normal reading editor (which clears the
        flag and rebuilds the roll); a failed photo can be retried or keyed in by hand."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            dates = folding.rolls.date_review(con, self.cfg)
            photos = folding.run.photo_problems(con)
            unlinked = folding.linking.gaps(con, self.cfg).get("unlinked_forms", [])   # 0.25.16: forms not linked to an ERP entry
            return {"dates": dates, "photos": photos, "unlinked": unlinked,
                    "counts": {"dates": len(dates), "photos": len(photos), "unlinked": len(unlinked)}}
        finally:
            con.close()

    def folding_photo_retry(self, photo_hash):
        """Owner: re-queue one failed/deferred form photo for an immediate re-read on the next folding tick."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"ok": folding.run.retry_one(con, str(photo_hash)[:80])}
        finally:
            con.close()

    def folding_reading_new(self, photo_hash, who="", role=""):
        """Owner: start a blank MANUAL reading for an unreadable photo, then return it so the editor opens on it."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            res = folding.edits.create_blank_reading(con, str(photo_hash)[:80], who=who, role=role)
            if res.get("ok"):
                folding.engine.refresh(con, self.cfg)
                res["reading"] = folding.edits.reading(con, res["id"])
            return res
        finally:
            con.close()

    def folding_link_entries(self):
        """0.25.16: the ERP production entries (trans_no) for the Link-forms picker."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"entries": folding.linking.entries(con, self.cfg)}
        finally:
            con.close()

    def folding_link_entry(self, trans_no):
        """The Link-forms screen for one entry: per loom the ERP side + selected/candidate forms + ✓/❌ status."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.linking.entry_links(con, self.cfg, str(trans_no))
        finally:
            con.close()

    def folding_link_save(self, trans_no, loom, reading_ids, who="", role="", sr_a=None):
        """Store one ROLL's form links for an entry (refused when locked / on a cross-roll clash), then return the
        refreshed entry so the screen updates."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            res = folding.linking.save_link(con, self.cfg, str(trans_no), loom, reading_ids, who=who, role=role, sr_a=sr_a)
            if res.get("ok"):
                res["entry"] = folding.linking.entry_links(con, self.cfg, str(trans_no))
            return res
        finally:
            con.close()

    def folding_link_lock(self, trans_no, locked, who="", role=""):
        """Lock or unlock an entry's links. Unlock is the owner's alone (the route enforces the role)."""
        from .. import folding
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return folding.linking.set_locked(con, str(trans_no), bool(locked), who=who, role=role)
        finally:
            con.close()

    def folding_photo(self, photo_hash):
        """The raw form photo bytes for the owner's edit screen. Returns (bytes, mime) or (b'', '')."""
        from ..folding import run as _frun
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _frun._photo_bytes(con, self.cfg, str(photo_hash)[:80]), "image/jpeg"
        finally:
            con.close()

    # ---- 0.24 Gate ----------------------------------------------------------------------------
    def gate_checks(self, audience="all", day=None):
        from .. import gate
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gate.engine.checks_view(con, self.cfg, day, audience=audience)
        finally:
            con.close()

    def gate_register(self, day=None):
        from .. import gate_register
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gate_register.view(con, self.cfg, day)
        finally:
            con.close()

    def today(self):
        """0.25.6 item 8: the consolidated morning summary as a list for the dashboard 'Today' card."""
        from .. import pushes
        from datetime import date as _date, timedelta as _td
        d = _date.today() - _td(days=1)
        def build():
            con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
            try:
                return {"date": d.isoformat(), "lines": pushes.morning_lines(self.cfg, con, d)}
            finally:
                con.close()
        return self._resp_cached("today", d.isoformat(), build)

    def search(self, text, role):
        from .. import search
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return search.query(con, self.cfg, text, role)
        finally:
            con.close()

    # 0.25.6 item 14: the digital loading voucher (packing slip)
    def _loading_con(self):
        return store.open_store(self.cfg.path(self.cfg["store"]["path"]))

    def loading_list(self, who, role, party=None, quality=None, day=None):
        from .. import loading
        con = self._loading_con()
        try:
            return {"vouchers": loading.list_vouchers(con, self.cfg, who, role, party, quality, day),
                    "weighed": self.cfg["loading"].get("weighed_qualities") or [], "role": role, "me": who}
        finally:
            con.close()

    def loading_get(self, vid):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.get(con, self.cfg, int(vid)) or {"error": "not found"}
        finally:
            con.close()

    def loading_reconcile(self, day=None):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.reconcile(con, self.cfg, day)
        finally:
            con.close()

    def loading_parties(self):
        con = self._loading_con()
        try:
            parties = [{"code": c, "name": n} for c, n in con.execute(
                "SELECT party_code, COALESCE(party_name, party_code) FROM parties ORDER BY 2")]
            qbyp = {}
            for pc, q in con.execute("SELECT DISTINCT party_code, quality FROM contracts WHERE quality IS NOT NULL"):
                qbyp.setdefault(str(pc), []).append(q)
            allq = sorted({q for (q,) in con.execute("SELECT DISTINCT quality FROM contracts WHERE quality IS NOT NULL")})
            return {"parties": parties, "qualities_by_party": qbyp, "qualities": allq}
        finally:
            con.close()

    def loading_save(self, data, who, role):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.save(con, self.cfg, data, who, role)
        finally:
            con.close()

    def loading_state(self, vid, state, who, role, reason=""):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.set_state(con, self.cfg, int(vid), state, who, role, reason)
        finally:
            con.close()

    def loading_link(self, vid, doc_no, who, role, remove=False):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.link(con, int(vid), doc_no, who, role, remove)
        finally:
            con.close()

    def loading_pdf(self, vid):
        from .. import loading
        con = self._loading_con()
        try:
            return loading.pdf_slip(con, self.cfg, int(vid))
        finally:
            con.close()

    # 0.25.6 item 20: the gate screens (inward/outward/store entries)
    def gate_app_list(self, who, role, kind=None, direction=None, day=None):
        from .. import gate_app, gate_match
        con = self._loading_con()
        try:
            entries = gate_app.list_entries(con, self.cfg, who, role, kind, direction, day)
            by_entry = gate_match.links_by_entry(con)                    # the auto ERP match status per entry
            for e in entries:
                e["erp"] = gate_match.entry_status(by_entry.get(e["id"], []))
            ga = self.cfg["gate_app"]
            return {"entries": entries, "role": role, "me": who,
                    "lang": ga.get("lang", "ur"), "labels": ga.get("labels", {})}
        finally:
            con.close()

    def gate_app_get(self, eid):
        from .. import gate_app, gate_match
        con = self._loading_con()
        try:
            e = gate_app.get_entry(con, self.cfg, int(eid))
            if not e:
                return {"error": "not found"}
            e["erp"] = gate_match.entry_status(gate_match.links_for_entry(con, int(eid)))
            return e
        finally:
            con.close()

    def gate_app_gaps(self):
        """Owner-only: the two gap lists (photos with no ERP pass; ERP passes with no photos)."""
        from .. import gate_match
        con = self._loading_con()
        try:
            return gate_match.gaps(con, self.cfg)
        finally:
            con.close()

    def gate_app_photos(self, no="", direc="", gatepass_id="", want_all=False):
        """The gate photos matched to an ERP gate pass (by its id, or by printed number + direction) — for the Gate
        tab / approval cards / Spotlight to show and open them. With want_all, the whole by-number map (for a screen
        that annotates many rows at once, e.g. the approval cards)."""
        from .. import gate_match
        con = self._loading_con()
        try:
            if want_all:
                return {"map": gate_match.photos_by_number(con)}
            if gatepass_id:
                return {"photos": gate_match.photos_for_gatepass(con, gatepass_id)}
            d = "".join(ch for ch in str(no or "") if ch.isdigit())
            if not d:
                return {"photos": []}
            idx = gate_match.photos_by_number(con)
            dirn = "in" if "in" in str(direc or "").lower() else ("out" if "out" in str(direc or "").lower() else "")
            got = idx.get(f"{dirn}|{d}") if dirn else (idx.get(f"in|{d}") or []) + (idx.get(f"out|{d}") or [])
            return {"photos": got or []}
        finally:
            con.close()

    def gate_slip_cards(self, entry_id="", gatepass_id="", no="", direc=""):
        """The GRN card(s) behind a gate entry's 'linked to ERP' chip (or one ERP slip, from the Gate tab / search):
        each matched gate pass's header + item lines + gate photos. By entry_id -> all its linked slips; by
        gatepass_id -> just that slip; by printed no (+ direction) -> every slip with that number. Gate photos are
        private, so this route is gated like /api/gate-app/photos."""
        from .. import gate_match
        con = self._loading_con()
        try:
            if str(entry_id or "").strip():
                ids = [l["gatepass_id"] for l in gate_match.links_for_entry(con, int(entry_id))]
            elif str(gatepass_id or "").strip():
                ids = [gatepass_id]
            elif str(no or "").strip():
                ids = gate_match.gatepass_ids_by_number(con, no, direc)
            else:
                ids = []
            return {"slips": gate_match.slip_cards(con, ids)}
        finally:
            con.close()

    def gate_app_att_list(self, day=None, start=None, end=None):
        from .. import gate_records
        con = self._loading_con()
        try:
            return {"records": gate_records.list_attendance(con, self.cfg, day, start, end),
                    "pages": gate_records.pages(self.cfg),
                    "missing": gate_records.missing_attendance(con, self.cfg)}
        finally:
            con.close()

    def gate_app_att_save(self, data, who, role):
        from .. import gate_records
        con = self._loading_con()
        try:
            return gate_records.save_attendance(con, self.cfg, data, who, role)
        finally:
            con.close()

    def gate_app_att_upload(self, rid, b64, mime="image/jpeg", ext="jpg", caption=""):
        from .. import gate_records
        import base64 as _b64
        try:
            data = _b64.b64decode((b64 or "").split(",")[-1])
        except Exception:
            return {"ok": False, "error": "bad image data"}
        con = self._loading_con()
        try:
            return gate_records.upload_attendance_photo(con, self.cfg, int(rid), data, mime=mime, ext=ext, caption=caption)
        finally:
            con.close()

    def gate_app_typed_list(self, kind, day=None, start=None, end=None):
        from .. import gate_records
        con = self._loading_con()
        try:
            out = {"records": gate_records.list_typed(con, self.cfg, kind, day, start, end)}
            if kind == "meter_solar":
                out["fields"] = gate_records.meter_fields(self.cfg)
                out["times"] = list(self.cfg["gate_app"].get("meter_solar_times") or ["Morning", "Evening"])
            if kind == "yarn_stock":
                out["yarn_types"] = gate_records.yarn_types_seen(con, self.cfg)
                out["canon"] = list(self.cfg["gate_app"].get("yarn_type_canon") or [])
                try:
                    out["compare"] = gate_records.physical_yarn_vs_live(con, self.cfg, day)
                except Exception:
                    out["compare"] = []
            if kind == "beam_stock":
                out["canon"] = list(self.cfg["gate_app"].get("beam_qualities") or [])
            return out
        finally:
            con.close()

    def gate_app_typed_carry(self, kind, ref=""):
        from .. import gate_records
        con = self._loading_con()
        try:
            return {"fields": gate_records.carry_forward(con, self.cfg, kind, ref or None)}
        finally:
            con.close()

    def gate_app_typed_save(self, kind, data, who, role):
        from .. import gate_records
        con = self._loading_con()
        try:
            return gate_records.save_typed(con, self.cfg, kind, data, who, role)
        finally:
            con.close()

    def gate_app_typed_upload(self, kind, rid, b64, mime="image/jpeg", ext="jpg", caption=""):
        from .. import gate_records
        import base64 as _b64
        try:
            data = _b64.b64decode((b64 or "").split(",")[-1])
        except Exception:
            return {"ok": False, "error": "bad image data"}
        con = self._loading_con()
        try:
            return gate_records.upload_record_photo(con, self.cfg, kind, int(rid), data, mime=mime, ext=ext, caption=caption)
        finally:
            con.close()

    def gate_app_att_pack(self, start="", end=""):
        """Build the half-month attendance pack for a period (owner). Defaults to the half-month that just ended."""
        from .. import gate_pack
        from datetime import date as _date
        con = self._loading_con()
        try:
            if start and end:
                s, e = _date.fromisoformat(str(start)[:10]), _date.fromisoformat(str(end)[:10])
                lbl = None
            else:
                s, e, lbl = gate_pack.pack_period(_date.today())
            return gate_pack.build_pack(con, self.cfg, s, e, lbl)
        except Exception as ex:
            return {"ok": False, "error": str(ex)[:150]}
        finally:
            con.close()

    def gate_app_daily(self, day=""):
        """Build the daily-summary PDF for a day (default today) and link it. Owner."""
        from .. import gate_daily
        from datetime import date as _date
        con = self._loading_con()
        try:
            return gate_daily.build_daily(con, self.cfg, day or _date.today().isoformat())
        finally:
            con.close()

    def gate_app_import_sheet(self, force=False):
        """Run the one-time import of the old gate sheet. Owner. Re-runnable; refuses past cut-over unless force."""
        from .. import gate_migrate
        con = self._loading_con()
        try:
            return gate_migrate.import_sheet(con, self.cfg, force=bool(force))
        finally:
            con.close()

    def folding_app_missing(self):
        from ..folding import appintake
        con = self._loading_con()
        try:
            return {"missing": appintake.missing_forms(con, self.cfg), "uploaded_today": appintake.uploaded_today(con)}
        finally:
            con.close()

    def folding_app_upload(self, body):
        from ..folding import appintake
        import base64 as _b64
        try:
            data = _b64.b64decode((body.get("data") or "").split(",")[-1])
        except Exception:
            return {"ok": False, "error": "bad image data"}
        con = self._loading_con()
        try:
            res = appintake.app_upload(con, self.cfg, data, body.get("loom"), mime=str(body.get("mime", "image/jpeg")),
                                       ext=str(body.get("ext", "jpg")))
            res["uploaded_today"] = appintake.uploaded_today(con)
            return res
        finally:
            con.close()

    def gate_app_save(self, data, who, role):
        from .. import gate_app
        con = self._loading_con()
        try:
            return gate_app.save_entry(con, self.cfg, data, who, role)
        finally:
            con.close()

    def gate_app_state(self, eid, state, who, role, reason=""):
        from .. import gate_app
        con = self._loading_con()
        try:
            return gate_app.set_entry_state(con, self.cfg, int(eid), state, who, role, reason)
        finally:
            con.close()

    def gate_app_upload(self, entry_kind, eid, role_name, b64, mime="image/jpeg", ext="jpg", caption=""):
        from .. import gate_app
        import base64 as _b64
        try:
            data = _b64.b64decode((b64 or "").split(",")[-1])
        except Exception:
            return {"ok": False, "error": "bad image data"}
        con = self._loading_con()
        try:
            return gate_app.upload_photo(con, self.cfg, entry_kind, int(eid), role_name, data, mime=mime, ext=ext, caption=caption)
        finally:
            con.close()

    def gate_app_remove_photo(self, pid):
        from .. import gate_app
        con = self._loading_con()
        try:
            return gate_app.remove_photo(con, int(pid))
        finally:
            con.close()

    def gate_app_read(self, pid, eid=None):
        """Read one slip photo now (Stage 2c) and return the updated entry so the form refills."""
        from .. import gate_app
        con = self._loading_con()
        try:
            res = gate_app.read_photo(con, self.cfg, int(pid))
            res["entry"] = gate_app.get_entry(con, self.cfg, int(eid or res.get("entry_id") or 0))
            return res
        finally:
            con.close()

    def save_gate_action(self, check_id, action, who="", role="", detail=""):
        from .. import gate
        if action not in ("accept", "dispute", "rematch"):
            return {"ok": False, "error": "not allowed"}
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return gate.engine.log_action(con, str(check_id)[:160], action, who, role, str(detail)[:500])
        finally:
            con.close()

    def closing_counts(self, day, party, quality=None):
        """The warp/weft closing counts in effect for a party's closing, prefilled for the editable dashboard panel,
        plus the party's qualities and any cross-party fabric deliveries."""
        from ..textile import closing as cl
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return cl.closing_counts(con, self.cfg, day, party or None, quality or None)
        finally:
            con.close()

    def save_closing_counts(self, counts, who, party, scope="yarn", clear=()):
        """Persist edited closing counts to the side file next to config.toml and apply them to this running server.
        scope 'yarn' saves the yarn default (all parties); 'party' saves for the selected party only. Only counts
        that differ from the current effective value are written (so an unchanged row never freezes config.toml)."""
        from .. import config as cfgmod
        from ..textile.method import Method
        method = Method(self.cfg["closing"])
        if scope == "party":                              # compare against the party's effective count
            pov = method.settings(party=party).get("_yarns", {})
            current = {str(c): {**method.yarn(c), **pov.get(str(c), {})} for c in set(counts or {})}
        else:                                             # compare against the yarn default
            current = {str(c): dict(method.yarn(c)) for c in set(counts or {})}
        current = {c: {k: v.get(k, v.get("closing_count")) for k in ("warp_closing_count", "weft_closing_count")}
                   for c, v in current.items()}
        res = cfgmod.save_closing_counts(self.cfg.base_dir, counts, who, party, scope=scope, clear=clear, current=current)
        if res.get("ok") and self.cfg.source_path:        # reload so the saved (and cleared) counts take effect now
            try:
                self.cfg = cfgmod.load(self.cfg.source_path)
            except Exception:
                pass
        return res

    def acknowledge(self, fid, title="", who="", undo=False, severity=""):
        """Mark a Needs-attention finding read (or restore it). Kept in the local store's state by its STABLE
        fingerprint with the severity it was read at, so it stays read even as its figures change and only returns
        if it escalates; 'undo' restores it to unread."""
        from datetime import datetime
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            if undo:
                store.ack_delete(con, fid)
            elif fid:
                now = datetime.now()
                store.ack_put(con, fid, str(title)[:200], str(who)[:60],
                              now.strftime("%Y-%m-%d %H:%M"), (severity or "WATCH"),
                              now.strftime("%Y-%m-%d"))
            return {"ok": True, "count": store.ack_count(con)}
        finally:
            con.close()

    def set_ui_style(self, style):
        """Item AE: remember the dashboard look & feel skin for this login (so it follows across phone and PC)."""
        style = "samsung" if style == "android" else style        # the old skin id, remapped (One UI, not Material You)
        style = style if style in ("classic", "ios", "samsung") else "classic"
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            store.set_state(con, "ui_style", style)
            return {"ok": True, "style": style}
        finally:
            con.close()

    def set_ui_theme(self, theme):
        """Item AE: remember the Auto / Light / Dark choice for this login (so it follows across phone and PC)."""
        theme = theme if theme in ("auto", "light", "dark") else "auto"
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            store.set_state(con, "ui_theme", theme)
            return {"ok": True, "theme": theme}
        finally:
            con.close()

    def ledger(self, account):
        from . import finance
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return finance.ledger(con, account)
        finally:
            con.close()

    def fin_parties(self, chip, q):
        from . import finance
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"parties": finance.parties(con, chip or "all", q or "")}
        finally:
            con.close()

    def fin_group(self, group):
        from . import finance
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return {"ledger": finance.group_ledger(con, group)}
        finally:
            con.close()

    def fin_daily(self, day):
        from . import finance
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return finance.daily(con, day or date.today())
        finally:
            con.close()

    def _looms_call(self, fn, *a):
        from . import looms
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return getattr(looms, fn)(con, self.cfg, *a)
        finally:
            con.close()

    def loom_efficiency(self, d0=None, d1=None, dates=None):
        return self._looms_call("efficiency", d0, d1, dates)

    def loom_days(self, code, d0=None, d1=None, dates=None):
        return self._looms_call("loom_days", code, d0, d1, dates)

    def loom_efficiency_report(self, d0=None, d1=None, dates=None):
        return self._looms_call("efficiency_report", d0, d1, dates)

    def scoreboard_date(self, day=None):
        return self._looms_call("scoreboard_date", day)

    def scoreboard_trend(self, d0=None, d1=None):
        return self._looms_call("trend", d0, d1)

    def month_check(self, month=None):
        return self._looms_call("month_check", month)

    def month_check_report(self, month=None):
        from datetime import date as _date
        day = _date.fromisoformat(month + "-01") if month else None
        return self._looms_call("month_check_report", day)

    def loom_ledger(self, code, d0=None, d1=None):
        return self._looms_call("ledger", code, d0, d1)

    def loom_ledger_all(self, d0=None, d1=None):
        return self._looms_call("ledger_all", d0, d1)

    def loom_ledger_report(self, code, d0=None, d1=None):
        return self._looms_call("ledger_report", code, d0, d1)

    def loom_list(self):
        return self._looms_call("loom_list")

    def _weft_call(self, fn, *a):
        from ..textile import weft_issue
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return getattr(weft_issue, fn)(con, self.cfg, *a)
        finally:
            con.close()

    def weft_check(self):
        return self._weft_call("weft_issue", None)

    def weft_monthly(self):
        return self._weft_call("weft_monthly", None)

    def production_verify(self, day=None, d_from=None, d_to=None):
        from ..folding import verify
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return verify.production_status(con, self.cfg, day, d_from, d_to)
        finally:
            con.close()

    def _stock_call(self, fn, *a):
        from . import stockcount
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return getattr(stockcount, fn)(con, self.cfg, *a)
        finally:
            con.close()

    def stock_counts(self):
        return self._stock_call("list_counts")

    def stock_count(self, cid):
        return self._stock_call("get_count", cid)

    def closing_stock(self, month=None):
        return self._stock_call("closing", month)

    def stock_prefill(self):
        return {"body": self._stock_call("prefill")}

    def weft_check_report(self):
        return self._weft_call("weft_issue_report", None)

    def weft_stock(self):
        """0.25.6 item 11: the weft live-stock ledger per count (pool / floor / godown-by-production vs ERP godown)."""
        from ..textile import weft_stock
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return weft_stock.positions(con, self.cfg)
        finally:
            con.close()

    def weft_stock_report(self):
        from ..textile import weft_stock
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return weft_stock.report(con, self.cfg)
        finally:
            con.close()

    def scoreboard_live(self):
        """The live running-shift scoreboard efficiency (reuses the Overview tile source) + the sensor live panel."""
        from . import data as _data, looms
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            live = _data._scb_today(con, self.cfg)
            return {"live": live, "sensor": looms.sensor_live(con, self.cfg)}
        finally:
            con.close()

    def sensor_episode(self, a_code, b_code, t_from, t_to):
        """Both looms' stop timeline for a sensor-swap episode (Open from a Needs-attention item, item D)."""
        from ..audit import sensor
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return sensor.episode_timeline(con, self.cfg, a_code, b_code, t_from, t_to)
        finally:
            con.close()

    def sized_beams(self):
        """Each sized beam waiting for a loom - the Weaving 'Sized, waiting' tile drill-down (item L)."""
        from . import data as _data
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return _data.sized_beam_list(con, self.cfg)
        finally:
            con.close()

    def weft(self, contract="", period="month"):
        """Scoreboard-vs-ERP weft (item J): all contracts, or one contract's per-week/month breakdown."""
        from ..textile import weft_check
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            if contract:
                return {"contract": contract, "compare": weft_check.weft_compare(con, self.cfg, contract),
                        "periods": weft_check.weft_by_period(con, self.cfg, contract, period or "month")}
            return weft_check.weft_overview(con, self.cfg)
        finally:
            con.close()

    def purchasing(self, q="", only="all"):
        from . import purchasing
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return purchasing.overview(con, self.cfg, q or "", only or "all")
        finally:
            con.close()

    def purchasing_item(self, item):
        from . import purchasing
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return purchasing.item_pos(con, item)
        finally:
            con.close()

    def edits(self, d0=None, d1=None, user="", area="", action="", doc="", limit=500):
        """The Edits tab list (item 31): ERP edit history, newest first, filtered."""
        from .. import erp_edits
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            return erp_edits.list_edits(con, self.cfg, d0, d1, user or None, area or None,
                                        action or None, doc or None, int(limit or 500))
        finally:
            con.close()

    def edit_detail(self, event_id):
        """Every field old → new for one change event."""
        from .. import erp_edits
        con = store.open_store(self.cfg.path(self.cfg["store"]["path"]))
        try:
            try:
                eid = float(event_id)
            except (TypeError, ValueError):
                return None
            return erp_edits.detail(con, self.cfg, eid)
        finally:
            con.close()

    def ask(self, session, question):
        import os
        try:
            from ..ask import Assistant
        except ImportError:
            return {"answer": "Chat is not set up yet: on the server run  python -m pip install anthropic  and restart.",
                    "queries": []}
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            return {"answer": "Chat is not set up yet: add ANTHROPIC_API_KEY to the .env file on the server and restart.",
                    "queries": []}
        with self.lock:
            bot = self.sessions.get(session)
            if bot is None:
                if len(self.sessions) >= MAX_SESSIONS:
                    self.sessions.pop(next(iter(self.sessions)))
                bot = self.sessions[session] = Assistant(self.cfg)
        answer, queries = bot.ask(question)
        return {"answer": answer, "queries": queries}


def _static_response(name):
    """A bundled static file (Chart.js etc.) from web/static - offline, no CDN. Returns (code, body, ctype, headers)."""
    name = name.replace("\\", "/").lstrip("/")
    if "/" in name or ".." in name:
        return 404, {"error": "not found"}, "application/json", {}
    p = Path(__file__).with_name("static") / name
    if not p.is_file():
        return 404, {"error": "not found"}, "application/json", {}
    ctype = {"js": "application/javascript; charset=utf-8", "css": "text/css; charset=utf-8",
             "woff2": "font/woff2", "svg": "image/svg+xml"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
    return 200, p.read_bytes(), ctype, {"Cache-Control": "max-age=86400"}


def _parse_counts(text):
    """Edited closing counts from the ?counts= query (JSON {code: {warp_closing_count, weft_closing_count}}).
    Bad or out-of-range values are dropped; an empty / broken string gives no overrides."""
    if not text:
        return {}
    try:
        raw = json.loads(text)
    except (ValueError, TypeError):
        return {}
    out = {}
    if isinstance(raw, dict):
        for code, vals in list(raw.items())[:300]:
            if not isinstance(vals, dict):
                continue
            keep = {}
            for k in ("warp_closing_count", "weft_closing_count"):
                v = vals.get(k)
                try:
                    if v not in (None, "", "-") and 0 < float(v) <= 500:
                        keep[k] = float(v)
                except (TypeError, ValueError):
                    pass
            if keep:
                out[str(code)] = keep
    return out


def _report_body(app, rep, name, tag, fmt, cell):
    """Turn a built Report into a (code, body, ctype, headers) response in json / csv / pdf. Shared by the report
    endpoint and the recomputed-closing endpoint so they render and download identically."""
    from .. import PRODUCT
    if fmt == "csv":
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(rep.columns)
        w.writerows(rep.rows)
        return 200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="{name}_{tag}.csv"'}
    if fmt == "pdf":
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = rep.write_pdf(tmp, f"{name}_{tag}.pdf", app.cfg["company"]["name"], PRODUCT)
            body = Path(p).read_bytes()
        return 200, body, "application/pdf", {"Content-Disposition": f'attachment; filename="{name}_{tag}.pdf"'}
    if fmt in ("xlsx", "excel"):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = rep.write_xlsx(tmp, f"{name}_{tag}.xlsx", app.cfg["company"]["name"])
            body = Path(p).read_bytes()
        return (200, body, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                {"Content-Disposition": f'attachment; filename="{name}_{tag}.xlsx"'})
    return 200, {"title": rep.title, "columns": rep.columns, "summary": rep.summary,
                 "rows": [[cell(v) for v in r] for r in rep.rows], "date": tag}, "application/json", {}


def get_response(app, path, query, check_licence=True):
    """Shared GET routing for the dashboard API, used by BOTH the on-prem server and the cloud (one App per tenant).
    The caller does its own authentication first. Returns (code, body, ctype, headers); body is bytes (page / static
    / download) or a dict (sent as JSON)."""
    from .. import licence, report_registry
    from ..reports import fmt as cell
    if path in ("/", "/index.html", "/urgent"):          # /urgent: a home-screen deep link straight to the Urgent tab
        return 200, PAGE.read_bytes(), "text/html; charset=utf-8", {}
    if path == "/manifest.webmanifest":                  # "Add to Home Screen" → a named, standalone shortcut
        man = {"name": "Urgent approvals", "short_name": "Approvals", "start_url": "/urgent", "scope": "/",
               "display": "standalone", "background_color": "#f5f6f8", "theme_color": "#0d7a68",
               "icons": [{"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"}]}
        return 200, json.dumps(man).encode("utf-8"), "application/manifest+json; charset=utf-8", {}
    if path == "/apple-touch-icon.png" or path == "/apple-touch-icon-precomposed.png":
        ic = Path(__file__).with_name("apple-touch-icon.png")
        if ic.exists():
            return 200, ic.read_bytes(), "image/png", {"Cache-Control": "max-age=86400"}
        return 404, {"error": "no icon"}, "application/json", {}
    if path.startswith("/static/"):
        return _static_response(path[len("/static/"):])
    if path == "/floor":                                 # item AU: the factory-floor display page (view-only)
        return 200, FLOOR_PAGE.read_bytes(), "text/html; charset=utf-8", {}
    if path == "/api/floor":                             # item AU: the floor payload - NO finance, NO party names
        return 200, app.floor_data(), "application/json", {}
    if path == "/folding":                               # 0.24: the production folder's "Roll differences" page
        return 200, FOLDING_PAGE.read_bytes(), "text/html; charset=utf-8", {}
    if path == "/approvals":                             # 0.25: the sender / owner approval screens (mobile)
        return 200, APPROVALS_PAGE.read_bytes(), "text/html; charset=utf-8", {}
    if path in ("/api/folding/rolls", "/api/folding/review", "/api/folding/differences", "/api/folding/pieces",
                "/api/folding/summary", "/api/folding/piece-log"):   # 0.24 Folding (licence checked below for the owner views)
        p = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
        loom = int(p["loom"]) if str(p.get("loom", "")).isdigit() else None
        day = None
        try:
            day = date.fromisoformat(p["date"]) if p.get("date") else None
        except ValueError:
            pass
        if path == "/api/folding/pieces":
            return 200, app.folding_pieces(p.get("roll", "")), "application/json", {}
        if path == "/api/folding/summary":
            return 200, app.folding_summary(day), "application/json", {}
        if path == "/api/folding/piece-log":
            return 200, app.folding_piece_log(loom=loom, quality=p.get("quality"), start=p.get("start"),
                                              end=p.get("end")), "application/json", {}
        aud = "folder" if path == "/api/folding/differences" else ("owner" if path == "/api/folding/review" else "all")
        return 200, app.folding_rolls(audience=aud, day=day, loom=loom), "application/json", {}
    if path in ("/api/gate/checks", "/api/gate/review"):      # 0.24 Gate photo checks
        p = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
        day = None
        try:
            day = date.fromisoformat(p["date"]) if p.get("date") else None
        except ValueError:
            pass
        return 200, app.gate_checks(audience=("review" if path == "/api/gate/review" else "all"), day=day), "application/json", {}
    if path == "/api/gate/register-check":                    # 0.25.6 item 12: gate register (Google Sheet) vs ERP
        p = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
        day = None
        try:
            day = date.fromisoformat(p["date"]) if p.get("date") else None
        except ValueError:
            pass
        return 200, app.gate_register(day=day), "application/json", {}
    if path == "/api/today":                                  # 0.25.6 item 8: the consolidated "Today" summary
        return 200, app.today(), "application/json", {}
    if path == "/api/licence":
        st = licence.status(app.cfg)
        return 200, {"state": st.state, "message": st.message, "allowed": st.allowed,
                     "warning": st.warning, "machine": licence.machine_id()}, "application/json", {}
    if path == "/api/sync/status":                       # progress of a manual Sync now / Full sync (no data exposed)
        return 200, app.sync_status(), "application/json", {}
    if path == "/api/reports":
        return 200, {"reports": [{"name": n, "label": label, "range": rng, "section": report_registry.section_of(n)}
                                 for n, label, rng in report_registry.menu()]}, "application/json", {}
    if path == "/api/reports/file":                      # download a saved report file (licensed below via the list block)
        params = {k: _unquote(v) for p in query.split("&") if "=" in p for k, v in [p.split("=", 1)]}
        body = app.report_file(params.get("name", ""))
        if body is None:
            return 404, {"error": "file not found"}, "application/json", {}
        name = params["name"]
        ctype = "application/pdf" if name.lower().endswith(".pdf") else "text/csv; charset=utf-8"
        return 200, body, ctype, {"Content-Disposition": f'attachment; filename="{name}"'}
    if path in ("/api/data", "/api/report", "/api/entities", "/api/browse", "/api/ledger",
                "/api/finance/parties", "/api/finance/daily", "/api/finance/group", "/api/closing", "/api/closing/counts",
                "/api/store/issues", "/api/store/rates", "/api/store/slip", "/api/store/loom",
                "/api/manual", "/api/manual/history", "/api/closing/contracts", "/api/closing/sheet",
                "/api/closing/count-review", "/api/closing/counts-saved",
                "/api/gully", "/api/gully/sets", "/api/gully/lines", "/api/gully/quality", "/api/setyield",
                "/api/contracts-all", "/api/contract-report",
                "/api/feed", "/api/feed/production", "/api/fabric/history", "/api/fabric/dispatches", "/api/finance/sales", "/api/finance/banks", "/api/finance/cost", "/api/finance/realcost", "/api/beams/live",
                "/api/edits", "/api/edits/detail",
                "/api/looms/efficiency", "/api/looms/days", "/api/looms/list",
                "/api/looms/ledger", "/api/looms/ledger-all", "/api/looms/monthcheck", "/api/looms/weftcheck",
                "/api/looms/weftmonthly", "/api/looms/weftstock", "/api/looms/prodverify",
                "/api/stock-counts", "/api/stock-count", "/api/closing-stock",
                "/api/scoreboard", "/api/scoreboard/trend", "/api/scoreboard/live", "/api/sensor/episode",
                "/api/weaving/sized-beams", "/api/weft",
                "/api/purchasing", "/api/purchasing/item",
                "/api/reports/files", "/api/changes"):
        if check_licence:
            st = licence.status(app.cfg)
            if not st.allowed:
                return 403, {"licence": st.message, "machine": licence.machine_id()}, "application/json", {}
        params = {k: _unquote(v) for p in query.split("&") if "=" in p for k, v in [p.split("=", 1)]}
        if path == "/api/entities":
            return 200, {"entities": app.entities()}, "application/json", {}
        if path == "/api/browse":
            data = app.browse(params.get("entity", ""), params.get("q", ""), params.get("sort", ""),
                              params.get("dir", "desc"), params.get("limit", 200), params.get("offset", 0))
            return (200, data, "application/json", {}) if data else (404, {"error": "unknown data set"}, "application/json", {})
        if path == "/api/ledger":
            led = app.ledger(params.get("account", ""))
            return (200, led, "application/json", {}) if led else (404, {"error": "unknown account"}, "application/json", {})
        if path == "/api/finance/parties":
            return 200, app.fin_parties(params.get("group", "all"), params.get("q", "")), "application/json", {}
        if path == "/api/finance/group":                 # cash/bank transaction history for the Overview drill-down
            g = params.get("group", "cash")
            return 200, app.fin_group(g if g in ("cash", "bank") else "cash"), "application/json", {}
        if path == "/api/finance/banks":                 # per-bank balances (Overview bank tile drill, #2)
            return 200, app.bank_accounts(), "application/json", {}
        if path == "/api/finance/cost":                  # cost per metre: headline + historic (Overview tile drill, #25)
            try:
                cday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.cost_metre(cday), "application/json", {}
        if path == "/api/finance/realcost":              # item AQ: real cash cost/metre + FBR challan tracking
            try:
                cday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.real_cost(cday), "application/json", {}
        if path == "/api/beams/live":                    # 0.23.0: live beam-balance + efficiency screen
            return 200, app.beam_balance(), "application/json", {}
        if path == "/api/store/issues":                  # last issues of one item (store drill-down)
            return 200, app.issue_history(params.get("item", ""), params.get("limit", 20)), "application/json", {}
        if path in ("/api/store/rates", "/api/store/loom"):   # rates audit / loom consumption drill (optional from/to)
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            if path == "/api/store/rates":
                return 200, app.rates_audit(params.get("item", ""), a0, a1), "application/json", {}
            return 200, app.loom_lines(params.get("loom", ""), a0, a1), "application/json", {}
        if path == "/api/store/slip":                    # one issue slip's lines
            return 200, app.slip_lines(params.get("doc", "")), "application/json", {}
        if path == "/api/closing/counts-saved":          # the saved physical fabric counts (prefill the entry panel)
            return 200, app.fabric_counts(), "application/json", {}
        if path == "/api/closing/count-review":          # ERP vs last physical count per contract+quality (#3)
            try:
                cday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.fabric_count_review(cday), "application/json", {}
        if path in ("/api/gully", "/api/gully/sets", "/api/gully/lines", "/api/gully/quality", "/api/setyield"):   # Gully Book / Set Yield
            try:
                gday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            if path == "/api/gully/sets":
                return 200, app.gully_sets(gday), "application/json", {}
            if path == "/api/gully/lines":
                return 200, app.gully_lines(gday), "application/json", {}
            if path == "/api/gully/quality":
                return 200, app.gully_quality(gday), "application/json", {}
            if path == "/api/setyield":
                return 200, app.set_yield(gday), "application/json", {}
            return 200, app.gully_book(gday), "application/json", {}
        if path == "/api/contracts-all":                  # every contract (open + closed) for the contract-report picker
            return 200, app.contracts_all(), "application/json", {}
        if path == "/api/contract-report":                # the closing report by contract or by quality (json / pdf / xlsx)
            mode = params.get("mode", "contract")
            party = params.get("party", "")
            key = params.get("quality", "") if mode == "quality" else params.get("contract", "")
            if not key or (mode == "quality" and not party):
                return 400, {"error": "contract (or party+quality for mode=quality) required"}, "application/json", {}
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "xlsx", "excel"):
                body, ctype, fname = app.contract_report_file(mode, key, party, fmt)
                return 200, body, ctype, {"Content-Disposition": f'attachment; filename="{fname}"'}
            return 200, app.contract_report(mode, key, party), "application/json", {}
        if path == "/api/closing/contracts":             # contracts for the closing picker (optional party filter)
            return 200, app.closing_contracts(params.get("party", "")), "application/json", {}
        if path == "/api/closing/sheet":                 # IGP yarn + OGP fabric date-wise for a party/contract
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):   # downloadable: combined table + live-formula workbook
                rep = app.closing_sheet_report(params.get("party", ""), params.get("contract", ""), params.get("quality", ""))
                return _report_body(app, rep, "closing-sheet", (date.today()).isoformat(), fmt, cell)
            return 200, app.closing_sheet(params.get("party", ""), params.get("contract", ""), params.get("quality", "")), "application/json", {}
        if path == "/api/manual":                        # manual inputs (latest per key) for a scope
            return 200, app.manual_list(params.get("scope", ""), params.get("field", "")), "application/json", {}
        if path == "/api/manual/history":                # edit history of one manual input
            return 200, app.manual_history(params.get("scope", ""), params.get("key", ""), params.get("field", "")), "application/json", {}
        if path == "/api/changes":                       # what changed since the client's last refresh (animations)
            return 200, app.changes(params.get("since", "")), "application/json", {}
        if path == "/api/reports/files":                 # saved report files for the Reports page
            return 200, app.reports_files(), "application/json", {}
        if path in ("/api/fabric/history", "/api/fabric/dispatches", "/api/finance/sales"):   # optional from/to range
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            if path == "/api/fabric/history":
                return 200, app.fabric_history(a0, a1), "application/json", {}
            if path == "/api/fabric/dispatches":                # item AL: this month's dispatch lines
                return 200, app.dispatches_month(a1), "application/json", {}
            # sales drill (#28): a month (?month=YYYY-MM) or the Overview date (?date=), + the 12-month history
            try:
                sday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                sday = None
            return 200, app.month_sales(a0, a1, day=sday, month=params.get("month") or None,
                                        history=(params.get("history") == "1")), "application/json", {}
        if path in ("/api/looms/efficiency", "/api/looms/days"):   # loom efficiency by date range / ticked dates (#30a)
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            picked = [s for s in (params.get("dates", "").split(",")) if s] or None
            if path == "/api/looms/days":
                return 200, app.loom_days(params.get("loom", ""), a0, a1, picked), "application/json", {}
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                rep = app.loom_efficiency_report(a0, a1, picked)
                return _report_body(app, rep, "loom-efficiency", date.today().isoformat(), fmt, cell)
            return 200, app.loom_efficiency(a0, a1, picked), "application/json", {}
        if path == "/api/looms/list":                    # 0.24: the loom dropdown for the ledger (idle looms marked)
            return 200, app.loom_list(), "application/json", {}
        if path == "/api/looms/weftcheck":               # 0.24: weft issued to looms vs the scoreboard plan (count margin)
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                return _report_body(app, app.weft_check_report(), "weft-check", date.today().isoformat(), fmt, cell)
            return 200, app.weft_check(), "application/json", {}
        if path == "/api/looms/weftmonthly":             # 0.24: per-family month-by-month surplus vs contract (both bases)
            return 200, app.weft_monthly(), "application/json", {}
        if path == "/api/looms/weftstock":               # 0.25.6 item 11: weft live stock per count
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                return _report_body(app, app.weft_stock_report(), "weft-stock", date.today().isoformat(), fmt, cell)
            return 200, app.weft_stock(), "application/json", {}
        if path == "/api/stock-counts":                  # 0.24: list the stock-count vouchers
            return 200, app.stock_counts(), "application/json", {}
        if path == "/api/stock-count":                   # 0.24: one voucher (id), or a fresh prefill (new=1)
            if params.get("new") == "1":
                return 200, app.stock_prefill(), "application/json", {}
            try:
                cid = int(params.get("id", "0"))
            except ValueError:
                return 400, {"error": "id must be a number"}, "application/json", {}
            d = app.stock_count(cid)
            return (200, d, "application/json", {}) if d else (404, {"error": "unknown count"}, "application/json", {})
        if path == "/api/closing-stock":                 # 0.24: the Closing view (latest approved count vs system)
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                from datetime import date as _date
                mo = params.get("month")
                rep = app._stock_call("closing_report", (_date.fromisoformat(mo + "-01") if mo else None))
                return _report_body(app, rep, "closing-stock", date.today().isoformat(), fmt, cell)
            return 200, app.closing_stock(params.get("month") or None), "application/json", {}
        if path == "/api/looms/prodverify":              # 0.24: each ERP production roll verified vs forms + scoreboard
            try:
                pday = date.fromisoformat(params["date"]) if params.get("date") else None
                pfrom = date.fromisoformat(params["from"]) if params.get("from") else None
                pto = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "date / from / to must be YYYY-MM-DD"}, "application/json", {}
            if pfrom and pto:                             # 0.25.14: guard a bad / huge range (a half-typed year used
                if pfrom > pto:                           # to pull all history and get stuck) - the UI shows this text
                    return 400, {"error": "The From date is after the To date."}, "application/json", {}
                span = (pto - pfrom).days + 1
                if span > PRODVERIFY_MAX_DAYS:
                    return 400, {"error": f"Please choose a range of {PRODVERIFY_MAX_DAYS} days or less "
                                          f"(this range is {span} days)."}, "application/json", {}
            return 200, app.production_verify(pday, pfrom, pto), "application/json", {}
        if path == "/api/looms/monthcheck":              # 0.24: month-end closing check per loom, ERP vs scoreboard
            month = params.get("month") or None
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                return _report_body(app, app.month_check_report(month), "month-check", date.today().isoformat(), fmt, cell)
            return 200, app.month_check(month), "application/json", {}
        if path in ("/api/looms/ledger", "/api/looms/ledger-all"):   # 0.24: per-loom day ledger / all-looms summary
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            if path == "/api/looms/ledger-all":
                return 200, app.loom_ledger_all(a0, a1), "application/json", {}
            code = params.get("loom", "")
            if not code:
                return 400, {"error": "loom required"}, "application/json", {}
            fmt = params.get("fmt", "json")
            if fmt in ("pdf", "csv", "xlsx", "excel"):
                return _report_body(app, app.loom_ledger_report(code, a0, a1), "loom-ledger", date.today().isoformat(), fmt, cell)
            return 200, app.loom_ledger(code, a0, a1), "application/json", {}
        if path == "/api/scoreboard/live":               # live running-shift scoreboard + sensor live panel (#29)
            return 200, app.scoreboard_live(), "application/json", {}
        if path == "/api/weaving/sized-beams":           # sized beams waiting for a loom (Weaving tile drill, item L)
            return 200, app.sized_beams(), "application/json", {}
        if path == "/api/weft":                          # scoreboard-vs-ERP weft (item J): overview or per-contract
            return 200, app.weft(params.get("contract", ""), params.get("period", "month")), "application/json", {}
        if path == "/api/sensor/episode":                # both looms' stop timeline for a sensor-swap episode (item D)
            a0, b0 = params.get("a", ""), params.get("b", "")
            tf, tt = params.get("from", ""), params.get("to", "")
            if not (a0 and b0 and tf and tt):
                return 400, {"error": "a, b, from, to required"}, "application/json", {}
            return 200, app.sensor_episode(a0, b0, tf, tt), "application/json", {}
        if path == "/api/scoreboard/trend":              # per-date shed ERP vs scoreboard eff, for the compare panel
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.scoreboard_trend(a0, a1), "application/json", {}
        if path == "/api/scoreboard":                    # one date: per-loom day/night eff + mill totals + sensor verdict
            try:
                sday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.scoreboard_date(sday), "application/json", {}
        if path == "/api/purchasing/item":               # one item's recent POs (item drill, #30b)
            d = app.purchasing_item(params.get("item", ""))
            return 200, d, "application/json", {}
        if path == "/api/purchasing":                     # indents → PO → GRN: PO-vs-GRN diffs, pending, terms (#30b)
            return 200, app.purchasing(params.get("q", ""), params.get("only", "all")), "application/json", {}
        if path == "/api/edits/detail":                  # one change event, every field old → new
            d = app.edit_detail(params.get("id", ""))
            return (200, d, "application/json", {}) if d else (404, {"error": "unknown change event"}, "application/json", {})
        if path == "/api/edits":                          # the Edits tab list (ERP edit history), filtered
            try:
                a0 = date.fromisoformat(params["from"]) if params.get("from") else None
                a1 = date.fromisoformat(params["to"]) if params.get("to") else None
            except ValueError:
                return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.edits(a0, a1, params.get("user", ""), params.get("area", ""),
                                  params.get("action", ""), params.get("doc", ""), params.get("limit", 500)), "application/json", {}
        if path == "/api/feed":                          # the Overview live-feed panel (optional ?date=)
            try:
                fday = date.fromisoformat(params["date"]) if params.get("date") else None
            except ValueError:
                return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
            return 200, app.feed(fday), "application/json", {}
        if path == "/api/feed/production":               # per-loom production for one date (feed line tap, item N)
            if not params.get("date"):
                return 400, {"error": "date required"}, "application/json", {}
            return 200, app.production_day(params["date"]), "application/json", {}
        try:
            day = date.fromisoformat(params["date"]) if params.get("date") else None
        except ValueError:
            return 400, {"error": "date must be YYYY-MM-DD"}, "application/json", {}
        if path == "/api/finance/daily":
            return 200, app.fin_daily(day), "application/json", {}
        if path == "/api/data":
            return 200, app.data(day), "application/json", {}
        if path == "/api/closing/counts":
            return 200, app.closing_counts(day, params.get("party", ""), params.get("quality", "")), "application/json", {}
        if path == "/api/closing":                      # the closing report, recomputed with edited counts
            overrides = _parse_counts(params.get("counts", ""))
            rep = app.closing(day, params.get("party", ""), overrides, params.get("quality", ""))
            name = "closing-whatif" if overrides else "closing"   # a recomputed PDF/CSV is never named like the real one
            return _report_body(app, rep, name, (day or date.today()).isoformat(), params.get("fmt", "json"), cell)
        name, fmt = params.get("name", ""), params.get("fmt", "json")   # a report
        if name not in report_registry.REPORTS:
            return 404, {"error": "unknown report"}, "application/json", {}
        try:                                            # optional From/To filter (To, or ?date=, is the as-of)
            d0 = date.fromisoformat(params["from"]) if params.get("from") else None
            d1 = date.fromisoformat(params["to"]) if params.get("to") else None
        except ValueError:
            return 400, {"error": "from/to must be YYYY-MM-DD"}, "application/json", {}
        rep, on = app.report(name, day, d0, d1)
        return _report_body(app, rep, name, on.isoformat(), fmt, cell)
    return 404, {"error": "not found"}, "application/json", {}


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SmartLayer"

        def log_message(self, fmt, *args):            # keep the console quiet except errors
            pass

        def _authorised(self):
            if not app.password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    _, pw = base64.b64decode(h[6:]).decode("utf-8").split(":", 1)
                    return hmac.compare_digest(pw, app.password)
                except (ValueError, UnicodeDecodeError):
                    return False
            return False

        def _cookie(self, name):
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v
            return None

        def _role(self):
            """The caller's role: 'full' (owner), 'accountant', 'production', 'floor', or None when unauthorised.

            Device tokens (floor / production) grant their role with no password. Otherwise, from 0.25.4, when any
            [logins] entry exists EVERY request must match one (user name case-insensitive, salted-hash password) and
            the role is that entry's role — the old shared password is disabled, so an unknown name can no longer
            become the owner. While [logins] is empty the legacy behaviour applies (shared [serve] password, with the
            role taken from the floor/production/accountant user lists, defaulting to full)."""
            tok = app.floor_token
            qs = self.path.partition("?")[2]
            q = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
            if tok:
                if q.get("floor_token") and hmac.compare_digest(_unquote(q["floor_token"]), tok):
                    return "floor"
                ck = self._cookie("sl_floor")
                if ck and hmac.compare_digest(ck, tok):
                    return "floor"
            if app.production_token:                          # 0.24: the folder's device token / cookie
                if q.get("prod_token") and hmac.compare_digest(_unquote(q["prod_token"]), app.production_token):
                    return "production"
                ck = self._cookie("sl_prod")
                if ck and hmac.compare_digest(ck, app.production_token):
                    return "production"
            if app.logins:                                    # 0.25.4: a browser login session (cookie from /login)
                ident = app.session_identity(self._cookie("sl_session"))
                if ident:
                    return ident["role"]
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                ip = self.client_address[0] if self.client_address else "?"
                try:
                    user, pw = base64.b64decode(h[6:]).decode("utf-8").split(":", 1)
                except (ValueError, UnicodeDecodeError):
                    return None
                if app.login_blocked(ip):                     # too many recent failures from this IP: refuse
                    return None
                if app.logins:                                # 0.25.4: per-login mode (shared password disabled)
                    role = weblogin.resolve(app.logins, user, pw)
                    if role is None:
                        app.record_login_fail(ip, user)
                    return role
                if app.password and not hmac.compare_digest(pw, app.password):   # legacy shared-password mode
                    app.record_login_fail(ip, user)
                    return None
                if user in app.floor_users:
                    return "floor"
                if user in app.production_users:
                    return "production"
                if user in app.accountant_users:                  # 0.24: the accountant who does the stock count
                    return "accountant"
                return "full"
            return "full" if (not app.password and not app.logins) else None

        _FLOOR_PATHS = ("/floor", "/api/floor")
        _PRODUCTION_PATHS = ("/folding", "/api/folding/app-missing")   # item 22: kiosk = upload + the read-only missing list
        # 0.25.4: an accountant (sender) login reaches ONLY the portal shell, its own prefs, and the approvals +
        # stock-count APIs - never the owner's financial GET routes (/api/data, reports, finance, ...). Server-side.
        # note: "/api/stock-count" (no slash) matches /api/stock-count, /api/stock-counts and /api/stock-count/<...>;
        # /static/ holds the page's own JS/CSS assets (not sensitive) so the shell can load for the accountant too.
        _ACCT_GET_PREFIXES = ("/api/approvals/", "/api/stock-count", "/api/ui/", "/static/")
        _ACCT_GET_EXACT = ("/", "/urgent", "/api/whoami", "/api/licence", "/api/closing-stock")
        # 0.25.5: a 'reports' login SENDS the production/shrinkage reports (gated per doc type by send_role). It reaches
        # the approvals sender sections + the portal shell + the Urgent deep link — never the owner's financial data,
        # the accountant's stock-count, or the folding kiosk's screen. The folding kiosk stays role 'production',
        # folding-only (it must NOT reach approvals).
        _REPORTS_GET_PREFIXES = ("/api/approvals/", "/api/ui/", "/static/")
        _REPORTS_GET_EXACT = ("/", "/urgent", "/api/whoami", "/api/licence",
                              "/api/folding/link-entries", "/api/folding/link-entry", "/api/folding/photo")  # 0.25.16 Link forms

        # 0.25.6 item 14: the loading-voucher screen is reachable by 'loading', 'accountant', 'production' and 'full'.
        _LOADING_GET_EXACT = ("/", "/loading", "/api/whoami", "/api/licence", "/api/loading", "/api/loading/get",
                              "/api/loading/parties", "/api/loading/reconcile", "/api/loading/pdf")
        _LOADING_GET_PREFIXES = ("/api/ui/", "/static/")

        def _loading_may_get(self, path):
            return path in self._LOADING_GET_EXACT or path.startswith(self._LOADING_GET_PREFIXES)

        def _accountant_may_get(self, path):
            return path in self._ACCT_GET_EXACT or path.startswith(self._ACCT_GET_PREFIXES)

        def _reports_may_get(self, path):
            # 0.25.7: the 'reports' login (Production login, Tahir) IS the folding uploader and the loading-voucher
            # maker, so it also reaches the folding upload screen + read-only missing list and the loading-voucher
            # reads — but NOT the owner's folding corrections (differences / reading / forms stay owner-only).
            return (path in self._REPORTS_GET_EXACT or path.startswith(self._REPORTS_GET_PREFIXES)
                    or path in self._PRODUCTION_PATHS or self._loading_may_get(path))

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            raw = body if isinstance(body, bytes) else json.dumps(body, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _deny(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Smart Layer"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _redirect(self, location, cookie=None):
            self.send_response(303)
            self.send_header("Location", location)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _safe_next(self, p0):
            """A local, in-app path we may bounce back to after login: must start with a single '/' (no '//' or scheme),
            so an attacker can't use ?next= to redirect off-site. Returns the path or '' if it is not acceptable."""
            n = str(p0 or "")
            return n if (n.startswith("/") and not n.startswith("//") and "://" not in n) else ""

        def _deny_or_login(self, p0):
            """Per-login mode: send a browser page-load to the login page (carrying ?next= so we land back where the
            user aimed, e.g. /urgent); answer /api and scripts with a plain 401 (no WWW-Authenticate, so no Basic popup
            — the page's own fetch handles it). Legacy mode: the Basic popup."""
            if app.logins:
                if not p0.startswith("/api/"):
                    nxt = self._safe_next(p0)
                    loc = "/login" + ("?next=" + _quote(nxt, safe="/") if nxt and nxt != "/" else "")
                    return self._redirect(loc)
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._deny()

        def _company(self):
            try:
                return str(app.cfg["company"].get("name") or "Smart Layer")
            except Exception:
                return "Smart Layer"

        def _current_user(self):
            """The authenticated user name: the login session's user, else the basic-auth user (scripts). Used as the
            author of comments / sends / decisions in logins mode, so a client can't sign an action as someone else."""
            ident = app.session_identity(self._cookie("sl_session"))
            if ident and ident.get("user"):
                return str(ident["user"])[:60]
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    return base64.b64decode(h[6:]).decode("utf-8").split(":", 1)[0][:60]
                except (ValueError, UnicodeDecodeError):
                    return ""
            return ""

        def handle_one_request(self):
            # 0.25.9: log any request that takes over 2 s (path + ms + role, no query string / secrets) to help the
            # owner see what is slow. Best-effort; never affects the response.
            import time as _t
            t0 = _t.time()
            try:
                super().handle_one_request()
            finally:
                dt = (_t.time() - t0) * 1000.0
                if dt > 2000 and getattr(self, "path", None):
                    try:
                        role = self._role()
                    except Exception:
                        role = "?"
                    print(f"[slow] {int(dt)} ms {getattr(self, 'command', '?')} "
                          f"{self.path.partition('?')[0]} role={role}", flush=True)

        def do_GET(self):
            p0 = self.path.partition("?")[0]
            # 0.25.6: the anonymous /verify page is dropped. The QR now points at a standalone public Apps Script page
            # (backed by the owner's Verification Log sheet); the owner's own detailed check stays INSIDE the dashboard
            # behind login, reachable from the approval card. So /verify falls through to the normal auth gate below.
            # the home-screen icon + manifest are fetched before sign-in, so serve them with no auth
            if p0 in ("/manifest.webmanifest", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                code, body, ctype, hdrs = get_response(app, p0, "")
                return self._emit(code, body, ctype, hdrs)
            if p0 == "/login":                                          # 0.25.4: login page (replaces the Basic popup)
                nxt = self._safe_next(_unquote((self.path.partition("?")[2] or "").partition("next=")[2].partition("&")[0]))
                if app.logins and app.session_identity(self._cookie("sl_session")):
                    return self._redirect(nxt or "/")                   # already signed in
                return self._emit(200, _login_html(self._company(), next_path=nxt), "text/html; charset=utf-8", {})
            if p0 == "/logout":                                         # 0.25.4: clear the session, back to login
                app.drop_session(self._cookie("sl_session"))
                return self._redirect("/login", cookie="sl_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
            if p0 == "/approvals":                                      # old bookmark -> the portal's Approvals section
                return self._redirect("/#approvals")
            role = self._role()
            if role is None:
                return self._deny_or_login(p0)
            if p0 == "/api/whoami":                                     # 0.25.4: who is signed in (for the header)
                ident = app.session_identity(self._cookie("sl_session")) or {}
                return self._emit(200, {"user": ident.get("user"), "role": role}, "application/json; charset=utf-8", {})
            path, _, query = self.path.partition("?")
            if path == "/api/search":                                   # 0.25.6 item 7: Spotlight search (role-limited inside)
                if role == "floor":
                    return self._emit(403, {"error": "no search"}, "application/json; charset=utf-8", {})
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                return self._emit(200, app.search(prm.get("q", ""), role), "application/json; charset=utf-8", {})
            if path.startswith("/api/gate-app"):                         # 0.25.6 item 20: the gate screens ('reports' + owner)
                # the photos lookup is read-only and feeds the Gate tab / approval cards / search, so any document-
                # viewing role may call it; the rest of the gate screens stay for the gate login and the owner.
                if role not in ("reports", "full") and not (path in ("/api/gate-app/photos", "/api/gate-app/slip-card") and role in ("accountant", "production", "loading")):
                    return self._emit(403, {"error": "gate screens only for the gate login"}, "application/json; charset=utf-8", {})
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                who = self._current_user() if app.logins else ""
                if path == "/api/gate-app/entries":
                    return self._emit(200, app.gate_app_list(who, role, prm.get("kind"), prm.get("direction"), prm.get("day")), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/entry":
                    return self._emit(200, app.gate_app_get(prm.get("id", 0)), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/parties":
                    return self._emit(200, app.loading_parties(), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/gaps":                          # owner-only: the two ERP-vs-photo gap lists
                    if role != "full":
                        return self._emit(403, {"error": "owner only"}, "application/json; charset=utf-8", {})
                    return self._emit(200, app.gate_app_gaps(), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/photos":                        # photos matched to an ERP gate pass
                    return self._emit(200, app.gate_app_photos(prm.get("no", ""), prm.get("dir", ""), prm.get("id", ""), bool(prm.get("all"))), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/slip-card":                     # 0.25.13: the GRN card(s) + gate photos behind a link
                    return self._emit(200, app.gate_slip_cards(prm.get("entry", ""), prm.get("gatepass", ""), prm.get("no", ""), prm.get("dir", "")), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/attendance":                    # Stage B: attendance register-page photos
                    return self._emit(200, app.gate_app_att_list(prm.get("day"), prm.get("start"), prm.get("end")), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/typed":                         # Stage C: yarn_stock / meter_solar / guest
                    return self._emit(200, app.gate_app_typed_list(prm.get("kind", ""), prm.get("day"), prm.get("start"), prm.get("end")), "application/json; charset=utf-8", {})
                if path == "/api/gate-app/typed-carry":                   # the carry-forward pre-fill
                    return self._emit(200, app.gate_app_typed_carry(prm.get("kind", ""), prm.get("ref", "")), "application/json; charset=utf-8", {})
                return self._emit(404, {"error": "not found"}, "application/json; charset=utf-8", {})
            if path.startswith("/api/folding/app-"):                     # item 22: the in-app folding-form screen
                if role not in ("production", "reports", "full"):        # 0.25.7: 'reports' (Production login) uploads too
                    return self._emit(403, {"error": "folding kiosk / owner only"}, "application/json; charset=utf-8", {})
                if path == "/api/folding/app-missing":
                    return self._emit(200, app.folding_app_missing(), "application/json; charset=utf-8", {})
                return self._emit(404, {"error": "not found"}, "application/json; charset=utf-8", {})
            if role == "floor" and path not in self._FLOOR_PATHS:       # item AU: a floor login reaches only the floor
                return self._emit(403, {"error": "floor display is view-only"}, "application/json; charset=utf-8", {})
            if role == "production" and path not in self._PRODUCTION_PATHS and not self._loading_may_get(path):
                return self._emit(403, {"error": "folding screen only"}, "application/json; charset=utf-8", {})
            if role == "loading" and not self._loading_may_get(path):          # 0.25.6 item 14: loading screen only
                return self._emit(403, {"error": "loading screen only"}, "application/json; charset=utf-8", {})
            if role == "reports" and not self._reports_may_get(path):         # 0.25.5: report sender = approvals sections
                return self._emit(403, {"error": "not available for this login"}, "application/json; charset=utf-8", {})
            if role == "accountant" and not self._accountant_may_get(path) and not self._loading_may_get(path):
                return self._emit(403, {"error": "not available for this login"}, "application/json; charset=utf-8", {})
            if path.startswith("/api/loading"):                              # 0.25.6 item 14: loading voucher (role-gated above)
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                who = self._current_user() if app.logins else ""
                if path == "/api/loading":
                    return self._emit(200, app.loading_list(who, role, prm.get("party"), prm.get("quality"), prm.get("day")), "application/json; charset=utf-8", {})
                if path == "/api/loading/get":
                    return self._emit(200, app.loading_get(prm.get("id", 0)), "application/json; charset=utf-8", {})
                if path == "/api/loading/parties":
                    return self._emit(200, app.loading_parties(), "application/json; charset=utf-8", {})
                if path == "/api/loading/reconcile":
                    if role != "full":
                        return self._emit(403, {"error": "owner only"}, "application/json; charset=utf-8", {})
                    return self._emit(200, app.loading_reconcile(prm.get("day")), "application/json; charset=utf-8", {})
                if path == "/api/loading/pdf":
                    data = app.loading_pdf(prm.get("id", 0))
                    if not data:
                        return self._emit(404, {"error": "not found"}, "application/json; charset=utf-8", {})
                    return self._emit(200, data, "application/pdf", {"Content-Disposition": 'inline; filename="packing-slip.pdf"'})
                return self._emit(404, {"error": "not found"}, "application/json; charset=utf-8", {})
            if path == "/api/approvals/overview":                       # 0.25.4: the Approvals overview (role-limited)
                return self._emit(200, app.approvals_overview(role), "application/json; charset=utf-8", {})
            if path == "/api/approvals/thread":                         # 0.25.4: a document's full comment thread
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                return self._emit(200, app.approvals_thread(prm.get("type", ""), prm.get("no", ""), role),
                                  "application/json; charset=utf-8", {})
            if path == "/api/approvals/thumb":                          # 0.25.4: page-1 thumbnail (PNG) of the ERP print
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                data = app.approvals_thumb(prm.get("type", ""), prm.get("no", ""), role)
                if data is None:
                    return self._emit(404, {"error": "no thumbnail"}, "application/json; charset=utf-8", {})
                return self._emit(200, data, "image/png", {"Cache-Control": "max-age=300"})
            if path == "/api/approvals/signed":                         # 0.25.4: the signed copy, read-only (owner or sender)
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                data = app.approvals_signed_view(prm.get("type", ""), prm.get("no", ""), role)
                if data is None:
                    return self._emit(404, {"error": "no signed copy"}, "application/json; charset=utf-8", {})
                return self._emit(200, data, "application/pdf", {"Content-Disposition": "inline"})
            if path == "/api/approvals/board":                          # 0.25: role-aware sender / owner board
                return self._emit(200, app.approvals_board(role), "application/json; charset=utf-8", {})
            if path == "/api/approvals/link-status":                    # 0.25.16: per-loom form-link status for a DAILY_PRD doc
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                return self._emit(200, app.approvals_link_status(prm.get("no", "")), "application/json; charset=utf-8", {})
            if path == "/api/approvals/batch-status":                   # 0.25.10: bulk-approve progress (owner only)
                if role not in ("full", "owner"):
                    return self._emit(403, {"error": "owner only"}, "application/json; charset=utf-8", {})
                return self._emit(200, app.approvals_batch_status(), "application/json; charset=utf-8", {})
            if path == "/api/approvals/pdf":                            # 0.25: the exact ERP print, inline, for preview
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                data = app.approvals_pdf(prm.get("type", ""), prm.get("no", ""))
                if data is None:
                    return self._emit(404, {"error": "preview unavailable"}, "application/json; charset=utf-8", {})
                return self._emit(200, data, "application/pdf", {"Content-Disposition": "inline"})
            if path == "/api/approvals/pages":                          # 0.25.11: page count for the in-app page viewer
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                n = app.approvals_pages(prm.get("type", ""), prm.get("no", ""), role, signed=prm.get("signed") == "1")
                return self._emit(200, {"pages": n}, "application/json; charset=utf-8", {})
            if path == "/api/approvals/page":                           # 0.25.11: PNG of one page (iOS-safe preview body)
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                data = app.approvals_page(prm.get("type", ""), prm.get("no", ""), prm.get("p", "1"), role,
                                          signed=prm.get("signed") == "1")
                if data is None:
                    return self._emit(404, {"error": "page unavailable"}, "application/json; charset=utf-8", {})
                return self._emit(200, data, "image/png", {"Cache-Control": "max-age=300"})
            if path in ("/api/folding/forms", "/api/folding/reading", "/api/folding/photo", "/api/folding/needs",
                        "/api/folding/link-entries", "/api/folding/link-entry"):   # 0.25.4/0.25.15/0.25.16 folding screens
                # the owner edits readings and sees the date-review queue; the Link-forms screen + the form photos are
                # also open to 'reports' (Tahir, who keys the ERP production and links the forms before approval)
                link_or_photo = path in ("/api/folding/photo", "/api/folding/link-entries", "/api/folding/link-entry")
                allowed = ("full", "owner", "reports") if link_or_photo else ("full", "owner")
                if role not in allowed:
                    return self._emit(403, {"error": "owner only"}, "application/json; charset=utf-8", {})
                prm = {k: _unquote(v) for seg in query.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
                if path == "/api/folding/needs":                        # 0.25.15: date-review queue + problem photos
                    return self._emit(200, app.folding_needs(), "application/json; charset=utf-8", {})
                if path == "/api/folding/link-entries":                 # 0.25.16: ERP entries for the Link-forms picker
                    return self._emit(200, app.folding_link_entries(), "application/json; charset=utf-8", {})
                if path == "/api/folding/link-entry":                   # 0.25.16: one entry's per-loom link status
                    return self._emit(200, app.folding_link_entry(prm.get("trans", "")), "application/json; charset=utf-8", {})
                if path == "/api/folding/forms":
                    return self._emit(200, app.folding_forms(prm.get("loom", ""), prm.get("date", "")),
                                      "application/json; charset=utf-8", {})
                if path == "/api/folding/reading":
                    return self._emit(200, app.folding_reading(prm.get("id", "0")), "application/json; charset=utf-8", {})
                data, mime = app.folding_photo(prm.get("hash", ""))      # /api/folding/photo
                if not data:
                    return self._emit(404, {"error": "no photo"}, "application/json; charset=utf-8", {})
                return self._emit(200, data, mime, {"Cache-Control": "max-age=300"})
            self._emit(*get_response(app, path, query))

        def _emit(self, code, body, ctype, headers):
            """Send a (code, body, ctype, headers) tuple from get_response: body is bytes or a JSON-able object."""
            raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            if "Cache-Control" not in (headers or {}):
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _static(self, name):
            code, body, ctype, headers = _static_response(name)
            if not isinstance(body, (bytes, bytearray)):
                return self._send(code, body)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)

        def _report(self, app, name, fmt, day):
            from .. import PRODUCT, report_registry
            from ..reports import fmt as cell
            if name not in report_registry.REPORTS:
                return self._send(404, {"error": "unknown report"})
            rep, on = app.report(name, day)
            tag = on.isoformat()
            if fmt == "csv":
                import csv
                import io
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(rep.columns)
                w.writerows(rep.rows)
                body = buf.getvalue().encode("utf-8-sig")       # BOM so Excel opens Urdu text correctly
                return self._download(body, f"{name}_{tag}.csv", "text/csv; charset=utf-8")
            if fmt == "pdf":
                import tempfile
                from pathlib import Path
                with tempfile.TemporaryDirectory() as tmp:
                    p = rep.write_pdf(tmp, f"{name}_{tag}.pdf", app.cfg["company"]["name"], PRODUCT)
                    body = Path(p).read_bytes()
                return self._download(body, f"{name}_{tag}.pdf", "application/pdf")
            return self._send(200, {"title": rep.title, "columns": rep.columns, "summary": rep.summary,
                                    "rows": [[cell(v) for v in r] for r in rep.rows], "date": tag})

        def _download(self, body, filename, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _login_post(self):
            """0.25.4: validate a login-form POST, open a session, set the cookie and go to the portal."""
            ip = self.client_address[0] if self.client_address else "?"
            if app.login_blocked(ip):
                return self._emit(429, _login_html(self._company(), error=True), "text/html; charset=utf-8",
                                  {"Retry-After": "60"})
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 4000)
                body = self.rfile.read(n).decode("utf-8", "replace")
            except (ValueError, OSError):
                body = ""
            form = {k: _unquote(v) for seg in body.split("&") if "=" in seg for k, v in [seg.split("=", 1)]}
            user, pw = form.get("user", "").strip(), form.get("password", "")
            nxt = self._safe_next(form.get("next", ""))
            role = weblogin.resolve(app.logins, user, pw) if app.logins else None
            if role is None:
                app.record_login_fail(ip, user)
                return self._emit(401, _login_html(self._company(), error=True, next_path=nxt),
                                  "text/html; charset=utf-8", {})
            token = app.new_session(user, role)
            cookie = f"sl_session={token}; Path=/; HttpOnly; SameSite=Strict"   # no Secure: dashboard is http on the LAN
            return self._redirect(nxt or "/", cookie=cookie)

        def do_POST(self):
            if self.path.partition("?")[0] == "/login":      # 0.25.4: sign in (unauthenticated by definition)
                return self._login_post()
            role = self._role()
            if role is None:
                return self._deny_or_login(self.path.partition("?")[0])
            if self.path.partition("?")[0] == "/api/change-password":   # 0.25.6 item 18: change your OWN password
                ip = self.client_address[0] if self.client_address else "?"
                if app.login_blocked(ip):
                    return self._send(429, {"error": "Too many attempts — please wait a minute and try again."})
                user = self._current_user()
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 4000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                except (ValueError, OSError):
                    body = {}
                new, confirm = str(body.get("new", "")), str(body.get("confirm", ""))
                if new != confirm:
                    return self._send(400, {"error": "The new password and its confirmation do not match."})
                ok, msg = app.change_password(user, str(body.get("current", "")), new,
                                              keep_token=self._cookie("sl_session"))
                if not ok:
                    if msg.startswith("The current password"):    # a wrong current password is the brute-force vector
                        app.record_login_fail(ip, user)
                    return self._send(400, {"error": msg})
                return self._send(200, {"ok": True, "message": msg})
            _STOCK_WRITE = ("/api/stock-count/create", "/api/stock-count/save", "/api/stock-count/submit")
            _APPR_SENDER = ("/api/approvals/send", "/api/approvals/send-batch",   # 0.25: sender (accountant/production) posts
                            "/api/approvals/comment")
            _APPR_OWNER = ("/api/approvals/approve", "/api/approvals/undo", "/api/approvals/withdraw",
                           "/api/approvals/sendback",                     # 0.25: owner-only actions
                           "/api/approvals/approve-batch", "/api/approvals/approve-batch-undo")   # 0.25.10 bulk approve
            _LOAD_WRITE = ("/api/loading/save", "/api/loading/state", "/api/loading/link")   # 0.25.6 item 14
            _LOAD_MAKER = ("/api/loading/save",)                              # save is open to the entry roles
            _GATEAPP_WRITE = ("/api/gate-app/save", "/api/gate-app/state", "/api/gate-app/photo",   # 0.25.6 item 20
                              "/api/gate-app/photo-remove", "/api/gate-app/read",
                              "/api/gate-app/attendance", "/api/gate-app/attendance-photo",
                              "/api/gate-app/attendance-pack", "/api/gate-app/typed", "/api/gate-app/typed-photo",
                              "/api/gate-app/daily", "/api/gate-app/import-sheet")
            if role == "floor":                              # item AU: the floor display can never POST (it is view-only)
                return self._send(403, {"error": "floor display is view-only"})
            if role == "production" and self.path != "/api/folding/app-upload" and self.path not in _LOAD_MAKER:
                # item 22 (owner): the folding kiosk login is UPLOAD ONLY — corrections (action / reading edits) are
                # the owner's, in the dashboard. Production may only upload a form (and save a loading voucher).
                return self._send(403, {"error": "folding screen only"})
            if self.path == "/api/folding/app-upload":                        # item 22: upload a folding form from the kiosk
                if role not in ("production", "reports", "full"):             # 0.25.7: 'reports' (Production login) uploads too
                    return self._send(403, {"error": "folding kiosk / owner only"})
                n = min(int(self.headers.get("Content-Length", 0)), 24000000)  # a photo can be large
                body = json.loads(self.rfile.read(n) or b"{}")
                return self._send(200, app.folding_app_upload(body))
            if role == "loading" and self.path not in _LOAD_MAKER:            # loading login: save its own vouchers only
                return self._send(403, {"error": "loading screen only"})
            if role == "reports" and self.path not in _APPR_SENDER + _GATEAPP_WRITE + _LOAD_MAKER + (
                    "/api/folding/app-upload", "/api/folding/link-save"):   # 0.25.16: Tahir links forms before approval
                # 0.25.7: report sender + gate screens + folding upload + loading-voucher save (corrections stay owner-only)
                return self._send(403, {"error": "approvals send / gate screens / folding upload / loading only"})
            if self.path in _GATEAPP_WRITE:                                   # 0.25.6 item 20: gate-screen writes
                if role not in ("reports", "full"):
                    return self._send(403, {"error": "not allowed"})
                if self.path in ("/api/gate-app/state", "/api/gate-app/attendance-pack", "/api/gate-app/daily",
                                 "/api/gate-app/import-sheet") and role != "full":
                    return self._send(403, {"error": "owner only"})
                n = min(int(self.headers.get("Content-Length", 0)), 24000000)   # a photo can be large
                body = json.loads(self.rfile.read(n) or b"{}")
                who = self._current_user() if app.logins else str(body.get("who", "")).strip()[:60]
                if self.path == "/api/gate-app/save":
                    return self._send(200, app.gate_app_save(body, who, role))
                if self.path == "/api/gate-app/state":
                    return self._send(200, app.gate_app_state(body.get("id"), str(body.get("state", "")), who, role, str(body.get("reason", ""))))
                if self.path == "/api/gate-app/photo":
                    return self._send(200, app.gate_app_upload(str(body.get("entry_kind", "")), body.get("id"), str(body.get("role", "other")),
                                                               body.get("data", ""), str(body.get("mime", "image/jpeg")), str(body.get("ext", "jpg")), str(body.get("caption", ""))))
                if self.path == "/api/gate-app/read":
                    return self._send(200, app.gate_app_read(body.get("photo_id"), body.get("id")))
                if self.path == "/api/gate-app/attendance":              # Stage B: create/fetch an attendance (date,page)
                    return self._send(200, app.gate_app_att_save(body, who, role))
                if self.path == "/api/gate-app/attendance-photo":        # Stage B: a register-page photo
                    return self._send(200, app.gate_app_att_upload(body.get("id"), body.get("data", ""),
                                                                   str(body.get("mime", "image/jpeg")), str(body.get("ext", "jpg")), str(body.get("caption", ""))))
                if self.path == "/api/gate-app/attendance-pack":         # Stage B2: build the half-month pack (owner)
                    return self._send(200, app.gate_app_att_pack(str(body.get("start", "")), str(body.get("end", ""))))
                if self.path == "/api/gate-app/typed":                   # Stage C: save a yarn_stock / meter_solar / guest
                    return self._send(200, app.gate_app_typed_save(str(body.get("kind", "")), body, who, role))
                if self.path == "/api/gate-app/typed-photo":             # Stage C: an optional photo on a typed record
                    return self._send(200, app.gate_app_typed_upload(str(body.get("kind", "")), body.get("id"), body.get("data", ""),
                                                                     str(body.get("mime", "image/jpeg")), str(body.get("ext", "jpg")), str(body.get("caption", ""))))
                if self.path == "/api/gate-app/daily":                   # Stage D: build the daily-summary PDF (owner)
                    return self._send(200, app.gate_app_daily(str(body.get("date", ""))))
                if self.path == "/api/gate-app/import-sheet":            # Stage D: one-time import of the old sheet (owner)
                    return self._send(200, app.gate_app_import_sheet(bool(body.get("force"))))
                return self._send(200, app.gate_app_remove_photo(body.get("photo_id")))
            if role == "accountant" and self.path not in _STOCK_WRITE + _APPR_SENDER + _LOAD_MAKER:
                return self._send(403, {"error": "stock count / approvals send only"})
            if self.path in _LOAD_WRITE:                                      # 0.25.6 item 14: loading voucher writes
                if role not in ("full", "accountant", "production", "loading", "reports"):   # 0.25.7: reports saves too
                    return self._send(403, {"error": "not allowed"})
                if self.path in ("/api/loading/state", "/api/loading/link") and role != "full":
                    return self._send(403, {"error": "owner only"})
                n = min(int(self.headers.get("Content-Length", 0)), 200000)
                body = json.loads(self.rfile.read(n) or b"{}")
                who = self._current_user() if app.logins else str(body.get("who", "")).strip()[:60]
                if self.path == "/api/loading/save":
                    return self._send(200, app.loading_save(body, who, role))
                if self.path == "/api/loading/state":
                    return self._send(200, app.loading_state(body.get("id"), str(body.get("state", "")), who, role, str(body.get("reason", ""))))
                return self._send(200, app.loading_link(body.get("id"), str(body.get("doc_no", "")), who, role, bool(body.get("remove"))))
            if self.path in _APPR_SENDER + _APPR_OWNER:                   # 0.25 Approvals actions
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 200000)   # bulk send carries a list of docs
                    b = json.loads(self.rfile.read(n) or b"{}")
                    dt = str(b.get("type", ""))[:40]
                    no = str(b.get("no", ""))[:120]
                    # the author is the SIGNED-IN user (server-side) whenever logins are in use, so a request body can't
                    # sign a comment / decision as someone else; only legacy shared-password mode trusts the body's who.
                    who = self._current_user() if app.logins else str(b.get("who", "")).strip()[:60]
                    if self.path == "/api/approvals/send":
                        reasons = b.get("link_reasons") if isinstance(b.get("link_reasons"), dict) else None
                        return self._send(200, app.approvals_send(dt, no, who, role, final=b.get("final", True),
                                                                  urgent=b.get("urgent", None), link_reasons=reasons))
                    if self.path == "/api/approvals/send-batch":          # bulk send (tick & send together)
                        items = b.get("items") or []
                        if not isinstance(items, list) or len(items) > 500:
                            return self._send(400, {"error": "items must be a list of at most 500 documents"})
                        return self._send(200, app.approvals_send_batch(items, who, role, urgent=b.get("urgent", None)))
                    if self.path == "/api/approvals/comment":             # sender reply / owner note (role-checked in flow)
                        return self._send(200, app.approvals_comment(dt, no, who, role, str(b.get("text", ""))[:2000]))
                    if role not in ("full", "owner"):                     # approve / undo / withdraw / send-back are the owner's
                        return self._send(403, {"error": "only the owner can decide"})
                    if self.path == "/api/approvals/approve-batch":       # 0.25.10 bulk approve (owner only)
                        items = b.get("items") or []
                        if not isinstance(items, list) or len(items) > 500:
                            return self._send(400, {"error": "items must be a list of at most 500 documents"})
                        return self._send(200, app.approvals_approve_batch(items, who))
                    if self.path == "/api/approvals/approve-batch-undo":
                        return self._send(200, app.approvals_approve_batch_undo())
                    if self.path == "/api/approvals/approve":
                        return self._send(200, app.approvals_approve(dt, no, who, note=str(b.get("note", ""))[:2000]))
                    if self.path == "/api/approvals/undo":
                        return self._send(200, app.approvals_undo(dt, no))
                    if self.path == "/api/approvals/withdraw":
                        return self._send(200, app.approvals_withdraw(dt, no, str(b.get("reason", ""))[:500], who,
                                                                      to_sender=bool(b.get("to_sender"))))
                    if self.path == "/api/approvals/sendback":
                        return self._send(200, app.approvals_sendback(dt, no, str(b.get("reason", ""))[:500], who,
                                                                      kind=str(b.get("kind", "correction"))))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path in _STOCK_WRITE + ("/api/stock-count/decide",):   # 0.24: stock-count voucher lifecycle
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 2000000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    who = str(body.get("who", "")).strip()[:60]
                    cid = body.get("id")
                    if self.path == "/api/stock-count/create":
                        return self._send(200, app._stock_call("new_count", body.get("count_date") or None,
                                                               str(body.get("counter", ""))[:60], str(body.get("note", ""))[:500]))
                    if self.path == "/api/stock-count/save":
                        return self._send(200, app._stock_call("save_count", cid, body.get("body") or {},
                                                               body.get("counter"), body.get("note")))
                    if self.path == "/api/stock-count/submit":
                        return self._send(200, app._stock_call("submit_count", cid))
                    if self.path == "/api/stock-count/decide":
                        if role != "full":                        # only the owner (full login) approves / rejects
                            return self._send(403, {"error": "only the owner can approve or reject"})
                        return self._send(200, app._stock_call("decide_count", cid, bool(body.get("approve")),
                                                               who, str(body.get("reason", ""))[:500]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/folding/action":           # 0.24: owner / folder action on a roll
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 20000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    return self._send(200, app.save_folding_action(
                        str(body.get("roll_id", ""))[:120], str(body.get("action", ""))[:40],
                        str(body.get("who", "")).strip()[:60], role, str(body.get("detail", ""))[:500]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path in ("/api/folding/reading/save", "/api/folding/reading/reread",
                             "/api/folding/reading/new", "/api/folding/photo-retry"):   # 0.25.4/0.25.15: owner edits
                if role not in ("full", "owner"):
                    return self._send(403, {"error": "only the owner can edit a reading"})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 2000000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    who = self._current_user() if app.logins else str(body.get("who", "")).strip()[:60]
                    if self.path == "/api/folding/reading/reread":
                        return self._send(200, app.folding_reading_reread(str(body.get("hash", ""))[:80]))
                    if self.path == "/api/folding/photo-retry":      # re-queue one failed/deferred photo
                        return self._send(200, app.folding_photo_retry(str(body.get("hash", ""))[:80]))
                    if self.path == "/api/folding/reading/new":      # start a blank manual reading for an unreadable photo
                        return self._send(200, app.folding_reading_new(str(body.get("hash", ""))[:80], who=who, role=role))
                    changes = body.get("changes") if isinstance(body.get("changes"), dict) else body
                    return self._send(200, app.folding_reading_save(body.get("id"), changes, who=who, role=role))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path in ("/api/folding/link-save", "/api/folding/link-lock"):   # 0.25.16: link forms to the ERP entry
                if role not in ("full", "owner", "reports"):
                    return self._send(403, {"error": "link forms: reports / owner only"})
                if self.path == "/api/folding/link-lock" and role not in ("full", "owner"):
                    return self._send(403, {"error": "only the owner can lock / unlock an entry"})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 200000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    who = self._current_user() if app.logins else str(body.get("who", "")).strip()[:60]
                    if self.path == "/api/folding/link-lock":
                        return self._send(200, app.folding_link_lock(body.get("trans", ""), bool(body.get("locked")),
                                                                     who=who, role=role))
                    return self._send(200, app.folding_link_save(body.get("trans", ""), body.get("loom"),
                                                                 body.get("reading_ids") or [], who=who, role=role,
                                                                 sr_a=body.get("sr_a")))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/gate/action":              # 0.24: owner action on a gate check (accept / dispute)
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 20000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    return self._send(200, app.save_gate_action(
                        str(body.get("check_id", ""))[:160], str(body.get("action", ""))[:40],
                        str(body.get("who", "")).strip()[:60], role, str(body.get("detail", ""))[:500]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/licence":                 # install a new licence (dashboard password required)
                from .. import licence
                n = min(int(self.headers.get("Content-Length", 0)), 20000)
                text = str(json.loads(self.rfile.read(n) or b"{}").get("text", ""))
                st = licence.install(app.cfg, text)
                started = app.kick_first_sync() if st.allowed else False
                msg = st.message + (" Fetching the first data now - the dashboard will fill in shortly." if started else "")
                return self._send(200 if st.allowed else 400, {"state": st.state, "message": msg,
                                                               "allowed": st.allowed, "first_sync": started})
            if self.path == "/api/sync":                  # 'Sync now' / 'Full sync' button: run in the background
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 1000)
                    full = bool(json.loads(self.rfile.read(n) or b"{}").get("full"))
                except Exception:
                    full = False
                return self._send(200, app.sync_now(full))
            if self.path == "/api/manual":                # save a manual input (rewind/gullay/weft count ...)
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 20000)
                    b = json.loads(self.rfile.read(n) or b"{}")
                    return self._send(200, app.manual_set(str(b.get("scope", ""))[:40], str(b.get("key", ""))[:80],
                                                          str(b.get("field", ""))[:40], b.get("value"),
                                                          str(b.get("who", ""))[:60], str(b.get("note", ""))[:200]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/ack":                   # mark a Needs-attention finding read (or restore it)
                from .. import licence
                fid = ""
                if not licence.status(app.cfg).allowed:
                    print(f"[ack] 403 licence id={fid!r}", flush=True)       # item AH: failed acks are visible in the log
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 20000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    fid = str(body.get("id", ""))[:200]
                    res = app.acknowledge(fid, body.get("title", ""), body.get("who", ""),
                                          bool(body.get("undo")), str(body.get("severity", ""))[:12])
                    print(f"[ack] 200 {'undo' if body.get('undo') else 'read'} id={fid!r} total={res.get('count')}", flush=True)
                    return self._send(200, res)
                except Exception as e:
                    print(f"[ack] 500 id={fid!r} {type(e).__name__}: {e}"[:200], flush=True)
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/ui/style":              # item AE: remember the look & feel skin for this login
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 2000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    return self._send(200, app.set_ui_style(str(body.get("style", ""))[:16]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/ui/theme":              # item AE: remember the Auto/Light/Dark choice for this login
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 2000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    return self._send(200, app.set_ui_theme(str(body.get("theme", ""))[:16]))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path == "/api/closing/counts":       # save edited closing counts (dashboard password already checked)
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 100000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    scope = "party" if str(body.get("scope", "yarn")) == "party" else "yarn"
                    clear = [str(c) for c in (body.get("clear") or [])][:300]
                    res = app.save_closing_counts(body.get("counts", {}) or {},
                                                  str(body.get("who", "")).strip()[:60],
                                                  str(body.get("party", "")).strip()[:80],
                                                  scope=scope, clear=clear)
                    return self._send(200 if res.get("ok") else 400, res)
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path in ("/api/closing/count", "/api/closing/count-import"):   # save / import physical fabric counts (#3)
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 400000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    who = str(body.get("who", "")).strip()[:60]
                    if self.path == "/api/closing/count-import":
                        return self._send(200, app.import_fabric_counts(str(body.get("csv", "")), who))
                    res = app.save_fabric_count(str(body.get("contract", ""))[:50], str(body.get("quality", ""))[:80],
                                                body.get("as_on"), body.get("grades") or {}, who)
                    return self._send(200 if res.get("ok") else 400, res)
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path in ("/api/gully/set", "/api/gully/line", "/api/gully/rewound", "/api/gully/waste",
                             "/api/gully/done"):   # Gully Book owner inputs (kept only in Smart Layer)
                from .. import licence
                if not licence.status(app.cfg).allowed:
                    return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 100000)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    who = str(body.get("who", "")).strip()[:60]
                    sno = str(body.get("set_no", ""))[:40]
                    if self.path == "/api/gully/set":
                        return self._send(200, app.save_gully_set(sno, body.get("gate_kg"), body.get("cones"), who))
                    if self.path == "/api/gully/line":
                        return self._send(200, app.save_gully_line(str(body.get("line_id", ""))[:120], body.get("rewound"), who))
                    if self.path == "/api/gully/done":
                        return self._send(200, app.save_gully_done(sno, body.get("done"), who))
                    seq = str(body.get("seq", ""))[:40]
                    if self.path == "/api/gully/rewound":                 # may be a gross weigh-in with a tare
                        return self._send(200, app._save_gully_entry(
                            "gully_rw", sno, seq, body.get("kg"), body.get("on"), body.get("loom"), body.get("void"),
                            who, gross=body.get("gross"), cones=body.get("cones"), cone_g=body.get("cone_g"),
                            bags=body.get("bags"), bag_g=body.get("bag_g")))
                    return self._send(200, app._save_gully_entry("gully_waste", sno, seq,
                                                                 body.get("kg"), body.get("on"),
                                                                 body.get("loom"), body.get("void"), who))
                except Exception as e:
                    return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})
            if self.path != "/api/ask":
                return self._send(404, {"error": "not found"})
            from .. import licence
            if not licence.status(app.cfg).allowed:
                return self._send(403, {"error": "Licence: " + licence.status(app.cfg).message})
            try:
                n = min(int(self.headers.get("Content-Length", 0)), 20000)
                body = json.loads(self.rfile.read(n) or b"{}")
                q = str(body.get("question", "")).strip()[:2000]
                if not q:
                    return self._send(400, {"error": "empty question"})
                return self._send(200, app.ask(str(body.get("session", "default"))[:64], q))
            except Exception as e:                     # report to the page instead of dropping the connection
                return self._send(500, {"error": f"{type(e).__name__}: {e}"[:300]})

    return Handler


def _stale_watchdog(cfg):
    """The dashboard process is always up, so it can watch its own freshness: if no sync has run for longer than
    [sync] stale_alert_minutes, push ONE ntfy alert (and again if it recovers and goes stale once more). This is
    the backstop for a silently stopped Task Scheduler - the owner should not have to notice by chance."""
    import time
    from datetime import datetime
    from .. import notify
    limit = int(cfg["sync"].get("stale_alert_minutes", 90))
    if limit <= 0 or "ntfy" not in (cfg["notify"].get("channels") or []):
        return                                            # nothing to push to; skip the watchdog entirely
    alerted = False
    while True:
        time.sleep(300)                                   # check every 5 minutes
        try:
            con = store.open_store(cfg.path(cfg["store"]["path"]))
            try:
                last = con.execute("SELECT MAX(synced_at) FROM sync_log").fetchone()[0]
            finally:
                con.close()
            age = ((datetime.now() - datetime.fromisoformat(str(last)[:19])).total_seconds() / 60) if last else 1e9
            if age > limit and not alerted:
                notify.send(cfg, "Smart Layer: data not syncing",
                            f"No sync has run for {age / 60:.1f} hours (limit {limit} min). The scheduled sync may "
                            f"have stopped - check the Smart Layer tasks in Task Scheduler on the server.",
                            priority="high", tags="warning")
                alerted = True
            elif age <= limit:
                alerted = False                           # recovered; arm again for the next outage
        except Exception:
            pass                                          # never let the watchdog take the server down


def _suppress_crash_dialog():
    """On Windows, a native fault (e.g. a PDFium access violation) otherwise pops a Windows Error Reporting dialog
    that HANGS the headless serve process, so the run_dashboard restart loop never sees it exit and never relaunches
    (0.25.6, 25-Dec). SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX makes such a fault terminate the process at once
    instead, so the loop restarts it. No-op off Windows / if ctypes is unavailable."""
    try:
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)   # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX
    except Exception:
        pass


def serve(cfg):
    _suppress_crash_dialog()                             # a native crash must EXIT (so the loop relaunches), not hang
    host = cfg["serve"].get("host", "127.0.0.1")
    port = int(cfg["serve"].get("port", 8080))
    app = App(cfg)
    if host not in ("127.0.0.1", "localhost") and not app.password:
        raise SystemExit("Set [serve] password before opening the dashboard to the network (host is not 127.0.0.1).")
    threading.Thread(target=_stale_watchdog, args=(cfg,), daemon=True).start()
    def _warm_edits_log():                               # 0.25.9: pre-parse the WebLogic logs so the first Edits open is fast
        try:
            from .. import erp_edits
            erp_edits.warm_log_cache(cfg)
        except Exception:
            pass
    threading.Thread(target=_warm_edits_log, daemon=True).start()
    def _warm_responses():                               # 0.25.9: precompute /api/today + /api/data so the first
        import time as _t                                #          sign-in after a restart or a sync is instant
        last = None
        while True:
            try:
                c = store.open_store(cfg.path(cfg["store"]["path"]))
                try:
                    ver = app._store_ver(c)
                finally:
                    c.close()
                if ver is not None and ver != last:
                    for warm in (lambda: app.today(), lambda: app.data(None)):
                        try:
                            warm()
                        except Exception:
                            pass
                    last = ver
            except Exception:
                pass
            _t.sleep(30)
    threading.Thread(target=_warm_responses, daemon=True).start()
    app.approvals_sweep()                                # 0.25: finish any undo window left open by a restart
    _prune_thumb_cache(cfg)                              # 0.25.4: drop thumbnails older than 60 days (small C:)
    httpd = ThreadingHTTPServer((host, port), handler(app))
    print(f"Dashboard on http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
