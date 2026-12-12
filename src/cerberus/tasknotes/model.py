"""A TaskNotes task as Cerberus sees it."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .dates import When


def task_id(rel: str) -> str:
    """A short, stable id for a task file, made from its path inside TaskNotes/."""
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]


@dataclass
class Task:
    path: Path
    rel: str
    title: str
    status: str | None
    tags: list[str]
    scheduled: When | None
    due: When | None
    time_estimate: int | None
    recurrence: str | None
    anchor: str | None
    complete_instances: set[date]
    skipped_instances: set[date]
    completed_date: date | None
    archived: bool
    recurrence_parent: str | None
    occurrence_date: date | None
    fields: dict[str, Any]
    body_preview: str
    file_hash: str
    materialized_dates: set[date] = field(default_factory=set)

    @property
    def id(self) -> str:
        return task_id(self.rel)

    @property
    def is_recurring(self) -> bool:
        return bool(self.recurrence)

    def has_tag(self, tag: str) -> bool:
        return tag in self.tags

    def is_completed(self, completed_statuses: tuple[str, ...]) -> bool:
        status = (self.status or "").casefold()
        return bool(status) and status in {s.casefold() for s in completed_statuses}
