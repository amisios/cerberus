"""Command line: cerberus serve | tick | backup | backups | restore | check | add-tag | worker | …"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from datetime import date, datetime, timezone

from .backup import (RestoreError, list_backups, plan_restore_tasknotes, restore_db, restore_file,
                     restore_tasknotes, run_backup)
from .config import Settings
from .db import connect
from .locking import write_lock
from .tasknotes import recurrence
from .tasknotes.reader import read_tasks
from .tasknotes.ticker import tick


def cmd_serve(s: Settings, args: argparse.Namespace) -> int:
    import uvicorn

    from .web.app import create_app

    if not s.web_password:
        print("WEB_PASSWORD is not set; refusing to start the web page without a password.", file=sys.stderr)
        return 2
    uvicorn.run(create_app(s), host=args.host or s.web_bind, port=args.port or s.web_port,
                proxy_headers=False, log_level="info")
    return 0


BACKUP_COMMANDS = ("serve", "backup", "backups", "restore")     # the web part's: only these touch the backup folder


def cmd_tick(s: Settings, args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    s.ensure_dirs(backups=False)
    con = connect(s.db_path)
    try:
        if args.dry_run:
            report = tick(s, con, now, dry_run=True)
        else:
            with write_lock(s.lock_path):
                report = tick(s, con, now)
    finally:
        con.close()
    print("\n".join(report.lines()))
    return 0


def cmd_backup(s: Settings, args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc).astimezone(s.tz)
    with write_lock(s.lock_path):
        dest = run_backup(s, now, reason="manual")
    print(f"backup made: {dest}")
    return 0


def cmd_backups(s: Settings, args: argparse.Namespace) -> int:
    for b in list_backups(s):
        print(f"{b.name:<40} {b.reason:<15} {b.files:>5} files  {b.size / 1024:,.0f} KB")
    return 0


def cmd_restore(s: Settings, args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc).astimezone(s.tz)
    try:
        if args.file:
            with write_lock(s.lock_path):
                rel = restore_file(s, args.backup, args.file, now)
            print(f"restored {rel} from {args.backup} (the version before is in versions/)")
        elif args.db:
            with write_lock(s.lock_path):
                safety = restore_db(s, args.backup, now)
            print(f"database restored from {args.backup}; safety backup: {safety.name}")
        elif args.tasknotes:
            plan = plan_restore_tasknotes(s, args.backup)
            print(f"from {args.backup}: overwrite {len(plan.overwrite)}, create {len(plan.create)}, "
                  f"delete {len(plan.delete)}, unchanged {plan.unchanged}")
            for label, items in (("overwrite", plan.overwrite), ("create", plan.create), ("delete", plan.delete)):
                for rel in items:
                    print(f"  {label}: {rel}")
            if not args.yes:
                print("Nothing changed. Run again with --yes to restore the whole TaskNotes folder.")
                return 1
            with write_lock(s.lock_path):
                _, safety = restore_tasknotes(s, args.backup, now)
            print(f"TaskNotes restored from {args.backup}; safety backup: {safety.name}")
        else:
            print("choose --file PATH, --db or --tasknotes", file=sys.stderr)
            return 2
    except RestoreError as e:
        print(f"restore failed: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_worker(s: Settings, args: argparse.Namespace) -> int:
    import signal
    import threading

    from .worker import worker_loop

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if args.chat_only:
        logging.getLogger("cerberus").info("worker started: only the bot's notes (model %s)", s.extract_model)
    else:
        logging.getLogger("cerberus").info(
            "worker started: mail fetch every %s min; night run %s (chat-days end %s); mail batches %s; models %s, %s",
            s.fetch_every_min, s.night_run_at.strftime("%H:%M"), s.chat_day_ends.strftime("%H:%M"),
            ", ".join(t.strftime("%H:%M") for t in s.mail_batch_at), s.decision_model, s.extract_model)
    worker_loop(s, stop, chat_only=args.chat_only)
    return 0


def cmd_bot(s: Settings, args: argparse.Namespace) -> int:
    import signal
    import threading

    from .bot.api import CerberusApi
    from .bot.bot import Bot
    from .bot.telegram import Telegram, TelegramError

    if not s.telegram_token:
        print("TELEGRAM_TOKEN is not set (see .env.example).", file=sys.stderr)
        return 2
    tg = Telegram(s.telegram_token)
    if args.who:
        # who wrote to the bot? (doesn't mark the messages as read; the bot still gets them later)
        try:
            updates = tg.call("getUpdates", {"timeout": 0})
        except TelegramError as e:
            print(f"Telegram: {e}", file=sys.stderr)
            return 1
        seen = {}
        for u in updates or []:
            m = u.get("message") or u.get("callback_query") or {}
            user = m.get("from") or {}
            if user.get("id"):
                seen[user["id"]] = user.get("first_name") or user.get("username") or "?"
        if not seen:
            print("Nobody has written to the bot yet (in the last 24 h). Send it any message, then run this again.")
        for uid, name in seen.items():
            print(f"{uid}  ({name})   → TELEGRAM_USER_ID={uid}")
        return 0
    if not s.telegram_user_id:
        print("TELEGRAM_USER_ID is not set. Send the bot a message, then run `cerberus bot --who`.", file=sys.stderr)
        return 2
    if not s.internal_api_key:
        print("INTERNAL_API_KEY is not set (the same value for the web part and the bot).", file=sys.stderr)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    Bot(s, tg, CerberusApi(s.cerberus_api_url, s.internal_api_key)).run(stop)
    return 0


def cmd_fetch(s: Settings, args: argparse.Namespace) -> int:
    from .worker import fetch_once

    print(fetch_once(s, max_new=args.max))
    return 0


def cmd_fetch_chats(s: Settings, args: argparse.Namespace) -> int:
    from .worker import chats_once

    print(chats_once(s, partial=args.partial))
    return 0


def cmd_batch(s: Settings, args: argparse.Namespace) -> int:
    from .worker import batch_once

    line, blocked = batch_once(s, limit=args.limit)
    print(line)
    return 1 if blocked else 0


def cmd_extract(s: Settings, args: argparse.Namespace) -> int:
    from .worker import extract_once

    line, blocked = extract_once(s, use_model=not args.no_model)
    print(line)
    return 1 if blocked else 0


def cmd_read(s: Settings, args: argparse.Namespace) -> int:
    """M6: read the PDFs and pictures of waiting mails once (if the LLM server is free)."""
    from .worker import read_once

    line, blocked = read_once(s)
    print(line)
    return 1 if blocked else 0


def cmd_read_attachments(s: Settings, args: argparse.Namespace) -> int:
    """M6: mails since a date whose PDFs or pictures were never read go through reading, the filter and the fields
    again (earlier proposals that come again are marked as repeats)."""
    import json as _json

    from .db import utc_iso as _utc
    from .read.store import wants_reading

    since = datetime.combine(date.fromisoformat(args.since), datetime.min.time(), s.tz)
    con = connect(s.db_path)
    try:
        rows = con.execute("SELECT id, subject, attachments, result FROM mails WHERE kind='mail' "
                           "AND status IN ('decided', 'waiting') AND sent_at >= ? AND (attachments_read IS NULL "
                           "OR attachments_read=0) AND COALESCE(result_reason, '') NOT LIKE 'in the mail provider%'",
                           (_utc(since),)).fetchall()
        todo = [r for r in rows if wants_reading(_json.loads(r["attachments"] or "[]"), s)]
        for r in todo:
            print(f"#{r['id']} ({r['result'] or 'waiting'}): {r['subject']}")
        if not args.dry_run:
            con.executemany("UPDATE mails SET attachments_read=0, status='waiting', result=NULL, result_reason=NULL, "
                            "decided_at=NULL, extracted_at=NULL, extract_result=NULL WHERE id=?",
                            [(r["id"],) for r in todo])
            con.commit()
    finally:
        con.close()
    print(f"{len(todo)} mails {'would be' if args.dry_run else 'are'} read again at the worker's next run "
          f"(or now: cerberus read; cerberus batch; cerberus extract)")
    return 0


def cmd_reclean(s: Settings, args: argparse.Namespace) -> int:
    """Earlier mails in which the cleaner found hidden text: clean their body again (the cleaner used to hide the
    whole text of mail templates that set font-size 0 on table cells — booking.com, LinkedIn). A mail whose text
    changes by more than 100 characters goes through the filter and the fields again, unless it was filtered or
    something from it is already in Incoming."""
    import json as _json

    from .db import utc_iso as _utc
    from .mail.clean import clean_mail
    from .worker import make_clients

    cleaner_flags = {"hidden_html_chars", "parts_differ", "invisible_chars", "forwarded", "quotes_cut", "truncated"}
    since = datetime.combine(date.fromisoformat(args.since), datetime.min.time(), s.tz)
    client, _ = make_clients(s)
    con = connect(s.db_path)
    n = again = 0
    try:
        rows = con.execute("SELECT * FROM mails WHERE kind='mail' AND sent_at >= ? AND flags LIKE '%hidden_html_chars%'",
                           (_utc(since),)).fetchall()
        for r in rows:
            d = client.detail(r["id"])
            new = clean_mail(d.get("textBody"), d.get("htmlBody"), r["subject"] or "")
            if new.text == (r["text_clean"] or ""):
                continue
            has_items = con.execute("SELECT 1 FROM incoming WHERE mail_id=? LIMIT 1", (r["id"],)).fetchone()
            moved = abs(len(new.text) - len(r["text_clean"] or "")) > 100     # a real change, not a stray character
            redo = r["status"] == "decided" and r["result"] != "filtered" and not has_items and moved
            n += 1
            again += redo
            print(f"#{r['id']} ({r['result'] or r['status']}): {r['subject']} — {len(r['text_clean'] or '')} → "
                  f"{len(new.text)} characters" + ("; filter and fields again" if redo else ""))
            if args.dry_run:
                continue
            flags = {k: v for k, v in _json.loads(r["flags"] or "{}").items() if k not in cleaner_flags}
            con.execute("UPDATE mails SET text_clean=?, flags=? WHERE id=?",
                        (new.text, _json.dumps({**flags, **new.flags}), r["id"]))
            if redo:
                con.execute("UPDATE mails SET status='waiting', result=NULL, result_reason=NULL, decided_at=NULL, "
                            "extracted_at=NULL, extract_result=NULL WHERE id=?", (r["id"],))
            con.commit()                  # per mail: never hold the database while asking the archiver
    finally:
        con.close()
    print(f"{n} of {len(rows)} mails with hidden text {'would get' if args.dry_run else 'got'} a new text; {again} "
          f"{'would go' if args.dry_run else 'go'} through the filter and the fields again at the worker's next run "
          f"(or now: cerberus batch; cerberus extract)")
    return 0


def cmd_fill_people(s: Settings, args: argparse.Namespace) -> int:
    """M7, once: the people of the proposals still waiting that were made before M7 (one lookup per mail or chat-day
    in my message archiver's contacts). Nothing already added is touched."""
    from .people import People, people_json

    con = connect(s.db_path)
    n = found = 0
    try:
        lookup = People(s, con)
        if lookup.client is None:
            print("MESSAGE_ARCHIVER_URL / MESSAGE_ARCHIVER_TOKEN aren't set: no lookup")
            return 1
        rows = con.execute("SELECT i.id, i.title, i.mail_id FROM incoming i JOIN mails m ON m.id=i.mail_id "
                           "WHERE i.status='new' AND i.people IS NULL AND m.kind IN ('mail', 'chat') "
                           "ORDER BY i.mail_id, i.id").fetchall()
        by_mail: dict[int, list[str]] = {}
        for r in rows:
            if r["mail_id"] not in by_mail:
                mail = con.execute("SELECT * FROM mails WHERE id=?", (r["mail_id"],)).fetchone()
                by_mail[r["mail_id"]] = lookup.of_row(con, s, mail)
            if lookup.failed:                    # stop: what isn't filled yet stays NULL, for the next try
                break
            who = by_mail[r["mail_id"]]
            n += 1
            found += bool(who)
            print(f"#{r['id']} {r['title']}: {', '.join(who) or '—'}")
            if not args.dry_run:
                con.execute("UPDATE incoming SET people=? WHERE id=? AND people IS NULL", (people_json(who) or "[]", r["id"]))
                con.commit()
        if lookup.failed:
            print(f"the message archiver stopped answering after {n} proposals; run it again later")
            return 1
    finally:
        con.close()
    print(f"{n} waiting proposals {'would be' if args.dry_run else 'were'} looked up; {found} with people")
    return 0


def cmd_read_file(s: Settings, args: argparse.Namespace) -> int:
    """M6: try the reader on a file (prints what it sees; nothing is stored)."""
    from pathlib import Path

    from .llm.router import Router
    from .read.reader import read_bytes

    router = Router(s.llama_url)
    if router.blockers(s.read_model):
        print("the LLM server is busy:", ", ".join(router.blockers(s.read_model)))
        return 1
    was_loaded = router.is_loaded(s.read_model)
    try:
        res = read_bytes(s, router, Path(args.path).read_bytes())
    finally:
        if not was_loaded:
            router.unload(s.read_model)
    if res.error:
        print("not readable:", res.error)
        return 1
    print(f"{res.kind}, {len(res.texts)} of {res.total} pages read by {s.read_model}:\n")
    print(res.text)
    return 0


def cmd_eval(s: Settings, args: argparse.Namespace) -> int:
    from pathlib import Path

    from .llm.evaluate import run_eval
    from .llm.router import Router

    con = connect(s.db_path)
    try:
        lines = run_eval(s, con, Router(s.llama_url), fixtures=not args.labels_only, labels=not args.fixtures_only,
                         variants_path=Path(args.variants) if args.variants else None)
    finally:
        con.close()
    print("\n".join(lines))
    return 0


def cmd_add_tag(s: Settings, args: argparse.Namespace) -> int:
    """Add a tag to every task that has another one, e.g. `add-tag event --to birthday`. Through the safe writer:
    each file is checked, its old version kept in DATA_DIR/versions, and the change logged."""
    import re

    from .tasknotes import fields as F
    from .tasknotes.writer import Conflict, update_task

    new, where = args.tag.strip().lstrip("#"), args.to.strip().lstrip("#")
    if not re.fullmatch(r"[\w/-]+", new) or not re.fullmatch(r"[\w/-]+", where):
        print("tags are single words (letters, digits, _ - /)", file=sys.stderr)
        return 2
    tagged = [t for t in read_tasks(s).tasks if t.has_tag(where)]
    todo = [t for t in tagged if not t.has_tag(new)]
    print(f"{len(tagged)} tasks tagged #{where}; {len(tagged) - len(todo)} already have #{new}.")
    for t in todo:
        print(f"  {'would add' if args.dry_run else 'adding'} #{new}: {t.rel}")
    if args.dry_run or not todo:
        return 0
    con = connect(s.db_path)
    now = datetime.now(s.tz)
    done, conflicts = 0, []
    with write_lock(s.lock_path):
        for t in todo:
            try:
                update_task(s, con, t, action="add-tag", now=now, lists={F.TAGS: [*t.tags, new]})
                done += 1
            except Conflict:
                conflicts.append(t.rel)
    print(f"added #{new} to {done} tasks; old versions are in {s.versions_dir}")
    for c in conflicts:
        print(f"  changed meanwhile, not touched (run again): {c}")
    return 1 if conflicts else 0


def cmd_check(s: Settings, args: argparse.Namespace) -> int:
    """Read every file and report counts and problems (no personal content printed)."""
    r = read_tasks(s)
    tags = Counter(tag for t in r.tasks for tag in t.tags)
    rec = [t for t in r.tasks if t.recurrence]
    bad_rules = []
    for t in rec:
        try:
            recurrence.task_rule(t).rrule()
        except recurrence.RuleError as e:
            bad_rules.append((t.rel, str(e)))
    print(f"TaskNotes folder: {s.tasknotes_dir}")
    print(f"files read: {r.files_seen}, tasks: {len(r.tasks)}, other notes: {r.not_tasks}, errors: {len(r.errors)}")
    print(f"recurring: {len(rec)}, events ({s.event_tag}): {sum(1 for t in r.tasks if t.has_tag(s.event_tag))}, "
          f"archived: {sum(1 for t in r.tasks if t.archived)}, timed: "
          f"{sum(1 for t in r.tasks if isinstance(t.scheduled, datetime))}")
    print("statuses:", dict(Counter(t.status for t in r.tasks)))
    print("tags:", dict(tags.most_common(12)))
    for rel, err in r.errors + bad_rules:
        print(f"  problem: {rel}: {err}")
    return 1 if (r.errors or bad_rules) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cerberus", description="Cerberus on top of TaskNotes")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve", help="run the web page (and the background jobs)")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp = sub.add_parser("tick", help="tick past events now")
    sp.add_argument("--dry-run", action="store_true", help="only show what would change")
    sub.add_parser("backup", help="make a backup now")
    sub.add_parser("backups", help="list backups")
    sp = sub.add_parser("restore", help="restore from a backup")
    sp.add_argument("--backup", required=True, help="backup name, e.g. 2026-12-01")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", help="one file, path inside TaskNotes/ (e.g. Tasks/Dentist.md)")
    g.add_argument("--db", action="store_true", help="Cerberus's database")
    g.add_argument("--tasknotes", action="store_true", help="the whole TaskNotes folder")
    sp.add_argument("--yes", action="store_true", help="confirm restoring the whole folder")
    sub.add_parser("check", help="read every task file and report problems")
    sp = sub.add_parser("add-tag", help="add a tag to every task that has another one (e.g. event --to birthday)")
    sp.add_argument("tag", help="the tag to add, e.g. event")
    sp.add_argument("--to", required=True, help="tasks that have this tag, e.g. birthday")
    sp.add_argument("--dry-run", action="store_true", help="only show what would change")
    sp = sub.add_parser("worker", help="run the worker (mail: fetch, decision batches; the bot's notes)")
    sp.add_argument("--chat-only", action="store_true", help="only the bot's notes (no mail), for trying the bot")
    sp = sub.add_parser("bot", help="run the Telegram bot")
    sp.add_argument("--who", action="store_true", help="show the user IDs of who wrote to the bot, then stop")
    sp = sub.add_parser("fetch", help="fetch new mail once")
    sp.add_argument("--max", type=int, help="stop after this many new mails")
    sp = sub.add_parser("fetch-chats", help="fetch WhatsApp and Signal chats once (complete chat-days)")
    sp.add_argument("--partial", action="store_true", help="also today's half-finished chat-day (like Check now)")
    sp = sub.add_parser("batch", help="run the decision batch once (if the LLM server is free)")
    sp.add_argument("--limit", type=int, help="at most this many mails")
    sp = sub.add_parser("extract", help="fill in fields for passed mails once (invitations + the model)")
    sp.add_argument("--no-model", action="store_true", help="only read invitations, don't use the model")
    sub.add_parser("read", help="M6: read the PDFs and pictures of waiting mails once (if the LLM server is free)")
    sp = sub.add_parser("read-attachments", help="M6: read the PDFs and pictures of earlier mails (since a date)")
    sp.add_argument("--since", required=True, help="YYYY-MM-DD")
    sp.add_argument("--dry-run", action="store_true", help="only list the mails")
    sp = sub.add_parser("reclean", help="earlier mails with hidden text: clean again (since a date), filter them again")
    sp.add_argument("--since", required=True, help="YYYY-MM-DD")
    sp.add_argument("--dry-run", action="store_true", help="only list the mails")
    sp = sub.add_parser("fill-people", help="M7, once: the people of the proposals already waiting")
    sp.add_argument("--dry-run", action="store_true", help="only show what would be filled")
    sp = sub.add_parser("read-file", help="M6: try the reader on a photo or PDF (prints the text, stores nothing)")
    sp.add_argument("path")
    sp = sub.add_parser("eval", help="how well the decision questions work (made-up set + your labels)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--fixtures-only", action="store_true")
    g.add_argument("--labels-only", action="store_true")
    sp.add_argument("--variants", help="a JSON file with alternative wordings (default: the built-in one)")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    if args.cmd != "bot":            # the bot has no folders of its own
        s.ensure_dirs(backups=args.cmd in BACKUP_COMMANDS)
    handlers = {"serve": cmd_serve, "tick": cmd_tick, "backup": cmd_backup, "backups": cmd_backups,
                "restore": cmd_restore, "check": cmd_check, "worker": cmd_worker, "fetch": cmd_fetch,
                "batch": cmd_batch, "extract": cmd_extract, "eval": cmd_eval, "add-tag": cmd_add_tag,
                "bot": cmd_bot, "fetch-chats": cmd_fetch_chats, "read": cmd_read,
                "read-attachments": cmd_read_attachments, "read-file": cmd_read_file,
                "reclean": cmd_reclean, "fill-people": cmd_fill_people}
    return handlers[args.cmd](s, args)


if __name__ == "__main__":
    sys.exit(main())
