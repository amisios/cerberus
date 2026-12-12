"""Read every task file under TaskNotes/ (Tasks/, Archive/, anywhere), recognised by the task tag."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from ..config import Settings
from . import fields as F
from .dates import parse_day, parse_when
from .model import Task

_yaml = YAML(typ="safe", pure=True)
_LINK = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")


@dataclass
class ReadResult:
    tasks: list[Task] = field(default_factory=list)
    files_seen: int = 0
    not_tasks: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    def by_id(self) -> dict[str, Task]:
        return {t.id: t for t in self.tasks}


def split_frontmatter(text: str) -> tuple[str | None, str]:
    """Return (frontmatter text, body). No frontmatter → (None, text)."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    return None, text


def _tags(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else re.split(r"[,\s]+", str(value))
    return [str(x).strip().lstrip("#") for x in items if str(x).strip()]


def _days(value: Any, settings: Settings) -> set[date]:
    if not value:
        return set()
    items = value if isinstance(value, list) else [value]
    out = set()
    for x in items:
        d = parse_day(x, settings.tz)
        if d:
            out.add(d)
    return out


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(_display(v) for v in value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="minutes")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_display(v)}" for k, v in value.items())
    return str(value)


def link_target(value: Any) -> str | None:
    """'[[Tasks/Language lesson|x]]' → 'Language lesson' (the file name without .md)."""
    if not value:
        return None
    s = str(value[0] if isinstance(value, list) and value else value)
    m = _LINK.search(s)
    target = m[1] if m else s
    return Path(target.strip()).stem or None


def parse_task(path: Path, rel: str, data: bytes, settings: Settings) -> Task | None:
    """Parse one file. Returns None for notes that aren't tasks. Raises ValueError on broken frontmatter."""
    text = data.decode("utf-8", errors="replace")
    fm_text, body = split_frontmatter(text)
    if fm_text is None:
        return None
    try:
        fm = _yaml.load(fm_text) or {}
    except Exception as e:  # noqa: BLE001 - any YAML error means "can't read this file"
        raise ValueError(f"YAML: {e}".splitlines()[0]) from e
    if not isinstance(fm, dict):
        raise ValueError("frontmatter is not a mapping")
    tags = _tags(fm.get(F.TAGS))
    if settings.task_tag not in tags:
        return None
    tz = settings.tz
    te = fm.get(F.TIME_ESTIMATE)
    try:
        time_estimate = int(te) if te not in (None, "") else None
    except (TypeError, ValueError):
        time_estimate = None
    recurrence = fm.get(F.RECURRENCE)
    parts = Path(rel).parts
    return Task(
        path=path,
        rel=rel,
        title=str(fm.get(F.TITLE) or path.stem).strip(),
        status=str(fm[F.STATUS]).strip() if fm.get(F.STATUS) not in (None, "") else None,
        tags=tags,
        scheduled=parse_when(fm.get(F.SCHEDULED), tz),
        due=parse_when(fm.get(F.DUE), tz),
        time_estimate=time_estimate,
        recurrence=str(recurrence).strip() if recurrence else None,
        anchor=str(fm.get(F.RECURRENCE_ANCHOR)).strip() if fm.get(F.RECURRENCE_ANCHOR) else None,
        complete_instances=_days(fm.get(F.COMPLETE_INSTANCES), settings),
        skipped_instances=_days(fm.get(F.SKIPPED_INSTANCES), settings),
        completed_date=parse_day(fm.get(F.COMPLETED_DATE), tz),
        archived=settings.archive_tag in tags or (len(parts) > 1 and parts[0] == "Archive"),
        recurrence_parent=link_target(fm.get(F.RECURRENCE_PARENT)),
        occurrence_date=parse_day(fm.get(F.OCCURRENCE_DATE), tz),
        fields={str(k): _display(v) for k, v in fm.items()},
        body_preview=body.strip()[:500],
        file_hash=hashlib.sha256(data).hexdigest(),
    )


def read_tasks(settings: Settings) -> ReadResult:
    root = settings.tasknotes_dir
    result = ReadResult()
    if not root.is_dir():
        result.errors.append((str(root), "TaskNotes folder not found"))
        return result
    for path in sorted(root.rglob("*.md")):
        rel_path = path.relative_to(root)
        if any(part.startswith(".") for part in rel_path.parts):
            continue  # hidden files, our own temp files
        result.files_seen += 1
        rel = rel_path.as_posix()
        try:
            task = parse_task(path, rel, path.read_bytes(), settings)
        except (OSError, ValueError) as e:
            result.errors.append((rel, str(e)))
            continue
        if task is None:
            result.not_tasks += 1
        else:
            result.tasks.append(task)
    # Single-occurrence notes (TaskNotes 5): hide that date in the parent series.
    by_stem = {t.path.stem: t for t in result.tasks if t.recurrence}
    for t in result.tasks:
        if t.recurrence_parent and t.occurrence_date and t.recurrence_parent in by_stem:
            by_stem[t.recurrence_parent].materialized_dates.add(t.occurrence_date)
    return result


def find_task(settings: Settings, tid: str) -> Task | None:
    return read_tasks(settings).by_id().get(tid)
