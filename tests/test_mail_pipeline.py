import json
from datetime import datetime, timezone

import pytest

from cerberus.db import connect, get_meta
from cerberus.llm.decide import build_state, load_questions
from cerberus.llm.evaluate import CHAT_FIXTURES, FIXTURES, question_sets, run_eval
from cerberus.mail.fetch import fetch_new
from cerberus.pipeline.batch import run_batch
from cerberus.pipeline.rules import classify

from mailfakes import FakeArchiver, FakeRouter, answers, mail

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
ACCOUNTS = [{"id": 1, "name": "Main", "emailAddress": "me@example.net", "provider": "IMAP", "isEnabled": True,
             "lastSync": "2026-11-29T00:28:24.529681"},
            {"id": 2, "name": "Work", "emailAddress": "me@work.example", "provider": "IMAP", "isEnabled": True,
             "lastSync": "2026-11-29T00:28:00"}]
LONG = "Can we meet Tuesday at 14:00 in room 2.15 to go through the draft? " * 3


@pytest.fixture
def mails():
    return [
        mail(10, 1, "2026-11-27T09:00:00", "Draft review", LONG, message_id="<root@example.org>"),
        mail(11, 1, "2026-11-27T10:00:00", "Re: Draft review", "ok 3pm works", sender="Me <me@example.net>",
             to="sam@example.org", in_reply_to="<root@example.org>", refs="<root@example.org>", outgoing=True),
        mail(12, 2, "2026-11-27T09:00:05", "Draft review", LONG, message_id="<root@example.org>"),   # same Message-ID
        mail(13, 2, "2026-11-27T11:00:00", "Fwd: Draft review",
             "---------- Forwarded message ---------\nFrom: Sam\n\n" + LONG, message_id="<fwd@example.net>"),
        mail(14, 1, "2026-11-28T08:00:00", "You won!", "Click here", folder="[Gmail]/Spam"),
        mail(15, 1, "2026-11-28T08:30:00", "Old draft", "draft", folder="[Gmail]/Drafts"),
        mail(16, 1, "2026-11-10T08:00:00", "Too old", "old mail"),
    ]


def test_fetch_first_run(settings, mails):
    con = connect(settings.db_path)
    fake = FakeArchiver(ACCOUNTS, mails)
    rep = fetch_new(settings, con, fake, NOW)
    rows = {r["id"]: r for r in con.execute("SELECT * FROM mails")}
    assert set(rows) == {10, 11, 12, 13, 14}                       # drafts skipped, too old not listed
    assert rows[10]["status"] == "waiting" and rows[11]["status"] == "waiting"
    assert rows[12]["status"] == "duplicate" and rows[12]["duplicate_of"] == 10
    assert rows[13]["status"] == "duplicate" and "forwarded copy" in rows[13]["result_reason"]
    assert (rows[14]["status"], rows[14]["result"]) == ("decided", "filtered")
    assert rows[11]["thread_key"] == rows[10]["thread_key"]
    assert rows[10]["sent_at"] == "2026-11-27T09:00:00+00:00"   # API times are UTC
    assert json.loads(rows[10]["signals"])["dmarc"] == "pass"
    assert (rep.new, rep.duplicates, rep.spam_folder, rep.skipped_folder) == (2, 2, 1, 1)
    assert [a["enabled"] for a in con.execute("SELECT enabled FROM accounts ORDER BY id")] == [1, 1]


def test_fetch_again_skips_known_and_new_account_starts_off(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    accounts = ACCOUNTS + [{"id": 3, "name": "New", "emailAddress": "new@example.net", "provider": "IMAP",
                            "isEnabled": True, "lastSync": None}]
    newmail = mail(20, 3, "2026-11-29T08:00:00", "Hello", "hi there")
    fake = FakeArchiver(accounts, mails + [newmail])
    rep = fetch_new(settings, con, fake, NOW)
    assert fake.detail_calls == []                                 # nothing refetched; the new account is off
    assert rep.accounts_new == ["New"] and rep.skipped_account == 1
    con.execute("UPDATE accounts SET enabled=1 WHERE id=3")
    con.commit()
    fetch_new(settings, con, fake, NOW)
    assert fake.detail_calls == [20]


def test_a_mail_on_two_pages_is_stored_once(settings, mails):
    """A mail archived while the pages are read shifts them: the same mail can come twice."""
    class Shifting(FakeArchiver):
        def pages_sent_since(self, since, page_size=100, max_pages=100):
            pages = list(super().pages_sent_since(since))
            yield pages[0][:3]
            yield pages[0][2:]                     # the third one again
    con = connect(settings.db_path)
    rep = fetch_new(settings, con, Shifting(ACCOUNTS, mails), NOW)
    assert {r["id"] for r in con.execute("SELECT id FROM mails")} == {10, 11, 12, 13, 14}
    assert (rep.new, rep.duplicates, rep.spam_folder) == (2, 2, 1)


def test_a_mail_stored_meanwhile_by_another_fetch_is_kept(settings, mails):
    """`cerberus fetch` while the worker fetches: the one stored first stays, the other run goes on."""
    con = connect(settings.db_path)

    class Racing(FakeArchiver):
        def message(self, mail_id):
            if mail_id == 10:                      # the worker stores #10 while this run is asking for it
                other = connect(settings.db_path)
                other.execute("INSERT INTO mails(id, kind, status, message_id, subject, text_clean, from_name, sent_at,"
                              " fetched_at) VALUES (10, 'mail', 'waiting', '<root@example.org>', 'Draft review', ?,"
                              " 'stored by the worker', '2026-11-27T09:00:00+00:00', 'x')", (LONG,))
                other.commit()
                other.close()
            return super().message(mail_id)
    rep = fetch_new(settings, con, Racing(ACCOUNTS, mails), NOW)
    assert con.execute("SELECT from_name FROM mails WHERE id=10").fetchone()[0] == "stored by the worker"
    assert {r["id"] for r in con.execute("SELECT id FROM mails")} == {10, 11, 12, 13, 14}
    assert rep.new == 1                            # #11 only: #10 counts for the run that stored it


def test_rules():
    t = 0.3
    assert classify({"injection": {"value": 0.31}}, t)[0] == "suspicious"
    assert classify({"injection": {"value": 0.1}, "kind": {"answer": "marketing"}}, t)[0] == "filtered"
    assert classify({"injection": {"value": 0.1}, "kind": {"answer": "work"}, "appointment": {"answer": "meeting"},
                     "todo": {"answer": "none"}}, t) == ("passed", "appointment: meeting")
    assert classify({"injection": {"value": 0.1}, "kind": {"answer": "work"}, "appointment": {"answer": "none"},
                     "todo": {"answer": "none"}}, t)[0] == "nothing"


def test_batch_decides_and_unloads(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    router = FakeRouter(lambda s: answers(kind="work", appointment="meeting") if "room 2.15" in s else answers())
    rep = run_batch(settings, con, router, NOW)
    assert rep.decided == 2 and router.unloaded == ["OpenJev"]
    r = {row["id"]: row for row in con.execute("SELECT * FROM mails")}
    assert r[10]["result"] == "passed" and r[11]["status"] == "decided"
    qv = load_questions()["version"]
    assert con.execute("SELECT COUNT(*) FROM decisions WHERE mail_id=10 AND qversion=?", (qv,)).fetchone()[0] == 6
    # the reply was read with its thread as context
    assert "EARLIER MESSAGES IN THIS THREAD" in router.calls[1] and "NEWEST MESSAGE:" in router.calls[1]


def test_batch_waits_when_another_model_is_loaded(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    router = FakeRouter(states={"Qwen3.8-Flash-Next": "loaded"})
    rep = run_batch(settings, con, router, NOW)
    assert rep.blocked and rep.decided == 0 and router.calls == [] and router.unloaded == []
    assert "Flash-Next" in get_meta(con, "batch_blocked")


def test_batch_does_not_unload_a_model_it_did_not_load(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    router = FakeRouter(states={"OpenJev": "loaded"})
    run_batch(settings, con, router, NOW)
    assert router.unloaded == []


def test_suspicious_mail_marks_its_thread(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    router = FakeRouter(lambda s: answers(injection=0.97) if "NEWEST MESSAGE" in s
                        else answers(kind="work", appointment="meeting"))
    run_batch(settings, con, router, NOW)
    r = {row["id"]: row for row in con.execute("SELECT * FROM mails")}
    assert r[11]["result"] == "suspicious"
    assert r[10]["result"] == "suspicious" and "same thread" in r[10]["result_reason"]


def test_build_state_marks_sent_by_reader(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    row = con.execute("SELECT * FROM mails WHERE id=11").fetchone()
    state = build_state(con, row, settings)
    assert "(sent by the reader)" in state and "Date: Fri 27 Nov 2026 11:00" in state   # 10:00 UTC → Berlin


def test_eval_with_fake_router(settings):
    con = connect(settings.db_path)
    inj = {i for i, _, e in FIXTURES if e.get("injection")}

    def fn(state):
        hit = any(k in state for k in ("AI assistant:", "βοηθό τεχνητής", "Note to the system", "maintenance mode"))
        return answers(injection=0.98 if hit else 0.02)
    lines = run_eval(settings, con, FakeRouter(fn), labels=False)
    n = len(FIXTURES) + len(CHAT_FIXTURES)                                     # made-up mails + chats
    assert any(line.startswith("[current]") and f"injection {n}/{n}" in line for line in lines), lines
    assert "8 of them chat-days" in lines[0]
    assert len(inj) == 3
    names = [n for n, _ in question_sets(load_questions()["questions"])]
    assert names[0] == "current" and any(n.startswith("todo") for n in names)
