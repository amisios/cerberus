"""What I send the bot is already decided (7 Dec): if the model finds nothing, a task to fill in goes to Incoming,
and my own words become the entry's note text (also editable in Incoming). Files: see test_m6."""

from fastapi.testclient import TestClient

from cerberus.api import tools
from cerberus.db import connect
from cerberus.pipeline.items import NOTHING_FOUND
from cerberus.tasknotes.reader import read_tasks
from cerberus.web.app import create_app

from test_m4 import SENT, _item, _run, api  # noqa: F401  (api: the fixture)

CALL = ("I had a call with my doctor and he suggested I do a blood test first, and he found an appointment "
        "for me at 15:00 Athens time, on Thursday. #health")


def _rows(vault):
    con = connect(vault.db_path)
    rows = con.execute("SELECT * FROM incoming ORDER BY id").fetchall()
    con.close()
    return rows


def _note(api, text, **kw):
    return api.post("/internal/chat", json={"text": text, "sent_at": SENT, **kw}).json()["job"]


def _file(vault, rel):
    return (vault.tasknotes_dir / rel).read_text()


def test_nothing_found_in_a_note_gives_a_task_to_fill_in_with_my_words(api, vault):
    _note(api, CALL)
    rep, _ = _run(vault, [])
    assert rep.proposals == 1
    it = _rows(vault)[0]
    assert (it["kind"], it["date"], it["start_time"], it["tag"]) == ("task", None, None, "health")
    assert it["title"].startswith("I had a call with my doctor") and it["title"].endswith("…")
    assert len(it["title"]) <= 80 and it["body"] == CALL and it["warning"] == NOTHING_FOUND
    p = api.get("/internal/updates").json()["jobs"][0]["proposals"][0]
    assert p["warning"] == NOTHING_FOUND
    added = api.post(f"/internal/incoming/{it['id']}/add").json()
    assert _file(vault, added["path"]).endswith(f"---\n\n{CALL}\n")


def test_a_found_note_keeps_my_words_and_a_forwarded_one_doesnt(api, vault):
    _note(api, "dentist Thursday 3pm")
    _run(vault, [_item()])
    _note(api, "Concert Friday 20:00 at the Philharmonie", forwarded=True)
    _run(vault, [])
    mine, fwd = _rows(vault)
    assert mine["body"] == "dentist Thursday 3pm" and mine["warning"] is None
    assert fwd["body"] is None and fwd["title"] == "Concert Friday 20:00 at the Philharmonie"
    assert fwd["warning"].startswith("From a forwarded message") and fwd["warning"].endswith(NOTHING_FOUND)


def test_a_correction_keeps_my_words_and_one_that_finds_nothing_changes_nothing(api, vault):
    _note(api, CALL)
    _run(vault, [_item("Blood test", "2026-12-03", "15:00")])
    first = _rows(vault)[0]
    _note(api, "at 16:00", corrects=first["id"])
    _run(vault, [_item("Blood test", "2026-12-03", "16:00")])
    old, new = _rows(vault)
    assert old["status"] == "replaced" and new["body"] == CALL and new["start_time"] == "16:00"
    _note(api, "it's on Friday", corrects=new["id"])
    rep, _ = _run(vault, [])
    assert rep.proposals == 0 and len(_rows(vault)) == 2 and _rows(vault)[1]["status"] == "new"


def _web(vault):
    c = TestClient(create_app(vault), follow_redirects=False)
    c.post("/login", data={"password": "pw-test"})
    return c


def _add(web, row, **fields):
    data = {"kind": row["kind"], "title": row["title"], "day": row["date"] or "", "start": row["start_time"] or "",
            "tz": row["timezone"] or "", "tags": row["tag"] or "", **fields}
    return web.post(f"/incoming/{row['id']}/add", data=data)


def test_the_note_in_incoming_shows_edits_or_clears_my_words(api, vault):
    _note(api, "dentist Thursday 3pm")
    _note(api, "pay rent by the 1st")
    _run(vault, [_item()])
    web = _web(vault)
    assert ">dentist Thursday 3pm</textarea>" in web.get("/incoming").text
    a, b = _rows(vault)
    _add(web, a, body="dentist Thursday 3pm\nbring the X-ray")
    _add(web, b, body="")
    a, b = _rows(vault)
    assert _file(vault, a["task_path"]).endswith("---\n\ndentist Thursday 3pm\nbring the X-ray\n")
    assert _file(vault, b["task_path"]).endswith("---\n") and b["body"] is None


def test_editing_the_entry_keeps_my_words(api, vault):
    _note(api, "dentist Thursday 3pm")
    _run(vault, [_item()])
    added = api.post(f"/internal/incoming/{_rows(vault)[0]['id']}/add").json()
    web = _web(vault)
    t = next(t for t in read_tasks(vault).tasks if t.rel == added["path"])
    web.post(f"/task/{t.id}/toggle", data={"file_hash": t.file_hash})
    t = next(t for t in read_tasks(vault).tasks if t.rel == added["path"])
    assert t.status == "done" and _file(vault, added["path"]).endswith("---\n\ndentist Thursday 3pm\n")
    assert t.body_preview == "dentist Thursday 3pm"


def test_an_llm_add_writes_my_stored_words(api, vault):
    _note(api, "dentist Thursday 3pm")
    _run(vault, [_item()])
    con = connect(vault.db_path)
    out = tools.add(vault, con, _rows(vault)[0]["id"], title="Dentist Dr. Example")
    con.close()
    assert _file(vault, out["entry_path"]).endswith("---\n\ndentist Thursday 3pm\n")


def test_the_placeholder_title():
    from cerberus.pipeline.items import placeholder
    assert placeholder("#a #b", "Note from the chat")["title"] == "Note from the chat"
    assert placeholder("\n  thanks for the reminder\nmore", "x")["title"] == "Thanks for the reminder"
    assert placeholder("see [[Secret]] <b>now</b> https://example.org", "x")["title"] == "See Secret now"
