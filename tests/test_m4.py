"""M4: the Telegram bot — agenda text, the internal API, chat jobs in the worker, and the bot (with a fake
Telegram, talking to the real web part)."""

from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from cerberus.bot.api import CerberusApi
from cerberus.bot.bot import Bot
from cerberus.bot.texts import NOT_TEXT, when_text
from cerberus.db import connect, get_meta
from cerberus.pipeline.chat_jobs import create_job, linger_unload, run_chat_jobs, tags_of
from cerberus.tasknotes.agenda import agenda_text
from cerberus.tasknotes.reader import read_tasks
from cerberus.web import internal_routes
from cerberus.web.app import create_app

from mailfakes import FakeRouter

KEY = "k" * 40
OWNER = 4242
SENT = "2026-11-29T10:00:00+00:00"          # a Sunday


def _item(title="Dentist", day="2026-12-03", start="15:00", end=None, kind="event", place="Praxis Example"):
    return {"type": kind, "title": title, "date": day, "start_time": start, "end_time": end, "location": place,
            "timezone": None}


def _run(vault, items):
    con = connect(vault.db_path)
    router = FakeRouter(extract_fn=lambda p: {"items": items})
    rep = run_chat_jobs(vault, con, router, datetime.now(timezone.utc))
    con.close()
    return rep, router


@pytest.fixture
def api(vault):
    vault.internal_api_key = KEY
    vault.telegram_user_id = OWNER
    vault.morning_at = time(7, 30)                                 # the tests' own time, not the default
    with TestClient(create_app(vault)) as c:
        c.headers["Authorization"] = f"Bearer {KEY}"
        yield c


# ---------- the agenda as text ----------

def test_agenda_text(vault):
    tasks = read_tasks(vault).tasks
    day = agenda_text(tasks, date(2026, 12, 3), 1, vault, date(2026, 12, 3))
    lines = day.splitlines()
    assert lines[0] == "Today, Thu 3 Dec"
    assert "• 15:00–15:45: Dentist" in lines and "• 18:00–19:30: Language course" in lines
    week = agenda_text(tasks, date(2026, 12, 14), 7, vault, date(2026, 12, 14))
    assert "Tomorrow, Tue 15 Dec" in week and "• due: Pay invoice" in week and "Thu 17 Dec" in week
    assert "Wed 16 Dec" not in week                                    # empty days are left out of a week
    later = agenda_text(tasks, date(2027, 1, 5), 1, vault, date(2027, 1, 5))
    assert "Overdue: 1 task (Pay invoice)" in later and "nothing planned" in later


# ---------- the internal API ----------

def test_internal_api_needs_the_key(vault):
    with TestClient(create_app(vault)) as c:
        assert c.get("/internal/agenda").status_code == 404               # no INTERNAL_API_KEY: no API at all
    vault.internal_api_key = KEY
    with TestClient(create_app(vault)) as c:
        assert c.get("/internal/agenda").status_code == 401
        assert c.get("/internal/agenda", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert c.get("/internal/agenda?which=week", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200
        assert c.get("/internal/agenda").status_code == 401               # the web login doesn't open it either


def test_a_typed_note_becomes_a_proposal_and_add_writes_it(api, vault):
    job = api.post("/internal/chat", json={"text": "dentist Thursday 3pm #personal", "sent_at": SENT}).json()["job"]
    assert api.get("/internal/updates").json()["jobs"][0]["status"] == "waiting"
    rep, router = _run(vault, [_item()])
    assert rep.proposals == 1
    prompt = router.calls[0]
    assert "2026-11-29 (Sunday)" in prompt and "dentist Thursday 3pm #personal" in prompt and "FORWARDED" not in prompt
    j = api.get("/internal/updates").json()["jobs"][0]
    p = j["proposals"][0]
    assert (j["status"], p["title"], p["tag"], p["warning"]) == ("done", "Dentist", "personal", None)
    assert set(p) == {"id", "kind", "title", "date", "start_time", "end_time", "location", "timezone", "tag",
                      "warning", "status", "decided_by"}                   # only checked fields go to the bot
    r = api.post(f"/internal/incoming/{p['id']}/add").json()
    assert r["ok"] and r["proposal"]["status"] == "added"
    t = next(t for t in read_tasks(vault).tasks if t.rel == r["path"])
    assert t.fields["source"] == "telegram-bot" and "from" not in t.fields and "subject" not in t.fields
    assert t.scheduled == datetime(2026, 12, 3, 15, 0) and "personal" in t.tags and "event" in t.tags
    assert api.post(f"/internal/incoming/{p['id']}/add").json()["ok"] is False      # only once
    api.post(f"/internal/jobs/{job}/seen")
    assert api.get("/internal/updates").json()["jobs"] == []


def test_forwarded_text_is_marked_and_a_correction_replaces_the_proposal(api, vault):
    api.post("/internal/chat", json={"text": "Concert Friday 20:00 at the Philharmonie", "forwarded": True,
                                     "sent_at": SENT})
    _, router = _run(vault, [_item("concert", "2026-12-04", "20:00", place="Philharmonie")])
    assert "FORWARDED" in router.calls[0]
    p = api.get("/internal/updates").json()["jobs"][0]["proposals"][0]
    assert p["warning"].startswith("From a forwarded message") and p["title"] == "Concert"   # capitalised
    api.post("/internal/chat", json={"text": "at 19:30", "corrects": p["id"], "sent_at": SENT})
    _, router = _run(vault, [_item("Concert", "2026-12-04", "19:30", place="Philharmonie")])
    prompt = router.calls[0]
    assert "Concert Friday 20:00" in prompt and "CORRECTION" in prompt and "at 19:30" in prompt
    assert '"start_time": "20:00"' in prompt
    con = connect(vault.db_path)
    old, new = con.execute("SELECT status, replaced_by, start_time FROM incoming ORDER BY id").fetchall()
    assert (old["status"], old["replaced_by"]) == ("replaced", 2) and new["start_time"] == "19:30"


def test_chat_waits_for_other_models_and_unloads_after_a_quiet_while(vault):
    now = datetime.now(timezone.utc)
    con = connect(vault.db_path)
    create_job(con, "call Anna tomorrow 18:00")
    busy = FakeRouter(states={"OpenJev": "loaded"})
    rep = run_chat_jobs(vault, con, busy, now)
    assert rep.blocked and busy.calls == []
    assert "busy" in con.execute("SELECT note FROM jobs").fetchone()[0]
    free = FakeRouter(extract_fn=lambda p: {"items": []})
    rep = run_chat_jobs(vault, con, free, now)
    assert rep.done == 1 and rep.proposals == 1 and get_meta(con, "chat_model_loaded")    # 1: a task to fill in
    assert not linger_unload(vault, con, free, now + timedelta(minutes=1)) and free.unloaded == []
    assert linger_unload(vault, con, free, now + timedelta(minutes=10)) and free.unloaded == ["Qwen3.8-Flash-Next"]
    # a model I loaded myself is never unloaded
    create_job(con, "call Anna tomorrow 18:00")
    mine = FakeRouter(states={"Qwen3.8-Flash-Next": "loaded"}, extract_fn=lambda p: {"items": []})
    run_chat_jobs(vault, con, mine, now)
    assert not linger_unload(vault, con, mine, now + timedelta(hours=1)) and mine.unloaded == []


def test_morning_message_once_a_day_and_the_switch(api, vault, monkeypatch):
    clock = {"now": datetime(2026, 12, 3, 7, 35)}

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"].replace(tzinfo=tz)
    monkeypatch.setattr(internal_routes, "datetime", Fixed)
    text = api.post("/internal/morning/claim").json()["text"]
    assert text.startswith("Good morning!") and "Today, Thu 3 Dec" in text and "Dentist" in text
    assert api.post("/internal/morning/claim").json()["text"] is None             # once a day
    assert api.post("/internal/morning", json={"on": False}).json() == {"on": False, "at": "07:30"}
    clock["now"] = datetime(2026, 12, 4, 7, 31)
    assert api.post("/internal/morning/claim").json()["text"] is None             # switched off
    api.post("/internal/morning", json={"on": True})
    clock["now"] = datetime(2026, 12, 5, 7, 0)
    assert api.post("/internal/morning/claim").json()["text"] is None             # not yet
    clock["now"] = datetime(2026, 12, 5, 11, 0)
    assert api.post("/internal/morning/claim").json()["text"] is None             # too late for today


def test_tags_and_texts():
    assert tags_of("dentist #personal Thursday #Personal #2x #a/b") == ["personal", "a/b"]
    assert when_text({"kind": "task", "date": None}) == "no deadline"
    assert when_text({"kind": "event", "date": "2026-12-03", "start_time": "15:00", "end_time": "16:00"}) == \
        "Thu 3 Dec 2026, 15:00–16:00"


# ---------- the bot, with a fake Telegram, talking to the real web part ----------

class FakeTG:
    def __init__(self):
        self.sent, self.edits, self.answers, self.n = [], [], [], 100

    def send(self, chat_id, text, buttons=None, reply_to=None):
        self.n += 1
        self.sent.append({"chat": chat_id, "text": text, "buttons": buttons, "reply_to": reply_to, "id": self.n})
        return self.n

    def edit(self, chat_id, mid, text, buttons=None):
        self.edits.append({"id": mid, "text": text, "buttons": buttons})

    def answer(self, cid, text=None):
        self.answers.append((cid, text))

    def set_commands(self, c):
        pass


class ClientApi(CerberusApi):
    def __init__(self, client):
        self.c = client

    def _req(self, method, path, body=None):
        r = self.c.request(method, path, json=body)
        r.raise_for_status()
        return r.json()


def _msg(text, uid=OWNER, mid=1, **extra):
    m = {"message_id": mid, "from": {"id": uid}, "chat": {"id": uid, "type": "private"}, "date": 1795945200,
         **extra}
    if text is not None:
        m["text"] = text
    return {"update_id": mid, "message": m}


def _press(data, mid, uid=OWNER):
    return {"update_id": 900 + mid, "callback_query": {"id": f"q{mid}", "from": {"id": uid}, "data": data,
                                                       "message": {"message_id": mid, "text": "…",
                                                                   "chat": {"id": uid, "type": "private"}}}}


def test_bot_only_answers_me_and_a_note_waits_in_incoming(api, vault):
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("hello", uid=999))
    assert tg.sent == []                                                   # strangers get nothing
    bot.handle(_msg(None, mid=2, voice={"file_id": "x"}))                       # photos and PDFs: M6
    assert tg.sent[-1]["text"] == NOT_TEXT
    bot.handle(_msg("/week", mid=3))
    assert "• " in tg.sent[-1]["text"] or "Nothing planned" in tg.sent[-1]["text"]   # the real week: any date works
    bot.handle(_msg("dentist Thursday 3pm", mid=4))
    status = tg.sent[-1]
    assert status["text"] == "Reading it…" and status["reply_to"] == 4 and bot.pending
    _run(vault, [_item()])
    bot.poll()
    shown = tg.edits[-1]                                                   # "Reading it…" became the proposal
    assert shown["id"] == status["id"] and shown["text"].startswith("📥 In Incoming\n📅 Event: Dentist")
    assert "Thu 3 Dec 2026, 15:00" in shown["text"] and "📍 Praxis Example" in shown["text"]
    assert shown["text"].endswith("Decide in Incoming or with /incoming. Reply to this message to correct it.")
    assert shown["buttons"] is None and not bot.pending                    # it waits in Incoming (7 Dec)
    pid = bot.shown[status["id"]]
    # a message from before 7 Dec still has Add · Edit · Cancel
    bot.handle(_press(f"a:{pid}", status["id"], uid=999))                  # a stranger's button press
    assert not [t for t in read_tasks(vault).tasks if t.fields.get("source") == "telegram-bot"]
    bot.handle(_press(f"a:{pid}", status["id"]))
    assert tg.edits[-1]["text"].startswith("✅ Added to TaskNotes") and tg.edits[-1]["buttons"] is None
    assert [t.title for t in read_tasks(vault).tasks if t.fields.get("source") == "telegram-bot"] == ["Dentist"]


def test_bot_edit_corrects_and_says_why_it_waits(api, vault):
    clock = {"now": datetime.now(timezone.utc)}
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api), clock=lambda: clock["now"])
    bot.handle(_msg("dentist Thursday 3pm", mid=4))
    clock["now"] += timedelta(seconds=20)
    bot.poll()                                                             # no worker running
    assert "not read yet: the worker isn't running" in tg.sent[-1]["text"]
    _run(vault, [_item()])
    bot.poll()
    first = tg.edits[-1]
    pid = bot.shown[first["id"]]
    bot.handle(_press(f"e:{pid}", first["id"]))                            # Edit on a message from before 7 Dec
    assert tg.edits[-1]["buttons"] and "waiting for your correction" in tg.edits[-1]["text"]   # buttons stay
    bot.handle(_msg("at 4pm", mid=7))
    assert tg.sent[-1]["text"] == "Correcting…"
    _run(vault, [_item(start="16:00")])
    bot.poll()
    assert any(e["id"] == first["id"] and e["text"].startswith("✏️ Corrected") for e in tg.edits)
    assert "16:00" in tg.edits[-1]["text"]
    con = connect(vault.db_path)
    assert [r[0] for r in con.execute("SELECT status FROM incoming ORDER BY id")] == ["replaced", "new"]


def test_bot_commands(api, vault):
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("/incoming"))
    assert tg.sent[-1]["text"] == "Incoming: 0 waiting\n\nNothing more waiting."
    bot.handle(_msg("/morning off", mid=2))
    assert tg.sent[-1]["text"] == "Morning message: off."
    bot.handle(_msg("/morning on", mid=3))
    assert tg.sent[-1]["text"] == "Morning message at 07:30: on."
    bot.handle(_msg("/nonsense", mid=4))
    assert tg.sent[-1]["text"].startswith("I don't know that command.")


def test_telegram_connects_over_ipv4_first():
    import socket

    from cerberus.bot.bot import _kind
    from cerberus.bot.telegram import ipv4_first

    infos = [(socket.AF_INET6, 1, 6, "", ("2001:db8::1", 443, 0, 0)), (socket.AF_INET, 1, 6, "", ("192.0.2.1", 443))]
    assert [i[0] for i in ipv4_first(infos)] == [socket.AF_INET, socket.AF_INET6]
    assert _kind(_msg("/week@Cerberus_bot")) == "/week" and _kind(_msg("dentist at 3")) == "note"
    assert _kind(_press("a:1", 5)) == "button"
