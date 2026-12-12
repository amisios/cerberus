"""Background jobs inside the web process: ticking every TICK_EVERY_MIN, the nightly backup at BACKUP_AT."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from .backup import nightly_due, run_backup
from .config import Settings
from .db import connect
from .locking import LockTimeout, write_lock
from .tasknotes.dates import now_local
from .tasknotes.ticker import tick

log = logging.getLogger("cerberus.jobs")


def run_tick(settings: Settings, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    with write_lock(settings.lock_path):
        con = connect(settings.db_path)
        try:
            return tick(settings, con, now).lines()
        finally:
            con.close()


def run_nightly_if_due(settings: Settings, now: datetime | None = None) -> str | None:
    now = now or datetime.now(timezone.utc)
    if not nightly_due(settings, now_local(now, settings.tz)):
        return None
    with write_lock(settings.lock_path):
        return run_backup(settings, now.astimezone(settings.tz)).name


async def job_loop(settings: Settings, stop: asyncio.Event) -> None:
    next_tick = datetime.now(timezone.utc)
    while not stop.is_set():
        now = datetime.now(timezone.utc)
        try:
            if settings.tick_enabled and now >= next_tick:
                for line in await asyncio.to_thread(run_tick, settings, now):
                    if line != "nothing to tick":
                        log.info("tick: %s", line)
                next_tick = now + timedelta(minutes=settings.tick_every_min)
            name = await asyncio.to_thread(run_nightly_if_due, settings, now)
            if name:
                log.info("backup made: %s", name)
        except LockTimeout as e:
            log.warning("%s", e)
        except Exception:  # noqa: BLE001 - a failing job must not stop the web page
            log.exception("job failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except asyncio.TimeoutError:
            pass
