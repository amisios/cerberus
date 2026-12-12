"""The decision questions: what the model reads (the 'state') and how its answers are stored."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import Settings
from ..mail.threads import context

QUESTIONS_FILE = Path(__file__).with_name("questions.json")
CONTEXT_CHARS = 1500  # per earlier mail


@lru_cache(maxsize=4)
def load_questions(path: str | None = None) -> dict:
    return json.loads(Path(path or QUESTIONS_FILE).read_text(encoding="utf-8"))


def _when(iso: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(iso).astimezone(tz).strftime("%a %d %b %Y %H:%M")


@dataclass(frozen=True)
class Reader:
    """Who "the reader" is (12 Dec): my names (MY_NAMES) and my addresses — my mail-archiver accounts and
    MY_ADDRESSES (e.g. a work address I forward from, which no account shows)."""
    names: tuple[str, ...] = ()
    addresses: frozenset[str] = frozenset()


def reader(con: sqlite3.Connection, settings: Settings) -> Reader:
    own = {r[0].strip().lower() for r in con.execute("SELECT address FROM accounts") if r[0] and r[0].strip()}
    return Reader(tuple(settings.my_names), frozenset(own | set(settings.my_addresses)))


def reader_line(me: Reader | None) -> str:
    """The line that tells the field-filler who the reader is; empty when no names or extra addresses are set."""
    if me is None or not (me.names or me.addresses):
        return ""
    parts = []
    if me.names:
        parts.append(me.names[0] + (f" (also: {', '.join(me.names[1:])})" if len(me.names) > 1 else ""))
    if me.addresses:
        parts.append("their addresses: " + ", ".join(sorted(me.addresses)))
    return "THE READER: " + "; ".join(parts)


def _header(row: sqlite3.Row, tz: ZoneInfo, me: Reader | None = None) -> str:
    """From, To, Date, Subject; the reader's own addresses are marked, so mail from or to them is plainly theirs."""
    mine = me.addresses if me else frozenset()
    addr = (row["from_addr"] or "").lower()
    sender = row["from_addr"] or "?"
    if row["from_name"]:
        sender = f"{row['from_name']} <{sender}>"
    who = " (sent by the reader)" if row["outgoing"] or addr in mine else ""
    to = ", ".join(a + (" (the reader)" if a.lower() in mine else "") for a in json.loads(row["to_addrs"] or "[]")[:5])
    return f"From: {sender}{who}\nTo: {to}\nDate: {_when(row['sent_at'], tz)}\nSubject: {row['subject'] or ''}"


def newest(alias: str) -> str:
    """SQL condition: this decisions row (alias) is the newest stored version of its question for its mail. Answers
    stay stored with the wording (version) they answered; the pages show each mail's newest ones, so a new wording
    doesn't blank the mails decided before it."""
    return (f"{alias}.qversion=(SELECT MAX(x.qversion) FROM decisions x WHERE x.mail_id={alias}.mail_id "
            f"AND x.question={alias}.question)")


def build_state(con: sqlite3.Connection, mail: sqlite3.Row, settings: Settings) -> str:
    """The newest mail, with up to THREAD_MAX_MAILS earlier mails of its thread as context. A chat-day (M5):
    the chat's earlier messages as context and the day's messages as NEW."""
    if "kind" in mail.keys() and mail["kind"] == "chat":
        from ..chats.context import chat_state
        return chat_state(con, mail, settings)
    if "kind" in mail.keys() and mail["kind"] == "file":
        return file_state(mail, settings)
    tz = settings.tz
    me = reader(con, settings)          # the filter gets only the marks on the reader's addresses, no names line
    parts = []
    earlier = context(con, mail, settings.thread_max_mails, settings.thread_max_days)
    if earlier:
        parts.append("EARLIER MESSAGES IN THIS THREAD (context only):")
        for e in earlier:
            text = (e["text_clean"] or "")[:CONTEXT_CHARS]
            parts.append(f"---\n{_header(e, tz, me)}\n\n{text}")
        parts.append("")
    parts.append("NEWEST MESSAGE:" if earlier else "MESSAGE:")
    parts.append(f"{_header(mail, tz, me)}\n\n{mail['text_clean'] or ''}{files_of(con, mail)}")
    return "\n".join(parts)


def files_of(con: sqlite3.Connection, mail: sqlite3.Row) -> str:
    """M6: the text read from a mail's PDFs and pictures, after its own text."""
    if "attachments_read" not in mail.keys() or mail["attachments_read"] != 1:
        return ""
    from ..read.store import attachment_block
    block = attachment_block(con, mail["id"])
    return f"\n\n{block}" if block else ""


def file_note(mail: sqlite3.Row) -> tuple[str | None, bool]:
    """A Telegram file item: (the caption, forwarded?). My caption is my note; a forwarded one is someone else's."""
    sig = json.loads(mail["signals"] or "{}")
    return (sig.get("caption") or None), bool(sig.get("forwarded"))


def file_state(mail: sqlite3.Row, settings: Settings) -> str:
    """M6: a photo or PDF I sent to the bot, as the filter reads it."""
    caption, forwarded = file_note(mail)
    parts = ["MESSAGE:", "From: the reader themself: a photo or PDF they sent to their own assistant (Telegram)"
             + (", forwarded from someone else" if forwarded else ""),
             f"Date: {_when(mail['sent_at'], settings.tz)}", f"Subject: {mail['subject'] or ''}", ""]
    if caption:
        parts.append(f"[{'the forwarded message' if forwarded else 'the reader'}'s note]: {caption}\n")
    parts.append(mail["text_clean"] or "")
    return "\n".join(parts)


def parse_answers(answers: dict, questions: dict) -> dict[str, dict]:
    """→ {question: {"answer": str, "value": float, "probs": dict|None}}"""
    out = {}
    for qid, q in questions.items():
        a = answers.get(qid) or {}
        if q["type"] == "noul":
            p = float(a.get("noul", 0.0))
            out[qid] = {"answer": "yes" if p >= 0.5 else "no", "value": p, "probs": None}
        elif q["type"] == "choice":
            probs = a.get("probabilities") or {}
            choice = a.get("choice")
            out[qid] = {"answer": choice, "value": float(probs.get(choice, 0.0)) if choice else None, "probs": probs}
        elif q["type"] == "score":
            s = float(a.get("score", 0.0))
            labels = q.get("criteria") or []
            name = labels[max(0, min(len(labels) - 1, round(s)))] if labels else None
            out[qid] = {"answer": name, "value": s, "probs": a.get("probabilities")}
    return out


def store_decisions(con: sqlite3.Connection, mail_id: int, parsed: dict, qversion: int, model: str, at: str) -> None:
    for qid, a in parsed.items():
        con.execute("INSERT OR REPLACE INTO decisions(mail_id, question, qversion, model, answer, value, probs, at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (mail_id, qid, qversion, model, a["answer"], a["value"],
                     json.dumps(a["probs"]) if a["probs"] else None, at))
