"""Checking what the model (or an invitation) proposes, in plain code, before it is shown or written.

Everything that came from a mail is outside text: titles and places are cut to plain words —
no Obsidian code ([[ ]], $=, backticks), no HTML, no links, no characters that break file names —
and dates and times must be real dates and times within a sensible range.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..mail.clean import strip_invisible

KINDS = {"event", "task", "change"}
TITLE_MAX = 80
PLACE_MAX = 120
URL = re.compile(r"(https?://|www\.)\S+", re.I)
BAD = re.compile(r"\[\[|\]\]|\$=|`|<[^>]*>|[<>{}\[\]|#^\\]")
ZONE_ALIASES = {
    "UTC": "UTC", "GMT": "Europe/London", "Z": "UTC", "CET": "Europe/Berlin", "CEST": "Europe/Berlin",
    "MEZ": "Europe/Berlin", "MESZ": "Europe/Berlin", "EET": "Europe/Athens", "EEST": "Europe/Athens",
    "BST": "Europe/London", "WET": "Europe/Lisbon", "EST": "America/New_York", "EDT": "America/New_York",
    "CST": "America/Chicago", "CDT": "America/Chicago", "MST": "America/Denver", "MDT": "America/Denver",
    "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "IST": "Asia/Kolkata", "JST": "Asia/Tokyo",
}


def plain(value: str | None, limit: int) -> str:
    text, _ = strip_invisible(str(value or ""))
    text = URL.sub("", text)
    text = BAD.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" -–:;,.")
    return text[:limit].strip()


HASHTAG = re.compile(r"(?<![\w#])#([A-Za-z][\w/-]{0,40})")
NOTHING_FOUND = "The model found no appointment or task in it: fill in the fields."


def placeholder(text: str | None, fallback: str) -> dict:
    """Nothing found in what I sent the bot on purpose: a task without a date, for me to fill in under Incoming.
    Its title is the first line of my words (without #tags), cut at a word; else `fallback`."""
    line = next((x for x in HASHTAG.sub(" ", text or "").splitlines() if plain(x, TITLE_MAX)), "")
    title = plain(line, 1000)
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX].rsplit(" ", 1)[0].rstrip(" -–:;,.") + "…"
    if len(title) < 2:
        title = plain(fallback, TITLE_MAX)
    return {"kind": "task", "title": title[:1].upper() + title[1:], "date": None, "start_time": None,
            "end_time": None, "location": None, "timezone": None, "recurrence": None, "cancelled": False,
            "done": False, "done_time": None, "placeholder": True}


def file_name(title: str) -> str:
    """A safe file name (without .md) from a title."""
    name = re.sub(r'[/\\:*?"<>|#^\[\]]', " ", title)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or "Untitled")[:80]


def parse_date(value: str | None, ref: date) -> str | None:
    if not value:
        return None
    try:
        d = date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None
    if not (ref - timedelta(days=366) <= d <= ref + timedelta(days=2 * 366)):
        return None
    return d.isoformat()


def parse_time(value: str | None) -> str | None:
    if not value:
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", str(value))
    if not m:
        return None
    hh, mm = int(m[1]), int(m[2])
    if hh > 23 or mm > 59:
        return None
    return f"{hh:02d}:{mm:02d}"


def parse_zone(value: str | None) -> str | None:
    if not value:
        return None
    v = str(value).strip()
    if v.upper() in ZONE_ALIASES:
        return ZONE_ALIASES[v.upper()]
    m = re.fullmatch(r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?00)?", v, re.I)
    if m:
        hours = int(m[2])
        if hours == 0:
            return "UTC"
        # Etc/GMT zones have the sign reversed
        return f"Etc/GMT{'-' if m[1] == '+' else '+'}{hours}"
    try:
        ZoneInfo(v)
        return v
    except (ZoneInfoNotFoundError, ValueError):
        return None


def trip_end(day: str | None, start: str | None, end: str | None, zone: str | None,
             end_zone: str | None) -> str | None:
    """The arrival time (local time of end_zone) in the departure's zone, or None if there's nothing to convert."""
    if not (day and start and end and zone and end_zone) or zone == end_zone:
        return None
    try:
        at = datetime.combine(date.fromisoformat(day), time.fromisoformat(end), ZoneInfo(end_zone))
        return at.astimezone(ZoneInfo(zone)).strftime("%H:%M")
    except (ValueError, ZoneInfoNotFoundError):
        return None


def validate_item(raw: dict, ref: date) -> dict | None:
    """A proposal from the model → a checked item, or None if it isn't usable."""
    kind = str(raw.get("type") or raw.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return None
    title = plain(raw.get("title"), TITLE_MAX)
    if len(title) < 2:
        return None
    day = parse_date(raw.get("date"), ref)
    start = parse_time(raw.get("start_time"))
    end = parse_time(raw.get("end_time"))
    zone = parse_zone(raw.get("timezone"))
    if not day:
        start = end = None
    # a trip: the arrival is printed in the arrival place's zone → into the departure's zone (may pass midnight;
    # Add counts the minutes across it)
    arrival = trip_end(day, start, end, zone, parse_zone(raw.get("end_timezone")))
    if arrival is not None:
        end = arrival if arrival != start else None
    elif start and end and time.fromisoformat(end) <= time.fromisoformat(start):
        end = None
    if not start:
        end = None
    done = kind == "task" and raw.get("done_in_chat") is True        # chat-days only; events are never "done"
    return {"kind": kind, "title": title, "date": day, "start_time": start, "end_time": end,
            "location": plain(raw.get("location"), PLACE_MAX) or None, "timezone": zone,
            "recurrence": raw.get("recurrence"), "cancelled": kind == "change" and bool(raw.get("cancelled")),
            "done": done, "done_time": parse_time(raw.get("done_time")) if done else None}
