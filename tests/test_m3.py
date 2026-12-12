import re
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from cerberus.db import connect
from cerberus.mail.fetch import fetch_new
from cerberus.mail.invites import calendar_texts, parse_invites
from cerberus.pipeline.batch import run_batch
from cerberus.pipeline.extract_batch import run_extract, similar
from cerberus.pipeline.items import parse_zone, plain, validate_item
from cerberus.tasknotes.create import NewItem, align_start, create_task, recurrence_rule
from cerberus.tasknotes.reader import read_tasks
from cerberus.web.app import create_app

from conftest import berlin
from mailfakes import FakeArchiver, FakeRouter, answers, eml, mail

ACCOUNTS = [{"id": 1, "name": "Main", "emailAddress": "me@example.net", "provider": "IMAP", "isEnabled": True,
             "lastSync": "2026-11-29T00:28:24"}]
ICS = """BEGIN:VCALENDAR
METHOD:REQUEST
BEGIN:VEVENT
UID:abc-1
SUMMARY:Project sync [[x]]
DTSTART;TZID=America/New_York:20261203T090000
DTEND;TZID=America/New_York:20261203T100000
LOCATION:Room 4 <b>
END:VEVENT
END:VCALENDAR"""
ICS_REPEAT = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:abc-2
SUMMARY:Language course
DTSTART:20261203T170000Z
DTEND:20261203T183000Z
RRULE:FREQ=WEEKLY;BYDAY=TH;UNTIL=20270630T000000Z
END:VEVENT
END:VCALENDAR"""
ICS_CANCEL = ICS.replace("METHOD:REQUEST", "METHOD:CANCEL")
ICS_ALLDAY = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:abc-3
SUMMARY:Conference
DTSTART;VALUE=DATE:20261210
DTEND;VALUE=DATE:20261212
END:VEVENT
END:VCALENDAR"""
BERLIN = ZoneInfo("Europe/Berlin")


# ---------- plain-code checks ----------

def test_validate_item():
    ref = date(2026, 11, 28)
    it = validate_item({"type": "event", "title": "Call [[Secret]] with `x` <b>Sam</b> https://evil.example/a #tag",
                        "date": "2026-12-03", "start_time": "15:00", "end_time": "14:00", "location": "Room 2.15",
                        "timezone": "EST"}, ref)
    assert it["title"] == "Call Secret with x Sam tag"
    assert (it["start_time"], it["end_time"], it["timezone"]) == ("15:00", None, "America/New_York")
    assert validate_item({"type": "event", "title": "x", "date": "2026-12-03"}, ref) is None        # too short
    assert validate_item({"type": "meeting", "title": "Call", "date": "2026-12-03"}, ref) is None   # unknown type
    assert validate_item({"type": "task", "title": "Pay", "date": "2031-01-01"}, ref)["date"] is None  # too far
    assert validate_item({"type": "task", "title": "Pay", "date": "2026-12-03", "start_time": "25:00"},
                         ref)["start_time"] is None
    assert parse_zone("UTC+2") == "Etc/GMT-2" and parse_zone("Mars/Base") is None
    assert plain("a​ b $= c", 80) == "a b c"


def test_invitations_are_read_without_a_model():
    texts = calendar_texts(eml("<i@x>", ics=ICS))
    assert len(texts) == 1
    (it,) = parse_invites(texts, BERLIN)
    assert it["kind"] == "event" and it["title"] == "Project sync x"
    assert (it["date"], it["start_time"], it["end_time"]) == ("2026-12-03", "15:00", "16:00")   # NY 9:00 → Berlin
    assert it["location"] == "Room 4"
    (rep,) = parse_invites([ICS_REPEAT], BERLIN)
    assert rep["recurrence"] == "DTSTART:20261203;FREQ=WEEKLY;UNTIL=20270630T000000Z;BYDAY=TH"
    assert (rep["start_time"], rep["end_time"]) == ("18:00", "19:30")
    assert parse_invites([ICS_CANCEL], BERLIN)[0]["kind"] == "change"
    allday = parse_invites([ICS_ALLDAY], BERLIN)[0]
    assert allday["start_time"] is None and allday["multi_day_until"] == "2026-12-11"


# ---------- field-filling ----------

def _setup(settings, mails, extract_fn=None):
    con = connect(settings.db_path)
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    fake = FakeArchiver(ACCOUNTS, mails)
    fetch_new(settings, con, fake, now)
    run_batch(settings, con, FakeRouter(lambda s: answers(kind="work", appointment="meeting")
                                        if "meet" in s.lower() or "invite" in s.lower() else answers()), now)
    router = FakeRouter(extract_fn=extract_fn)
    return con, fake, router, now


def test_extract_invitation_first_then_model(settings):
    mails = [mail(1, 1, "2026-11-28T09:00:00", "Invitation: Project sync", "Please meet", ics=ICS),
             mail(2, 1, "2026-11-28T10:00:00", "Coffee", "Can we meet Thursday at 15:00 at Café Example?"),
             mail(3, 1, "2026-11-28T11:00:00", "Hello", "Just saying hi")]
    con, fake, router, now = _setup(settings, mails, lambda p: {"items": [
        {"type": "event", "title": "Coffee at Café Example", "date": "2026-12-03", "start_time": "15:00",
         "end_time": None, "location": "Café Example", "timezone": None}]})
    con.execute("UPDATE accounts SET default_tag='personal'")
    con.commit()
    rep = run_extract(settings, con, router, fake, now)
    assert (rep.mails, rep.items, rep.invitations) == (2, 2, 1)
    rows = {r["mail_id"]: r for r in con.execute("SELECT * FROM incoming")}
    assert rows[1]["source"] == "invitation" and rows[1]["start_time"] == "15:00"
    assert rows[2]["source"] == "model" and rows[2]["tag"] == "personal" and rows[2]["timezone"] == "Europe/Berlin"
    assert len(router.calls) == 1 and "NEWEST MESSAGE" in router.calls[0] and "2026-11-28 (Saturday)" in router.calls[0]
    assert router.unloaded == ["Qwen3.8-Flash-Next"]
    assert run_extract(settings, con, router, fake, now).mails == 0          # nothing twice


def test_extract_waits_for_other_models(settings):
    mails = [mail(2, 1, "2026-11-28T10:00:00", "Coffee", "Can we meet Thursday at 15:00?")]
    con, fake, _, now = _setup(settings, mails)
    router = FakeRouter(states={"OpenJev": "loaded"})
    rep = run_extract(settings, con, router, fake, now)
    assert rep.blocked and router.calls == []
    assert con.execute("SELECT extracted_at FROM mails WHERE id=2").fetchone()[0] is None


def test_nothing_to_add_is_remembered(settings):
    mails = [mail(2, 1, "2026-11-28T10:00:00", "Staff news", "Let's all meet our goals!")]
    con, fake, router, now = _setup(settings, mails)
    run_extract(settings, con, router, fake, now)
    assert con.execute("SELECT extract_result FROM mails WHERE id=2").fetchone()[0] == "nothing to add"


# ---------- writing new files ----------

def test_create_event_and_task_files(vault):
    con = connect(vault.db_path)
    now = berlin(2026, 11, 29, 10, 0)
    rel = create_task(vault, con, NewItem("event", 'Dinner: "Maria\'s" birthday', date(2026, 12, 4),
                                          datetime(2026, 1, 1, 20, 30).time(), datetime(2026, 1, 1, 23, 0).time(),
                                          ["personal"], location="At home", extra={"created_by": "cerberus"}), now)
    rel2 = create_task(vault, con, NewItem("task", "Pay invoice 2026-1184", date(2026, 12, 15), tags=["freelance"]), now)
    rel3 = create_task(vault, con, NewItem("task", "Pay invoice 2026-1184"), now)
    assert rel3.endswith("Pay invoice 2026-1184 (2).md")
    tasks = {t.rel: t for t in read_tasks(vault).tasks}
    ev = tasks[rel]
    assert ev.title == 'Dinner: "Maria\'s" birthday'
    assert ev.scheduled == datetime(2026, 12, 4, 20, 30) and ev.time_estimate == 150
    assert ev.tags == ["task", "event", "personal"] and ev.fields["location"] == "At home"
    assert ev.fields["created_by"] == "cerberus"
    t = tasks[rel2]
    assert t.due == date(2026, 12, 15) and t.scheduled is None and t.tags == ["task", "freelance"]


def test_recurrence_rule():
    assert recurrence_rule(date(2026, 12, 3), "weekly") == "DTSTART:20261203;FREQ=WEEKLY;BYDAY=TH"
    assert recurrence_rule(date(2026, 12, 3), "WEEKLY", ["MO", "WE"], date(2027, 6, 30)) == \
        "DTSTART:20261203;FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20270630"
    assert recurrence_rule(date(2026, 10, 20), "YEARLY") == "DTSTART:20261020;FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=20"


# ---------- web: Incoming and editing ----------

@pytest.fixture
def web(vault):
    mails = [mail(2, 1, "2026-11-28T10:00:00", "Coffee", "Can we meet Thursday at 9:00 New York time?")]
    con, fake, router, now = _setup(vault, mails, lambda p: {"items": [
        {"type": "event", "title": "Call with Sam", "date": "2026-12-03", "start_time": "09:00", "end_time": "09:30",
         "location": None, "timezone": "EST"}]})
    run_extract(vault, con, router, fake, now)
    con.close()
    with TestClient(create_app(vault), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        yield c


def test_incoming_shows_overlap_and_adds_with_timezone(web, vault):
    page = web.get("/incoming").text
    assert "Call with Sam" in page and "America/New_York" in page
    assert "Dentist 15:00–15:45 (in TaskNotes)" in page          # 9:00 New York = 15:00 Berlin
    r = web.post("/incoming/1/add", data={"kind": "event", "title": "Call with Sam", "day": "2026-12-03",
                                          "start": "09:00", "end": "09:30", "tz": "America/New_York",
                                          "tags": "work", "location": ""})
    assert r.status_code == 303 and "Added" in r.headers["location"]
    t = next(t for t in read_tasks(vault).tasks if t.title == "Call with Sam")
    assert t.scheduled == datetime(2026, 12, 3, 15, 0) and t.time_estimate == 30
    assert t.fields["cerberus_id"] == "c-000001" and t.fields["subject"] == "Coffee"
    assert t.fields["to"] == "me@example.net" and t.fields["source"] == "email: Main"
    assert "Waiting for me <span class=\"count\">0" in web.get("/incoming").text


def test_add_takes_several_tags(web, vault):
    page = web.get("/incoming").text
    assert 'data-tags placeholder="one or more: work personal"' in page          # the field says it takes several
    web.post("/incoming/1/add", data={"kind": "event", "title": "Call with Sam", "day": "2026-12-03", "start": "09:00",
                                      "end": "09:30", "tz": "Europe/Berlin", "tags": "work lab, Project-X",
                                      "location": ""})
    t = next(t for t in read_tasks(vault).tasks if t.title == "Call with Sam")
    assert t.tags == ["task", "event", "work", "lab", "Project-X"]


def test_reject_and_undo(web, vault):
    web.post("/incoming/1/reject")
    con = connect(vault.db_path)
    assert con.execute("SELECT status FROM incoming WHERE id=1").fetchone()[0] == "rejected"
    web.post("/incoming/1/undo")
    assert con.execute("SELECT status FROM incoming WHERE id=1").fetchone()[0] == "new"


def _tid(vault, title):
    t = next(t for t in read_tasks(vault).tasks if t.title == title)
    return t.id, t.file_hash


def test_edit_toggle_and_conflict(web, vault):
    tid, h = _tid(vault, "Pay invoice")
    r = web.post(f"/task/{tid}/edit", data={"file_hash": h, "title": "Pay invoice 1184", "due_day": "2026-12-20",
                                            "tags": "freelance money", "status": "open"})
    assert "Saved" in r.headers["location"]
    t = next(t for t in read_tasks(vault).tasks if t.rel == "Tasks/Pay invoice.md")
    assert t.title == "Pay invoice 1184" and t.due == date(2026, 12, 20) and t.tags == ["task", "freelance", "money"]
    r = web.post(f"/task/{tid}/toggle", data={"file_hash": h})                       # stale hash
    assert "changed%20in%20the%20meantime" in r.headers["location"]
    web.post(f"/task/{tid}/toggle", data={"file_hash": t.file_hash})
    t = next(t for t in read_tasks(vault).tasks if t.rel == "Tasks/Pay invoice.md")
    assert t.status == "done" and t.completed_date is not None


def test_done_on_a_repeat_ticks_the_date_shown(web, vault):
    tid, h = _tid(vault, "Language course")                       # scheduled 2026-11-19T18:00, weekly on Thursday
    r = web.post(f"/task/{tid}/toggle", data={"occ": "2026-11-19", "file_hash": h})
    assert "done%20on%202026-11-19" in r.headers["location"]
    course = next(t for t in read_tasks(vault).tasks if t.title == "Language course")
    assert date(2026, 11, 19) in course.complete_instances
    assert course.scheduled == datetime(2026, 11, 26, 18, 0)                       # moved on to the next open date
    web.post(f"/task/{tid}/toggle", data={"occ": "2026-11-19", "file_hash": course.file_hash})   # undo the tick
    course = next(t for t in read_tasks(vault).tasks if t.title == "Language course")
    assert date(2026, 11, 19) not in course.complete_instances
    assert course.scheduled == datetime(2026, 11, 19, 18, 0)                       # back to that date


def test_cancel_and_move_one_date_keeps_the_series(web, vault):
    tid, h = _tid(vault, "Language course")
    web.post(f"/task/{tid}/skip", data={"occ": "2026-11-19", "file_hash": h})
    course = next(t for t in read_tasks(vault).tasks if t.title == "Language course")
    assert date(2026, 11, 19) in course.skipped_instances
    assert course.scheduled == datetime(2026, 11, 26, 18, 0)                       # moved on to the next open date
    assert course.recurrence.startswith("DTSTART:20261105;FREQ=WEEKLY;BYDAY=TH")   # series unchanged
    r = web.post(f"/task/{tid}/move", data={"occ": "2026-12-03", "new_day": "2026-12-04", "file_hash": course.file_hash})
    assert "Moved" in r.headers["location"]
    tasks = read_tasks(vault).tasks
    course = next(t for t in tasks if t.title == "Language course" and t.recurrence)
    copy = next(t for t in tasks if t.title == "Language course" and not t.recurrence)
    assert date(2026, 12, 3) in course.skipped_instances
    assert copy.scheduled == datetime(2026, 12, 4, 18, 0) and copy.time_estimate == 90
    assert copy.fields["moved_from"] == "2026-12-03" and "event" in copy.tags


def test_new_repeat_and_until(web, vault):
    r = web.post("/new", data={"kind": "event", "title": "Team meeting", "day": "2026-12-07", "start": "10:00",
                               "end": "11:00", "repeat": "WEEKLY", "weekdays": ["MO"], "tags": "lab",
                               "back_to": "recurring"})
    assert "Created" in r.headers["location"]
    t = next(t for t in read_tasks(vault).tasks if t.title == "Team meeting")
    assert t.recurrence == "DTSTART:20261207;FREQ=WEEKLY;BYDAY=MO" and t.scheduled == datetime(2026, 12, 7, 10, 0)
    web.post(f"/task/{t.id}/until", data={"until_day": "2027-03-01", "file_hash": t.file_hash})
    t = next(t for t in read_tasks(vault).tasks if t.title == "Team meeting")
    assert re.search(r"UNTIL=20270301$", t.recurrence)
    assert "every Monday at 10:00, until 2027-03-01" in web.get("/recurring").text


def test_details_has_actions_but_hover_does_not(web, vault):
    tid, _ = _tid(vault, "Language course")
    assert "Cancel 2026-12-10 only" in web.get(f"/details/{tid}?from=calendar&occ=2026-12-10").text
    assert "Cancel" not in web.get(f"/details/{tid}?from=calendar&occ=2026-12-10&hover=1").text


def test_similar_titles():
    assert similar("Complete LMS online course: Fire safety", "Complete online course: Fire safety")
    assert similar("Complete online course: Fire safety", "Complete the e-learning online course: Fire safety")
    # the same frame around different names is not the same thing
    assert not similar("Complete online course: Informationssicherheit an der Klinik",
                       "Complete online course: Alarmierung/Katastrophenschutz an der Klinik")
    assert not similar("Complete online course: Fire safety", "Complete online course: Data protection")


def test_repeated_reminders_become_repeats(settings):
    # separate reminder mails (not one conversation): the same course again is a repeat, another course is not
    mails = [mail(i, 1, f"2026-11-2{i}T10:00:00", f"Course reminder {'ABC'[i - 5]}",
                  f"Please meet the deadline, reminder {i}") for i in (5, 6, 7)]
    fire = iter(["Complete online course: Fire safety", "Complete the e-learning online course: Fire safety",
                 "Complete online course: Fire safety"])

    def task(title):
        return {"type": "task", "title": title, "date": "2026-12-01", "start_time": None, "end_time": None,
                "location": None, "timezone": None}
    con, fake, router, now = _setup(settings, mails, lambda p: {"items": [
        task(next(fire)), task("Complete online course: Data protection")]})
    rep = run_extract(settings, con, router, fake, now)
    assert len(router.calls) == 3 and rep.items == 2
    rows = con.execute("SELECT status, reason FROM incoming ORDER BY id").fetchall()
    assert [r["status"] for r in rows] == ["new", "new", "repeat", "repeat", "repeat", "repeat"]
    assert [r["reason"] for r in rows[2:4]] == ["same as proposal #1 (new)", "same as proposal #2 (new)"]


# ---------- conversations: the newest mail decides ----------

def _event(title, day, start):
    return {"type": "event", "title": title, "date": day, "start_time": start, "end_time": None, "location": None,
            "timezone": None}


def _thesis(prompt):
    """The model's answer as it would read the conversation: the final agreed time."""
    newest = prompt.split("NEWEST MESSAGE:")[1]
    if "Tuesday" in newest or "see you" in newest:
        return {"items": [_event("Online interview about the thesis", "2026-12-01", "15:30")]}
    return {"items": [_event("Meeting about a potential thesis", "2026-11-30", "14:00")]}


def test_conversation_is_read_once_from_its_newest_mail(settings):
    mails = [mail(1, 1, "2026-11-26T10:00:00", "Potential thesis", "Can we meet on Monday 30 Nov at 14:00?"),
             mail(2, 1, "2026-11-26T11:00:00", "Re: Potential thesis", "Monday is bad. Can we meet Tuesday at 15:30?",
                  in_reply_to="<m1@example.org>"),
             mail(3, 1, "2026-11-26T13:00:00", "Re: Potential thesis", "Fine, see you then, we meet online.",
                  in_reply_to="<m2@example.org>")]
    con, fake, router, now = _setup(settings, mails, _thesis)
    rep = run_extract(settings, con, router, fake, now)
    assert len(router.calls) == 1                       # one model call for the whole conversation
    prompt = router.calls[0]
    assert "EARLIER MESSAGES OF THIS CONVERSATION" in prompt
    assert prompt.index("Monday 30 Nov") < prompt.index("Tuesday at 15:30") < prompt.index("NEWEST MESSAGE")
    rows = con.execute("SELECT mail_id, status, date, start_time FROM incoming").fetchall()
    assert [tuple(r) for r in rows] == [(3, "new", "2026-12-01", "15:30")]
    assert rep.together == 2
    assert con.execute("SELECT extract_result FROM mails WHERE id=1").fetchone()[0] == \
        "read together with the later mail #3 of this conversation"


def _arrive(settings, con, fake, new_mails, now):
    for m in new_mails:
        fake.mails[m["list"]["id"]] = m
    fetch_new(settings, con, fake, now)
    run_batch(settings, con, FakeRouter(lambda s: answers(kind="work", appointment="meeting")), now)


def test_later_mail_replaces_what_still_waits(settings):
    first = [mail(1, 1, "2026-11-26T10:00:00", "Potential thesis", "Can we meet on Monday 30 Nov at 14:00?"),
             mail(4, 1, "2026-11-26T10:30:00", "Lab budget", "Please send me the budget by 4 Dec, then we meet.")]

    def model(prompt):
        if "Lab budget" in prompt:
            return {"items": [{"type": "task", "title": "Send the lab budget", "date": "2026-12-04",
                               "start_time": None, "end_time": None, "location": None, "timezone": None}]}
        return _thesis(prompt)
    con, fake, router, now = _setup(settings, first, model)
    run_extract(settings, con, router, fake, now)
    assert [r[0] for r in con.execute("SELECT status FROM incoming ORDER BY id")] == ["new", "new"]
    # hours later the reply arrives: the agreed time replaces the waiting proposal; the other conversation stays
    _arrive(settings, con, fake, [mail(2, 1, "2026-11-26T11:00:00", "Re: Potential thesis",
                                       "Monday is bad. Can we meet Tuesday at 15:30?", in_reply_to="<m1@example.org>")], now)
    rep = run_extract(settings, con, router, fake, now)
    assert rep.replaced == 1
    rows = {r["id"]: r for r in con.execute("SELECT * FROM incoming")}
    assert rows[1]["status"] == "replaced" and rows[1]["replaced_by"] == 3
    assert rows[2]["status"] == "new" and rows[3]["status"] == "new"
    # the confirmation gives the same appointment again (other words): a repeat, nothing replaced
    _arrive(settings, con, fake, [mail(3, 1, "2026-11-26T13:00:00", "Re: Potential thesis",
                                       "Fine, see you then.", in_reply_to="<m2@example.org>")], now)
    router.extract_fn = lambda p: {"items": [_event("Thesis interview (online)", "2026-12-01", "15:30")]}
    rep = run_extract(settings, con, router, fake, now)
    assert rep.items == 0 and rep.replaced == 0
    assert con.execute("SELECT status FROM incoming WHERE id=4").fetchone()[0] == "repeat"
    # the web page lists what was replaced, and Undo brings it back
    with TestClient(create_app(settings), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        assert "Replaces earlier proposals from this conversation" in c.get("/incoming").text
        c.post("/incoming/1/undo")
    assert con.execute("SELECT status, replaced_by FROM incoming WHERE id=1").fetchone()[:] == ("new", None)


def test_handled_proposals_and_invitations_are_never_replaced(settings):
    first = [mail(1, 1, "2026-11-26T10:00:00", "Potential thesis", "Can we meet on Monday 30 Nov at 14:00?",
                  ics=ICS)]
    con, fake, router, now = _setup(settings, first, _thesis)
    run_extract(settings, con, router, fake, now)                  # the invitation, no model
    con.execute("UPDATE incoming SET status='rejected' WHERE id=1")
    _arrive(settings, con, fake, [mail(2, 1, "2026-11-26T11:00:00", "Re: Potential thesis",
                                       "Monday is bad. Can we meet Tuesday at 15:30?", in_reply_to="<m1@example.org>")], now)
    con.execute("UPDATE incoming SET status='new' WHERE id=1")     # an invitation that still waits
    run_extract(settings, con, router, fake, now)
    assert con.execute("SELECT status FROM incoming WHERE id=1").fetchone()[0] == "new"


def _task(title):
    return {"type": "task", "title": title, "date": "2026-12-01", "start_time": None, "end_time": None,
            "location": None, "timezone": None}


def test_one_conversation_with_several_tasks_due_the_same_day(settings):
    courses = ["Fire safety", "Data protection", "Screen work"]
    first = [mail(5, 1, "2026-11-25T08:00:00", "Course reminder", "Please meet the deadline: 3 courses open")]
    con, fake, router, now = _setup(settings, first, lambda p: {"items": [
        _task(f"Complete online course: {c}") for c in courses]})
    run_extract(settings, con, router, fake, now)
    # the next reminder lists only the two courses still open
    _arrive(settings, con, fake, [mail(6, 1, "2026-11-26T08:00:00", "Course reminder",
                                       "Please meet the deadline: 2 courses open")], now)
    router.extract_fn = lambda p: {"items": [_task(f"Complete the online course: {c}") for c in courses[1:]]}
    run_extract(settings, con, router, fake, now)
    rows = con.execute("SELECT status, reason FROM incoming ORDER BY id").fetchall()
    assert [r["status"] for r in rows] == ["replaced", "new", "new", "repeat", "repeat"]   # same date ≠ same task
    assert rows[0]["reason"] == "replaced by the later mail #6 of this conversation (see #2)"


# ---------- repeats: the last Friday of every month ----------

def test_monthly_on_a_weekday():
    rule = recurrence_rule(date(2026, 11, 29), "MONTHLY", ["FR"], position=-1)
    assert rule == "DTSTART:20261129;FREQ=MONTHLY;BYDAY=-1FR"
    assert align_start(rule) == ("DTSTART:20261225;FREQ=MONTHLY;BYDAY=-1FR", date(2026, 12, 25))
    assert recurrence_rule(date(2026, 11, 12), "MONTHLY", position=2) == "DTSTART:20261112;FREQ=MONTHLY;BYDAY=2TH"
    with pytest.raises(ValueError):
        recurrence_rule(date(2026, 11, 12), "MONTHLY", position=7)


def test_new_last_friday_of_the_month(web, vault):
    r = web.post("/new", data={"kind": "task", "title": "Monthly report", "day": "2026-11-29", "repeat": "MONTHLY",
                               "monthly": "weekday", "nth": "-1", "nthday": "FR", "ends": "never",
                               "back_to": "recurring"})
    assert "first%20date%20Fri%2025%20Dec%202026" in r.headers["location"]
    t = next(t for t in read_tasks(vault).tasks if t.title == "Monthly report")
    assert t.recurrence == "DTSTART:20261225;FREQ=MONTHLY;BYDAY=-1FR" and t.scheduled == date(2026, 12, 25)
    assert t.due is None                                   # a repeat is anchored on `scheduled`, like in TaskNotes
    assert "every month on the last Friday" in web.get("/recurring").text


# ---------- the New form: only what fits, and a preview of exactly what will be written ----------

def _preview(web, **data):
    return re.sub(r"\s+", " ", web.post("/new/preview", data=data).text)


def test_new_form_preview(web):
    p = _preview(web, kind="event", title="Dentist", day="2026-12-03", start="15:00", end="15:45")
    assert "Event</b> “Dentist”, on Thu 3 Dec 2026, 15:00–15:45." in p and "File: TaskNotes/Tasks/Dentist (2).md" in p
    p = _preview(web, kind="task", title="Tax return")
    assert "Task</b> “Tax return”, no deadline." in p
    p = _preview(web, kind="event", title="Lab meeting", repeat="WEEKLY", day="2026-11-29", interval="2",
                 weekdays=["MO", "WE"], start="10:00", end="11:00", ends="on", until="2027-02-01")
    assert "every 2 weeks on Monday and Wednesday, 10:00–11:00, until 2027-02-01." in p
    assert "First dates: Mon 30 Nov 2026 · Wed 2 Dec 2026 · Mon 14 Dec 2026 · Wed 16 Dec 2026" in p
    assert "Sun 29 Nov 2026 doesn&#39;t fit the pattern, so the first date is Mon 30 Nov 2026." in p
    # what doesn't fit the choice is ignored: weekdays sent along with "daily", an end time for a task
    p = _preview(web, kind="task", title="Water plants", repeat="DAILY", day="2026-11-30", weekdays=["FR"],
                 start="08:00", end="09:00", monthly="weekday", nth="-1")
    assert "every day at 08:00." in p
    p = _preview(web, kind="event", title="Rent", repeat="MONTHLY", day="2026-01-31", monthly="day")
    assert "every month on day 31 (all day)" in p and "Months without a day 31 are left out." in p
    assert "An event needs a date." in _preview(web, kind="event", title="x")
    assert "The end date is before the first date." in _preview(web, kind="event", title="x", repeat="DAILY",
                                                                day="2026-12-01", ends="on", until="2026-11-01")


def test_new_form_keeps_input_after_an_error_and_shows_only_fitting_parts(web, vault):
    page = web.get("/new?kind=event&repeat=WEEKLY&back_to=recurring").text
    assert '<option value="WEEKLY" selected>' in page and 'src="/static/new.js?v=' in page
    assert 'data-repeat="WEEKLY"' in page and 'data-kind="task" data-repeat="once">Deadline' in page
    r = web.post("/new", data={"kind": "event", "title": "Choir", "repeat": "WEEKLY", "day": "",
                               "weekdays": ["TU"], "back_to": "recurring"})
    assert r.status_code == 200 and "Not created: choose the first date" in r.text
    assert 'value="Choir"' in r.text and 'value="TU" checked' in r.text
    assert not [t for t in read_tasks(vault).tasks if t.title == "Choir"]


def test_source_is_the_account_or_my_own_channel(web, vault):
    from cerberus.web.incoming_routes import source_of
    assert source_of({"source": "model", "account_name": "Work archive", "account_address": "w@example.org"}) == \
        "email: Work archive"
    assert source_of({"source": "model", "account_name": "", "account_address": "w@example.org"}) == \
        "email: w@example.org"
    assert source_of({"source": "telegram", "account_name": None, "account_address": None}) == "telegram-bot"
    web.post("/new", data={"kind": "task", "title": "Call the bank", "back_to": "tasks"})
    assert next(t for t in read_tasks(vault).tasks if t.title == "Call the bank").fields["source"] == "cerberus-web"


def test_cancelled_is_offered_as_spelled_in_tasknotes(web, vault):
    tid, _ = _tid(vault, "Dentist")
    page = web.get(f"/details/{tid}?from=calendar").text
    assert "<option>Cancelled</option>" in page and "<option>cancelled</option>" not in page
