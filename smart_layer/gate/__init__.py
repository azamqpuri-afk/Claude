"""
0.24 Gate: read the gate-pass slip photos and compare them to the ERP gate pass (party, vehicle, line count,
quantity), matching on direction + GE number (or gp_no + type + date). OFF by default; everything stays in Smart
Layer. Reuses the folding Drive/Gemini approach; the Google libraries load lazily so the app runs without them.
"""

from . import engine, ocr, run        # noqa: F401

enabled = engine.enabled
refresh = engine.refresh
