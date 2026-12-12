from datetime import date
from zoneinfo import ZoneInfo

from cerberus.tasknotes import agenda
from cerberus.tasknotes.calendar import calendar_items
from cerberus.tasknotes.reader import read_tasks

from conftest import write


def items(settings, start, end, tz=None):
    return calendar_items(read_tasks(settings).tasks, start, end, settings, ZoneInfo(tz) if tz else None)


def test_calendar_month(vault):
    its = items(vault, date(2026, 11, 30), date(2027, 1, 10))
    dentist = next(i for i in its if i["title"] == "Dentist")
    assert dentist["start"] == "2026-12-03T15:00:00" and dentist["end"] == "2026-12-03T15:45:00"
    assert "cb-event" in dentist["classNames"]
    due = next(i for i in its if i["title"] == "Due: Pay invoice")
    assert due["allDay"] and due["start"] == "2026-12-15" and "cb-due" in due["classNames"]
    lessons = [i for i in its if i["title"] == "Language course"]
    assert [i["start"] for i in lessons][:2] == ["2026-12-03T18:00:00", "2026-12-10T18:00:00"]
    assert lessons[0]["end"] == "2026-12-03T19:30:00"


def test_recurring_done_and_skipped_are_marked(vault):
    its = {i["start"][:10]: i for i in items(vault, date(2026, 11, 1), date(2026, 11, 30))
           if i["title"] == "Language course"}
    assert "cb-done" in its["2026-11-05"]["classNames"]
    assert "cb-skipped" in its["2026-11-12"]["classNames"]
    assert "cb-done" not in its["2026-11-19"]["classNames"]


def test_birthdays_show_yearly(vault):
    its = items(vault, date(2027, 10, 1), date(2027, 10, 31))
    assert [i["start"] for i in its if i["title"] == "Anna Example birthday"] == ["2027-10-20"]


def test_view_timezone_shifts_times(vault):
    its = items(vault, date(2026, 12, 1), date(2026, 12, 5), tz="Europe/London")
    assert next(i for i in its if i["title"] == "Dentist")["start"] == "2026-12-03T14:00:00"


def test_overlaps_are_marked(vault):
    write(vault.tasknotes_dir, "Tasks/Call.md",
          "---\nstatus: open\nscheduled: 2026-12-03T15:30\ntimeEstimate: 30\ntags: [task, event]\n---\n")
    its = {i["title"]: i for i in items(vault, date(2026, 12, 1), date(2026, 12, 5))}
    assert "cb-overlap" in its["Call"]["classNames"] and "cb-overlap" in its["Dentist"]["classNames"]
    assert "cb-overlap" not in its["Language course"]["classNames"]


def test_task_groups(vault):
    tasks = read_tasks(vault).tasks
    g = agenda.task_rows(tasks, date(2026, 11, 29), vault)
    titles = {k: [r.task.title for r in v] for k, v in g.items()}
    assert titles["Today"] == ["Finished thing"]                 # done today → still shown
    assert "Old thing" not in sum(titles.values(), [])           # done earlier → hidden
    assert "Dentist" not in sum(titles.values(), [])             # events hidden by default
    assert titles["Later"] == ["Pay invoice", "Anna Example birthday"]
    g2 = agenda.task_rows(tasks, date(2026, 11, 29), vault, show_events=True)
    assert "Dentist" in [r.task.title for r in g2["This week"] + g2["Later"]]
    assert "Conference" in [r.task.title for r in g2["Overdue"]]
    g3 = agenda.task_rows(tasks, date(2026, 11, 29), vault, tag="freelance")
    assert [r.task.title for rows in g3.values() for r in rows] == ["Pay invoice"]


def test_recurring_rows(vault):
    rows = agenda.recurring_rows(read_tasks(vault).tasks, date(2026, 11, 29))
    assert [(r.task.title, r.recurring_text) for r in rows] == [
        ("Language course", "every Thursday at 18:00"), ("Anna Example birthday", "every year on 20 October")]
    assert rows[0].day == date(2026, 12, 3)


def test_a_day_lists_all_day_items_first_then_by_time(vault):
    for name, when, tags in (("Lunch", "2026-12-03T12:30", "[task, event]"), ("Call", "2026-12-03T09:00", "[task]"),
                             ("Holiday", "2026-12-03", "[task, event]"), ("Breakfast", "2026-12-02T08:00", "[task, event]")):
        write(vault.tasknotes_dir, f"Tasks/{name}.md", f"---\nstatus: open\nscheduled: {when}\ntags: {tags}\n---\n")
    write(vault.tasknotes_dir, "Tasks/Standup.md", "---\nstatus: open\nscheduled: 2026-11-30T10:00\n"
          "recurrence: DTSTART:20261130;FREQ=DAILY\ncomplete_instances: [2026-12-03]\ntags: [task, event]\n---\n")
    g = agenda.task_rows(read_tasks(vault).tasks, date(2026, 12, 3), vault, show_events=True)
    today = [r.task.title for r in g["Today"]]
    assert today.index("Holiday") < today.index("Call") < today.index("Standup") < today.index("Lunch")
    # all-day, 09:00, the repeat done today at its 10:00, 12:30
    g = agenda.task_rows(read_tasks(vault).tasks, date(2026, 12, 1), vault, show_events=True)
    week = [r.task.title for r in g["This week"]]
    assert week.index("Breakfast") < week.index("Holiday") < week.index("Call") < week.index("Lunch")  # by day first


def test_a_repeat_shows_its_first_open_date_and_a_finished_series_none(vault):
    # a weekly invitation that ended after its first date (ticked): `scheduled` stays on that date
    write(vault.tasknotes_dir, "Tasks/Founder meeting.md", "---\nstatus: open\nscheduled: 2026-11-20T17:00\n"
          "recurrence: DTSTART:20261120;FREQ=WEEKLY;UNTIL=20261126T160000Z\ncomplete_instances: [2026-11-20]\n"
          "tags: [task, event]\n---\n")
    # a weekly task whose scheduled date was ticked somewhere that didn't move `scheduled` on
    write(vault.tasknotes_dir, "Tasks/Water plants.md", "---\nstatus: open\nscheduled: 2026-11-23\n"
          "recurrence: DTSTART:20261116;FREQ=WEEKLY\ncomplete_instances: [2026-11-23]\ntags: [task]\n---\n")
    g = agenda.task_rows(read_tasks(vault).tasks, date(2026, 12, 2), vault, show_events=True)
    shown = {r.task.title: (name, r.when) for name, rows in g.items() for r in rows}
    assert "Founder meeting" not in shown                         # nothing left to do: not shown, not overdue
    assert shown["Water plants"] == ("Overdue", date(2026, 11, 30))   # the next open date, missed


# ---------- cancelled looks different from done (8 Dec) ----------

def _cancelled_and_done(vault):
    write(vault.tasknotes_dir, "Tasks/Yoga.md", "---\nstatus: Cancelled\nscheduled: 2026-12-03T15:00\n"
          "timeEstimate: 60\ntags: [task, event]\n---\n")
    write(vault.tasknotes_dir, "Tasks/Physio.md", "---\nstatus: done\nscheduled: 2026-12-03T09:00\n"
          "timeEstimate: 30\ntags: [task, event]\n---\n")


def test_cancelled_entries_are_marked_apart_from_done_ones(vault):
    _cancelled_and_done(vault)
    its = {i["title"]: i["classNames"] for i in items(vault, date(2026, 12, 3), date(2026, 12, 3))}
    assert "cb-cancelled" in its["Yoga"] and "cb-done" in its["Yoga"]          # still finished, for older readers
    assert "cb-done" in its["Physio"] and "cb-cancelled" not in its["Physio"]
    nov = {i["start"][:10]: i["classNames"] for i in items(vault, date(2026, 11, 1), date(2026, 11, 30))
           if i["title"] == "Language course"}
    assert {"cb-skipped", "cb-cancelled"} <= set(nov["2026-11-12"]) and "cb-cancelled" not in nov["2026-11-05"]


def test_a_cancelled_appointment_overlaps_nothing(vault):
    _cancelled_and_done(vault)
    write(vault.tasknotes_dir, "Tasks/Call.md", "---\nstatus: open\nscheduled: 2026-12-03T15:50\n"
          "timeEstimate: 30\ntags: [task, event]\n---\n")
    its = {i["title"]: i["classNames"] for i in items(vault, date(2026, 12, 3), date(2026, 12, 3))}
    assert "cb-overlap" not in its["Call"] and "cb-overlap" not in its["Yoga"]


def test_the_agenda_says_cancelled_and_the_llm_calendar_too(vault):
    from cerberus.api import tools
    from cerberus.db import connect
    _cancelled_and_done(vault)
    text = agenda.agenda_text(read_tasks(vault).tasks, date(2026, 12, 3), 1, vault, date(2026, 12, 3))
    assert "• 15:00–16:00: Yoga ✕ cancelled" in text and "• 09:00–09:30: Physio ✓" in text
    con = connect(vault.db_path)
    entries = {e["title"]: e for e in tools.calendar(vault, con, "2026-12-03", "2026-12-03")["entries"]}
    assert (entries["Yoga"]["cancelled"], entries["Yoga"]["done"]) == (True, False)
    assert (entries["Physio"]["cancelled"], entries["Physio"]["done"]) == (False, True)


def test_the_legend_shows_cancelled(vault):
    from fastapi.testclient import TestClient
    from cerberus.web.app import create_app
    with TestClient(create_app(vault)) as c:
        c.post("/login", data={"password": "pw-test"})
        assert '<span class="chip cb-cancelled">✕ cancelled</span>' in c.get("/calendar").text
