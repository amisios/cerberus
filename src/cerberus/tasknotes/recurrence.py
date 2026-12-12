"""Repeats, as TaskNotes stores them: `recurrence: DTSTART:20261020;FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=20`.

One note holds the whole series. Done and skipped dates are lists (`complete_instances`,
`skipped_instances`). `scheduled` is the next open occurrence.

Assumption (to check once a timed recurring event exists in TaskNotes): the time of day of the
occurrences is the time in `scheduled`, or else the time in DTSTART (read as local time).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from dateutil.rrule import rrule, rrulestr

from .model import Task

_DTSTART = re.compile(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})Z?)?")
_UNTIL_Z = re.compile(r"(UNTIL=\d{8}(?:T\d{6})?)Z")

DAYS = {"MO": "Monday", "TU": "Tuesday", "WE": "Wednesday", "TH": "Thursday", "FR": "Friday",
        "SA": "Saturday", "SU": "Sunday"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", -1: "last", -2: "second-to-last"}
UNITS = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}


class RuleError(ValueError):
    pass


@dataclass
class Rule:
    dtstart: date
    dtstart_time: time | None
    text: str  # the RRULE part, e.g. FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=20
    parts: dict[str, str]

    def rrule(self) -> rrule:
        start = datetime.combine(self.dtstart, time(0))
        try:
            return rrulestr(_UNTIL_Z.sub(r"\1", self.text), dtstart=start)
        except (ValueError, TypeError) as e:
            raise RuleError(f"cannot read rule {self.text!r}: {e}") from e


def parse(recurrence: str, fallback_start: date | None = None) -> Rule:
    s = recurrence.strip().strip("'\"")
    s = s.replace("\n", ";")
    pieces = [p.strip() for p in s.split(";") if p.strip()]
    dtstart, dtime, rest = None, None, []
    for p in pieces:
        up = p.upper()
        if up.startswith("DTSTART"):
            value = p.split(":", 1)[-1] if ":" in p else p.split("=", 1)[-1]
            m = _DTSTART.fullmatch(value.strip())
            if not m:
                raise RuleError(f"cannot read DTSTART in {recurrence!r}")
            dtstart = date(int(m[1]), int(m[2]), int(m[3]))
            if m[4]:
                dtime = time(int(m[4]), int(m[5]))
        elif up.startswith("RRULE:"):
            rest.append(p.split(":", 1)[1])
        else:
            rest.append(p)
    if dtstart is None:
        if fallback_start is None:
            raise RuleError(f"no DTSTART in {recurrence!r}")
        dtstart = fallback_start
    text = ";".join(rest)
    parts = {}
    for p in rest:
        if "=" in p:
            k, v = p.split("=", 1)
            parts[k.upper()] = v
    if "FREQ" not in parts:
        raise RuleError(f"no FREQ in {recurrence!r}")
    return Rule(dtstart, dtime, text, parts)


def task_rule(task: Task) -> Rule:
    fallback = task.scheduled.date() if isinstance(task.scheduled, datetime) else task.scheduled
    return parse(task.recurrence or "", fallback)


def occurrence_time(task: Task, rule: Rule | None = None) -> time | None:
    """Time of day of the occurrences, or None for all-day."""
    if isinstance(task.scheduled, datetime):
        return task.scheduled.time()
    rule = rule or task_rule(task)
    return rule.dtstart_time


def occurrences(task: Task, start: date, end: date, rule: Rule | None = None) -> list[date]:
    """All occurrence dates from start to end (both included), skipped ones included."""
    rule = rule or task_rule(task)
    r = rule.rrule()
    lo = datetime.combine(start, time(0))
    hi = datetime.combine(end, time(23, 59, 59))
    return [d.date() for d in r.between(lo, hi, inc=True)]


def next_open(task: Task, from_day: date, also_done: set[date] = frozenset(), horizon_days: int = 800) -> date | None:
    """First occurrence on or after from_day that isn't done, skipped, or a single-occurrence note."""
    rule = task_rule(task)
    closed = task.complete_instances | task.skipped_instances | task.materialized_dates | set(also_done)
    r = rule.rrule()
    cursor = datetime.combine(from_day, time(0))
    limit = cursor + timedelta(days=horizon_days)
    while True:
        nxt = r.after(cursor, inc=True)
        if nxt is None or nxt > limit:
            return None
        if nxt.date() not in closed:
            return nxt.date()
        cursor = nxt + timedelta(seconds=1)


def _byday_words(value: str) -> tuple[list[str], int | None]:
    names, ordinal = [], None
    for item in value.split(","):
        m = re.fullmatch(r"([+-]?\d+)?([A-Z]{2})", item.strip().upper())
        if not m:
            continue
        if m[1]:
            ordinal = int(m[1])
        names.append(DAYS.get(m[2], m[2]))
    return names, ordinal


def _join(words: list[str]) -> str:
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def describe(task: Task) -> str:
    """The rule in plain words, e.g. 'every year on 20 October' or 'every Thursday at 18:00'."""
    try:
        rule = task_rule(task)
    except RuleError:
        return task.recurrence or ""
    return describe_rule(rule, occurrence_time(task, rule))


def describe_rule(rule: Rule, at: time | None = None) -> str:
    """A parsed rule in plain words; `at` is the time of day of the occurrences (None = all day)."""
    p = rule.parts
    freq = p.get("FREQ", "").upper()
    unit = UNITS.get(freq)
    if not unit:
        return rule.text
    try:
        interval = int(p.get("INTERVAL", "1"))
    except ValueError:
        interval = 1
    every = f"every {unit}" if interval == 1 else f"every {interval} {unit}s"
    months = [MONTHS[int(m) - 1] for m in p.get("BYMONTH", "").split(",") if m.strip().isdigit() and 1 <= int(m) <= 12]
    monthdays = [d for d in p.get("BYMONTHDAY", "").split(",") if d.strip()]
    days, ordinal = _byday_words(p.get("BYDAY", ""))
    if "BYSETPOS" in p:
        try:
            ordinal = int(p["BYSETPOS"].split(",")[0])
        except ValueError:
            pass
    detail = ""
    if freq == "YEARLY" and months and monthdays:
        detail = " on " + _join([f"{d} {m}" for m in months for d in monthdays])
    elif freq in ("MONTHLY", "YEARLY") and days and ordinal is not None:
        detail = f" on the {ORDINALS.get(ordinal, str(ordinal))} {_join(days)}"
        if months:
            detail += " of " + _join(months)
    elif monthdays:
        detail = " on day " + _join(monthdays)
    elif days:
        if freq == "WEEKLY" and interval == 1:
            every = "every " + _join(days)
        else:
            detail = " on " + _join(days)
    elif freq == "YEARLY" and not months:
        detail = f" on {rule.dtstart.day} {MONTHS[rule.dtstart.month - 1]}"
    elif freq == "WEEKLY" and not days:
        detail = f" on {DAYS[['MO','TU','WE','TH','FR','SA','SU'][rule.dtstart.weekday()]]}"
    text = every + detail
    if at:
        text += f" at {at:%H:%M}"
    if "COUNT" in p:
        text += f", {p['COUNT']} times"
    if "UNTIL" in p:
        m = re.match(r"(\d{4})(\d{2})(\d{2})", p["UNTIL"])
        if m:
            text += f", until {m[1]}-{m[2]}-{m[3]}"
    return text
