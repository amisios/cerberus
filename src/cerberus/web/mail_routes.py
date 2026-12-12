"""Web: the Filter tab (Mail · Chats, M5) (every mail and how each step marked it, threads, your corrections)
and the Accounts tab (switch accounts on/off, default tag). Reads the database only; the worker
does the fetching and the model calls ("Check now" just sets a flag for it)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote as urlquote, urlencode

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from ..config import Settings
from ..db import connect, get_meta, set_meta, utc_iso
from ..llm.decide import load_questions, newest
from ..pipeline.rules import RESULTS
from ..read.store import attachment_rows, file_dir

QUESTION_ORDER = ["injection", "kind", "money", "importance", "appointment", "todo"]
LABELS = {"injection": "Hidden AI instructions", "kind": "Kind", "money": "Money", "importance": "Importance",
          "appointment": "Appointment", "todo": "To do"}


PERIODS = [("today", "Today"), ("yesterday", "Yesterday"), ("3", "3 days"), ("7", "7 days"), ("30", "30 days"),
           ("all", "All")]
SORTS = {"newest": "Newest first", "oldest": "Oldest first", "importance": "Most important first"}
ORDER = {"newest": "m.sent_at DESC", "oldest": "m.sent_at ASC",
         "importance": "imp.value IS NULL, imp.value DESC, m.sent_at DESC"}


def date_range(period: str, date_from: str, date_to: str, today: date) -> tuple[date | None, date | None, str]:
    """(first day, last day, period) in local dates; None = open. "7" = today and the 6 days before.
    Own dates (from/to) win over a preset; a reversed range is turned round."""
    def day(v: str) -> date | None:
        try:
            return date.fromisoformat(v) if v else None
        except ValueError:
            return None
    lo, hi = day(date_from), day(date_to)
    if lo or hi:
        if lo and hi and hi < lo:
            lo, hi = hi, lo
        return lo, hi, "custom"
    if period == "today":
        return today, today, period
    if period == "yesterday":
        return today - timedelta(days=1), today - timedelta(days=1), period
    if period == "all":
        return None, None, period
    n = int(period) if period.isdigit() and 1 <= int(period) <= 3660 else 7
    return today - timedelta(days=n - 1), today, str(n)


def _local(iso: str | None, tz, fmt: str = "%a %d %b %H:%M") -> str:
    if not iso:
        return "–"
    return datetime.fromisoformat(iso).astimezone(tz).strftime(fmt)


def question_options() -> dict[str, list[str]]:
    q = load_questions()["questions"]
    out = {}
    for qid in QUESTION_ORDER:
        spec = q.get(qid)
        if not spec:
            continue
        if spec["type"] == "noul":
            out[qid] = ["yes", "no"]
        elif spec["type"] == "choice":
            out[qid] = list(spec["criteria"])
        else:
            out[qid] = list(spec["criteria"])
    return out


def decisions_for(con: sqlite3.Connection, ids: list[int], qversion: int) -> dict[int, dict]:
    out: dict[int, dict] = {i: {} for i in ids}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        marks = ",".join("?" * len(part))
        # the newest answer per question (up to the current wording): later rows overwrite earlier ones
        for r in con.execute(f"SELECT * FROM decisions WHERE qversion<=? AND mail_id IN ({marks}) ORDER BY qversion",
                             (qversion, *part)):
            out[r["mail_id"]][r["question"]] = {"answer": r["answer"], "value": r["value"],
                                               "probs": json.loads(r["probs"]) if r["probs"] else None}
    return out


def labels_for(con: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {i: {} for i in ids}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        marks = ",".join("?" * len(part))
        for r in con.execute(f"SELECT * FROM labels WHERE mail_id IN ({marks})", part):
            out[r["mail_id"]][r["question"]] = r["answer"]
    return out


def model_answer(qid: str, d: dict | None, threshold: float) -> str | None:
    if not d:
        return None
    if qid == "injection":
        return "yes" if (d["value"] or 0) >= threshold else "no"
    return d["answer"]


def disagreement(con: sqlite3.Connection, qversion: int, threshold: float) -> list[tuple[str, int, int]]:
    rows = con.execute("SELECT l.question, l.answer AS label, d.answer, d.value FROM labels l JOIN decisions d "
                       f"ON d.mail_id=l.mail_id AND d.question=l.question AND d.qversion<=? AND {newest('d')}",
                       (qversion,)).fetchall()
    stats: dict[str, list[int]] = {}
    for r in rows:
        ans = model_answer(r["question"], {"answer": r["answer"], "value": r["value"]}, threshold)
        s = stats.setdefault(r["question"], [0, 0])
        s[0] += ans != r["label"]
        s[1] += 1
    return [(q, *stats[q]) for q in QUESTION_ORDER if q in stats]


def worker_status(con: sqlite3.Connection, tz) -> dict:
    blocked = get_meta(con, "batch_blocked") or ""
    alive = get_meta(con, "worker_alive")
    stale = (not alive) or datetime.now(timezone.utc) - datetime.fromisoformat(alive) > timedelta(minutes=5)
    since, _, doing = (get_meta(con, "worker_busy") or "").partition(" ")
    return {
        "busy": doing if not stale else "",                  # what the worker is doing now (its own words)
        "busy_since": _local(since, tz, "%H:%M") if doing else "",
        "last_fetch": _local(get_meta(con, "last_fetch"), tz),
        "last_batch": _local(get_meta(con, "last_batch"), tz),
        "next_batch": _local(get_meta(con, "next_batch"), tz),
        "waiting": con.execute("SELECT COUNT(*) FROM mails WHERE status='waiting'").fetchone()[0],
        "blocked": blocked.split(" ", 1)[1] if " " in blocked else "",
        "worker_running": not stale,
        "check_now": get_meta(con, "check_now") == "1",
    }


NETWORKS = {"whatsapp": "WhatsApp", "signal": "Signal"}
CHAT_KINDS = {"direct": "direct", "group": "group", "announcement": "channel"}


def register_mail_routes(app: FastAPI, settings: Settings, templates, page, need_login) -> None:
    tz = settings.tz

    def back(url: str, msg: str) -> RedirectResponse:
        url, _, frag = url.partition("#")                    # the message goes before a #part, or it's lost
        sep = "&" if "?" in url else "?"
        return RedirectResponse(f"{url}{sep}msg={urlquote(msg)}" + (f"#{frag}" if frag else ""), status_code=303)

    def chat_day_page(request: Request, con: sqlite3.Connection, m: sqlite3.Row, qv: int):
        from ..chats.context import chat_of, context_messages, new_window
        from ..chats.fetch import day_messages
        from ..chats.render import message_line
        chat = chat_of(con, m)
        start, end = new_window(m, settings)
        lines = [message_line(r, tz) for r in day_messages(con, m["chat_id"], start, end)]
        context = [message_line(r, tz) for r in context_messages(con, settings, m["chat_id"], start)]
        dec = decisions_for(con, [m["id"]], qv)
        lab = labels_for(con, [m["id"]])[m["id"]]
        proposals = con.execute("SELECT id, title, status FROM incoming WHERE mail_id=? ORDER BY id", (m["id"],)).fetchall()
        link = (f"{settings.message_archiver_public_url}/chat/{m['chat_id']}"
                if settings.message_archiver_public_url else "")
        window = f"{start.astimezone(tz):%a %d %b %H:%M} – {end.astimezone(tz):%a %d %b %H:%M}"
        return page(request, "chat_day.html", "mailfilter", m=m, chat=chat, lines=lines, context=context, dec=dec,
                    lab=lab, proposals=proposals, archiver_link=link, window=window,
                    day_label=date.fromisoformat(m["chat_day"]).strftime("%a %d %b %Y"),
                    signals=json.loads(m["signals"] or "{}"), options=question_options(), labels=LABELS,
                    threshold=settings.injection_threshold, model_answer=model_answer, networks=NETWORKS,
                    kinds=CHAT_KINDS, keep_months=settings.keep_text_months)

    @app.get("/mail", response_class=HTMLResponse)
    def mail_list(request: Request, result: str = "", account: str = "", kind: str = "", money: str = "",
                  q: str = "", period: str = "7", sort: str = "newest", days: str = "", src: str = "mail",
                  date_from: str = Query("", alias="from"), date_to: str = Query("", alias="to")):
        need_login(request)
        src = "chats" if src == "chats" else "mail"
        row_kind = "chat" if src == "chats" else "mail"
        qv = load_questions()["version"]
        sort = sort if sort in SORTS else "newest"
        lo, hi, period = date_range(days or period, date_from, date_to, datetime.now(tz).date())
        # the period, as UTC bounds on sent_at (local days: from midnight to midnight)
        span, span_args = [], []
        span.append("m.kind=?")
        span_args.append(row_kind)
        if lo:
            span.append("m.sent_at >= ?")
            span_args.append(utc_iso(datetime.combine(lo, time(0), tz)))
        if hi:
            span.append("m.sent_at < ?")
            span_args.append(utc_iso(datetime.combine(hi + timedelta(days=1), time(0), tz)))
        con = connect(settings.db_path)
        try:
            where, args = list(span), list(span_args)
            if result == "waiting":
                where.append("m.status='waiting'")
            elif result == "duplicate":
                where.append("m.status='duplicate'")
            elif result in RESULTS:
                where.append("m.result=?")
                args.append(result)
            else:
                where.append("m.status<>'duplicate'")
            if account.isdigit() and src == "mail":
                where.append("m.account_id=?")
                args.append(int(account))
            elif account and src == "chats":
                where.append("(c.network || ':' || COALESCE(c.account, '')) = ?")
                args.append(account)
            if q.strip():
                where.append("(m.subject LIKE ? OR m.from_addr LIKE ? OR m.from_name LIKE ?)")
                args += [f"%{q.strip()}%"] * 3
            for qid, val in (("kind", kind), ("money", money)):
                if val:
                    where.append(f"EXISTS (SELECT 1 FROM decisions d WHERE d.mail_id=m.id AND {newest('d')} "
                                 f"AND d.question='{qid}' AND d.answer=?)")
                    args.append(val)
            rows = con.execute(
                "SELECT m.*, a.name AS account_name, a.address AS account_address, c.network AS chat_network, "
                "c.account AS chat_account, c.kind AS chat_kind FROM mails m "
                "LEFT JOIN accounts a ON a.id=m.account_id LEFT JOIN chats c ON c.id=m.chat_id "
                f"LEFT JOIN decisions imp ON imp.mail_id=m.id AND imp.question='importance' AND {newest('imp')} "
                f"WHERE {' AND '.join(where)} ORDER BY {ORDER[sort]} LIMIT 1000", args).fetchall()
            ids = [r["id"] for r in rows]
            dec = decisions_for(con, ids, qv)
            lab = labels_for(con, ids)
            counts = dict(con.execute("SELECT COALESCE(CASE WHEN status IN ('waiting','duplicate') THEN status "
                                      "ELSE result END, status), COUNT(*) FROM mails m "
                                      f"WHERE {' AND '.join(span) or '1'} GROUP BY 1", span_args).fetchall())
            if src == "chats":
                accounts = [{"id": f"{r[0]}:{r[1] or ''}", "name": f"{NETWORKS.get(r[0], r[0])} · {r[1] or '?'}"}
                            for r in con.execute("SELECT DISTINCT network, account FROM chats ORDER BY 1, 2")]
            else:
                accounts = con.execute("SELECT * FROM accounts ORDER BY name").fetchall()
            first = con.execute("SELECT MIN(sent_at) FROM mails WHERE kind=?", (row_kind,)).fetchone()[0]
            status = worker_status(con, tz)
            disagree = disagreement(con, qv, settings.injection_threshold)
        finally:
            con.close()
        # links keep every other filter; only what's named changes
        keep = {"src": "" if src == "mail" else src, "result": result, "account": account, "kind": kind,
                "money": money, "q": q.strip(),
                "period": "" if period in ("custom", "7") else period, "sort": "" if sort == "newest" else sort,
                "from": lo.isoformat() if period == "custom" and lo else "",
                "to": hi.isoformat() if period == "custom" and hi else ""}

        def link(**changes) -> str:
            params = dict(keep)
            for k, v in changes.items():
                params[{"date_from": "from", "date_to": "to"}.get(k, k)] = v
            if changes.get("period"):                      # a preset replaces own dates
                params["from"] = params["to"] = ""
            if params.get("period") == "7":
                params["period"] = ""
            return "/mail?" + urlencode({k: v for k, v in params.items() if v})

        def day_label(d: date) -> str:
            return f"{d:%a} {d.day} {d:%b %Y}"
        span_text = (("all chats" if src == "chats" else "all mail") if not (lo or hi) else
                     f"{day_label(lo) if lo else 'the first mail'} – {day_label(hi) if hi else 'today'}")
        ctx = dict(rows=rows, dec=dec, lab=lab, counts=counts, accounts=accounts, status=status,
                   disagree=disagree, options=question_options(),
                   f=dict(src=src, result=result, account=account, kind=kind, money=money, q=q, period=period,
                          sort=sort,
                          date_from=keep["from"], date_to=keep["to"]),    # only own dates fill the boxes
                   periods=PERIODS, sorts=SORTS, link=link, span_text=span_text,
                   first_mail=_local(first, tz, "%a %d %b %Y") if first else "",
                   threshold=settings.injection_threshold, local=lambda v: _local(v, tz), labels=LABELS,
                   results=RESULTS, networks=NETWORKS, chat_kinds=CHAT_KINDS,
                   signals_of=lambda r: json.loads(r["signals"] or "{}"),
                   chat_day_label=lambda d: date.fromisoformat(d).strftime("%a %d %b") if d else "")
        return page(request, "mail.html", "mailfilter", **ctx)

    @app.post("/mail/check-now")
    def check_now(request: Request):
        need_login(request)
        con = connect(settings.db_path)
        try:
            set_meta(con, "check_now", "1")
        finally:
            con.close()
        return back("/mail", "Asked the worker to fetch mail and chats (up to now) and check them. It starts within "
                             "a minute, if the LLM server is free.")

    @app.get("/mail/{mail_id}", response_class=HTMLResponse)
    def mail_detail(request: Request, mail_id: int):
        need_login(request)
        qv = load_questions()["version"]
        con = connect(settings.db_path)
        try:
            m = con.execute("SELECT m.*, a.name AS account_name, a.address AS account_address FROM mails m "
                            "LEFT JOIN accounts a ON a.id=m.account_id WHERE m.id=?", (mail_id,)).fetchone()
            if not m:
                return back("/mail", f"Mail #{mail_id} not found.")
            if m["kind"] == "chat":
                return chat_day_page(request, con, m, qv)
            if m["kind"] == "file":
                return file_page(request, con, m, qv)
            thread = con.execute("SELECT * FROM mails WHERE thread_key=? AND status<>'duplicate' ORDER BY sent_at",
                                 (m["thread_key"],)).fetchall() if m["thread_key"] else [m]
            if not any(t["id"] == m["id"] for t in thread):
                thread = [*thread, m]
            dec = decisions_for(con, [t["id"] for t in thread], qv)
            lab = labels_for(con, [m["id"]])[m["id"]]
            dups = con.execute("SELECT id, account_id, folder FROM mails WHERE duplicate_of=?", (mail_id,)).fetchall()
            read = attachment_rows(con, mail_id)
        finally:
            con.close()
        link = f"{settings.mail_archiver_public_url}/Emails/Details/{m['id']}" if settings.mail_archiver_public_url else ""
        return page(request, "mail_detail.html", "mailfilter", m=m, thread=thread, dec=dec, lab=lab, dups=dups,
                    signals=json.loads(m["signals"] or "{}"), flags=json.loads(m["flags"] or "{}"),
                    to=json.loads(m["to_addrs"] or "[]"), cc=json.loads(m["cc_addrs"] or "[]"),
                    attachments=json.loads(m["attachments"] or "[]"), options=question_options(), labels=LABELS,
                    threshold=settings.injection_threshold, local=lambda v: _local(v, tz, "%a %d %b %Y %H:%M"),
                    archiver_link=link, model_answer=model_answer, read=read)

    def file_page(request: Request, con: sqlite3.Connection, m: sqlite3.Row, qv: int):
        """M6: a photo, PDF or album I sent to the bot: the pages, what the reader saw, the filter's answers."""
        dec = decisions_for(con, [m["id"]], qv)
        lab = labels_for(con, [m["id"]])[m["id"]]
        proposals = con.execute("SELECT id, title, status FROM incoming WHERE mail_id=? ORDER BY id", (m["id"],)).fetchall()
        read = attachment_rows(con, m["id"])
        folder = file_dir(settings, m["id"])
        pages = {r["n"]: [p for p in range(1, (r["pages"] or 0) + 1) if (folder / f"page-{r['n']}-{p}.jpg").exists()]
                 for r in read}
        return page(request, "file_detail.html", "mailfilter", m=m, dec=dec, lab=lab, proposals=proposals, read=read,
                    pages=pages, signals=json.loads(m["signals"] or "{}"), options=question_options(),
                    labels=LABELS, threshold=settings.injection_threshold, model_answer=model_answer,
                    keep_months=settings.keep_text_months, local=lambda v: _local(v, tz, "%a %d %b %Y %H:%M"))

    @app.get("/mail/{mail_id}/page/{n}/{p}")
    def file_page_image(request: Request, mail_id: int, n: int, p: int):
        """A page of a file I sent, as the reader saw it (a JPEG Cerberus made; never the original file)."""
        need_login(request)
        path = file_dir(settings, mail_id) / f"page-{n}-{p}.jpg"
        if mail_id >= 0 or not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/mail/{mail_id}/labels")
    async def save_labels(request: Request, mail_id: int):
        need_login(request)
        form = await request.form()
        opts = question_options()
        now = utc_iso(datetime.now(timezone.utc))
        con = connect(settings.db_path)
        try:
            for qid, allowed in opts.items():
                val = str(form.get(qid, ""))
                if val in allowed:
                    con.execute("INSERT INTO labels(mail_id, question, answer, at) VALUES (?,?,?,?) "
                                "ON CONFLICT(mail_id, question) DO UPDATE SET answer=excluded.answer, at=excluded.at",
                                (mail_id, qid, val, now))
                elif val == "":
                    con.execute("DELETE FROM labels WHERE mail_id=? AND question=?", (mail_id, qid))
            con.commit()
        finally:
            con.close()
        keep = "?from=incoming" if form.get("from") == "incoming" else ""   # the page's "←" still says Incoming
        return back(f"/mail/{mail_id}{keep}", "Your corrections are saved.")

    @app.get("/accounts", response_class=HTMLResponse)
    def accounts_page(request: Request, chats: str = "", q: str = ""):
        need_login(request)
        con = connect(settings.db_path)
        try:
            since = utc_iso(datetime.now(timezone.utc) - timedelta(days=7))
            rows = con.execute("SELECT a.*, (SELECT COUNT(*) FROM mails m WHERE m.account_id=a.id AND m.sent_at>=? "
                               "AND m.status<>'duplicate') AS week FROM accounts a ORDER BY a.name, a.id",
                               (since,)).fetchall()
            # chats: active in the last 30 days (or all), searchable
            where, args = [], []
            if chats != "all":
                where.append("c.last_message >= ?")
                args.append((datetime.now(timezone.utc) - timedelta(days=30)).isoformat())
            if q.strip():
                where.append("c.name LIKE ?")
                args.append(f"%{q.strip()}%")
            chat_rows = con.execute(
                "SELECT c.*, (SELECT COUNT(*) FROM mails m WHERE m.kind='chat' AND m.chat_id=c.id) AS days FROM chats c "
                + (f"WHERE {' AND '.join(where)} " if where else "") + "ORDER BY c.last_message DESC LIMIT 500",
                args).fetchall()
            chat_total = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            status = worker_status(con, tz)
        finally:
            con.close()
        return page(request, "accounts.html", "accounts", accounts=rows, status=status, chats=chat_rows,
                    chat_total=chat_total, show_all=chats == "all", q=q, networks=NETWORKS, chat_kinds=CHAT_KINDS,
                    # not the token: on the server only the worker gets it (compose.yaml), the web part never
                    chats_set_up=bool(settings.message_archiver_url) or chat_total > 0,
                    local=lambda v: _local(v, tz, "%d %b %Y %H:%M"))

    @app.post("/chats/{chat_id}")
    async def update_chat(request: Request, chat_id: int):
        need_login(request)
        form = await request.form()
        con = connect(settings.db_path)
        try:
            con.execute("UPDATE chats SET enabled=? WHERE id=?", (1 if form.get("enabled") == "1" else 0, chat_id))
            con.commit()
        finally:
            con.close()
        # back to the same list (all chats or the last 30 days, the search); the page keeps its place by itself
        q = str(form.get("q", ""))
        params = [p for p in ("chats=all" if form.get("chats") == "all" else "", f"q={urlquote(q)}" if q else "") if p]
        return back("/accounts" + (f"?{'&'.join(params)}" if params else ""), "Saved.")

    @app.post("/accounts/{account_id}")
    async def update_account(request: Request, account_id: int):
        need_login(request)
        form = await request.form()
        enabled = 1 if form.get("enabled") == "1" else 0
        tag = str(form.get("default_tag", "")).strip().lstrip("#")[:40]
        if tag and not all(c.isalnum() or c in "-_/" for c in tag):
            return back("/accounts", "A tag may only contain letters, digits, - _ and /.")
        con = connect(settings.db_path)
        try:
            con.execute("UPDATE accounts SET enabled=?, default_tag=? WHERE id=?", (enabled, tag or None, account_id))
            con.commit()
        finally:
            con.close()
        return back("/accounts", "Saved.")
