"""After a button press the page comes back on the same tab with the same filters (the scroll position itself is
kept by app.js and checked in a browser)."""

from html import unescape

from cerberus.tasknotes.reader import read_tasks
from cerberus.web.edit_routes import back_to_of, back_url

from conftest import write
from test_m3 import web  # noqa: F401  (the fixture: one proposal "Call with Sam" in Incoming, logged in)


def test_incoming_keeps_the_tab(web):
    page = web.get("/incoming?show=all").text
    assert '<input type="hidden" name="show" value="all">' in page
    assert '<input type="hidden" name="show" value="new">' in web.get("/incoming").text
    r = web.post("/incoming/1/reject", data={"show": "all"})
    assert r.headers["location"].startswith("/incoming?show=all&msg=Rejected")
    r = web.post("/incoming/1/undo")
    assert r.headers["location"].startswith("/incoming?show=all&msg=")
    r = web.post("/incoming/1/already", data={"show": "../elsewhere"})                 # anything odd: Waiting
    assert r.headers["location"].startswith("/incoming?show=new&msg=Marked")


def test_back_url_keeps_only_known_filters():
    assert back_url("tasks?tag=work&events=1&x=2", "Saved: A b") == "/tasks?tag=work&events=1&msg=Saved%3A%20A%20b"
    assert back_url("tasks", "ok") == "/tasks?msg=ok"
    assert back_url("calendar?tag=work", "ok") == "/calendar?msg=ok"                  # the calendar has no filters
    assert back_url("//evil.example", "ok") == "/tasks?msg=ok"
    assert back_url("nonsense?tag=work", "ok") == "/tasks?msg=ok"
    assert back_to_of("tasks", "http://h/tasks?tag=car%20stuff&events=1&msg=x") == "tasks?tag=car+stuff&events=1"
    assert back_to_of("tasks", "") == "tasks" and back_to_of("calendar", "http://h/tasks?tag=work") == "calendar"


def test_tasks_filters_survive_a_tick(web, vault):
    write(vault.tasknotes_dir, "Tasks/Renew insurance.md",
          "---\nstatus: open\ntags: [task, car]\ndue: 2026-12-20\n---\n")
    t = next(t for t in read_tasks(vault).tasks if t.title == "Renew insurance")
    panel = unescape(web.get(f"/details/{t.id}?from=tasks",
                             headers={"HX-Current-URL": "http://127.0.0.1/tasks?tag=car&events=1"}).text)
    assert 'name="back_to" value="tasks?tag=car&events=1"' in panel
    r = web.post(f"/task/{t.id}/toggle", data={"file_hash": t.file_hash, "back_to": "tasks?tag=car&events=1"})
    assert r.headers["location"].startswith("/tasks?tag=car&events=1&msg=")
    assert 'name="back_to" value="calendar"' in web.get(f"/details/{t.id}?from=calendar").text
