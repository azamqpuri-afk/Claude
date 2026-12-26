"""
ERP-entry-centric verification (0.24): every ERP fabric production roll (loom + ERP date, the merged A+B/day total) is
checked and gets a status. Two paths:

  * FOLDING ON (and the roll is on/after [folding].start_date and a form exists): checked against the folding forms
    (and the scoreboard) - verified ✓ / estimate ◐ / missing ⚠ / off ❌.
  * OTHERWISE (folding off, before the folding start date, or no forms yet): checked ERP vs the SCOREBOARD only -
    ok ✓ / off ❌ (ERP below the scoreboard, the owner's rule) / above ℹ (ERP above, info) / wait ◐ (below but the
    next roll is not in yet) / – (no scoreboard window for this roll). The off rule and the single-roll noise handling
    live in [prodcheck] config.

Per loom-date it merges every ERP entry of that day into ONE roll (a month-end day can hold two cuts booked under
different sr_no - merging them gives the right scoreboard window). The scoreboard window is the previous cut (previous
ERP date for the loom) up to this one. Reuses the folding engine - nothing here re-implements the pairing/checks.
"""

import copy as _copy
from collections import Counter
from datetime import date, datetime, timedelta

from . import rolls as _rolls


# 0.25.9 (dashboard speed): production_status is the dashboard's heaviest query and is called 2-3x per sign-in
# (/api/today twice via the morning lines, /api/data via the audit). The data only changes every 5-minute sync, so
# memoise the result per data version (the latest sync time) — the 2nd/3rd caller in a window reuses it instead of
# recomputing. A deep copy is returned so a caller can never mutate the cached result.
_PS_CACHE = {}


def _data_version(con):
    """The latest sync time — the cache invalidates when it changes. None (no sync_log yet, e.g. in tests) means DON'T
    cache: compute fresh every call, so behaviour is identical to before the cache."""
    try:
        row = con.execute("SELECT MAX(synced_at) FROM sync_log").fetchone()
        v = (row[0] if row else None)
        return v or None
    except Exception:
        return None


def _cfg_fp(cfg):
    """A fingerprint of the cfg sections production_status depends on, so the cache never returns a result computed
    under different folding/prodcheck settings (e.g. month-end shift on vs off)."""
    import json
    def sect(name):
        try:
            s = cfg[name]
            return dict(s) if hasattr(s, "items") else s
        except Exception:
            return None
    try:
        return json.dumps([sect("folding"), sect("prodcheck")], sort_keys=True, default=str)
    except Exception:
        return None


def _latest_prod_date(con):
    """The newest ERP production date — the window production_status defaults to when called with no args. Resolving
    it up front lets the default caller (_folding_line) and an explicit as_of caller (audit.prodverify) that ask for
    the same latest day SHARE one cached result instead of each recomputing."""
    try:
        row = con.execute("SELECT MAX(prod_date) FROM fold_production WHERE prod_date IS NOT NULL").fetchone()
        return str(row[0])[:10] if row and row[0] else None
    except Exception:
        return None


def production_status(con, cfg, as_of=None, d_from=None, d_to=None):
    if as_of is None and d_from is None and d_to is None:   # normalise the default to the latest ERP day so the
        latest = _latest_prod_date(con)                     # no-arg and explicit-latest callers share the cache entry
        if latest:
            as_of = latest
    ver = _data_version(con)
    fp = _cfg_fp(cfg)
    cacheable = ver is not None and fp is not None
    key = (ver, fp, str(as_of), str(d_from), str(d_to))
    if cacheable and key in _PS_CACHE:
        return _copy.deepcopy(_PS_CACHE[key])
    with _rolls.scb_index(con):                            # load loom_stops + loom_monitor once for this whole call
        res = _production_status(con, cfg, as_of=as_of, d_from=d_from, d_to=d_to)
    if cacheable:
        _PS_CACHE[key] = res
        if len(_PS_CACHE) > 16:                            # keep only a handful of (version, cfg, window) results
            _PS_CACHE.pop(next(iter(_PS_CACHE)))
        return _copy.deepcopy(res)
    return res
from ..dates import dmy, dmy_time

STATUS = ("verified", "estimate", "missing", "off")          # kept for back-compat
_ORDER = ["off", "wait", "missing", "above", "nodata", "estimate", "ok", "verified"]   # most-serious first (status sort)
_ICON = {"verified": "✓", "ok": "✓", "estimate": "◐", "wait": "◐", "missing": "⚠", "off": "❌", "above": "ℹ", "nodata": "–"}
def _disp(c):
    """Group the raw per-status counts for the banner / morning line: ✓ = verified+ok, ◐ = estimate+wait."""
    return [(c.get("verified", 0) + c.get("ok", 0), "✓"), (c.get("estimate", 0) + c.get("wait", 0), "◐"),
            (c.get("missing", 0), "⚠"), (c.get("off", 0), "❌"), (c.get("above", 0), "ℹ"), (c.get("nodata", 0), "–")]


def _pc(cfg):
    """[prodcheck] thresholds for the ERP-vs-scoreboard path (code defaults when the section is absent)."""
    pc = (cfg.get("prodcheck") if hasattr(cfg, "get") else cfg["prodcheck"]) or {}

    def f(k, d):
        try:
            return float(pc.get(k, d))
        except (TypeError, ValueError):
            return d
    return {"tol_pct": f("tol_pct", 5.0), "below_pct": f("below_pct", 15.0), "below_m": f("below_m", 100.0),
            "combined_pct": f("combined_pct", 10.0), "above_pct": f("above_pct", 15.0)}


def _reason_folding(status, flags, est):
    if status == "off":
        parts = []
        if "erp_mismatch" in flags:
            parts.append("forms differ from ERP")
        if "scoreboard_low" in flags:
            parts.append("ERP below scoreboard")
        if "sides_missing" in flags and "erp_mismatch" in flags:
            parts.append("a side form is missing")
        return "; ".join(parts) or "off"
    if status == "estimate":
        return "side estimated"
    return ""


def _month_end(ds):
    """True when ds is the last day of its month (ERP month-end rolls book about a day of fabric ahead)."""
    try:
        d = date.fromisoformat(ds)
        return (d + timedelta(days=1)).month != d.month
    except (ValueError, TypeError):
        return False


def _comb_pct(cur, nb):
    """The combined (ERP − scoreboard) % of cur merged with a neighbour roll nb, or None when it cannot be formed."""
    if nb is None or nb.get("scb") is None or cur.get("scb") is None:
        return None
    ce, cs = cur["erp_m"] + nb["erp_m"], cur["scb"] + nb["scb"]
    return (100.0 * (ce - cs) / cs) if cs else None


def _scb_status(cur, prev, nxt, pc):
    """ERP vs scoreboard for one roll, with its neighbours. The owner's rule: ERP BELOW the scoreboard is the flag,
    ERP above is only info. A single roll's window is noisy and the ERP month-end roll books ~a day ahead (so the
    next month's first roll is short), so a gap is only real when it survives BOTH neighbours:
      ❌ off  = below by > below_pct AND > below_m here, AND still below by > combined_pct combined with the previous
                roll AND combined with the next roll. If the next roll is not in yet → ◐ wait.
      ℹ above = above by > above_pct here AND still above with both neighbours.
    Either side: if a neighbour absorbs the gap (a cut-time / month-end shift), it is ✓ ok with the reason."""
    scb, erp = cur.get("scb"), cur["erp_m"]
    if scb is None:
        return "nodata", "no scoreboard window"
    diff = erp - scb
    pct = (100.0 * diff / scb) if scb else 0.0
    pcp, ncp = _comb_pct(cur, prev), _comb_pct(cur, nxt)
    if diff < 0 and (-pct) > pc["below_pct"] and (-diff) > pc["below_m"]:
        prev_ok = (pcp is not None) and not (pcp < -pc["combined_pct"])      # the previous roll compensates
        next_ok = (ncp is not None) and not (ncp < -pc["combined_pct"])      # the next roll compensates
        if prev_ok or next_ok:
            which = "previous" if prev_ok else "next"
            return "ok", f"below on this roll; the {which} roll compensates (cut-time shift)"
        if ncp is None:
            return "wait", f"ERP {(-pct):.0f}% below scoreboard — wait for the next roll"
        return "off", f"ERP {(-pct):.0f}% below scoreboard (both neighbours confirm)"
    if pct > pc["above_pct"]:
        prev_ok = (pcp is not None) and not (pcp > pc["above_pct"])
        next_ok = (ncp is not None) and not (ncp > pc["above_pct"])
        if prev_ok or next_ok:
            which = "previous" if prev_ok else "next"
            return "ok", f"cut-time shift — the {which} roll compensates"
        return "above", f"ERP {pct:.0f}% above scoreboard"
    return "ok", ""


def _infer_window(con, code_map, loom, code, prev_cut_dt, erp_m, ds):
    """Item 17(#5): a 17c INFERRED cut-to-cut window for a formless sub-roll - accumulate the scoreboard running metres
    from the previous cut until they reach this roll's ERP metres, snap the crossing to a stop. Returns (scb_m, window
    label with '(inferred cut)', inferred cut dt), or None when it cannot resolve (caller falls back to whole days)."""
    hi_bound = datetime.combine(_rolls._d(ds), datetime.min.time()) + timedelta(hours=30)
    inferred = _rolls._infer_cut_time(con, code, prev_cut_dt, erp_m, hi_bound)
    if inferred is None:
        return None
    m, win, _approx = _rolls.cut_to_cut_meters(con, code_map, loom, inferred, prev_cut_dt,
                                               prev_cut_dt.date(), _rolls._d(ds))
    if m is None:
        return None
    return m, ((win + " (inferred cut)") if win else win), inferred


def _production_status(con, cfg, as_of=None, d_from=None, d_to=None):
    """Per ERP production roll (loom + ERP date, merged) in a window - a From/To range, else a single day, else the
    latest ERP production date. Each row: loom, ERP date, ERP m, scoreboard m (previous cut -> this cut), folding m
    (when folding on and a form exists, else None), diff m / %, running diff m (cumulative ERP - scoreboard per loom
    over the shown range), status (+ short reason). Folding-on rolls use the forms; everything else uses the
    scoreboard (the owner's ERP-below-scoreboard rule)."""
    def _dt(x):
        return None if x is None else (x if hasattr(x, "isoformat") else _rolls._d(x))

    g = cfg["folding"]
    folding_on = bool(g.get("enabled"))
    start = _rolls._d(g.get("start_date"))
    pc = _pc(cfg)
    pcfg = (cfg.get("prodcheck") if hasattr(cfg, "get") else cfg["prodcheck"]) or {}
    month_end_shift = bool(pcfg.get("month_end_cut_next_day", False))

    def _cut(ds):   # the roll's effective cut date for the scoreboard window (month-end rolls are cut on the 1st)
        if month_end_shift and _month_end(ds):
            try:
                return (date.fromisoformat(ds) + timedelta(days=1)).isoformat()
            except (ValueError, TypeError):
                return ds
        return ds
    allrolls = _rolls.assemble(con, cfg, date.today()) if folding_on else []
    any_forms = bool(allrolls)
    erp_by_loom, _ = _rolls._erp_rolls(con)
    code_map = _rolls._loom_code_map(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))
    # item 15: a roll assembled from forms carries its CUT-TO-CUT scoreboard window; use it (keyed loom + ERP date)
    # instead of the whole-day sum, so the roll check matches the folding scoreboard check. No form -> whole-day below.
    scb_by_ld, degen = {}, set()
    for r in allrolls:
        if r.get("erp_date") is None:
            continue
        kk = (r["loom"], str(r["erp_date"])[:10], r.get("erp_sr") or 0)
        if r.get("scoreboard_m") is not None:
            scb_by_ld[kk] = (r["scoreboard_m"], r.get("scoreboard_window"))
        elif r.get("window_degenerate"):                   # cut coincides with the previous: no real window of its own
            degen.add(kk)

    # the window
    lo, hi = _dt(d_from), _dt(d_to)
    if lo or hi:
        lo, hi = (lo or hi), (hi or lo)
    elif as_of is not None:
        lo = hi = _dt(as_of)
    else:
        alld = [str(e["date"])[:10] for erps in erp_by_loom.values() for e in erps if e.get("date")]
        lo = hi = (_rolls._d(max(alld)) if alld else (date.today() - timedelta(days=1)))
    lo_s = lo.isoformat() if lo else None
    hi_s = hi.isoformat() if hi else None

    # one row per ERP SUB-ROLL (loom, date, sr) - a loom-date can hold two cuts (two A+B pairs by sr_no), each its own
    # roll. Merging them by date would hide a cut, and (since the cut-chain pairing) each form roll pairs to its own
    # sub-roll, so the sub-roll total and its cut-to-cut window are what must be shown.
    merged = {}
    for loom, erps in erp_by_loom.items():
        for e in erps:
            ds, sr = str(e["date"])[:10], (e.get("sr") or 0)
            merged.setdefault(loom, {})[(ds, sr)] = {"erp_m": round(e["total"] or 0, 1), "ds": ds, "sr": sr}

    # folding metres per sub-roll: the paired form roll's metres, any estimate and the union of flags
    form_ld = {}
    for r in allrolls:
        if r.get("erp_date") and r.get("erp_total_m") is not None:
            key = (r["loom"], str(r["erp_date"])[:10], r.get("erp_sr") or 0)
            fm = form_ld.setdefault(key, {"folding_m": 0.0, "est": False, "flags": set()})
            est = bool(r.get("estimated_sides"))
            fm["folding_m"] += (r.get("est_total_m") if est else r.get("forms_total_m")) or 0
            fm["est"] = fm["est"] or est
            fm["flags"].update(r.get("flags") or [])

    rows = []
    counts = {k: 0 for k in ("verified", "estimate", "missing", "off", "ok", "wait", "above", "nodata")}
    carry_total = 0.0
    for loom in merged:
        code = code_map.get(loom)
        nm = names.get(code, str(loom))
        keys = sorted(merged[loom].keys())                     # (ds, sr) sub-rolls, in cut order
        ndate = Counter(ds for ds, _sr in keys)                # how many ERP sub-rolls share each date
        formcut = {(r["loom"], str(r["erp_date"])[:10], r.get("erp_sr") or 0):
                   _rolls._cut_dt(r.get("cut_date") or r["erp_date"], r.get("cut_time"))
                   for r in allrolls if r.get("erp_date") and r.get("cut_time")}
        code = code_map.get(loom)
        prev_cut_dt = None                                     # the previous cut datetime, for 17c inference
        seq = []
        for i, key in enumerate(keys):
            ds, sr = key
            prevk = keys[i - 1] if i > 0 else None
            prev = prevk[0] if prevk else None
            win_to = _cut(ds)                                  # shifted a day for a month-end roll (cut on the 1st)
            win_from = _cut(prev) if prev else None
            this_cut_dt = formcut.get((loom, ds, sr))
            cc = scb_by_ld.get((loom, ds, sr))                 # cut-to-cut window from the assembled form roll, if any
            # item 17(#5): a formless single sub-roll gets a 17c INFERRED cut-to-cut window (accumulate the scoreboard
            # from the previous cut to this roll's ERP metres, snap to a stop) instead of the whole-day sum that
            # over-counts the metres woven after the cut. Falls back to whole days when the inference cannot resolve.
            formless = (loom, ds, sr) not in form_ld           # a sub-roll with no folding form of its own
            iw = (_infer_window(con, code_map, loom, code, prev_cut_dt, merged[loom][key]["erp_m"], ds)
                  if (folding_on and cc is None and formless and (loom, ds, sr) not in degen
                      and ndate[ds] <= 1 and code and prev_cut_dt is not None) else None)
            if cc is not None:
                scb, win_label = cc[0], cc[1]
            elif iw is not None:
                scb, win_label, this_cut_dt = iw
            elif (loom, ds, sr) in degen:                      # degenerate window (coincident cut) -> keep None so the
                scb, win_label = None, None                    # roll-check group-reconciles it with its sibling
            elif ndate[ds] <= 1 and win_from:                  # a single sub-roll that day -> whole-day fallback is safe
                scb = _rolls._scoreboard_between(con, code_map, loom, _rolls._d(win_from), _rolls._d(win_to))
                win_label = None
            else:                                              # a formless sub-roll on a two-cut day: the whole-day
                scb, win_label = None, None                    # scoreboard would double-count its sibling -> no window
            if this_cut_dt is not None:                        # carry this cut forward as the next roll's previous cut
                prev_cut_dt = this_cut_dt
            elif scb is not None and _rolls._d(win_to) is not None:
                prev_cut_dt = datetime.combine(_rolls._d(win_to), datetime.min.time())
            seq.append({"ds": ds, "sr": sr, "prev": prev, "win_from": win_from, "win_to": win_to, "window": win_label,
                        "erp_m": merged[loom][key]["erp_m"],
                        "scb": (round(scb, 1) if scb is not None else None)})
        # running diff carries in ONLY the immediately previous roll's diff (not all history - old scoreboard gaps
        # would open a range at thousands); gap windows (no scoreboard) carry nothing
        prevs = [s for s in seq if lo_s and s["ds"] < lo_s]
        prev_roll = prevs[-1] if prevs else None
        carry = (prev_roll["erp_m"] - prev_roll["scb"]) if (prev_roll and prev_roll["scb"] is not None) else 0.0
        carry_total += carry
        run, seen = carry, bool(prev_roll and prev_roll["scb"] is not None)
        for i, s in enumerate(seq):
            ds, erp_m = s["ds"], s["erp_m"]
            if (lo_s and ds < lo_s) or (hi_s and ds > hi_s):
                continue
            if s["scb"] is not None:
                run += (erp_m - s["scb"]); seen = True
            fm = form_ld.get((loom, ds, s["sr"]))
            before_start = bool(start and _rolls._d(ds) and _rolls._d(ds) < start)
            folding_m = (round(fm["folding_m"], 1) if fm else None) if folding_on else None
            if folding_on and not before_start and fm is not None:                # folding path
                flags, est = fm["flags"], fm["est"]
                status = "off" if ("erp_mismatch" in flags or "scoreboard_low" in flags) else ("estimate" if est else "verified")
                reason, ref = _reason_folding(status, flags, est), folding_m
            elif folding_on and not before_start and any_forms and fm is None:     # no folding form for this ERP roll
                # item 17: a missing form is NOT automatically a problem - the ERP-vs-scoreboard verdict still decides.
                # Within tol -> OK (verified), with the roll going on the folding person's missing-form chase list, not
                # the owner's queue. Only ERP below the scoreboard beyond tol makes it a 'needs you' roll.
                vtol = float(pc.get("tol_pct", 5.0) or 5.0)
                scb = s["scb"]
                if scb:
                    if erp_m < scb * (1 - vtol / 100.0):
                        status, reason, ref = "off", "ERP below scoreboard — form missing", scb
                    elif erp_m > scb * (1 + vtol / 100.0):
                        status, reason, ref = "verified", "above scoreboard — form missing", scb
                    else:
                        status, reason, ref = "verified", "form missing (ERP ≈ scoreboard)", scb
                else:
                    status, reason, ref = "missing", "no folding form", None
            else:                                                                  # ERP vs scoreboard, both neighbours
                prev_s = seq[i - 1] if i > 0 else None
                nxt_s = seq[i + 1] if i + 1 < len(seq) else None
                status, reason = _scb_status(s, prev_s, nxt_s, pc)
                ref = s["scb"]
            if month_end_shift and _month_end(ds):            # annotate the shifted month-end rolls
                tag = "month-end roll (cut on the 1st)"
                reason = tag if not reason else f"{tag} — {reason}"
            diff_m = round(erp_m - ref, 1) if ref is not None else None
            diff_pct = round(100.0 * (erp_m - ref) / ref, 1) if ref else None
            counts[status] = counts.get(status, 0) + 1
            rows.append({"loom": nm, "loom_no": loom, "erp_date": ds, "erp_sr": s["sr"], "prev_cut_date": s["prev"],
                         "win_from": s["win_from"] or s["prev"] or ds, "win_to": s["win_to"],
                         "window": s.get("window"), "erp_m": erp_m,
                         "scoreboard_m": s["scb"], "folding_m": folding_m, "diff_m": diff_m, "diff_pct": diff_pct,
                         "running_diff_m": (round(run, 1) if seen else None), "status": status, "reason": reason})
    # item 17(#3/#4): GROUP RECONCILE. A sub-roll whose own window is empty (its cut coincides with a neighbour's, so
    # the cut-to-cut window is zero) or which has no form (a formless sibling) is reconciled WITH the neighbour that
    # does carry a scoreboard window: the group's ERP is summed and judged against that one window. Two cuts booked in
    # one woven stretch then read right together, so neither shows a false "off". Within/above tol -> all OK.
    vtol = float(pc.get("tol_pct", 5.0) or 5.0)
    byloom_rows = {}
    for r in rows:
        byloom_rows.setdefault(r["loom_no"], []).append(r)
    for lr in byloom_rows.values():
        lr.sort(key=lambda r: (r["erp_date"], r.get("erp_sr") or 0))
        i = 0
        while i < len(lr):
            if lr[i].get("scoreboard_m") is None:              # not an anchor (no window of its own)
                i += 1
                continue
            j, grp = i + 1, [lr[i]]                            # gather the following windowless siblings (any status)
            while j < len(lr) and lr[j].get("scoreboard_m") is None:
                grp.append(lr[j])
                j += 1
            scb = lr[i]["scoreboard_m"]
            tot = sum(g["erp_m"] for g in grp)
            if len(grp) > 1 and scb and tot >= scb * (1 - vtol / 100.0) \
                    and any(g["status"] in ("off", "missing") for g in grp):
                for g in grp:                                  # combined ERP not below the window beyond tol -> all OK
                    if g["status"] in ("off", "missing"):
                        g["status"] = "verified"
                        g["reason"] = "reconciled with the day's other cut" + (f" — {g['reason']}" if g["reason"] else "")
            i = j
    counts = {k: 0 for k in counts}                            # recount after the group reconcile changed some statuses
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rows.sort(key=lambda r: (r["loom_no"], r["erp_date"], r.get("erp_sr") or 0))
    return {"date": hi_s or date.today().isoformat(), "from": lo_s, "to": hi_s, "carried_in_m": round(carry_total, 1),
            "range": bool(lo_s and hi_s and lo_s != hi_s), "folding_on": folding_on, "rows": rows, "counts": counts,
            "off_looms": sorted({r["loom_no"] for r in rows if r["status"] == "off"}),
            "missing_looms": sorted({r["loom_no"] for r in rows if r["status"] == "missing"}),
            "total": len(rows)}


def missing_form_chase(con, cfg, now=None, lookback_days=21):
    """0.25.6 item 17: the folding person's chase list — ERP production rolls that still have NO folding form more than
    [folding].missing_form_hours after the cut. A roll whose form was folded in from another cut (the '2 cuts in one
    ERP entry' case) counts as having a form. Returns [{loom_no, loom, erp_date, erp_m, days}], newest first; empty when
    folding is off. The owner sees only the count (morning line); the folding kiosk shows the list.

    Two kinds of entry, both past missing_form_hours: kind 'no_form' (an ERP roll with no folding form at all) and kind
    'missing_side' (a roll whose form came in but is short a side, e.g. loom 35 19/12 missing R.S and TK). A missing-side
    entry carries the absent side names in `missing_sides`; a no-form entry has an empty list."""
    g = cfg["folding"]
    if not g.get("enabled"):
        return []
    hours = float(g.get("missing_form_hours", 24) or 24)
    start = _rolls._d(g.get("start_date"))
    now = now if now is not None else date.today()
    lo = now - timedelta(days=lookback_days)
    code_map = _rolls._loom_code_map(con)
    names = dict(con.execute("SELECT loom_code, loom_name FROM looms"))

    def old_enough(ds):                                     # within the lookback, after the start date, past the wait
        d = _rolls._d(ds)
        return bool(d and d >= lo and not (start and d < start) and (now - d).days * 24 >= hours)

    have_form, out = set(), []
    for r in _rolls.assemble(con, cfg, now):
        if not (r.get("erp_date") and r.get("erp_total_m") is not None):
            continue
        ds = str(r["erp_date"])[:10]
        have_form.add((r["loom"], ds))
        ms = [s for s in (r.get("sides_missing") or []) if s]   # a roll whose form is short a side
        if ms and old_enough(ds):
            out.append({"loom_no": r["loom"], "loom": names.get(code_map.get(r["loom"]), str(r["loom"])),
                        "erp_date": ds, "erp_m": r.get("erp_total_m"), "days": (now - _rolls._d(ds)).days,
                        "kind": "missing_side", "missing_sides": sorted(ms)})
    erp_by_loom, _ = _rolls._erp_rolls(con)
    for loom, erps in erp_by_loom.items():
        merged = {}
        for e in erps:
            merged[str(e["date"])[:10]] = merged.get(str(e["date"])[:10], 0.0) + (e["total"] or 0)
        for ds, mm in merged.items():
            if (loom, ds) in have_form or not old_enough(ds):
                continue
            out.append({"loom_no": loom, "loom": names.get(code_map.get(loom), str(loom)),
                        "erp_date": ds, "erp_m": round(mm, 1), "days": (now - _rolls._d(ds)).days,
                        "kind": "no_form", "missing_sides": []})
    out.sort(key=lambda r: (r["erp_date"], r["loom_no"]), reverse=True)
    return out


def summary_line(d):
    """The one-line morning summary, e.g. 'ERP production 07-Dec: 34 rolls — 29 ✓, 2 ◐, 1 ⚠, 2 ❌ (loom 6, loom 22)'."""
    parts = ", ".join(f"{n} {ic}" for n, ic in _disp(d["counts"]) if n)
    tail = ""
    if d["off_looms"]:
        tail = " (" + ", ".join("loom %s" % b for b in d["off_looms"]) + ")"
    return f"ERP production {dmy(date.fromisoformat(d['date']))}: {d['total']} rolls — {parts}{tail}"


def prodverify_report(con, cfg, d0=None, d1=None):
    """The per-roll ERP production check as a downloadable Report (PDF / CSV / Excel). A single day or a From/To range."""
    from ..reports import Report
    d = production_status(con, cfg, d_from=d0, d_to=d1) if (d0 or d1) else production_status(con, cfg)
    cols = ["Loom", "ERP date", "ERP m", "Scoreboard m", "Folding m", "Diff m", "Diff %", "Run diff m", "Status", "Reason"]

    def g(v):
        return "–" if v is None else v
    rows = [[r["loom"], r["erp_date"], r["erp_m"], g(r["scoreboard_m"]), g(r["folding_m"]), g(r["diff_m"]),
             ("–" if r["diff_pct"] is None else f'{r["diff_pct"]:+.1f}%'), g(r["running_diff_m"]),
             _ICON.get(r["status"], r["status"]), r["reason"]] for r in d["rows"]]
    span = dmy(d["from"]) if (not d.get("range")) else f'{dmy(d["from"])} to {dmy(d["to"])}'
    tally = ", ".join(f"{n} {ic}" for n, ic in _disp(d["counts"]) if n)
    carry = d.get("carried_in_m") or 0
    summary = [f"ERP production check — {span or dmy(d['date'])}" + ("" if d["folding_on"] else " (folding off: ERP vs scoreboard)") + ".",
               f"{d['total']} roll(s): {tally}." + (f"  Carried in: {carry:+,.0f} m (ERP − scoreboard before the range)." if carry else ""),
               "Diff is ERP minus folding (or the scoreboard when there is no form); negative = ERP below the real count. "
               "Run diff = cumulative ERP − scoreboard per loom (carried in from before the range), so a month-end roll "
               "that books ahead and the short first roll of the next month net out instead of each flagging."]
    return Report("ERP production check", cols, rows, summary)
