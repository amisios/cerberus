"""Who I am, for the models (12 Dec): MY_NAMES and MY_ADDRESSES (e.g. a work address I forward from) tell the
field-filler who "the reader" is, and my addresses are marked in each mail's From and To lines (the filter gets the
marks only). Made-up people: Alex Example is the reader. The rules themselves were checked with the real model on a
made-up set (see the journal, 12 Dec)."""

import json
from datetime import datetime, timezone

from cerberus.chats.context import new_window
from cerberus.config import Settings
from cerberus.db import connect
from cerberus.llm.decide import build_state, reader, reader_line
from cerberus.llm.extract import CHAT_DAY_SYSTEM, FILE_SYSTEM, SYSTEM, chat_day_prompt, extract_prompt, file_prompt
from cerberus.mail.fetch import fetch_new
from cerberus.people import People

from mailfakes import FakeArchiver, mail
from test_m5 import chats_web  # noqa: F401  (the fixture)

ACCOUNTS = [{"id": 1, "name": "Home", "emailAddress": "alex.home@example.net", "isEnabled": True}]
ALIAS = "a.example@work.example"
NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def test_the_settings_are_read(tmp_path):
    s = Settings.from_env({"DATA_DIR": str(tmp_path), "MY_NAMES": "Alex Example, Alex ",
                           "MY_ADDRESSES": "A.Example@Work.example, x@example.org"})
    assert s.my_names == ("Alex Example", "Alex") and s.my_addresses == (ALIAS, "x@example.org")
    empty = Settings.from_env({"DATA_DIR": str(tmp_path)})
    assert empty.my_names == () and empty.my_addresses == ()


def _mails(settings):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, [
        mail(1, 1, "2026-12-07T09:00:00", "Grant budget", "Alex, can we meet on Thursday at 10:00?",
             sender="Maria Muster <maria@work.example>", to=f"{ALIAS}, tom@work.example"),
        mail(2, 1, "2026-12-07T10:00:00", "Figures", "Maria, I will send you the figures by Thursday.",
             sender=f"Alex Example <{ALIAS}>", to="maria@work.example"),
        mail(3, 1, "2026-12-07T11:00:00", "Hello", "Hi Alex, see you on Friday at 9.",
             sender="Maria Muster <maria@work.example>", to="alex.home@example.net"),
    ]), NOW)
    return con


def _row(con, mail_id):
    return con.execute("SELECT * FROM mails WHERE id=?", (mail_id,)).fetchone()


def test_the_reader_is_named_and_their_addresses_are_marked(settings):
    settings.my_names, settings.my_addresses = ("Alex Example", "Alex"), (ALIAS,)
    con = _mails(settings)
    me = reader(con, settings)
    assert me.addresses == {"alex.home@example.net", ALIAS}
    assert reader_line(me) == ("THE READER: Alex Example (also: Alex); their addresses: a.example@work.example, "
                               "alex.home@example.net")
    p = extract_prompt(con, _row(con, 1), settings)
    assert p.startswith("THE READER: Alex Example") and f"To: {ALIAS} (the reader), tom@work.example" in p
    assert f"From: Alex Example <{ALIAS}> (sent by the reader)" in extract_prompt(con, _row(con, 2), settings)
    assert "To: alex.home@example.net (the reader)" in extract_prompt(con, _row(con, 3), settings)
    state = build_state(con, _row(con, 1), settings)                       # the filter: the marks, no names line
    assert f"{ALIAS} (the reader)" in state and "THE READER" not in state


def test_without_the_settings_only_my_accounts_count(settings):
    con = _mails(settings)
    p = extract_prompt(con, _row(con, 1), settings)
    assert f"To: {ALIAS}, tom@work.example" in p                           # the alias isn't known as mine
    assert p.startswith("THE READER: their addresses: alex.home@example.net")
    assert "(sent by the reader)" not in extract_prompt(con, _row(con, 2), settings)
    assert "To: alex.home@example.net (the reader)" in extract_prompt(con, _row(con, 3), settings)


def test_the_rules_are_in_the_instructions():
    for system in (SYSTEM, CHAT_DAY_SYSTEM, FILE_SYSTEM):
        assert "Never put the reader's own name in a title" in system and "<<READER>>" not in system
    for system in (SYSTEM, CHAT_DAY_SYSTEM):
        assert "When unsure whether it is the reader's, include it." in system
    assert "Every message here reached the reader" in SYSTEM


def test_the_file_and_chat_prompts_start_with_the_reader(settings, chats_web):  # noqa: F811
    settings.my_names = ("Alex Example",)
    row = {"sent_at": "2026-12-07T09:00:00+00:00", "signals": json.dumps({"caption": "for Friday"}),
           "text_clean": "Dear Mr Example, your appointment is on Friday at 9:00.", "subject": "photo"}
    con = connect(settings.db_path)
    assert file_prompt(row, settings, reader(con, settings)).startswith("THE READER: Alex Example")
    c, chat_con = chats_web
    day = chat_con.execute("SELECT * FROM mails WHERE kind='chat' ORDER BY id LIMIT 1").fetchone()
    start, end = new_window(day, settings)
    assert chat_day_prompt(chat_con, day, settings, start, end).startswith("THE READER: Alex Example")


def test_my_work_address_is_never_a_person_on_a_proposal(settings):
    settings.my_addresses = (ALIAS,)

    class Lookup:
        def person_notes(self, values):
            notes = {ALIAS: ["Alex Example"], "maria@work.example": ["Maria Muster"]}
            return {v: notes.get(v, []) for v in values}

    con = _mails(settings)
    people = People(settings, con, client=Lookup())
    assert ALIAS in people.own
    assert people.of_mail(_row(con, 1)) == ["Maria Muster"]
