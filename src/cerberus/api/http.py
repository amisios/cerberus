"""The LLM tools over plain HTTP (/api/v1), for scripts and LLM tools without MCP.

`Authorization: Bearer <token>`: CERBERUS_READ_TOKEN reads; CERBERUS_DECIDE_TOKEN reads and makes the choices.
Without either token the API doesn't exist (404). Errors: 401 missing or wrong token, 403 a choice with the read
token, 400 `{"error": "..."}` for bad input or a choice that can't be made.

    GET  /api/v1/incoming?status=new&limit=50&offset=0     proposals (status: new, added, …, or all)
    GET  /api/v1/incoming/{id}                             one proposal
    GET  /api/v1/incoming/{id}/source                      the cleaned mail or chat text behind it
    GET  /api/v1/calendar?from=YYYY-MM-DD&to=YYYY-MM-DD    my calendar (at most 100 days)
    POST /api/v1/incoming/{id}/add      {"title": …, "date": …, "start_time": …, …}  (all optional: corrections)
    POST /api/v1/incoming/{id}/reject | already | dismiss | undo
    POST /api/v1/incoming/{id}/apply    {"entry_id": …, "action": "change"|"cancel", "occurrence": …, "date": …}
    POST /api/v1/mail/{id}/release
"""

from __future__ import annotations

import hmac

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ..config import Settings
from ..db import connect
from . import tools


def token_role(settings: Settings, header: str | None) -> str | None:
    """"decide", "read" or None. The decide token is checked first; an empty token never matches."""
    if not header or not header.startswith("Bearer "):
        return None
    given = header[len("Bearer "):].strip().encode()
    if settings.cerberus_decide_token and hmac.compare_digest(given, settings.cerberus_decide_token.encode()):
        return "decide"
    if settings.cerberus_read_token and hmac.compare_digest(given, settings.cerberus_read_token.encode()):
        return "read"
    return None


def api_enabled(settings: Settings) -> bool:
    return bool(settings.cerberus_read_token or settings.cerberus_decide_token)


def call_tool(settings: Settings, fn, **kwargs) -> dict:
    con = connect(settings.db_path)
    try:
        return fn(settings, con, **kwargs)
    finally:
        con.close()


def register_api_routes(app: FastAPI, settings: Settings) -> None:

    async def run(request: Request, fn, need: str = "read", **kwargs) -> JSONResponse:
        if not api_enabled(settings):
            return JSONResponse({"error": "not found"}, status_code=404)
        role = token_role(settings, request.headers.get("authorization"))
        if role is None:
            return JSONResponse({"error": "missing or wrong token"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        if need == "decide" and role != "decide":
            return JSONResponse({"error": "choices need the decide token"}, status_code=403)
        try:
            return JSONResponse(await run_in_threadpool(call_tool, settings, fn, **kwargs))
        except (tools.ToolError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    async def body(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @app.get("/api/v1/incoming")
    async def list_incoming(request: Request, status: str = "new", limit: str = "50", offset: str = "0"):
        return await run(request, tools.list_incoming, status=status, limit=limit, offset=offset)

    @app.get("/api/v1/incoming/{item_id}")
    async def get_proposal(request: Request, item_id: int):
        return await run(request, tools.get_proposal, id=item_id)

    @app.get("/api/v1/incoming/{item_id}/source")
    async def read_source(request: Request, item_id: int):
        return await run(request, tools.read_source, id=item_id)

    @app.get("/api/v1/calendar")
    async def calendar(request: Request):
        q = request.query_params
        return await run(request, tools.calendar, date_from=q.get("from", ""), date_to=q.get("to", ""))

    ADD_FIELDS = ("kind", "title", "date", "start_time", "end_time", "timezone", "location", "tags", "projects",
                  "people")
    APPLY_FIELDS = ("entry_id", "action", "occurrence", "date", "start_time", "end_time", "location")

    @app.post("/api/v1/incoming/{item_id}/add")
    async def add(request: Request, item_id: int):
        data = await body(request)
        return await run(request, tools.add, "decide", id=item_id, **{k: data[k] for k in ADD_FIELDS if k in data})

    @app.post("/api/v1/incoming/{item_id}/apply")
    async def apply(request: Request, item_id: int):
        data = await body(request)
        fields = {k: data[k] for k in APPLY_FIELDS if k in data}
        fields.setdefault("entry_id", "")
        return await run(request, tools.apply, "decide", id=item_id, **fields)

    for name, fn in (("reject", tools.reject), ("already", tools.already), ("dismiss", tools.dismiss),
                     ("undo", tools.undo)):
        def make(fn=fn):
            async def choice(request: Request, item_id: int):
                return await run(request, fn, "decide", id=item_id)
            return choice
        app.post(f"/api/v1/incoming/{{item_id}}/{name}", name=f"api_{name}")(make())

    @app.post("/api/v1/mail/{mail_id}/release")
    async def release(request: Request, mail_id: int):
        return await run(request, tools.release, "decide", mail_id=mail_id)
