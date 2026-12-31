"""
0.24 Folding: read the paper folding/cutting forms from photos, assemble them into rolls, and reconcile each roll
against the ERP production entry and the scoreboard. Everything lives only in Smart Layer (never the ERP or the
owner's sheet) and is driven by [folding] config; the whole module is OFF until a mill turns it on.

  intake (drive)  -> read (ocr, Gemini) -> assemble + check (rolls) -> serve (engine) -> owner / folder review

The pure parts (parse, rolls, engine) need no external library; the intake (drive) and reading (ocr) import the
Google libraries lazily and only when the module is enabled, so the app runs normally without them installed.
"""

from . import edits, engine, linking, parse, rolls, run, verify   # noqa: F401  (convenience re-exports; run pulls drive+ocr lazily)

enabled = engine.enabled
refresh = engine.refresh
