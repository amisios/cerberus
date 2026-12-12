"""The Tasks tab (groups Overdue · Today · This week · Later · No date) and the Recurring tab."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ..config import Settings
from . import recurrence
from .dates import When, day_of
from .model import Task

GROUPS = ["Overdue", "Today", "This week", "Later", "No date"]
_FAR = date(9999, 12, 31)


@dataclass
class Row:
    task: Task
    when: When | None       # the date shown
    kind: str               # "due", "planned" or ""
    done: bool
    recurring_text: str = ""

    @property
    def day(self) -> date | None:
        return day_of(self.when) if self.when is not None else None


def _sort_key(row: Row) -> tuple:
    """By the day shown; within a day the all-day items first, then by time; then by title."""
    timed = isinstance(row.when, datetime)
    return (row.day or _FAR, timed, row.when.time() if timed else time.min, row.task.title.lower())


def _at_time_of(t: Task, day: date | None) -> When | None:
    """A repeat's day with the series' time of day (so it sorts and shows by time), if it has one."""
    if day is None or isinstance(day, datetime) or not isinstance(t.scheduled, datetime):
        return day
    return datetime.combine(day, t.scheduled.time(), t.scheduled.tzinfo)


def task_rows(tasks: list[Task], today: date, settings: Settings, *, tag: str | None = None,
              show_events: bool = False) -> dict[str, list[Row]]:
    groups: dict[str, list[Row]] = {g: [] for g in GROUPS}
    sunday = today + timedelta(days=6 - today.weekday())
    done_statuses = settings.completed_statuses
    for t in tasks:
        if tag and not t.has_tag(tag):
            continue
        if t.has_tag(settings.event_tag) and not show_events:
            continue
        if t.recurrence:
            if today in t.complete_instances:
                groups["Today"].append(Row(t, _at_time_of(t, today), "planned", True))
                continue
            when = t.scheduled
            sched = day_of(when) if when is not None else None
            if sched is None or sched in (t.complete_instances | t.skipped_instances | t.materialized_dates):
                # `scheduled` stays on a done date when the series has no later one (or was ticked elsewhere):
                # show the first open date instead; none left → the series is over, nothing to do
                try:
                    nxt = recurrence.next_open(t, sched or today)
                except recurrence.RuleError:
                    nxt = None                  # a broken rule: shown under "No date"
                else:
                    if nxt is None:
                        continue
                when = _at_time_of(t, nxt) if nxt is not None else None
            row = Row(t, when, "planned" if when is not None else "", False)
        else:
            done = t.is_completed(done_statuses)
            if done:
                if t.completed_date == today:
                    groups["Today"].append(Row(t, t.due or t.scheduled, "due" if t.due else "planned", True))
                continue
            if t.due is not None:
                row = Row(t, t.due, "due", False)
            elif t.scheduled is not None:
                row = Row(t, t.scheduled, "planned", False)
            else:
                row = Row(t, None, "", False)
        d = row.day
        if d is None:
            groups["No date"].append(row)
        elif d < today:
            groups["Overdue"].append(row)
        elif d == today:
            groups["Today"].append(row)
        elif d <= sunday:
            groups["This week"].append(row)
        else:
            groups["Later"].append(row)
    for g in groups.values():
        g.sort(key=_sort_key)
    return groups


def recurring_rows(tasks: list[Task], today: date) -> list[Row]:
    rows = []
    for t in tasks:
        if not t.recurrence:
            continue
        try:
            nxt = recurrence.next_open(t, today)
        except recurrence.RuleError:
            nxt = None
        when: When | None = nxt
        if nxt is not None and isinstance(t.scheduled, datetime):
            when = datetime.combine(nxt, t.scheduled.time())
        rows.append(Row(t, when, "planned", False, recurring_text=recurrence.describe(t)))
    rows.sort(key=lambda r: (r.day or _FAR, r.task.title.lower()))
    return rows


def all_people(tasks: list[Task]) -> list[str]:
    """M7: every person note the tasks link to, for suggestions."""
    from .create import task_people
    return sorted({p for t in tasks for p in task_people(t)}, key=str.lower)


def all_projects(tasks: list[Task]) -> list[str]:
    """Every project (note name) the tasks link to, for suggestions."""
    from .create import task_projects
    return sorted({p for t in tasks for p in task_projects(t)}, key=str.lower)


def all_tags(tasks: list[Task], settings: Settings) -> list[str]:
    skip = {settings.task_tag}
    return sorted({tag for t in tasks for tag in t.tags if tag not in skip}, key=str.lower)


# ---------- the agenda as plain text (the bot: /today, /week, the morning message) ----------

def _day_head(d: date, today: date) -> str:
    name = {today: "Today", today + timedelta(days=1): "Tomorrow"}.get(d)
    return f"{name + ', ' if name else ''}{d:%a} {d.day} {d:%b}"


def agenda_text(tasks: list[Task], start: date, days: int, settings: Settings, today: date) -> str:
    """Per day, in time order: events and scheduled tasks, deadlines, repeats; done ones marked ✓, cancelled ones
    "✕ cancelled", cancelled single dates of a repeat left out. Plain text (no markup), made only from TaskNotes' own fields."""
    from .calendar import calendar_items   # calendar imports this module's neighbours; import here

    end = start + timedelta(days=days - 1)
    by_id = {t.id: t for t in tasks}
    by_day: dict[date, list[dict]] = {}
    for it in calendar_items(tasks, start, end, settings):
        if "cb-skipped" in it["classNames"]:
            continue
        by_day.setdefault(date.fromisoformat(it["start"][:10]), []).append(it)
    lines: list[str] = []
    for i in range(days):
        d = start + timedelta(days=i)
        items = sorted(by_day.get(d, []), key=lambda x: (not x["allDay"], x["start"]))
        if not items and days > 1:
            continue
        if lines:
            lines.append("")
        lines.append(_day_head(d, today))
        if not items:
            lines.append("  nothing planned")
        for it in items:
            t = by_id.get(it["extendedProps"]["tid"])
            due = "cb-due" in it["classNames"]
            title = t.title if t else it["title"]
            if it["allDay"]:
                when = "due" if due else "all day"
            else:
                when = it["start"][11:16]
                if due:
                    when = f"due by {when}"
                elif it.get("end") and it["end"][:10] == it["start"][:10]:
                    when += "–" + it["end"][11:16]
            place = str(t.fields.get("location") or "").strip() if t else ""
            done = " ✕ cancelled" if "cb-cancelled" in it["classNames"] else \
                " ✓" if "cb-done" in it["classNames"] else ""
            lines.append(f"• {when}: {title}{f' ({place})' if place else ''}{done}")
    if not lines:
        lines.append("Nothing planned.")
    if start <= today <= end:
        overdue = [r for r in task_rows(tasks, today, settings)["Overdue"] if not r.done]
        if overdue:
            lines += ["", f"Overdue: {len(overdue)} task{'s' if len(overdue) != 1 else ''} "
                          f"({', '.join(r.task.title for r in overdue[:3])}{', …' if len(overdue) > 3 else ''})"]
    return "\n".join(lines)
