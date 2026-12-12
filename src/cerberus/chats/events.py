"""WhatsApp events in a chat-day → proposals, with plain code (no model), like .ics invitations in mail.

The archiver stores an event's latest details: name, description, start and end (seconds since 1970),
location (name / address), a call link, and whether it was cancelled. A cancelled event becomes a "changes an
existing appointment" item with cancelled = true.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from ..config import Settings
from ..pipeline.items import plain
from .context import new_window
from .fetch import day_messages


def event_item(ev: dict, tz: ZoneInfo) -> dict | None:
    if not ev.get("start"):
        return None
    start = datetime.fromtimestamp(ev["start"], tz)
    end = datetime.fromtimestamp(ev["end"], tz) if ev.get("end") else None
    loc = ev.get("location") or {}
    place = ", ".join(x for x in (loc.get("name"), loc.get("address")) if x) if isinstance(loc, dict) else str(loc)
    if not place and ev.get("join_link"):
        place = "online (call link in the chat)"
    cancelled = bool(ev.get("canceled"))
    return {"kind": "change" if cancelled else "event", "title": plain(ev.get("name"), 80) or "WhatsApp event",
            "date": start.date().isoformat(), "start_time": start.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M") if end and end.date() == start.date() and end > start else None,
            "location": plain(place, 120) or None, "timezone": None, "recurrence": None, "cancelled": cancelled}


def chat_event_items(con: sqlite3.Connection, row: sqlite3.Row, settings: Settings) -> list[dict]:
    start, end = new_window(row, settings)
    items, seen = [], set()
    for m in day_messages(con, row["chat_id"], start, end):
        ev = json.loads(m["event"] or "null")
        it = event_item(ev, settings.tz) if ev else None
        if it is None:
            continue
        key = (ev.get("event_id") or it["title"].lower(), it["date"], it["start_time"], it["kind"])
        if key not in seen:
            seen.add(key)
            items.append(it)
    return items
