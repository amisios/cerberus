"""The web part's internal API for the bot (M4). The bot has no database and no vault; it asks here.

Every request needs `Authorization: Bearer <INTERNAL_API_KEY>`; without INTERNAL_API_KEY the API doesn't exist
(404). Answers carry only code-made text (agenda) and checked proposal fields, never mail text.
"""

from __future__ import annotations

import hmac
import json
from datetime import datetime, timedelta

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile

from ..config import Settings
from ..db import connect, get_meta, set_meta, utc_iso
from ..pipeline.chat_jobs import create_job, proposal
from ..pipeline.file_jobs import create_file_job, reread
from ..tasknotes.agenda import agenda_text
from ..tasknotes.reader import read_tasks
from ..incoming import actions
from ..incoming.actions import NotAdded
from ..incoming.summary import morning_part, review_next

MORNING_LATE = timedelta(hours=3)     # a morning message more than 3 h late isn't sent any more that day


def register_internal_routes(app: FastAPI, settings: Settings) -> None:

    def auth(request: Request) -> None:
        key = settings.internal_api_key
        if not key:
            raise HTTPException(404)
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {key}".encode()):
            raise HTTPException(401)

    def today():
        return datetime.now(settings.tz).date()

    def waiting_count(con) -> int:
        return con.execute("SELECT COUNT(*) FROM incoming WHERE status='new'").fetchone()[0]

    @app.get("/internal/agenda")
    def agenda(request: Request, which: str = "today"):
        auth(request)
        start, days = {"today": (today(), 1), "tomorrow": (today() + timedelta(days=1), 1),
                       "week": (today(), 7)}.get(which, (today(), 1))
        return {"text": agenda_text(read_tasks(settings).tasks, start, days, settings, today())}

    @app.get("/internal/review/next")
    def review(request: Request, later: str = "", first: int | None = None):
        """Going through Incoming in the bot: the next waiting proposal (not one set aside with Later), or `first`."""
        auth(request)
        aside = {int(x) for x in later.split(",") if x.strip().isdigit()}
        con = connect(settings.db_path)
        try:
            return review_next(con, settings, aside, read_tasks(settings).tasks, first)
        finally:
            con.close()

    @app.get("/internal/incoming-count")
    def incoming_count(request: Request):
        auth(request)
        con = connect(settings.db_path)
        try:
            return {"waiting": waiting_count(con)}
        finally:
            con.close()

    @app.post("/internal/chat")
    async def chat(request: Request):
        auth(request)
        body = await request.json()
        sent = body.get("sent_at")
        corrects = body.get("corrects")
        con = connect(settings.db_path)
        try:
            if corrects:
                old = con.execute("SELECT * FROM incoming WHERE id=?", (int(corrects),)).fetchone()
                if old is not None and old["status"] != "new":
                    # handled already (on the web page, by the LLM, …): a correction would make a second proposal
                    return {"ok": False, "error": "That proposal was already handled.", "proposal": proposal(old)}
            job = create_job(con, str(body.get("text") or ""), forwarded=bool(body.get("forwarded")),
                             sent_at=datetime.fromisoformat(sent) if sent else None,
                             corrects=int(corrects) if corrects else None)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        finally:
            con.close()
        return {"ok": True, "job": job}

    @app.post("/internal/upload")
    async def upload(request: Request, files: list[UploadFile] = File(...), caption: str = Form(""),
                     forwarded: str = Form(""), sent_at: str = Form("")):
        """M6: a photo, a PDF or an album I sent to the bot → a file item and a job (the worker reads it)."""
        auth(request)
        limit = settings.read_max_file_mb * 1_000_000
        data = []
        for f in files[:settings.read_max_pages + 1]:
            body = await f.read(limit + 1)
            data.append((f.filename or "", body))
        con = connect(settings.db_path)
        try:
            job = create_file_job(settings, con, data, caption=caption, forwarded=forwarded in ("1", "true"),
                                  sent_at=datetime.fromisoformat(sent_at) if sent_at else None)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        finally:
            con.close()
        return {"job": job}

    @app.post("/internal/files/{job_id}/release")
    def release_file(request: Request, job_id: int):
        """M6: "Read anyway" for a file the filter held back or found nothing in."""
        auth(request)
        con = connect(settings.db_path)
        try:
            job = con.execute("SELECT * FROM jobs WHERE id=? AND kind='file'", (job_id,)).fetchone()
            if job is None:
                raise HTTPException(404, "no such file")
            try:
                actions.release(settings, job["mail_id"], by="bot")
            except NotAdded as e:
                return {"ok": False, "error": str(e)}
            reread(con, job_id)
            return {"ok": True}
        finally:
            con.close()

    @app.get("/internal/updates")
    def updates(request: Request):
        """Jobs the bot hasn't shown yet: finished ones with their proposals, and waiting ones with the reason."""
        auth(request)
        con = connect(settings.db_path)
        try:
            out = []
            for j in con.execute("SELECT * FROM jobs WHERE kind IN ('chat', 'file') AND notified=0 "
                                 "ORDER BY id").fetchall():
                ids = json.loads(j["result"] or "{}").get("items") or []
                rows = con.execute(f"SELECT * FROM incoming WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id",
                                   ids).fetchall() if ids else []
                out.append({"job": j["id"], "kind": j["kind"], "status": j["status"], "note": j["note"],
                            "created_at": j["created_at"], "proposals": [proposal(r) for r in rows],
                            "corrects": json.loads(j["input"]).get("corrects")})
            return {"jobs": out, "worker_alive": get_meta(con, "worker_alive")}
        finally:
            con.close()

    @app.post("/internal/jobs/{job_id}/seen")
    def seen(request: Request, job_id: int):
        auth(request)
        con = connect(settings.db_path)
        try:
            con.execute("UPDATE jobs SET notified=1 WHERE id=? AND status<>'waiting'", (job_id,))
            con.commit()
        finally:
            con.close()
        return {"ok": True}

    def _row(con, item_id: int):
        row = con.execute("SELECT * FROM incoming WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "no such proposal")
        return row

    @app.post("/internal/incoming/{item_id}/add")
    def add(request: Request, item_id: int):
        auth(request)
        con = connect(settings.db_path)
        try:
            r = _row(con, item_id)
        finally:
            con.close()
        try:
            rel = actions.add(settings, item_id, by="bot", kind=r["kind"] if r["kind"] in ("event", "task") else "event")
        except NotAdded as e:
            con = connect(settings.db_path)
            try:
                return {"ok": False, "error": str(e), "proposal": proposal(_row(con, item_id))}
            finally:
                con.close()
        con = connect(settings.db_path)
        try:
            return {"ok": True, "path": rel, "proposal": proposal(_row(con, item_id))}
        finally:
            con.close()

    def _decide(item_id: int, fn) -> dict:
        """A choice from the bot's review (by the bot, as on the web page); a proposal handled meanwhile says so."""
        con = connect(settings.db_path)
        try:
            _row(con, item_id)
        finally:
            con.close()
        try:
            out = {"ok": True, "message": fn(settings, item_id, by="bot") or ""}
        except NotAdded as e:
            out = {"ok": False, "error": str(e)}
        con = connect(settings.db_path)
        try:
            return {**out, "proposal": proposal(_row(con, item_id))}
        finally:
            con.close()

    @app.post("/internal/incoming/{item_id}/already")
    def already(request: Request, item_id: int):
        auth(request)
        return _decide(item_id, actions.already)

    @app.post("/internal/incoming/{item_id}/dismiss")
    def dismiss(request: Request, item_id: int):
        auth(request)
        return _decide(item_id, actions.dismiss)

    @app.post("/internal/incoming/{item_id}/undo")
    def undo(request: Request, item_id: int):
        auth(request)
        return _decide(item_id, actions.undo)

    @app.post("/internal/incoming/states")
    async def states(request: Request):
        """What became of the proposals the bot showed (it updates its messages when one is handled elsewhere)."""
        auth(request)
        ids = [int(i) for i in ((await request.json()).get("ids") or [])[:500]]
        con = connect(settings.db_path)
        try:
            rows = con.execute(f"SELECT * FROM incoming WHERE id IN ({','.join('?' * len(ids))})",
                               ids).fetchall() if ids else []
            return {"proposals": [proposal(r) for r in rows]}
        finally:
            con.close()

    @app.post("/internal/incoming/{item_id}/cancel")
    def cancel(request: Request, item_id: int):
        auth(request)
        con = connect(settings.db_path)
        try:
            _row(con, item_id)
        finally:
            con.close()
        try:
            actions.reject(settings, item_id, by="bot")
            ok = True
        except NotAdded:
            ok = False
        con = connect(settings.db_path)
        try:
            return {"ok": ok, "proposal": proposal(_row(con, item_id))}
        finally:
            con.close()

    @app.post("/internal/morning/claim")
    def morning_claim(request: Request):
        """The morning message, once a day from MORNING_AT on (not if switched off, not more than 3 h late)."""
        auth(request)
        now = datetime.now(settings.tz)
        at = datetime.combine(now.date(), settings.morning_at, settings.tz)
        con = connect(settings.db_path)
        try:
            if get_meta(con, "morning_off") == "1" or now < at or get_meta(con, "morning_sent") == now.date().isoformat():
                return {"text": None}
            set_meta(con, "morning_sent", now.date().isoformat())
            if now - at > MORNING_LATE:
                return {"text": None}
            waiting = waiting_count(con)
            last_morning = get_meta(con, "morning_llm_since")      # when the last morning message went out
            incoming = morning_part(con, settings, last_morning)
            llm = actions.llm_summary(con, last_morning)
            set_meta(con, "morning_llm_since", utc_iso(now))
        finally:
            con.close()
        text = "Good morning!\n\n" + agenda_text(read_tasks(settings).tasks, now.date(), 1, settings, now.date())
        if incoming:
            text += f"\n\n{incoming}"
        if llm:
            text += f"\n{llm}"
        return {"text": text, "waiting": waiting}

    @app.post("/internal/morning")
    async def morning_switch(request: Request):
        auth(request)
        on = bool((await request.json()).get("on"))
        con = connect(settings.db_path)
        try:
            set_meta(con, "morning_off", "" if on else "1")
        finally:
            con.close()
        return {"on": on, "at": settings.morning_at.strftime("%H:%M")}
