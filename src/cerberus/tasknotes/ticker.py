"""Ticking past events (the only thing M1 writes).

Only files tagged `event` (EVENT_TAG) are touched, and only while their status isn't a completed one.
- One-off event: once it has ended → status done + completedDate (the event's day).
  End = scheduled + timeEstimate (or EVENT_DEFAULT_MIN); an all-day event ends at midnight.
- Recurring event: every occurrence that has ended and isn't done/skipped → complete_instances;
  scheduled moves to the next open occurrence, as TaskNotes does.
- recurrence_anchor: completion → skipped (TaskNotes rewrites DTSTART on completion; not supported).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from ..config import Settings
from ..db import set_meta
from . import fields as F
from . import recurrence
from .dates import now_local
from .model import Task
from .reader import read_tasks
from .writer import Conflict, update_task

BACKFILL_DAYS = 366


@dataclass
class Planned:
    task: Task
    scalars: dict[str, str]
    lists: dict[str, list[str]]
    summary: str


@dataclass
class TickReport:
    changed: list[Planned] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    dry_run: bool = False

    def lines(self) -> list[str]:
        verb = "would change" if self.dry_run else "changed"
        out = [f"{verb}: {p.task.rel}: {p.summary}" for p in self.changed]
        out += [f"conflict (retry next time): {c}" for c in self.conflicts]
        out += [f"skipped: {s}" for s in self.skipped]
        return out or ["nothing to tick"]


def _end(start_day: date, at: time | None, minutes: int) -> datetime:
    if at is None:
        return datetime.combine(start_day + timedelta(days=1), time(0))
    return datetime.combine(start_day, at) + timedelta(minutes=minutes)


def plan_task(task: Task, now: datetime, settings: Settings) -> Planned | str | None:
    """What ticking would change in one task: a Planned change, a reason it's skipped (str), or None."""
    if not task.has_tag(settings.event_tag) or task.is_completed(settings.completed_statuses):
        return None
    minutes = task.time_estimate or settings.event_default_min
    if not task.recurrence:
        if task.scheduled is None:
            return None
        if isinstance(task.scheduled, datetime):
            day, at = task.scheduled.date(), task.scheduled.time()
        else:
            day, at = task.scheduled, None
        if now < _end(day, at, minutes):
            return None
        return Planned(task, {F.STATUS: "done", F.COMPLETED_DATE: day.isoformat()}, {},
                       f"status done, completedDate {day.isoformat()}")
    if (task.anchor or "scheduled") == "completion":
        return f"{task.rel}: recurrence_anchor is 'completion' (not supported for events)"
    try:
        rule = recurrence.task_rule(task)
        at = recurrence.occurrence_time(task, rule)
        today = now.date()
        start = max(rule.dtstart, today - timedelta(days=BACKFILL_DAYS))
        days = recurrence.occurrences(task, start, today, rule)
    except recurrence.RuleError as e:
        return f"{task.rel}: {e}"
    closed = task.complete_instances | task.skipped_instances | task.materialized_dates
    new = [d for d in days if d not in closed and now >= _end(d, at, minutes)]
    if not new:
        return None
    instances = sorted(task.complete_instances | set(new))
    scalars: dict[str, str] = {}
    nxt = recurrence.next_open(task, today, also_done=set(new))
    if nxt is not None:
        timed = isinstance(task.scheduled, datetime) or at is not None
        scalars[F.SCHEDULED] = f"{nxt.isoformat()}T{at:%H:%M}" if timed and at else nxt.isoformat()
    summary = "complete_instances + " + ", ".join(d.isoformat() for d in new)
    if F.SCHEDULED in scalars:
        summary += f"; scheduled {scalars[F.SCHEDULED]}"
    return Planned(task, scalars, {F.COMPLETE_INSTANCES: [d.isoformat() for d in instances]}, summary)


def tick(settings: Settings, con: sqlite3.Connection, now: datetime, dry_run: bool = False) -> TickReport:
    """Tick past events. The caller holds the write lock (unless dry_run)."""
    report = TickReport(dry_run=dry_run)
    local = now_local(now, settings.tz)
    stamp = now.astimezone(settings.tz) if now.tzinfo else now.replace(tzinfo=settings.tz)
    for task in read_tasks(settings).tasks:
        planned = plan_task(task, local, settings)
        if planned is None:
            continue
        if isinstance(planned, str):
            report.skipped.append(planned)
            continue
        if dry_run:
            report.changed.append(planned)
            continue
        try:
            update_task(settings, con, task, action="tick", now=stamp, scalars=planned.scalars, lists=planned.lists)
            report.changed.append(planned)
        except Conflict:
            report.conflicts.append(task.rel)
    if not dry_run:
        set_meta(con, "last_tick", stamp.isoformat(timespec="seconds"))
    return report
