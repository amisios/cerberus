"""Fetching chats (plain code, no model): the archiver's chats and messages → `chats`, `chat_messages`, and
chat-days (rows in `mails` with kind='chat' and negative ids) waiting for the model.

- A chat-day runs from CHAT_DAY_ENDS (05:00) to 05:00 local time; it's named after the day it starts.
- Only complete chat-days are created, unless `partial` (Check now: today's half-finished day too).
- A chat-day with messages it didn't have before goes back to 'waiting' and is read again; the new reading
  replaces its own proposals that still wait (see pipeline/extract_batch.py).
- First start: chats active in the last CHAT_BACKFILL_DAYS days; their messages from a few days earlier are
  stored as context only.
- Disabled chats (the switch in the Accounts tab) are listed but not read.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..config import Settings
from ..db import finish_run, get_meta, set_meta, start_run, utc_iso
from .archiver import MAX_CONVERSATION, ChatArchiverClient, ChatArchiverError
from .render import clean_text, render, short

PAGE = 200


def chat_day_of(t: datetime, ends: time, tz: ZoneInfo) -> date:
    """The chat-day a moment belongs to: with ends=05:00, 04:30 on the 4th belongs to the 3rd."""
    local = t.astimezone(tz)
    return (local - timedelta(hours=ends.hour, minutes=ends.minute)).date()


def day_window(day: date, ends: time, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, ends, tz)
    return start, datetime.combine(day + timedelta(days=1), ends, tz)


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


@dataclass
class ChatFetchReport:
    chats_listed: int = 0
    chats_new: int = 0
    chats_read: int = 0
    disabled: int = 0
    messages_new: int = 0
    chat_days: int = 0          # created or to be read again
    requests: int = 0
    errors: list[str] = field(default_factory=list)

    def line(self) -> str:
        s = (f"chats: {self.chats_read} read ({self.chats_listed} listed, {self.chats_new} new, {self.disabled} "
             f"switched off), {self.messages_new} new messages → {self.chat_days} chat-days waiting; "
             f"{self.requests} requests")
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def _store_chat(con: sqlite3.Connection, c: dict, now: datetime) -> tuple[sqlite3.Row, bool]:
    row = con.execute("SELECT * FROM chats WHERE id=?", (c["chat_id"],)).fetchone()
    name = short(clean_text(c.get("name"))[0], 120) or c.get("identifier") or f"chat {c['chat_id']}"
    last = _utc(c.get("last_message"))
    c = {**c, "last_message": utc_iso(last) if last else None}          # stored in UTC, like every time here
    if row is None:
        con.execute("INSERT INTO chats(id, network, account, kind, name, identifier, last_message, enabled, first_seen)"
                    " VALUES (?,?,?,?,?,?,?,1,?)",
                    (c["chat_id"], c.get("network") or "?", c.get("account"), c.get("kind"), name,
                     c.get("identifier"), c.get("last_message"), utc_iso(now)))
    else:
        con.execute("UPDATE chats SET network=?, account=?, kind=?, name=?, identifier=?, last_message=? WHERE id=?",
                    (c.get("network") or row["network"], c.get("account"), c.get("kind"), name, c.get("identifier"),
                     c.get("last_message"), c["chat_id"]))
    return con.execute("SELECT * FROM chats WHERE id=?", (c["chat_id"],)).fetchone(), row is None


def _clean_json(value):
    """Other people's text inside replies, attachments and events: cleaned like message text."""
    if isinstance(value, str):
        return clean_text(value)[0]
    if isinstance(value, list):
        return [_clean_json(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean_json(v) for k, v in value.items()}
    return value


def store_message(con: sqlite3.Connection, chat_id: int, m: dict, now: datetime) -> tuple[bool, int]:
    """Insert or refresh one message. Returns (was it new?, invisible characters removed)."""
    text, invisible = clean_text(m.get("text"))
    t = _utc(m.get("time"))
    if t is None:
        return False, 0
    attachments = [{k: a[k] for k in ("kind", "transcript", "description", "caption", "filename") if a.get(k)}
                   for a in m.get("attachments") or []]
    forwarded = 2 if m.get("forwarded_many_times") else (1 if m.get("forwarded") else 0)
    values = (chat_id, utc_iso(t), short(clean_text(m.get("sender"))[0], 80), m.get("sender_identifier"),
              1 if m.get("from_me") else int(bool(m.get("sender_in_address_book"))), int(bool(m.get("from_me"))), text,
              forwarded, json.dumps(_clean_json(m.get("reply_to")), ensure_ascii=False) if m.get("reply_to") else None,
              json.dumps(_clean_json(attachments), ensure_ascii=False) if attachments else None,
              json.dumps(_clean_json(m.get("event")), ensure_ascii=False) if m.get("event") else None,
              json.dumps(m.get("notes")) if m.get("notes") else None, utc_iso(now))
    new = con.execute("SELECT 1 FROM chat_messages WHERE id=?", (m["message_id"],)).fetchone() is None
    con.execute("INSERT INTO chat_messages(chat_id, time, sender, sender_id, in_contacts, from_me, text, forwarded, "
                "reply_to, attachments, event, notes, fetched_at, id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET text=excluded.text, sender=excluded.sender, "
                "in_contacts=excluded.in_contacts, forwarded=excluded.forwarded, reply_to=excluded.reply_to, "
                "attachments=excluded.attachments, event=excluded.event, notes=excluded.notes",
                (*values, m["message_id"]))
    return new, invisible


def day_messages(con: sqlite3.Connection, chat_id: int, start: datetime, end: datetime) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM chat_messages WHERE chat_id=? AND time>=? AND time<? ORDER BY time, id",
                       (chat_id, utc_iso(start), utc_iso(end))).fetchall()


def upsert_chat_day(con: sqlite3.Connection, settings: Settings, chat: sqlite3.Row, day: date,
                    now: datetime) -> bool:
    """Create the chat-day, or send it back to the model if it has messages it didn't have. True if waiting now."""
    tz = settings.tz
    start, end = day_window(day, settings.chat_day_ends, tz)
    msgs = day_messages(con, chat["id"], start, end)
    if not msgs:
        return False
    old = con.execute("SELECT id, n_messages, status FROM mails WHERE kind='chat' AND chat_id=? AND chat_day=?",
                      (chat["id"], day.isoformat())).fetchone()
    if old is not None and old["n_messages"] == len(msgs):
        return False
    strangers = {m["sender_id"] for m in msgs if not m["from_me"] and not m["in_contacts"]}
    signals = {"group": (chat["kind"] or "direct") != "direct", "forwarded": sum(1 for m in msgs if m["forwarded"]),
               "forwarded_many": sum(1 for m in msgs if m["forwarded"] == 2), "strangers": len(strangers),
               "events": sum(1 for m in msgs if m["event"]), "partial": end > now}
    values = dict(subject=chat["name"], from_name=chat["name"], sent_at=msgs[-1]["time"], text_clean=render(msgs, tz),
                  signals=json.dumps(signals), n_messages=len(msgs), n_mine=sum(1 for m in msgs if m["from_me"]),
                  fetched_at=utc_iso(now))
    if old is not None:
        con.execute("UPDATE mails SET subject=:subject, from_name=:from_name, sent_at=:sent_at, text_clean=:text_clean, "
                    "signals=:signals, n_messages=:n_messages, n_mine=:n_mine, fetched_at=:fetched_at, "
                    "status='waiting', result=NULL, result_reason=NULL, decided_at=NULL, extracted_at=NULL, "
                    "extract_result=NULL WHERE id=:id", {**values, "id": old["id"]})
        return True
    new_id = min(-1, (con.execute("SELECT MIN(id) FROM mails").fetchone()[0] or 0) - 1)
    con.execute("INSERT INTO mails(id, kind, chat_id, chat_day, thread_key, folder, outgoing, status, subject, from_name,"
                " sent_at, text_clean, signals, n_messages, n_mine, fetched_at, flags, attachments)"
                " VALUES (:id, 'chat', :chat_id, :day, :thread, :network, 0, 'waiting', :subject, :from_name, :sent_at,"
                " :text_clean, :signals, :n_messages, :n_mine, :fetched_at, '{}', '[]')",
                {**values, "id": new_id, "chat_id": chat["id"], "day": day.isoformat(),
                 "thread": f"chat:{chat['network']}:{chat['id']}", "network": chat["network"]})
    return True


def fetch_chats(settings: Settings, con: sqlite3.Connection, client: ChatArchiverClient, now: datetime,
                partial: bool = False) -> ChatFetchReport:
    rep = ChatFetchReport()
    tz = settings.tz
    last = get_meta(con, "chats_fetched_until")
    since = datetime.fromisoformat(last) if last else now - timedelta(days=settings.chat_backfill_days)
    # from the start of the chat-day the last fetch fell into: a day that wasn't finished then is looked at again
    first_day = chat_day_of(since, settings.chat_day_ends, tz)
    since = day_window(first_day, settings.chat_day_ends, tz)[0]
    run = start_run(con, "chats", now)
    try:
        active, offset = [], 0
        while True:
            page = client.chats(limit=PAGE, offset=offset)
            for c in page:
                rep.chats_listed += 1
                chat, created = _store_chat(con, c, now)
                rep.chats_new += created
                lm = _utc(c.get("last_message"))
                if lm and lm >= since:
                    active.append(chat)
            oldest = _utc(page[-1].get("last_message")) if page else None
            if len(page) < PAGE or (oldest and oldest < since):
                break
            offset += PAGE
        con.commit()
        # messages from a few days before `since`, so the first chat-days have their context
        from_day = (since.astimezone(tz) - timedelta(days=settings.chat_context_days + 1)).date()
        for chat in active:
            if not chat["enabled"]:
                rep.disabled += 1
                continue
            day_from, seen_ids, late_days = from_day, set(), set()
            while True:
                try:
                    msgs = client.conversation(chat["id"], day_from.isoformat())
                except ChatArchiverError as e:
                    rep.errors.append(f"chat {chat['id']}: {e}")
                    break
                fresh = [m for m in msgs if m.get("message_id") not in seen_ids]
                for m in fresh:
                    seen_ids.add(m.get("message_id"))
                    new, _ = store_message(con, chat["id"], m, now)
                    rep.messages_new += new
                    if new and _utc(m.get("time")):        # arrived late (the phone was offline)? read that day again
                        late_days.add(chat_day_of(_utc(m.get("time")), settings.chat_day_ends, tz))
                # a busy chat: more than one page → continue from the last day received
                last_t = _utc(msgs[-1].get("time")) if msgs else None
                if len(msgs) < MAX_CONVERSATION or not fresh or last_t is None:
                    break
                nxt = last_t.astimezone(tz).date()
                if nxt <= day_from:
                    nxt = day_from + timedelta(days=1)
                day_from = nxt
            rep.chats_read += 1
            con.commit()
            # chat-days from `since` on: complete ones (or today's too, with partial)
            days = {chat_day_of(datetime.fromisoformat(r["time"]), settings.chat_day_ends, tz)
                    for r in con.execute("SELECT time FROM chat_messages WHERE chat_id=? AND time>=?",
                                         (chat["id"], utc_iso(datetime.combine(first_day, settings.chat_day_ends, tz))))}
            read_before = {r[0] for r in con.execute("SELECT chat_day FROM mails WHERE kind='chat' AND chat_id=?",
                                                     (chat["id"],))}
            late = {d for d in late_days if d.isoformat() in read_before}   # context-only days stay context
            for day in sorted(days | late):
                if day_window(day, settings.chat_day_ends, tz)[1] > now and not partial:
                    continue
                rep.chat_days += upsert_chat_day(con, settings, chat, day, now)
            con.commit()
        if not rep.errors:
            set_meta(con, "chats_fetched_until", utc_iso(now))
    finally:
        rep.requests = client.requests
        finish_run(con, run, datetime.now(timezone.utc), "ok" if not rep.errors else "errors",
                   {"report": rep.line(), "errors": rep.errors[:20]})
    return rep
