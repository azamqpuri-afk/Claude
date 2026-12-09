"""
Shared weft-yarn weight basis (0.24.1).

A weft yarn's weight follows the cotton-count (Ne) hank model:

    1 Ne = 840 yards per lb  (the textile-standard hank)

Many mills weigh weft on a SHORTER hank - Dost uses 800 - which deliberately
builds in about 5% for weft crimp and waste. So the metres of 1-Ne yarn per kg
is driven by the mill's hank length:

    m/kg  = hank_yards / (yards_per_metre x kg_per_lb)
          = hank_yards / (1.0936 x 0.45359237)

and the weft weight of woven fabric is:

    kg/m  = picks_per_inch x width_in / (count x m/kg)
          = picks_per_inch x width_in x 1.0936 x 0.45359237 / (hank_yards x count)

[weft_check].hank_yards (default 840 = the textile hank; a mill that weighs on a
shorter hank sets its own, e.g. Dost 800) is the single knob used by BOTH weft
paths - the weft-issue plan and the scoreboard-vs-ERP weft compare. A mill on a
denier/tex system instead sets an explicit ne_m_per_kg (in [weft_check] or
[weaving]), which overrides the hank model. Keep hank_yards the same as the
Set-Yield hank, [closing].divisor - they are the same number.
"""

YARDS_PER_METRE = 1.0936
KG_PER_LB = 0.45359237
HANK_KG = YARDS_PER_METRE * KG_PER_LB          # 0.496048615...  (yd/m x kg/lb)
DEFAULT_HANK_YARDS = 840                        # the textile-standard hank


def _f(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _section(cfg, name):
    """A config section as a dict, for either a Config object (its __getitem__ returns {} when absent) or a plain
    dict (KeyError when absent). Always returns a dict with a .get."""
    try:
        return cfg[name] or {}
    except (KeyError, TypeError):
        return {}


def weft_m_per_kg(cfg):
    """Metres of 1-Ne weft yarn per kg for this mill.

    Driven by [weft_check].hank_yards (840 = textile hank; Dost 800). An explicit
    ne_m_per_kg in [weft_check] or [weaving] - for a denier/tex mill - wins over the
    hank model. `cfg` is the parsed config (a Config object or a dict of sections)."""
    wc = _section(cfg, "weft_check")
    wv = _section(cfg, "weaving")
    for v in (wc.get("ne_m_per_kg"), wv.get("ne_m_per_kg")):   # explicit override (denier/tex)
        f = _f(v)
        if f:
            return f
    hy = _f(wc.get("hank_yards")) or _f(wv.get("hank_yards")) or DEFAULT_HANK_YARDS
    return hy / HANK_KG
