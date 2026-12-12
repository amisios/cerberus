"""Photos and PDFs I send to the bot (M6).

The bot downloads the file(s) from Telegram and hands them to the web part (`/internal/upload`), which stores them
in DATA_DIR/files and creates
- a row in `mails` with kind='file' and a negative id (like a chat-day), so the filter, decisions, labels, Release
  and Incoming work as for mail, and
- a job (kind='file') that the bot follows, as for typed notes.

The worker runs a waiting file job right away, not at the batch times, one model at a time:
1. read the pages (READ_MODEL, dots.mocr);
2. the fields (FILE_EXTRACT_MODEL, gemma-4-31B) with my caption as my own note → proposals with Add · Edit · Cancel.
   No filter: I sent it on purpose (7 Dec). If the model finds nothing, a placeholder task (no date) goes to Incoming
   for me to fill in. My caption is kept as the proposal's note text (`body`).
A forwarded file's caption is someone else's text, not my note (and not kept).
Files from before 7 Dec that the filter held back or found nothing in still have "Read anyway" (= Release).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..chats.render import clean_text
from ..config import Settings
from ..db import get_meta, set_meta, utc_iso
from ..llm.decide import reader
from ..llm.extract import FILE_SYSTEM, SCHEMA, file_prompt
from ..llm.router import LLMError, Router
from ..mail.clean import clean_line
from ..read.files import sniff
from ..read.store import EXTS, file_dir, run_read
from .chat_jobs import tags_of
from .items import NOTHING_FOUND, placeholder, plain, validate_item

CAPTION_CHARS = 1000
FORWARD_WARNING = "From a forwarded file (someone else's): check every field."
NOT_FILTERED = "sent by me to the bot (not filtered)"
BUSY = "the model server is busy (another model is loaded)"


def _new_id(con: sqlite3.Connection) -> int:
    return min(-1, (con.execute("SELECT MIN(id) FROM mails").fetchone()[0] or 0) - 1)


def create_file_job(settings: Settings, con: sqlite3.Connection, files: list[tuple[str, bytes]], *,
                    caption: str = "", forwarded: bool = False, sent_at: datetime | None = None) -> int:
    """Store my file(s) (one photo, a PDF, or an album) as a file item and a job. Raises ValueError with the reason
    (shown to me in the chat) if a file can't be taken."""
    if not files:
        raise ValueError("no file")
    if len(files) > settings.read_max_pages:
        raise ValueError(f"at most {settings.read_max_pages} pictures at once")
    max_bytes = settings.read_max_file_mb * 1_000_000
    kinds = []
    for name, data in files:
        kind = sniff(data)
        if kind is None:
            raise ValueError("I can read photos (JPEG, PNG, WebP) and PDFs, not this kind of file")
        if len(data) > max_bytes:
            raise ValueError(f"the file is larger than {settings.read_max_file_mb} MB")
        kinds.append(kind)
    caption = clean_text(caption or "")[0][:CAPTION_CHARS]
    now = datetime.now(timezone.utc)
    what = ("PDF" if kinds == ["pdf"] else "photo" if len(kinds) == 1 else f"{len(kinds)} pictures") + \
        " sent to the Telegram bot"
    attachments = [{"n": n, "name": clean_line(name, 120) or f"file.{EXTS[k]}", "type": k, "size": len(data),
                    "file": f"{n}.{EXTS[k]}"} for n, ((name, data), k) in enumerate(zip(files, kinds), 1)]
    signals = {"telegram": True, "caption": caption or None, "forwarded": bool(forwarded)}
    for _ in range(5):                       # the worker may take a negative id for a chat-day at the same moment
        mail_id = _new_id(con)
        try:
            con.execute("INSERT INTO mails(id, kind, folder, from_name, from_addr, to_addrs, cc_addrs, subject, sent_at,"
                        " outgoing, attachments, flags, signals, status, fetched_at, attachments_read)"
                        " VALUES (?, 'file', 'telegram', 'me (Telegram)', '', '[]', '[]', ?, ?, 0, ?, '{}', ?,"
                        " 'waiting', ?, 0)",
                        (mail_id, what, utc_iso(sent_at or now), json.dumps(attachments),
                         json.dumps(signals, ensure_ascii=False), utc_iso(now)))
            break
        except sqlite3.IntegrityError:
            con.rollback()
    else:
        raise ValueError("busy, try again")
    folder = file_dir(settings, mail_id)
    folder.mkdir(parents=True, exist_ok=True)
    for a, (_, data) in zip(attachments, files):
        (folder / a["file"]).write_bytes(data)
    data = {"caption": caption, "forwarded": bool(forwarded), "sent_at": utc_iso(sent_at or now),
            "tags": [] if forwarded else tags_of(caption)}
    cur = con.execute("INSERT INTO jobs(kind, input, status, created_at, mail_id) VALUES ('file', ?, 'waiting', ?, ?)",
                      (json.dumps(data, ensure_ascii=False), utc_iso(now), mail_id))
    con.commit()
    return cur.lastrowid


@dataclass
class FileReport:
    done: int = 0
    proposals: int = 0
    held: int = 0
    blocked: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def line(self) -> str:
        if self.blocked:
            return f"file jobs wait: other model(s) loaded: {', '.join(self.blocked)}"
        s = f"files: {self.done} read → {self.proposals} proposals"
        if self.held:
            s += f", {self.held} held back or nothing found"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def waiting_file_jobs(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM jobs WHERE kind='file' AND status='waiting' ORDER BY id").fetchall()


def _finish(con: sqlite3.Connection, job_id: int, status: str, result: dict, note: str | None = None) -> None:
    con.execute("UPDATE jobs SET status=?, result=?, note=?, done_at=? WHERE id=?",
                (status, json.dumps(result), note, utc_iso(datetime.now(timezone.utc)), job_id))
    con.commit()


def _note(con: sqlite3.Connection, jobs: list[sqlite3.Row], note: str) -> None:
    con.executemany("UPDATE jobs SET note=? WHERE id=?", [(note, j["id"]) for j in jobs])
    con.commit()


def _free_chat_model(settings: Settings, con: sqlite3.Connection, router: Router) -> None:
    """The model Cerberus keeps loaded after a typed note (CHAT_MODEL_LINGER_MIN) would block every step: unload it."""
    if get_meta(con, "chat_model_loaded"):
        set_meta(con, "chat_model_loaded", "")
        try:
            router.unload(settings.extract_model)
        except LLMError:
            pass


def _store(con: sqlite3.Connection, settings: Settings, job: sqlite3.Row, mail: sqlite3.Row, items: list[dict],
           tags: list[str], warning: str | None, model: str, body: str | None = None) -> list[int]:
    now = utc_iso(datetime.now(timezone.utc))
    ids = []
    for it in items:
        cur = con.execute("INSERT INTO incoming(mail_id, job_id, source, kind, title, date, start_time, end_time,"
                          " location, timezone, recurrence, tag, warning, status, model, raw, created_at, body)"
                          " VALUES (?,?,'telegram',?,?,?,?,?,?,?,NULL,?,?,'new',?,?,?,?)",
                          (mail["id"], job["id"], it["kind"], it["title"], it["date"], it["start_time"],
                           it["end_time"], it.get("location"), it.get("timezone") or settings.tz_default,
                           " ".join(tags) or None, warning, model, json.dumps(it, ensure_ascii=False), now, body))
        ids.append(cur.lastrowid)
    return ids


def run_file_jobs(settings: Settings, con: sqlite3.Connection, router: Router, now: datetime) -> FileReport:
    rep = FileReport()
    jobs = waiting_file_jobs(con)
    if not jobs:
        return rep
    ids = [j["mail_id"] for j in jobs]
    _free_chat_model(settings, con, router)
    # 1. read the pages
    rr = run_read(settings, con, router, None, now, mail_ids=ids)
    if rr.blocked:
        rep.blocked = rr.blocked
        _note(con, jobs, BUSY)
        return rep
    rep.errors += rr.errors
    # 2. no filter: read files go on to the fields
    todo = []
    for job in jobs:
        m = con.execute("SELECT * FROM mails WHERE id=?", (job["mail_id"],)).fetchone()
        if m is None:
            _finish(con, job["id"], "failed", {"items": []}, note="the file is gone")
            continue
        if m["attachments_read"] == 0:
            continue                                          # not read yet (the reader failed): next round
        todo.append((job, m))
    if not todo:
        return rep
    model = settings.file_extract_model
    rep.blocked = router.blockers(model)
    if rep.blocked:
        _note(con, [j for j, _ in todo], BUSY)
        return rep
    was_loaded = router.is_loaded(model)
    try:
        for job, m in todo:
            data = json.loads(job["input"])
            try:
                out = router.chat_json(model, FILE_SYSTEM, file_prompt(m, settings, reader(con, settings)), SCHEMA)
            except LLMError as e:
                rep.errors.append(f"job {job['id']}: {e}")
                _finish(con, job["id"], "failed", {"items": []}, note=f"the model failed: {plain(str(e), 120)}")
                continue
            ref = datetime.fromisoformat(m["sent_at"]).astimezone(settings.tz).date()
            items = [v for v in (validate_item(x, ref) for x in (out.get("items") or [])[:5]) if v]
            forwarded = bool(data.get("forwarded"))
            mine = "" if forwarded else (data.get("caption") or "")
            warnings = [FORWARD_WARNING] if forwarded else []
            if m["released"] and m["result"] == "suspicious":
                warnings = ["From a file with instructions for an AI, read anyway: check every field."]
            found = len(items)
            if not items:                    # sent on purpose: to Incoming anyway, for me to fill in
                sent = datetime.fromisoformat(m["sent_at"]).astimezone(settings.tz)
                items = [placeholder(mine, f"{m['subject'] or 'a file sent to the Telegram bot'}, {sent.day} {sent:%b}")]
                warnings.append(NOTHING_FOUND)
            ids_new = _store(con, settings, job, m, items, data.get("tags") or [], " ".join(warnings) or None, model,
                             body=mine or None)
            at = utc_iso(datetime.now(timezone.utc))
            con.execute("UPDATE mails SET status='decided', result=COALESCE(result, 'passed'), "
                        "result_reason=COALESCE(result_reason, ?), decided_at=COALESCE(decided_at, ?), "
                        "extracted_at=?, extract_result=? WHERE id=?",
                        (NOT_FILTERED, at, at, f"{found} item(s)" if found else "nothing found: a task to fill in",
                         m["id"]))
            _finish(con, job["id"], "done", {"items": ids_new})
            rep.done += 1
            rep.proposals += len(ids_new)
    finally:
        if not was_loaded:
            try:
                router.unload(model)
            except LLMError as e:
                rep.errors.append(f"unload: {e}")
    return rep


def reread(con: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    """After "Read anyway" (the mail row is released): the job waits again, the bot is told the result."""
    job = con.execute("SELECT * FROM jobs WHERE id=? AND kind='file'", (job_id,)).fetchone()
    if job is None:
        raise ValueError("no such file")
    con.execute("UPDATE jobs SET status='waiting', note=NULL, result=NULL, done_at=NULL, notified=0 WHERE id=?",
                (job_id,))
    con.commit()
    return job
