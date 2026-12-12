"""Dates as TaskNotes writes them: `2026-12-03` (all day) or `2026-12-03T15:00` (local time, no zone).

Inside Cerberus a "when" is a `date` (all day) or a naive `datetime` in the default time zone.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

When = date | datetime

_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_DT = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?"
)


def _offset(text: str) -> int:
    if text == "Z":
        return 0
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    return sign * (int(digits[:2]) * 60 + int(digits[2:4]))


def parse_when(value: object, tz: ZoneInfo) -> When | None:
    """Parse a frontmatter value into a date or a naive local datetime. Unknown formats give None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(tz).replace(tzinfo=None)
        return value.replace(microsecond=0)
    if isinstance(value, date):
        return value
    s = str(value).strip().strip("'\"")
    m = _DAY.fullmatch(s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = _DT.fullmatch(s)
    if m:
        dt = datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6] or 0))
        if m[7]:
            from datetime import timezone
            aware = dt.replace(tzinfo=timezone(timedelta(minutes=_offset(m[7]))))
            dt = aware.astimezone(tz).replace(tzinfo=None)
        return dt
    return None


def parse_day(value: object, tz: ZoneInfo) -> date | None:
    w = parse_when(value, tz)
    if w is None:
        return None
    return w.date() if isinstance(w, datetime) else w


def day_of(w: When) -> date:
    return w.date() if isinstance(w, datetime) else w


def is_timed(w: When | None) -> bool:
    return isinstance(w, datetime)


def fmt_when(w: When) -> str:
    """Format the way TaskNotes writes it."""
    if isinstance(w, datetime):
        return w.strftime("%Y-%m-%dT%H:%M")
    return w.isoformat()


def to_view(dt: datetime, tz_from: ZoneInfo, tz_to: ZoneInfo) -> datetime:
    """Convert a naive local datetime from one zone to a naive datetime in another."""
    if tz_from.key == tz_to.key:
        return dt
    return dt.replace(tzinfo=tz_from).astimezone(tz_to).replace(tzinfo=None)


def now_local(now: datetime, tz: ZoneInfo) -> datetime:
    """An aware 'now' as a naive local datetime."""
    if now.tzinfo is None:
        return now
    return now.astimezone(tz).replace(tzinfo=None)


def modified_stamp(now: datetime, tz: ZoneInfo) -> str:
    """dateModified as TaskNotes writes it: 2026-10-20T13:20:23.488+02:00."""
    aware = now if now.tzinfo else now.replace(tzinfo=tz)
    return aware.astimezone(tz).isoformat(timespec="milliseconds")
