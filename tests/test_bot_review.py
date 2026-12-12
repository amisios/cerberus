"""Going through Incoming in the bot: one proposal at a time in one message — Add, Reject, Already, Edit, Later;
Dismiss for a change; Undo for the last choice; started by /incoming or the morning message's button."""

from datetime import datetime, timezone

from cerberus.bot.bot import Bot
from cerberus.db import connect
from cerberus.incoming import actions
from cerberus.pipeline.chat_jobs import FOUND_NOTE, run_chat_jobs
from cerberus.pipeline.extract_batch import run_extract
from cerberus.tasknotes.reader import read_tasks
from cerberus.web import internal_routes

from mailfakes import FakeRouter, mail
from test_m3 import _setup
from test_m4 import ClientApi, FakeTG, _msg, _press, api  # noqa: F401  (api: the internal API, logged in)


def _item(kind, title, day, start=None, end=None):
    return {"type": kind, "title": title, "date": day, "start_time": start, "end_time": end, "location": None,
            "timezone": None, "cancelled": False}


def _incoming(vault):
    """Three waiting proposals from mail: an event (3 Dec), a task (4 Dec), a change (10 Dec)."""
    mails = [mail(2, 1, "2026-11-28T10:00:00", "Coffee", "Can we meet Thursday at 9:00?"),
             mail(3, 1, "2026-11-28T11:00:00", "Rent", "Before we meet: please pay the rent by Friday."),
             mail(4, 1, "2026-11-28T12:00:00", "Dentist moved", "We meet at the dentist on the 10th instead.")]
    found = {"Coffee": [_item("event", "Call with Sam", "2026-12-03", "09:00", "09:30")],
             "Rent": [_item("task", "Pay the rent", "2026-12-04")],
             "Dentist moved": [_item("change", "Dentist", "2026-12-10", "15:00")]}

    def model(prompt):
        return {"items": next((v for k, v in found.items() if f"Subject: {k}" in prompt), [])}
    con, fake, router, now = _setup(vault, mails, model)
    run_extract(vault, con, router, fake, now)
    return con, {r["title"]: r["id"] for r in con.execute("SELECT id, title FROM incoming")}


def _buttons(entry):
    return [data for row in entry["buttons"] or [] for _, data in row]


def test_going_through_incoming(api, vault):
    con, ids = _incoming(vault)
    sam, rent, dentist = ids["Call with Sam"], ids["Pay the rent"], ids["Dentist"]
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("/incoming"))
    first = tg.sent[-1]
    assert first["text"].startswith("Incoming: 3 waiting\n\n📅 Event: Call with Sam")
    assert '✉ Sam Example: "Coffee"' in first["text"]
    assert _buttons(first) == [f"ia:{sam}", f"ir:{sam}", f"ik:{sam}", f"ie:{sam}", f"il:{sam}"]
    msg = first["id"]

    bot.handle(_press(f"ia:{sam}", msg))                                   # Add
    shown = tg.edits[-1]
    assert shown["id"] == msg and shown["text"].startswith("Incoming: 2 waiting\n✅ Added: Call with Sam (Thu 3 Dec")
    assert "☑️ Task: Pay the rent" in shown["text"] and f"iu:{sam}" in _buttons(shown)
    assert any(t.title == "Call with Sam" for t in read_tasks(vault).tasks)
    row = con.execute("SELECT status, decided_by FROM incoming WHERE id=?", (sam,)).fetchone()
    assert (row["status"], row["decided_by"]) == ("added", "bot")

    bot.handle(_press(f"iu:{sam}", msg))                                   # Undo: the entry goes, it waits again
    assert not any(t.title == "Call with Sam" for t in read_tasks(vault).tasks)
    assert "📅 Event: Call with Sam" in tg.edits[-1]["text"] and "↩" in tg.edits[-1]["text"]

    bot.handle(_press(f"il:{sam}", msg))                                   # Later: set aside this round
    assert tg.edits[-1]["text"].startswith("Incoming: 3 waiting (1 for later)\n⏭ For later: Call with Sam")
    bot.handle(_press(f"ik:{rent}", msg))                                  # Already in the calendar
    change = tg.edits[-1]
    assert "Apply it on the web page" in change["text"] and _buttons(change)[:2] == [f"id:{dentist}", f"il:{dentist}"]
    bot.handle(_press(f"id:{dentist}", msg))                               # Dismiss the change
    assert "Nothing more for now: 1 set aside for later" in tg.edits[-1]["text"]
    status = dict(con.execute("SELECT id, status FROM incoming").fetchall())
    assert (status[sam], status[rent], status[dentist]) == ("new", "already", "dismissed")


def test_a_proposal_handled_elsewhere_meanwhile(api, vault):
    con, ids = _incoming(vault)
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("/incoming"))
    actions.reject(vault, ids["Call with Sam"], by="web")                 # decided on the web page meanwhile
    bot.handle(_press(f"ia:{ids['Call with Sam']}", tg.sent[-1]["id"]))
    text = tg.edits[-1]["text"]
    assert "⚠ Call with Sam:" in text and "☑️ Task: Pay the rent" in text  # says so, and moves on
    old = tg.sent[-1]["id"]
    bot.handle(_msg("/incoming", mid=2))                                   # a new round closes the old message
    assert any(e["id"] == old and "closed" in e["text"] for e in tg.edits)


def test_edit_keeps_the_mail_and_the_round_goes_on_below(api, vault):
    con, ids = _incoming(vault)
    sam = ids["Call with Sam"]
    con.execute("UPDATE incoming SET timezone='Europe/Athens', tag='work' WHERE id=?", (sam,))
    con.commit()
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.handle(_msg("/incoming"))
    review = tg.sent[-1]["id"]
    bot.handle(_press(f"ie:{sam}", review))
    shown = tg.edits[-1]                                    # the proposal stays on screen while I write
    assert "✏️ Write what should change" in shown["text"] and "📅 Event: Call with Sam" in shown["text"]
    assert tg.sent[-1]["text"].startswith("What should change?")
    bot.handle(_msg("at 10:00 please", mid=5))
    correcting = tg.sent[-1]
    assert correcting["text"] == "Correcting…"
    prompts = []
    router = FakeRouter(extract_fn=lambda p: prompts.append(p) or {"items": [
        {**_item("event", "Call with Sam", "2026-12-03", "10:00", "10:30")}]})
    run_chat_jobs(vault, con, router, datetime.now(timezone.utc))
    assert FOUND_NOTE in prompts[0] and "at 10:00 please" in prompts[0] and "Can we meet" not in prompts[0]
    old, new = con.execute("SELECT * FROM incoming WHERE title='Call with Sam' ORDER BY id").fetchall()
    assert old["status"] == "replaced"
    assert (new["mail_id"], new["source"], new["tag"], new["timezone"], new["start_time"]) == \
        (old["mail_id"], "model", "work", "Europe/Athens", "10:00")
    bot.poll()                    # the round continues below: the "Correcting…" message shows the corrected version
    assert any(e["id"] == review and e["text"] == "Incoming: continued below." for e in tg.edits)
    below = tg.edits[-1]
    assert below["id"] == correcting["id"] and below["text"].startswith("Incoming: 3 waiting\n✏️ Corrected: Call with Sam")
    assert "10:00" in below["text"] and f"ia:{new['id']}" in _buttons(below)
    bot.handle(_press(f"ia:{new['id']}", correcting["id"]))                # Add it there, and on to the next
    after = tg.edits[-1]
    assert after["id"] == correcting["id"] and "✅ Added: Call with Sam" in after["text"] and "Pay the rent" in after["text"]


def test_the_morning_message_offers_to_go_through_them(api, vault, monkeypatch):
    _incoming(vault)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, 7, 35).replace(tzinfo=tz)
    monkeypatch.setattr(internal_routes, "datetime", Fixed)
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api))
    bot.morning()
    morning = tg.sent[-1]
    assert morning["text"].startswith("Good morning!") and morning["buttons"] == [[("📋 Go through them (3)", "is:0")]]
    bot.handle(_press("is:0", morning["id"]))
    assert tg.sent[-1]["text"].startswith("Incoming: 3 waiting") and tg.sent[-1]["id"] != morning["id"]
