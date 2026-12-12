"""Cerberus's own SQLite database (M1: a log of every change to a task file, plus small key/value facts)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 10

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS writes (
    id           INTEGER PRIMARY KEY,
    at           TEXT NOT NULL,
    path         TEXT NOT NULL,
    action       TEXT NOT NULL,
    detail       TEXT,
    version_path TEXT,
    result       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS writes_at ON writes(at);
"""

# M2: mail (read-only from mail-archiver). Times are stored as UTC ISO strings.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY,      -- mail-archiver's account id
    name          TEXT,
    address       TEXT,
    provider      TEXT,
    archiver_on   INTEGER,                  -- enabled in mail-archiver
    enabled       INTEGER NOT NULL,         -- read by Cerberus (switch in the Accounts tab)
    default_tag   TEXT,
    last_sync     TEXT,
    first_seen    TEXT
);
CREATE TABLE IF NOT EXISTS mails (
    id              INTEGER PRIMARY KEY,    -- mail-archiver's mail id
    account_id      INTEGER,
    folder          TEXT,
    message_id      TEXT,
    in_reply_to     TEXT,
    refs            TEXT,                   -- JSON list
    thread_key      TEXT,
    from_addr       TEXT,
    from_name       TEXT,
    to_addrs        TEXT,
    cc_addrs        TEXT,
    subject         TEXT,
    sent_at         TEXT,
    archived_at     TEXT,
    outgoing        INTEGER,
    attachments     TEXT,                   -- JSON list of {name, type, size}
    text_clean      TEXT,
    flags           TEXT,                   -- JSON: cleaning findings
    signals         TEXT,                   -- JSON: checks without a model
    duplicate_of    INTEGER,
    status          TEXT NOT NULL,          -- waiting | decided | duplicate | error
    result          TEXT,                   -- suspicious | filtered | passed | nothing
    result_reason   TEXT,
    fetched_at      TEXT,
    decided_at      TEXT
);
CREATE INDEX IF NOT EXISTS mails_sent ON mails(sent_at);
CREATE INDEX IF NOT EXISTS mails_thread ON mails(thread_key);
CREATE INDEX IF NOT EXISTS mails_msgid ON mails(message_id);
CREATE INDEX IF NOT EXISTS mails_status ON mails(status);
CREATE TABLE IF NOT EXISTS decisions (
    mail_id   INTEGER NOT NULL,
    question  TEXT NOT NULL,
    qversion  INTEGER NOT NULL,
    model     TEXT NOT NULL,
    answer    TEXT,                         -- choice key, or "yes"/"no" for yes/no questions
    value     REAL,                         -- P(yes), the chosen option's probability, or the score
    probs     TEXT,                         -- JSON
    at        TEXT NOT NULL,
    PRIMARY KEY (mail_id, question, qversion)
);
CREATE TABLE IF NOT EXISTS labels (
    mail_id   INTEGER NOT NULL,
    question  TEXT NOT NULL,
    answer    TEXT NOT NULL,
    at        TEXT NOT NULL,
    PRIMARY KEY (mail_id, question)
);
CREATE TABLE IF NOT EXISTS runs (
    id        INTEGER PRIMARY KEY,
    kind      TEXT NOT NULL,                -- fetch | batch | eval
    started   TEXT NOT NULL,
    finished  TEXT,
    result    TEXT,
    detail    TEXT
);
"""

# M3: Incoming (proposals from mail, plain-code invitations, later Telegram)
SCHEMA_V3 = """
ALTER TABLE mails ADD COLUMN extracted_at TEXT;
ALTER TABLE mails ADD COLUMN extract_result TEXT;
ALTER TABLE mails ADD COLUMN released INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS incoming (
    id           INTEGER PRIMARY KEY,
    mail_id      INTEGER,
    source       TEXT NOT NULL,             -- model | invitation | telegram
    kind         TEXT NOT NULL,             -- event | task | change
    title        TEXT NOT NULL,
    date         TEXT,                      -- YYYY-MM-DD (event day, task deadline)
    start_time   TEXT,                      -- HH:MM, in the zone below
    end_time     TEXT,
    location     TEXT,
    timezone     TEXT,                      -- zone the times are in (default zone if not stated)
    recurrence   TEXT,                      -- RRULE from an invitation, TaskNotes format
    tag          TEXT,
    warning      TEXT,
    status       TEXT NOT NULL,             -- new | added | applied | rejected | already | dismissed | repeat | replaced | resolved
    reason       TEXT,
    task_path    TEXT,
    cerberus_id  TEXT,
    model        TEXT,
    raw          TEXT,
    created_at   TEXT NOT NULL,
    decided_at   TEXT
);
CREATE INDEX IF NOT EXISTS incoming_status ON incoming(status);
CREATE INDEX IF NOT EXISTS incoming_mail ON incoming(mail_id);
"""

# M3, conversations: the newest mail of a conversation decides; earlier waiting proposals are "replaced"
SCHEMA_V4 = """
ALTER TABLE incoming ADD COLUMN replaced_by INTEGER;
"""

# M4: what I type to the bot becomes a job; the worker runs the model on it, the bot shows the result
SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL,                -- chat | file (M6)
    input         TEXT NOT NULL,                -- JSON: text, forwarded, sent_at, tags, corrects
    status        TEXT NOT NULL,                -- waiting | done | failed
    note          TEXT,                         -- e.g. why it waits
    result        TEXT,                         -- JSON: proposal ids, or what went wrong
    created_at    TEXT NOT NULL,
    done_at       TEXT,
    notified      INTEGER NOT NULL DEFAULT 0    -- the bot has shown the result
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
ALTER TABLE incoming ADD COLUMN job_id INTEGER;
"""

# M5: WhatsApp and Signal. A chat-day (one chat's messages of one day) is a row in `mails` with kind='chat'
# and a NEGATIVE id (-1, -2, …), so it never collides with mail-archiver's ids, and everything keyed by
# mails.id (decisions, labels, incoming, release, rules, eval) works for mails and chat-days alike.
SCHEMA_V6 = """
ALTER TABLE mails ADD COLUMN kind TEXT NOT NULL DEFAULT 'mail';     -- mail | chat
ALTER TABLE mails ADD COLUMN chat_id INTEGER;                       -- chat-day: the archiver's chat id
ALTER TABLE mails ADD COLUMN chat_day TEXT;                         -- chat-day: YYYY-MM-DD (the day it starts)
ALTER TABLE mails ADD COLUMN n_messages INTEGER;
ALTER TABLE mails ADD COLUMN n_mine INTEGER;
ALTER TABLE mails ADD COLUMN text_removed INTEGER NOT NULL DEFAULT 0;   -- the text was deleted (KEEP_TEXT_MONTHS)
CREATE INDEX IF NOT EXISTS mails_kind ON mails(kind);
CREATE UNIQUE INDEX IF NOT EXISTS mails_chat_day ON mails(chat_id, chat_day) WHERE kind='chat';
CREATE TABLE IF NOT EXISTS chats (
    id            INTEGER PRIMARY KEY,          -- the archiver's chat id
    network       TEXT NOT NULL,                -- whatsapp | signal
    account       TEXT,                         -- the archiver's label for my account
    kind          TEXT,                         -- direct | group | announcement
    name          TEXT,
    identifier    TEXT,
    last_message  TEXT,
    enabled       INTEGER NOT NULL DEFAULT 1,   -- read by Cerberus (switch in the Accounts tab)
    first_seen    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id              INTEGER PRIMARY KEY,        -- the archiver's message id
    chat_id         INTEGER NOT NULL,
    time            TEXT NOT NULL,              -- UTC
    sender          TEXT,
    sender_id       TEXT,                       -- number / UUID / group-member id
    in_contacts     INTEGER,                    -- the sender is in my address book
    from_me         INTEGER NOT NULL,
    text            TEXT,                       -- cleaned
    forwarded       INTEGER NOT NULL DEFAULT 0, -- 1 forwarded, 2 forwarded many times
    reply_to        TEXT,                       -- JSON {author, text}
    attachments     TEXT,                       -- JSON [{kind, transcript, description, caption}]
    event           TEXT,                       -- JSON: a WhatsApp event (name, start, end, location, canceled …)
    notes           TEXT,                       -- JSON list: edited, deleted by the sender, …
    fetched_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_messages_chat ON chat_messages(chat_id, time);
ALTER TABLE incoming ADD COLUMN target_path TEXT;                   -- the entry an Apply changed
"""

# M8: LLM tools make the same choices as I do. Every choice records who made it; Add and Apply keep a recipe
# to undo them (the files created and changed, with their hash afterwards and the kept versions).
SCHEMA_V7 = """
ALTER TABLE incoming ADD COLUMN decided_by TEXT;                    -- web | bot | llm (NULL: automatic or earlier)
ALTER TABLE incoming ADD COLUMN undo TEXT;                          -- JSON {created: [{path, hash}], changed: [{path, version, hash}]}
ALTER TABLE incoming ADD COLUMN undone_by TEXT;                     -- who last undid a choice, and when
ALTER TABLE incoming ADD COLUMN undone_at TEXT;
ALTER TABLE mails ADD COLUMN released_by TEXT;                      -- web | llm
ALTER TABLE mails ADD COLUMN released_at TEXT;
"""

# M6: photos and PDFs. A mail's attachments are read (OCR) before the filter, their text kept per file. A Telegram
# file (one photo, a PDF or an album) is a row in `mails` with kind='file' and a negative id (like a chat-day), its
# files in DATA_DIR/files, and a job (kind='file') that the bot follows.
SCHEMA_V8 = """
CREATE TABLE IF NOT EXISTS attachment_texts (
    mail_id   INTEGER NOT NULL,
    n         INTEGER NOT NULL,             -- the file's number in the mail or album (1, 2, …)
    name      TEXT,
    kind      TEXT,                         -- pdf | jpeg | png | webp (from the file's bytes)
    pages     INTEGER,                      -- pages read
    total     INTEGER,                      -- pages in the file
    text      TEXT,                         -- what the reader saw, cleaned (NULL after KEEP_TEXT_MONTHS)
    error     TEXT,                         -- why it couldn't be read
    model     TEXT,
    read_at   TEXT NOT NULL,
    PRIMARY KEY (mail_id, n)
);
ALTER TABLE mails ADD COLUMN attachments_read INTEGER;              -- NULL: nothing to read · 0: waits · 1: read
ALTER TABLE jobs ADD COLUMN mail_id INTEGER;                        -- a file job: its row in mails
"""

# M7: who a proposal is with — person notes (JSON list of note names), from my message archiver's contacts
SCHEMA_V9 = """
ALTER TABLE incoming ADD COLUMN people TEXT;
"""

# my own words for a proposal (what I typed to the bot, a caption, or a note added in Incoming): the entry's note text
SCHEMA_V10 = """
ALTER TABLE incoming ADD COLUMN body TEXT;
"""

MIGRATIONS = {1: SCHEMA_V1, 2: SCHEMA_V2, 3: SCHEMA_V3, 4: SCHEMA_V4, 5: SCHEMA_V5, 6: SCHEMA_V6, 7: SCHEMA_V7,
              8: SCHEMA_V8, 9: SCHEMA_V9, 10: SCHEMA_V10}


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    for v in range(version + 1, SCHEMA_VERSION + 1):
        con.executescript(MIGRATIONS[v])
        con.execute(f"PRAGMA user_version={v}")
        con.commit()
    return con


def log_write(con: sqlite3.Connection, at: datetime, path: str, action: str, detail: dict | None,
              version_path: str | None, result: str) -> None:
    con.execute(
        "INSERT INTO writes(at, path, action, detail, version_path, result) VALUES (?,?,?,?,?,?)",
        (at.isoformat(timespec="seconds"), path, action, json.dumps(detail, default=str) if detail else None,
         version_path, result),
    )
    con.commit()


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
    con.commit()


def get_meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def utc_iso(dt: datetime) -> str:
    """Store times as UTC ISO strings."""
    from datetime import timezone
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def start_run(con: sqlite3.Connection, kind: str, now: datetime) -> int:
    cur = con.execute("INSERT INTO runs(kind, started) VALUES (?, ?)", (kind, utc_iso(now)))
    con.commit()
    return cur.lastrowid


def finish_run(con: sqlite3.Connection, run_id: int, now: datetime, result: str, detail: dict | None = None) -> None:
    con.execute("UPDATE runs SET finished=?, result=?, detail=? WHERE id=?",
                (utc_iso(now), result, json.dumps(detail, default=str) if detail else None, run_id))
    con.commit()


def recent_writes(con: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM writes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
