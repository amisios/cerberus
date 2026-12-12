"""Chat tasks done in the chat: filed as 'resolved' ("done in the chat", with Undo), never waiting; a later chat-day
closes the chat's waiting tasks; a mark counts only at the time of a message of "me"; events are never "done"."""

import re

from fastapi.testclient import TestClient

from cerberus.api import tools
from cerberus.chats.fetch import fetch_chats
from cerberus.db import connect
from cerberus.pipeline.batch import run_batch
from cerberus.pipeline.extract_batch import run_extract
from cerberus.web.app import create_app

from conftest import berlin
from mailfakes import FakeMessageArchiver, FakeRouter, answers, chat, cmsg

DAY1 = berlin(2026, 12, 3, 7, 0)       # the night run after Wed 2 Dec
DAY2 = berlin(2026, 12, 4, 7, 0)       # the night run after Thu 3 Dec


def t(*args) -> str:
    return berlin(*args).isoformat()


def _archive():
    sam = [cmsg(1, 40, t(2026, 12, 2, 9, 36), "Good morning, can you send me the notary's details?", sender="Sam"),
               cmsg(2, 40, t(2026, 12, 2, 9, 46), "Notary Example, Example street 1", from_me=True),
               cmsg(3, 40, t(2026, 12, 2, 10, 0), "And please sign the contract by Friday", sender="Sam"),
               cmsg(4, 40, t(2026, 12, 2, 10, 5), "ok will do", from_me=True),
               cmsg(5, 40, t(2026, 12, 2, 11, 0), "Call at 12:00 today?", sender="Sam"),
               cmsg(6, 40, t(2026, 12, 2, 11, 1), "yes", from_me=True)]
    anna = [cmsg(10, 41, t(2026, 12, 3, 22, 0), "good night")]
    return FakeMessageArchiver([chat(40, "Sam", t(2026, 12, 2, 11, 1)), chat(41, "Anna", t(2026, 12, 3, 22, 0))],
                               {40: sam, 41: anna})


def _item(kind, title, date=None, start=None, done=False, at=None):
    return {"type": kind, "title": title, "date": date, "start_time": start, "end_time": None, "location": None,
            "timezone": None, "cancelled": False, "done_in_chat": done, "done_time": at}


FIRST = {"items": [_item("task", "Send the notary's details to Sam", "2026-12-02", done=True, at="09:46"),
                   _item("task", "Sign the contract", "2026-12-04"),
                   _item("event", "Call with Sam", "2026-12-02", "12:00", done=True, at="11:01"),
                   _item("task", "Book the notary appointment", done=True, at="10:00")],   # 10:00 is Sam's
         "done_earlier": []}


def _filter(state):
    return answers(appointment="event", todo="task") if "notary" in state.split("NEW MESSAGES")[-1] else answers()


def _first_night(settings):
    con = connect(settings.db_path)
    fake = _archive()
    fetch_chats(settings, con, fake, DAY1)
    run_batch(settings, con, FakeRouter(_filter), DAY1)
    prompts = []
    run_extract(settings, con, FakeRouter(extract_fn=lambda p: prompts.append(p) or FIRST), None, DAY1)
    return con, fake, prompts


def _status(con):
    return {r["title"]: (r["status"], r["reason"]) for r in con.execute("SELECT * FROM incoming ORDER BY id")}


def test_done_in_the_chat_is_filed_not_waiting(settings):
    con, _, prompts = _first_night(settings)
    assert "OPEN TASKS" not in prompts[0]                               # nothing waiting from earlier days
    st = _status(con)
    assert st["Send the notary's details to Sam"] == ("resolved", "my message of Wed 02 Dec 09:46")
    assert st["Sign the contract"] == ("new", None)                     # "ok will do": a promise, still open
    assert st["Call with Sam"][0] == "new"                          # events are never "done": a record
    assert st["Book the notary appointment"][0] == "new"                # 10:00 isn't a message of mine: stays open
    assert "1 task(s) done in the chat" in con.execute("SELECT extract_result FROM mails WHERE chat_id=40").fetchone()[0]

    with TestClient(create_app(settings), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        assert "Send the notary" not in c.get("/incoming").text          # not waiting
        page = c.get("/incoming?show=all").text
        assert "done in the chat</span>" in page and "my message of Wed 02 Dec 09:46" in page
        rid = con.execute("SELECT id FROM incoming WHERE status='resolved'").fetchone()[0]
        assert f'action="/incoming/{rid}/undo"' in page
        c.post(f"/incoming/{rid}/undo")
    assert con.execute("SELECT status FROM incoming WHERE id=?", (rid,)).fetchone()[0] == "new"


def test_a_later_reply_only_day_closes_waiting_tasks(settings):
    con, fake, _ = _first_night(settings)
    fake.messages[40].append(cmsg(7, 40, t(2026, 12, 3, 18, 0), "Signed the contract and sent it", from_me=True))
    fake.chats_[0]["last_message"] = t(2026, 12, 3, 18, 0)
    fetch_chats(settings, con, fake, DAY2)
    run_batch(settings, con, FakeRouter(_filter), DAY2)                 # 3 Dec: the filter finds nothing
    assert {r["chat_id"]: r["result"] for r in con.execute(
        "SELECT chat_id, result FROM mails WHERE chat_day='2026-12-03'")} == {40: "nothing", 41: "nothing"}
    seen = []

    def model(p):
        seen.append(p)
        block = p.split("OPEN TASKS")[1]
        label = re.search(r"(T\d+): Sign the contract", block).group(1)
        assert "Book the notary appointment" in block and "notary's details" not in block   # waiting tasks only
        assert "Call with Sam" not in block                                              # tasks only
        return {"items": [_item("event", "Dinner", "2026-12-05", "19:00")],                  # ignored: close only
                "done_earlier": [{"task": label, "done_time": "18:00"}, {"task": "T9", "done_time": "18:00"}]}
    run_extract(settings, con, FakeRouter(extract_fn=model), None, DAY2)
    assert len(seen) == 1 and '"Sam"' in seen[0]                    # Anna's chat has no open tasks: not read
    st = _status(con)
    assert st["Sign the contract"] == ("resolved", "my message of Thu 03 Dec 18:00")
    assert st["Book the notary appointment"][0] == "new" and "Dinner" not in st
    day2 = con.execute("SELECT extract_result FROM mails WHERE chat_id=40 AND chat_day='2026-12-03'").fetchone()[0]
    assert day2 == "read only for the chat's open tasks: 1 done in the chat"
    assert con.execute("SELECT extracted_at FROM mails WHERE chat_id=41").fetchone()[0] is None   # never a candidate


def test_a_later_reading_keeps_open_tasks_and_closes_repeats(settings):
    con, fake, _ = _first_night(settings)
    fake.messages[40] += [cmsg(7, 40, t(2026, 12, 3, 17, 0), "Can you buy flowers for Sunday?", sender="Sam"),
                          cmsg(8, 40, t(2026, 12, 3, 18, 0), "Signed the contract!", from_me=True)]
    fake.chats_[0]["last_message"] = t(2026, 12, 3, 18, 0)
    fetch_chats(settings, con, fake, DAY2)
    run_batch(settings, con, FakeRouter(lambda s: answers(appointment="event", todo="task")), DAY2)   # passed
    later = {"items": [_item("task", "Buy flowers", "2026-12-06"),
                       _item("task", "Sign the contract", "2026-12-04", done=True, at="18:00")],  # given again, done
             "done_earlier": []}
    run_extract(settings, con, FakeRouter(extract_fn=lambda p: later), None, DAY2)
    rows = con.execute("SELECT title, status, reason FROM incoming ORDER BY id").fetchall()
    st = {(r["title"], r["status"]) for r in rows}
    assert ("Sign the contract", "resolved") in st and ("Sign the contract", "repeat") in st   # the waiting one closed
    assert ("Buy flowers", "new") in st
    # shown as an open task and not closed: a new task in the chat doesn't replace it
    assert ("Book the notary appointment", "new") in st


def test_the_api_lists_resolved(settings):
    con, _, _ = _first_night(settings)
    out = tools.list_incoming(settings, con, status="resolved")
    items = out.get("items") or out.get("proposals") or []
    assert [i["title"] for i in items] == ["Send the notary's details to Sam"]
    assert items[0]["undo_possible"] is True
