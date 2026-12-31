"""
Settings. One TOML file per installation (config.toml, never committed).
Secrets are not written in the file: use "${ENV_VAR}" and set the variable
(or put it in a .env file next to the config, also never committed).
"""

import os
import re
import tomllib
from pathlib import Path

DEFAULTS = {
    "company": {"name": "My Mill", "currency": "Rs"},
    "erp": {"driver": "sqlite"},
    "store": {"path": "data/smart_layer.db"},
    "sync": {"history_days": 400, "live_days": 3,    # live_days: the short window the 5-minute live sync re-reads
             "stale_live_minutes": 30,               # dashboard shows the sync time red once the live sync is older
             "stale_daily_hours": 26,                # ... or the daily sync is older than this
             "stale_alert_minutes": 90,              # the dashboard pushes one ntfy alert if no sync for this long
             "loom_stops_days": 14},                 # the raw loom stop log is capped to this many days (it is huge)
    "notify": {"channels": ["console"],
               "quiet_from": None, "quiet_to": None},   # hours (0-23): suppress non-urgent pushes in this window
    "reports": {"tracked_issue_days": 90, "reorder_cover_months": 1, "output_dir": "",
                "retention_weeks": 26,            # saved report files older than this are pruned (0 = keep all)
                "unused_stock_months": 6,         # the Unused-stock tab flags items not issued for this many months
                "ack_keep_days": 30,              # a notification marked read stays read; if it then disappears it is
                                                  # remembered this many days before being forgotten (so a flicker
                                                  # does not make it pop back, but a real recurrence later does)
                "combine_counts": []},            # nominal counts that are the same yarn for shortage, e.g. [[52, 54]]
    "sizing": {"gullay_g": 55,                    # grams of yarn left on each returned baby cone (gullay)
               "pick_factor": 1.0936,             # metres-to-yards-ish factor in the closing-count formula
               "shrink_pct": 7},                  # default warp->fabric shrinkage for the sized-yarn closing count
    "gully": {                                    # gully / rewind-yarn tracking - see smart_layer/textile/gully.py
        "start_date": "",                         # Gully Book / Set Yield start from this date (ISO); blank = all sets
        "actual_count": {},                       # per-yarn REAL (actual) count, e.g. { "30/1 PC" = 31 } - else parsed from the label
        "track_reuse": True,                      # track where rewound gully is re-used (sizing auto-match + weft line ticking).
                                                  # false (Dost): Gully Book is sets + set rewind ONLY - no used / in-stock /
                                                  # used-as-weft, no sizing auto-match; the tile shows only unaccounted kg
        "rewind_cone_g": 65,                      # default weight of one empty rewind cone (grams), prefilled on a rewound entry
        "rewind_bag_g": 0,                        # default weight of one empty polythene bag (grams); set per mill at install
        "reuse_to": {"default": "weft"},          # per-yarn reuse route: yarn label -> "sizing" | "weft"; "default" is the fallback
        "to_sizing_types": ["to_sizer"],          # yarn_movements.move_type values that mean "yarn sent to sizing"
        "party_receipt_types": ["party_receipt"], # fresh party-yarn receipts (used to tell rewound from fresh on the sizing route)
        "weft_issue_types": ["to_looms"],         # yarn issued to the looms as weft
        "match_days": 3,                          # a to-sizing line matching a party receipt within +/- this many days ...
        "match_tolerance_pct": 1.0,               # ... and +/- this % on kg is treated as FRESH, not rewound (an owner tick always wins)
        "waste_pct": 0.0,                         # rewind waste as a % of gully returned, until the owner enters a measured figure
        "bag_kg": 45.359237,                      # default bag weight (100 lb) for an opening entered as bags+cones -> kg
        "bag_kg_by_yarn": {},                     # per-yarn bag weight override, e.g. { "120/1 VISCOSE" = 22.68 } (50 lb bags)
        "cone_pbag": {},                          # per-yarn cones/bag for cone<->kg, e.g. { "30/1 PC" = 24 } (else from the yarn stock)
        "cone_weight_kg": 0.060,                  # weight of one empty gully cone/tube (kg): net rewind yarn = gully kg - cones x this
        "cone_weight_by_yarn": {},                # per-yarn override of cone_weight_kg
        "default_gully_cones": {},                # per-yarn fallback gully-cone count per set, when the set record has no cone detail
        "weight_ratio_low": 0.5,                  # yarn-ledger data check: flag a line if kg / (bags x bag_kg) is below this ...
        "weight_ratio_high": 2.0},                # ... or above this (a weight typed in the bags box, or bags with no weight)
    "folding": {                                  # 0.24 Folding: read the paper folding forms (photos) and reconcile vs the ERP
        "enabled": False,                         # OFF by default - the whole module does nothing until a mill turns it on
        "drive_folder": "",                       # Google Drive folder id the WhatsApp webhook saves form photos into
        "credentials_file": "",                   # path to the Drive service-account JSON (Viewer); blank = module idle
        "start_date": "",                         # read forms from this date on (ISO); blank = all
        "gemini_key_env": "GEMINI_API_KEY",       # env var (from .env) holding the Gemini API key - never the key itself
        "gemini_models": ["gemini-3.5-flash-lite", "gemini-3.8-flash"],   # tried best-first: lite is ~3s & as accurate on
        #                                           totals; 3.8-flash (slower) is the stronger fallback and the re-read model
        "reread_models": ["gemini-3.8-flash"],    # the stronger model(s) used for a sum-check re-read (blank = reuse gemini_models)
        "model_skip_hours": 6,                    # a model refused for daily quota OR retired (404) is skipped for this long
        "rate_limit_cooldown_min": 2,             # ... but a per-minute rate limit only cools the model for this many minutes
        "max_retries_per_model": 2,               # OCR retries per model (with backoff) before the next model
        "call_timeout_s": 90,                     # abandon a single Gemini call after this long (counts as network -> next model)
        "min_seconds_between_reads": 4,           # pace Gemini calls at least this far apart (avoid a per-minute 429 burst)
        "max_reads_per_tick": 6,                  # read at most this many photos per tick (0 = no cap); the rest go next tick
        "tick_time_budget_s": 240,                # ... and stop a tick cleanly after this many seconds, so it never runs for hours
        "tick_start_margin_s": 60,                # ... and don't START a new read with less than this much budget left
        "thinking_level": "low",                  # Gemini-3 thinking depth for OCR: "low" is fast + accurate ("minimal" is unsupported)
        "thinking_budget": 0,                     # Gemini-2.5 thinking tokens (0 = off); 3.x models use thinking_level instead
        "log_timing": False,                      # log per-photo read seconds + model (diagnosing slow reads)
        "retry_min_hours": 1,                     # a 'deferred' photo (model/quota/network miss) is re-read at most once per this many hours
        "ocr_prompt": "",                         # the mill's OCR prompt (blank = the built-in generic one); {VALID} = valid_looms
        "valid_looms": [],                        # loom numbers that can appear on a form (reject OCR noise)
        "sides": ["P.S", "TK", "R.S"],            # the three sides of a roll a form can be for
        "estimate_missing_sides": True,           # a cut on a multi-width loom always has every side; a missing form is a
                                                  # photo/OCR miss, not missing fabric - estimate it as the mean of the present sides
        "est_side_tol_pct": 5.0,                  # ... but only when the present sides agree within this % (else it is a misread)
        "fraction_base": 16,                      # "198-4" piece notation = 198 + 4/16 m
        "total_tol_m": 1.0,                       # check 1: a form's pieces must equal its TOTAL box within this
        "sum_exact_tol_m": 0.01,                  # check 1: pieces "equal" the TOTAL (or FRESH+REJECTION) box within this
        "sum_minor_m": 2.0,                       # check 1: |pieces - box| within this is a minor note, not a problem roll
        "total_unread_hi": 3.0,                   # check 1: a TOTAL box > this x the pieces sum is garbage -> treat as unread
        "total_unread_lo": 0.5,                   # check 1: a TOTAL box < this x the pieces sum is garbage -> treat as unread
        "total_absurd_m": 100000.0,               # check 1: any TOTAL box over this many metres (e.g. a 10-digit misread) is unread
        "erp_tol_m": 2.0,                         # check 2: forms total must equal the ERP roll within this
        "scoreboard_tol_pct": 5.0,                # check 3: flag if the ERP roll is below the scoreboard by more than this %
        "missing_roll_pct": 120.0,               # check 6: a cut with no form if scoreboard metres > this % of the loom's median roll
        "median_window": 5,                       # ... median over the loom's last this-many rolls
        "wait_hours": 3.0,                        # wait up to this long for a roll's missing side forms before flagging
        "form_window_min": 60,                    # forms of one loom + cut date within this many minutes = one roll
        "pair_days_before": 1, "pair_days_after": 2,   # pair a roll to an ERP production entry within -1 / +2 days (month-end cuts)
        "poll_seconds": 300,                      # Drive poll cadence (runs on the live sync)
        "daily_read_limit": 0,                     # 0 = no cap; else stop reading after this many Gemini calls in a day
        "date_before_days": 10,                   # 0.25.6: flag a form whose cut date is > this many days BEFORE arrival
        "date_after_days": 3,                     # 0.25.6: flag a form whose cut date is > this many days AFTER arrival
        "rename_photos": True,                    # 0.25.6: tidy photo names in place (L05 - 14-12-2026 - 0915.jpg) via owner OAuth
        "forms_as_evidence": True,                # 0.25.6 item 17: the ERP-vs-scoreboard verdict decides; forms are evidence
        "verdict_tol_pct": 5.0,                   # 0.25.6: ERP within this % of the scoreboard (cut-to-cut) = OK regardless of forms
        "missing_form_hours": 24,                 # 0.25.6: chase a folding form not received this many hours after the ERP roll
        "mixed_up_tol_pct": 3.0,                  # 0.25.6 item 17e: match a wrong-loom orphan form to another loom's open ERP roll within this %
        "users": [],                              # basic-auth logins for the production "Roll differences" screen (role = production)
        "token": ""},                             # device token for the production screen (like the floor token)
    "folding_link": {                             # 0.25.16: link folding forms to the ERP production entry before approval
        "doctype": "DAILY_PRD",                   # the approvals doctype whose send is gated by the link status
        "doc_key": "prod_date",                   # which fold_production column that doctype's erp_no equals: "prod_date" | "trans_no"
        "tolerance_m": 0.0,                       # ✓ when Σ(form totals) == ERP total within this many metres (owner rule: 0 = exact)
        "unlinked_days": 2,                       # forms uploaded but never linked after this many days -> owner "needs attention"
        "start_date": "",                         # ignore forms/entries BEFORE this (ISO); blank = stored as the date linking first runs
        "cut_offset_days": 1},                    # the ERP books a roll ~this many days AFTER the cut, so expected cut ≈ prod_date − this
    "gate": {                                     # 0.24 Gate: read the gate-pass slip photos and compare vs the ERP gate pass
        "enabled": False,                         # OFF by default
        "drive_folder": "",                       # Drive folder the gate WhatsApp webhook saves photos into
        "credentials_file": "",                   # Drive service-account JSON (Viewer); blank = idle (may share folding's)
        "start_date": "",                         # read gate photos from this date on (ISO); blank = all
        "gemini_key_env": "GEMINI_API_KEY",       # env var holding the Gemini key
        "gemini_models": ["gemini-3.8-flash", "gemini-3.5-flash-lite"],
        "model_skip_hours": 6, "max_retries_per_model": 2,
        "ocr_prompt": "",                         # the gate-slip OCR prompt (blank = built-in generic)
        "window_min": 3,                          # photos from the gate within this many minutes = one gate pass
        "qty_tol_pct": 2.0,                       # a line qty is "off" when it differs from the ERP by more than this %
        "match_days": 2,                          # match a photo set to an ERP gate pass within this many days
        "poll_seconds": 300, "daily_read_limit": 0,
        "users": [], "token": ""},                # gate review login (role = production) / device token
    "gate_register": {                            # 0.25.6 item 12: the gate-app register (a Google Sheet) vs the ERP gate passes
        "enabled": False,                         # OFF until a mill sets the sheet id
        "sheet_id": "",                           # the "Factory Entry Log" Google Sheet id (read-only)
        "credentials_file": "",                   # Drive service-account JSON (Viewer); blank = share the gate/folding one
        "inward_tab": "Inward Log",               # the tab (worksheet) name for inward (goods IN) entries
        "outward_tab": "Outward Log",             # ... and for outward (goods OUT) entries
        "pending_tab": "Pending Queue",           # the gate app now writes new entries here as drafts (JSON in Data)
        "include_drafts": True,                   # read the Pending Queue drafts (Status = Draft) as entries too
        "columns": {                              # canonical field -> the sheet's column header text (matched case/space-insensitive)
            "timestamp": "Timestamp", "date": "Date", "register_no": "Register #", "gp_no": "Gate Pass #",
            "party": "Party", "vehicle": "Vehicle Number", "detail": "Detail", "meters": "Meters",
            "pieces": "Pieces", "qty": "Quantity", "time": "Time", "erp_no": "ERP #"},
        "lookback_days": 14,                      # compare entries / ERP passes within this many days of the as-of date
        "gp_match_days": 3,                        # match by Gate-Pass # + direction within this many days (gp_no repeats by year)
        "vehicle_match_days": 2,                   # match by vehicle plate + direction within this many days (strongest key)
        "party_match_days": 1,                    # match by party (+ vehicle tie-break) within this many days
        "party_fuzzy": 0.7,                        # party names match at or above this stripped similarity (0..1)
        "party_mismatch_below": 0.5,               # flag a party MISMATCH only when the stripped similarity is below this
        "party_strip": ["M/S", "MS", "TRADERS", "TRADER", "TRADE", "TRADING", "AGENCY", "STORE", "STORES", "CO",
                        "COMPANY", "AND", "SONS", "BROTHERS", "INDUSTRIES", "INDUSTRY", "PVT", "PRIVATE", "LTD",
                        "LIMITED", "CHEMICAL", "CHEMICALS", "DYES", "MILLS", "ENTERPRISES", "CORPORATION", "FSD",
                        "SIZING", "WEAVING", "DYING", "DYEING", "FABRIC", "FABRICS"],
        "consignee_fields": ["deliver_to", "consignee", "ship_to"],   # ERP columns to also match the register party against
        "party_aliases": {},                       # transliteration pairs (UPPER), e.g. { "DHAKA" = "DACCA" }
        "generic_parties": [],                      # ERP cash/generic accounts that never party-mismatch, e.g.
                                                    # [ "PURCHASE ON CASH", "TOTAL PARCO CREDIT CARD" ]
        "qty_tol_pct": 2.0,                        # a matched pair's qty / meters is "off" beyond this %
        "stale_days": 3,                           # register not updated for this many days -> show ONE banner, stop flagging
        "erp_types": [],                           # ERP gate-pass type substrings that physically cross the gate; empty = all
        "gp_key_outward_only": True,               # the inward Gate Pass # is the SUPPLIER's challan, not the ERP no -> match gp only OUT
        "poll_seconds": 900},                      # how often the live tick re-reads the sheet
    "cost": {"heads": {},                         # map a ledger account_group/head -> a cost bucket (store/payroll/power/sizing/other)
             "closed_requires": ["store", "payroll"]},   # a month is "closed" (month-end entries posted) when these buckets are all > 0
    "monitor": {                                  # loom-monitor (scoreboard) efficiency
        "exclude_looms": [],                      # loom numbers to leave out of shed/mill scoreboard eff (idle/retired looms)
        "auto_exclude_idle": True,                # also drop looms with 0 production AND stopped the whole shift from the LIVE tile
        "long_stop_minutes": 120,                 # 0.25.6 item 6: push a loom stopped at least this long (an in-progress
                                                  # stop counts to 'now'); 0 turns the alert off. Needs loom_stops data.
        "long_stop_lookback_days": 2,             # only consider stops within this many days, so old data is not re-alerted
        "long_stop_fresh_minutes": 40,            # an in-progress (open) stop is trusted only if the scoreboard copy is
                                                  # this fresh; stale -> push nothing (the 'not updating' alert covers it)
        "long_stop_merge_minutes": 2,             # merge stop rows within this many minutes into ONE stop episode
        "long_stop_summary_over": 3,              # more than this many looms in one tick -> a single summary push
        "long_stop_daily_cap": 10},               # never send more than this many long-stop pushes in a day
    "approvals": {                                # 0.25 Approvals: sign ERP gate-pass / doc PDFs and file them on the owner's Drive
        "enabled": False,                         # OFF until a mill turns it on
        "start_date": "",                         # go-live date: docs on/after this are the live queue
        "backfill_from": "",                      # backfill only unsigned docs dated from here up to start_date; anything
        #                                           older is ignored (so the whole ERP history is not dragged in)
        "reminder_minutes": 30,                   # push a reminder if an URGENT (outward) doc is still unsigned this long after Final
        "undo_seconds": 10,                       # grace window after Approve before anything irreversible runs (Drive/push); owner can Undo
        "fetch_timeout": 90,                      # seconds to wait for the ERP Reports server per fetch (it can be briefly busy)
        "rwservlet_base": "",                     # the ERP Oracle Reports URL, e.g. http://OWNER-PC:7001/reports/rwservlet (read-only)
        "signer_name": "Azam Puri",               # name printed in the stamp caption ("<signer>  |  dd/mm/yyyy hh:mm AM/PM")
        "signature_file": "",                     # local path to the owner's signature PNG, stamped on approval. NEVER in the repo;
        #                                           placed at install. Works with a transparent (alpha) PNG; near-white is treated
        #                                           as transparent so a white-background scan also stamps cleanly.
        "drive_scope": "drive",                   # owner's choice: "drive" (write into his EXISTING Approved/<type> folders) or
        #                                           "drive.file" (Smart Layer owns the Approved tree). Owner uses full "drive".
        "owner_client_secrets": "",               # the owner's Google OAuth client secrets JSON (installed-app), for the Drive upload
        "owner_token_file": "approvals_owner.token",  # the owner's Drive OAuth refresh token, sealed to this machine (secret.py / DPAPI)
        "approved_folder": "Approved",            # name of the owner's Drive root the signed PDFs file under, per doc type
        "approved_folder_id": "",                 # the owner's existing "Approved" folder Drive id (set per mill at install);
        #                                           each type's own subfolder is found BY NAME under it (drive_folder in the mapping)
        "test_folder_id": "",                     # SAFETY: while set, signed PDFs file here instead of approved_folder_id, so a
        #                                           build can be validated end-to-end before the owner's real folders are touched
        "verify_base_url": "",                    # public Apps Script /exec URL for the QR verify page; empty = JSON-in-QR
        "verification_sheet_id": "",              # the owner's private "Verification Log" Google Sheet id (set at install)
        "archive_folder": "Archive",              # replaced copies move to "Archive/<same subfolder name>" under Approved
        "file_prefix": "SL",                      # signed-file name prefix: "<prefix>(<approval id>) - SIGNED - <code>-<yyyymmdd>.pdf"
        "share_viewers": [],                      # emails to add as Viewer on folders WE create in the approvals tree
        #                                           (config only - never in code/repo); files inherit, existing folders untouched
        "live_types": [],                         # doc types switched on now (gate passes first); empty = every configured type
        "monthly_pack": True,                     # auto-build a per-month merged PDF per doc type
        "snapshot_round": 3,                      # decimals numbers are rounded to when hashing the ERP snapshot (stable re-sign compare)
        # 0.25.7 coverage check: a daily morning line "ERP documents not in any approval type: N", so a new document
        # KIND entered in the ERP is never silently missed. Which ERP tables a doc type covers lives per-type in the
        # mapping ([approvals.doctypes.<TYPE>].source_tables = ["TM", ...]); any erp_doc_headers table outside that set
        # (and not in ignore_tables) is counted here. ignore_tables = ERP doc tables handled OUTSIDE approvals on
        # purpose (or masters that slip into erp_doc_headers), so they do not raise the count. Mill-specific lists stay
        # in the mapping/ignore config, never in code.
        "coverage_check": True,                   # set False to drop the morning coverage line
        "coverage_ignore_tables": [],             # ERP tables to never count as "uncovered" (handled elsewhere / not a doc)
        # The per-doc-type REGISTRY (list SQL, Oracle Reports .rep + param map, the role that may send it, urgent flag and
        # the stamp position) is mill/ERP-specific and lives in the MAPPING under [approvals.doctypes.<TYPE>] - never in code.
    },
    "monthly_check": {                            # 0.24: month-end closing check per loom, ERP month-sum vs scoreboard
        "enabled": True,                          # needs loom_monitor; turn off at a mill with no scoreboard
        "day": 4,                                 # run from this day of the month, for the PREVIOUS month (ERP complete by then)
        "tol_pct": 2.0,                           # flag when ERP is BELOW scoreboard by more than this % (owner's rule)
        "over_pct": 10.0},                        # INFO (report only) when ERP is ABOVE scoreboard by more than this % (sensor under-count)
    "weft_check": {                               # 0.24: weft yarn issued to looms vs the scoreboard's plan, at three counts
        "enabled": True,                          # needs loom_styles + loom_monitor; no-ops without them
        "start_date": "",                         # only raise findings on/after this date (ISO); history before it is context only
        "window_days": 7,                         # rolling window compared each day
        "hank_yards": 840,                        # the mill's weft hank: 840 = textile standard; Dost weighs on 800
                                                  # (~5% heavier - builds in weft crimp + waste). Drives all weft kg;
                                                  # keep equal to [closing].divisor (Set-Yield hank). See textile/yarn.py
        "min_excess_kg": 45.36,                   # ignore an excess smaller than this (1 bag)
        "bag_kg": 45.36,                          # weight of one bag, for showing kg as bags + cones
        "yarn_alias": {},                         # map a booked yarn code to its real one, e.g. { "18" = "6" }
        "families": {},                           # group weft yarn codes into families, e.g. mehak = ["6","18"], pc118 = ["109","125"]
        # the plan is shown at THREE counts; the FACTORY count is the issue limit the ACTION uses (tighter than the
        # contract margin, to leave room for rejection). Maps keyed by the ERP weft count (or family name).
        "actual_counts": {},                      # the yarn's real count, e.g. { "52" = 54 } (52/1 CTN is really 54)
        "factory_counts": {},                     # the mill's own issue limit, e.g. { "54" = 53, "34" = 33.5 }
        "contract_margin_override": {},           # per-contract margin count (doubled yarn), e.g. { "67" = 18 }
        "cones_per_bag": {}},                     # cones per bag per count/family, e.g. { "54" = 40, "34" = 24 } (for bags+cones)
    "stock_count": {                              # 0.24: physical stock count (fabric + yarn) vs the ERP's system stock
        "enabled": True,
        "tol_pct": 1.0,                           # flag a variance above this % (of the system figure) once approved
        "accountant_users": [],                   # basic-auth logins that may create / submit counts (role = accountant)
        "bag_kg": 45.36,                          # a bag's weight, for converting bags + loose cones to kg
        "cones_per_bag": {}},                     # fallback cones-per-bag per yarn count for bags+loose cones -> kg
    "prodcheck": {                                # 0.24.2 ERP production check: ERP-vs-scoreboard thresholds (used when
                                                  # folding is off, the roll is before [folding].start_date, or no form yet)
        "tol_pct": 5.0,                           # within +/- this % of the scoreboard = OK
        "below_pct": 15.0,                        # flag ONLY if ERP is below the scoreboard by more than this % on a roll ...
        "below_m": 100.0,                         # ... AND by more than this many metres ...
        "combined_pct": 15.0,                     # ... AND still below by more than this % combined with EACH neighbour
                                                  # (previous and next roll - the ERP month-end roll books ~a day ahead)
        "above_pct": 15.0,                        # ERP above the scoreboard by more than this % = info only (never a flag)
        "month_end_cut_next_day": False},         # a roll dated the LAST day of a month is physically cut on the 1st: when
                                                  # true, its scoreboard window (and the next roll's) shifts to that 1st
    "sensor": {                                   # loom sensor duplicate-timings (sensor-swap) check - needs loom_stops
        "tol_seconds": 2,                         # two looms "twin" if they stop AND restart within this many seconds
        "gap_minutes": 20,                        # twin stops of one pair no more than this apart are one episode
        "min_twins": 5,                           # an episode needs this many twin stops to be confirmed
        "min_share": 0.60,                        # ... and the twins must be this share of the smaller loom's stops
        "max_simultaneous": 3,                    # stops hitting more looms than this at once = shed-wide event, skipped
        "open_stop_seconds": 5,                   # a restart within this of the latest restart = still-open stop, skipped
        "stale_hours": 2,                         # push once if the monitor's newest stop is older than this (gone blind)
        "sheds": {},                              # optional floor layout: [sensor.sheds.1] columns = [[even looms],[odd]]
        "layout": {},                             # optional explicit layout: "<loom>" = [shed, column, row]
    },
    "audit": {
        "large_payment": 500000,          # payments at or above this are listed (WATCH)
        "duplicate_payment_min": 5000,    # same party + same amount within 3 days
        "backdate_min_days": 7,           # never flag a voucher keyed sooner than this
        "rate_jump_ratio": 1.5,           # purchase rate vs last purchase of the same item
        "cheaper_elsewhere_ratio": 1.25,  # vs cheapest other supplier in the last 12 months
        "cheaper_elsewhere_min_extra": 1000,
        "repeat_issue_days": 2,           # same single part to the same machine again
        "rejection_pct": 15,
        "rejection_min_meters": 200,
        "idle_loom_min_days": 5,
        "loom_silent_days": 10,           # a loom silent this many days is an urgent (send-once) phone alert
        "quality_change_days": 2,         # after a new beam / quality, allow this long to mount it ...
        "entry_lag_days": 4,              # ... plus this long to key the first production, before an idle-loom alert
        "quality_change_erp_grace_days": 3,   # scoreboard shows a new quality but the ERP has not recorded the new
                                              # beam/contract/production after this many days -> ACTION (alert C)
        "stoppage_efficiency_floor_pct": 30,  # a day below this monitor efficiency is a stoppage / beam-change /
                                              # knotting day - left out of the loom's running-days average
        "trial_balance_tolerance": 10,    # rounding differences below this are not an error
        "dismiss": [],                    # [{match = "regex", why = "normal practice ..."}]
    },
    "edits": {                            # ERP edit history / Edits tab (item 31) - needs the optional change-history entities
        "push_older_than_days": 2,        # phone-push every DELETE, and any EDIT of an entry older than this many days
        "old_edit_days": 2,               # highlight edits of entries older than this many days in the Edits tab
        "pair_minutes": 5,                # "deleted then re-entered" hint: a delete + insert of the same line within this
        "amount_keywords": [],            # EXTRA column-name fragments to treat as money/qty/rate/account (per-ERP names)
        "table_names": {},                # friendly area names per ERP table, e.g. TM = "Voucher" (else a generic label)
        "generic_users": ["DOSTEX"],      # ERP logins that are really the DB owner, not a person - fall back to PC/host
        "system_modules": ["UPDATE_AVG_RATE"],   # ERP routines (by Oracle MODULE): grouped as one line, never pushed
        "system_columns": ["AVG_RATE"],   # an update whose ONLY changed column(s) are these is an ERP routine too
        "weblogic_access_log": "",        # optional: path/glob to the WebLogic access log, to attribute the real PC
        "log_match_window_seconds": 180,  # match an edit to the nearest access-log request within +/- this many seconds
        "ip_names": {},                   # optional: IP -> friendly PC name (e.g. "192.168.18.177" = "STORE-PC")
        "server_hosts": ["DESKTOP-KUMU41H", "127.0.0.1", "localhost"],   # PCs that really mean "the Forms server"
    },
    "weaving": {
        # How the ERP's production grades relate to total meters, for the contract report. "auto" works it out per
        # contract (Total = A + Rejection means Rejection already includes B/2nd quality, e.g. Dost's B + C + CP);
        # set true/false to force it. grade_labels renames the columns if a mill uses other names.
        "rejection_includes_second": "auto",
        "grade_labels": {},               # e.g. {a = "First", b = "Second", reject = "Rejection"}
        # Scoreboard-vs-ERP weft check (item J): weft used (kg) = picks x reed width (m) x (1 + waste) / (count x m/kg).
        "weft_waste_pct": 3.0,            # crimp + wastage added to the woven weft length (%)
        "weft_tolerance_pct": 5.0,        # flag a contract whose scoreboard vs ERP weft differ by more than this (%)
        # metres-per-kg now follows the mill's weft hank, [weft_check].hank_yards (840 standard, Dost 800). Set an
        # explicit ne_m_per_kg here (or in [weft_check]) ONLY for a denier/tex mill that does not use the Ne hank.
        "weft_active_days": 60,           # the weft check lists contracts with scoreboard data in this many days first
        "max_reed_width_in": 150,         # weft check: cap panels so width_in x panels <= this (a stale 3-panel count
                                          # on a 118" loom is physically impossible); panels = floor(max / width_in)
        "weft_ply_markers": ["DOUB", "DBL", "PLY"],   # yarn-name text that means 2-ply (effective count = count / plies)
        "weft_ply_max_single": 6,         # in a "a/b" count, a side at or below this is read as the ply, not the count
        "weft_carry_max_days": 21,        # a loom reading with no ERP production is carried to its last ERP contract only
                                          # this many days back; a bigger gap means the loom has moved on (ERP rolls are
                                          # cut every few days), so the stale contract is NOT credited the weft
    },
    "weft_stock": {                       # 0.25.6 item 11: weft LIVE STOCK per count - see smart_layer/textile/weft_stock.py
        "enabled": False,                 # OFF until a mill fills in the opening counts
        "opening_date": "",               # the physical-count date the opening_kg are as of, e.g. "2026-11-30"
        "opening_kg": {},                 # opening loose-weft kg per count label, e.g. { "52/1 CTN" = 1840.0, "34/1 PC" = 520 }
        "opening_floor_kg": {},           # weft already ON THE LOOMS at the opening date, per count (not in the godown
                                          # opening); added to both the pool and the floor so the floor is not falsely
                                          # negative and the godown is unchanged, e.g. { "52/1 CTN" = 300 }
        "waste_pct": 5.0,                 # weft waste/crimp added to the woven consumption (the owner's sheet uses 1.05)
        "ne_m_per_kg": 1693.3,            # metres of 1-Ne yarn per kg for the consumption (the owner's sheet constant)
        "summary_weekday": 0,             # weekday (0=Mon) to put the weft-stock net gain/loss in the morning summary
        "alert_pct": 2.0,                 # Needs Attention when |diff| is beyond this % of the count's period consumption
        "alert_kg": 50.0,                 # ... AND beyond this many kg (both must be exceeded); also any negative godown
        "count_alias": {},                # map a movement/contract count label to the stock's label, e.g. { "52/1 COTTON" = "52/1 CTN" }
        "code_alias": {},                 # map a contract's SPEC weft yarn code to the ISSUED code, e.g. { "18" = "6" }
                                          # (contract 70/77 is specced on code 18 '54/1 CTN' but the mill issues code 6 '52/1 CTN')
        "receipt_types": ["party_receipt", "from_sizer"],      # yarn_movements adding to the pool (besides the opening)
        "out_types": ["party_return", "sale", "to_sizer"]},    # yarn_movements removing from the pool
    "gate_app": {                         # 0.25.6 item 20: the gate screens inside Smart Layer (replaces the Apps Script app)
        "enabled": True,
        "lang": "ur",                     # default UI language: 'ur' (Urdu) or 'en'; a per-device toggle overrides it
        "labels": {},                     # optional per-mill wording override, e.g. [gate_app.labels.ur] key = "متن";
                                          # keys match the screen's label table (m_gate, dir_in, register, hint_io, …)
        "photos_root": "Gate Pass Photos",   # the Drive folder (under the owner's Drive) new gate photos are saved into
        "pdf_root": "Daily Summary Reports",  # the Drive folder the daily-summary PDFs are saved into
        "photo_roles": ["slip", "vehicle", "driverId", "item", "other"],   # inward/outward photo roles
        "store_photo_roles": ["oldItem", "slip", "newItem"],               # store-replacement photo roles
        "read_slips": False,              # OFF (owner: in/out is photos-only, matched to the ERP by register #); the
                                          # Gemini slip-read engine is kept dormant and can be switched on per mill
        "read_queue_limit": 20,           # at most this many waiting slip photos read per sync tick (when read_slips on)
        "cutover_date": "",               # the day the gate starts using this screen; blank = the "ERP passes with no
                                          # photos" gap list (b) is OFF (don't flag passes from before the gate app)
        "match_days": 3,                  # link an entry to an ERP gate pass within this many days of its date
        "gap_hours": 24,                  # an unlinked entry older than this = "photos with no ERP gate pass"
        # item 20 Stage B: attendance is register-page PHOTOS only (no typed times / duty rules in this bundle).
        "attendance_pages": ["General", "Day", "Night"],   # the register pages photographed each day
        "attendance_photos_root": "Attendance Photos",     # Drive folder the register-page photos are saved into (private)
        "attendance_pack_root": "Attendance Registers",    # Drive folder the half-month packs are saved into (private)
        "attendance_missing_hours": 36,                    # flag a date/page with no photo this many hours after the day
        # Stage C: meter/solar daily readings (two a day, keyed by reading time). Fields and times are mill-set.
        "meter_solar_fields": ["Off Peak 1", "Off Peak 2", "Peak", "WAPDA Out", "Solar 1", "Solar 2", "Solar 3",
                               "Solar 4", "Diesel Stock"],
        "meter_solar_times": ["Morning", "Evening"],       # reading-time options (key = date + reading time)
        "yarn_type_alias": {},                             # typed Yarn Type -> weft-stock count label (for the >2% gap); mill-set
        "yarn_type_canon": [],                             # canonical yarn-type dropdown (blank = free text); mill-set
        "beam_qualities": [],                              # canonical beam-stock quality dropdown (blank = free text); mill-set
        "daily_pdf_root": "Daily Summary Reports",         # Drive folder the daily-summary PDFs are saved into (private)
        "daily_pdf_lookback_days": 3,                      # rebuild a day's PDF (if its content changed) this far back
        "migrate_sheet_id": "",                            # the old "Factory Entry Log" sheet id for the one-time import; mill-set
        # the following duty-rule settings are kept but OFF in this bundle (the owner dropped time-read / late-overtime)
        "attendance_groups": {},          # designation -> group (general / production); mill-specific, else defaults
        "duty_hours_12": ["SG", "SECURITY GUARD", "GUARD", "CHOWKIDAR"],    # designations on the 12h-with-2h-rest rule
        "general_report_time": "08:00", "general_end_time": "16:00", "general_rest_hours": 1.0},
    "search": {"enabled": True},          # 0.25.6 item 7: Spotlight search across documents + entities (read-only)
    "loading": {                          # 0.25.6 item 14: the digital loading voucher (packing slip). Stored in OUR
                                          # store only; reconciled read-only against the ERP fabric outward passes.
        "enabled": True,
        "slip_name": "",                  # header on the packing slip (blank = the [company] name), e.g. "W.S WEAVING"
        "weighed_qualities": [],          # qualities that carry a weight column, e.g. [ "76x66 31x34 PC 118\"" ]
        "metres_tol_pct": 0.5,            # a link-group's metres must tally within this % of the ERP OGP metres
        "weight_tol_pct": 5.0,            # a thaan's kg/m beyond this % of the quality's running average is flagged
        "link_days": 2,                   # auto-suggest an OGP link within this many days of the voucher (same party+quality)
        "no_ogp_hours": 24,               # "no ERP OGP yet" once a voucher is this many hours old with nothing linked
        "duplicate_days": 3},             # warn on an identical thaan list for the same party within this many days
    "yarn_limits": {                      # 0.25.6 item 13: yarn-issue limits per contract (ALERT ONLY, never blocking)
        "enabled": True,                  # reads only canonical tables; degrades gracefully when weights are missing
        "waste_pct": 5.0,                 # allowed kg = CONT_QTY(m) x weight(lb/m) x 0.4536 x (1 + waste)
        "warn_pct": 90.0,                 # alert at this % of the allowed, and again at 100% (warp and weft separately)
        "lb_to_kg": 0.4536,               # the contract weights are POUNDS per metre
        "active_days": 60,                # a contract is "running" if it had an issue / production within this many days
        "warp_weight_field": "warp_weight_lb_m",   # contracts column with the ERP warp weight (lb/m). When absent/0 a
        "weft_weight_field": "weft_weight_lb_m",   # weight is computed from the construction for the ESTIMATE only; the
                                                   # %-limit is checked ONLY on an ERP-stated weight (else "not checked")
        "qty_field": "ordered_meters"},   # contracts column with the contracted metres (CONT_QTY)
    "contract_report": {                  # the party-first contract report - see smart_layer/textile/contract_report.py
        # A fabric OGP whose party_code differs from the contract's party_code is "to another party" (rejection sale
        # or fabric sold/moved elsewhere): listed on its own tab and kept out of the contract summary and balance.
        # These let a mill pin specific account codes either way when the party_code test alone is not enough.
        "other_party_codes": [],          # account codes ALWAYS treated as another party (e.g. a rejection buyer)
        "same_party_codes": [],           # account codes ALWAYS treated as the contract party (a dyer/godown account)
    },
    "closing": {},                        # the mill's closing method - see smart_layer/textile/method.py
    "pilferage": {},                      # thresholds - see smart_layer/textile/pilferage.py
    "beams": {},                          # see smart_layer/textile/beams.py
    "reconcile": {},                      # see smart_layer/reports/reconcile.py
    "licence": {},                        # file = "license.key" (next to config.toml)
    "sources": {},                        # extra databases, e.g. [sources.scoreboard] for a loom monitoring system
    "serve": {"host": "127.0.0.1", "port": 8080,
              # 0.25.4 per-login credentials: each dashboard login is a [logins.<name>] entry (role + salted hash,
              # written by `set-login`). While [logins] is empty the single shared `password` below still works
              # (so an update locks no one out); once ANY login exists the shared password is disabled and every
              # request must match a [logins] entry. owner_user names the full (owner) login for setup messages.
              "owner_user": "owner",
              "login_max_per_window": 10,          # block an IP after this many failed logins within the window
              "login_window_min": 10,              # ... measured over this many minutes
              "session_hours": 12},                # a dashboard login's idle timeout (cookie session); refreshed on use
    "logins": {},                                  # {name: {role = "full|accountant|production|floor", password = "<hash>"}}
    "dashboard": {"animations": True,         # Overview "what changed" animations on each auto-refresh
                  "show_amounts": True,        # show money amounts (turn off for a shared office screen)
                  "refresh_seconds": 300,      # auto-refresh the dashboard this often (aligned to the live sync)
                  "sound": False,              # play a sound on changes (off by default)
                  "colour_scheme": "teal"},    # default colour scheme (the Overview picker overrides per browser)
    "ask": {"model": "claude-opus-5-5", "effort": "high", "max_rows": 200, "max_steps": 12,
            "query_timeout_sec": 8,                       # abort any single SQL that runs longer than this
            "deny_functions": ["randomblob", "zeroblob"]},  # functions that can allocate huge blobs / hang the query
}

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def read_text_any(path):
    """Text of a file saved by any Windows tool: UTF-8 with or without BOM, or UTF-16 (PowerShell's default)."""
    raw = Path(path).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def _load_dotenv(path):
    if not path.exists():
        return
    for line in read_text_any(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v.startswith("DPAPI:"):          # a secret sealed to this machine (see smart_layer/secret.py)
                from .secret import open_secret
                try:
                    v = open_secret(v)
                except OSError as e:
                    raise SystemExit(f"{k.strip()}: {e}  Re-run setup on this server to enter it again.")
            os.environ.setdefault(k.strip(), v)


def _expand(value):
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


# --- editable closing counts (saved from the dashboard, kept in a side file so the hand-written config.toml,
#     with all its comments, is never rewritten) -------------------------------------------------------------
# The side file holds two levels:
#   [yarns."<code>"]                     a yarn's default warp/weft count, for every party
#   [parties."<name>".yarns."<code>"]    a count for one party + yarn, which wins over the default for that party
# Each entry also carries the audit fields changed / by / name (ignored when merging - only the counts are read).
COUNTS_SIDECAR = "closing_counts.local.toml"
_COUNT_KEYS = ("warp_closing_count", "weft_closing_count")
_AUDIT_KEYS = ("changed", "by", "name")


class SidecarError(ValueError):
    """The closing-counts side file is present but cannot be parsed - we refuse to overwrite it and lose data."""


def _toml_str(s):
    """A TOML basic string (double-quoted, properly escaped). JSON string syntax is a valid subset, so json.dumps
    gives us correct escaping for quotes, backslashes and control characters."""
    import json as _json
    return _json.dumps(str(s))


def _only_counts(entry):
    return {k: entry[k] for k in _COUNT_KEYS if k in entry and isinstance(entry.get(k), (int, float))}


def merge_closing_counts(data, extra):
    """Fold the side file into config [closing]: [yarns] become defaults in [closing.yarns]; each
    [parties."<name>".yarns] becomes a party override (appended after config's own, so the edited value wins).
    Only the two count keys are taken. Party names are matched literally (re.escape), not as a regex."""
    closing = data.setdefault("closing", {})
    yarns = closing.setdefault("yarns", {})
    for code, vals in (extra.get("yarns") or {}).items():
        if isinstance(vals, dict):
            yarns.setdefault(str(code), {}).update(_only_counts(vals))
    parties = closing.setdefault("parties", [])
    for name, pv in (extra.get("parties") or {}).items():
        pyarns = (pv or {}).get("yarns") or {}
        clean = {str(c): _only_counts(v) for c, v in pyarns.items() if isinstance(v, dict) and _only_counts(v)}
        if not clean:
            continue
        match = "^" + re.escape(str(name)) + "$"      # the FULL party name, not a substring (anchored, case-insensitive)
        entry = next((p for p in parties if p.get("_sidecar") and p.get("match") == match), None)
        if entry is None:
            entry = {"match": match, "yarns": {}, "_sidecar": True}
            parties.append(entry)
        for code, vals in clean.items():
            entry["yarns"].setdefault(code, {}).update(vals)


def read_closing_sidecar(config_dir):
    """Parse the side file. Returns {} when absent; raises SidecarError when present but broken (so a caller can
    warn and refuse to overwrite it rather than silently wiping saved counts)."""
    side = Path(config_dir) / COUNTS_SIDECAR
    if not side.exists():
        return {}
    try:
        return tomllib.loads(read_text_any(side))
    except tomllib.TOMLDecodeError as e:
        raise SidecarError(f"{COUNTS_SIDECAR} is not valid ({e}); fix or delete it") from None


def _fmt_count(v):
    f = float(v)
    return str(int(f)) if f == int(f) else repr(f)


def _apply_edits(bucket, counts, who, when, current):
    """Set the changed counts on one level's {code: entry} bucket. A value equal to the current effective value is
    NOT written (so an unchanged row never freezes config.toml). Returns the list of codes actually changed."""
    saved = []
    for code, vals in (counts or {}).items():
        code, vals = str(code), (vals or {})
        entry = dict(bucket.get(code, {}))
        touched = False
        for k in _COUNT_KEYS:
            raw = vals.get(k)
            if raw in (None, "", "-"):
                continue
            try:
                num = float(raw)
            except (TypeError, ValueError):
                continue
            if not 0 < num <= 500:                    # a closing count is a yarn count; outside this is a typo
                continue
            cur = (current or {}).get(code, {}).get(k)
            if cur is not None and float(cur) == num:
                continue                              # same as the effective config value - nothing to save
            if entry.get(k) != num:
                touched = True
            entry[k] = num
        if touched:
            entry["changed"] = when
            if who:
                entry["by"] = who
            if vals.get("yarn_name"):
                entry["name"] = str(vals["yarn_name"])[:40]
            bucket[code] = entry
            saved.append(code)
    return saved


def _write_entry(lines, header, entry):
    lines.append(header)
    for k in _COUNT_KEYS:
        if k in entry:
            lines.append(f"{k} = {_fmt_count(entry[k])}")
    for k in _AUDIT_KEYS:
        if entry.get(k):
            lines.append(f"{k} = {_toml_str(entry[k])}")
    lines.append("")


def save_closing_counts(config_dir, counts, who="", party="", scope="yarn", clear=(), current=None, when=None):
    """Save edited closing counts to the side file next to config.toml, with the date and who changed them.
    scope "yarn" writes [yarns] defaults; scope "party" writes [parties."<party>".yarns] for the named party.
    `clear` removes party counts (scope "party") so they fall back to the yarn default. Only changed rows are
    written; config.toml is never touched. Returns {ok, saved, cleared, scope, party, file, when, who} or, when the
    side file is present but unreadable, {ok: False, error} without overwriting it."""
    from datetime import date as _date
    when = when or _date.today().isoformat()
    side = Path(config_dir) / COUNTS_SIDECAR
    try:
        existing = read_closing_sidecar(config_dir)
    except SidecarError as e:
        return {"ok": False, "error": str(e)}         # do NOT overwrite a file we could not read - preserve the data
    yarns = {str(c): dict(v) for c, v in (existing.get("yarns") or {}).items() if isinstance(v, dict)}
    parties = {}
    for pname, pv in (existing.get("parties") or {}).items():
        py = {str(c): dict(v) for c, v in ((pv or {}).get("yarns") or {}).items() if isinstance(v, dict)}
        if py:
            parties[str(pname)] = {"yarns": py}
    saved, cleared = [], []
    if scope == "party":
        if not str(party).strip():
            return {"ok": False, "error": "no party selected for a party-specific save"}
        bucket = parties.setdefault(str(party), {"yarns": {}})["yarns"]
        saved = _apply_edits(bucket, counts, who, when, current)
        for code in (clear or []):
            if str(code) in bucket:
                del bucket[str(code)]
                cleared.append(str(code))
        if not bucket:
            parties.pop(str(party), None)
    else:
        saved = _apply_edits(yarns, counts, who, when, current)
    lines = ["# Closing counts saved from the Smart Layer dashboard. Safe to read, edit or delete.",
             "# [yarns.\"<code>\"]  sets a yarn's default warp/weft count for every party.",
             "# [parties.\"<name>\".yarns.\"<code>\"]  sets a count for one party + yarn (it wins for that party).", ""]
    for code in sorted(yarns, key=lambda c: (yarns[c].get("name") or c)):
        _write_entry(lines, f'[yarns.{_toml_str(code)}]', yarns[code])
    for pname in sorted(parties):
        for code in sorted(parties[pname]["yarns"]):
            _write_entry(lines, f'[parties.{_toml_str(pname)}.yarns.{_toml_str(code)}]', parties[pname]["yarns"][code])
    side.write_text("\n".join(lines), encoding="utf-8")
    return {"ok": True, "saved": saved, "cleared": cleared, "scope": scope, "party": party,
            "file": side.name, "when": when, "who": who}


class Config:
    def __init__(self, data, base_dir, source_path=None):
        self.data = data
        self.base_dir = Path(base_dir)
        self.source_path = Path(source_path) if source_path else None   # the config.toml this was loaded from

    def __getitem__(self, section):
        return self.data.get(section, {})

    def path(self, value):
        """A path from the config, relative to the config file's folder."""
        p = Path(value)
        return p if p.is_absolute() else self.base_dir / p

    def output_dir(self):
        """Where saved reports (PDF/CSV, the dashboard, the Reports page's files) are written. If [reports]
        output_dir is set, that path is used. Otherwise a writable per-machine default: on Windows
        C:\\ProgramData\\Smart Layer\\output (Program Files is read-only and the tasks run as a normal user or
        SYSTEM), elsewhere 'output' beside config.toml. Pointing output_dir at a synced OneDrive / Drive-for-desktop
        folder is how a mill gets its reports in the cloud - Smart Layer itself stays local-only, no cloud API."""
        value = (self["reports"].get("output_dir") or "").strip()
        if value:
            return self.path(value)
        if os.name == "nt":
            base = os.environ.get("ProgramData", r"C:\ProgramData")
            return Path(base) / "Smart Layer" / "output"
        return self.base_dir / "output"


def load(path="config.toml", expand=True):
    """Load a config. expand=False is for UNTRUSTED configs (e.g. a tenant's uploaded config.toml on the cloud):
    it does NOT read a .env and does NOT fill in ${VARS}, so a tenant file can never pull a value out of the
    server's own environment (which could leak the cloud's API key or other secrets into the mill's dashboard)."""
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found - run  python -m smart_layer setup  (or copy config.example.toml)")
    if expand:
        _load_dotenv(path.parent / ".env")
    try:
        data = tomllib.loads(read_text_any(path))
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"{path.name} has a mistake: {e}. Tip: Windows paths need single quotes, e.g. 'C:\\oracle\\bin'")
    merged = _merge(DEFAULTS, _expand(data) if expand else data)
    try:                                           # closing counts the owner edited in the dashboard, if any
        extra = read_closing_sidecar(path.parent)
        if extra:
            merge_closing_counts(merged, extra)
    except SidecarError as e:                      # present but broken: warn loudly, don't crash, don't lose it
        import sys
        print(f"WARNING: {e}. Edited closing counts are being ignored until it is fixed.", file=sys.stderr)
    return Config(merged, path.parent, source_path=path)
