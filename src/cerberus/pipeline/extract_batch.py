"""Field-filling: passed (or released) mails → items in the Incoming list.

1. Invitations first, in plain code (no model): .ics / text/calendar parts.
2. The rest goes to the generative model (EXTRACT_MODEL, Flash-Next): one model at a time, it only
   starts when nothing else is loaded (Flash-Next itself may already be loaded), and it is unloaded
   afterwards only if Cerberus loaded it.
3. Every proposal is checked in plain code (items.validate_item) before it is stored.
Nothing is written to TaskNotes here; that happens only when you press Add.

Conversations: per thread only the NEWEST candidate mail goes to the model, with the earlier mails as
the discussion (context: THREAD_MAX_MAILS / THREAD_MAX_DAYS); the earlier candidates it covers are
"read together" with it. Its proposals are the state after the whole conversation, so earlier
proposals from the mails it saw that still wait in Incoming are set aside as 'replaced' (same group:
appointments or tasks; never invitations, never anything you already handled; Undo brings them back).

Chat-days (M5): WhatsApp events in plain code first; then all waiting chat-days of one chat are read in ONE
model call (NEW = their messages, context = the chat's messages before), the proposals go to the newest of
them, and a reading replaces its own and the earlier readings' proposals that still wait.

Done in the chat (chat-days only): a task "me" already did in the messages (sent what was asked for, answered) goes
under "All" as 'resolved' ("done in the chat"), with Undo, not into Waiting. The model also sees the chat's tasks
still waiting from earlier chat-days (OPEN TASKS) and says which the new messages show done. A mark counts only if
its time is that of a message of "me" in the new messages; otherwise the task stays open. A chat-day the filter found
nothing in is read too while its chat has such open tasks, but only to close them (its items are ignored).
Events are never marked done: one that already took place is still proposed, as a record.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import Settings
from ..db import finish_run, set_meta, start_run, utc_iso
from ..llm.extract import (CHAT_DAY_MAX_ITEMS, CHAT_DAY_SCHEMA, CHAT_DAY_SYSTEM, SCHEMA, SYSTEM, chat_day_prompt,
                           extract_prompt)
from ..llm.router import LLMError, Router
from ..mail.archiver import ArchiverClient, ArchiverError
from ..mail.invites import attachment_calendars, calendar_texts, parse_invites
from ..mail.threads import context
from ..people import People, people_json
from .items import parse_time, validate_item

CHECK_EVERY = 10
MAX_ERRORS = 5
# a chat whose tasks still wait from an earlier chat-day: its later chat-days are read even when the filter found
# nothing (a reply-only day), only to see whether the tasks were done
OPEN_TASKS_IN_CHAT = ("EXISTS (SELECT 1 FROM incoming oi JOIN mails om ON om.id=oi.mail_id WHERE oi.status='new' "
                      "AND oi.kind='task' AND oi.source='model' AND om.kind='chat' AND om.chat_id=cm.chat_id "
                      "AND om.chat_day<cm.chat_day)")
CANDIDATES = ("SELECT * FROM mails cm WHERE status='decided' AND kind<>'file' AND extracted_at IS NULL "
              "AND (result='passed' OR released=1 "
              "OR (kind='mail' AND result='nothing' AND (attachments LIKE '%calendar%' "
              "OR lower(attachments) LIKE '%.ics%')) "
              "OR (kind='chat' AND result='nothing' AND json_extract(signals, '$.events') > 0) "
              f"OR (kind='chat' AND result='nothing' AND {OPEN_TASKS_IN_CHAT})) "
              "ORDER BY sent_at")
FORWARDED_IN_CHAT = "The chat has forwarded text (someone else's): check every field."


@dataclass
class ExtractReport:
    mails: int = 0
    items: int = 0
    invitations: int = 0
    nothing: int = 0
    together: int = 0      # earlier mails of a conversation, read with its newest mail
    replaced: int = 0      # earlier waiting proposals that a newer mail of the conversation replaced
    resolved: int = 0      # chat tasks done in the chat (new ones and earlier waiting ones)
    blocked: list[str] = field(default_factory=list)
    stopped: str | None = None
    errors: list[str] = field(default_factory=list)

    def line(self) -> str:
        if self.blocked:
            return f"field-filling waits: other model(s) loaded: {', '.join(self.blocked)}"
        s = (f"field-filling: {self.mails} mails → {self.items} items in Incoming "
             f"({self.invitations} from invitations), nothing to add in {self.nothing}")
        if self.together or self.replaced:
            s += f"; {self.together} mails read together with a later one, {self.replaced} earlier proposals replaced"
        if self.resolved:
            s += f"; {self.resolved} chat task(s) done in the chat"
        if self.stopped:
            s += f"; stopped: {self.stopped}"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def candidate_count(con: sqlite3.Connection, main_only: bool = False) -> int:
    """Mails and chat-days waiting for field-filling; main_only: without file text (those go to FILE_EXTRACT_MODEL)."""
    extra = (" WHERE NOT EXISTS (SELECT 1 FROM attachment_texts t WHERE t.mail_id=c.id AND t.text<>'' "
             "AND t.error IS NULL)") if main_only else ""
    return con.execute(f"SELECT COUNT(*) FROM ({CANDIDATES}) c{extra}").fetchone()[0]


def _warning(mail: sqlite3.Row) -> str | None:
    what = "chat-day" if mail["kind"] == "chat" else "mail"
    if mail["released"] and mail["result"] == "suspicious":
        return f"From a SUSPICIOUS {what} that you released. Check every field."
    if mail["released"] and mail["result"] in ("filtered", "nothing"):
        return f"From a {what} the filter marked '{mail['result']}', released by you."
    if mail["kind"] == "chat" and json.loads(mail["signals"] or "{}").get("forwarded"):
        return FORWARDED_IN_CHAT
    return None


GROUP = {"event": "appointment", "change": "appointment", "task": "task"}


def _words(title: str) -> set[str]:
    return {w for w in re.findall(r"\w{3,}", (title or "").lower())}


def title_score(a: str, b: str) -> float:
    """How much two titles share, 0–1; words count by their length, so the long words that name the thing decide."""
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    return sum(map(len, wa & wb)) / sum(map(len, wa | wb))


def similar(a: str, b: str, threshold: float = 0.6) -> bool:
    """Nearly the same title. 'Complete online course: Fire safety' and '… : Data protection' differ, while
    'Complete LMS online course: Fire safety' and 'Complete online course: Fire safety' match."""
    return title_score(a, b) >= threshold


def find_repeat(con: sqlite3.Connection, it: dict, mail: sqlite3.Row | None = None) -> sqlite3.Row | None:
    """An earlier proposal (any status you gave it) that is the same thing: same type and date and nearly the
    same title; or, within the same conversation, same type, date and start time (any title). A date alone is
    not enough: one reminder can list several courses that are all due the same day."""
    rows = con.execute("SELECT i.id, i.title, i.status, i.start_time, i.mail_id, m.thread_key FROM incoming i "
                       "LEFT JOIN mails m ON m.id=i.mail_id WHERE i.kind=? AND i.date IS ? "
                       "AND i.status NOT IN ('repeat', 'replaced') ORDER BY i.id", (it["kind"], it["date"])).fetchall()
    for r in rows:
        # nearly the same title, and no clash of times: "Coffee 10:00" then "Coffee 11:00" is an update, not a repeat
        if similar(r["title"], it["title"]) and (not it["start_time"] or not r["start_time"]
                                                 or r["start_time"] == it["start_time"]):
            return r
    thread = mail["thread_key"] if mail is not None else None
    if thread and it["date"] and it["start_time"]:
        for r in rows:
            if r["thread_key"] == thread and r["mail_id"] != mail["id"] and r["start_time"] == it["start_time"]:
                return r
    return None


@dataclass
class Stored:
    new_ids: list[tuple[int, str]] = field(default_factory=list)       # (id, kind) of new proposals
    repeat_of: list[tuple[int, str]] = field(default_factory=list)     # (earlier id, kind) they repeat
    resolved: int = 0          # tasks done in the chat: stored as 'resolved', or closing the same waiting proposal

    @property
    def count(self) -> int:
        return len(self.new_ids)


def store_items(con: sqlite3.Connection, settings: Settings, mail: sqlite3.Row, items: list[dict], source: str,
                model: str | None, warning: str | None = None, people: list[str] | None = None) -> Stored:
    """people (M7): the person notes of this mail or chat-day, for each of its proposals."""
    acc = con.execute("SELECT default_tag FROM accounts WHERE id=?", (mail["account_id"],)).fetchone()
    tag = acc["default_tag"] if acc else None
    now = utc_iso(datetime.now(timezone.utc))
    seen, out = set(), Stored()
    for it in items:
        key = (it["kind"], it["title"].lower(), it["date"], it["start_time"])
        if key in seen:
            continue
        seen.add(key)
        rep = find_repeat(con, it, mail)
        status, reason = ("repeat", f"same as proposal #{rep['id']} ({rep['status']})") if rep else ("new", None)
        if it.get("done"):
            # done in the chat: never waiting. The same proposal still waiting → that one is done now; a finished
            # task replaces nothing (not in new_ids / repeat_of)
            note = it.get("done_note") or "done in the chat"
            if rep is None:
                status, reason = "resolved", note
                out.resolved += 1
            elif rep["status"] == "new":
                out.resolved += con.execute("UPDATE incoming SET status='resolved', reason=?, decided_at=? "
                                            "WHERE id=? AND status='new'", (note, now, rep["id"])).rowcount
                reason = f"same as proposal #{rep['id']} (done in the chat)"
        cur = con.execute("INSERT INTO incoming(mail_id, source, kind, title, date, start_time, end_time, location,"
                          " timezone, recurrence, tag, warning, status, reason, model, raw, created_at, people)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (mail["id"], source, it["kind"], it["title"], it["date"], it["start_time"], it["end_time"],
                           it.get("location"), it.get("timezone") or settings.tz_default, it.get("recurrence"), tag,
                           warning or _warning(mail), status, reason, model, json.dumps(it, ensure_ascii=False), now,
                           people_json(people)))
        if status == "resolved" or (rep and it.get("done")):
            continue
        if rep:
            out.repeat_of.append((rep["id"], it["kind"]))
        else:
            out.new_ids.append((cur.lastrowid, it["kind"]))
    return out


def add_items(con: sqlite3.Connection, settings: Settings, mail: sqlite3.Row, items: list[dict], source: str,
              model: str | None, people: list[str] | None = None) -> int:
    return store_items(con, settings, mail, items, source, model, people=people).count


def replace_earlier(con: sqlite3.Connection, mail: sqlite3.Row, seen_ids: list[int], stored: Stored,
                    keep: set[int] | frozenset[int] = frozenset()) -> int:
    """The newest mail decides: proposals from the earlier mails it saw (seen_ids) that still wait, of a group
    (appointments / tasks) it gave something for, and that it didn't repeat, become 'replaced'. keep: chat tasks the
    model was shown as OPEN TASKS and didn't close; it was told not to repeat them, so they stay."""
    if not seen_ids:
        return 0
    kept = {i for i, _ in stored.repeat_of} | {i for i, _ in stored.new_ids} | set(keep)   # never what this reading just made
    n = 0
    for group in {GROUP[k] for _, k in stored.new_ids + stored.repeat_of}:
        kinds = [k for k, g in GROUP.items() if g == group]
        by = next((i for i, k in stored.new_ids + stored.repeat_of if GROUP[k] == group), None)
        rows = con.execute(
            f"SELECT id FROM incoming WHERE status='new' AND source='model' "
            f"AND mail_id IN ({','.join('?' * len(seen_ids))}) AND kind IN ({','.join('?' * len(kinds))})",
            (*seen_ids, *kinds)).fetchall()
        for r in rows:
            if r["id"] in kept or r["id"] == by:
                continue
            later = (f"a later reading of this chat (chat-day of {mail['chat_day']})" if mail["kind"] == "chat"
                     else f"the later mail #{mail['id']} of this conversation")
            con.execute("UPDATE incoming SET status='replaced', replaced_by=?, reason=?, decided_at=? WHERE id=?",
                        (by, f"replaced by {later} (see #{by})", utc_iso(datetime.now(timezone.utc)), r["id"]))
            n += 1
    return n


def newest_per_conversation(con: sqlite3.Connection, settings: Settings,
                            rows: list[sqlite3.Row]) -> tuple[list[sqlite3.Row], dict[int, list[sqlite3.Row]]]:
    """Which mails go to the model: per thread the newest; an earlier one only if the newest's context (the
    discussion the model sees) doesn't include it. Returns (mails to read, oldest first; {mail id: the earlier
    candidates read together with it})."""
    threads: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        threads.setdefault(r["thread_key"] or f"mail:{r['id']}", []).append(r)
    run, together = [], {}
    for mails in threads.values():
        mails.sort(key=lambda r: r["sent_at"])
        covered: set[int] = set()
        for m in reversed(mails):
            if m["id"] in covered:
                continue
            ctx = {c["id"] for c in context(con, m, settings.thread_max_mails, settings.thread_max_days)}
            together[m["id"]] = [c for c in mails if c["id"] in ctx and c["id"] not in covered]
            covered |= ctx | {m["id"]}
            run.append(m)
    run.sort(key=lambda r: r["sent_at"])
    return run, together


def _mark(con: sqlite3.Connection, mail_id: int, result: str) -> None:
    con.execute("UPDATE mails SET extracted_at=?, extract_result=? WHERE id=?",
                (utc_iso(datetime.now(timezone.utc)), result, mail_id))
    con.commit()


def invitations(client: ArchiverClient, mail: sqlite3.Row, settings: Settings) -> list[dict]:
    texts = calendar_texts(client.message(mail["id"]))
    if not texts:
        texts = attachment_calendars(client, mail["id"], mail["attachments"])
    return parse_invites(texts, settings.tz)


def _has_open_tasks(con: sqlite3.Connection, row: sqlite3.Row) -> bool:
    from ..chats.context import open_tasks
    return bool(open_tasks(con, row["chat_id"], row["chat_day"]))


def _chat_groups(rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    groups: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault(r["chat_id"], []).append(r)
    return [sorted(g, key=lambda r: r["chat_day"]) for g in sorted(groups.values(), key=lambda g: g[-1]["sent_at"])]


def _chat_seen(con: sqlite3.Connection, settings: Settings, newest: sqlite3.Row, ctx_start: datetime,
               new_to: datetime) -> list[int]:
    """The chat-days of this chat whose messages the model saw (context and new), the newest included."""
    from ..chats.context import new_window
    seen = []
    for r in con.execute("SELECT * FROM mails WHERE kind='chat' AND chat_id=?", (newest["chat_id"],)).fetchall():
        start, end = new_window(r, settings)
        if end > ctx_start and start < new_to:
            seen.append(r["id"])
    return seen


def _extract_chat(con: sqlite3.Connection, settings: Settings, router: Router, model: str,
                  rows: list[sqlite3.Row], rep: ExtractReport, people: People) -> None:
    from ..chats.context import context_messages, my_message_times, new_window, open_tasks
    newest = rows[-1]
    new_from, new_to = new_window(rows[0], settings)[0], new_window(newest, settings)[1]
    # none of these days passed the filter: they are read only because the chat has tasks still waiting
    close_only = not any(r["result"] == "passed" or r["released"] for r in rows)
    shown = open_tasks(con, newest["chat_id"], rows[0]["chat_day"])
    out = router.chat_json(model, CHAT_DAY_SYSTEM, chat_day_prompt(con, newest, settings, new_from, new_to, shown),
                           CHAT_DAY_SCHEMA, max_tokens=1400)
    ref = datetime.fromisoformat(newest["sent_at"]).astimezone(settings.tz).date()
    mine = my_message_times(con, newest["chat_id"], new_from, new_to, settings.tz)
    items = [] if close_only else [v for v in (validate_item(x, ref) for x in
                                               (out.get("items") or [])[:CHAT_DAY_MAX_ITEMS]) if v]
    for it in items:
        if it["done"] and it["done_time"] not in mine:      # no message of mine at that time: it stays open
            it["done"], it["done_time"] = False, None
        if it["done"]:
            it["done_note"] = f"my message of {mine[it['done_time']]:%a %d %b %H:%M}"
    warning = next((w for w in (_warning(r) for r in reversed(rows)) if w), None)
    who = people.of_chat(con, newest["chat_id"], new_from, new_to) if items else []
    stored = store_items(con, settings, newest, items, "model", model, warning, people=who)
    # earlier tasks the new messages show done (only those shown, still waiting, and at a time of a message of mine)
    labels = {f"T{n}": t for n, t in enumerate(shown, 1)}
    closed: set[int] = set()
    now = utc_iso(datetime.now(timezone.utc))
    for d in out.get("done_earlier") or []:
        t = labels.get(str((d or {}).get("task") or "").strip().upper())
        at = parse_time((d or {}).get("done_time"))
        if t is None or at not in mine or t["id"] in closed:
            continue
        if con.execute("UPDATE incoming SET status='resolved', reason=?, decided_at=? WHERE id=? AND status='new' "
                       "AND kind='task' AND source='model'",
                       (f"my message of {mine[at]:%a %d %b %H:%M}", now, t["id"])).rowcount:
            closed.add(t["id"])
    ctx = context_messages(con, settings, newest["chat_id"], new_from)
    ctx_start = datetime.fromisoformat(ctx[0]["time"]) if ctx else new_from
    rep.replaced += replace_earlier(con, newest, _chat_seen(con, settings, newest, ctx_start, new_to), stored,
                                    keep={t["id"] for t in shown} - closed)
    rep.resolved += stored.resolved + len(closed)
    n = stored.count
    done = stored.resolved + len(closed)
    if close_only:
        result = (f"read only for the chat's open tasks: {len(closed)} done in the chat" if closed
                  else "read only for the chat's open tasks: none done yet")
    else:
        result = (f"{n} item(s)" if n else ("only repeats of earlier proposals" if stored.repeat_of
                                            else "nothing to add"))
        if done:
            result += f"; {done} task(s) done in the chat"
    _mark(con, newest["id"], result)
    for r in rows[:-1]:
        _mark(con, r["id"], f"read together with the chat-day of {newest['chat_day']}")
    rep.together += len(rows) - 1
    rep.mails += 1
    rep.items += n
    rep.nothing += 0 if n else 1


def _extract_mail(con: sqlite3.Connection, settings: Settings, router: Router, model: str, row: sqlite3.Row,
                  earlier: list[sqlite3.Row], rep: ExtractReport, people: People) -> None:
    out = router.chat_json(model, SYSTEM, extract_prompt(con, row, settings), SCHEMA)
    ref = datetime.fromisoformat(row["sent_at"]).astimezone(settings.tz).date()
    items = [v for v in (validate_item(x, ref) for x in (out.get("items") or [])[:5]) if v]
    warning = next((w for w in (_warning(m) for m in [row, *earlier]) if w), None)
    stored = store_items(con, settings, row, items, "model", model, warning,
                         people=people.of_mail(row) if items else [])
    seen = [c["id"] for c in context(con, row, settings.thread_max_mails, settings.thread_max_days)]
    rep.replaced += replace_earlier(con, row, seen, stored)
    n = stored.count
    _mark(con, row["id"], f"{n} item(s)" if n else ("only repeats of earlier proposals" if items else "nothing to add"))
    for m in earlier:
        _mark(con, m["id"], f"read together with the later mail #{row['id']} of this conversation")
    rep.together += len(earlier)
    rep.mails += 1
    rep.items += n
    rep.nothing += 0 if n else 1


def run_extract(settings: Settings, con: sqlite3.Connection, router: Router, client: ArchiverClient | None,
                now: datetime, use_model: bool = True, file_phase: bool = True,
                people: People | None = None) -> ExtractReport:
    """file_phase=False: only what EXTRACT_MODEL reads (when Flash-Next happens to be loaded already). people (M7):
    who the proposals are with, from my message archiver's contacts (one lookup for the run)."""
    from ..chats.events import chat_event_items
    rep = ExtractReport()
    people = people or People(settings, con)
    rows = con.execute(CANDIDATES).fetchall()
    if not rows:
        return rep
    run = start_run(con, "extract", now)
    need_model, need_chats = [], []
    try:
        # 1. plain code: invitations in mail, WhatsApp events in chat-days
        for row in rows:
            if row["kind"] == "chat":
                events = chat_event_items(con, row, settings)
                n = add_items(con, settings, row, events, "chat-event", None,
                              people.of_row(con, settings, row)) if events else 0
                rep.items += n
                rep.invitations += n
                if row["result"] == "passed" or row["released"] or _has_open_tasks(con, row):
                    need_chats.append(row)        # the latter: read only to close the chat's waiting tasks
                else:
                    _mark(con, row["id"], f"{n} from WhatsApp events" if events else "no events")
                    rep.mails += 1
                continue
            try:
                inv = invitations(client, row, settings) if client is not None else []
            except ArchiverError as e:
                rep.errors.append(f"#{row['id']}: {e}")
                continue
            if inv:
                n = add_items(con, settings, row, inv, "invitation", None, people.of_mail(row))
                _mark(con, row["id"], f"{n} from the invitation" if n else "invitation: repeat of an earlier one")
                rep.mails += 1
                rep.items += n
                rep.invitations += n
            elif row["result"] == "passed" or row["released"]:
                need_model.append(row)
            else:
                _mark(con, row["id"], "no invitation found")
        if not (need_model or need_chats) or not use_model:
            return rep
        # 2. the generative models, one after the other: EXTRACT_MODEL (Flash-Next) for mails and chat-days, then
        #    FILE_EXTRACT_MODEL (gemma-4-31B, best on read files in the M6 comparison) for mails with file text
        need_model, together = newest_per_conversation(con, settings, need_model)
        units = [("mail", row) for row in need_model] + [("chat", g) for g in _chat_groups(need_chats)]

        def with_files(kind, unit) -> bool:
            if kind != "mail":
                return False
            from ..read.store import has_file_text
            return any(has_file_text(con, m["id"]) for m in [unit, *together.get(unit["id"], [])])

        main = [u for u in units if not with_files(*u)]
        files = [u for u in units if with_files(*u)]
        phases = [(settings.extract_model, main)] + ([(settings.file_extract_model, files)] if file_phase else [])
        for model, todo in phases:
            if not todo or rep.stopped:
                continue
            blocked = router.blockers(model)
            if blocked:          # e.g. a CPU embedding model blocks only Flash-Next: the file round may still run
                rep.blocked = rep.blocked or blocked
                set_meta(con, "extract_blocked", f"{utc_iso(now)} {', '.join(blocked)}")
                continue
            set_meta(con, "extract_blocked", "")
            was_loaded = router.is_loaded(model)
            try:
                for i, (kind, unit) in enumerate(todo):
                    if i and i % CHECK_EVERY == 0:
                        b = router.blockers(model)
                        if b:
                            rep.stopped = f"other model loaded: {', '.join(b)}"
                            break
                    try:
                        if kind == "mail":
                            _extract_mail(con, settings, router, model, unit, together.get(unit["id"], []), rep,
                                          people)
                        else:
                            _extract_chat(con, settings, router, model, unit, rep, people)
                    except LLMError as e:
                        rep.errors.append(f"#{(unit if kind == 'mail' else unit[-1])['id']}: {e}")
                        if len(rep.errors) >= MAX_ERRORS:
                            rep.stopped = "too many errors"
                            break
            finally:
                if not was_loaded:
                    try:
                        router.unload(model)
                    except LLMError as e:
                        rep.errors.append(f"unload: {e}")
    finally:
        set_meta(con, "last_extract", utc_iso(datetime.now(timezone.utc)))
        finish_run(con, run, datetime.now(timezone.utc), "ok" if not rep.errors else "errors",
                   {"report": rep.line(), "errors": rep.errors[:20]})
    return rep
