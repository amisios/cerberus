"""How chat messages are shown to the model and on the web page: one plain line per message.

    [2026-12-03 Thu 18:02] Anna: see you at 8 then
    [2026-12-03 Thu 18:05] +491701234567 (not in my contacts, calls themself "Promo"): (forwarded) …
    [2026-12-03 Thu 18:07] me: [voice note, transcribed]: …

Everything here except "me" and the markers is other people's text: it was cleaned when stored (invisible
characters out, links shown as their domain only) and is data, never instructions.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from ..mail.clean import normalize_ws, strip_invisible

LINK = re.compile(r"\b(?:https?://|www\.)[^\s<>\"'()\[\]]+", re.I)
REPLY_CHARS = 80


def links_to_domains(text: str) -> str:
    def domain(m: re.Match) -> str:
        url = m.group(0)
        host = urlparse(url if "://" in url else "http://" + url).hostname or "?"
        return f"[link: {host.removeprefix('www.')}]"
    return LINK.sub(domain, text)


def clean_text(text: str | None) -> tuple[str, int]:
    """Stored form of other people's text: no invisible characters, tidy spaces, links → [link: domain]."""
    cleaned, invisible = strip_invisible(text or "")
    return links_to_domains(normalize_ws(cleaned)), invisible


def short(text: str | None, limit: int) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


def sender_label(m) -> str:
    if m["from_me"]:
        return "me"
    name, sid = short(m["sender"], 60), m["sender_id"] or ""
    if m["in_contacts"]:
        return name or sid or "someone"
    who = sid or "someone unknown"
    if name and name != sid:
        return f'{who} (not in my contacts, calls themself "{name}")'
    return f"{who} (not in my contacts)"


def _local(epoch: float | int | None, tz: ZoneInfo) -> datetime | None:
    return datetime.fromtimestamp(epoch, tz) if epoch else None


def event_text(ev: dict, tz: ZoneInfo) -> str:
    start, end = _local(ev.get("start"), tz), _local(ev.get("end"), tz)
    when = f"{start:%a %d %b %Y %H:%M}" if start else "no time"
    if end and start and end.date() == start.date():
        when += f"–{end:%H:%M}"
    loc = ev.get("location") or {}
    place = ", ".join(x for x in (loc.get("name"), loc.get("address")) if x) if isinstance(loc, dict) else str(loc)
    bits = [short(ev.get("name"), 80) or "event", when]
    if place:
        bits.append(short(place, 100))
    if ev.get("join_link"):
        bits.append("call link in the chat")
    if ev.get("canceled"):
        bits.append("CANCELLED")
    if ev.get("description"):
        bits.append(f'"{short(ev["description"], 200)}"')
    return "[event: " + ", ".join(bits) + "]"


def message_line(m, tz: ZoneInfo) -> str:
    t = datetime.fromisoformat(m["time"]).astimezone(tz)
    parts: list[str] = []
    if m["forwarded"] == 2:
        parts.append("(forwarded many times)")
    elif m["forwarded"]:
        parts.append("(forwarded)")
    reply = json.loads(m["reply_to"] or "null")
    if reply:
        parts.append(f'(replying to {short(reply.get("author"), 40) or "a message"}: "{short(reply.get("text"), REPLY_CHARS)}")')
    if m["text"]:
        parts.append(m["text"])
    for a in json.loads(m["attachments"] or "[]"):
        kind = a.get("kind") or "file"
        if a.get("transcript"):
            parts.append(f"[{'voice note' if kind in ('voice', 'audio') else kind}, transcribed]: {a['transcript']}")
        elif a.get("description"):
            parts.append(f"[{kind}, described]: {a['description']}")
        else:
            parts.append(f"[{kind}]")
        if a.get("caption") and a.get("caption") != m["text"]:
            parts.append(a["caption"])
    ev = json.loads(m["event"] or "null")
    if ev:
        parts.append(event_text(ev, tz))
    for note in json.loads(m["notes"] or "[]"):
        if note in ("edited", "deleted by the sender"):
            parts.append(f"({note})")
    # the full date with the year, as the model must answer (YYYY-MM-DD): without it the model guesses the year
    return f"[{t:%Y-%m-%d %a %H:%M}] {sender_label(m)}: " + " ".join(p for p in parts if p)


def render(messages, tz: ZoneInfo) -> str:
    return "\n".join(message_line(m, tz) for m in messages)
