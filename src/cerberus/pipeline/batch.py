"""The decision batch: every waiting mail goes through the decision model, then the filter rules.

One model at a time: the batch only starts when no other model is loaded, re-checks every few
mails, stops as soon as another model shows up, and unloads the decision model afterwards if
it loaded it.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import Settings
from ..db import finish_run, set_meta, start_run, utc_iso
from ..llm.decide import build_state, load_questions, parse_answers, store_decisions
from ..llm.router import LLMError, Router
from .rules import classify

CHECK_EVERY = 10
MAX_ERRORS = 5
PROGRESS_EVERY = 25          # a log line every 25 decided, so a long run shows it is moving
log = logging.getLogger("cerberus.batch")


@dataclass
class BatchReport:
    waiting: int = 0
    decided: int = 0
    results: dict[str, int] = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)
    stopped: str | None = None
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def line(self) -> str:
        if self.blocked:
            return f"waiting: other model(s) loaded: {', '.join(self.blocked)} ({self.waiting} mails waiting)"
        s = f"decided {self.decided} of {self.waiting} in {self.seconds:.0f}s; " + ", ".join(
            f"{k} {v}" for k, v in sorted(self.results.items()))
        if self.stopped:
            s += f"; stopped: {self.stopped}"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def mark_thread_suspicious(con: sqlite3.Connection, mail: sqlite3.Row) -> None:
    """One suspicious mail makes its whole thread suspicious (nothing in it gets extracted later). Not for chats:
    a suspicious chat-day holds back only that day (a stranger in a group shouldn't silence the group)."""
    if not mail["thread_key"] or mail["kind"] == "chat":
        return
    con.execute("UPDATE mails SET result='suspicious', result_reason=? WHERE thread_key=? AND id<>? "
                "AND result IN ('passed', 'nothing')",
                (f"same thread as suspicious mail #{mail['id']}", mail["thread_key"], mail["id"]))


# waiting, and its files read (M6: a mail with a PDF or a picture waits for the reader first)
READY = "status='waiting' AND (attachments_read IS NULL OR attachments_read<>0)"


def run_batch(settings: Settings, con: sqlite3.Connection, router: Router, now: datetime,
              limit: int | None = None, ids: list[int] | None = None) -> BatchReport:
    """The waiting mails and chat-days; Telegram files (kind='file') only when named in `ids` (their own runner,
    pipeline/file_jobs.py, decides them right away)."""
    rep = BatchReport()
    model = settings.decision_model
    q = load_questions()
    if ids is not None:
        rows = con.execute(f"SELECT * FROM mails WHERE {READY} AND id IN ({','.join('?' * len(ids))}) "
                           "ORDER BY sent_at", ids).fetchall() if ids else []
    else:
        rows = con.execute(f"SELECT * FROM mails WHERE {READY} AND kind<>'file' ORDER BY sent_at LIMIT ?",
                           (limit or -1,)).fetchall()
    rep.waiting = len(rows)
    if not rows:
        return rep
    rep.blocked = router.blockers(model)
    if rep.blocked:
        set_meta(con, "batch_blocked", f"{utc_iso(now)} {', '.join(rep.blocked)}")
        return rep
    set_meta(con, "batch_blocked", "")
    was_loaded = router.is_loaded(model)
    run = start_run(con, "batch", now)
    t0 = time.monotonic()
    try:
        for i, row in enumerate(rows):
            if i and i % CHECK_EVERY == 0:
                b = router.blockers(model)
                if b:
                    rep.stopped = f"other model loaded: {', '.join(b)}"
                    break
            try:
                answers = router.systemone(model, build_state(con, row, settings), q["questions"])
            except LLMError as e:
                rep.errors.append(f"#{row['id']}: {e}")
                if len(rep.errors) >= MAX_ERRORS:
                    rep.stopped = "too many errors"
                    break
                continue
            parsed = parse_answers(answers, q["questions"])
            at = utc_iso(datetime.now(timezone.utc))
            store_decisions(con, row["id"], parsed, q["version"], model, at)
            result, reason = classify(parsed, settings.injection_threshold)
            if result != "suspicious" and row["thread_key"] and row["kind"] == "mail":
                bad = con.execute("SELECT id FROM mails WHERE thread_key=? AND result='suspicious' AND id<>? LIMIT 1",
                                  (row["thread_key"], row["id"])).fetchone()
                if bad:
                    result, reason = "suspicious", f"same thread as suspicious mail #{bad['id']}"
            con.execute("UPDATE mails SET status='decided', result=?, result_reason=?, decided_at=? WHERE id=?",
                        (result, reason, at, row["id"]))
            if result == "suspicious":
                mark_thread_suspicious(con, row)
            con.commit()
            rep.decided += 1
            rep.results[result] = rep.results.get(result, 0) + 1
            if rep.decided % PROGRESS_EVERY == 0 and len(rows) > PROGRESS_EVERY:
                log.info("filter (%s): %d of %d decided", model, rep.decided, len(rows))
    finally:
        rep.seconds = time.monotonic() - t0
        if not was_loaded:
            try:
                router.unload(model)
            except LLMError as e:
                rep.errors.append(f"unload: {e}")
        set_meta(con, "last_batch", utc_iso(datetime.now(timezone.utc)))
        finish_run(con, run, datetime.now(timezone.utc), "ok" if not rep.errors else "errors",
                   {"report": rep.line(), "errors": rep.errors[:20]})
    return rep


def waiting_count(con: sqlite3.Connection) -> int:
    """Mails and chat-days ready for the filter (files read)."""
    return con.execute(f"SELECT COUNT(*) FROM mails WHERE {READY} AND kind<>'file'").fetchone()[0]


def unread_count(con: sqlite3.Connection) -> int:
    """Mails whose files wait for the reader (M6)."""
    return con.execute("SELECT COUNT(*) FROM mails WHERE status='waiting' AND attachments_read=0 "
                       "AND kind='mail'").fetchone()[0]
