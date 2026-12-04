"""
Read a gate-pass slip / bill photo with Gemini into structured JSON (direction, GE/GP number, party, vehicle, and
the item lines with quantities). The prompt is overridable from [gate].ocr_prompt; the Google library is imported
lazily so the app runs without it. Shares the quota cool-down / model-skip approach with the folding reader but keeps
its own [gate] config (models, key, prompt) so the two modules are independent.
"""

import json
import os
import re
import time
from datetime import datetime, timedelta

from ..folding.ocr import _parse_json                    # pure JSON extractor, safe to reuse

DEFAULT_PROMPT = (
    "This is a photo of a factory GATE PASS slip / delivery bill (gate entry or exit) from a textile weaving mill, "
    "often with the guard's stamp. Read it and return STRICT JSON, no other text, with exactly these keys: "
    "{\"direction\": \"'in' if the goods are coming INTO the mill (inward/IGP/received) or 'out' if leaving "
    "(outward/OGP/dispatch); empty if unclear\", "
    "\"ge_no\": \"the gate entry / gate register number (near 'G.E', 'Gate Entry', 'Sr'), digits only; empty if none\", "
    "\"gp_no\": \"the gate pass / document number printed on the slip, digits only; empty if none\", "
    "\"date\": \"the slip date as DD-MM-YY; empty if none\", "
    "\"party\": \"the party / supplier / customer name, exactly as written; empty if none\", "
    "\"vehicle\": \"the vehicle / truck registration number, exactly as written (letters and digits); empty if none\", "
    "\"lines\": \"an array, one object per item row in the slip's item table: "
    "{\\\"item\\\": \\\"the item / yarn / fabric description\\\", \\\"qty\\\": \\\"the quantity number only\\\", "
    "\\\"unit\\\": \\\"the unit (kg, bags, m, pcs, thaan ...)\\\"}. Empty array if there is no item table.\"} "
    "Transcribe exactly what is written; do not calculate. If a field is unreadable use an empty string (empty array "
    "for lines). Only the JSON object."
)


def prompt_for(cfg):
    return (cfg["gate"].get("ocr_prompt") or "").strip() or DEFAULT_PROMPT


def _client(g):
    key = os.environ.get(g.get("gemini_key_env", "GEMINI_API_KEY") or "GEMINI_API_KEY", "")
    if not key:
        return None, "no Gemini API key in the environment"
    try:
        from google import genai  # type: ignore
    except Exception:
        return None, "google-genai is not installed"
    return genai, key


def _skips(con):
    out = {}
    try:
        row = con.execute("SELECT value FROM state WHERE key = 'gate.model_skips'").fetchone()
        if row and row[0]:
            for m, iso in json.loads(row[0]).items():
                try:
                    out[m] = datetime.fromisoformat(iso)
                except ValueError:
                    pass
    except Exception:
        pass
    return out


def _skip_model(con, g, model):
    hrs = float(g.get("model_skip_hours", 6) or 6)
    skips = _skips(con)
    skips[model] = datetime.now() + timedelta(hours=hrs)
    with con:
        con.execute("INSERT INTO state (key, value) VALUES ('gate.model_skips', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (json.dumps({m: d.isoformat() for m, d in skips.items()}),))


def read_slip(con, cfg, image_bytes, mime="image/jpeg"):
    """Read one gate-slip photo. Returns {"ok": True, **fields, "model": m} or {"ok": False, "error": ...}."""
    g = cfg["gate"]
    genai, key = _client(g)
    if genai is None:
        return {"ok": False, "error": key}
    prompt = prompt_for(cfg)
    retries = int(g.get("max_retries_per_model", 2) or 2)
    skip, now = _skips(con), datetime.now()
    models = [m for m in (g.get("gemini_models") or []) if not (skip.get(m) and skip[m] > now)]
    client = genai.Client(api_key=key)
    last = "no model available (all under quota cool-down)"
    for model in models:
        for attempt in range(retries):
            try:
                resp = client.models.generate_content(
                    model=model, contents=[{"role": "user", "parts": [
                        {"text": prompt}, {"inline_data": {"mime_type": mime, "data": image_bytes}}]}])
                data = _parse_json(getattr(resp, "text", None))
                if isinstance(data, dict):
                    data["ok"], data["model"] = True, model
                    return data
                last = "model returned no usable JSON"
            except Exception as e:
                last = str(e)[:200]
                if any(w in last.lower() for w in ("quota", "429", "resource_exhausted", "rate limit")):
                    _skip_model(con, g, model)
                    break
                time.sleep(1.5 * (attempt + 1))
    return {"ok": False, "error": last}
