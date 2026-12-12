"""The bot's logic: only my account, commands answered from TaskNotes, typed notes and files → proposals that wait in
Incoming (shown without buttons since 7 Dec: I decide on the web page or with /incoming; a reply corrects one), and
going through Incoming one proposal at a time (/incoming, or the morning message's button). When a proposal it
showed is decided elsewhere, its message says so (checked every minute). Older messages may still have Add · Edit ·
Cancel; on a proposal handled meanwhile they say so instead of acting.

It holds no data of its own: notes go to the web part as jobs, the worker runs the model, and the bot asks for
finished jobs (so nothing is lost if the bot restarts). In memory only: which chat message belongs to which job
or proposal, and whether I'm asked for a correction.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from ..config import Settings
from .api import ApiError, CerberusApi
from .telegram import Telegram, TelegramError
from .texts import (CORRECTION_EMPTY, EDIT_HELP, FILE_EMPTY, FILE_HELD, FILE_NOTHING, HELP, NOT_CORRECTED, NOT_FILE,
                    NOT_TEXT, NOTHING, READ_ANYWAY, READING_FILE, REVIEW_DONE, TOO_LARGE, buttons, handled_text,
                    incoming_text, proposal_text, review_buttons, review_text, state_line, when_text)

log = logging.getLogger("cerberus.bot")
COMMANDS = [("today", "today's events and tasks"), ("tomorrow", "tomorrow"), ("week", "the next 7 days"),
            ("incoming", "go through Incoming: Add, Reject, Edit…"), ("morning", "the morning message: on or off"),
            ("help", "what I understand")]
BUSY_AFTER = timedelta(seconds=15)     # no result by then → say why it waits
WORKER_DEAD = timedelta(minutes=3)
MORNING_EVERY = timedelta(seconds=60)
SHOWN_KEEP = 300
REFRESH_EVERY = timedelta(seconds=60)   # how often the bot looks what became of the proposals it showed
ALBUM_WAIT = timedelta(seconds=3)       # an album arrives as several messages: wait this long after the last one
FILE_TYPES = ("application/pdf", "image/jpeg", "image/png", "image/webp")
FILE_EXTS = (".pdf", ".jpg", ".jpeg", ".png", ".webp")


class Bot:
    def __init__(self, settings: Settings, tg: Telegram, api: CerberusApi, clock=None):
        self.s, self.tg, self.api = settings, tg, api
        self.owner = settings.telegram_user_id
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.pending: dict[int, dict] = {}     # job → {"reply_to", "status_msg", "since", "told"}
        self.shown: dict[int, int] = {}        # chat message → proposal (a reply to it is a correction)
        self.state: dict[int, str] = {}        # proposal → its status as its message shows it
        self.next_refresh = datetime.min.replace(tzinfo=timezone.utc)
        self.awaiting: dict | None = None      # {"id": proposal, "msg": message} after Edit
        self.ignored: set = set()
        self.albums: dict[str, dict] = {}      # media_group_id → the photos collected so far (M6)
        self.next_morning = datetime.min.replace(tzinfo=timezone.utc)
        self.review: dict | None = None        # going through Incoming: {"msg", "later", "current", "editing"}

    # ---------- plumbing ----------

    def mine(self, user: dict, chat: dict) -> bool:
        return bool(self.owner) and user.get("id") == self.owner and chat.get("type") == "private" \
            and chat.get("id") == self.owner

    def say(self, text: str, btns=None, reply_to: int | None = None) -> int:
        return self.tg.send(self.owner, text, btns, reply_to)

    def handle(self, update: dict) -> None:
        if "message" in update:
            self.on_message(update["message"])
        elif "callback_query" in update:
            self.on_button(update["callback_query"])

    # ---------- what I send ----------

    def on_message(self, m: dict) -> None:
        user, chat = m.get("from") or {}, m.get("chat") or {}
        if not self.mine(user, chat):
            if user.get("id") not in self.ignored:
                log.warning("ignored a message from Telegram user %s (not TELEGRAM_USER_ID)", user.get("id"))
                self.ignored.add(user.get("id"))
            return
        text = (m.get("text") or "").strip()
        if not text:
            if m.get("photo") or m.get("document"):
                self.on_file(m)
            else:
                self.say(NOT_TEXT, reply_to=m.get("message_id"))
            return
        if text.startswith("/"):
            self.command(text)
            return
        forwarded = any(k in m for k in ("forward_origin", "forward_from", "forward_sender_name", "forward_date"))
        sent = datetime.fromtimestamp(m.get("date") or self.clock().timestamp(), timezone.utc)
        reply = (m.get("reply_to_message") or {}).get("message_id")
        corrects = self.shown.get(reply) if reply in self.shown else (self.awaiting or {}).get("id")
        r = self.api.chat(text, forwarded=forwarded, sent_at=sent, corrects=corrects)
        self.awaiting = None
        if not r.get("job"):
            self.refused(r.get("proposal") or {}, m.get("message_id"))
            return
        job = r["job"]
        status = self.say("Correcting…" if corrects else "Reading it…", reply_to=m.get("message_id"))
        self.pending[job] = {"reply_to": m.get("message_id"), "status_msg": status, "since": self.clock(),
                             "told": False}

    # ---------- photos and PDFs (M6) ----------

    def on_file(self, m: dict) -> None:
        limit = self.s.read_max_file_mb * 1_000_000
        doc = m.get("document")
        if doc:
            name, mime = doc.get("file_name") or "file", (doc.get("mime_type") or "").lower()
            if mime not in FILE_TYPES and not name.lower().endswith(FILE_EXTS):
                self.say(NOT_FILE, reply_to=m.get("message_id"))
                return
            file_id, size = doc["file_id"], doc.get("file_size") or 0
        else:
            best = max(m["photo"], key=lambda p: (p.get("file_size") or 0, p.get("width", 0) * p.get("height", 0)))
            name, file_id, size = "photo.jpg", best["file_id"], best.get("file_size") or 0
        if size > limit:
            self.say(TOO_LARGE.format(mb=self.s.read_max_file_mb), reply_to=m.get("message_id"))
            return
        part = {"file_id": file_id, "name": name}
        forwarded = any(k in m for k in ("forward_origin", "forward_from", "forward_sender_name", "forward_date"))
        sent = datetime.fromtimestamp(m.get("date") or self.clock().timestamp(), timezone.utc)
        caption = (m.get("caption") or "").strip()
        group = m.get("media_group_id")
        if group:
            alb = self.albums.setdefault(group, {"parts": [], "caption": "", "forwarded": forwarded, "sent": sent,
                                                 "reply_to": m.get("message_id")})
            alb["parts"].append(part)
            alb["caption"] = alb["caption"] or caption
            alb["last"] = self.clock()
            return
        self.submit([part], caption, forwarded, sent, m.get("message_id"))

    def flush_albums(self, force: bool = False) -> None:
        for group, alb in list(self.albums.items()):
            if force or self.clock() - alb["last"] >= ALBUM_WAIT:
                del self.albums[group]
                self.submit(alb["parts"][:self.s.read_max_pages], alb["caption"], alb["forwarded"], alb["sent"],
                            alb["reply_to"])

    def submit(self, parts: list[dict], caption: str, forwarded: bool, sent: datetime, reply_to: int | None) -> None:
        status = self.say(READING_FILE, reply_to=reply_to)
        try:
            files = [(p["name"], self.tg.download(p["file_id"], self.s.read_max_file_mb * 1_000_000)) for p in parts]
        except TelegramError as e:
            log.warning("download: %s", e)
            self.tg.edit(self.owner, status, "Sorry, I couldn't download it from Telegram. Try again in a moment.")
            return
        try:
            job = self.api.upload(files, caption=caption, forwarded=forwarded, sent_at=sent)
        except ApiError as e:
            if e.reason:
                self.tg.edit(self.owner, status, f"I can't read that: {e.reason}.")
                return
            raise
        self.pending[job] = {"reply_to": reply_to, "status_msg": status, "since": self.clock(), "told": False}

    def command(self, text: str) -> None:
        cmd, _, arg = text[1:].partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd in ("today", "tomorrow", "week"):
            self.say(self.api.agenda(cmd))
        elif cmd == "incoming":
            self.review_start()
        elif cmd == "morning":
            word = arg.strip().lower()
            if word not in ("on", "off"):
                self.say("Write /morning on or /morning off.")
                return
            r = self.api.morning(word == "on")
            self.say(f"Morning message at {r['at']}: on." if r["on"] else "Morning message: off.")
        elif cmd in ("start", "help"):
            self.say(HELP)
        else:
            self.say("I don't know that command.\n\n" + HELP)

    # ---------- the buttons ----------

    def on_button(self, q: dict) -> None:
        msg = q.get("message") or {}
        if not self.mine(q.get("from") or {}, msg.get("chat") or {}):
            return
        action, _, pid = (q.get("data") or "").partition(":")
        if not pid.isdigit():
            self.tg.answer(q["id"])
            return
        pid, mid, old = int(pid), msg.get("message_id"), msg.get("text") or ""
        if action.startswith("i") and len(action) == 2:
            self.on_review(q, action, pid, mid)
            return
        if action == "r":                       # M6: read a held-back file anyway (pid is the job)
            r = self.api.release_file(pid)
            if r.get("ok"):
                self.tg.edit(self.owner, mid, f"{old}\n\n📖 Reading it anyway…")
                self.pending[pid] = {"reply_to": None, "status_msg": None, "since": self.clock(), "told": False}
                self.tg.answer(q["id"], "Reading it anyway")
            else:
                self.tg.edit(self.owner, mid, f"{old}\n\n{r.get('error')}")
                self.tg.answer(q["id"], r.get("error"))
            return
        if action == "a":
            r = self.api.add(pid)
            p = r.get("proposal") or {}
            if r.get("ok"):
                self.tg.edit(self.owner, mid, "✅ Added to TaskNotes\n" + proposal_text(p, self.s.tz_default))
                self.state[pid] = "added"
                self.tg.answer(q["id"], "Added")
            elif p.get("status") not in (None, "new"):            # handled meanwhile (web page, LLM, …)
                self._handled(mid, p)
                self.tg.answer(q["id"], "Already handled")
            else:
                self.tg.edit(self.owner, mid, f"{old}\n\n{r.get('error')}", buttons(p) if p else None)
                self.tg.answer(q["id"], r.get("error"))
        elif action == "c":
            r = self.api.cancel(pid)
            p = r.get("proposal") or {}
            if r.get("ok"):
                self.tg.edit(self.owner, mid, "✖ Not added\n" + proposal_text(p, self.s.tz_default))
                self.state[pid] = "rejected"
                self.tg.answer(q["id"])
            else:                                                 # handled meanwhile: say what became of it
                self._handled(mid, p)
                self.tg.answer(q["id"], "Already handled")
        elif action == "e":
            p = next(iter(self.api.states([pid])), {})
            if p.get("status") not in (None, "new"):
                self._handled(mid, p)
                self.tg.answer(q["id"], "Already handled")
                return
            self.awaiting = {"id": pid, "msg": mid}
            # the buttons stay: if the correction finds nothing, the original can still be added
            self.tg.edit(self.owner, mid, f"{old}\n\n✏️ waiting for your correction",
                         [[("✅ Add", f"a:{pid}"), ("✏️ Edit", f"e:{pid}"), ("✖ Cancel", f"c:{pid}")]])
            self.tg.answer(q["id"])
            self.say(EDIT_HELP)
        else:
            self.tg.answer(q["id"])

    # ---------- results and the morning message ----------

    def poll(self) -> None:
        data = self.api.updates()
        alive = data.get("worker_alive")
        dead = not alive or self.clock() - datetime.fromisoformat(alive) > WORKER_DEAD
        for j in data.get("jobs", []):
            p = self.pending.get(j["job"])
            if j["status"] == "waiting":
                # a file takes a minute or two anyway: say something only if it waits for the server
                quiet = j.get("kind") == "file" and not j.get("note") and not dead
                if p and not p["told"] and self.clock() - p["since"] > BUSY_AFTER and not quiet:
                    why = "the worker isn't running" if dead else (j.get("note") or "the model is still starting")
                    self.say(f"Got it, but not read yet: {why}. I'll send what I understood as soon as it's done.",
                             reply_to=p["reply_to"])
                    p["told"] = True
                continue
            reply_to = p["reply_to"] if p else None
            status_msg = p["status_msg"] if p else None
            if self.review and j.get("corrects") and j.get("corrects") == self.review.get("editing"):
                self.review_after_edit(j, status_msg)
                self.api.seen(j["job"])
                self.pending.pop(j["job"], None)
                continue
            if j["status"] == "failed":
                self.say(f"Sorry, that didn't work ({j.get('note') or 'unknown error'}). Try again in a moment.",
                         reply_to=reply_to)
            elif j["status"] in ("nothing", "held"):
                text = FILE_HELD if j["status"] == "held" else FILE_NOTHING.format(why=j.get("note") or "the filter")
                self._show(status_msg, text, [[(READ_ANYWAY, f"r:{j['job']}")]], reply_to)
            elif j["status"] == "handled":      # a correction of a proposal decided meanwhile
                p = next(iter(self.api.states([j["corrects"]])), {}) if j.get("corrects") else {}
                self.settle(p)
                self._show(status_msg, NOT_CORRECTED.format(state=f" ({state_line(p)})" if p else ""), None,
                           reply_to)
            elif not j["proposals"]:
                text = CORRECTION_EMPTY if j.get("corrects") else FILE_EMPTY if j.get("kind") == "file" else NOTHING
                self._show(status_msg, text, None, reply_to)
            else:
                if j.get("corrects"):     # the old version is replaced (a reply to it is refused from now on)
                    for old_mid in [m for m, pid in self.shown.items() if pid == j["corrects"]]:
                        self.tg.edit(self.owner, old_mid, "✏️ Corrected: see the new version below.")
                    self.state[j["corrects"]] = "replaced"
                for i, prop in enumerate(j["proposals"]):
                    # it waits in Incoming: no buttons, I decide there (or with /incoming)
                    mid = self._show(status_msg if i == 0 else None, incoming_text(prop, self.s.tz_default), None,
                                     reply_to)
                    self.shown[mid] = prop["id"]
                    self.state[prop["id"]] = prop["status"]
            self.api.seen(j["job"])
            self.pending.pop(j["job"], None)
        while len(self.shown) > SHOWN_KEEP:
            self.shown.pop(next(iter(self.shown)))
        if len(self.state) > SHOWN_KEEP:
            keep = set(self.shown.values())
            self.state = {pid: st for pid, st in self.state.items() if pid in keep}

    # ---------- what became of the proposals I was shown ----------

    def refresh(self) -> None:
        """Every minute: a proposal shown here and decided elsewhere (web page, LLM, /incoming) or waiting again
        (Undo) gets its message updated."""
        if self.clock() < self.next_refresh or not self.shown:
            return
        self.next_refresh = self.clock() + REFRESH_EVERY
        for p in self.api.states(sorted(set(self.shown.values()))):
            if self.state.get(p["id"]) != p.get("status"):
                self.settle(p)

    def settle(self, p: dict) -> None:
        """Show in every message of proposal p what became of it (or that it waits again)."""
        if not p.get("id"):
            return
        for mid in [m for m, pid in self.shown.items() if pid == p["id"]]:
            text = incoming_text(p, self.s.tz_default) if p.get("status") == "new" else \
                handled_text(p, self.s.tz_default)
            try:
                self.tg.edit(self.owner, mid, text)
            except TelegramError:
                self.shown.pop(mid, None)          # deleted or too old to edit
        self.state[p["id"]] = p.get("status")

    def _handled(self, mid: int, p: dict) -> None:
        """An older message's button on a proposal handled meanwhile: the message shows what became of it."""
        self.tg.edit(self.owner, mid, handled_text(p, self.s.tz_default))
        if p.get("id"):
            self.state[p["id"]] = p.get("status")

    def refused(self, p: dict, reply_to: int | None) -> None:
        """A correction of a proposal that was handled already: not made (it would be a second proposal)."""
        self.settle(p)
        text = NOT_CORRECTED.format(state=f" ({state_line(p)})" if p else "")
        if self.review and p.get("id") and self.review.get("editing") == p["id"]:
            self.review["editing"] = None
            self.review_show(f"⚠ {text}")
            return
        self.say(text, reply_to=reply_to)

    def _show(self, status_msg: int | None, text: str, btns, reply_to: int | None) -> int:
        """Turn the "Reading it…" message into the answer, or send a new one."""
        if status_msg:
            try:
                self.tg.edit(self.owner, status_msg, text, btns)
                return status_msg
            except TelegramError:
                pass
        return self.say(text, btns, reply_to)

    def morning(self) -> None:
        if self.clock() < self.next_morning:
            return
        self.next_morning = self.clock() + MORNING_EVERY
        r = self.api.morning_claim()
        if r.get("text"):
            n = r.get("waiting") or 0
            self.say(r["text"], [[(f"📋 Go through them ({n})", "is:0")]] if n else None)

    # ---------- going through Incoming, one proposal at a time, in one message ----------

    def review_start(self) -> None:
        old = (self.review or {}).get("msg")
        if old:
            try:
                self.tg.edit(self.owner, old, "Incoming: this round is closed — a new one is below.")
            except TelegramError:
                pass
        self.review = {"msg": None, "later": set(), "current": None}
        self.review_show()

    def review_show(self, last: str | None = None, undo: int | None = None, first: int | None = None) -> None:
        """Show the next waiting proposal (not set aside; or `first`) in the review message, with what was just done
        on top."""
        r = self.api.review_next(self.review["later"], first)
        text = review_text(r, self.s.tz_default, last, self.s.cerberus_public_url)
        btns = review_buttons(r.get("proposal"), undo)
        self.review["current"] = r.get("proposal")
        if self.review.get("msg"):
            try:
                self.tg.edit(self.owner, self.review["msg"], text, btns)
                return
            except TelegramError:
                pass
        self.review["msg"] = self.say(text, btns)

    def on_review(self, q: dict, action: str, pid: int, mid: int) -> None:
        if action == "is":                       # the morning message's button: a new round, in a new message
            self.tg.answer(q["id"])
            self.review_start()
            return
        if not self.review or self.review.get("msg") != mid:
            # an older review message (or the bot restarted): carry on in that message
            self.review = {"msg": mid, "later": set(), "current": None}
        title = (self.review.get("current") or {}).get("title") if (self.review.get("current") or {}).get("id") == pid \
            else None
        undo, first = None, None
        if action != "ie" and self.review.get("editing"):       # another choice instead of the correction
            self.review["editing"] = self.awaiting = None
        if action in REVIEW_DONE:
            r = {"ia": self.api.add, "ir": self.api.cancel, "ik": self.api.already, "id": self.api.dismiss}[action](pid)
            p = r.get("proposal") or {}
            if r.get("ok"):
                last = f"{REVIEW_DONE[action]}: {p.get('title')}" + (f" ({when_text(p)})" if action == "ia" else "")
                undo = pid
            else:
                last = f"⚠ {p.get('title') or title or 'That proposal'}: {r.get('error') or 'it was handled meanwhile.'}"
            self.tg.answer(q["id"], REVIEW_DONE[action] if r.get("ok") else None)
        elif action == "il":
            self.review["later"].add(pid)
            last = f"⏭ For later: {title or 'that one'}"
            self.tg.answer(q["id"])
        elif action == "ie":
            # corrected like a typed note; the proposal stays on screen, and the corrected version continues the
            # round in a message at the bottom of the chat (poll → review_after_edit)
            self.review["editing"] = pid
            self.awaiting = {"id": pid, "msg": None}
            last, first = "✏️ Write what should change; the corrected version will show below.", pid
            self.tg.answer(q["id"])
        elif action == "iu":
            r = self.api.undo(pid)
            p = r.get("proposal") or {}
            self.review["later"].discard(pid)
            last = (f"↩ {r.get('message') or 'Back in the list.'} ({p.get('title')})" if r.get("ok")
                    else f"⚠ {r.get('error')}")
            self.tg.answer(q["id"])
        else:
            self.tg.answer(q["id"])
            return
        self.review_show(last, undo, first)
        if action == "ie":
            self.say(EDIT_HELP)

    def review_after_edit(self, j: dict, status_msg: int | None) -> None:
        """A correction made while going through Incoming is done: the round continues below, in the "Correcting…"
        message, with the corrected version (or, if it didn't work, the unchanged proposal) as the current one."""
        old_id = self.review["editing"]
        self.review["editing"] = None
        props = j.get("proposals") or []
        if j["status"] not in ("failed", "nothing", "held") and props:
            last, first = f"✏️ Corrected: {props[0]['title']}", props[0]["id"]
        else:
            why = j.get("note") or "I couldn't apply it"
            last, first = f"⚠ The correction didn't work ({why}); the proposal is unchanged.", old_id
        old_msg = self.review.get("msg")
        if old_msg and old_msg != status_msg:
            try:
                self.tg.edit(self.owner, old_msg, "Incoming: continued below.")
            except TelegramError:
                pass
        self.review["msg"] = status_msg
        self.review_show(last, None, first)

    # ---------- the loop ----------

    def run(self, stop: threading.Event) -> None:
        try:
            self.tg.set_commands(COMMANDS)
        except TelegramError as e:
            log.warning("could not set the command list: %s", e)
        log.info("bot running; answering only Telegram user %s", self.owner)
        offset, backoff = None, 1.0
        while not stop.is_set():
            try:
                for u in self.tg.get_updates(offset, timeout=2 if (self.pending or self.albums) else 25):
                    offset = u["update_id"] + 1
                    started = time.perf_counter()
                    try:
                        self.handle(u)
                        log.info("%s answered in %.0f ms", _kind(u), (time.perf_counter() - started) * 1000)
                    except (ApiError, TelegramError) as e:
                        log.warning("update %s: %s", u.get("update_id"), e)
                        if isinstance(e, ApiError):
                            self._safe_say("Sorry, Cerberus isn't reachable right now. Try again in a minute.")
                try:
                    self.flush_albums()
                except ApiError as e:
                    log.warning("album: %s", e)
                    self._safe_say("Sorry, Cerberus isn't reachable right now. Try again in a minute.")
                self.poll()
                self.refresh()
                self.morning()
                backoff = 1.0
            except (TelegramError, ApiError, OSError) as e:
                log.warning("bot: %s", e)
                stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)

    def _safe_say(self, text: str) -> None:
        try:
            self.say(text)
        except TelegramError:
            pass


def _kind(update: dict) -> str:
    """For the log: which kind of message, never what I typed."""
    if "callback_query" in update:
        return "button"
    m = update.get("message") or {}
    text = (m.get("text") or "").strip()
    if not text and (m.get("photo") or m.get("document")):
        return "file"
    return text.split()[0].split("@")[0] if text.startswith("/") else ("note" if text else "other message")
