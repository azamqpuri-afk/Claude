"""
One place for how a date is SHOWN to a user (0.25.4). The owner wants dd/mm/yyyy everywhere on screen, in reports,
in exports and in push messages; times as dd/mm/yyyy HH:MM; file names as dd-mm-yyyy. Dates are still stored and
exchanged as ISO (yyyy-mm-dd) in the database, the API and all internal logic — this module only formats for display.

The JS side mirrors these in a small helper in the dashboard (fmtDMY), so the two never drift.
"""

from datetime import date, datetime

_ISO_DATE = None


def _parts(value):
    """(date, datetime-or-None) for an ISO string / date / datetime, or None when it is not a date we recognise."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date(), value
    if isinstance(value, date):
        return value, None
    s = str(value).strip()
    try:
        if len(s) >= 16 and (s[10] in " T"):
            dt = datetime.fromisoformat(s[:19].replace("T", " ")[:19]) if len(s) >= 19 \
                else datetime.fromisoformat(s[:16].replace("T", " "))
            return dt.date(), dt
        return date.fromisoformat(s[:10]), None
    except ValueError:
        return None


def dmy(value, fallback="—"):
    """dd/mm/yyyy. A blank becomes `fallback`; an unrecognised value is returned unchanged (never crashes a report)."""
    p = _parts(value)
    if p:
        return p[0].strftime("%d/%m/%Y")
    return fallback if value in (None, "") else str(value)


def dmy_time(value, fallback="—"):
    """dd/mm/yyyy HH:MM when a time is present, else dd/mm/yyyy."""
    p = _parts(value)
    if not p:
        return fallback if value in (None, "") else str(value)
    return p[1].strftime("%d/%m/%Y %H:%M") if p[1] else p[0].strftime("%d/%m/%Y")


def dmy_file(value):
    """dd-mm-yyyy for file names ('/' is illegal in a file name); '' when it can't be read."""
    p = _parts(value)
    return p[0].strftime("%d-%m-%Y") if p else ""
