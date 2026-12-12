"""What I send the bot waits in Incoming (8 Dec): the bot's answer has no buttons, I decide on the web page or with
/incoming. A proposal decided elsewhere gets its message updated; older messages' buttons and corrections on a
proposal handled meanwhile say so instead of acting (no second proposal, no misleading "Not added")."""

from datetime import datetime, timedelta, timezone

from cerberus.bot.bot import Bot
from cerberus.bot.texts import CORRECTION_EMPTY
from cerberus.db import connect
from cerberus.incoming import actions
from cerberus.tasknotes.reader import read_tasks

from test_m4 import ClientApi, FakeTG, _item, _msg, _press, _run, api  # noqa: F401  (api: the fixture)


def _shown(vault, api, text="dentist Thursday 3pm", items=None):
    """A note sent, read by the model, shown by the bot: (bot, fake Telegram, clock, message id, proposal id)."""
    clock = {"now": datetime.now(timezone.utc)}
    tg = FakeTG()
    bot = Bot(vault, tg, ClientApi(api), clock=lambda: clock["now"])
    bot.handle(_msg(text, mid=4))
    _run(vault, [_item()] if items is None else items)
    bot.poll()
    mid = tg.edits[-1]["id"]
    return bot, tg, clock, mid, bot.shown[mid]


def _rows(vault):
    con = connect(vault.db_path)
    try:
        return con.execute("SELECT id, status FROM incoming ORDER BY id").fetchall()
    finally:
        con.close()


def _entries(vault):
    return [t for t in read_tasks(vault).tasks if t.fields.get("source") == "telegram-bot"]


def test_a_proposal_decided_on_the_web_page_updates_its_message(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    assert tg.edits[-1]["text"].startswith("📥 In Incoming") and tg.edits[-1]["buttons"] is None
    bot.refresh()                                                          # nothing changed: no edit
    n = len(tg.edits)
    assert n and tg.edits[-1]["text"].startswith("📥 In Incoming")
    actions.add(vault, pid, by="web")
    bot.refresh()
    assert len(tg.edits) == n                                              # once a minute, not on every loop
    clock["now"] += timedelta(seconds=61)
    bot.refresh()
    e = tg.edits[-1]
    assert e["id"] == mid and e["buttons"] is None
    assert e["text"].startswith("✅ Added to TaskNotes — on the web page\n📅 Event: Dentist")
    actions.undo(vault, pid, by="web")                                     # waits again
    clock["now"] += timedelta(seconds=61)
    bot.refresh()
    assert tg.edits[-1]["text"].startswith("📥 In Incoming\n📅 Event: Dentist")
    actions.reject(vault, pid, by="llm")
    clock["now"] += timedelta(seconds=61)
    bot.refresh()
    assert tg.edits[-1]["text"].startswith("✖ Not added — by the LLM")


def test_old_buttons_on_a_proposal_added_on_the_web_page_say_so(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    actions.add(vault, pid, by="web")
    for action in ("a", "c", "e"):                                         # a message from before 8 Dec
        bot.handle(_press(f"{action}:{pid}", mid))
        assert tg.edits[-1]["text"].startswith("✅ Added to TaskNotes — on the web page")
        assert tg.edits[-1]["buttons"] is None and tg.answers[-1][1] == "Already handled"
    assert bot.awaiting is None                                            # Edit didn't wait for a correction
    assert len(_entries(vault)) == 1 and [r["status"] for r in _rows(vault)] == ["added"]   # Cancel removed nothing


def test_a_correction_of_a_handled_proposal_is_refused(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    actions.reject(vault, pid, by="web")
    bot.handle(_msg("at 16:00", mid=9, reply_to_message={"message_id": mid}))
    assert tg.sent[-1]["text"] == ("Not corrected: that proposal was already handled (✖ Not added — on the web "
                                   "page). Send a new note if something changed.")
    assert tg.edits[-1]["text"].startswith("✖ Not added — on the web page")      # its message says so too
    con = connect(vault.db_path)
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1 and len(_rows(vault)) == 1


def test_a_correction_overtaken_by_a_choice_on_the_web_page_makes_nothing(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    bot.handle(_msg("at 16:00", mid=9, reply_to_message={"message_id": mid}))
    assert tg.sent[-1]["text"] == "Correcting…"
    actions.add(vault, pid, by="web")                                      # before the worker reads the correction
    rep, router = _run(vault, [_item(start="16:00")])
    assert rep.proposals == 0 and router.calls == []                       # the model isn't even asked
    bot.poll()
    assert any("Not corrected: that proposal was already handled (✅ Added to TaskNotes — on the web page)"
               in e["text"] for e in tg.edits)
    assert [r["status"] for r in _rows(vault)] == ["added"] and len(_entries(vault)) == 1


def test_a_correction_that_finds_nothing_says_the_proposal_is_unchanged(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    bot.handle(_msg("hmm", mid=9, reply_to_message={"message_id": mid}))
    _run(vault, [])
    bot.poll()
    assert tg.edits[-1]["text"] == CORRECTION_EMPTY
    assert [r["status"] for r in _rows(vault)] == ["new"]


def test_going_through_incoming_a_correction_of_a_proposal_handled_meanwhile(api, vault):
    bot, tg, clock, mid, pid = _shown(vault, api)
    bot.handle(_msg("/incoming", mid=10))
    review = tg.sent[-1]["id"]
    bot.handle(_press(f"ie:{pid}", review))
    actions.add(vault, pid, by="web")
    bot.handle(_msg("at 16:00", mid=11))
    assert "⚠ Not corrected: that proposal was already handled (✅ Added to TaskNotes — on the web page)" in \
        tg.edits[-1]["text"] and tg.edits[-1]["id"] == review
    assert bot.review["editing"] is None and len(_rows(vault)) == 1
