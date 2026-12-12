from datetime import date, datetime

from cerberus.tasknotes.reader import read_tasks

from conftest import write


def by_title(settings):
    return {t.title: t for t in read_tasks(settings).tasks}


def test_reads_tasks_and_skips_other_notes(vault):
    r = read_tasks(vault)
    assert len(r.tasks) == 7
    assert r.not_tasks == 1          # "Recurring tasks.md" has no task tag; .base files aren't read
    assert r.errors == []


def test_fields(vault):
    t = by_title(vault)
    dentist = t["Dentist"]           # no title field → file name
    assert dentist.scheduled == datetime(2026, 12, 3, 15, 0)
    assert dentist.time_estimate == 45
    assert dentist.tags == ["task", "event", "personal"]
    assert dentist.body_preview == "Bring the referral."
    assert t["Pay invoice"].due == date(2026, 12, 15)
    course = t["Language course"]
    assert course.recurrence.startswith("DTSTART:20261105")
    assert course.complete_instances == {date(2026, 11, 5)}
    assert course.skipped_instances == {date(2026, 11, 12)}
    bday = t["Anna Example birthday"]
    assert bday.recurrence == "DTSTART:20261020;FREQ=YEARLY;BYMONTHDAY=20;BYMONTH=10"
    assert bday.skipped_instances == set()
    assert t["Old thing"].archived and not dentist.archived


def test_broken_yaml_is_reported_not_fatal(vault):
    write(vault.tasknotes_dir, "Tasks/Broken.md", "---\ntags: [task\nstatus: open\n---\n")
    r = read_tasks(vault)
    assert len(r.tasks) == 7
    assert [rel for rel, _ in r.errors] == ["Tasks/Broken.md"]


def test_hidden_and_temp_files_are_ignored(vault):
    write(vault.tasknotes_dir, "Tasks/.cerberus-tmp-Dentist.md", "---\ntags: [task]\n---\n")
    assert len(read_tasks(vault).tasks) == 7


def test_single_occurrence_note_hides_parent_date(vault):
    write(vault.tasknotes_dir, "Tasks/Language course 2026-12-10.md", """
        ---
        status: open
        scheduled: 2026-12-11T18:00
        recurrence_parent: "[[Language course]]"
        occurrence_date: 2026-12-10
        tags:
          - task
          - event
        ---
        """)
    t = by_title(vault)
    assert t["Language course"].materialized_dates == {date(2026, 12, 10)}


def test_timezone_offsets_are_converted_to_local(vault):
    write(vault.tasknotes_dir, "Tasks/Call.md", "---\nscheduled: 2026-12-03T14:00:00Z\ntags: [task]\n---\n")
    assert by_title(vault)["Call"].scheduled == datetime(2026, 12, 3, 15, 0)   # Berlin = UTC+1 in December
