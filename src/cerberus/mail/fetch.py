"""Fetching new mail from mail-archiver into Cerberus's database (no model involved).

- Accounts are synced each time; on the very first run all start ON, later new ones start OFF.
- Only mail SENT in the last BACKFILL_DAYS is considered (also later: a newly imported old mailbox never floods).
- Folders like Trash/Drafts are skipped; mail in a spam folder is stored as "filtered" without asking the model.
- Duplicates (same Message-ID in any account, or a forwarded copy: same subject without Fwd: and the
  same text, within ±3 days) are stored as "duplicate" and never go to the model.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..config import Settings
from ..db import finish_run, set_meta, start_run, utc_iso
from .archiver import ArchiverClient, ArchiverError, parse_utc
from .clean import clean_line, clean_mail
from .headers import addresses, parse_headers, split_address
from .threads import find_thread, norm_subject
from ..read.store import wants_reading

DUP_WINDOW = timedelta(days=3)
PROGRESS_EVERY = 50          # a long fetch (the first one: a week of mail) logs how far it is
log = logging.getLogger("cerberus.fetch")


@dataclass
class FetchReport:
    new: int = 0
    duplicates: int = 0
    spam_folder: int = 0
    skipped_folder: int = 0
    skipped_account: int = 0
    accounts_new: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    requests: int = 0

    def line(self) -> str:
        s = (f"new {self.new}, duplicates {self.duplicates}, spam folder {self.spam_folder}, "
             f"skipped (folder) {self.skipped_folder}, skipped (account off) {self.skipped_account}, "
             f"requests {self.requests}")
        if self.accounts_new:
            s += f"; new accounts (off until switched on): {', '.join(self.accounts_new)}"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def _match(folder: str | None, names: tuple[str, ...]) -> bool:
    f = (folder or "").lower()
    return any(n.lower() in f for n in names)


def _fp(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def sync_accounts(con: sqlite3.Connection, client: ArchiverClient, now: datetime) -> list[str]:
    first_run = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    new = []
    for a in client.accounts():
        last = parse_utc(a.get("lastSync"))
        values = (a.get("name"), (a.get("emailAddress") or "").lower(), a.get("provider"),
                  1 if a.get("isEnabled") else 0, utc_iso(last) if last else None)
        if con.execute("SELECT 1 FROM accounts WHERE id=?", (a["id"],)).fetchone():
            con.execute("UPDATE accounts SET name=?, address=?, provider=?, archiver_on=?, last_sync=? WHERE id=?",
                        (*values, a["id"]))
        else:
            con.execute("INSERT INTO accounts(id, name, address, provider, archiver_on, last_sync, enabled, first_seen)"
                        " VALUES (?,?,?,?,?,?,?,?)", (a["id"], *values, 1 if first_run else 0, utc_iso(now)))
            if not first_run:
                new.append(a.get("name") or str(a["id"]))
    con.commit()
    return new


def find_duplicate(con: sqlite3.Connection, message_id: str | None, subject: str, text: str,
                   sent_at: datetime) -> tuple[int, str] | None:
    if message_id:
        row = con.execute("SELECT id FROM mails WHERE message_id=? AND status<>'duplicate' ORDER BY id LIMIT 1",
                          (message_id,)).fetchone()
        if row:
            return row["id"], "same Message-ID"
    ns, fp = norm_subject(subject), _fp(text)
    if len(ns) < 4 or len(fp) < 80:
        return None
    lo, hi = utc_iso(sent_at - DUP_WINDOW), utc_iso(sent_at + DUP_WINDOW)
    for row in con.execute("SELECT id, subject, text_clean FROM mails WHERE sent_at BETWEEN ? AND ? "
                           "AND status<>'duplicate' AND kind='mail'", (lo, hi)):
        if norm_subject(row["subject"]) != ns:
            continue
        other = _fp(row["text_clean"])
        if other == fp or fp[:300] in other or other[:300] in fp:
            return row["id"], "forwarded copy (same subject and text)"
    return None


def store_mail(settings: Settings, con: sqlite3.Connection, client: ArchiverClient, item: dict,
               now: datetime, report: FetchReport) -> None:
    d = client.detail(item["id"])
    raw = client.message(item["id"])
    h = parse_headers(raw)
    sent = parse_utc(d.get("sentDate")) or parse_utc(item.get("sentDate")) or now
    archived = parse_utc(d.get("receivedDate"))
    from_name, from_addr = split_address(d.get("from"))
    to, cc = addresses(d.get("to")), addresses(d.get("cc"))
    subject = clean_line(d.get("subject"))
    cleaned = clean_mail(d.get("textBody"), d.get("htmlBody"), subject)
    mid = h.message_id or (d.get("messageId") or "").strip() or None
    if mid and not mid.startswith("<"):
        mid = f"<{mid}>"
    folder = d.get("folderName") or item.get("folderName")
    seen = con.execute("SELECT 1 FROM mails WHERE from_addr=? LIMIT 1", (from_addr,)).fetchone() is not None
    wrote_to = con.execute("SELECT 1 FROM mails WHERE outgoing=1 AND to_addrs LIKE ? LIMIT 1",
                           (f'%"{from_addr}"%',)).fetchone() is not None if from_addr else False
    in_spam = _match(folder, settings.spam_folders)
    signals = {"spf": h.spf, "dkim": h.dkim, "dmarc": h.dmarc, "list_unsubscribe": h.list_unsubscribe,
               "list_id": h.list_id, "sender_seen_before": seen, "i_wrote_to_sender": wrote_to,
               "spam_folder": in_spam, "headers_available": raw is not None}
    attachments = [{"id": a.get("id"), "name": clean_line(a.get("fileName"), 120), "type": a.get("contentType"),
                    "size": a.get("size")}
                   for a in (d.get("attachments") or [])]
    dup = find_duplicate(con, mid, subject, cleaned.text, sent)
    thread = find_thread(con, message_id=mid, in_reply_to=h.in_reply_to, references=h.references, subject=subject,
                         participants={from_addr, *to, *cc} - {""}, sent_at=sent)
    flags = dict(cleaned.flags)
    if dup:
        status, result, reason = "duplicate", None, f"duplicate of #{dup[0]}: {dup[1]}"
        flags["duplicate_reason"] = dup[1]
    elif in_spam:
        status, result, reason = "decided", "filtered", f"in the mail provider's spam folder ({folder})"
    else:
        status, result, reason = "waiting", None, None
    # M6: a PDF or a larger picture is read before the filter (the mail waits for it)
    to_read = 0 if status == "waiting" and wants_reading(attachments, settings) else None
    # stored meanwhile by another fetch (`cerberus fetch` while the worker fetches): keep that one, count nothing
    cur = con.execute(
        "INSERT INTO mails(id, account_id, folder, message_id, in_reply_to, refs, thread_key, from_addr, from_name,"
        " to_addrs, cc_addrs, subject, sent_at, archived_at, outgoing, attachments, text_clean, flags, signals,"
        " duplicate_of, status, result, result_reason, fetched_at, decided_at, attachments_read)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (item["id"], d.get("accountId", item.get("accountId")), folder, mid, h.in_reply_to, json.dumps(h.references),
         thread, from_addr, clean_line(from_name, 120), json.dumps(to), json.dumps(cc), subject, utc_iso(sent),
         utc_iso(archived) if archived else None, 1 if d.get("isOutgoing") else 0, json.dumps(attachments),
         cleaned.text, json.dumps(flags), json.dumps(signals), dup[0] if dup else None, status, result, reason,
         utc_iso(now), utc_iso(now) if status == "decided" else None, to_read))
    con.commit()
    if cur.rowcount:
        if dup:
            report.duplicates += 1
        elif in_spam:
            report.spam_folder += 1
        else:
            report.new += 1


def fetch_new(settings: Settings, con: sqlite3.Connection, client: ArchiverClient, now: datetime,
              max_new: int | None = None) -> FetchReport:
    report = FetchReport()
    run = start_run(con, "fetch", now)
    try:
        report.accounts_new = sync_accounts(con, client, now)
        enabled = {r["id"] for r in con.execute("SELECT id FROM accounts WHERE enabled=1")}
        since = (now.astimezone(settings.tz) - timedelta(days=settings.backfill_days)).date()
        known = {r[0] for r in con.execute("SELECT id FROM mails WHERE kind='mail'")}
        # by id: a mail archived while the pages are read shifts them, and one can come on two pages
        todo = list({m["id"]: m for page in client.pages_sent_since(since) for m in page
                     if m["id"] not in known}.values())
        todo.sort(key=lambda m: m["id"])  # oldest archived first, so a thread's earlier mails come first
        if len(todo) > PROGRESS_EVERY:
            log.info("fetch: %d mails to look at (sent since %s); about %d min", len(todo), since,
                     max(1, round(len(todo) * 3 * settings.api_min_interval / 60)))
        for n, m in enumerate(todo, 1):
            if n % PROGRESS_EVERY == 0:
                log.info("fetch: %d of %d looked at", n, len(todo))
            if m.get("accountId") not in enabled:
                report.skipped_account += 1
                continue
            if _match(m.get("folderName"), settings.skip_folders):
                report.skipped_folder += 1
                continue
            try:
                store_mail(settings, con, client, m, now, report)
            except ArchiverError as e:
                report.errors.append(f"#{m['id']}: {e}")
            if max_new and report.new + report.duplicates + report.spam_folder >= max_new:
                break
        set_meta(con, "last_fetch", utc_iso(now))
        report.requests = client.requests
        finish_run(con, run, datetime.now(now.tzinfo), "ok" if not report.errors else "errors",
                   {"report": report.line(), "errors": report.errors[:20]})
    except Exception as e:
        finish_run(con, run, datetime.now(now.tzinfo), "failed", {"error": str(e)})
        raise
    finally:
        report.requests = client.requests
    return report
