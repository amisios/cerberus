"""What I type to the bot (M4) becomes a job in the database.

The web part creates the job (asked by the bot, which has no database), the worker runs the model on it, and
the result becomes proposals in Incoming (source 'telegram'), which the bot shows with Add · Edit · Cancel.
Nothing is written to TaskNotes until Add.

What I type is already decided (no filter): if the model finds nothing in it, a placeholder task (no date) goes to
Incoming for me to fill in. My own words (not a forwarded text) are kept as the proposal's note text (`body`), which
Add writes below the entry's fields.

The model: the same one as for mail (EXTRACT_MODEL), under the same rule: it only starts when no other model
is loaded. If Cerberus loaded it for a chat, it stays CHAT_MODEL_LINGER_MIN minutes (the next note is quick),
then it is unloaded. A model I loaded myself is never unloaded.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..config import Settings
from ..db import get_meta, set_meta, utc_iso
from ..llm.extract import CHAT_SYSTEM, SCHEMA, chat_prompt
from ..llm.router import LLMError, Router
from .items import HASHTAG, NOTHING_FOUND, placeholder, plain, validate_item

MAX_TEXT = 2000
FORWARD_WARNING = "From a forwarded message (someone else's text): check every field."
FOUND_NOTE = "(A proposal Cerberus found in a mail or chat. The writer corrects it below.)"


def tags_of(text: str) -> list[str]:
    seen: list[str] = []
    for t in HASHTAG.findall(text or ""):
        if t.lower() not in (x.lower() for x in seen):
            seen.append(t)
    return seen


def create_job(con: sqlite3.Connection, text: str, *, forwarded: bool = False, sent_at: datetime | None = None,
               corrects: int | None = None) -> int:
    """A typed note (or a correction of proposal `corrects`) waiting for the worker."""
    text = (text or "").strip()[:MAX_TEXT]
    if not text:
        raise ValueError("empty text")
    now = datetime.now(timezone.utc)
    data = {"text": text, "forwarded": bool(forwarded), "sent_at": utc_iso(sent_at or now),
            "tags": tags_of(text), "corrects": corrects}
    cur = con.execute("INSERT INTO jobs(kind, input, status, created_at) VALUES ('chat', ?, 'waiting', ?)",
                      (json.dumps(data, ensure_ascii=False), utc_iso(now)))
    con.commit()
    return cur.lastrowid


@dataclass
class ChatReport:
    done: int = 0
    proposals: int = 0
    blocked: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    unloaded: bool = False

    def line(self) -> str:
        if self.blocked:
            return f"chat jobs wait: other model(s) loaded: {', '.join(self.blocked)}"
        s = f"chat: {self.done} notes → {self.proposals} proposals"
        if self.errors:
            s += f"; errors {len(self.errors)}"
        return s


def waiting_jobs(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM jobs WHERE kind='chat' AND status='waiting' ORDER BY id").fetchall()


def _store(con: sqlite3.Connection, settings: Settings, job_id: int, items: list[dict], tags: list[str],
           warning: str | None, model: str, corrected: sqlite3.Row | None = None, body: str | None = None) -> list[int]:
    """corrected: the proposal a correction replaces. One that came from a mail or chat keeps its link to it (so Add
    still writes sender, subject and link), its tag and warning; any corrected one keeps its time zone unless the
    correction names another (a flight in Athens time stays in Athens time), its people (M7) and its note text."""
    now = utc_iso(datetime.now(timezone.utc))
    found = corrected is not None and corrected["mail_id"] is not None and corrected["source"] != "telegram"
    mail_id, source = (corrected["mail_id"], corrected["source"]) if found else (None, "telegram")
    if found:
        tags = list(dict.fromkeys([*(corrected["tag"] or "").split(), *tags]))
        warning = corrected["warning"] or warning
    zone = (corrected["timezone"] if corrected is not None else None) or settings.tz_default
    people = corrected["people"] if corrected is not None else None        # M7: who it is with stays
    if corrected is not None:
        body = corrected["body"]                                           # my words stay with it
    ids = []
    for it in items:
        it = {**it, "title": it["title"][:1].upper() + it["title"][1:]}     # "dentist" → "Dentist"
        cur = con.execute("INSERT INTO incoming(mail_id, job_id, source, kind, title, date, start_time, end_time,"
                          " location, timezone, recurrence, tag, warning, status, model, raw, created_at, people,"
                          " body) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?,'new',?,?,?,?,?)",
                          (mail_id, job_id, source, it["kind"], it["title"], it["date"], it["start_time"],
                           it["end_time"], it.get("location"), it.get("timezone") or zone,
                           " ".join(tags) or None, warning, model, json.dumps(it, ensure_ascii=False), now, people,
                           body))
        ids.append(cur.lastrowid)
    return ids


def _finish(con: sqlite3.Connection, job_id: int, status: str, result: dict, note: str | None = None) -> None:
    con.execute("UPDATE jobs SET status=?, result=?, note=?, done_at=? WHERE id=?",
                (status, json.dumps(result), note, utc_iso(datetime.now(timezone.utc)), job_id))
    con.commit()


def run_chat_jobs(settings: Settings, con: sqlite3.Connection, router: Router, now: datetime) -> ChatReport:
    rep = ChatReport()
    jobs = waiting_jobs(con)
    if not jobs:
        rep.unloaded = linger_unload(settings, con, router, now)
        return rep
    model = settings.extract_model
    rep.blocked = router.blockers(model)
    if rep.blocked:
        note = "the model server is busy (another model is loaded)"
        con.executemany("UPDATE jobs SET note=? WHERE id=?", [(note, j["id"]) for j in jobs])
        con.commit()
        return rep
    if not router.is_loaded(model):
        set_meta(con, "chat_model_loaded", utc_iso(now))      # Cerberus loads it → Cerberus unloads it later
    for job in jobs:
        data = json.loads(job["input"])
        sent = datetime.fromisoformat(data["sent_at"])
        previous, original, tags = None, data["text"], list(data.get("tags") or [])
        old = None
        if data.get("corrects"):
            old = con.execute("SELECT i.*, j.input AS job_input FROM incoming i LEFT JOIN jobs j ON j.id=i.job_id "
                              "WHERE i.id=?", (data["corrects"],)).fetchone()
            if old is not None and old["status"] != "new":
                # handled meanwhile (on the web page, by the LLM): a correction would make a second proposal
                _finish(con, job["id"], "handled", {"items": []}, note=f"already {old['status']}")
                rep.done += 1
                continue
            if old is not None:
                previous = json.loads(old["raw"] or "{}")
                previous["type"] = old["kind"]
                if old["job_input"]:
                    first = json.loads(old["job_input"])
                    original, sent = first["text"], datetime.fromisoformat(first["sent_at"])
                    tags = list(dict.fromkeys([*(first.get("tags") or []), *tags]))
                elif old["mail_id"] is not None:
                    # found in a mail or chat (going through Incoming in the bot): the model gets its fields and my
                    # correction, never the message text
                    original = FOUND_NOTE
        prompt = chat_prompt(original, sent, settings, forwarded=data.get("forwarded", False), previous=previous,
                             correction=data["text"] if previous is not None else None)
        try:
            out = router.chat_json(model, CHAT_SYSTEM, prompt, SCHEMA)
        except LLMError as e:
            rep.errors.append(f"job {job['id']}: {e}")
            _finish(con, job["id"], "failed", {"items": []}, note=f"the model failed: {plain(str(e), 120)}")
            continue
        ref = sent.astimezone(settings.tz).date()
        items = [v for v in (validate_item(x, ref) for x in (out.get("items") or [])[:5]) if v]
        warnings = [FORWARD_WARNING] if data.get("forwarded") else []
        if not items and not data.get("corrects"):
            # I sent it on purpose: it goes to Incoming anyway, for me to fill in (a correction that finds nothing
            # leaves the proposal as it was)
            items = [placeholder(data["text"], "Note sent to the Telegram bot")]
            warnings.append(NOTHING_FOUND)
        body = None if data.get("forwarded") else data["text"]
        ids = _store(con, settings, job["id"], items, tags, " ".join(warnings) or None, model, corrected=old,
                     body=body)
        if old is not None and ids and old["status"] == "new":
            con.execute("UPDATE incoming SET status='replaced', replaced_by=?, reason=?, decided_at=? WHERE id=?",
                        (ids[0], "corrected in the chat", utc_iso(datetime.now(timezone.utc)), old["id"]))
        _finish(con, job["id"], "done", {"items": ids})
        rep.done += 1
        rep.proposals += len(ids)
    if get_meta(con, "chat_model_loaded"):
        set_meta(con, "chat_model_loaded", utc_iso(datetime.now(timezone.utc)))   # last use
    return rep


def linger_unload(settings: Settings, con: sqlite3.Connection, router: Router, now: datetime) -> bool:
    """Unload the model Cerberus loaded for a chat, once nobody typed for CHAT_MODEL_LINGER_MIN."""
    since = get_meta(con, "chat_model_loaded")
    if not since:
        return False
    if now - datetime.fromisoformat(since) < timedelta(minutes=settings.chat_model_linger_min):
        return False
    set_meta(con, "chat_model_loaded", "")
    try:
        router.unload(settings.extract_model)
    except LLMError:
        return False
    return True


def proposal(row: sqlite3.Row) -> dict:
    """What the bot may show of a proposal: only these checked fields (decided_by: web | bot | llm | None)."""
    return {k: row[k] for k in ("id", "kind", "title", "date", "start_time", "end_time", "location", "timezone",
                                "tag", "warning", "status", "decided_by")}
