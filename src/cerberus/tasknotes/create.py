"""Creating new TaskNotes files (from Incoming, from the web page's "New" form, moved occurrences),
and the editing actions of the web page. All writes go through the same safe steps as ticking.

New files go to TaskNotes/Tasks/<title>.md (TaskNotes' own file-name pattern is the title).
Strings are written double-quoted (safe YAML); dates as TaskNotes writes them.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ..config import Settings
from ..db import log_write
from ..pipeline.items import file_name, plain
from . import fields as F
from . import recurrence
from .dates import modified_stamp
from .model import Task
from .writer import Conflict, atomic_write, keep_version, quote, sha256, update_task

TASKS_SUBDIR = "Tasks"
# `source` of items I create myself through Cerberus (mail and other messages get their account instead,
# e.g. "email: Work archive")
SOURCE_WEB = "cerberus-web"     # the New form in the web page
SOURCE_CHAT = "telegram-bot"    # my Telegram bot (M4); "cerberus-chat" until 8 Dec
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


@dataclass
class NewItem:
    kind: str                       # event | task
    title: str
    day: date | None = None
    start: time | None = None
    end: time | None = None
    tags: list[str] = field(default_factory=list)
    location: str | None = None
    recurrence: str | None = None   # TaskNotes format: DTSTART:YYYYMMDD;FREQ=...
    projects: list[str] = field(default_factory=list)      # note names; written as "[[name]]" links
    people: list[str] = field(default_factory=list)        # M7: person notes, written as "[[name]]" links too
    extra: dict[str, str] = field(default_factory=dict)   # already-quoted YAML values (cerberus fields)
    body: str | None = None         # the note text below the fields: only my own words (bot text, caption, Incoming)


def _when(day: date, at: time | None) -> str:
    return f"{day.isoformat()}T{at:%H:%M}" if at else day.isoformat()


def minutes_between(start: time | None, end: time | None) -> int | None:
    if not start or not end:
        return None
    m = (datetime.combine(date.min, end) - datetime.combine(date.min, start)).seconds // 60
    return m or None


LINK = re.compile(r"\[\[([^\[\]]+?)\]\]")
NOT_IN_NOTE_NAME = re.compile(r'[\[\]#^|\\:*?"<>\n\r\t]')


def parse_projects(text: str | None) -> list[str]:
    """Projects (TaskNotes' links to notes) as typed: "[[Note A]], [[Note B]]" or "Note A, Note B". Note names may
    contain spaces, so commas (or semicolons) separate them; an alias or heading after | or # is dropped."""
    names: list[str] = []
    for part in re.split(r"[,;\n]", text or ""):        # each part: its links ("[[A]] [[B]]"), or the plain name
        names += LINK.findall(part) or [part]
    out: list[str] = []
    for n in names:
        n = plain(NOT_IN_NOTE_NAME.sub(" ", n.split("|")[0].split("#")[0]), 100)
        if n and n.lower() not in (x.lower() for x in out):
            out.append(n)
    return out


def project_links(names: list[str]) -> list[str]:
    """As TaskNotes writes them: "[[Note]]" (quoted)."""
    return [quote(f"[[{n}]]") for n in names]


def task_links(task: Task, key: str) -> list[str]:
    """The note names in a list of "[[Note]]" links (projects, people)."""
    raw = task.fields.get(key) or []
    raw = raw if isinstance(raw, list) else [raw]
    out = []
    for v in raw:
        out += LINK.findall(str(v)) or ([str(v).strip()] if str(v).strip() else [])
    return out


def task_projects(task: Task) -> list[str]:
    """The note names in a task's `projects` (TaskNotes keeps them as "[[Note]]" links)."""
    return task_links(task, F.PROJECTS)


def task_people(task: Task) -> list[str]:
    """M7: the person notes in a task's `people`."""
    return task_links(task, F.PEOPLE)


parse_people = parse_projects      # typed the same way: "Maria Example, [[Nikos Example]]"


def clean_tags(tags: list[str], settings: Settings, kind: str) -> list[str]:
    out = [settings.task_tag]
    if kind == "event":
        out.append(settings.event_tag)
    for t in tags:
        t = re.sub(r"[^\w/-]", "", t.strip().lstrip("#"))
        if t and t not in out:
            out.append(t)
    return out


def render(item: NewItem, settings: Settings, now: datetime) -> str:
    lines = ["---", f"{F.TITLE}: {quote(item.title)}", f"{F.STATUS}: open", f"{F.PRIORITY}: normal"]
    if item.kind == "event" or item.recurrence:
        # events, and every repeat (TaskNotes anchors a series on `scheduled`, as all repeats in the vault do)
        if item.day:
            lines.append(f"{F.SCHEDULED}: {_when(item.day, item.start)}")
        mins = minutes_between(item.start, item.end)
        if mins:
            lines.append(f"{F.TIME_ESTIMATE}: {mins}")
    elif item.day:
        lines.append(f"{F.DUE}: {_when(item.day, item.start)}")
    lines.append(f"{F.TAGS}:")
    lines += [f"  - {t}" for t in clean_tags(item.tags, settings, item.kind)]
    if item.projects:
        lines.append(f"{F.PROJECTS}:")
        lines += [f"  - {p}" for p in project_links(item.projects)]
    if item.people:
        lines.append(f"{F.PEOPLE}:")
        lines += [f"  - {p}" for p in project_links(item.people)]
    if item.recurrence:
        lines += [f"{F.RECURRENCE}: {quote(item.recurrence)}", f"{F.RECURRENCE_ANCHOR}: scheduled",
                  f"{F.COMPLETE_INSTANCES}: []", f"{F.SKIPPED_INSTANCES}: []"]
    if item.location:
        lines.append(f"location: {quote(item.location)}")
    for k, v in item.extra.items():
        lines.append(f"{k}: {v}")
    stamp = modified_stamp(now, settings.tz)
    lines += [f"{F.DATE_CREATED}: {stamp}", f"{F.DATE_MODIFIED}: {stamp}", "---", ""]
    body = clean_body(item.body)
    if body:
        lines += [body, ""]                  # "---", a blank line, my words
    return "\n".join(lines)


BODY_MAX = 4000


def clean_body(text: str | None) -> str:
    """My own words as the note text: as typed, only line ends made plain and the length capped."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()[:BODY_MAX].rstrip()


def unique_path(folder: Path, title: str) -> Path:
    base = file_name(title)
    path = folder / f"{base}.md"
    n = 2
    while path.exists():
        path = folder / f"{base} ({n}).md"
        n += 1
    return path


def create_task(settings: Settings, con: sqlite3.Connection, item: NewItem, now: datetime,
                action: str = "create") -> str:
    """Write a new task file. The caller holds the write lock. Returns its path inside TaskNotes/."""
    if item.kind not in ("event", "task"):
        raise ValueError("kind must be event or task")
    item.title = plain(item.title, 80)
    if not item.title:
        raise ValueError("a title is needed")
    if item.kind == "event" and not item.day:
        raise ValueError("an event needs a date")
    folder = settings.tasknotes_dir / TASKS_SUBDIR
    folder.mkdir(parents=True, exist_ok=True)
    path = unique_path(folder, item.title)
    atomic_write(path, render(item, settings, now).encode("utf-8"))
    rel = path.relative_to(settings.tasknotes_dir).as_posix()
    log_write(con, now, rel, action, {"kind": item.kind, "title": item.title}, None, "ok")
    return rel


POSITIONS = {1: "first", 2: "second", 3: "third", 4: "fourth", -1: "last"}


def recurrence_rule(start: date, freq: str, weekdays: list[str] | None = None, until: date | None = None,
                    position: int | None = None, interval: int = 1) -> str:
    """A TaskNotes repeat. MONTHLY with a position = "every month on the <position> <weekday>", e.g. the last
    Friday (BYDAY=-1FR); the weekday is the first one given, or the start date's. interval 2 = every other."""
    freq = freq.upper()
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        raise ValueError("unknown repeat")
    if not 1 <= interval <= 99:
        raise ValueError("the interval must be between 1 and 99")
    parts = [f"DTSTART:{start:%Y%m%d}", f"FREQ={freq}"] + ([f"INTERVAL={interval}"] if interval > 1 else [])
    days = [d for d in (weekdays or []) if d in WEEKDAYS]
    if freq == "WEEKLY":
        parts.append("BYDAY=" + ",".join(days or [WEEKDAYS[start.weekday()]]))
    elif freq == "MONTHLY" and position is not None:
        if position not in POSITIONS:
            raise ValueError("choose first, second, third, fourth or last")
        parts.append(f"BYDAY={position}{(days or [WEEKDAYS[start.weekday()]])[0]}")
    elif freq == "MONTHLY":
        parts.append(f"BYMONTHDAY={start.day}")
    elif freq == "YEARLY":
        parts += [f"BYMONTH={start.month}", f"BYMONTHDAY={start.day}"]
    if until:
        parts.append(f"UNTIL={until:%Y%m%d}")
    return ";".join(parts)


def position_of(day: date) -> int:
    """The weekday's position in its month: 1-4, or -1 when it's the last one of the month (Fri 27 Nov 2026 is
    both the fourth and the last Friday; "last" is what's usually meant)."""
    next_week = day + timedelta(days=7)
    return -1 if next_week.month != day.month else (day.day - 1) // 7 + 1


def align_start(rule: str) -> tuple[str, date]:
    """Move DTSTART to the first date that really matches the rule (e.g. Sunday 29 Nov with "the last Friday"
    → Friday 25 Dec), so `scheduled` and the series agree."""
    # the first matching day ignoring the interval, so "every 2 weeks on Monday" entered on a Sunday starts the
    # next day (and counts the rhythm from there), not a week later
    parsed = recurrence.parse(re.sub(r";INTERVAL=\d+", "", rule))
    first = next(iter(parsed.rrule()), None)
    if first is None:
        raise ValueError("the repeat has no date before its end")
    day = first.date()
    return re.sub(r"DTSTART:\d{8}", f"DTSTART:{day:%Y%m%d}", rule, count=1), day


# ---------- editing existing tasks ----------

def edit_task(settings: Settings, con: sqlite3.Connection, task: Task, now: datetime, *, title: str,
              day: date | None, start: time | None, end: time | None, due_day: date | None, due_time: time | None,
              tags: list[str], status: str, projects: list[str] | None = None,
              people: list[str] | None = None) -> None:
    scalars: dict[str, str] = {}
    remove: list[str] = []
    title = plain(title, 80)
    if title and title != task.title:
        scalars[F.TITLE] = quote(title)
    if not task.recurrence:
        if day:
            scalars[F.SCHEDULED] = _when(day, start)
        else:
            remove.append(F.SCHEDULED)
    elif start:
        nxt = task.scheduled.date() if isinstance(task.scheduled, datetime) else task.scheduled
        if nxt:
            scalars[F.SCHEDULED] = _when(nxt, start)
    mins = minutes_between(start, end)
    if mins:
        scalars[F.TIME_ESTIMATE] = str(mins)
    if due_day:
        scalars[F.DUE] = _when(due_day, due_time)
    elif task.due is not None:
        remove.append(F.DUE)
    if status and status.casefold() != (task.status or "").casefold():
        scalars[F.STATUS] = status
        if status in settings.completed_statuses and not task.completed_date:
            scalars[F.COMPLETED_DATE] = now.astimezone(settings.tz).date().isoformat()
        elif status not in settings.completed_statuses:
            remove.append(F.COMPLETED_DATE)
    kind = "event" if task.has_tag(settings.event_tag) else "task"
    keep_special = [t for t in task.tags if t in (settings.archive_tag, "recurring")]
    new_tags = clean_tags(tags + keep_special, settings, kind)
    lists = {F.TAGS: new_tags} if new_tags != task.tags else {}
    if projects is not None and projects != task_projects(task):       # None: the form had no projects field
        if projects:
            lists[F.PROJECTS] = project_links(projects)
        elif F.PROJECTS in task.fields:
            remove.append(F.PROJECTS)
    if people is not None and people != task_people(task):              # None: the form had no people field
        if people:
            lists[F.PEOPLE] = project_links(people)
        elif F.PEOPLE in task.fields:
            remove.append(F.PEOPLE)
    update_task(settings, con, task, action="edit", now=now, scalars=scalars, lists=lists,
                remove=[k for k in remove if k not in scalars])


def toggle_done(settings: Settings, con: sqlite3.Connection, task: Task, now: datetime,
                day: date | None = None) -> str:
    """Done ↔ open. For a repeat: one date (`day`, the date the page showed; default today), and `scheduled`
    follows like in TaskNotes — ticking the scheduled date moves it to the next open date, un-ticking an earlier
    date moves it back."""
    today = now.astimezone(settings.tz).date()
    if task.recurrence:
        day = day or today
        done = set(task.complete_instances)
        on = "today" if day == today else f"on {day.isoformat()}"
        sched = task.scheduled.date() if isinstance(task.scheduled, datetime) else task.scheduled
        at = task.scheduled.time() if isinstance(task.scheduled, datetime) else None
        scalars: dict[str, str] = {}
        if day in done:
            done.discard(day)
            state = f"not done {on}"
            if sched is not None and day < sched:
                scalars[F.SCHEDULED] = _when(day, at)
        else:
            done.add(day)
            state = f"done {on}"
            if sched == day:
                nxt = recurrence.next_open(task, day, also_done={day})
                if nxt:
                    scalars[F.SCHEDULED] = _when(nxt, at)
        update_task(settings, con, task, action="toggle", now=now, scalars=scalars,
                    lists={F.COMPLETE_INSTANCES: sorted(d.isoformat() for d in done)})
        return state
    if task.is_completed(settings.completed_statuses):
        update_task(settings, con, task, action="toggle", now=now, scalars={F.STATUS: "open"},
                    remove=[F.COMPLETED_DATE])
        return "open"
    update_task(settings, con, task, action="toggle", now=now,
                scalars={F.STATUS: "done", F.COMPLETED_DATE: today.isoformat()})
    return "done"


def skip_occurrence(settings: Settings, con: sqlite3.Connection, task: Task, day: date, now: datetime,
                    action: str = "skip") -> None:
    """Cancel one date of a repeat; the series itself stays unchanged."""
    if not task.recurrence:
        raise ValueError("not a recurring task")
    skipped = set(task.skipped_instances) | {day}
    scalars = {}
    sched = task.scheduled.date() if isinstance(task.scheduled, datetime) else task.scheduled
    if sched == day:
        nxt = recurrence.next_open(task, day, also_done={day})
        if nxt:
            at = task.scheduled.time() if isinstance(task.scheduled, datetime) else None
            scalars[F.SCHEDULED] = _when(nxt, at)
    update_task(settings, con, task, action=action, now=now, scalars=scalars,
                lists={F.SKIPPED_INSTANCES: sorted(d.isoformat() for d in skipped)})


def move_occurrence(settings: Settings, con: sqlite3.Connection, task: Task, day: date, new_day: date,
                    start: time | None, end: time | None, now: datetime, location: str | None = None,
                    created_by: str = "cerberus") -> str:
    """Move one date of a repeat: that date is skipped in the series, and a one-off copy is created."""
    skip_occurrence(settings, con, task, day, now, action="move")
    kind = "event" if task.has_tag(settings.event_tag) else "task"
    if start is None and isinstance(task.scheduled, datetime):
        start = task.scheduled.time()
        if task.time_estimate and end is None:
            end = (datetime.combine(new_day, start) + timedelta(minutes=task.time_estimate)).time()
    tags = [t for t in task.tags if t not in (settings.task_tag, settings.event_tag, "recurring")]
    place = location if location is not None else (str(task.fields.get("location") or "") or None)
    item = NewItem(kind=kind, title=task.title, day=new_day, start=start, end=end, tags=tags, location=place,
                   extra={"moved_from": day.isoformat(), "series": quote(f"[[{task.path.stem}]]"),
                          "created_by": created_by})
    return create_task(settings, con, item, now, action="move-create")


def apply_change(settings: Settings, con: sqlite3.Connection, task: Task, now: datetime, *, action: str,
                 occurrence: date | None, day: date | None, start: time | None, end: time | None,
                 location: str | None, created_by: str = "cerberus") -> str:
    """Apply a "changes an existing appointment" proposal to one entry (the Apply button, M5).

    action "change": a one-off entry gets the new date/time/place (an event its `scheduled`, a task its deadline);
    action "cancel": an event gets the cancelled status (tasks can't be cancelled, only moved).
    A repeat: only that one date (`occurrence`) is moved (skip + one-off copy) or cancelled (skip).
    The caller holds the write lock. Returns what was done, in words.
    """
    is_event = task.has_tag(settings.event_tag)
    place = plain(location, 120) if location is not None else None
    if task.recurrence:
        if occurrence is None:
            raise ValueError("choose which date of the series")
        if action == "cancel":
            skip_occurrence(settings, con, task, occurrence, now, action="apply-cancel")
            return f"cancelled {occurrence.isoformat()} of the series"
        if not day:
            raise ValueError("a new date is needed")
        rel = move_occurrence(settings, con, task, occurrence, day, start, end, now, location=place,
                              created_by=created_by)
        return f"moved {occurrence.isoformat()} of the series to {day.isoformat()} ({rel})"
    if action == "cancel":
        if not is_event:
            raise ValueError("only events can be cancelled; change the task's deadline, or reject the proposal")
        status = next((x for x in settings.completed_statuses if x.casefold() != "done"), "Cancelled")
        when = task.scheduled.date() if isinstance(task.scheduled, datetime) else task.scheduled
        update_task(settings, con, task, action="apply-cancel", now=now,
                    scalars={F.STATUS: status, F.COMPLETED_DATE: (when or now.astimezone(settings.tz).date()).isoformat()})
        return f"set to {status}"
    if not day:
        raise ValueError("a new date is needed")
    scalars: dict[str, str] = {}
    remove: list[str] = []
    if is_event or (task.due is None and task.scheduled is not None):
        scalars[F.SCHEDULED] = _when(day, start)
        mins = minutes_between(start, end)
        if mins:
            scalars[F.TIME_ESTIMATE] = str(mins)
    else:
        scalars[F.DUE] = _when(day, start)
    if place is not None and place != str(task.fields.get("location") or ""):
        if place:
            scalars["location"] = quote(place)
        else:
            remove.append("location")
    update_task(settings, con, task, action="apply", now=now, scalars=scalars, remove=remove)
    return f"moved to {day.isoformat()}" + (f" {start:%H:%M}" if start else "")


def set_until(settings: Settings, con: sqlite3.Connection, task: Task, until: date | None, now: datetime) -> None:
    """End a repeat on a date (or remove the end)."""
    rule = re.sub(r";?(UNTIL|COUNT)=[^;]*", "", (task.recurrence or "").strip().strip("'\""))
    if until:
        rule += f";UNTIL={until:%Y%m%d}"
    update_task(settings, con, task, action="edit-series", now=now, scalars={F.RECURRENCE: quote(rule)})


def change_repeat(settings: Settings, con: sqlite3.Connection, task: Task, now: datetime, *, rule: str,
                  start: time | None, end: time | None) -> str:
    """A series gets a new repeat (days, rhythm, end). Done and cancelled dates stay; `scheduled` moves to the
    next open date of the new rule (from today), at the given time."""
    if not task.recurrence:
        raise ValueError("this entry doesn't repeat")
    changed = replace(task, recurrence=rule)
    today = now.astimezone(settings.tz).date()
    nxt = recurrence.next_open(changed, today) or recurrence.parse(rule).dtstart
    scalars = {F.RECURRENCE: quote(rule), F.SCHEDULED: _when(nxt, start)}
    remove: list[str] = []
    mins = minutes_between(start, end)
    if mins:
        scalars[F.TIME_ESTIMATE] = str(mins)
    elif task.time_estimate:
        remove.append(F.TIME_ESTIMATE)
    update_task(settings, con, task, action="edit-repeat", now=now, scalars=scalars, remove=remove)
    return f"next date {nxt.isoformat()}"


def delete_task(settings: Settings, con: sqlite3.Connection, task: Task, now: datetime) -> Path:
    """Delete an entry (the Delete button): the file must be unchanged since the page showed it; a copy is kept
    in DATA_DIR/versions and the deletion is logged. The caller holds the write lock. Returns the kept copy."""
    data = task.path.read_bytes()
    if sha256(data) != task.file_hash:
        raise Conflict(f"{task.rel} changed since it was read")
    version = keep_version(settings, task.rel, data, now)
    task.path.unlink()
    log_write(con, now, task.rel, "delete", {"kept": str(version.relative_to(settings.data_dir))},
              str(version.relative_to(settings.data_dir)), "ok")
    con.commit()
    return version
