"""The worker (its own container). It never touches the vault.

Timetable (M5; all times in .env):
- every FETCH_EVERY_MIN: fetch new mail (plain code);
- NIGHT_RUN_AT (07:00), once a day: fetch the chats (yesterday's chat-days, ending CHAT_DAY_ENDS), then the
  models for everything waiting (mail and chat-days), then delete old texts (KEEP_TEXT_MONTHS). If the model
  server is busy, the model part is tried again every 30 min until MORNING_AT;
- MAIL_BATCH_AT (10, 13, 16, 19, 22:00): the models for everything waiting; busy → again in 10 min, until the
  next slot;
- "Check now" (web page): mail, chats up to this moment (today's half-finished chat-day too), the models;
- every few seconds: what I typed to the bot (chat jobs, M4) and the photos and PDFs I sent it (file jobs, M6).

M6: before the filter, the PDFs and pictures of waiting mails are read (READ_MODEL); mails with file text get their
fields from FILE_EXTRACT_MODEL after EXTRACT_MODEL's round.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone

from .config import Settings
from .db import connect, get_meta, set_meta, utc_iso
from .llm.router import LLMError, Router
from .mail.archiver import ArchiverClient, ArchiverError
from .mail.fetch import fetch_new
from .pipeline.batch import run_batch, unread_count, waiting_count
from .pipeline.chat_jobs import run_chat_jobs
from .pipeline.file_jobs import run_file_jobs, waiting_file_jobs
from .pipeline.retention import purge_old_texts
from .pipeline.extract_batch import candidate_count, run_extract

log = logging.getLogger("cerberus.worker")
BLOCKED_RETRY = timedelta(minutes=10)
NIGHT_RETRY = timedelta(minutes=30)
ALIVE_EVERY = timedelta(seconds=20)
FILE_RETRY = timedelta(seconds=60)          # a file job that failed or waits for the server: again after this


def make_clients(s: Settings) -> tuple[ArchiverClient, Router]:
    return ArchiverClient(s.mail_archiver_url, s.mail_archiver_key, min_interval=s.api_min_interval), Router(s.llama_url)


def fetch_once(s: Settings, now: datetime | None = None, max_new: int | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    client, _ = make_clients(s)
    con = connect(s.db_path)
    try:
        return fetch_new(s, con, client, now, max_new=max_new).line()
    finally:
        con.close()


def batch_once(s: Settings, now: datetime | None = None, limit: int | None = None) -> tuple[str, bool]:
    """Returns (report line, blocked?)."""
    now = now or datetime.now(timezone.utc)
    _, router = make_clients(s)
    con = connect(s.db_path)
    try:
        rep = run_batch(s, con, router, now, limit=limit)
        return rep.line(), bool(rep.blocked)
    finally:
        con.close()


def extract_once(s: Settings, now: datetime | None = None, use_model: bool = True,
                 file_phase: bool = True) -> tuple[str, bool]:
    """Field-filling for passed/released mails. Returns (report line, blocked?)."""
    now = now or datetime.now(timezone.utc)
    client, router = make_clients(s)
    con = connect(s.db_path)
    try:
        rep = run_extract(s, con, router, client, now, use_model=use_model, file_phase=file_phase)
        return rep.line(), bool(rep.blocked)
    finally:
        con.close()


def read_once(s: Settings, now: datetime | None = None) -> tuple[str, bool]:
    """M6: read the PDFs and pictures of waiting mails. Returns (report line, blocked?)."""
    from .read.store import run_read
    now = now or datetime.now(timezone.utc)
    client, router = make_clients(s)
    con = connect(s.db_path)
    try:
        rep = run_read(s, con, router, client, now)
        return rep.line(), bool(rep.blocked)
    finally:
        con.close()


def file_once(s: Settings, now: datetime | None = None) -> tuple[str | None, bool]:
    """M6: photos and PDFs I sent to the bot. Returns (a line if something happened, try again later?)."""
    now = now or datetime.now(timezone.utc)
    con = connect(s.db_path)
    try:
        if not waiting_file_jobs(con):
            return None, False
        with busy(s, f"reading a photo or PDF sent to the bot ({s.read_model})"):
            rep = run_file_jobs(s, con, Router(s.llama_url), now)
    finally:
        con.close()
    if rep.blocked or rep.errors:
        return rep.line(), True
    return (rep.line() if rep.done or rep.held else None), False


def chat_once(s: Settings, now: datetime | None = None) -> str | None:
    """Typed notes waiting for the model (and unloading the model after a chat). A line only if something happened."""
    now = now or datetime.now(timezone.utc)
    con = connect(s.db_path)
    try:
        rep = run_chat_jobs(s, con, Router(s.llama_url), now)
    finally:
        con.close()
    if rep.done or rep.errors:
        return rep.line()
    if rep.unloaded:
        return "chat: model unloaded after a quiet while"
    return None


def chats_once(s: Settings, now: datetime | None = None, partial: bool = False) -> str:
    """Fetch the chats (plain code). partial: today's half-finished chat-day too (Check now).
    The message archiver unreachable: a line saying so, and the run goes on (mail, the models, deleting old texts);
    nothing is lost — the next fetch that works starts where the last one that worked ended."""
    from .chats.archiver import ChatArchiverClient, ChatArchiverError
    from .chats.fetch import fetch_chats
    if not (s.message_archiver_url and s.message_archiver_token):
        return "chats: not set up (MESSAGE_ARCHIVER_URL / MESSAGE_ARCHIVER_TOKEN)"
    now = now or datetime.now(timezone.utc)
    con = connect(s.db_path)
    try:
        return fetch_chats(s, con, ChatArchiverClient(s.message_archiver_url, s.message_archiver_token), now,
                           partial=partial).line()
    except ChatArchiverError as e:   # the caller logs the line
        return f"chats: not fetched, the message archiver can't be reached ({e}); again at the next run or Check now"
    finally:
        con.close()


def models_once(s: Settings, now: datetime) -> bool:
    """The decision model, then field-filling, for everything waiting (mail and chat-days). True if blocked."""
    con = connect(s.db_path)
    try:
        unread = unread_count(con)
    finally:
        con.close()
    blocked = False
    if unread:
        with busy(s, f"reading PDFs and pictures in mail ({s.read_model})"):
            line, blocked = read_once(s, now)
        log.info("%s", line)
    con = connect(s.db_path)
    try:
        waiting, to_extract = waiting_count(con), candidate_count(con)
    finally:
        con.close()
    if waiting:
        with busy(s, f"the filter ({s.decision_model})"):
            line, bblocked = batch_once(s, now)
        log.info("batch: %s", line)
        blocked = blocked or bblocked
    if waiting or to_extract:
        with busy(s, f"filling in the fields ({s.extract_model}; {s.file_extract_model} for file text)"):
            line, eblocked = extract_once(s, now)
        if line:
            log.info("%s", line)
        blocked = blocked or eblocked
    return blocked


def retention_once(s: Settings, now: datetime) -> dict:
    con = connect(s.db_path)
    try:
        return purge_old_texts(s, con, now)
    finally:
        con.close()


def latest_slot(local: datetime, times: tuple[time, ...]) -> str | None:
    """The latest of today's slot times that has passed, as 'YYYY-MM-DD HH:MM'; None before the first."""
    passed = [t for t in times if t <= local.time()]
    return f"{local.date().isoformat()} {max(passed):%H:%M}" if passed else None


def next_slot(local: datetime, s: Settings) -> datetime:
    times = sorted({*s.mail_batch_at, s.night_run_at})
    for day in (local.date(), local.date() + timedelta(days=1)):
        for t in times:
            at = datetime.combine(day, t, s.tz)
            if at > local:
                return at
    return local + timedelta(days=1)


def plan_step(local: datetime, s: Settings, state: dict) -> list[str]:
    """What is due now (without doing it): 'night' (chats + models + retention), 'night-retry' (models only),
    'slot' (models). `state`: night_day, night_models_day, retry_at, slot_done, slot_retry_at."""
    today = local.date().isoformat()
    due = []
    if local.time() >= s.night_run_at and state.get("night_day") != today:
        due.append("night")
    elif (state.get("night_day") == today and state.get("night_models_day") != today and local.time() < s.morning_at
          and local >= state.get("retry_at", local)):
        due.append("night-retry")
    slot = latest_slot(local, s.mail_batch_at)
    if slot and slot != state.get("slot_done") and local >= state.get("slot_retry_at", local) and "night" not in due:
        due.append("slot")
    return due


def worker_loop(s: Settings, stop: threading.Event, tick_seconds: float = 3, chat_only: bool = False) -> None:
    """chat_only: only the bot's notes (for trying the bot locally without fetching mail or running batches)."""
    _set_busy(s, "")                    # a restart in the middle of a step leaves it set
    threading.Thread(target=_heartbeat, args=(s, stop), name="heartbeat", daemon=True).start()
    next_fetch = datetime.now(timezone.utc)
    next_loaded_check = datetime.now(timezone.utc)
    next_file_try = datetime.now(timezone.utc)
    last_chat_block = ""
    con = connect(s.db_path)
    try:   # the night run survives a restart; mail slots don't need to
        state: dict = {"night_day": get_meta(con, "night_day"), "night_models_day": get_meta(con, "night_models_day"),
                       "slot_done": latest_slot(datetime.now(s.tz), s.mail_batch_at)}
    finally:
        con.close()
    while not stop.is_set():
        now = datetime.now(timezone.utc)
        local = now.astimezone(s.tz)
        try:
            line = chat_once(s, now)
            if line:
                log.info("%s", line)
        except (LLMError, OSError) as e:
            if str(e) != last_chat_block:
                log.warning("chat jobs: %s", e)
                last_chat_block = str(e)
        except Exception:  # noqa: BLE001 - keep the worker alive
            log.exception("chat step failed")
        if now >= next_file_try:
            try:
                line, later = file_once(s, now)
                if line:
                    log.info("%s", line)
                if later:
                    next_file_try = now + FILE_RETRY
            except (LLMError, OSError) as e:
                log.warning("file jobs: %s", e)
                next_file_try = now + FILE_RETRY
            except Exception:  # noqa: BLE001 - keep the worker alive
                log.exception("file step failed")
                next_file_try = now + FILE_RETRY
        if chat_only:
            stop.wait(tick_seconds)
            continue
        con = connect(s.db_path)
        try:
            check_now = get_meta(con, "check_now") == "1"
            if check_now:
                set_meta(con, "check_now", "")
        finally:
            con.close()
        try:
            if check_now or now >= next_fetch:
                with busy(s, "fetching mail"):
                    line = fetch_once(s, now)
                log.info("fetch: %s", line)
                next_fetch = now + timedelta(minutes=s.fetch_every_min)
        except (ArchiverError, OSError) as e:
            log.warning("fetch failed: %s", e)
            next_fetch = now + timedelta(minutes=5)
        except Exception:  # noqa: BLE001 - keep the worker alive (before, this ended it and Docker restarted it)
            log.exception("fetch step failed")
            next_fetch = now + timedelta(minutes=5)
        try:
            due = plan_step(local, s, state)
            if check_now:
                with busy(s, "fetching chats"):
                    line = chats_once(s, now, partial=True)
                log.info("check now: %s", line)
                models_once(s, now)
            if "night" in due:
                with busy(s, "fetching chats"):
                    line = chats_once(s, now)
                log.info("night run: %s", line)
                _remember(s, state, night_day=local.date().isoformat())
                if models_once(s, now):
                    state["retry_at"] = local + NIGHT_RETRY
                    log.info("night run: the model server is busy; again at %s", state["retry_at"].strftime("%H:%M"))
                else:
                    _remember(s, state, night_models_day=local.date().isoformat())
                    state["slot_done"] = latest_slot(local, s.mail_batch_at)
                removed = retention_once(s, now)
                if any(removed.values()):
                    log.info("old texts deleted: %s", removed)
            elif "night-retry" in due:
                if models_once(s, now):
                    state["retry_at"] = local + NIGHT_RETRY
                else:
                    _remember(s, state, night_models_day=local.date().isoformat())
            if "slot" in due:
                if models_once(s, now):
                    state["slot_retry_at"] = local + BLOCKED_RETRY
                else:
                    state["slot_done"] = latest_slot(local, s.mail_batch_at)
                    state.pop("slot_retry_at", None)
            elif now >= next_loaded_check:
                # Flash-Next is loaded anyway (I'm using it): fill in fields right away
                con = connect(s.db_path)
                try:
                    to_extract = candidate_count(con, main_only=True)
                finally:
                    con.close()
                if to_extract and Router(s.llama_url).is_loaded(s.extract_model):
                    with busy(s, f"filling in the fields ({s.extract_model}, already loaded)"):
                        line, _ = extract_once(s, now, file_phase=False)
                    log.info("%s (model was already loaded)", line)
                next_loaded_check = now + timedelta(seconds=30)
        except (LLMError, ArchiverError, OSError) as e:
            log.warning("batch failed: %s", e)
            state["slot_retry_at"] = local + BLOCKED_RETRY
        except Exception:  # noqa: BLE001 - keep the worker alive
            log.exception("worker step failed")
        stop.wait(tick_seconds)


def _remember(s: Settings, state: dict, **values: str) -> None:
    state.update(values)
    con = connect(s.db_path)
    try:
        for k, v in values.items():
            set_meta(con, k, v)
    finally:
        con.close()


def _alive(s: Settings, next_batch: datetime) -> None:
    con = connect(s.db_path)
    try:
        set_meta(con, "worker_alive", utc_iso(datetime.now(timezone.utc)))
        set_meta(con, "next_batch", utc_iso(next_batch))
    finally:
        con.close()


def _heartbeat(s: Settings, stop: threading.Event) -> None:
    """'The worker lives' every ALIVE_EVERY, from its own thread: a long step (the first fetch of a week of mail, a
    night run) doesn't make the page say the worker stopped. The loop runs in the main thread, so if it dies the
    process ends and this thread with it."""
    while True:
        try:
            _alive(s, next_slot(datetime.now(s.tz), s))
        except Exception:  # noqa: BLE001 - a missed heartbeat isn't worth a crash
            log.exception("heartbeat failed")
        if stop.wait(ALIVE_EVERY.total_seconds()):
            return


def _set_busy(s: Settings, what: str) -> None:
    con = connect(s.db_path)
    try:
        set_meta(con, "worker_busy", f"{utc_iso(datetime.now(timezone.utc))} {what}" if what else "")
    finally:
        con.close()


@contextmanager
def busy(s: Settings, what: str):
    """What the worker is doing now: a "started: …" line in the log, and the page's status bar ("Working now: the
    filter (OpenJev), since 01:42"). The line when it's done comes from the step itself."""
    log.info("started: %s", what)
    _set_busy(s, what)
    try:
        yield
    finally:
        _set_busy(s, "")
