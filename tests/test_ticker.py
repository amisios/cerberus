import pytest
from cerberus.db import connect
from cerberus.tasknotes.reader import read_tasks
from cerberus.tasknotes.ticker import tick

from conftest import berlin, write


def run(settings, *now, dry_run=False):
    con = connect(settings.db_path)
    try:
        return tick(settings, con, berlin(*now), dry_run=dry_run)
    finally:
        con.close()


def text(settings, rel):
    return (settings.tasknotes_dir / rel).read_text()


def test_one_off_event_is_ticked_after_its_end(vault):
    assert not any(p.task.title == "Dentist" for p in run(vault, 2026, 12, 3, 15, 40).changed)  # ends 15:45
    report = run(vault, 2026, 12, 3, 15, 50)
    assert "Tasks/Dentist.md" in [p.task.rel for p in report.changed]
    t = text(vault, "Tasks/Dentist.md")
    assert "status: done" in t and "completedDate: 2026-12-03" in t


def test_all_day_event_is_ticked_the_next_day(vault):
    assert "Tasks/Conference.md" not in [p.task.rel for p in run(vault, 2026, 11, 27, 23, 0).changed]
    assert "Tasks/Conference.md" in [p.task.rel for p in run(vault, 2026, 11, 28, 0, 1).changed]
    assert "completedDate: 2026-11-27" in text(vault, "Tasks/Conference.md")


def test_recurring_event_gets_instances_and_next_scheduled(vault):
    # Friday 27 Nov 20:00: lessons on 19 and 26 Nov have ended (5 Nov done, 12 Nov skipped)
    run(vault, 2026, 11, 27, 20, 0)
    t = text(vault, "Tasks/Language course.md")
    assert "complete_instances:\n  - 2026-11-05\n  - 2026-11-19\n  - 2026-11-26\n" in t
    assert "skipped_instances:\n  - 2026-11-12\n" in t
    assert "scheduled: 2026-12-03T18:00" in t
    assert "status: open" in t


def test_lesson_in_progress_is_not_ticked(vault):
    run(vault, 2026, 11, 26, 19, 0)  # the 26 Nov lesson runs 18:00-19:30
    t = text(vault, "Tasks/Language course.md")
    assert "complete_instances:\n  - 2026-11-05\n  - 2026-11-19\nskipped_instances:" in t
    assert "scheduled: 2026-11-26T18:00" in t


def test_only_events_are_touched(vault):
    before = text(vault, "Tasks/Pay invoice.md")
    bday = text(vault, "Tasks/Anna Example birthday.md")
    run(vault, 2027, 1, 30, 12, 0)
    assert text(vault, "Tasks/Pay invoice.md") == before
    assert text(vault, "Tasks/Anna Example birthday.md") == bday


@pytest.mark.parametrize("status", ["cancelled", "Cancelled"])     # TaskNotes may store the value capitalised
def test_cancelled_event_is_left_alone(vault, status):
    p = vault.tasknotes_dir / "Tasks/Dentist.md"
    p.write_text(p.read_text().replace("status: open", f"status: {status}"))
    before = p.read_text()
    run(vault, 2026, 12, 4, 12, 0)
    assert p.read_text() == before


def test_completion_anchor_is_skipped(vault):
    write(vault.tasknotes_dir, "Tasks/Odd.md", """
        ---
        status: open
        scheduled: 2026-11-02
        tags: [task, event]
        recurrence: DTSTART:20261102;FREQ=WEEKLY
        recurrence_anchor: completion
        ---
        """)
    report = run(vault, 2026, 11, 30, 12, 0)
    assert any("Odd.md" in s and "completion" in s for s in report.skipped)


def test_dry_run_changes_nothing(vault):
    before = {t.rel: t.path.read_bytes() for t in read_tasks(vault).tasks}
    report = run(vault, 2026, 12, 31, 12, 0, dry_run=True)
    assert len(report.changed) >= 3
    assert {t.rel: t.path.read_bytes() for t in read_tasks(vault).tasks} == before


def test_second_tick_changes_nothing(vault):
    run(vault, 2026, 12, 31, 12, 0)
    assert run(vault, 2026, 12, 31, 12, 30).changed == []
