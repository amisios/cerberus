"""M7: who an event or task is with — the person notes of the people in a mail or chat-day.

The names come from my message archiver: its Contacts tab links each contact (numbers, emails, Signal and WhatsApp
identities) to a person note in my vault (`GET /api/person?value=…`). Message text never decides who is added, and
Cerberus needs no access to the vault for this. Only people with a person note are found, never me: my own mail
addresses, my own chat messages, and any note those addresses map to are left out. With the archiver switched off or
unreachable there are simply no people; nothing fails.

A mail: sender, To, Cc (in that order). A direct chat: the other person. A group chat-day: the members who wrote in
it. At most MAX_PEOPLE, without duplicates.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime

from .chats.archiver import ChatArchiverClient, ChatArchiverError
from .chats.fetch import day_messages
from .config import Settings

log = logging.getLogger("cerberus.people")
MAX_PEOPLE = 8


def lookup_client(settings: Settings) -> ChatArchiverClient | None:
    if not (settings.message_archiver_url and settings.message_archiver_token):
        return None
    return ChatArchiverClient(settings.message_archiver_url, settings.message_archiver_token, timeout=20)


class People:
    """One lookup per run: each value is asked once; a failure switches the lookup off for the rest of the run."""

    def __init__(self, settings: Settings, con: sqlite3.Connection, client=None):
        self.client = client if client is not None else lookup_client(settings)
        self.memo: dict[str, list[str]] = {}
        self.failed = False
        self.own = {r[0].strip().lower() for r in con.execute("SELECT address FROM accounts") if r[0] and r[0].strip()}
        self.own |= set(settings.my_addresses)          # e.g. a work address I forward from (MY_ADDRESSES)
        self._own_notes: set[str] | None = None

    def _notes(self, values: list[str]) -> dict[str, list[str]]:
        if self.client is None or self.failed:
            return {}
        todo = [v for v in values if v not in self.memo]
        if todo:
            try:
                found = self.client.person_notes(todo)
            except ChatArchiverError as e:
                log.warning("people: the message archiver didn't answer (%s); no people this run", e)
                self.failed = True
                return {}
            for v in todo:
                self.memo[v] = found.get(v, [])
        return {v: self.memo.get(v, []) for v in values}

    def _mine(self) -> set[str]:
        """My own person note, if my addresses lead to one."""
        if self._own_notes is None:
            self._own_notes = {n for ns in self._notes(sorted(self.own)).values() for n in ns}
        return self._own_notes

    def of_values(self, values: list[str | None]) -> list[str]:
        vals = [v for v in dict.fromkeys((v or "").strip() for v in values) if v and v.lower() not in self.own]
        if not vals or self.client is None:
            return []
        found, mine, out = self._notes(vals), self._mine(), []
        for v in vals:
            for n in found.get(v, []):
                if n not in mine and n not in out:
                    out.append(n)
        return out[:MAX_PEOPLE]

    def of_mail(self, mail: sqlite3.Row) -> list[str]:
        return self.of_values([mail["from_addr"], *json.loads(mail["to_addrs"] or "[]"),
                               *json.loads(mail["cc_addrs"] or "[]")])

    def of_chat(self, con: sqlite3.Connection, chat_id: int, start: datetime, end: datetime) -> list[str]:
        chat = con.execute("SELECT kind, identifier FROM chats WHERE id=?", (chat_id,)).fetchone()
        if chat is None:
            return []
        if (chat["kind"] or "direct") == "direct":
            return self.of_values([chat["identifier"]])
        return self.of_values([m["sender_id"] for m in day_messages(con, chat_id, start, end) if not m["from_me"]])

    def of_row(self, con: sqlite3.Connection, settings: Settings, mail: sqlite3.Row) -> list[str]:
        """A mail or a chat-day (its own window); anything else (my notes and files) has no people."""
        if mail["kind"] == "mail":
            return self.of_mail(mail)
        if mail["kind"] == "chat":
            from .chats.context import new_window
            start, end = new_window(mail, settings)
            return self.of_chat(con, mail["chat_id"], start, end)
        return []


def people_json(names: list[str] | None) -> str | None:
    return json.dumps(names, ensure_ascii=False) if names else None


def people_of(row) -> list[str]:
    """The people stored on a proposal (incoming.people)."""
    try:
        return [p for p in json.loads(row["people"] or "[]") if isinstance(p, str)]
    except (ValueError, TypeError, IndexError, KeyError):
        return []
