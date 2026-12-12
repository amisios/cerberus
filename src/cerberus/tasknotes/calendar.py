"""Calendar items for FullCalendar: what TaskNotes' own calendar shows (scheduled, due, recurring).

Times in the files are local times in the default zone. The view zone only changes what is shown.
Items are returned with naive ISO times in the view zone; the page sets FullCalendar to `UTC`
so the browser doesn't shift them again.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import Settings
from . import recurrence
from .dates import to_view
from .model import Task


COLORS = {"task": "#1a73e8", "event": "#0b8043", "due": "#d93025", "done": "#9aa0a6"}  # per-tag colours: later


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _length(task: Task, settings: Settings) -> timedelta | None:
    if task.time_estimate:
        return timedelta(minutes=task.time_estimate)
    if task.has_tag(settings.event_tag):
        return timedelta(minutes=settings.event_default_min)
    return None


def _item(task: Task, kind: str, day: date, start: datetime | None, length: timedelta | None,
          classes: list[str], view_tz: ZoneInfo, settings: Settings, title: str | None = None) -> dict:
    is_event = task.has_tag(settings.event_tag)
    cls = ["cb-event" if is_event else "cb-task", *classes]
    if "cb-done" in classes or "cb-skipped" in classes:
        color = COLORS["done"]
    elif "cb-due" in classes:
        color = COLORS["due"]
    else:
        color = COLORS["event"] if is_event else COLORS["task"]
    item = {
        "id": f"{task.id}|{kind}|{day.isoformat()}",
        "title": title or task.title,
        "color": color,
        "classNames": cls,
        "extendedProps": {"tid": task.id, "kind": kind, "occ": day.isoformat(), "event": is_event},
    }
    if start is None:
        item["start"] = day.isoformat()
        item["allDay"] = True
    else:
        s = to_view(start, settings.tz, view_tz)
        item["start"] = _iso(s)
        item["allDay"] = False
        if length:
            item["end"] = _iso(to_view(start + length, settings.tz, view_tz))
    return item


def calendar_items(tasks: list[Task], start: date, end: date, settings: Settings,
                   view_tz: ZoneInfo | None = None) -> list[dict]:
    """Items from start to end (both included, local dates)."""
    view_tz = view_tz or settings.tz
    done = settings.completed_statuses
    items: list[dict] = []
    for t in tasks:
        length = _length(t, settings)
        if t.recurrence:
            try:
                rule = recurrence.task_rule(t)
                days = recurrence.occurrences(t, start, end, rule)
                at = recurrence.occurrence_time(t, rule)
            except recurrence.RuleError:
                continue
            for d in days:
                if d in t.materialized_dates:
                    continue
                classes = ["cb-recurring"]
                if d in t.complete_instances:
                    classes.append("cb-done")
                if d in t.skipped_instances:
                    classes += ["cb-skipped", "cb-cancelled"]      # that one date is cancelled
                startdt = datetime.combine(d, at) if at else None
                items.append(_item(t, "occurrence", d, startdt, length, classes, view_tz, settings))
            continue
        classes = ["cb-done"] if t.is_completed(done) else []
        if classes and (t.status or "").casefold() != "done":
            classes.append("cb-cancelled")       # finished, but not done: Cancelled (drawn differently from done)
        if t.scheduled is not None:
            d = t.scheduled.date() if isinstance(t.scheduled, datetime) else t.scheduled
            if start <= d <= end:
                startdt = t.scheduled if isinstance(t.scheduled, datetime) else None
                items.append(_item(t, "scheduled", d, startdt, length, classes, view_tz, settings))
        if t.due is not None and not t.has_tag(settings.event_tag):
            d = t.due.date() if isinstance(t.due, datetime) else t.due
            if start <= d <= end:
                startdt = t.due if isinstance(t.due, datetime) else None
                items.append(_item(t, "due", d, startdt, None, [*classes, "cb-due"], view_tz, settings,
                                   title=f"Due: {t.title}"))
    mark_overlaps(items)
    return items


def mark_overlaps(items: list[dict]) -> None:
    """Give timed items that overlap each other the class cb-overlap (due markers don't count)."""
    by_day: dict[str, list[tuple[datetime, datetime, dict]]] = defaultdict(list)
    for it in items:
        if it.get("allDay") or "end" not in it or "cb-due" in it["classNames"] or "cb-cancelled" in it["classNames"]:
            continue
        s = datetime.fromisoformat(it["start"])
        e = datetime.fromisoformat(it["end"])
        if e > s:
            by_day[s.date().isoformat()].append((s, e, it))
    for spans in by_day.values():
        spans.sort(key=lambda x: x[0])
        for i, (s1, e1, a) in enumerate(spans):
            for s2, e2, b in spans[i + 1:]:
                if s2 >= e1:
                    break
                for it in (a, b):
                    if "cb-overlap" not in it["classNames"]:
                        it["classNames"].append("cb-overlap")


def default_range(today: date) -> tuple[date, date]:
    first = today.replace(day=1)
    return first - timedelta(days=7), (first + timedelta(days=45))


def parse_range_bound(value: str) -> date:
    """FullCalendar sends e.g. 2026-11-30T00:00:00Z or 2026-11-30."""
    return date.fromisoformat(value[:10])


__all__ = ["calendar_items", "mark_overlaps", "parse_range_bound", "default_range"]
