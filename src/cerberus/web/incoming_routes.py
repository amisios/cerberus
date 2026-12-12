"""Web: the Incoming tab. Proposals from mail (model or invitation) wait here; nothing is in TaskNotes
until you press Add. Each item can be edited before adding; overlaps with TaskNotes (and with other
proposals) are shown; Reject and "Already in calendar" are remembered. Repeats and proposals replaced by a
later mail of the same conversation are kept under "All" and can be brought back with Undo.

The choices themselves live in `incoming/actions.py` (the bot and LLM tools make the same ones, M8)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from urllib.parse import quote as urlquote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..db import connect
from ..incoming import actions
from ..incoming.actions import NotAdded, apply_candidates, overlaps, source_of  # noqa: F401  (source_of: tests)
from ..llm.decide import load_questions
from ..tasknotes import agenda
from ..tasknotes import recurrence
from ..people import people_of
from ..tasknotes.reader import read_tasks

COMMON_ZONES = ["Europe/Berlin", "Europe/Athens", "Europe/London", "UTC", "America/New_York", "America/Chicago",
                "America/Los_Angeles", "Asia/Tokyo"]


def register_incoming_routes(app: FastAPI, settings: Settings, templates, page, need_login) -> None:

    def back(msg: str, show: str = "new") -> RedirectResponse:
        """Back to Incoming, on the tab the press came from (Waiting or All)."""
        show = show if show in ("new", "all") else "new"
        return RedirectResponse(f"/incoming?show={show}&msg={urlquote(msg)}", status_code=303)

    @app.get("/incoming", response_class=HTMLResponse)
    def incoming_page(request: Request, show: str = "new"):
        need_login(request)
        qv = load_questions()["version"]
        con = connect(settings.db_path)
        try:
            where = "" if show == "all" else "WHERE i.status='new'"
            rows = con.execute(
                "SELECT i.*, m.subject, m.from_name, m.from_addr, m.sent_at, m.result AS mail_result, "
                "m.result_reason AS mail_reason, m.kind AS mail_kind, m.chat_day, m.n_messages, "
                "a.name AS account_name, a.address AS account_address, c.network AS chat_network, "
                "c.account AS chat_account FROM incoming i LEFT JOIN mails m ON m.id=i.mail_id "
                f"LEFT JOIN accounts a ON a.id=m.account_id LEFT JOIN chats c ON c.id=m.chat_id {where} "
                "ORDER BY i.status<>'new', i.date IS NULL, i.date, i.start_time LIMIT 500").fetchall()
            dec = {}
            for r in rows:
                if r["mail_id"] and r["mail_id"] not in dec:
                    dec[r["mail_id"]] = {d["question"]: d for d in con.execute(
                        "SELECT question, answer, value FROM decisions WHERE mail_id=? AND qversion<=? "
                        "ORDER BY qversion", (r["mail_id"], qv))}          # the newest answers win
            waiting = [r["id"] for r in rows if r["status"] == "new"]
            earlier: dict[int, list[sqlite3.Row]] = {}
            if waiting:
                for e in con.execute("SELECT id, title, date, start_time, end_time, replaced_by FROM incoming "
                                     f"WHERE status='replaced' AND replaced_by IN ({','.join('?' * len(waiting))}) "
                                     "ORDER BY id", waiting):
                    earlier.setdefault(e["replaced_by"], []).append(e)
            counts = dict(con.execute("SELECT status, COUNT(*) FROM incoming GROUP BY status").fetchall())
            account_tags = sorted({r[0] for r in con.execute("SELECT default_tag FROM accounts WHERE default_tag<>''")
                                   if r[0]})
        finally:
            con.close()
        tasks = read_tasks(settings).tasks
        new_rows = [r for r in rows if r["status"] == "new"]
        ov = {r["id"]: overlaps(r, tasks, new_rows, settings) for r in rows if r["status"] == "new"}
        tags = sorted(set(agenda.all_tags(tasks, settings)) | set(account_tags), key=str.lower)
        projects = agenda.all_projects(tasks)
        # M7: suggestions — the people in TaskNotes entries and in the waiting proposals
        people = sorted(set(agenda.all_people(tasks)) | {p for r in rows if r["status"] == "new" for p in people_of(r)},
                        key=str.lower)
        zones = list(COMMON_ZONES)
        for r in rows:
            if r["timezone"] and r["timezone"] not in zones:
                zones.append(r["timezone"])
        return page(request, "incoming.html", "incoming", rows=rows, dec=dec, ov=ov, earlier=earlier, counts=counts,
                    show=show,
                    zones=zones, tags=tags, projects=projects, people=people, people_of=people_of,
                    default_tz=settings.tz_default,
                    undoable=actions.UNDOABLE, labels=actions.LABELS,
                    local=lambda v: datetime.fromisoformat(v).astimezone(settings.tz).strftime("%a %d %b %H:%M")
                    if v else "", threshold=settings.injection_threshold)

    @app.post("/incoming/{item_id}/add")
    def add(request: Request, item_id: int, kind: str = Form("event"), title: str = Form(""), day: str = Form(""),
            start: str = Form(""), end: str = Form(""), tz: str = Form(""), location: str = Form(""),
            tags: str = Form(""), projects: str = Form(""), people: str = Form(""), body: str = Form(""),
            show: str = Form("new")):
        need_login(request)
        try:
            rel = actions.add(settings, item_id, by="web", kind=kind, title=title, day=day, start=start, end=end,
                              tz=tz, location=location, tags=tags, projects=projects, people=people, body=body)
        except NotAdded as e:
            return back(str(e), show)
        return back(f"Added to TaskNotes: {rel}", show)

    def _choice(fn, item_id: int, msg: str, show: str) -> RedirectResponse:
        try:
            fn(settings, item_id, by="web")
        except NotAdded as e:
            return back(str(e), show)
        return back(msg, show)

    @app.post("/incoming/{item_id}/reject")
    def reject(request: Request, item_id: int, show: str = Form("new")):
        need_login(request)
        return _choice(actions.reject, item_id, "Rejected. It won't come back.", show)

    @app.post("/incoming/{item_id}/already")
    def already(request: Request, item_id: int, show: str = Form("new")):
        need_login(request)
        return _choice(actions.already, item_id, "Marked as already in the calendar.", show)

    @app.post("/incoming/{item_id}/dismiss")
    def dismiss(request: Request, item_id: int, show: str = Form("new")):
        need_login(request)
        return _choice(actions.dismiss, item_id, "Dismissed.", show)

    @app.post("/incoming/{item_id}/undo")
    def undo(request: Request, item_id: int):
        need_login(request)
        try:
            msg = actions.undo(settings, item_id, by="web")
        except NotAdded as e:
            msg = str(e)
        return back(msg, show="all")

    @app.get("/incoming/{item_id}/apply", response_class=HTMLResponse)
    def apply_form(request: Request, item_id: int):
        need_login(request)
        con = connect(settings.db_path)
        try:
            it = actions.get(con, item_id)
            if not it or it["status"] != "new" or it["kind"] != "change":
                return back("This change was already handled.")
            tasks = read_tasks(settings).tasks
            cands = apply_candidates(settings, con, it, tasks)
        finally:
            con.close()
        raw = json.loads(it["raw"] or "{}")
        return page(request, "apply.html", "incoming", it=it, cands=cands, cancelled=bool(raw.get("cancelled")),
                    describe=recurrence.describe, event_tag=settings.event_tag, today=datetime.now(settings.tz).date())

    @app.post("/incoming/{item_id}/apply")
    async def apply_post(request: Request, item_id: int):
        need_login(request)
        form = await request.form()
        tid = str(form.get("target", ""))
        try:
            rel, done = actions.apply(
                settings, item_id, by="web", target=tid, action=str(form.get("action", "change")),
                occurrence=str(form.get(f"occ_{tid}", "")) or None, day=str(form.get("day", "")) or None,
                start=str(form.get("start", "")), end=str(form.get("end", "")),
                location=str(form.get("location", "")), expected_hash=str(form.get(f"hash_{tid}", "")) if tid else None)
        except NotAdded as e:
            if "already handled" in str(e):
                return back(str(e))
            return RedirectResponse(f"/incoming/{item_id}/apply?msg={urlquote(str(e))}", status_code=303)
        return back(f"Applied to {rel}: {done}")

    @app.post("/mail/{mail_id}/release")
    def release(request: Request, mail_id: int, came_from: str = Form("", alias="from")):
        need_login(request)
        try:
            actions.release(settings, mail_id, by="web")
            msg = "Released: the worker fills in the fields at its next run (or press Check now)."
        except NotAdded as e:
            msg = str(e)
        keep = "from=incoming&" if came_from == "incoming" else ""         # the page's "←" still says Incoming
        return RedirectResponse(f"/mail/{mail_id}?{keep}msg=" + urlquote(msg), status_code=303)
