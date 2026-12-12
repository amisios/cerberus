"""Threads: which mails belong together, and the context the model gets.

A mail joins a thread through its reply headers (In-Reply-To / References → a known Message-ID).
Without them: same subject (minus Re:/AW:/Fwd:/ΑΠ: …) with a shared address, within 30 days.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta

PREFIX = re.compile(r"^\s*((re|aw|fw|fwd|wg|sv|antw|ant|απ|σχετ|προωθ|πρθ)\s*(\[\d+\])?\s*:\s*)+", re.I)


def norm_subject(subject: str | None) -> str:
    s = PREFIX.sub("", subject or "")
    return re.sub(r"\s+", " ", s).strip().lower()


def find_thread(con: sqlite3.Connection, *, message_id: str | None, in_reply_to: str | None,
                references: list[str], subject: str | None, participants: set[str], sent_at: datetime) -> str:
    ids = [i for i in [in_reply_to, *reversed(references)] if i]
    for mid in ids:
        row = con.execute("SELECT thread_key FROM mails WHERE message_id=? AND thread_key IS NOT NULL LIMIT 1",
                          (mid,)).fetchone()
        if row:
            return row["thread_key"]
    ns = norm_subject(subject)
    if ns and len(ns) >= 4 and participants:
        since = (sent_at - timedelta(days=30)).isoformat(timespec="seconds")
        for row in con.execute(
                "SELECT thread_key, subject, from_addr, to_addrs, cc_addrs FROM mails "
                "WHERE sent_at >= ? AND sent_at <= ? AND thread_key IS NOT NULL AND kind='mail' "
                "ORDER BY sent_at DESC LIMIT 400",
                (since, sent_at.isoformat(timespec="seconds"))):
            if norm_subject(row["subject"]) != ns:
                continue
            theirs = {row["from_addr"] or ""} | set(json.loads(row["to_addrs"] or "[]")) | set(
                json.loads(row["cc_addrs"] or "[]"))
            if participants & theirs:
                return row["thread_key"]
    if ids:
        return ids[-1]  # the root of the References chain, so later mails find each other
    return message_id or f"mail:{sent_at.isoformat()}"


def context(con: sqlite3.Connection, mail: sqlite3.Row, max_mails: int, max_days: int) -> list[sqlite3.Row]:
    """Earlier mails of the same thread (oldest first): at most max_mails, none older than max_days."""
    if not mail["thread_key"]:
        return []
    sent = datetime.fromisoformat(mail["sent_at"])
    since = (sent - timedelta(days=max_days)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT * FROM mails WHERE thread_key=? AND id<>? AND sent_at < ? AND sent_at >= ? "
        "AND status <> 'duplicate' AND kind='mail' ORDER BY sent_at DESC LIMIT ?",
        (mail["thread_key"], mail["id"], mail["sent_at"], since, max_mails)).fetchall()
    return list(reversed(rows))
