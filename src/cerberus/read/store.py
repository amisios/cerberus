"""Reading the waiting files (M6): mail attachments before the filter, and the files I send to the bot.

A mail with a PDF or a larger picture waits (attachments_read=0) until its files are read; then the filter and
the field-filler see the mail text and the files' text together. A Telegram file item (kind='file') is read the
same way, its files coming from the data folder instead of the mail archiver.

One model at a time: the reading starts only when no other model is loaded, re-checks every few mails, and
unloads the reader afterwards if it loaded it.
"""

from __future__ import annotations

import email
import email.policy
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..db import utc_iso
from ..llm.router import LLMError, Router
from ..mail.archiver import ArchiverClient, ArchiverError
from ..mail.clean import clean_line
from .files import sniff
from .reader import read_bytes

CHECK_EVERY = 5
IMAGE_TYPES = ("jpeg", "jpg", "png", "webp")
EXTS = {"pdf": "pdf", "jpeg": "jpg", "png": "png", "webp": "webp"}


@dataclass
class ReadReport:
    mails: int = 0
    files: int = 0
    pages: int = 0
    refused: int = 0
    blocked: list[str] = field(default_factory=list)
    stopped: str | None = None
    errors: list[str] = field(default_factory=list)

    def line(self) -> str:
        if self.blocked:
            return f"reading waits: other model(s) loaded: {', '.join(self.blocked)}"
        s = f"reading: {self.mails} mails/files → {self.files} files, {self.pages} pages"
        if self.refused:
            s += f"; {self.refused} not readable"
        if self.stopped:
            s += f"; stopped: {self.stopped}"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def wants_reading(attachments: list[dict], settings: Settings) -> bool:
    """From the archiver's list (name, type, size): is there a PDF or a picture worth reading?"""
    for a in attachments:
        t, n, size = (a.get("type") or "").lower(), (a.get("name") or "").lower(), a.get("size") or 0
        if size > settings.read_max_file_mb * 1_000_000:
            continue
        if "pdf" in t or n.endswith(".pdf"):
            return True
        picture = (t.startswith("image/") and t.split("/")[-1] in IMAGE_TYPES) or n.endswith((".jpg", ".jpeg",
                                                                                               ".png", ".webp"))
        if picture and size >= settings.read_min_image_kb * 1024:
            return True
    return False


def mail_files(raw: bytes | None, settings: Settings) -> list[tuple[str, bytes]]:
    """The readable files in a mail's original (EML): PDFs, and pictures of at least READ_MIN_IMAGE_KB (smaller
    ones are logos and signatures). The type comes from the bytes. At most READ_MAX_FILES."""
    if not raw:
        return []
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    out = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except (LookupError, ValueError):
            continue
        kind = sniff(data)
        if kind is None or (kind != "pdf" and len(data) < settings.read_min_image_kb * 1024):
            continue
        name = clean_line(part.get_filename() or f"attachment.{EXTS[kind]}", 120)
        out.append((name, data))
    return out[:settings.read_max_files]


def file_dir(settings: Settings, mail_id: int) -> Path:
    return settings.files_dir / f"f{abs(mail_id)}"


def telegram_files(settings: Settings, mail: sqlite3.Row) -> list[tuple[str, bytes]]:
    out = []
    for a in json.loads(mail["attachments"] or "[]"):
        path = file_dir(settings, mail["id"]) / a["file"]
        if path.exists():
            out.append((a["name"], path.read_bytes()))
    return out


def run_read(settings: Settings, con: sqlite3.Connection, router: Router, client: ArchiverClient | None,
             now: datetime, mail_ids: list[int] | None = None) -> ReadReport:
    """Read the files of the waiting mails (or of `mail_ids`, the Telegram file items)."""
    rep = ReadReport()
    sql = "SELECT * FROM mails WHERE attachments_read=0 AND status='waiting'"
    args: list = []
    if mail_ids is not None:
        if not mail_ids:
            return rep
        sql += f" AND id IN ({','.join('?' * len(mail_ids))})"
        args = list(mail_ids)
    else:
        sql += " AND kind='mail'"
    rows = con.execute(sql + " ORDER BY sent_at", args).fetchall()
    if not rows:
        return rep
    model = settings.read_model
    rep.blocked = router.blockers(model)
    if rep.blocked:
        return rep
    was_loaded = router.is_loaded(model)
    try:
        for i, row in enumerate(rows):
            if i and i % CHECK_EVERY == 0:
                b = router.blockers(model)
                if b:
                    rep.stopped = f"other model loaded: {', '.join(b)}"
                    break
            try:
                files = (telegram_files(settings, row) if row["kind"] == "file"
                         else mail_files(client.message(row["id"]) if client else None, settings))
            except ArchiverError as e:
                rep.errors.append(f"#{row['id']}: {e}")
                continue                                    # the archiver is down: the mail waits for the next run
            try:
                for n, (name, data) in enumerate(files, 1):
                    res = read_bytes(settings, router, data)
                    at = utc_iso(datetime.now(timezone.utc))
                    con.execute("INSERT OR REPLACE INTO attachment_texts(mail_id, n, name, kind, pages, total, text,"
                                " error, model, read_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (row["id"], n, name, res.kind, len(res.texts), res.total,
                                 res.text if not res.error else None, res.error, model, at))
                    if row["kind"] == "file":                # my own files: keep the pages to show them
                        for p, jpeg in enumerate(res.images, 1):
                            (file_dir(settings, row["id"]) / f"page-{n}-{p}.jpg").write_bytes(jpeg)
                    rep.files += 1
                    rep.pages += len(res.texts)
                    rep.refused += 1 if res.error else 0
            except LLMError as e:
                con.rollback()
                rep.errors.append(f"#{row['id']}: {e}")
                rep.stopped = "the reader failed"
                break
            text = attachment_block(con, row["id"]) if row["kind"] == "file" else row["text_clean"]
            con.execute("UPDATE mails SET attachments_read=1, text_clean=? WHERE id=?", (text, row["id"]))
            con.commit()
            rep.mails += 1
    finally:
        if not was_loaded:
            try:
                router.unload(model)
            except LLMError as e:
                rep.errors.append(f"unload: {e}")
    return rep


def attachment_rows(con: sqlite3.Connection, mail_id: int) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM attachment_texts WHERE mail_id=? ORDER BY n", (mail_id,)).fetchall()


def attachment_block(con: sqlite3.Connection, mail_id: int, limit: int = 6000) -> str:
    """The files' text as the filter and the field-filler see it (other people's text, from the pictures)."""
    parts = []
    for r in attachment_rows(con, mail_id):
        pages = f", {r['pages']} of {r['total']} pages read" if (r["total"] or 0) > 1 else ""
        head = f"[attachment {r['n']}: {r['name']} ({r['kind'] or 'file'}{pages}), read from the image]"
        if r["error"]:
            parts.append(f"{head}\n(could not be read: {r['error']})")
        elif r["text"] is None:
            parts.append(f"{head}\n(text deleted after the keep period)")
        else:
            parts.append(f"{head}\n{r['text'] or '(no text found)'}")
    return "\n\n".join(parts)[:limit]


def has_file_text(con: sqlite3.Connection, mail_id: int) -> bool:
    return con.execute("SELECT 1 FROM attachment_texts WHERE mail_id=? AND text<>'' AND error IS NULL LIMIT 1",
                       (mail_id,)).fetchone() is not None
