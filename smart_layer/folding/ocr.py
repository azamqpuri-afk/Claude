"""
Reading a folding-form photo with Gemini into structured JSON.

The prompt is a product default here, but it is fully overridable from [folding].ocr_prompt so a mill can tune it
(e.g. add "there is no loom 10") without touching code; the valid loom numbers are injected from
[folding].valid_looms. Models are tried best-first; a model refused for quota is skipped for a while; a photo is
read once, and only re-read (with a hint appended) when a roll it belongs to fails its sum check.

The google-genai library is imported lazily, so the rest of the app runs with it uninstalled; when it is missing
or no key is set, read_photo returns a clear "not configured" error instead of raising.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta

DEFAULT_PROMPT = (
    "This is a photo of one or more handwritten factory folding/cutting forms from a textile weaving mill. Each form "
    "has header boxes LOOM NUMBER, QUALITY, DATE, CUT TIME (hour : minutes, AM/PM tick boxes), WIDTH (tick boxes "
    "P.S, T.K, R.S and SINGLE SIDE), NP/LP tick boxes, an inspector name; a shift grid; a FRESH / REJECTION / TOTAL "
    "row; a PIECE NO / PIECE LENGTH / GRADE (A/B/C/CP) grid; LAST CUT DATE and LAST CUT TIME boxes; Remarks. IGNORE "
    "every number in the shift grid and in any printed meter ladder: pieces come ONLY from the PIECE LENGTH row, and "
    "a circled grade marks a rejected piece. A single photo often holds SEVERAL forms one below another (usually the "
    "P.S, TK and R.S forms of the same loom). Read EVERY form. Return STRICT JSON {\"forms\":[...]} with one object "
    "per form, top to bottom, no other text. Each object has exactly these keys: "
    "{\"loom_no\": \"the LOOM NO. This mill only has these loom numbers: {VALID}. If the written number matches one, "
    "use it; if it is clearly none of them, transcribe exactly what you see - never force it to the nearest valid "
    "number.\", "
    "\"quality\": \"the QUALITY box, exactly as written, else empty\", "
    "\"cut_date\": \"the DATE box at the top next to LOOM NUMBER (not the shift grid, not LAST CUT DATE), as DD-MM-YY\", "
    "\"cut_time\": \"the cut Time as H:MM then AM or PM; a colon, equals, dash or dot between hour and minutes all "
    "mean a colon; report AM/PM only if ticked, else just H:MM; empty if none\", "
    "\"folding_meters\": \"number only, this form's own folded/piece meters\", "
    "\"box_2d\": \"[ymin,xmin,ymax,xmax] from 0 to 1000 for where this form is on the photo\", "
    "\"written_total\": \"the TOTAL box exactly as written including any dash, e.g. 274-12; empty if blank\", "
    "\"rejection\": \"the REJECTION box exactly as written, e.g. 5-4; empty if none\", "
    "\"written_fresh\": \"the FRESH box exactly as written; empty if blank\", "
    "\"lp_np\": \"LP or NP if written near the loom number, else empty\", "
    "\"side\": \"the ticked WIDTH box: P.S, TK or R.S (exactly one), or empty; if SINGLE SIDE is ticked use empty\", "
    "\"last_cut_date\": \"the LAST CUT DATE box as DD-MM-YY; empty if blank\", "
    "\"last_cut_time\": \"the LAST CUT TIME box as H:MM with AM/PM if ticked; empty if blank\", "
    "\"pieces\": \"an array {\\\"length\\\":..., \\\"grade\\\":..., \\\"circled\\\":true/false, \\\"reject\\\":...} per "
    "ACTUAL piece written in the PIECE LENGTH/GRADE row (count by what is written, not the printed column numbers). "
    "length is EXACTLY as written, digits only, KEEPING the separator between the whole metres and the fraction "
    "digits - that separator is a dash OR a dot and both mean sixteenths (so '25-8' and '25.8' are the same); never "
    "drop a dash ('8-4' is '8-4', not '8'); no separator means whole metres ('37'). No piece is longer than ~450 m, "
    "so a 4-digit value almost always has a dropped dash (2078 -> 207-8). Ignore crossed-out numbers. Empty array if "
    "none.\"} "
    "Read each form on its own, never copying a value between forms. If a field is unreadable use an empty string "
    "(empty array for pieces). Only the JSON, no commentary."
)

SUM_HINT = ("\n\nIMPORTANT - a first reading of this photo did not add up: {hint} Read the PIECE LENGTH rows of those "
            "forms again very carefully.")


def prompt_for(cfg):
    g = cfg["folding"]
    p = (g.get("ocr_prompt") or "").strip() or DEFAULT_PROMPT
    valid = ", ".join(str(x) for x in (g.get("valid_looms") or [])) or "(any)"
    return p.replace("{VALID}", valid)


def _models(cfg, con, override=None):
    """Models best-first, skipping any under a quota / retired cool-down recorded in state. `override` (e.g. the
    stronger reread_models) replaces the default gemini_models list when given and non-empty."""
    g = cfg["folding"]
    want = override if override else (g.get("gemini_models") or [])
    skip = _skips(con)
    now = datetime.now()
    return [m for m in want if not (skip.get(m) and skip[m] > now)]


def _skips(con):
    out = {}
    try:
        row = con.execute("SELECT value FROM state WHERE key = 'folding.model_skips'").fetchone()
        if row and row[0]:
            for m, iso in json.loads(row[0]).items():
                try:
                    out[m] = datetime.fromisoformat(iso)
                except ValueError:
                    pass
    except Exception:
        pass
    return out


def _skip_model(con, cfg, model, hours=None):
    """Cool a model down for `hours` (default model_skip_hours). A per-minute rate limit uses a short cool-down; a
    daily quota or a retired model uses the long one, so a transient RPM cap doesn't sideline a model for 6 hours."""
    if hours is None:
        hours = float(cfg["folding"].get("model_skip_hours", 6) or 6)
    skips = _skips(con)
    skips[model] = datetime.now() + timedelta(hours=float(hours))
    with con:
        con.execute("INSERT INTO state (key, value) VALUES ('folding.model_skips', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (json.dumps({m: d.isoformat() for m, d in skips.items()}),))


def next_model_at(con):
    """The earliest time a cooled-down model frees up again (None if nothing is cooled down)."""
    skips = _skips(con)
    return min(skips.values()) if skips else None


def available(con, cfg):
    """(True, None) when a read can be attempted now, else (False, reason). Lets run() skip polling and reading
    entirely — rather than pulling photos it cannot read and burning the daily cap — when there is no key, the
    library is missing, or every model is under a cool-down."""
    genai, key = _client(cfg)
    if genai is None:
        return False, key                                 # "no Gemini API key ..." / "google-genai is not installed"
    if not _models(cfg, con):
        nxt = next_model_at(con)
        return False, "no Gemini model available (all cooled down)" + (f", next at {nxt:%H:%M}" if nxt else "")
    return True, None


def _client(cfg):
    """(genai module, api key) or (None, reason). Lazy import so the app runs without the library."""
    key = os.environ.get(cfg["folding"].get("gemini_key_env", "GEMINI_API_KEY") or "GEMINI_API_KEY", "")
    if not key:
        return None, "no Gemini API key in the environment"
    try:
        from google import genai  # type: ignore
    except Exception:
        return None, "google-genai is not installed"
    return genai, key


def _parse_json(text):
    """Pull the {\"forms\":[...]} object out of the model's reply (tolerating a code fence)."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", t, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


# Error buckets, checked in this order (first hit wins). Each read failure is one of these — the category decides
# whether the PHOTO is worth retrying later (transient) and, for a model error, how long to cool the model down.
AUTH_WORDS = ("api key not valid", "api_key_invalid", "api_key_not_valid", "invalid api key", "unauthenticated",
              "permission_denied", "permission denied", " 401", "401 ", "403")        # key/permission: transient, surfaced
RATE_WORDS = ("per minute", "perminute", "requests per minute", "rpm", "retrydelay", "retry_delay",
              "retry delay")                                                          # a per-minute cap: SHORT cool-down
QUOTA_WORDS = ("resource_exhausted", "quota", "429", "rate limit", "too many requests")   # daily quota: LONG cool-down
# a retired / renamed / unavailable model: skip it like a quota refusal (don't burn retries on a dead model), LONG cool-down
MODEL_GONE_WORDS = ("404", "not_found", "not found", "no longer available", "is not supported", "not available",
                    "unknown model", "does not exist", "model not found")
# a bad request: a corrupt / unsupported file (a PDF or video dropped in the folder) — NO model will ever read it, so fail it
INVALID_WORDS = ("invalid_argument", "invalid argument", "400", "unsupported", "failed_precondition",
                 "cannot be decoded", "unable to process")
NETWORK_WORDS = ("timeout", "timed out", "deadline_exceeded", "connection", "reset", "broken pipe", "500", "502",
                 "503", "504", "unavailable", "temporarily", "econnreset", "socket", "eof occurred")


def _err_category(msg):
    """Classify a Gemini/transport error. Unknown errors are NOT treated as transient (so a never-seen error cannot be
    retried hourly forever); only the explicit buckets below are retried."""
    low = (msg or "").lower()
    if any(w in low for w in AUTH_WORDS):
        return "auth"
    if any(w in low for w in RATE_WORDS):
        return "rate_limit"                               # per-minute cap -> short cool-down
    if any(w in low for w in QUOTA_WORDS):
        return "quota"                                    # daily quota -> long cool-down
    if any(w in low for w in MODEL_GONE_WORDS):
        return "model"
    if any(w in low for w in INVALID_WORDS):
        return "invalid"                                  # bad file -> genuine failure, do not retry
    if any(w in low for w in NETWORK_WORDS):
        return "network"
    return "unknown"


TRANSIENT_CATS = ("auth", "rate_limit", "quota", "model", "network", "cooldown")

_NO_THINKING = set()                                      # models that rejected a thinking setting: stop sending one


def _thinking_config(cfg, model):
    """A GenerateContentConfig that limits the model's 'thinking' for the OCR call — a thinking model otherwise spends
    tens of seconds reasoning about a plain transcription. Gemini-3.x models take thinking_level ("low"); Gemini-2.5
    models take a numeric thinking_budget. Returns None (plain call) when disabled, when the SDK can't express it, or
    when this model has already refused it."""
    g = cfg["folding"]
    if model in _NO_THINKING:
        return None
    m = str(model).lower()
    try:
        from google.genai import types                    # type: ignore
        if "gemini-3" in m or m.startswith("gemini-3"):
            level = (g.get("thinking_level") or "").strip()
            if not level:
                return None
            return types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level=level))
        tb = g.get("thinking_budget", 0)                  # 2.5 and older: numeric budget
        if tb in (None, ""):
            return None
        return types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_budget=int(tb)))
    except Exception:
        return None


def _generate(client, model, parts, cfg):
    """One generate_content call, applying the thinking setting when set. If the model rejects the THINKING setting
    specifically, retry once WITHOUT it and remember, so a setting a model doesn't support never turns into a read
    failure (worst case: that model reads at full, slower speed). Any other error is raised for normal classification."""
    contents = [{"role": "user", "parts": parts}]
    gc = _thinking_config(cfg, model)
    if gc is None:
        return client.models.generate_content(model=model, contents=contents)
    try:
        return client.models.generate_content(model=model, contents=contents, config=gc)
    except Exception as e:
        low = str(e).lower()
        if "thinking" in low:                             # ONLY a thinking-setting rejection triggers the fallback
            _NO_THINKING.add(model)                       # (a bad-file 400 must stay 'invalid', not disable thinking)
            return client.models.generate_content(model=model, contents=contents)
        raise


def _call(client, model, parts, cfg, timeout_s):
    """Run one _generate with a hard wall-clock timeout, so a single slow call can't blow the tick's time budget. On
    timeout, raise an error that classifies as 'network' (move to the next model). The abandoned call may finish in
    the background; that is acceptable for the few calls a bounded tick makes."""
    import concurrent.futures
    if not timeout_s or timeout_s <= 0:
        return _generate(client, model, parts, cfg)
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        fut = ex.submit(_generate, client, model, parts, cfg)
        try:
            return fut.result(timeout=float(timeout_s))
        except concurrent.futures.TimeoutError:
            raise TimeoutError(f"Gemini call exceeded {timeout_s}s (timed out)")
    finally:
        ex.shutdown(wait=False)


def read_photo(con, cfg, image_bytes, mime="image/jpeg", hint=None, models=None):
    """Read one photo. Returns {"ok": True, "forms": [...], "model": m} or
    {"ok": False, "error": ..., "category": ..., "transient": bool}. `hint` adds the sum-failure re-read instruction;
    `models` overrides the model list (e.g. the stronger reread_models for a sum-check re-read).

    `transient` is True when the photo could NOT be read for an external reason only (every model under quota/retired
    cool-down, a model 404, a timeout, or a network error) and no model ever actually answered — such a photo is worth
    retrying later. It is False when a model DID answer but the form was unreadable (no usable JSON): that is a genuine
    read failure and must not be auto-retried forever. This is the only function that talks to Gemini."""
    genai, key = _client(cfg)
    if genai is None:
        return {"ok": False, "error": key, "category": "config", "transient": False, "called": False, "forms": []}
    use = _models(cfg, con, override=models)
    if not use:                                           # every model cooled down: make NO call (don't burn the cap)
        return {"ok": False, "error": "no model available (all cooled down)", "category": "cooldown",
                "transient": True, "called": False, "forms": []}
    prompt = prompt_for(cfg)
    if hint:
        prompt += SUM_HINT.format(hint=hint)
    retries = int(cfg["folding"].get("max_retries_per_model", 2) or 2)
    rate_min = float(cfg["folding"].get("rate_limit_cooldown_min", 2) or 2)
    timeout_s = float(cfg["folding"].get("call_timeout_s", 90) or 0)
    log_timing = bool(cfg["folding"].get("log_timing", False))
    client = genai.Client(api_key=key)
    parts = [{"text": prompt}, {"inline_data": {"mime_type": mime, "data": image_bytes}}]
    last, category, responded = "no usable reading", "unknown", False
    called, stop = False, False
    for model in use:
        for attempt in range(retries):
            try:
                called = True                             # an actual API request is being made (counts toward the cap)
                t0 = time.monotonic()
                resp = _call(client, model, parts, cfg, timeout_s)
                if log_timing:
                    print(f"[folding] {model} read {time.monotonic() - t0:.1f}s", flush=True)
                data = _parse_json(getattr(resp, "text", None))
                if data and isinstance(data.get("forms"), list):
                    return {"ok": True, "forms": data["forms"], "model": model, "called": True}
                responded = True                          # the model answered; the form itself is unreadable
                last, category = "model returned no usable JSON", "unreadable"
            except Exception as e:
                msg = str(e)
                last = msg[:200]
                category = _err_category(msg)
                if category == "rate_limit":
                    _skip_model(con, cfg, model, hours=rate_min / 60.0)   # per-minute cap: short cool-down
                    break
                if category in ("quota", "model"):
                    _skip_model(con, cfg, model)          # daily quota / retired model: long cool-down, next model
                    break
                if category == "invalid":
                    stop = True                           # a bad file: no other model will read it either
                    break
                if category == "auth":
                    break                                 # key/permission problem: next model will fail the same way
                time.sleep(1.5 * (attempt + 1))           # network / unknown: back off and retry the same model
        if stop:
            break
    transient = (not responded) and category in TRANSIENT_CATS
    return {"ok": False, "error": last, "category": category, "transient": transient, "called": called, "forms": []}
