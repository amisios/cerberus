"""Web: editing TaskNotes from the page (M3) — create, edit, tick/untick, and for repeats: cancel or move
one date (the series stays unchanged), end the series. Every change checks that the file is still what
the page showed (hash), keeps the old version, and is logged."""

from __future__ import annotations

from datetime import date, datetime, time
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.parse import quote as urlquote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..db import connect
from ..locking import LockTimeout, write_lock
from ..pipeline.items import parse_time
from ..tasknotes import agenda
from ..tasknotes.create import (POSITIONS, WEEKDAYS, change_repeat, create_task, delete_task, edit_task, parse_people,
                                parse_projects,
                                move_occurrence, set_until, skip_occurrence, toggle_done)
from .new_form import COMMON_ZONES, DAY_NAMES, FREQS, all_zones, parse_new, repeat_values
from ..tasknotes.reader import read_tasks
from ..tasknotes.writer import Conflict

BACKS = {"calendar": "/calendar", "tasks": "/tasks", "recurring": "/recurring"}
KEEP = {"tasks": ("tag", "events")}        # a tab's filters, kept when a press sends you back to it


def _kept(page: str, query: str) -> str:
    return urlencode([(k, v) for k, v in parse_qsl(query) if k in KEEP.get(page, ())])


def back_to_of(src: str, current_url: str) -> str:
    """The details panel's way back: the tab it was opened from, with that tab's filters ("tasks?tag=work&events=1").
    htmx sends the page's address (HX-Current-URL); the Tasks filters are in it because the filter bar pushes them."""
    keep = _kept(src, urlsplit(current_url or "").query)
    return f"{src}?{keep}" if keep else src


def back_url(where: str, msg: str) -> str:
    """Where a press goes back to: a known tab only, with only its own filters, so a crafted back_to can't point
    elsewhere."""
    page, _, query = where.partition("?")
    keep = _kept(page, query) if page in BACKS else ""
    return f"{BACKS.get(page, '/tasks')}?{keep + '&' if keep else ''}msg={urlquote(msg)}"


def _d(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise ValueError(f"not a date: {value}")


def _t(value: str) -> time | None:
    if not value:
        return None
    p = parse_time(value)
    if not p:
        raise ValueError(f"not a time: {value}")
    return time.fromisoformat(p)


def register_edit_routes(app: FastAPI, settings: Settings, templates, page, need_login) -> None:

    def back(where: str, msg: str) -> RedirectResponse:
        return RedirectResponse(back_url(where, msg), status_code=303)

    def run(tid: str, file_hash: str, where: str, fn, done_msg: str):
        """Find the task, check it's unchanged since the page showed it, apply fn under the write lock."""
        task = read_tasks(settings).by_id().get(tid)
        if task is None:
            return back(where, "That task isn't there any more (renamed or moved?).")
        if file_hash and file_hash != task.file_hash:
            return back(where, "The file changed in the meantime (Obsidian or sync). Reload the page and try again.")
        con = connect(settings.db_path)
        try:
            with write_lock(settings.lock_path, timeout=60):
                result = fn(con, task, datetime.now(settings.tz))
        except Conflict:
            return back(where, "The file changed in the meantime (Obsidian or sync). Reload the page and try again.")
        except (ValueError, LockTimeout) as e:
            return back(where, f"Not changed: {e}")
        finally:
            con.close()
        return back(where, done_msg.format(title=task.title, result=result or ""))

    @app.post("/task/{tid}/edit")
    def edit(request: Request, tid: str, file_hash: str = Form(""), back_to: str = Form("tasks"),
             title: str = Form(""), day: str = Form(""), start: str = Form(""), end: str = Form(""),
             due_day: str = Form(""), due_time: str = Form(""), tags: str = Form(""), status: str = Form(""),
             projects: str = Form(""), has_projects: str = Form(""), people: str = Form(""),
             has_people: str = Form("")):
        need_login(request)
        try:
            values = dict(title=title, day=_d(day), start=_t(start), end=_t(end), due_day=_d(due_day),
                          due_time=_t(due_time), tags=[t for t in tags.replace(",", " ").split() if t],
                          status=status.strip(),
                          projects=parse_projects(projects) if has_projects else None,   # empty = clear them
                          people=parse_people(people) if has_people else None)
        except ValueError as e:
            return back(back_to, f"Not changed: {e}")
        return run(tid, file_hash, back_to, lambda con, t, now: edit_task(settings, con, t, now, **values),
                   "Saved: {title}")

    @app.post("/task/{tid}/toggle")
    def toggle(request: Request, tid: str, file_hash: str = Form(""), back_to: str = Form("tasks"),
               occ: str = Form("")):
        need_login(request)
        try:
            day = _d(occ)               # a repeat: the date the page showed (none: today)
        except ValueError as e:
            return back(back_to, str(e))
        return run(tid, file_hash, back_to, lambda con, t, now: toggle_done(settings, con, t, now, day=day),
                   "{title}: {result}")

    @app.post("/task/{tid}/skip")
    def skip(request: Request, tid: str, occ: str = Form(...), file_hash: str = Form(""),
             back_to: str = Form("calendar")):
        need_login(request)
        try:
            day = _d(occ)
        except ValueError as e:
            return back(back_to, str(e))
        return run(tid, file_hash, back_to, lambda con, t, now: skip_occurrence(settings, con, t, day, now),
                   f"Cancelled {occ} of {{title}}; the series stays as it is.")

    @app.post("/task/{tid}/move")
    def move(request: Request, tid: str, occ: str = Form(...), new_day: str = Form(...), start: str = Form(""),
             end: str = Form(""), file_hash: str = Form(""), back_to: str = Form("calendar")):
        need_login(request)
        try:
            day, nd, s, e = _d(occ), _d(new_day), _t(start), _t(end)
        except ValueError as ex:
            return back(back_to, str(ex))
        if not nd:
            return back(back_to, "Choose the new date.")
        return run(tid, file_hash, back_to, lambda con, t, now: move_occurrence(settings, con, t, day, nd, s, e, now),
                   f"Moved {occ} of {{title}} to {new_day} ({{result}}); the series stays as it is.")

    @app.post("/task/{tid}/until")
    def until(request: Request, tid: str, until_day: str = Form(""), file_hash: str = Form(""),
              back_to: str = Form("recurring"), remove_end: str = Form("")):
        """Stop the series after a date (past dates stay), or — only explicitly — remove its end date."""
        need_login(request)
        try:
            u = _d(until_day)
        except ValueError as e:
            return back(back_to, str(e))
        if u is None and remove_end != "1":
            return back(back_to, "Choose the last date of the series (past dates stay).")
        if remove_end == "1":
            u = None
        return run(tid, file_hash, back_to, lambda con, t, now: set_until(settings, con, t, u, now),
                   "{title}: " + (f"stops after {until_day}; past dates stay" if u else "no end date any more"))

    @app.get("/task/{tid}/repeat", response_class=HTMLResponse)
    def repeat_form(request: Request, tid: str, back_to: str = "recurring"):
        need_login(request)
        task = read_tasks(settings).by_id().get(tid)
        if task is None or not task.recurrence:
            return back(back_to, "That series isn't there any more (renamed or moved?).")
        v, days, note = repeat_values(task, settings)
        return new_page(request, v, days, back_to, mode="repeat", task=task, note=note)

    @app.post("/task/{tid}/repeat")
    async def repeat_save(request: Request, tid: str):
        need_login(request)
        form = await request.form()
        back_to = str(form.get("back_to", "recurring"))
        task = read_tasks(settings).by_id().get(tid)
        if task is None or not task.recurrence:
            return back(back_to, "That series isn't there any more (renamed or moved?).")
        try:
            if not str(form.get("repeat", "")):
                raise ValueError("choose how it repeats")
            draft = parse_new(form, settings)
        except ValueError as e:
            v = {k: str(form.get(k) or "") for k in form.keys() if k != "weekdays"}
            return new_page(request, v, [str(d) for d in form.getlist("weekdays")], back_to, str(e), mode="repeat",
                            task=task)
        it = draft.item
        return run(tid, str(form.get("file_hash", "")), back_to,
                   lambda con, t, now: change_repeat(settings, con, t, now, rule=it.recurrence, start=it.start,
                                                     end=it.end),
                   "{title}: " + draft.summary + " ({result}); done and cancelled dates stay")

    @app.post("/task/{tid}/delete")
    def delete(request: Request, tid: str, file_hash: str = Form(""), back_to: str = Form("tasks"),
               confirm: str = Form("")):
        need_login(request)
        if confirm != "yes":
            return back(back_to, "Not deleted: tick the box to confirm.")
        return run(tid, file_hash, back_to, lambda con, t, now: delete_task(settings, con, t, now),
                   "Deleted {title}. A copy is kept in the data folder (versions).")

    def new_page(request: Request, v: dict, days: list[str], back_to: str, error: str | None = None,
                 mode: str = "new", task=None, note: str | None = None):
        """The New form; mode "repeat" = Change repeat of an existing series (only the repeat part)."""
        tasks = read_tasks(settings).tasks
        tags = agenda.all_tags(tasks, settings)
        return page(request, "new.html", back_to if back_to in BACKS else "", v=v, vdays=days, error=error,
                    back_to=back_to, back_url=BACKS.get(back_to, "/tasks"), tags=tags, weekdays=WEEKDAYS,
                    projects=agenda.all_projects(tasks), people=agenda.all_people(tasks),
                    day_names=DAY_NAMES, positions=POSITIONS, freqs=FREQS, mode=mode, task=task, note=note,
                    common_zones=COMMON_ZONES, zones=[z for z in all_zones() if z not in COMMON_ZONES],
                    default_tz=settings.tz_default,
                    # a fresh form starts in the Calendar's zone (static/new.js); one shown again keeps what was chosen
                    follow_calendar="tz" not in v)

    @app.get("/new", response_class=HTMLResponse)
    def new_form(request: Request, kind: str = "event", day: str = "", repeat: str = "", back_to: str = "calendar"):
        need_login(request)
        repeat = repeat.upper() if repeat.upper() in FREQS else ""
        kind = kind if kind in ("event", "task") else "event"
        if not day and (kind == "event" or repeat):
            day = datetime.now(settings.tz).date().isoformat()      # a task without repeat: no deadline by default
        v = {"kind": kind, "repeat": repeat, "day": day, "interval": "1", "monthly": "day", "ends": "never"}
        return new_page(request, v, [], back_to)

    @app.post("/new/preview", response_class=HTMLResponse)
    async def new_preview(request: Request):
        need_login(request)
        form = await request.form()
        try:
            draft, error = parse_new(form, settings), None
        except ValueError as e:
            draft, error = None, str(e)
        return templates.TemplateResponse(request, "_new_preview.html",
                                          {"d": draft, "error": error, "mode": str(form.get("mode", "new"))})

    @app.post("/new")
    async def new_create(request: Request):
        need_login(request)
        form = await request.form()
        back_to = str(form.get("back_to", "calendar"))
        try:
            draft = parse_new(form, settings)
            if not draft.item.title:
                raise ValueError("a title is needed")
            con = connect(settings.db_path)
            try:
                with write_lock(settings.lock_path, timeout=60):
                    rel = create_task(settings, con, draft.item, datetime.now(settings.tz), action="create")
            finally:
                con.close()
        except (ValueError, LockTimeout) as e:
            # show the form again with what was typed, so nothing has to be entered twice
            v = {k: str(form.get(k) or "") for k in form.keys() if k != "weekdays"}
            return new_page(request, v, [str(d) for d in form.getlist("weekdays")], back_to, str(e))
        first = f" (first date {draft.item.day:%a %d %b %Y})" if draft.item.recurrence else ""
        converted = f" (times converted from {draft.zone})" if draft.zone else ""
        return back(back_to, f"Created: {rel}{first}{converted}")
