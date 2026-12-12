"""The choices on Incoming proposals, the same for every client: the web page, the Telegram bot and LLM tools (M8).

- Add (fields can be corrected first), Reject, Already in calendar, Dismiss (a change), Apply (a change to an
  existing entry), Undo, and Release (a held-back mail or chat-day goes to field-filling after all).
- Every choice records who made it: `by` is "web", "bot" or "llm". Entries an LLM writes get `created_by:
  cerberus-llm`.
- A choice happens at most once: the status is checked and changed under the write lock, and every UPDATE is
  guarded by `status='new'` — two clients pressing Add at the same moment give one entry.
- Add and Apply keep an undo recipe: the files they created and changed, with each file's hash afterwards and the
  kept version of what was there before. Undo works only while those files are unchanged; otherwise it refuses,
  and the entry is changed back by hand.
- An LLM may release only mails and chat-days the filter set aside or found nothing in; releasing a suspicious one
  stays with me.

Each function raises NotAdded with the reason, in words for whoever pressed the button.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import Settings
from ..db import connect, log_write, utc_iso
from ..locking import LockTimeout, write_lock
from ..pipeline.items import parse_time, plain
from ..tasknotes import recurrence
from ..tasknotes.calendar import calendar_items
from ..people import people_of
from ..tasknotes.create import (SOURCE_CHAT, NewItem, apply_change, clean_body, create_task, parse_people,
                                parse_projects)
from ..tasknotes.dates import day_of
from ..tasknotes.reader import read_tasks
from ..tasknotes.writer import Conflict, atomic_write, keep_version, quote, sha256

WHO = ("web", "bot", "llm")
UNDOABLE = ("rejected", "already", "dismissed", "repeat", "replaced", "resolved")   # just back to waiting
LABELS = {"resolved": "done in the chat"}                               # a status as the page shows it
REVERSIBLE = ("added", "applied")                                       # files are removed / restored
LLM_MAY_RELEASE = ("filtered", "nothing")
APPLY_DAYS = 14     # suggestions: entries within two weeks of the change's date
LOCK_S = 60


class NotAdded(Exception):
    """Why a choice wasn't made (shown as is)."""


def _who(by: str) -> str:
    if by not in WHO:
        raise ValueError(f"unknown client {by!r}")
    return by


def created_by(by: str) -> str:
    return "cerberus-llm" if by == "llm" else "cerberus"


def _now() -> str:
    return utc_iso(datetime.now(timezone.utc))


def _zone(name: str | None, settings: Settings) -> ZoneInfo:
    try:
        return ZoneInfo(name) if name else settings.tz
    except (ZoneInfoNotFoundError, ValueError):
        return settings.tz


def to_default(day: date, at: time | None, zone: ZoneInfo, settings: Settings) -> tuple[date, time | None]:
    if at is None or zone.key == settings.tz.key:
        return day, at
    dt = datetime.combine(day, at).replace(tzinfo=zone).astimezone(settings.tz)
    return dt.date(), dt.time().replace(second=0, microsecond=0)


def _interval(day: date, start: str | None, end: str | None, zone: ZoneInfo, settings: Settings):
    if not start:
        return None
    d, s = to_default(day, time.fromisoformat(start), zone, settings)
    s_dt = datetime.combine(d, s)
    if end:
        d2, e = to_default(day, time.fromisoformat(end), zone, settings)
        e_dt = datetime.combine(d2, e)
        if e_dt <= s_dt:                  # an overnight trip: the arrival is on the next day
            e_dt += timedelta(days=1)
    else:
        e_dt = s_dt + timedelta(minutes=settings.event_default_min)
    return s_dt, e_dt


def overlaps(item: sqlite3.Row, tasks, others: list[sqlite3.Row], settings: Settings) -> list[str]:
    """What is already at that time: TaskNotes items and other new proposals (deadline-only items don't count)."""
    if not item["date"] or item["kind"] == "task":
        return []
    day = date.fromisoformat(item["date"])
    span = _interval(day, item["start_time"], item["end_time"], _zone(item["timezone"], settings), settings)
    out = []
    for c in calendar_items(tasks, day - timedelta(days=1), day + timedelta(days=1), settings):
        if "cb-due" in c["classNames"] or "cb-cancelled" in c["classNames"]:      # a cancelled one isn't there
            continue
        if c.get("allDay"):
            if span is None and c["start"] == day.isoformat():
                out.append(f"{c['title']} (all day, in TaskNotes)")
            continue
        cs = datetime.fromisoformat(c["start"])
        ce = datetime.fromisoformat(c["end"]) if c.get("end") else cs + timedelta(minutes=settings.event_default_min)
        if span is None:
            if cs.date() == day:
                out.append(f"{c['title']} {cs:%H:%M} (in TaskNotes)")
        elif cs < span[1] and span[0] < ce:
            out.append(f"{c['title']} {cs:%H:%M}–{ce:%H:%M} (in TaskNotes)")
    for o in others:
        if o["id"] == item["id"] or o["date"] != item["date"] or o["kind"] == "task":
            continue
        ospan = _interval(day, o["start_time"], o["end_time"], _zone(o["timezone"], settings), settings)
        if span is None or ospan is None or (ospan[0] < span[1] and span[0] < ospan[1]):
            same = " — probably the same appointment" if o["start_time"] and o["start_time"] == item["start_time"] else ""
            out.append(f"#{o['id']} {o['title']}{' ' + o['start_time'] if o['start_time'] else ''} (also in Incoming{same})")
    return out


def source_of(it) -> str:
    """Where the item came from: the mail account, e.g. "email: Work archive"; my own Telegram bot is "telegram-bot";
    a chat its network and account, e.g. "whatsapp: Personal"."""
    if it["source"] == "telegram":
        if "mail_kind" in it.keys() and it["mail_kind"] == "file":
            return f"{SOURCE_CHAT}: file"                  # a photo or PDF I sent (M6)
        return SOURCE_CHAT
    if "mail_kind" in it.keys() and it["mail_kind"] == "chat":
        return plain(f"{it['chat_network'] or 'chat'}: {it['chat_account'] or 'unknown account'}", 120)
    account = it["account_name"] or it["account_address"] or "unknown account"
    return plain(f"email: {account}", 120)


ROW_SQL = ("SELECT i.*, m.subject, m.from_name, m.from_addr, m.sent_at, m.archived_at, m.message_id, "
           "m.id AS mid, m.kind AS mail_kind, m.chat_id, m.chat_day, m.n_messages, m.result AS mail_result, "
           "a.address AS account_address, a.name AS account_name, c.network AS chat_network, "
           "c.account AS chat_account, c.name AS chat_name FROM incoming i LEFT JOIN mails m ON m.id=i.mail_id "
           "LEFT JOIN accounts a ON a.id=m.account_id LEFT JOIN chats c ON c.id=m.chat_id")


def get(con: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    """One proposal with its mail or chat-day, account and chat."""
    return con.execute(f"{ROW_SQL} WHERE i.id=?", (item_id,)).fetchone()


def _waiting(con: sqlite3.Connection, item_id: int, kinds: tuple[str, ...] | None = None) -> sqlite3.Row:
    it = get(con, item_id)
    if it is None:
        raise NotAdded(f"There is no proposal #{item_id}.")
    if it["status"] != "new":
        raise NotAdded("This proposal was already handled.")
    if kinds and it["kind"] not in kinds:
        raise NotAdded("That choice is for a change to an existing appointment: Apply or Dismiss."
                       if it["kind"] == "change" else "Dismiss is only for a change to an existing appointment.")
    return it


def _writes_after(con: sqlite3.Connection, last_id: int) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM writes WHERE id>? AND result='ok' ORDER BY id", (last_id,)).fetchall()


def _last_write(con: sqlite3.Connection) -> int:
    return con.execute("SELECT COALESCE(MAX(id), 0) FROM writes").fetchone()[0]


def _recipe(settings: Settings, writes: list[sqlite3.Row]) -> dict:
    """What a choice wrote, from the write log: files created (to remove) and files changed (to restore)."""
    created: dict[str, dict] = {}
    changed: dict[str, dict] = {}
    for w in writes:
        path = w["path"]
        if w["version_path"] is None and path not in changed:
            created.setdefault(path, {"path": path})
        elif w["version_path"] is not None and path not in created:
            changed.setdefault(path, {"path": path, "version": w["version_path"]})   # the first: before the choice
    for entry in [*created.values(), *changed.values()]:
        entry["hash"] = sha256((settings.tasknotes_dir / entry["path"]).read_bytes())
    return {"created": list(created.values()), "changed": list(changed.values())}


# ---------- Add ----------

def add(settings: Settings, item_id: int, *, by: str, kind: str | None = None, title: str | None = None,
        day: str | None = None, start: str | None = None, end: str | None = None, tz: str | None = None,
        location: str | None = None, tags: str | None = None, projects: str | list[str] | None = None,
        people: str | list[str] | None = None, body: str | None = None) -> str:
    """Write one proposal to TaskNotes. A field left as None keeps the proposal's value ("" clears it). Times are
    in `tz` and converted to the default zone; people (M7) are the proposal's person notes unless given; body is the
    note text (only my own words: what I typed to the bot, a caption, or what I write in Incoming). Returns the
    file's path inside TaskNotes/."""
    _who(by)
    con = connect(settings.db_path)
    try:
        it = _waiting(con, item_id, ("event", "task"))
        kind = kind if kind is not None else it["kind"]
        title = title if title is not None else it["title"]
        day = day if day is not None else (it["date"] or "")
        start = start if start is not None else (it["start_time"] or "")
        end = end if end is not None else (it["end_time"] or "")
        tz = tz if tz is not None else (it["timezone"] or "")
        location = location if location is not None else (it["location"] or "")
        tags = tags if tags is not None else (it["tag"] or "")
        body = clean_body(body if body is not None else it["body"]) or None
        if kind not in ("event", "task"):
            raise NotAdded("Choose event or task.")
        try:
            d = date.fromisoformat(day) if day else None
        except ValueError:
            raise NotAdded("The date isn't valid (use YYYY-MM-DD).") from None
        s, e = parse_time(start), parse_time(end)
        if (start and not s) or (end and not e):
            raise NotAdded("A time isn't valid (use HH:MM).")
        if kind == "event" and not d:
            raise NotAdded("An event needs a date.")
        zone = _zone(tz, settings)
        st = et = None
        if d:
            d0 = d
            d, st = to_default(d0, time.fromisoformat(s) if s else None, zone, settings)
            _, et = to_default(d0, time.fromisoformat(e) if e else None, zone, settings)
        cid = f"c-{item_id:06d}"
        extra = {"created_by": created_by(by), "cerberus_id": quote(cid), "source": quote(source_of(it))}
        if it["mid"] and it["mail_kind"] == "file":        # M6: a photo or PDF I sent to the bot
            extra["received"] = datetime.fromisoformat(it["sent_at"]).astimezone(settings.tz).strftime("%Y-%m-%dT%H:%M")
            if settings.cerberus_public_url:
                extra["cerberus_link"] = quote(f"{settings.cerberus_public_url}/mail/{it['mid']}")
        elif it["mid"] and it["mail_kind"] == "chat":
            extra.update({
                "from": quote(plain(it["chat_name"] or it["subject"], 160)),
                "received": datetime.fromisoformat(it["sent_at"]).astimezone(settings.tz).strftime("%Y-%m-%dT%H:%M"),
            })
            if settings.message_archiver_public_url:
                extra["chat_link"] = quote(f"{settings.message_archiver_public_url}/chat/{it['chat_id']}")
        elif it["mid"]:
            sender = f"{it['from_name']} <{it['from_addr']}>" if it["from_name"] else (it["from_addr"] or "")
            received = it["archived_at"] or it["sent_at"]
            extra.update({
                "from": quote(plain(sender, 160) or (it["from_addr"] or "")),
                "to": quote(it["account_address"] or ""),
                "subject": quote(plain(it["subject"], 200)),
                "received": datetime.fromisoformat(received).astimezone(settings.tz).strftime("%Y-%m-%dT%H:%M"),
                "message_id": quote(it["message_id"] or ""),
            })
            if settings.mail_archiver_public_url:
                extra["mail_link"] = quote(f"{settings.mail_archiver_public_url}/Emails/Details/{it['mid']}")
            if settings.cerberus_public_url:
                extra["cerberus_link"] = quote(f"{settings.cerberus_public_url}/mail/{it['mid']}")
        rec = it["recurrence"]
        if rec and d:
            rec = "DTSTART:" + d.strftime("%Y%m%d") + ";" + rec.split(";", 1)[1]
        names = parse_projects(", ".join(projects) if isinstance(projects, list) else projects)
        who = people_of(it) if people is None else parse_people(", ".join(people) if isinstance(people, list)
                                                                 else people)
        item = NewItem(kind=kind, title=title or it["title"], day=d, start=st, end=et,
                       tags=[t for t in tags.replace(",", " ").split() if t], projects=names, people=who,
                       location=plain(location, 120) or None, recurrence=rec if kind == "event" else None,
                       extra=extra, body=body)
        try:
            with write_lock(settings.lock_path, timeout=LOCK_S):
                _waiting(con, item_id)                      # again, now that no one else can write
                last = _last_write(con)
                rel = create_task(settings, con, item, datetime.now(settings.tz), action="add")
                undo = _recipe(settings, _writes_after(con, last))
                con.execute("UPDATE incoming SET status='added', task_path=?, cerberus_id=?, decided_at=?, "
                            "decided_by=?, undo=?, kind=?, title=?, date=?, start_time=?, end_time=?, timezone=?, "
                            "location=?, tag=?, body=? WHERE id=? AND status='new'",
                            (rel, cid, _now(), by, json.dumps(undo), kind, item.title, day or None, s, e, zone.key,
                             item.location, tags, body, item_id))
                con.commit()
        except (ValueError, LockTimeout) as ex:
            raise NotAdded(f"Not added: {ex}") from None
        return rel
    finally:
        con.close()


# ---------- Reject, Already, Dismiss ----------

def _set(settings: Settings, item_id: int, by: str, status: str, reason: str, kinds: tuple[str, ...]) -> None:
    _who(by)
    con = connect(settings.db_path)
    try:
        _waiting(con, item_id, kinds)
        n = con.execute("UPDATE incoming SET status=?, reason=?, decided_at=?, decided_by=? WHERE id=? "
                        "AND status='new'", (status, reason, _now(), by, item_id)).rowcount
        con.commit()
        if not n:
            raise NotAdded("This proposal was already handled.")
    finally:
        con.close()


REJECT_REASON = {"web": "rejected by me", "bot": "cancelled in the chat", "llm": "rejected by the LLM"}


def reject(settings: Settings, item_id: int, *, by: str, reason: str | None = None) -> None:
    _set(settings, item_id, by, "rejected", reason or REJECT_REASON[_who(by)], ("event", "task"))


def already(settings: Settings, item_id: int, *, by: str) -> None:
    _set(settings, item_id, by, "already", "already in my calendar", ("event", "task"))


def dismiss(settings: Settings, item_id: int, *, by: str) -> None:
    _set(settings, item_id, by, "dismissed", "dismissed", ("change",))


# ---------- Apply ----------

def _entry_day(t, near: date | None) -> date | None:
    """An entry's date: a one-off's scheduled/due day; a repeat's occurrence nearest to `near`."""
    if t.recurrence:
        if near is None:
            return None
        try:
            days = recurrence.occurrences(t, near - timedelta(days=APPLY_DAYS), near + timedelta(days=APPLY_DAYS))
        except recurrence.RuleError:
            return None
        return min(days, key=lambda d: abs((d - near).days)) if days else None
    when = t.scheduled if t.scheduled is not None else t.due
    return day_of(when) if when is not None else None


def apply_candidates(settings: Settings, con: sqlite3.Connection, it: sqlite3.Row, tasks) -> list[dict]:
    """Which TaskNotes entries a change may belong to: first those added from the same conversation (mail thread
    or chat), then entries with a similar title near the date. At most 6."""
    from ..pipeline.extract_batch import title_score
    near = date.fromisoformat(it["date"]) if it["date"] else None
    by_rel = {t.rel: t for t in tasks}
    out, seen = [], set()
    thread = con.execute("SELECT thread_key FROM mails WHERE id=?", (it["mail_id"],)).fetchone() if it["mail_id"] else None
    if thread and thread[0]:
        for r in con.execute("SELECT DISTINCT i.task_path FROM incoming i JOIN mails m ON m.id=i.mail_id "
                             "WHERE m.thread_key=? AND i.status IN ('added', 'applied') AND i.task_path IS NOT NULL",
                             (thread[0],)):
            t = by_rel.get(r[0])
            if t is not None and t.rel not in seen:
                seen.add(t.rel)
                out.append({"task": t, "why": "added from this conversation", "day": _entry_day(t, near)})
    scored = []
    for t in tasks:
        if t.rel in seen or t.archived:
            continue
        d = _entry_day(t, near)
        if near is None or d is None or abs((d - near).days) > APPLY_DAYS:
            continue
        score = title_score(t.title, it["title"])
        if score > 0 or d == near:
            scored.append((-(score * 2 + (1 - abs((d - near).days) / APPLY_DAYS)), t, d, score))
    for _, t, d, score in sorted(scored, key=lambda x: x[0])[: 6 - len(out)]:
        out.append({"task": t, "why": "similar title" if score >= 0.3 else "near the date", "day": d})
    return out


def _day(value: str | None, what: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise NotAdded(f"The {what} isn't valid (use YYYY-MM-DD).") from None


def apply(settings: Settings, item_id: int, *, by: str, target: str, action: str = "change",
          occurrence: str | None = None, day: str | None = None, start: str | None = None, end: str | None = None,
          location: str | None = None, expected_hash: str | None = None) -> tuple[str, str]:
    """Apply a change proposal to the entry `target` (its id): "change" moves it (a repeat: only the date
    `occurrence`), "cancel" cancels it. Blank start/end/location keep the entry's. `expected_hash`: the entry as the
    page showed it. Returns (the entry's path, what was done)."""
    _who(by)
    if action not in ("change", "cancel"):
        raise NotAdded("The action is change or cancel.")
    if not target:
        raise NotAdded("Choose the entry this change belongs to.")
    d, occ = _day(day, "date"), _day(occurrence, "date of the series")
    st, en = parse_time(start or ""), parse_time(end or "")
    if (start and not st) or (end and not en):
        raise NotAdded("A time isn't valid (use HH:MM).")
    place = (location or "").strip() or None          # blank = keep the entry's place
    con = connect(settings.db_path)
    try:
        _waiting(con, item_id, ("change",))
        try:
            with write_lock(settings.lock_path, timeout=LOCK_S):
                _waiting(con, item_id, ("change",))
                task = read_tasks(settings).by_id().get(target)
                if task is None:
                    raise NotAdded("That entry isn't there any more (renamed or moved?).")
                if expected_hash is not None and expected_hash != task.file_hash:
                    raise NotAdded("The entry changed in the meantime (Obsidian or sync). Look at it again.")
                last = _last_write(con)
                done = apply_change(settings, con, task, datetime.now(settings.tz), action=action, occurrence=occ,
                                    day=d, start=time.fromisoformat(st) if st else None,
                                    end=time.fromisoformat(en) if en else None, location=place,
                                    created_by=created_by(by))
                undo = _recipe(settings, _writes_after(con, last))
                con.execute("UPDATE incoming SET status='applied', target_path=?, task_path=?, reason=?, "
                            "decided_at=?, decided_by=?, undo=? WHERE id=? AND status='new'",
                            (task.rel, task.rel, f"applied to {task.rel}: {done}", _now(), by, json.dumps(undo),
                             item_id))
                con.commit()
        except Conflict:
            raise NotAdded("The entry changed in the meantime (Obsidian or sync). Look at it again.") from None
        except (ValueError, LockTimeout) as e:
            raise NotAdded(f"Not applied: {e}") from None
        return task.rel, done
    finally:
        con.close()


# ---------- Undo ----------

def undo(settings: Settings, item_id: int, *, by: str) -> str:
    """Take a choice back; the proposal waits again. Added/applied: the files are removed or restored, but only
    if nobody changed them since (a copy of each is kept). Returns what was done, in words."""
    _who(by)
    con = connect(settings.db_path)
    try:
        it = get(con, item_id)
        if it is None:
            raise NotAdded(f"There is no proposal #{item_id}.")
        if it["status"] in UNDOABLE:
            con.execute("UPDATE incoming SET status='new', reason=NULL, decided_at=NULL, decided_by=NULL, "
                        "replaced_by=NULL, undone_by=?, undone_at=? WHERE id=? AND status=?",
                        (by, _now(), item_id, it["status"]))
            con.commit()
            return "Back in the list."
        if it["status"] not in REVERSIBLE:
            raise NotAdded("Nothing to undo: this proposal is waiting.")
        if not it["undo"]:
            raise NotAdded("This was done before Undo existed: change the entry back by hand "
                           "(its details have Delete).")
        recipe = json.loads(it["undo"])
        now = datetime.now(settings.tz)
        try:
            with write_lock(settings.lock_path, timeout=LOCK_S):
                if get(con, item_id)["status"] != it["status"]:
                    raise NotAdded("This proposal was just changed by someone else. Look at it again.")
                for f in recipe["created"] + recipe["changed"]:
                    path = settings.tasknotes_dir / f["path"]
                    if not path.exists():
                        if f in recipe["changed"]:
                            raise NotAdded(f"{f['path']} isn't there any more: change it back by hand.")
                        continue                                  # an added entry I already deleted
                    if sha256(path.read_bytes()) != f["hash"]:
                        raise NotAdded(f"{f['path']} was changed since (Obsidian, sync or another choice): "
                                       "undo it by hand.")
                done = []
                for f in recipe["created"]:
                    path = settings.tasknotes_dir / f["path"]
                    if path.exists():
                        kept = keep_version(settings, f["path"], path.read_bytes(), now)
                        path.unlink()
                        log_write(con, now, f["path"], "undo-add", {"by": by, "kept": str(kept.relative_to(settings.data_dir))},
                                  str(kept.relative_to(settings.data_dir)), "ok")
                        done.append(f"removed {f['path']}")
                for f in recipe["changed"]:
                    path = settings.tasknotes_dir / f["path"]
                    before = (settings.data_dir / f["version"]).read_bytes()
                    kept = keep_version(settings, f["path"], path.read_bytes(), now)
                    atomic_write(path, before)
                    log_write(con, now, f["path"], "undo-apply", {"by": by, "restored": f["version"]},
                              str(kept.relative_to(settings.data_dir)), "ok")
                    done.append(f"restored {f['path']}")
                con.execute("UPDATE incoming SET status='new', reason=NULL, decided_at=NULL, decided_by=NULL, "
                            "task_path=NULL, target_path=NULL, cerberus_id=NULL, undo=NULL, undone_by=?, "
                            "undone_at=? WHERE id=? AND status=?", (by, _now(), item_id, it["status"]))
                con.commit()
        except (OSError, LockTimeout) as e:
            raise NotAdded(f"Not undone: {e}") from None
        return "Undone: " + ("; ".join(done) or "nothing was left to remove") + ". The proposal waits again."
    finally:
        con.close()


# ---------- Release ----------

def release(settings: Settings, mail_id: int, *, by: str) -> None:
    """A held-back mail or chat-day goes to field-filling after all (at the worker's next run)."""
    _who(by)
    con = connect(settings.db_path)
    try:
        m = con.execute("SELECT status, result, released FROM mails WHERE id=?", (mail_id,)).fetchone()
        if m is None:
            raise NotAdded(f"There is no mail or chat-day {mail_id}.")
        if m["status"] != "decided":
            raise NotAdded("The model hasn't read it yet; it waits for the next batch.")
        if m["result"] == "passed":
            raise NotAdded("It wasn't held back: it passed and was read already.")
        if by == "llm" and m["result"] not in LLM_MAY_RELEASE:
            raise NotAdded(f"An LLM may release only mails the filter set aside or found nothing in; this one is "
                           f"{m['result']}. Ask the user to look at it in the web page.")
        con.execute("UPDATE mails SET released=1, released_by=?, released_at=?, extracted_at=NULL, "
                    "extract_result=NULL WHERE id=? AND status='decided'", (by, _now(), mail_id))
        # M6: a photo or PDF I sent: its job runs again right away (the bot then shows the proposals)
        con.execute("UPDATE jobs SET status='waiting', note=NULL, result=NULL, done_at=NULL, notified=0 "
                    "WHERE mail_id=? AND kind='file'", (mail_id,))
        con.commit()
    finally:
        con.close()


# ---------- What an LLM did (the morning message) ----------

LLM_WORDS = [("added", "added"), ("applied", "applied"), ("rejected", "rejected"), ("already", "marked already"),
             ("dismissed", "dismissed")]


def llm_summary(con: sqlite3.Connection, since: str | None) -> str | None:
    """One line on the LLM's choices since `since` (UTC ISO), or None if it made none."""
    since = since or "0000"
    counts = dict(con.execute("SELECT status, COUNT(*) FROM incoming WHERE decided_by='llm' AND decided_at>? "
                              "GROUP BY status", (since,)).fetchall())
    undone = con.execute("SELECT COUNT(*) FROM incoming WHERE undone_by='llm' AND undone_at>?", (since,)).fetchone()[0]
    released = con.execute("SELECT COUNT(*) FROM mails WHERE released_by='llm' AND released_at>?", (since,)).fetchone()[0]
    parts = [f"{word} {counts[s]}" for s, word in LLM_WORDS if counts.get(s)]
    if undone:
        parts.append(f"undid {undone}")
    if released:
        parts.append(f"released {released}")
    return f"The LLM since the last morning message: {', '.join(parts)} (see Incoming → All)." if parts else None
