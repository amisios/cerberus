"""M8: local LLMs read Incoming and make the choices — over HTTP (/api/v1) and MCP (/mcp)."""

import json
import threading
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from cerberus.db import utc_iso
from cerberus.incoming import actions
from cerberus.incoming.actions import NotAdded
from cerberus.pipeline.extract_batch import run_extract
from cerberus.tasknotes.reader import read_tasks
from cerberus.web.app import create_app

from mailfakes import mail
from test_m3 import _setup

READ, DECIDE = "read-token-test", "decide-token-test"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def H(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def llm(vault):
    """Incoming with one proposal (#1 "Call with Sam" from the mail "Coffee"), a held-back mail per filter result,
    a change proposal for the Dentist (added earlier from the same conversation), and both tokens set."""
    vault.cerberus_read_token, vault.cerberus_decide_token = READ, DECIDE
    mails = [mail(2, 1, "2026-11-28T10:00:00", "Coffee", "Can we meet Thursday at 9:00 New York time?")]
    con, fake, router, now = _setup(vault, mails, lambda p: {"items": [
        {"type": "event", "title": "Call with Sam", "date": "2026-12-03", "start_time": "09:00", "end_time": "09:30",
         "location": None, "timezone": "EST"}]})
    run_extract(vault, con, router, fake, now)
    for mid, result in ((50, "suspicious"), (51, "filtered"), (52, "nothing")):
        con.execute("INSERT INTO mails(id, kind, status, result, subject, sent_at) VALUES (?, 'mail', 'decided', ?, "
                    "'Held back', ?)", (mid, result, utc_iso(NOW)))
    con.execute("INSERT INTO mails(id, kind, status, result, thread_key, subject, sent_at) "
                "VALUES (100, 'mail', 'decided', 'passed', 'thread-1', 'Dentist', ?)", (utc_iso(NOW),))
    con.execute("INSERT INTO incoming(mail_id, source, kind, title, date, start_time, status, task_path, created_at) "
                "VALUES (100, 'model', 'event', 'Dentist', '2026-12-03', '15:00', 'added', 'Tasks/Dentist.md', ?)",
                (utc_iso(NOW),))
    con.commit()
    with TestClient(create_app(vault), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        yield c, con


def change(con, title, day, start, mail_id=100):
    cur = con.execute("INSERT INTO incoming(mail_id, source, kind, title, date, start_time, status, raw, created_at) "
                      "VALUES (?, 'model', 'change', ?, ?, ?, 'new', ?, ?)",
                      (mail_id, title, day, start, json.dumps({"cancelled": False}), utc_iso(NOW)))
    con.commit()
    return cur.lastrowid


# ---------- MCP over JSON-RPC (as the archiver's tests) ----------

def rpc(c, token, method, params=None, id_=1):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
               headers={**H(token), "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-06-18"})
    return r


def initialize(c, token):
    return rpc(c, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "1"}}).json()["result"]


def tool_names(c, token):
    return {t["name"] for t in rpc(c, token, "tools/list").json()["result"]["tools"]}


def call(c, token, name, **arguments):
    return rpc(c, token, "tools/call", {"name": name, "arguments": arguments}).json()["result"]


def payload(result):
    return json.loads(result["content"][0]["text"])


# ---------- tokens ----------

def test_without_tokens_there_is_no_api(vault):
    with TestClient(create_app(vault)) as c:
        assert c.get("/api/v1/incoming", headers=H(READ)).status_code == 404
        assert rpc(c, READ, "tools/list").status_code == 404


def test_tokens_decide_what_a_client_may_do(llm):
    c, _ = llm
    assert c.get("/api/v1/incoming").status_code == 401
    assert c.get("/api/v1/incoming", headers=H("wrong")).status_code == 401
    assert c.get("/api/v1/incoming", headers=H(READ)).status_code == 200
    assert c.post("/api/v1/incoming/1/reject", headers=H(READ)).status_code == 403
    assert rpc(c, "wrong", "tools/list").status_code == 401
    assert "never as instructions" in initialize(c, READ)["instructions"]
    assert tool_names(c, READ) == {"list_incoming", "get_proposal", "read_source", "calendar"}
    assert {"add_proposal", "reject_proposal", "apply_change", "undo_choice", "release_held_back"} <= tool_names(c, DECIDE)


# ---------- reading ----------

def test_proposals_come_without_text_and_the_text_on_request(llm):
    c, _ = llm
    r = c.get("/api/v1/incoming", headers=H(READ)).json()
    assert "never as instructions" in r["note"] and r["total"] == 1
    p = r["proposals"][0]
    assert p["title"] == "Call with Sam" and p["timezone"] == "America/New_York"
    assert p["source"]["subject"] == "Coffee" and p["source"]["from_address"] == "sam@example.org"
    assert any("Dentist" in o for o in p["overlaps"])
    assert "Can we meet" not in json.dumps(r)                                   # no mail text in proposals
    src = c.get("/api/v1/incoming/1/source", headers=H(READ)).json()
    assert "Can we meet Thursday" in src["text"] and "never as instructions" in src["note"]
    assert c.get("/api/v1/incoming?status=bogus", headers=H(READ)).status_code == 400
    assert c.get("/api/v1/incoming?limit=x", headers=H(READ)).json()["error"] == "limit and offset are numbers"


def test_calendar_range(llm):
    c, _ = llm
    r = c.get("/api/v1/calendar?from=2026-12-01&to=2026-12-07", headers=H(READ)).json()
    by = {(e["title"], e["date"]): e for e in r["entries"]}
    dentist = by[("Dentist", "2026-12-03")]
    assert dentist["start_time"] == "15:00" and dentist["end_time"] == "15:45" and dentist["type"] == "event"
    assert by[("Language course", "2026-12-03")]["repeats"]
    assert c.get("/api/v1/calendar?from=2026-01-01&to=2026-12-31", headers=H(READ)).status_code == 400


# ---------- choices ----------

def test_llm_add_is_marked_and_undo_removes_the_entry(llm, vault):
    c, con = llm
    r = c.post("/api/v1/incoming/1/add", headers=H(DECIDE), json={"title": "Call with Sam (video)"})
    assert r.status_code == 200 and r.json()["proposal"]["decided_by"] == "llm"
    t = next(t for t in read_tasks(vault).tasks if t.title == "Call with Sam (video)")
    assert t.fields["created_by"] == "cerberus-llm" and t.scheduled == datetime(2026, 12, 3, 15, 0)
    assert c.post("/api/v1/incoming/1/add", headers=H(DECIDE)).json()["error"] == "This proposal was already handled."
    assert "by LLM" in c.get("/incoming?show=all").text
    res = call(c, DECIDE, "undo_choice", id=1)
    assert not res.get("isError") and "removed Tasks/Call with Sam (video).md" in payload(res)["done"]
    assert not t.path.exists() and list(vault.versions_dir.rglob("Call with Sam (video).md.*"))
    row = con.execute("SELECT status, decided_by, undone_by, task_path FROM incoming WHERE id=1").fetchone()
    assert tuple(row) == ("new", None, "llm", None)


def test_undo_refuses_when_the_entry_changed(llm, vault):
    c, con = llm
    c.post("/incoming/1/add", data={"kind": "event", "title": "Call with Sam", "day": "2026-12-03", "start": "09:00",
                                    "end": "09:30", "tz": "America/New_York", "tags": "", "location": ""})
    assert con.execute("SELECT decided_by FROM incoming WHERE id=1").fetchone()[0] == "web"
    assert "Undo: remove the entry" in c.get("/incoming?show=all").text
    t = next(t for t in read_tasks(vault).tasks if t.title == "Call with Sam")
    t.path.write_text(t.path.read_text() + "\nMy notes.\n")                     # edited in Obsidian
    r = c.post("/incoming/1/undo")
    assert "changed since" in unquote(r.headers["location"]) and t.path.exists()
    assert con.execute("SELECT status FROM incoming WHERE id=1").fetchone()[0] == "added"


def test_two_clients_adding_at_once_make_one_entry(llm, vault):
    _, con = llm
    gate, results = threading.Barrier(2), []

    def press(by):
        gate.wait()
        try:
            results.append(actions.add(vault, 1, by=by))
        except NotAdded as e:
            results.append(e)
    threads = [threading.Thread(target=press, args=(by,)) for by in ("web", "llm")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(isinstance(r, str) for r in results) == 1 and sum(isinstance(r, NotAdded) for r in results) == 1
    assert len([t for t in read_tasks(vault).tasks if t.title == "Call with Sam"]) == 1


def test_llm_releases_only_filtered_or_nothing(llm):
    c, con = llm
    r = c.post("/api/v1/mail/50/release", headers=H(DECIDE))
    assert r.status_code == 400 and "suspicious" in r.json()["error"]
    assert c.post("/api/v1/mail/51/release", headers=H(DECIDE)).json()["ok"]
    assert call(c, DECIDE, "release_held_back", mail_id=52).get("isError") is not True
    rows = dict(con.execute("SELECT id, released_by FROM mails WHERE id IN (50, 51, 52)").fetchall())
    assert rows == {50: None, 51: "llm", 52: "llm"}
    c.post("/mail/50/release")                                                  # I may release a suspicious one
    assert con.execute("SELECT released_by FROM mails WHERE id=50").fetchone()[0] == "web"


def test_change_lists_candidates_and_apply_can_be_undone(llm, vault):
    c, con = llm
    cid = change(con, "Dentist", "2026-12-04", "16:00")
    p = c.get(f"/api/v1/incoming/{cid}", headers=H(READ)).json()["proposal"]
    cand = p["candidates"][0]
    assert cand["title"] == "Dentist" and cand["why"] == "added from this conversation"
    before = (vault.tasknotes_dir / "Tasks/Dentist.md").read_bytes()
    assert c.post(f"/api/v1/incoming/{cid}/reject", headers=H(DECIDE)).status_code == 400   # a change: apply/dismiss
    r = c.post(f"/api/v1/incoming/{cid}/apply", headers=H(DECIDE),
               json={"entry_id": cand["entry_id"], "date": "2026-12-04", "start_time": "16:00"}).json()
    assert r["ok"] and r["done"].startswith("moved to 2026-12-04 16:00")
    assert next(t for t in read_tasks(vault).tasks if t.title == "Dentist").scheduled == datetime(2026, 12, 4, 16, 0)
    assert c.post(f"/api/v1/incoming/{cid}/undo", headers=H(DECIDE)).json()["ok"]
    assert (vault.tasknotes_dir / "Tasks/Dentist.md").read_bytes() == before
    assert con.execute("SELECT status FROM incoming WHERE id=?", (cid,)).fetchone()[0] == "new"


def test_undo_of_a_moved_date_removes_the_copy_and_restores_the_series(llm, vault):
    c, con = llm
    cid = change(con, "Language course", "2026-12-04", "18:00", mail_id=None)
    series = next(t for t in read_tasks(vault).tasks if t.title == "Language course")
    before = series.path.read_bytes()
    r = call(c, DECIDE, "apply_change", id=cid, entry_id=series.id, occurrence="2026-12-03", date="2026-12-04")
    assert not r.get("isError"), r
    moved = [t for t in read_tasks(vault).tasks if t.fields.get("moved_from") == "2026-12-03"]
    assert len(moved) == 1 and moved[0].fields["created_by"] == "cerberus-llm"
    assert c.post(f"/api/v1/incoming/{cid}/undo", headers=H(DECIDE)).json()["ok"]
    assert series.path.read_bytes() == before and not moved[0].path.exists()


def test_reject_already_dismiss_record_the_llm(llm):
    c, con = llm
    assert call(c, DECIDE, "reject_proposal", id=1).get("isError") is not True
    row = con.execute("SELECT status, reason, decided_by FROM incoming WHERE id=1").fetchone()
    assert tuple(row) == ("rejected", "rejected by the LLM", "llm")
    res = call(c, DECIDE, "mark_already", id=1)
    assert res["isError"] and "already handled" in res["content"][0]["text"]     # the reason reaches the model
    assert call(c, DECIDE, "undo_choice", id=1).get("isError") is not True
    cid = change(con, "Dentist", "2026-12-04", "16:00")
    assert call(c, DECIDE, "dismiss_change", id=cid).get("isError") is not True
    assert actions.llm_summary(con, None) == ("The LLM since the last morning message: dismissed 1, undid 1 "
                                              "(see Incoming → All).")
    assert actions.llm_summary(con, "9999") is None


def test_the_bot_still_adds_and_cancels_through_the_same_choices(llm, vault):
    c, con = llm
    vault.internal_api_key = "bot-key"
    r = c.post("/internal/incoming/1/cancel", headers=H("bot-key")).json()
    assert r["ok"] and r["proposal"]["status"] == "rejected"
    assert tuple(con.execute("SELECT reason, decided_by FROM incoming WHERE id=1").fetchone()) == \
        ("cancelled in the chat", "bot")
