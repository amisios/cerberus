"""Made-up TaskNotes files (no real data) in a temporary folder."""

from __future__ import annotations

import textwrap
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cerberus.config import Settings

BERLIN = ZoneInfo("Europe/Berlin")

FIXTURES = {
    "Tasks/Dentist.md": """
        ---
        status: open
        priority: normal
        scheduled: 2026-12-03T15:00
        timeEstimate: 45
        dateCreated: 2026-11-20T10:00:00.000+01:00
        dateModified: 2026-11-20T10:00:00.000+01:00
        tags:
          - task
          - event
          - personal
        ---
        Bring the referral.
        """,
    "Tasks/Language course.md": """
        ---
        title: Language course
        status: open
        priority: normal
        scheduled: 2026-11-19T18:00
        timeEstimate: 90
        dateCreated: 2026-11-01T09:00:00.000+01:00
        dateModified: 2026-11-10T09:00:00.000+01:00
        tags:
          - task
          - event
          - personal
        recurrence: DTSTART:20261105;FREQ=WEEKLY;BYDAY=TH
        recurrence_anchor: scheduled
        complete_instances:
          - 2026-11-05
        skipped_instances:
          - 2026-11-12
        ---
        """,
    "Tasks/Pay invoice.md": """
        ---
        status: open
        priority: normal
        due: 2026-12-15
        dateCreated: 2026-11-20T10:00:00.000+01:00
        dateModified: 2026-11-20T10:00:00.000+01:00
        tags:
          - task
          - freelance
        ---
        """,
    "Tasks/Anna Example birthday.md": """
        ---
        status: open
        priority: normal
        scheduled: 2027-10-20
        dateCreated: 2026-06-14T12:57:51.067+02:00
        dateModified: 2026-10-20T13:20:23.488+02:00
        tags:
          - birthday
          - recurring
          - task
        recurrence: "DTSTART:20261020;FREQ=YEARLY;BYMONTHDAY=20;BYMONTH=10"
        complete_instances:
          - 2026-10-20
        skipped_instances: []
        ---
        """,
    "Tasks/Conference.md": """
        ---
        status: open
        priority: normal
        scheduled: 2026-11-27
        dateCreated: 2026-11-01T09:00:00.000+01:00
        dateModified: 2026-11-01T09:00:00.000+01:00
        tags:
          - task
          - event
          - lab
        ---
        """,
    "Tasks/Finished thing.md": """
        ---
        status: done
        priority: normal
        scheduled: 2026-11-29
        completedDate: 2026-11-29
        dateCreated: 2026-11-01T09:00:00.000+01:00
        dateModified: 2026-11-29T09:00:00.000+01:00
        tags:
          - task
        ---
        """,
    "Archive/Old thing.md": """
        ---
        status: done
        priority: normal
        scheduled: 2026-06-29
        completedDate: 2026-07-28
        dateCreated: 2026-06-05T00:12:53.579+02:00
        dateModified: 2026-07-28T11:44:53.700+03:00
        tags:
          - douleies
          - task
          - archived
        ---
        """,
    "Recurring tasks.md": """
        ---
        Created: 2026-06-14
        ---
        A note that is not a task.
        """,
    "Views/tasks-default.base": "filters: {}\n",
}


def write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return p


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings(tasknotes_dir=tmp_path / "TaskNotes", data_dir=tmp_path / "data", backup_dir=tmp_path / "backups",
                 web_password="pw-test", web_secret="x" * 40, jobs_enabled=False)
    s.tasknotes_dir.mkdir(parents=True)
    s.ensure_dirs()
    return s


@pytest.fixture
def vault(settings: Settings) -> Settings:
    for rel, text in FIXTURES.items():
        write(settings.tasknotes_dir, rel, text)
    return settings


def berlin(*args: int) -> datetime:
    """An aware datetime in Berlin time."""
    return datetime(*args, tzinfo=BERLIN)
