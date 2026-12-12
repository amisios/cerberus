"""TaskNotes projects (links to notes) from Add, the New form, Edit and the LLM tools."""

from cerberus.api import tools
from cerberus.db import connect
from cerberus.tasknotes import agenda
from cerberus.tasknotes.create import parse_projects, task_projects
from cerberus.tasknotes.reader import read_tasks

from conftest import write
from test_m3 import web  # noqa: F401  (the fixture: one proposal "Call with Sam" in Incoming, logged in)


def _task(vault, title):
    return next(t for t in read_tasks(vault).tasks if t.title == title)


def test_parse_projects():
    assert parse_projects("[[MEDICAL master document]], [[Property X|the flat]]") == ["MEDICAL master document",
                                                                                     "Property X"]
    assert parse_projects("Car notes; Project X , project x") == ["Car notes", "Project X"]   # commas, no dupes
    assert parse_projects("[[Note#Heading]]") == ["Note"]
    assert parse_projects("Car notes, [[Property X]] [[Budget]]") == ["Car notes", "Property X", "Budget"]
    assert not any(set(p) & set("[]<>|#^") for p in parse_projects("<b>x</b>, [[a]]], b]]"))   # no link syntax
    assert parse_projects("") == []


def test_add_from_incoming_with_projects(web, vault):
    write(vault.tasknotes_dir, "Tasks/Insurance.md",
          '---\nstatus: open\ntags: [task]\nprojects:\n  - "[[Car notes]]"\n---\n')
    page = web.get("/incoming").text
    assert '<option value="Car notes">' in page and 'data-projects' in page          # suggestions from the tasks
    web.post("/incoming/1/add", data={"kind": "event", "title": "Call with Sam", "day": "2026-12-03",
                                      "start": "09:00", "end": "", "tz": "Europe/Berlin", "tags": "work",
                                      "location": "", "projects": "Car notes, [[Property X]]"})
    text = next(vault.tasknotes_dir.rglob("Call with Sam.md")).read_text()
    assert 'projects:\n  - "[[Car notes]]"\n  - "[[Property X]]"' in text
    assert agenda.all_projects(read_tasks(vault).tasks) == ["Car notes", "Property X"]


def test_new_form_and_edit_projects(web, vault):
    r = web.post("/new", data={"kind": "task", "title": "Renew insurance", "day": "2026-12-20", "repeat": "",
                               "tags": "car", "projects": "Car notes", "back_to": "tasks"})
    assert r.status_code == 303
    t = _task(vault, "Renew insurance")
    assert task_projects(t) == ["Car notes"]
    web.post(f"/task/{t.id}/edit", data={"file_hash": t.file_hash, "title": "Renew insurance", "due_day": "2026-12-20",
                                         "tags": "car", "status": "open", "projects": "Car notes, Budget 2027",
                                         "has_projects": "1"})
    t = _task(vault, "Renew insurance")
    assert task_projects(t) == ["Car notes", "Budget 2027"]
    assert "Car notes, Budget 2027" in web.get(f"/details/{t.id}").text           # the panel shows them
    web.post(f"/task/{t.id}/edit", data={"file_hash": t.file_hash, "title": "Renew insurance", "due_day": "2026-12-20",
                                         "tags": "car", "status": "open", "projects": "",
                                         "has_projects": "1"})
    assert "projects" not in _task(vault, "Renew insurance").fields                 # cleared: the key goes


def test_llm_tool_adds_with_projects(web, vault):
    con = connect(vault.db_path)
    out = tools.add(vault, con, 1, projects=["Property X"])
    assert out["ok"]
    assert 'projects:\n  - "[[Property X]]"' in (vault.tasknotes_dir / out["entry_path"]).read_text()
