"""The New form's time zone (7 Dec): times typed in another zone are written in the default zone (Berlin), as
Incoming's Add does; a fresh form follows the Calendar's zone."""

import re
from datetime import datetime
from urllib.parse import unquote

from cerberus.tasknotes.reader import read_tasks

from test_m3 import _tid, web  # noqa: F401  (web: the fixture)


def _task(vault, title):
    return next(t for t in read_tasks(vault).tasks if t.title == title)


def _preview(web, **data):
    return re.sub(r"\s+", " ", web.post("/new/preview", data=data).text)


def test_an_event_in_athens_time_is_written_in_berlin_time(web, vault):
    r = web.post("/new", data={"kind": "event", "title": "Doctor in Athens", "day": "2026-12-10", "start": "15:00",
                               "end": "16:00", "tz": "Europe/Athens", "back_to": "calendar"})
    assert "times converted from Europe/Athens" in unquote(r.headers["location"])
    t = _task(vault, "Doctor in Athens")
    assert t.scheduled == datetime(2026, 12, 10, 14, 0) and t.time_estimate == 60


def test_a_deadline_in_new_york_time_moves_to_the_next_day_in_berlin(web, vault):
    web.post("/new", data={"kind": "task", "title": "Send the form", "day": "2026-12-10", "start": "18:30",
                           "tz": "America/New_York", "back_to": "tasks"})
    assert _task(vault, "Send the form").due == datetime(2026, 12, 11, 0, 30)


def test_no_time_or_the_default_zone_means_no_conversion(web, vault):
    web.post("/new", data={"kind": "event", "title": "Name day", "day": "2026-12-10", "tz": "Asia/Tokyo"})
    web.post("/new", data={"kind": "event", "title": "Lab talk", "day": "2026-12-10", "start": "15:00",
                           "tz": "Europe/Berlin"})
    assert _task(vault, "Name day").scheduled == datetime(2026, 12, 10).date()
    assert _task(vault, "Lab talk").scheduled == datetime(2026, 12, 10, 15, 0)
    assert "Unknown time zone" in _preview(web, kind="event", title="x", day="2026-12-10", start="10:00",
                                           tz="Mars/Olympus")


def test_the_preview_shows_both_times(web):
    p = _preview(web, kind="event", title="Doctor", day="2026-12-10", start="15:00", end="16:00", tz="Europe/Athens")
    assert "on Thu 10 Dec 2026, 15:00–16:00 (Europe/Athens time)." in p
    assert "In TaskNotes (Europe/Berlin): Thu 10 Dec 2026, 14:00–15:00." in p


def test_a_weekly_series_in_athens_is_converted(web, vault):
    p = _preview(web, kind="event", title="Greek lesson", repeat="WEEKLY", day="2026-12-07", weekdays=["MO"],
                 start="18:00", end="19:00", tz="Europe/Athens")
    assert "In TaskNotes (Europe/Berlin): at 17:00–18:00." in p and "changes its clocks" not in p
    web.post("/new", data={"kind": "event", "title": "Greek lesson", "repeat": "WEEKLY", "day": "2026-12-07",
                           "weekdays": ["MO"], "start": "18:00", "end": "19:00", "tz": "Europe/Athens"})
    t = _task(vault, "Greek lesson")
    assert t.recurrence == "DTSTART:20261207;FREQ=WEEKLY;BYDAY=MO" and t.scheduled == datetime(2026, 12, 7, 17, 0)


def test_a_series_that_lands_on_another_day_in_berlin_is_refused(web, vault):
    r = web.post("/new", data={"kind": "event", "title": "Night call", "repeat": "WEEKLY", "day": "2026-12-07",
                               "weekdays": ["MO"], "start": "00:30", "tz": "Europe/Athens"})
    assert r.status_code == 200 and "this is on another day: enter the repeat in Europe/Berlin time" in r.text
    assert not [t for t in read_tasks(vault).tasks if t.title == "Night call"]


def test_new_york_repeats_warn_about_other_clock_change_dates(web):
    p = _preview(web, kind="event", title="Team call", repeat="WEEKLY", day="2026-12-07", weekdays=["MO"],
                 start="10:00", tz="America/New_York")
    assert "America/New_York changes its clocks on other dates than Europe/Berlin" in p


def test_a_fresh_form_follows_the_calendar_and_a_shown_again_one_keeps_the_choice(web, vault):
    page = web.get("/new?kind=event").text
    assert "data-follow-calendar" in page and "<option selected>Europe/Berlin</option>" in page
    r = web.post("/new", data={"kind": "event", "title": "", "day": "2026-12-10", "start": "10:00",
                               "tz": "Asia/Tokyo"})
    assert "data-follow-calendar" not in r.text and "<option selected>Asia/Tokyo</option>" in r.text
    tid, _ = _tid(vault, "Language course")                             # Change repeat: its stored Berlin times
    assert 'name="tz"' not in web.get(f"/task/{tid}/repeat?back_to=recurring").text
