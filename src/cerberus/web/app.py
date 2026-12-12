"""The web page: Calendar · Tasks · Recurring (M1), with login, details popups and backups."""

from __future__ import annotations

import asyncio
import hmac
import time as _time
from contextlib import asynccontextmanager, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import __version__
from ..backup import (RestoreError, backup_files, list_backups, plan_restore_tasknotes, restore_db, restore_file,
                      restore_tasknotes, run_backup)
from ..config import Settings
from ..db import connect, get_meta, recent_writes
from ..jobs import job_loop
from ..locking import LockTimeout, write_lock
from ..tasknotes import agenda
from ..tasknotes.calendar import calendar_items, parse_range_bound
from ..tasknotes.create import task_people, task_projects
from ..tasknotes.dates import day_of
from ..tasknotes.reader import read_tasks
from ..obsidian import note_link, vault_name
from .edit_routes import back_to_of, register_edit_routes
from .new_form import COMMON_ZONES, all_zones
from .incoming_routes import register_incoming_routes
from .internal_routes import register_internal_routes
from ..api.http import api_enabled, register_api_routes
from ..api.mcp_server import MCPEndpoint, MCPRoute
from .mail_routes import register_mail_routes

HERE = Path(__file__).parent


def asset_url(name: str) -> str:
    """/static/<name>?v=<file time>: a changed file gets a new address, so no browser keeps an old copy."""
    try:
        v = format((HERE / "static" / name).stat().st_mtime_ns // 1_000_000, "x")
    except OSError:
        v = "0"
    return f"/static/{name}?v={v}"
TABS = [  # key, label, href (None = later milestone), note
    ("calendar", "Calendar", "/calendar", ""),
    ("tasks", "Tasks", "/tasks", ""),
    ("incoming", "Incoming", "/incoming", ""),
    ("mailfilter", "Filter", "/mail", ""),
    ("recurring", "Recurring", "/recurring", ""),
    ("accounts", "Accounts", "/accounts", ""),
]
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class NotLoggedIn(Exception):
    pass


def _zone(name: str | None, settings: Settings) -> ZoneInfo:
    if not name:
        return settings.tz
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return settings.tz


def _fmt_when(w, today: date) -> str:
    if w is None:
        return ""
    d = day_of(w)
    text = d.strftime("%a %-d %b") if d.year == today.year else d.strftime("%a %-d %b %Y")
    if isinstance(w, datetime):
        text += w.strftime(" %H:%M")
    return text


def create_app(settings: Settings) -> FastAPI:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals["version"] = __version__
    templates.env.globals["asset"] = asset_url
    templates.env.globals["obsidian_on"] = lambda: bool(vault_name(settings))
    templates.env.filters["when"] = _fmt_when

    mcp = MCPEndpoint(settings) if api_enabled(settings) else None     # M8: LLM tools at /mcp

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        connect(settings.db_path).close()
        stop = asyncio.Event()
        task = asyncio.create_task(job_loop(settings, stop)) if settings.jobs_enabled else None
        async with mcp.running() if mcp else nullcontext():
            yield
        stop.set()
        if task:
            await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret(), session_cookie="cerberus",
                       max_age=30 * 24 * 3600, same_site="strict", https_only=settings.cookie_secure)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"   # keep a copy, but ask each time whether it changed
        return response

    @app.exception_handler(NotLoggedIn)
    async def not_logged_in(request: Request, exc: NotLoggedIn):
        if request.url.path.startswith("/api/") or request.headers.get("HX-Request"):
            return JSONResponse({"error": "login required"}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={urlquote(nxt)}", status_code=303)

    def need_login(request: Request) -> None:
        if not request.session.get("auth"):
            raise NotLoggedIn()

    def page(request: Request, template: str, tab: str, **ctx) -> HTMLResponse:
        con = connect(settings.db_path)
        try:
            last_tick, last_backup = get_meta(con, "last_tick"), get_meta(con, "last_backup")
        finally:
            con.close()

        def short(v: str | None) -> str:
            if not v:
                return "–"
            return datetime.fromisoformat(v).astimezone(settings.tz).strftime("%-d %b %H:%M")

        return templates.TemplateResponse(request, template, {
            "tabs": TABS, "tab": tab, "msg": request.query_params.get("msg"),
            "last_tick": short(last_tick), "last_backup": short(last_backup), **ctx})

    def today() -> date:
        return datetime.now(settings.tz).date()

    # ---------- login ----------
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/calendar"):
        return templates.TemplateResponse(request, "login.html", {"next": next, "error": None})

    @app.post("/login")
    def login(request: Request, password: str = Form(...), next: str = Form("/calendar")):
        if not settings.web_password or not hmac.compare_digest(password.encode(), settings.web_password.encode()):
            _time.sleep(1.0)
            return templates.TemplateResponse(request, "login.html", {"next": next, "error": "Wrong password."},
                                              status_code=401)
        request.session.clear()
        request.session["auth"] = True
        target = next if next.startswith("/") and not next.startswith("//") else "/calendar"
        return RedirectResponse(target, status_code=303)

    @app.get("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__}

    @app.get("/")
    def root():
        return RedirectResponse("/calendar", status_code=303)

    # ---------- Calendar ----------
    @app.get("/obsidian/{kind}")
    def obsidian_note(request: Request, kind: str, day: str = ""):
        """Forward to obsidian://open for that day's daily note or that week's weekly note."""
        need_login(request)
        if kind not in ("daily", "weekly"):
            return RedirectResponse("/calendar", status_code=303)
        try:
            d = date.fromisoformat(day) if day else today()
        except ValueError:
            d = today()
        link = note_link(settings, kind, d)
        if not link:
            return RedirectResponse("/calendar?msg=" + urlquote("Set OBSIDIAN_VAULT_DIR (or OBSIDIAN_VAULT) first."),
                                    status_code=303)
        return RedirectResponse(link, status_code=303)

    @app.get("/calendar", response_class=HTMLResponse)
    def calendar_page(request: Request):
        need_login(request)
        return page(request, "calendar.html", "calendar", common_zones=COMMON_ZONES, zones=all_zones(),
                    default_tz=settings.tz_default)

    @app.get("/api/calendar")
    def calendar_api(request: Request, start: str, end: str, tz: str | None = None):
        need_login(request)
        lo, hi = parse_range_bound(start), parse_range_bound(end)
        if (hi - lo).days > 400:
            return JSONResponse({"error": "range too large"}, status_code=400)
        items = calendar_items(read_tasks(settings).tasks, lo, hi, settings, _zone(tz, settings))
        return JSONResponse(items)

    # ---------- Tasks ----------
    @app.get("/tasks", response_class=HTMLResponse)
    def tasks_page(request: Request, tag: str = "", events: str = ""):
        need_login(request)
        tasks = read_tasks(settings).tasks
        show_events = events in ("1", "on", "true")
        groups = agenda.task_rows(tasks, today(), settings, tag=tag or None, show_events=show_events)
        ctx = {"groups": groups, "tags": agenda.all_tags(tasks, settings), "tag": tag, "show_events": show_events,
               "today": today(), "event_tag": settings.event_tag}
        if request.headers.get("HX-Request"):
            return templates.TemplateResponse(request, "_task_groups.html", ctx)
        return page(request, "tasks.html", "tasks", **ctx)

    # ---------- Recurring ----------
    @app.get("/recurring", response_class=HTMLResponse)
    def recurring_page(request: Request):
        need_login(request)
        rows = agenda.recurring_rows(read_tasks(settings).tasks, today())
        return page(request, "recurring.html", "recurring", rows=rows, today=today(),
                    event_tag=settings.event_tag)

    # ---------- Details popup ----------
    @app.get("/details/{tid}", response_class=HTMLResponse)
    def details(request: Request, tid: str, occ: str = "", src: str = Query("tasks", alias="from"), hover: str = ""):
        need_login(request)
        task = read_tasks(settings).by_id().get(tid)
        if task is None:
            return HTMLResponse("<p>Not found (renamed or moved?).</p>", status_code=404)
        sch = task.scheduled
        start = sch.strftime("%H:%M") if isinstance(sch, datetime) else ""
        end = ""
        if isinstance(sch, datetime) and task.time_estimate:
            end = (sch + timedelta(minutes=task.time_estimate)).strftime("%H:%M")
        ev = {"day": day_of(sch).isoformat() if sch else "", "start": start, "end": end,
              "due_day": day_of(task.due).isoformat() if task.due else "",
              "due_time": task.due.strftime("%H:%M") if isinstance(task.due, datetime) else "",
              "tags": " ".join(x for x in task.tags if x not in (settings.task_tag, settings.event_tag)),
              "projects": ", ".join(task_projects(task)), "people": ", ".join(task_people(task))}
        # finished statuses as spelled in COMPLETED_STATUSES (= TaskNotes' status values); "Cancelled" only for events
        done = [s for s in settings.completed_statuses if s.casefold() == "done"] or ["done"]
        statuses = ["open", "in-progress"] + done + ([s for s in settings.completed_statuses if s.casefold() != "done"]
                                                    if task.has_tag(settings.event_tag) else [])
        if task.status and task.status.casefold() not in {s.casefold() for s in statuses}:
            statuses.append(task.status)
        src = src if src in ("calendar", "tasks", "recurring") else "tasks"
        return templates.TemplateResponse(request, "_details.html", {
            "t": task, "occ": occ, "event_tag": settings.event_tag, "src": src,
            "back_to": back_to_of(src, request.headers.get("HX-Current-URL", "")),
            "hover": hover == "1", "ev": ev, "statuses": statuses, "completed": settings.completed_statuses,
            "today": today()})

    # ---------- Backups ----------
    def locked(fn, *args):
        with write_lock(settings.lock_path, timeout=60):
            return fn(*args)

    def back(url: str, msg: str) -> RedirectResponse:
        return RedirectResponse(f"{url}?msg={urlquote(msg)}", status_code=303)

    @app.get("/backups", response_class=HTMLResponse)
    def backups_page(request: Request):
        need_login(request)
        con = connect(settings.db_path)
        try:
            writes = recent_writes(con, 40)
        finally:
            con.close()
        return page(request, "backups.html", "", backups=list_backups(settings), writes=writes)

    @app.post("/backups/now")
    def backup_now(request: Request):
        need_login(request)
        try:
            dest = locked(run_backup, settings, datetime.now(settings.tz), "manual")
        except LockTimeout:
            return back("/backups", "Busy (another job is writing). Try again in a minute.")
        return back("/backups", f"Backup made: {dest.name}")

    @app.get("/backups/{name}", response_class=HTMLResponse)
    def backup_detail(request: Request, name: str):
        need_login(request)
        try:
            files = backup_files(settings, name)
        except RestoreError as e:
            return back("/backups", str(e))
        return page(request, "backup_detail.html", "", name=name, files=files, plan=None)

    @app.post("/backups/{name}/restore-file")
    def restore_one(request: Request, name: str, file: str = Form(...)):
        need_login(request)
        try:
            rel = locked(restore_file, settings, name, file, datetime.now(settings.tz))
        except (RestoreError, LockTimeout) as e:
            return back(f"/backups/{name}", f"Not restored: {e}")
        return back(f"/backups/{name}", f"Restored {rel} (the version before is kept in versions/).")

    @app.post("/backups/{name}/restore-db")
    def restore_database(request: Request, name: str, confirm: str = Form("")):
        need_login(request)
        if confirm != "yes":
            return back(f"/backups/{name}", "Tick the box to confirm restoring the database.")
        try:
            safety = locked(restore_db, settings, name, datetime.now(settings.tz))
        except (RestoreError, LockTimeout) as e:
            return back(f"/backups/{name}", f"Not restored: {e}")
        return back("/backups", f"Database restored from {name}. Safety backup: {safety.name}")

    @app.post("/backups/{name}/plan-tasknotes", response_class=HTMLResponse)
    def plan_folder(request: Request, name: str):
        need_login(request)
        try:
            plan = plan_restore_tasknotes(settings, name)
            files = backup_files(settings, name)
        except RestoreError as e:
            return back("/backups", str(e))
        return page(request, "backup_detail.html", "", name=name, files=files, plan=plan)

    @app.post("/backups/{name}/restore-tasknotes")
    def restore_folder(request: Request, name: str, confirm: str = Form("")):
        need_login(request)
        if confirm != "yes":
            return back(f"/backups/{name}", "Tick the box to confirm restoring the whole folder.")
        try:
            plan, safety = locked(restore_tasknotes, settings, name, datetime.now(settings.tz))
        except (RestoreError, LockTimeout) as e:
            return back(f"/backups/{name}", f"Not restored: {e}")
        return back("/backups", f"TaskNotes restored from {name}: {len(plan.overwrite)} overwritten, "
                                f"{len(plan.create)} created, {len(plan.delete)} deleted. Safety backup: {safety.name}")

    register_mail_routes(app, settings, templates, page, need_login)
    register_incoming_routes(app, settings, templates, page, need_login)
    register_edit_routes(app, settings, templates, page, need_login)
    register_internal_routes(app, settings)
    register_api_routes(app, settings)
    if mcp:
        app.add_middleware(MCPRoute, endpoint=mcp)

    @app.get("/favicon.ico")
    def favicon():                                   # browsers ask for it at the root, logged in or not
        return FileResponse(HERE / "static" / "icons" / "favicon.ico", media_type="image/x-icon")

    return app

