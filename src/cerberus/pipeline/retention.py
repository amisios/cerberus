"""Old texts out (M5): mail and chat texts older than KEEP_TEXT_MONTHS are deleted from Cerberus; since M6 also
the text read from attachments and the photos and PDFs I sent to the bot.

Decisions, labels and proposals stay; the mail and message archivers keep everything anyway. 0 = keep all.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime

from dateutil.relativedelta import relativedelta

from ..config import Settings
from ..db import utc_iso
from ..read.store import file_dir


def purge_old_texts(settings: Settings, con: sqlite3.Connection, now: datetime) -> dict[str, int]:
    if settings.keep_text_months <= 0:
        return {}
    cutoff = utc_iso(now - relativedelta(months=settings.keep_text_months))
    texts = con.execute("UPDATE mails SET text_clean=NULL, text_removed=1 WHERE text_removed=0 AND sent_at < ?",
                        (cutoff,)).rowcount
    messages = con.execute("DELETE FROM chat_messages WHERE time < ?", (cutoff,)).rowcount
    # M6: the text read from attachments, and my Telegram files with their page images
    read = con.execute("UPDATE attachment_texts SET text=NULL WHERE text IS NOT NULL AND mail_id IN "
                       "(SELECT id FROM mails WHERE sent_at < ?)", (cutoff,)).rowcount
    files = 0
    for (mail_id,) in con.execute("SELECT id FROM mails WHERE kind='file' AND sent_at < ?", (cutoff,)).fetchall():
        folder = file_dir(settings, mail_id)
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
            files += 1
    con.commit()
    return {"texts": texts, "chat_messages": messages, "attachment_texts": read, "files": files}
