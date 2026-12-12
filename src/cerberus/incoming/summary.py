"""Incoming for the bot, as plain text: the morning message's list (what came in since the last one), and going
through Incoming one proposal at a time (/incoming: the next proposal, where it came from, what's at that time).

Plain text only: the bot sends no markup, so titles that came from other people's messages can't format or link
anything. Times are shown in the default zone, as in the calendar.
"""

from __future__ import annotations

import sqlite3
from datetime import date, time

from ..config import Settings
from ..people import people_of
from .actions import _zone, to_default

LIMIT = 10
NETWORKS = {"whatsapp": "WhatsApp", "signal": "Signal"}


def _source(r: sqlite3.Row) -> str:
    if r["source"] == "invitation":
        return "invitation"
    if r["source"] == "chat-event":
        return "WhatsApp event"
    if r["source"] == "telegram":
        return "photo/PDF" if r["mail_kind"] == "file" else "Telegram"
    if r["mail_kind"] == "chat":
        return NETWORKS.get(r["network"], "chat")
    return "mail"


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _when(r: sqlite3.Row, settings: Settings) -> tuple[tuple, str]:
    """(sort key, text) for a proposal's date and time, converted to the default zone."""
    if not r["date"]:
        return (date.max, time.max), ""
    try:
        d0 = date.fromisoformat(r["date"])
        at = time.fromisoformat(r["start_time"]) if r["start_time"] else None
    except ValueError:
        return (date.max, time.max), ""
    d, t = to_default(d0, at, _zone(r["timezone"], settings), settings)
    text = _day(d) + (f" {t:%H:%M}" if t else "")
    return (d, t or time.min), text


def line(r: sqlite3.Row, settings: Settings) -> tuple[tuple, str]:
    key, when = _when(r, settings)
    warn = "⚠ " if r["warning"] else ""
    if r["kind"] == "task":
        head = f"due {when}: " if when else ""
    elif r["kind"] == "change":
        head = f"change, {when}: " if when else "change: "
    else:
        head = f"{when}: " if when else ""
    return key, f"• {warn}{head}{r['title']} ({_source(r)})"


def waiting_lines(con: sqlite3.Connection, settings: Settings, since: str | None = None,
                  limit: int = LIMIT) -> tuple[list[str], int]:
    """Lines for the proposals waiting in Incoming (only those created after `since`, a stored UTC time, if given),
    dated ones first by date and time; at most `limit`, then "…and N more". Returns (lines, how many there are)."""
    rows = con.execute(
        "SELECT i.*, m.kind AS mail_kind, c.network FROM incoming i LEFT JOIN mails m ON m.id=i.mail_id "
        "LEFT JOIN chats c ON c.id=m.chat_id WHERE i.status='new'" + (" AND i.created_at>?" if since else "")
        + " ORDER BY i.id", (since,) if since else ()).fetchall()
    shown = sorted((line(r, settings) for r in rows), key=lambda x: x[0])
    lines = [text for _, text in shown[:limit]]
    if len(shown) > limit:
        lines.append(f"…and {len(shown) - limit} more on the web page")
    return lines, len(rows)


def source_line(r: sqlite3.Row) -> str:
    """Where a proposal came from, for the bot's review: sender and subject, or the chat (plain text, short)."""
    from ..pipeline.items import plain
    if r["source"] == "telegram":
        return "📎 a photo or PDF you sent" if r["mail_kind"] == "file" else "✍️ typed in Telegram"
    if r["mail_kind"] == "chat" or r["source"] == "chat-event":
        name = r["chat_name"] or r["subject"] or "chat"
        return plain(f"💬 {NETWORKS.get(r['chat_network'], 'Chat')} · {name}", 120)
    who = r["from_name"] or r["from_addr"] or "?"
    what = "invitation from " if r["source"] == "invitation" else ""
    return plain(f"✉ {what}{who}: \"{r['subject'] or '(no subject)'}\"", 120)


def review_next(con: sqlite3.Connection, settings: Settings, later: set[int], tasks, first: int | None = None) -> dict:
    """The bot's review of Incoming: the first waiting proposal not set aside for later (in the web page's order) —
    or `first`, if it still waits (the one being corrected, or its corrected version) — with where it came from and
    what is already at that time; and how many wait."""
    from ..pipeline.chat_jobs import proposal
    from .actions import ROW_SQL, overlaps
    rows = con.execute(f"{ROW_SQL} WHERE i.status='new' ORDER BY i.date IS NULL, i.date, i.start_time, i.id").fetchall()
    aside = sum(1 for r in rows if r["id"] in later)
    nxt = next((r for r in rows if r["id"] == first), None) or next((r for r in rows if r["id"] not in later), None)
    if nxt is None:
        return {"waiting": len(rows), "later": aside, "proposal": None}
    return {"waiting": len(rows), "later": aside,
            "proposal": {**proposal(nxt), "source": source_line(nxt), "people": people_of(nxt),
                         "overlaps": overlaps(nxt, tasks, rows, settings)}}


def morning_part(con: sqlite3.Connection, settings: Settings, last_morning: str | None) -> str:
    """The morning message's Incoming part: what came in since the last morning message, and how many wait."""
    total = con.execute("SELECT COUNT(*) FROM incoming WHERE status='new'").fetchone()[0]
    if not total:
        return ""
    if last_morning is None:                       # the very first morning message: everything that waits
        lines, _ = waiting_lines(con, settings)
        return f"Incoming: {total} waiting:\n" + "\n".join(lines)
    lines, new = waiting_lines(con, settings, since=last_morning)
    if not new:
        return f"Incoming: nothing new; {total} waiting."
    return (f"Incoming: {new} new since the last morning message, {total} waiting in all:\n" + "\n".join(lines))
