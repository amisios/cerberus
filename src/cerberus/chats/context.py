"""What the model reads for a chat-day: the chat's header, earlier messages as context, and the NEW messages.

Context = the larger of the last CHAT_CONTEXT_MESSAGES messages or everything from the last CHAT_CONTEXT_DAYS
days before the new part, at most CHAT_CONTEXT_MAX messages (the oldest are cut). It is for understanding only:
the model proposes only what the NEW messages arrange, confirm, change or cancel.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

from ..config import Settings
from ..db import utc_iso
from .fetch import day_messages, day_window
from .render import render

NETWORKS = {"whatsapp": "WhatsApp", "signal": "Signal"}
KINDS = {"direct": "direct chat", "group": "group chat", "announcement": "announcement channel"}


def context_messages(con: sqlite3.Connection, settings: Settings, chat_id: int, before: datetime) -> list[sqlite3.Row]:
    since = before - timedelta(days=settings.chat_context_days)
    by_days = con.execute("SELECT * FROM chat_messages WHERE chat_id=? AND time<? AND time>=? ORDER BY time, id",
                          (chat_id, utc_iso(before), utc_iso(since))).fetchall()
    last_n = con.execute("SELECT * FROM (SELECT * FROM chat_messages WHERE chat_id=? AND time<? "
                         "ORDER BY time DESC, id DESC LIMIT ?) ORDER BY time, id",
                         (chat_id, utc_iso(before), settings.chat_context_messages)).fetchall()
    rows = by_days if len(by_days) >= len(last_n) else last_n
    return rows[-settings.chat_context_max:]


def chat_of(con: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM chats WHERE id=?", (row["chat_id"],)).fetchone()


def chat_header(chat: sqlite3.Row | None) -> str:
    if chat is None:
        return "CHAT: (unknown)"
    return (f'CHAT: "{chat["name"]}" — {NETWORKS.get(chat["network"], chat["network"])} '
            f'{KINDS.get(chat["kind"] or "direct", chat["kind"])}; my account: {chat["account"] or "?"}. '
            f'"me" is the reader.')


def new_window(row: sqlite3.Row, settings: Settings) -> tuple[datetime, datetime]:
    return day_window(date.fromisoformat(row["chat_day"]), settings.chat_day_ends, settings.tz)


def chat_state(con: sqlite3.Connection, row: sqlite3.Row, settings: Settings,
               new_from: datetime | None = None, new_to: datetime | None = None) -> str:
    """The text for the decision questions (one chat-day) and the field-filling (one or more chat-days)."""
    tz = settings.tz
    start, end = new_window(row, settings)
    new_from, new_to = new_from or start, new_to or end
    new = day_messages(con, row["chat_id"], new_from, new_to)
    ctx = context_messages(con, settings, row["chat_id"], new_from)
    first, last = new_from.astimezone(tz), (new_to - timedelta(seconds=1)).astimezone(tz)
    span = f"{first:%Y-%m-%d %a %H:%M} – {last:%Y-%m-%d %a %H:%M}"
    parts = [chat_header(chat_of(con, row)), ""]
    if ctx:
        parts += ["EARLIER MESSAGES (context only, read before):", render(ctx, tz), ""]
    parts += [f"NEW MESSAGES ({span}):", render(new, tz) if new else (row["text_clean"] or "(none)")]
    return "\n".join(parts)


MAX_OPEN_TASKS = 10


def open_tasks(con: sqlite3.Connection, chat_id: int, before_day: str) -> list[sqlite3.Row]:
    """This chat's tasks still waiting in Incoming, proposed from earlier chat-days (newest first, at most 10). The
    model may say a later chat-day shows them done; what I added, rejected or handled otherwise isn't listed."""
    return con.execute(
        "SELECT i.id, i.title, i.date, m.chat_day FROM incoming i JOIN mails m ON m.id=i.mail_id "
        "WHERE i.status='new' AND i.kind='task' AND i.source='model' AND m.kind='chat' AND m.chat_id=? "
        "AND m.chat_day<? ORDER BY i.id DESC LIMIT ?", (chat_id, before_day, MAX_OPEN_TASKS)).fetchall()


def open_tasks_block(tasks: list[sqlite3.Row]) -> str:
    lines = ["OPEN TASKS (proposed from this chat on earlier days, still waiting for my decision):"]
    for n, t in enumerate(tasks, 1):
        lines.append(f"T{n}: {t['title']}" + (f" — deadline {t['date']}" if t["date"] else "")
                     + f" (from the messages of {t['chat_day']})")
    return "\n".join(lines)


def my_message_times(con: sqlite3.Connection, chat_id: int, start: datetime, end: datetime,
                     tz) -> dict[str, datetime]:
    """HH:MM → when, for the messages of "me" in a window: a "done in the chat" counts only at one of these times
    (the latest message at that minute)."""
    out: dict[str, datetime] = {}
    for m in day_messages(con, chat_id, start, end):
        if m["from_me"]:
            when = datetime.fromisoformat(m["time"]).astimezone(tz)
            out[when.strftime("%H:%M")] = when
    return out
