import difflib
import re

import pytest

from cerberus.db import connect, recent_writes
from cerberus.tasknotes.reader import read_tasks
from cerberus.tasknotes.writer import Conflict, edit_text, quote, update_task

from conftest import berlin

ORIGINAL = """---
status: open
priority: normal
scheduled: 2026-12-03T15:00
tags:
  - task
  - event
complete_instances: []
projects:
  - "[[Something]]"
---
Body stays: status: open
---
more body
"""


def changed_lines(a: str, b: str) -> list[str]:
    return [line for line in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0)
            if line[:1] in "+-" and not line.startswith(("+++", "---"))]


def test_only_given_lines_change():
    new = edit_text(ORIGINAL, {"status": "done", "completedDate": "2026-12-03"})
    assert changed_lines(ORIGINAL, new) == ["-status: open", "+status: done", "+completedDate: 2026-12-03"]
    assert new.endswith("Body stays: status: open\n---\nmore body\n")


def test_lists_replace_blocks_and_inline_empty():
    new = edit_text(ORIGINAL, lists={"complete_instances": ["2026-11-05", "2026-11-19"],
                                     "tags": ["task", "event", "personal"]})
    assert "complete_instances:\n  - 2026-11-05\n  - 2026-11-19\nprojects:" in new
    assert "tags:\n  - task\n  - event\n  - personal\ncomplete_instances:" in new
    back = edit_text(new, lists={"complete_instances": []})
    assert "complete_instances: []\nprojects:" in back


def test_quote_makes_safe_yaml():
    assert quote('He said "hi": [[x]] #tag') == '"He said \\"hi\\": [[x]] #tag"'


def test_update_task_keeps_version_logs_and_stamps(vault):
    task = next(t for t in read_tasks(vault).tasks if t.title == "Dentist")
    old = task.path.read_bytes()
    con = connect(vault.db_path)
    now = berlin(2026, 12, 3, 16, 0, 5)
    update_task(vault, con, task, action="tick", now=now, scalars={"status": "done"})
    text = task.path.read_text()
    assert "status: done" in text
    assert re.search(r"^dateModified: 2026-12-03T16:00:05\.000\+01:00$", text, re.M)
    versions = list((vault.versions_dir / "2026-12-03").rglob("*"))
    files = [v for v in versions if v.is_file()]
    assert len(files) == 1 and files[0].read_bytes() == old
    row = recent_writes(con, 1)[0]
    assert (row["action"], row["path"], row["result"]) == ("tick", "Tasks/Dentist.md", "ok")
    assert not list(task.path.parent.glob(".cerberus-tmp-*"))


def test_conflict_when_file_changed_after_reading(vault):
    task = next(t for t in read_tasks(vault).tasks if t.title == "Dentist")
    task.path.write_text(task.path.read_text() + "\nedited in Obsidian\n")
    con = connect(vault.db_path)
    with pytest.raises(Conflict):
        update_task(vault, con, task, action="tick", now=berlin(2026, 12, 3, 16, 0), scalars={"status": "done"})
    assert "status: open" in task.path.read_text()
    assert recent_writes(con, 1)[0]["result"] == "conflict"


def test_add_tag_to_every_birthday(vault, capsys):
    import argparse

    from cerberus.cli import cmd_add_tag

    p = vault.tasknotes_dir / "Tasks/Anna Example birthday.md"
    before = p.read_text()
    others = {q: q.read_text() for q in (vault.tasknotes_dir / "Tasks").glob("*.md") if q != p}
    assert cmd_add_tag(vault, argparse.Namespace(tag="event", to="birthday", dry_run=True)) == 0
    assert p.read_text() == before and "would add #event: Tasks/Anna Example birthday.md" in capsys.readouterr().out
    assert cmd_add_tag(vault, argparse.Namespace(tag="event", to="birthday", dry_run=False)) == 0
    after = p.read_text()
    assert "  - task\n  - event\n" in after
    import difflib
    diff = [d for d in difflib.ndiff(before.splitlines(), after.splitlines()) if d[:1] in "+-"]
    assert [d[:1] + d[2:].split(":")[0] for d in diff] == ["-dateModified", "+dateModified", "+  - event"]
    assert all(q.read_text() == t for q, t in others.items())                 # other tasks untouched
    assert list((vault.data_dir / "versions").rglob("Anna Example birthday.md.*"))   # old version kept
    assert cmd_add_tag(vault, argparse.Namespace(tag="event", to="birthday", dry_run=False)) == 0
    assert p.read_text() == after and "1 already have #event" in capsys.readouterr().out
