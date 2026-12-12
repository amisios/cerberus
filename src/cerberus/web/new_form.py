"""The "New" form: one parser for the live preview and for creating the file, so the preview shows exactly
what will be written.

Fields: kind (event | task), title, repeat ("" | DAILY | WEEKLY | MONTHLY | YEARLY), day (date / deadline /
first date), start, end (events only), tz (the zone the times are in; converted to the default zone, as Incoming's
Add does), and for repeats: interval, weekdays (weekly), monthly (day | weekday) with nth + nthday, ends (never | on)
with until. Fields that don't fit the chosen type and repeat are ignored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import cache
from itertools import islice
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from ..config import Settings
from ..incoming.actions import to_default
from ..pipeline.items import parse_time, plain
from ..tasknotes import recurrence
from ..tasknotes.create import (POSITIONS, SOURCE_WEB, TASKS_SUBDIR, WEEKDAYS, NewItem, align_start, parse_people,
                                parse_projects,
                                position_of,
                                recurrence_rule, unique_path)

FREQS = {"DAILY": "Daily", "WEEKLY": "Weekly", "MONTHLY": "Monthly", "YEARLY": "Yearly"}
DAY_NAMES = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat", "SU": "Sun"}
COMMON_ZONES = ["Europe/Berlin", "Europe/Athens", "Europe/London", "Europe/Lisbon", "UTC", "America/New_York",
                "America/Chicago", "America/Los_Angeles", "Asia/Tokyo", "Asia/Shanghai", "Asia/Kolkata",
                "Australia/Sydney"]


@cache
def all_zones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/")))


@dataclass
class Draft:
    item: NewItem
    summary: str                                   # e.g. "every month on the last Friday at 10:00"
    first_dates: list[date] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    file: str = ""                                 # where it will be written, inside TaskNotes/
    zone: str = ""                                 # the zone the times were typed in, if converted


def _date(value: str, what: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise ValueError(f"the {what} isn't a valid date") from None


def _time(value: str, what: str) -> time | None:
    if not value:
        return None
    p = parse_time(value)
    if not p:
        raise ValueError(f"the {what} isn't a valid time (HH:MM)")
    return time.fromisoformat(p)


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b %Y}"


def _zone(name: str, settings: Settings) -> ZoneInfo:
    if not name:
        return settings.tz
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("unknown time zone") from None


def _offset_changes(zone: ZoneInfo, settings: Settings, first: date, at: time) -> bool:
    """Does the zone's distance to the default zone change during the year (other clock-change dates)?"""
    gaps = {datetime.combine(first + timedelta(weeks=w), at, zone).utcoffset()
            - datetime.combine(first + timedelta(weeks=w), at, settings.tz).utcoffset() for w in range(53)}
    return len(gaps) > 1


def parse_new(form, settings: Settings) -> Draft:
    def get(key: str) -> str:
        return str(form.get(key) or "").strip()

    kind = get("kind") or "event"
    if kind not in ("event", "task"):
        raise ValueError("choose event or task")
    repeat = get("repeat").upper()
    if repeat and repeat not in FREQS:
        raise ValueError("unknown repeat")
    title = plain(get("title"), 80)
    day = _date(get("day"), "date")
    start = _time(get("start"), "time")
    end = _time(get("end"), "end time") if kind == "event" else None
    if end and not start:
        raise ValueError("an end time needs a start time")
    if start and end and end <= start:
        raise ValueError("the end time is before the start time")
    tags = [t for t in get("tags").replace(",", " ").split() if t]
    notes: list[str] = []
    rule, first_dates = None, []

    if kind == "event" and start and not end:
        notes.append(f"Without an end time it counts as {settings.event_default_min} minutes.")
    if not repeat:
        if kind == "event":
            if not day:
                raise ValueError("an event needs a date")
            when = f", {start:%H:%M}–{end:%H:%M}" if end else (f" at {start:%H:%M}" if start else ", all day")
            summary = f"on {_day(day)}{when}"
        else:
            if start and not day:
                raise ValueError("a time needs a deadline date")
            summary = (f"due {_day(day)}" + (f" by {start:%H:%M}" if start else "")) if day else "no deadline"
    else:
        if not day:
            raise ValueError("choose the first date")
        try:
            interval = int(get("interval") or "1")
        except ValueError:
            raise ValueError("'every' needs a number") from None
        weekdays: list[str] = []
        position = None
        if repeat == "WEEKLY":
            weekdays = [str(d) for d in form.getlist("weekdays") if d in WEEKDAYS]
        elif repeat == "MONTHLY" and get("monthly") == "weekday":
            nth = get("nth")
            position = int(nth) if nth.lstrip("-").isdigit() else position_of(day)
            if position not in POSITIONS:
                raise ValueError("choose first, second, third, fourth or last")
            weekdays = [get("nthday")] if get("nthday") in WEEKDAYS else []
        until = None
        if get("ends") == "on":
            until = _date(get("until"), "end date")
            if not until:
                raise ValueError("choose the end date, or 'never'")
            if until < day:
                raise ValueError("the end date is before the first date")
        rule = recurrence_rule(day, repeat, weekdays, until, position, interval)
        rule, first = align_start(rule)
        if first != day:
            notes.append(f"{_day(day)} doesn't fit the pattern, so the first date is {_day(first)}.")
        if repeat == "MONTHLY" and position is None and day.day > 28:
            notes.append(f"Months without a day {day.day} are left out.")
        if repeat == "YEARLY" and (day.month, day.day) == (2, 29):
            notes.append("29 February: only in leap years.")
        parsed = recurrence.parse(rule)
        first_dates = [d.date() for d in islice(parsed.rrule(), 4)]
        summary = recurrence.describe_rule(parsed, start)
        if end:
            summary = summary.replace(f" at {start:%H:%M}", f", {start:%H:%M}–{end:%H:%M}", 1)
        elif kind == "event" and not start:
            summary += " (all day)"
        day = first

    # times typed in another zone → the default zone (TaskNotes only ever gets that one), as Incoming's Add does
    zone = _zone(get("tz"), settings)
    converted = ""
    if zone.key != settings.tz.key and start and day:
        d2, s2 = to_default(day, start, zone, settings)
        e2 = to_default(day, end, zone, settings)[1] if end else None
        here = settings.tz_default
        if rule:
            if d2 != day:
                raise ValueError(f"in {here} this is on another day: enter the repeat in {here} time")
            when = f"at {s2:%H:%M}" + (f"–{e2:%H:%M}" if e2 else "")
            if _offset_changes(zone, settings, day, start):
                notes.append(f"{zone.key} changes its clocks on other dates than {here}: for a few weeks a year "
                             "this series is an hour off there.")
        elif kind == "event":
            when = f"{_day(d2)}, {s2:%H:%M}–{e2:%H:%M}" if e2 else f"{_day(d2)} at {s2:%H:%M}"
        else:
            when = f"due {_day(d2)} by {s2:%H:%M}"
        summary += f" ({zone.key} time)"
        notes.insert(0, f"In TaskNotes ({here}): {when}.")
        day, start, end, converted = d2, s2, e2, zone.key

    item = NewItem(kind=kind, title=title, day=day, start=start, end=end, tags=tags,
                   projects=parse_projects(get("projects")), people=parse_people(get("people")),
                   location=plain(get("location"), 120) or None, recurrence=rule,
                   extra={"created_by": "cerberus", "source": SOURCE_WEB})
    file = ""
    if title:
        file = unique_path(settings.tasknotes_dir / TASKS_SUBDIR, title).relative_to(settings.tasknotes_dir).as_posix()
    return Draft(item=item, summary=summary, first_dates=first_dates, notes=notes, file=file, zone=converted)


def repeat_values(task, settings: Settings) -> tuple[dict, list[str], str | None]:
    """An existing series → the form's fields (for "Change repeat"). Returns (values, weekdays, note); the note
    says what the form can't show (e.g. "ends after 10 times"), which saving replaces."""
    import re
    from datetime import datetime, timedelta

    rule = recurrence.task_rule(task)
    p = rule.parts
    freq = (p.get("FREQ") or "WEEKLY").upper()
    v = {"kind": "event" if task.has_tag(settings.event_tag) else "task", "title": task.title,
         "repeat": freq if freq in FREQS else "WEEKLY", "day": rule.dtstart.isoformat(),
         "interval": p.get("INTERVAL", "1"), "monthly": "day", "ends": "never"}
    days: list[str] = []
    note = None
    byday = [d.strip().upper() for d in p.get("BYDAY", "").split(",") if d.strip()]
    if freq == "WEEKLY":
        days = [d[-2:] for d in byday if d[-2:] in WEEKDAYS]
    elif freq == "MONTHLY" and byday:
        m = re.fullmatch(r"([+-]?\d+)?([A-Z]{2})", byday[0])
        if m:
            v.update(monthly="weekday", nth=m[1] or p.get("BYSETPOS", "1").split(",")[0], nthday=m[2])
    if p.get("UNTIL"):
        u = re.match(r"(\d{4})(\d{2})(\d{2})", p["UNTIL"])
        if u:
            v.update(ends="on", until=f"{u[1]}-{u[2]}-{u[3]}")
    if p.get("COUNT"):
        note = f"This repeat ends after {p['COUNT']} times; saving here replaces that by an end date (or none)."
    at = recurrence.occurrence_time(task, rule)
    if at:
        v["start"] = at.strftime("%H:%M")
        if task.time_estimate:
            v["end"] = (datetime.combine(rule.dtstart, at) + timedelta(minutes=task.time_estimate)).strftime("%H:%M")
    return v, days, note
