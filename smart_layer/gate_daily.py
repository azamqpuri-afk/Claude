"""
Stage D of item 20: the DAILY-SUMMARY PDF.

One private PDF per day, in the old app's order: header totals, then Inward and Outward (each with the linked ERP
doc / party / vehicle or "waiting for ERP" and photo thumbnails), Attendance (register photos per page or "missing"),
Guests, Yarn stock (+ the physical-vs-live gap), Beam stock, and Meter/Solar. Saved to the owner's Drive as
"Daily Summary Reports/Daily Summary - dd-mm-yyyy.pdf" (replacing the same date). The sync rebuilds a day only when its
content changed (a signature), looking back a few days; a push goes to the owner; a manual button rebuilds today.

Image budget mirrors the old app (~2 MB of inline thumbnails; the rest become links; a fetch failure falls back to no
photo rather than no PDF). Read-only on the ERP.
"""

import hashlib
from datetime import date, timedelta

from . import gate_app, gate_records, gate_match, store
from .dates import dmy

IMG_BUDGET = 2_000_000                                        # ~2 MB of inline thumbnail bytes per PDF

# the built-in PDF font is latin-1 only, so map the symbols/Urdu we use to plain words and drop anything else it can't
# draw (it would show as a black box). Reading times come through in Urdu on the old sheet.
_SYM = {"✓": "OK", "⚠": "!", "■": "", "→": "->", "–": "-", "—": "-"}
_READ_TIME = {"صبح": "Morning", "شام": "Evening"}


def _pdf(s):
    s = str(s or "")
    for k, v in _SYM.items():
        s = s.replace(k, v)
    return s.encode("latin-1", "replace").decode("latin-1")


def _bags_cones(bags, cones):
    """'96 bags' / '3 bags 22 cones' / '5 cones' — whole parts only, empties dropped."""
    def _n(v):
        try:
            f = float(str(v).replace(",", "") or 0)
            return int(f) if f == int(f) else f
        except (TypeError, ValueError):
            return 0
    b, c = _n(bags), _n(cones)
    parts = ([f"{b} bags"] if b else []) + ([f"{c} cones"] if c else [])
    return " ".join(parts) or "0"


def day_signature(con, cfg, day):
    """A short hash of a day's content, so a rebuild happens only when something changed."""
    day = str(day)[:10]
    parts = []
    for table, col in (("gate_entries", "e_date"), ("gate_records", "r_date")):
        n, mx = con.execute(f"SELECT COUNT(*), COALESCE(MAX(updated_at),'') FROM {table} WHERE {col}=?", (day,)).fetchone()
        parts.append(f"{table}:{n}:{mx}")
    ph = con.execute("SELECT COUNT(*), COALESCE(MAX(created_at),'') FROM gate_app_photos WHERE entry_id IN "
                     "(SELECT id FROM gate_entries WHERE e_date=? UNION SELECT id FROM gate_records WHERE r_date=?)",
                     (day, day)).fetchone()
    parts.append(f"photos:{ph[0]}:{ph[1]}")
    lk = con.execute("SELECT COUNT(*) FROM gate_erp_links k JOIN gate_entries e ON e.id=k.entry_id WHERE e.e_date=?",
                     (day,)).fetchone()[0]
    parts.append(f"links:{lk}")
    return hashlib.sha1("||".join(parts).encode()).hexdigest()[:16]


def _day_data(con, cfg, day):
    links = gate_match.links_by_entry(con)
    def entries(kind):
        out = []
        for e in gate_app.list_entries(con, cfg, role="full", kind=kind, day=day):
            e["erp"] = gate_match.entry_status(links.get(e["id"], []))
            e["photos"] = gate_app.photos_of(con, kind, e["id"])
            out.append(e)
        return out
    return {
        "inward": entries("inward"),
        "outward": entries("outward"),
        "attendance": gate_records.list_attendance(con, cfg, day=day),
        "att_missing": gate_records.missing_attendance(con, cfg, as_of=date.fromisoformat(day), start=day, end=day),
        "guests": gate_records.list_typed(con, cfg, "guest", day=day),
        "yarn": gate_records.list_typed(con, cfg, "yarn_stock", day=day),
        "yarn_cmp": (gate_records.physical_yarn_vs_live(con, cfg, day) if True else []),
        "beam": gate_records.list_typed(con, cfg, "beam_stock", day=day),
        "meter": gate_records.list_typed(con, cfg, "meter_solar", day=day),
    }


class _Doc:
    """A tiny flowing-canvas helper: section headers, text lines, and a row of image thumbnails with a byte budget."""
    def __init__(self, cfg, day, drive):
        from io import BytesIO
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.pdfgen import canvas
        self.mm, self.buf = mm, BytesIO()
        self.c = canvas.Canvas(self.buf, pagesize=A4)
        self.W, self.H = A4
        self.x = 18 * mm
        self.y = self.H - 20 * mm
        self.drive = drive
        self.spent = 0
        self.c.setFont("Helvetica-Bold", 16)
        self.c.drawString(self.x, self.y, "Daily summary")
        self.c.setFont("Helvetica", 11)
        self.c.drawString(self.W - 60 * self.mm, self.y, dmy(day))
        self.y -= 10 * mm

    def _need(self, h):
        if self.y - h < 18 * self.mm:
            self.c.showPage()
            self.y = self.H - 20 * self.mm

    def head(self, text):
        self._need(14 * self.mm)
        self.y -= 4 * self.mm
        self.c.setFont("Helvetica-Bold", 12)
        self.c.drawString(self.x, self.y, _pdf(text))
        self.y -= 2 * self.mm
        self.c.setStrokeColorRGB(.8, .8, .8)
        self.c.line(self.x, self.y, self.W - 18 * self.mm, self.y)
        self.y -= 5 * self.mm

    def line(self, text, bold=False, indent=0):
        self._need(6 * self.mm)
        self.c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        for chunk in _wrap(_pdf(text), 110):
            self._need(5.2 * self.mm)
            self.c.drawString(self.x + indent * self.mm, self.y, chunk)
            self.y -= 5.2 * self.mm

    def thumbs(self, photos):
        from io import BytesIO
        from reportlab.lib.utils import ImageReader
        if not photos:
            return
        tw, th, gap = 30 * self.mm, 40 * self.mm, 4 * self.mm
        per = max(1, int((self.W - 36 * self.mm) // (tw + gap)))
        col, links = 0, []
        self._need(th + 4 * self.mm)
        rowy = self.y
        for p in photos:
            drawn = False
            if self.drive and p.get("drive_id") and self.spent < IMG_BUDGET:
                try:
                    data = self.drive.download(p["drive_id"])
                    self.spent += len(data)
                    img = ImageReader(BytesIO(data))
                    if col >= per:
                        col = 0
                        self.y = rowy - (th + 6 * self.mm)
                        self._need(th)
                        rowy = self.y
                    self.c.drawImage(img, self.x + col * (tw + gap), rowy - th, tw, th,
                                     preserveAspectRatio=True, mask="auto")
                    col += 1
                    drawn = True
                except Exception:
                    drawn = False
            if not drawn:
                links.append(p.get("drive_link") or p.get("filename") or "photo")
        self.y = rowy - (th + 6 * self.mm) if col else self.y
        for l in links:
            self.line("photo: " + l, indent=2)

    def save(self):
        self.c.showPage()
        self.c.save()
        return self.buf.getvalue()


def _wrap(s, n):
    out, line = [], ""
    for w in s.split(" "):
        if len(line) + len(w) + 1 > n:
            out.append(line)
            line = w
        else:
            line = (line + " " + w).strip()
    out.append(line)
    return out or [""]


def _render(cfg, day, data, drive):
    d = _Doc(cfg, day, drive)
    att_done = len({(a["date"], a["page"]) for a in data["attendance"] if a["photo_count"]})
    att_exp = att_done + len(data["att_missing"])
    d.line(f"Inward {len(data['inward'])}   ·   Outward {len(data['outward'])}   ·   "
           f"Attendance {att_done}/{att_exp} pages   ·   Guests {len(data['guests'])}", bold=True)
    for title, key in (("Inward", "inward"), ("Outward", "outward")):
        d.head(title)
        if not data[key]:
            d.line("— none —", indent=2)
        for e in data[key]:
            erp = e.get("erp", {})
            d.line(f"Register {e.get('register_no') or '?'} · {e.get('e_time') or ''} · {erp.get('text', 'waiting for ERP')}", bold=True, indent=2)
            d.thumbs(e.get("photos") or [])
    d.head("Attendance")
    if not data["attendance"] and not data["att_missing"]:
        d.line("— none —", indent=2)
    for a in data["attendance"]:
        d.line(f"{a['page']} - {a['photo_count']} photo(s)", bold=True, indent=2)
        d.thumbs(a.get("photos") or [])
    for m in data["att_missing"]:
        d.line(f"MISSING - {m['page']} has no photo", indent=2)
    d.head("Guests")
    if not data["guests"]:
        d.line("— none —", indent=2)
    for g in data["guests"]:
        f = g["fields"]
        d.line(f"{f.get('name', '')} · guest of {f.get('guest_of', '')} · car {f.get('car_no', '')} · "
               f"in {f.get('time_in', '')} out {f.get('time_out', '')}", indent=2)
    d.head("Yarn stock")
    cmp = {c["yarn_type"]: c for c in data["yarn_cmp"]}
    if not data["yarn"]:
        d.line("— none —", indent=2)
    for y in data["yarn"]:
        f = y["fields"]
        c = cmp.get(y["ref"], {})
        gap = ""
        if c.get("live_kg") is not None:                     # only when weft stock is enabled and the count has an opening
            gap = f" · physical {c['physical_kg']:,.0f} vs live {c['live_kg']:,.0f} kg ({c['diff']:+,.0f}{' GAP' if c.get('alert') else ''})"
        d.line(f"{y['ref']}: fresh {_bags_cones(f.get('fresh_bags'), f.get('fresh_cones'))} · "
               f"rewind {_bags_cones(f.get('rewind_bags'), f.get('rewind_cones'))}{gap}", indent=2)
    d.head("Beam stock")
    if not data["beam"]:
        d.line("— none —", indent=2)
    for b in data["beam"]:
        d.line(f"{b['ref']}: {b['fields'].get('beam_numbers', '')}", indent=2)
    d.head("Meter & Solar")
    if not data["meter"]:
        d.line("— none —", indent=2)
    for m in data["meter"]:
        vals = " · ".join(f"{k} {v}" for k, v in m["fields"].items() if k != "reading_time" and str(v).strip())
        rt = _READ_TIME.get(str(m["ref"] or "").strip(), m["ref"] or "reading")
        d.line(f"{rt}: {vals}", indent=2)
    return d.save()


def build_daily(con, cfg, day, drive=None, save=True):
    """Build the daily-summary PDF for `day`. Saves it privately to Drive (replacing the same date) when save."""
    if not gate_app.enabled(cfg):
        return {"ok": False, "error": "gate app is off"}
    day = str(day)[:10]
    if drive is None and save:
        drive, reason = gate_app._drive(cfg)
        if reason:
            return {"ok": False, "error": reason}
    data = _day_data(con, cfg, day)
    pdf = _render(cfg, day, data, drive)
    name = f"Daily Summary - {gate_app._dmy_folder(day)}.pdf"
    out = {"ok": True, "name": name, "signature": day_signature(con, cfg, day)}
    if not save:
        out["pdf"] = pdf                                      # bytes for a preview / download (no Drive write)
    if save:
        try:
            from .approvals.drive import _norm
            root_name = cfg["gate_app"].get("daily_pdf_root", "Daily Summary Reports")
            cands = [f for f in drive.children("root", folders_only=True) if _norm(f.get("name")) == _norm(root_name)]
            root = cands[0]["id"] if cands else drive.create_folder("root", root_name)
            existing = next((f for f in drive.children(root) if _norm(f.get("name")) == _norm(name)), None)
            if existing:
                drive.update_media(existing["id"], pdf, mime="application/pdf")
                fid = existing["id"]
            else:
                fid = drive.upload(root, name, pdf, mime="application/pdf")
            out["drive_link"] = f"https://drive.google.com/file/d/{fid}/view"
        except Exception as e:
            return {"ok": False, "error": f"Drive save failed: {str(e)[:150]}"}
    return out


def build_due(con, cfg, as_of=None):
    """Each sync: rebuild any of the last daily_pdf_lookback_days whose content changed since its last build. Returns
    the list of days (re)built. Pushes each to the owner. Never raises into the sync."""
    from . import outbox
    as_of = as_of if isinstance(as_of, date) else (date.fromisoformat(str(as_of)[:10]) if as_of else date.today())
    look = int(cfg["gate_app"].get("daily_pdf_lookback_days", 3) or 3)
    sigs = store.get_state(con, "daily_pdf_sigs", {}) or {}
    built = []
    for i in range(look + 1):
        day = (as_of - timedelta(days=i)).isoformat()
        if not con.execute("SELECT 1 FROM gate_entries WHERE e_date=? UNION SELECT 1 FROM gate_records WHERE r_date=? LIMIT 1",
                           (day, day)).fetchone():
            continue
        sig = day_signature(con, cfg, day)
        if sigs.get(day) == sig:
            continue
        res = build_daily(con, cfg, day)
        if res.get("ok"):
            sigs[day] = sig
            built.append(day)
            outbox.queue(con, f"dailysummary-{day}", f"📄 Daily summary {dmy(day)}",
                         f"The daily summary for {dmy(day)} is ready." + (f"\n{res.get('drive_link')}" if res.get("drive_link") else ""),
                         tags="page_facing_up")
    if built:
        store.set_state(con, "daily_pdf_sigs", {k: v for k, v in sigs.items() if k >= (as_of - timedelta(days=40)).isoformat()})
        outbox.flush(con, cfg)
    return built
