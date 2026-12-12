"""M7: who an event or task is with — person notes from my message archiver's contacts, on proposals, in Incoming
(web and bot), written as `people: ["[[Name]]"]`, editable, and filled once for proposals already waiting."""

import argparse
from datetime import datetime, timezone

from cerberus import cli, people as people_mod
from cerberus.api import tools
from cerberus.bot.bot import Bot
from cerberus.chats.archiver import ChatArchiverError
from cerberus.chats.fetch import fetch_chats
from cerberus.db import connect
from cerberus.pipeline.batch import run_batch
from cerberus.pipeline.chat_jobs import create_job, run_chat_jobs
from cerberus.pipeline.extract_batch import run_extract
from cerberus.people import People
from cerberus.tasknotes.create import task_people
from cerberus.tasknotes.reader import read_tasks

from mailfakes import FakeArchiver, FakeRouter, answers, mail
from test_bot_review import _incoming
from test_m3 import ACCOUNTS, web  # noqa: F401  (web: one proposal "Call with Sam" from a mail, logged in)
from test_m4 import ClientApi, FakeTG, _msg, _press, api  # noqa: F401
from test_m5 import NOW, _archive

NOTES = {"sam@example.org": ["Sam Example"], "anna@example.org": ["Anna Example"], "bob@example.org": ["Sam Example"],
         "me@example.net": ["Me Myself"], "me@home.example": ["Me Myself"],
         "id-10": ["Anna Example"], "+491700000002": ["Bob Example"]}


class FakeLookup:
    def __init__(self, notes=NOTES, fail=False):
        self.notes, self.fail, self.calls = notes, fail, []

    def person_notes(self, values):
        self.calls.append(list(values))
        if self.fail:
            raise ChatArchiverError("/api/person: URLError")
        return {v: self.notes[v] for v in values if v in self.notes}


def _mail_row(settings, **kw):
    m = mail(7, 1, "2026-11-28T10:00:00", "Planning", "Can we meet Thursday at 9:00?", **kw)
    con = connect(settings.db_path)
    from cerberus.mail.fetch import fetch_new
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, [m]), datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc))
    return con, con.execute("SELECT * FROM mails WHERE id=7").fetchone()


def test_a_mails_people_are_sender_to_cc_with_a_note_never_me(settings):
    con, row = _mail_row(settings, sender="Sam Example <sam@example.org>",
                         to="me@example.net, anna@example.org, bob@example.org, me@home.example, x@example.org")
    fake = FakeLookup()
    lookup = People(settings, con, client=fake)
    # my own account address is never asked; my own note (through another address of mine) is left out; Sam once
    assert lookup.of_mail(row) == ["Sam Example", "Anna Example"]
    assert "me@example.net" not in fake.calls[0]                         # (calls[1]: my own, to find my note)
    assert lookup.of_mail(row) == ["Sam Example", "Anna Example"] and len(fake.calls) == 2   # asked once per run


def test_chats_direct_the_other_person_group_who_wrote(settings):
    con = connect(settings.db_path)
    fetch_chats(settings, con, _archive(), NOW)
    run_batch(settings, con, FakeRouter(lambda s: answers(kind="personal", appointment="event")), NOW)

    def model(p):
        if '"Anna"' in p:
            return {"items": [{"type": "event", "title": "Dinner with Anna", "date": "2026-12-05", "start_time": "19:30",
                               "end_time": None, "location": None, "timezone": None, "cancelled": False}]}
        return {"items": [{"type": "event", "title": "Team BBQ", "date": "2026-12-06", "start_time": "13:00",
                           "end_time": None, "location": None, "timezone": None, "cancelled": False}]}
    run_extract(settings, con, FakeRouter(extract_fn=model), None, NOW, people=People(settings, con, client=FakeLookup()))
    got = {r["title"]: r["people"] for r in con.execute("SELECT title, people FROM incoming")}
    assert got == {"Dinner with Anna": '["Anna Example"]', "Team BBQ": '["Bob Example"]'}   # not Promo, not me


def test_the_archiver_failing_means_no_people_and_still_proposals(settings):
    con = connect(settings.db_path)
    fetch_chats(settings, con, _archive(), NOW)
    run_batch(settings, con, FakeRouter(lambda s: answers(kind="personal", appointment="event")), NOW)
    fake = FakeLookup(fail=True)
    item = {"type": "event", "title": "Dinner", "date": "2026-12-05", "start_time": "19:30", "end_time": None,
            "location": None, "timezone": None, "cancelled": False}
    run_extract(settings, con, FakeRouter(extract_fn=lambda p: {"items": [item]}), None, NOW,
                people=People(settings, con, client=fake))
    assert [r[0] for r in con.execute("SELECT people FROM incoming")] == [None, None]
    assert len(fake.calls) == 1                                            # one failure switches it off for the run


def test_incoming_shows_and_adds_the_people(web, vault):
    con = connect(vault.db_path)
    con.execute("UPDATE incoming SET people='[\"Sam Example\"]' WHERE id=1")
    con.commit()
    page = web.get("/incoming").text
    assert 'name="people" list="people-list" data-projects value="Sam Example"' in page
    assert '<option value="Sam Example">' in page
    web.post("/incoming/1/add", data={"kind": "event", "title": "Call with Sam", "day": "2026-12-03", "start": "09:00",
                                      "end": "", "tz": "Europe/Berlin", "tags": "", "location": "",
                                      "people": "Sam Example, [[Anna Example]]"})
    text = next(vault.tasknotes_dir.rglob("Call with Sam.md")).read_text()
    assert 'people:\n  - "[[Sam Example]]"\n  - "[[Anna Example]]"' in text


def test_the_details_panel_and_the_new_form_set_and_clear_people(web, vault):
    web.post("/new", data={"kind": "task", "title": "Lunch planning", "day": "2026-12-20", "repeat": "",
                           "tags": "", "people": "Anna Example", "back_to": "tasks"})
    t = next(t for t in read_tasks(vault).tasks if t.title == "Lunch planning")
    assert task_people(t) == ["Anna Example"]
    assert "Anna Example" in web.get(f"/details/{t.id}").text
    base = {"file_hash": t.file_hash, "title": "Lunch planning", "due_day": "2026-12-20", "tags": "", "status": "open",
            "has_projects": "1", "has_people": "1"}
    web.post(f"/task/{t.id}/edit", data={**base, "people": "Anna Example, Sam Example"})
    t = next(t for t in read_tasks(vault).tasks if t.title == "Lunch planning")
    assert task_people(t) == ["Anna Example", "Sam Example"]
    web.post(f"/task/{t.id}/edit", data={**base, "file_hash": t.file_hash, "people": ""})
    assert "people" not in next(t for t in read_tasks(vault).tasks if t.title == "Lunch planning").fields


def test_the_bot_shows_and_adds_the_people_and_a_correction_keeps_them(api, vault):
    con, ids = _incoming(vault)
    sam = ids["Call with Sam"]
    con.execute("UPDATE incoming SET people='[\"Sam Example\", \"Anna Example\"]' WHERE id=?", (sam,))
    con.commit()
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("/incoming"))
    assert "👥 Sam Example, Anna Example" in tg.sent[-1]["text"]
    # a correction (as the bot's Edit makes it) keeps them
    create_job(con, "at 10:00", sent_at=datetime.now(timezone.utc), corrects=sam)
    item = {"type": "event", "title": "Call with Sam", "date": "2026-12-03", "start_time": "10:00", "end_time": None,
            "location": None, "timezone": None, "cancelled": False}
    run_chat_jobs(vault, con, FakeRouter(extract_fn=lambda p: {"items": [item]}), datetime.now(timezone.utc))
    new = con.execute("SELECT id, people FROM incoming WHERE title='Call with Sam' AND status='new'").fetchone()
    assert new["people"] == '["Sam Example", "Anna Example"]'
    bot.handle(_press(f"ia:{new['id']}", tg.sent[-1]["id"]))
    text = next(vault.tasknotes_dir.rglob("Call with Sam.md")).read_text()
    assert 'people:\n  - "[[Sam Example]]"\n  - "[[Anna Example]]"' in text


def test_the_llm_tools_see_and_set_people(web, vault):
    con = connect(vault.db_path)
    con.execute("UPDATE incoming SET people='[\"Sam Example\"]' WHERE id=1")
    con.commit()
    listed = tools.list_incoming(vault, con)
    items = listed.get("proposals") or listed.get("items")
    assert items[0]["people"] == ["Sam Example"]
    out = tools.add(vault, con, 1, people=["Anna Example"])
    assert 'people:\n  - "[[Anna Example]]"' in (vault.tasknotes_dir / out["entry_path"]).read_text()


def test_fill_people_once_for_what_waits(web, vault, monkeypatch):
    con = connect(vault.db_path)
    con.execute("INSERT INTO incoming(mail_id, source, kind, title, status, created_at) "
                "SELECT mail_id, source, kind, 'Already added', 'added', created_at FROM incoming WHERE id=1")
    con.commit()
    monkeypatch.setattr(people_mod, "lookup_client", lambda s: FakeLookup())
    assert cli.cmd_fill_people(vault, argparse.Namespace(dry_run=True)) == 0
    assert con.execute("SELECT people FROM incoming WHERE id=1").fetchone()[0] is None            # dry run
    assert cli.cmd_fill_people(vault, argparse.Namespace(dry_run=False)) == 0
    got = dict(con.execute("SELECT title, people FROM incoming").fetchall())
    assert got == {"Call with Sam": '["Sam Example"]', "Already added": None}                  # added: untouched
