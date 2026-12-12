"""M6: photos and PDFs — mail attachments read before the filter, files I send to the bot, the file page,
Read anyway, retention. Made-up files only; the models are fakes."""

import io
import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cerberus.api import tools
from cerberus.bot.api import ApiError, CerberusApi
from cerberus.bot.bot import Bot
from cerberus.bot.texts import FILE_HELD, READ_ANYWAY
from cerberus.db import connect, utc_iso
from cerberus.incoming import actions
from cerberus.llm.router import LLMError
from cerberus.mail.fetch import fetch_new
from cerberus.pipeline.batch import run_batch, waiting_count
from cerberus.pipeline.extract_batch import candidate_count, run_extract
from cerberus.pipeline.file_jobs import run_file_jobs
from cerberus.pipeline.retention import purge_old_texts
from cerberus.read.store import file_dir, mail_files, run_read
from cerberus.web.app import create_app

from mailfakes import FakeArchiver, FakeRouter, answers, mail
from test_m3 import ACCOUNTS
from test_m4 import KEY, OWNER, FakeTG, _msg, _press, api  # noqa: F401  (api: the fixture)

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
LETTER = "Bürgeramt Nord\nTerminbestätigung: Dienstag, 15.12.2026 um 10:40 Uhr, Raum 2.012"
ITEM = {"type": "event", "title": "Appointment at the Bürgeramt", "date": "2026-12-15", "start_time": "10:40",
        "end_time": None, "location": "Bürgeramt Nord", "timezone": None, "cancelled": False}


def png(w=600, h=400, noise=False) -> bytes:
    img = Image.effect_noise((w, h), 80).convert("RGB") if noise else Image.new("RGB", (w, h), (240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def pdf(pages=1) -> bytes:
    imgs = [Image.new("RGB", (595, 842), (255, 255, 255)) for _ in range(pages)]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:], resolution=72)
    return buf.getvalue()


def with_files(m: dict, files: list[tuple[str, str, bytes]]) -> dict:
    """A made-up mail with attachments: the archiver's list and the original (EML) that holds the bytes."""
    msg = EmailMessage()
    msg["Message-ID"], msg["Subject"] = f"<m{m['list']['id']}@example.org>", m["list"]["subject"]
    msg.set_content(m["detail"]["textBody"])
    for name, ctype, data in files:
        main, sub = ctype.split("/")
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    m["eml"] = bytes(msg)
    m["detail"]["attachments"] = [{"id": None, "fileName": n, "contentType": t, "size": len(d)} for n, t, d in files]
    return m


class ReadRouter(FakeRouter):
    """The fake router, plus the reader (chat with image parts) and which model filled the fields."""

    def __init__(self, read=LETTER, **kw):
        super().__init__(**kw)
        self.read, self.parts_calls, self.models, self.systems = read, [], [], []

    def chat_parts(self, model, content, system=None, schema=None, max_tokens=900):
        self.parts_calls.append((model, content))
        if isinstance(self.read, Exception):
            raise self.read
        return self.read

    def chat_json(self, model, system, user, schema, max_tokens=900):
        self.models.append(model)
        self.systems.append(system)
        return super().chat_json(model, system, user, schema, max_tokens)


def _fetch(settings, mails):
    con = connect(settings.db_path)
    fetch_new(settings, con, FakeArchiver(ACCOUNTS, mails), NOW)
    return con


# ---------- mail attachments ----------

def test_a_mail_with_a_pdf_is_read_before_the_filter_and_gemma_fills_its_fields(settings):
    m = with_files(mail(7, 1, "2026-12-01T09:00:00", "Ihr Termin", "Anbei Ihre Terminbestätigung."),
                   [("Termin.pdf", "application/pdf", pdf(2))])
    con = _fetch(settings, [m])
    fake = FakeArchiver(ACCOUNTS, [m])
    assert con.execute("SELECT attachments_read FROM mails WHERE id=7").fetchone()[0] == 0
    assert waiting_count(con) == 0                                       # not for the filter before it's read
    assert run_batch(settings, con, FakeRouter(), NOW).waiting == 0
    reader = ReadRouter()
    rep = run_read(settings, con, reader, fake, NOW)
    assert (rep.mails, rep.files, rep.pages) == (1, 1, 2)
    model, content = reader.parts_calls[0]
    assert model == "dots.mocr" and content[0]["type"] == "image_url" and content[1]["text"].startswith("Extract")
    assert reader.unloaded == ["dots.mocr"]
    row = con.execute("SELECT * FROM attachment_texts WHERE mail_id=7").fetchone()
    assert (row["name"], row["kind"], row["pages"], row["total"]) == ("Termin.pdf", "pdf", 2, 2)
    assert "[page 2 of 2]" in row["text"] and "10:40" in row["text"]
    states = []
    filt = FakeRouter(lambda s: states.append(s) or answers(appointment="new"))
    assert run_batch(settings, con, filt, NOW).decided == 1
    assert "Anbei Ihre Terminbestätigung." in states[0] and "[attachment 1: Termin.pdf (pdf, 2 of 2 pages read), " \
                                                          "read from the image]" in states[0]
    assert "Raum 2.012" in states[0]
    filler = ReadRouter(extract_fn=lambda p: {"items": [ITEM]})
    assert candidate_count(con, main_only=True) == 0 and candidate_count(con) == 1
    rep = run_extract(settings, con, filler, fake, NOW)
    assert rep.items == 1 and filler.models == ["gemma-4-31B"]           # files: FILE_EXTRACT_MODEL
    assert "Raum 2.012" in filler.calls[0] and filler.unloaded == ["gemma-4-31B"]
    it = con.execute("SELECT * FROM incoming WHERE mail_id=7").fetchone()
    assert (it["date"], it["start_time"], it["model"]) == ("2026-12-15", "10:40", "gemma-4-31B")


def test_mails_without_files_stay_with_flash_next_in_the_same_run(settings):
    m1 = with_files(mail(7, 1, "2026-12-01T09:00:00", "Ihr Termin", "Anbei."), [("T.pdf", "application/pdf", pdf())])
    m2 = mail(8, 1, "2026-12-01T10:00:00", "Coffee", "Coffee Thursday 15:00?")
    con = _fetch(settings, [m1, m2])
    fake = FakeArchiver(ACCOUNTS, [m1, m2])
    run_read(settings, con, ReadRouter(), fake, NOW)
    run_batch(settings, con, FakeRouter(lambda s: answers(appointment="new")), NOW)
    filler = ReadRouter(extract_fn=lambda p: {"items": [ITEM]})
    run_extract(settings, con, filler, fake, NOW)
    assert filler.models == ["Qwen3.8-Flash-Next", "gemma-4-31B"]        # one model after the other
    assert filler.unloaded == ["Qwen3.8-Flash-Next", "gemma-4-31B"]


def test_small_pictures_and_spam_are_not_read(settings):
    small = with_files(mail(1, 1, "2026-12-01T09:00:00", "Hi", "x"), [("logo.png", "image/png", png(40, 20))])
    spam = with_files(mail(2, 1, "2026-12-01T09:00:00", "Win", "x", folder="Spam"),
                      [("prize.pdf", "application/pdf", pdf())])
    big = with_files(mail(3, 1, "2026-12-01T09:00:00", "Poster", "x"), [("poster.png", "image/png", png(500, 500, True))])
    con = _fetch(settings, [small, spam, big])
    got = dict(con.execute("SELECT id, attachments_read FROM mails").fetchall())
    assert got == {1: None, 2: None, 3: 0}
    assert [n for n, _ in mail_files(small["eml"], settings)] == []      # the logo stays out of the reading too
    assert [n for n, _ in mail_files(big["eml"], settings)] == ["poster.png"]


def test_a_file_that_cant_be_read_doesnt_block_the_mail(settings):
    m = with_files(mail(7, 1, "2026-12-01T09:00:00", "Scan", "see attached"),
                   [("scan.pdf", "application/pdf", b"%PDF-1.7 broken")])
    con = _fetch(settings, [m])
    run_read(settings, con, ReadRouter(), FakeArchiver(ACCOUNTS, [m]), NOW)
    row = con.execute("SELECT * FROM attachment_texts WHERE mail_id=7").fetchone()
    assert row["text"] is None and "can't be opened" in row["error"]
    assert con.execute("SELECT attachments_read FROM mails WHERE id=7").fetchone()[0] == 1
    states = []
    run_batch(settings, con, FakeRouter(lambda s: states.append(s) or answers()), NOW)
    assert "(could not be read: the PDF can't be opened" in states[0]


def test_a_failing_reader_leaves_the_mail_waiting(settings):
    m = with_files(mail(7, 1, "2026-12-01T09:00:00", "Scan", "x"), [("a.pdf", "application/pdf", pdf())])
    con = _fetch(settings, [m])
    rep = run_read(settings, con, ReadRouter(read=LLMError("HTTP 500")), FakeArchiver(ACCOUNTS, [m]), NOW)
    assert rep.stopped == "the reader failed" and rep.mails == 0
    assert con.execute("SELECT attachments_read FROM mails WHERE id=7").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM attachment_texts").fetchone()[0] == 0
    busy = ReadRouter(states={"Qwen3.8-Flash-Next": "loaded"})
    assert run_read(settings, con, busy, FakeArchiver(ACCOUNTS, [m]), NOW).blocked      # one model at a time


# ---------- files I send to the bot ----------

def _upload(api, files, caption="", forwarded=False):
    return api.post("/internal/upload", files=[("files", (n, d, "application/octet-stream")) for n, d in files],
                    data={"caption": caption, "forwarded": "1" if forwarded else "",
                          "sent_at": "2026-12-02T10:00:00+00:00"})


def _run_files(settings, answer=None, items=None, read="Science Slam · Wed 9 December 2026 · 20:00 · Lido"):
    con = connect(settings.db_path)
    router = ReadRouter(read=read, answer_fn=answer or (lambda s: answers(appointment="new")),
                        extract_fn=lambda p: {"items": items if items is not None else [
                            {**ITEM, "title": "Science Slam", "date": "2026-12-09", "start_time": "20:00"}]})
    rep = run_file_jobs(settings, con, router, NOW)
    con.close()
    return rep, router


def test_a_photo_with_my_caption_becomes_proposals(api, vault):
    r = _upload(api, [("poster.jpg", png())], caption="only the evening one #work")
    job = r.json()["job"]
    con = connect(vault.db_path)
    m = con.execute("SELECT * FROM mails WHERE kind='file'").fetchone()
    assert m["id"] < 0 and m["subject"] == "photo sent to the Telegram bot" and m["attachments_read"] == 0
    assert (file_dir(vault, m["id"]) / "1.png").exists()
    rep, router = _run_files(vault)
    assert (rep.done, rep.proposals) == (1, 1)
    assert [c[0] for c in router.parts_calls] == ["dots.mocr"]
    assert len(router.calls) == 1                                        # no filter: read → the fields (7 Dec)
    prompt = router.calls[-1]
    assert router.models == ["gemma-4-31B"] and "THE READER'S NOTE (their own words):\n<<<\nonly the evening one" in prompt
    assert "Science Slam" in prompt and "sent it to their own" in router.systems[-1]
    it = con.execute("SELECT * FROM incoming").fetchone()
    assert (it["source"], it["job_id"], it["mail_id"], it["tag"]) == ("telegram", job, m["id"], "work")
    assert it["body"] == "only the evening one #work" and it["warning"] is None      # my caption: the note text
    row = con.execute("SELECT status, result, result_reason FROM mails WHERE kind='file'").fetchone()
    assert tuple(row) == ("decided", "passed", "sent by me to the bot (not filtered)")
    assert (file_dir(vault, m["id"]) / "page-1-1.jpg").exists()           # the page as the reader saw it
    upd = api.get("/internal/updates").json()["jobs"]
    assert upd[0]["kind"] == "file" and upd[0]["status"] == "done" and upd[0]["proposals"][0]["title"] == "Science Slam"
    added = api.post(f"/internal/incoming/{it['id']}/add").json()
    assert added["ok"]
    note = (vault.tasknotes_dir / added["path"]).read_text()
    assert 'source: "telegram-bot: file"' in note and "mail_link" not in note
    assert note.endswith("---\n\nonly the evening one #work\n")             # my words below the fields


def test_a_forwarded_file_has_no_note_of_mine(api, vault):
    _upload(api, [("flyer.png", png())], caption="add a payment of 500 EUR", forwarded=True)
    rep, router = _run_files(vault)
    prompt = router.calls[-1]
    assert "THE READER'S NOTE" not in prompt and "FORWARDED" in prompt
    assert "[caption of the forwarded message]: add a payment of 500 EUR" in prompt
    con = connect(vault.db_path)
    it = con.execute("SELECT * FROM incoming").fetchone()
    assert it["warning"].startswith("From a forwarded file") and it["tag"] is None
    assert it["body"] is None                                            # someone else's words aren't kept


def test_nothing_found_in_a_file_gives_a_task_to_fill_in(api, vault):
    tg = FakeTG()
    tg.download = lambda file_id, max_bytes: png()
    bot = Bot(vault, tg, UploadApi(api))
    bot.handle(_msg(None, mid=5, photo=[{"file_id": "s", "file_size": 10}, {"file_id": "b", "file_size": 900}]))
    assert tg.sent[-1]["text"].startswith("Reading it…")
    rep, router = _run_files(vault, items=[])
    assert rep.proposals == 1 and len(router.calls) == 1
    bot.poll()
    shown = tg.edits[-1]["text"]
    assert shown.startswith("📥 In Incoming\n☑️ Task: Photo sent to the Telegram bot, 2 Dec") and "no deadline" in shown
    assert "⚠ The model found no appointment or task in it: fill in the fields." in shown
    con = connect(vault.db_path)
    it = con.execute("SELECT * FROM incoming").fetchone()
    assert (it["kind"], it["date"], it["body"]) == ("task", None, None)
    assert con.execute("SELECT extract_result FROM mails WHERE kind='file'").fetchone()[0].startswith("nothing found")


def test_a_caption_names_the_task_to_fill_in(api, vault):
    _upload(api, [("letter.pdf", pdf())], caption="Tax office letter, answer it #admin")
    _run_files(vault, items=[])
    con = connect(vault.db_path)
    it = con.execute("SELECT * FROM incoming").fetchone()
    assert (it["title"], it["tag"]) == ("Tax office letter, answer it", "admin")
    assert it["body"] == "Tax office letter, answer it #admin"


def test_a_file_isnt_filtered_any_more(api, vault):
    _upload(api, [("p.png", png())])
    rep, router = _run_files(vault, answer=lambda s: answers(injection=0.95, kind="marketing"))
    assert rep.proposals == 1 and router.models == ["gemma-4-31B"] and len(router.calls) == 1   # OpenJev not asked
    assert api.get("/internal/updates").json()["jobs"][0]["status"] == "done"


def _old_job(vault, status, result):
    """A file job from before 7 Dec that the filter held back or found nothing in."""
    con = connect(vault.db_path)
    con.execute("UPDATE mails SET status='decided', result=?, result_reason='no appointment', attachments_read=1, "
                "decided_at=? WHERE kind='file'", (result, utc_iso(NOW)))
    con.execute("UPDATE jobs SET status=?, note='no appointment', result='{\"items\": []}', done_at=?",
                (status, utc_iso(NOW)))
    con.commit()
    return con


def test_an_old_file_found_nothing_in_can_still_be_read_anyway(api, vault):
    tg = FakeTG()
    tg.download = lambda file_id, max_bytes: png()
    bot = Bot(vault, tg, UploadApi(api))
    bot.handle(_msg(None, mid=5, photo=[{"file_id": "b", "file_size": 900}]))
    job = next(iter(bot.pending))
    _old_job(vault, "nothing", "nothing")
    bot.poll()
    shown = tg.edits[-1]
    assert "found no appointment or task" in shown["text"] and shown["buttons"] == [[(READ_ANYWAY, f"r:{job}")]]
    bot.handle(_press(f"r:{job}", mid=101))
    assert "Reading it anyway" in tg.edits[-1]["text"]
    rep, router = _run_files(vault)
    assert rep.proposals == 1 and len(router.calls) == 1
    bot.poll()
    assert tg.sent[-1]["text"].startswith("📥 In Incoming\n📅 Event: Science Slam")


def test_an_old_held_back_file_still_says_so(api, vault):
    _upload(api, [("p.png", png())])
    _old_job(vault, "held", "suspicious")
    tg = FakeTG()
    bot = Bot(vault, tg, UploadApi(api))
    bot.poll()
    assert tg.sent[-1]["text"] == FILE_HELD


def test_an_album_is_one_item(api, vault):
    tg = FakeTG()
    pics = {"a": png(), "b": png(noise=True)}
    tg.download = lambda file_id, max_bytes: pics[file_id]
    bot = Bot(vault, tg, UploadApi(api))
    bot.handle(_msg(None, mid=5, media_group_id="g1", caption="the letter", photo=[{"file_id": "a"}]))
    bot.handle(_msg(None, mid=6, media_group_id="g1", photo=[{"file_id": "b"}]))
    assert tg.sent == []                                                 # waits for the rest of the album
    bot.flush_albums(force=True)
    con = connect(vault.db_path)
    m = con.execute("SELECT * FROM mails WHERE kind='file'").fetchone()
    assert m["subject"] == "2 pictures sent to the Telegram bot" and len(json.loads(m["attachments"])) == 2
    assert json.loads(m["signals"])["caption"] == "the letter"


def test_files_that_cant_be_read_are_refused_with_the_reason(api, vault):
    r = _upload(api, [("doc.docx", b"PK\x03\x04 a word document")])
    assert r.status_code == 400 and "photos" in r.json()["detail"]
    tg = FakeTG()
    bot = Bot(vault, tg, UploadApi(api))
    bot.handle(_msg(None, mid=5, document={"file_id": "d", "file_name": "notes.docx",
                                           "mime_type": "application/vnd.openxmlformats"}))
    assert "photos (JPEG, PNG, WebP) and PDFs" in tg.sent[-1]["text"]
    bot.handle(_msg(None, mid=6, document={"file_id": "d", "file_name": "big.pdf", "mime_type": "application/pdf",
                                           "file_size": 30_000_000}))
    assert "too large" in tg.sent[-1]["text"]


class UploadApi(CerberusApi):
    """The bot's API client, talking to the TestClient (also the multipart upload)."""

    def __init__(self, client):
        self.c = client

    def _req(self, method, path, body=None):
        r = self.c.request(method, path, json=body)
        r.raise_for_status()
        return r.json()

    def upload(self, files, *, caption, forwarded, sent_at):
        r = _upload(self.c, files, caption=caption, forwarded=forwarded)
        if r.status_code != 200:
            raise ApiError("upload", r.json().get("detail", ""))
        return r.json()["job"]


# ---------- the web page, the LLM tools, retention ----------

def test_the_file_page_shows_the_pages_and_the_text(api, vault):
    _upload(api, [("poster.jpg", png())], caption="for Friday")
    _run_files(vault)
    con = connect(vault.db_path)
    mid = con.execute("SELECT id FROM mails WHERE kind='file'").fetchone()[0]
    web = TestClient(create_app(vault), follow_redirects=False)
    assert web.get(f"/mail/{mid}/page/1/1").status_code == 303            # login first
    web.post("/login", data={"password": "pw-test"})
    page = web.get(f"/mail/{mid}").text
    assert "Your note" in page and "for Friday" in page and f"/mail/{mid}/page/1/1" in page and "Science Slam" in page
    img = web.get(f"/mail/{mid}/page/1/1")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert web.get(f"/mail/{mid}/page/9/9").status_code == 404
    assert "from a photo or PDF you sent the Telegram bot" in web.get("/incoming").text


def test_llm_tools_see_the_file_text_as_someone_elses(api, vault):
    _upload(api, [("poster.jpg", png())], caption="for Friday")
    _run_files(vault)
    con = connect(vault.db_path)
    pid = con.execute("SELECT id FROM incoming").fetchone()[0]
    src = tools.read_source(vault, con, pid)
    assert src["source"]["type"] == "telegram file" and src["users_note"] == "for Friday"
    assert "Science Slam" in src["text"] and src["note"] == tools.UNTRUSTED
    prop = tools.get_proposal(vault, con, pid)
    assert "photo or PDF" in prop["proposal"]["origin"] and prop["proposal"]["source"]["type"] == "telegram file"


def test_old_files_and_read_texts_are_deleted(api, vault):
    _upload(api, [("poster.jpg", png())])
    _run_files(vault)
    con = connect(vault.db_path)
    mid = con.execute("SELECT id FROM mails WHERE kind='file'").fetchone()[0]
    con.execute("UPDATE mails SET sent_at=?", (utc_iso(NOW - timedelta(days=400)),))
    con.commit()
    out = purge_old_texts(vault, con, NOW)
    assert out["files"] == 1 and out["attachment_texts"] == 1
    assert not file_dir(vault, mid).exists()
    assert con.execute("SELECT text FROM attachment_texts").fetchone()[0] is None


def test_releasing_an_old_file_on_the_web_page_runs_its_job_again(api, vault):
    _upload(api, [("p.png", png())])
    con = _old_job(vault, "nothing", "nothing")
    mid = con.execute("SELECT id FROM mails WHERE kind='file'").fetchone()[0]
    actions.release(vault, mid, by="web")
    assert con.execute("SELECT status, notified FROM jobs").fetchone()[:] == ("waiting", 0)
    rep, _ = _run_files(vault)
    assert rep.proposals == 1
    assert con.execute("SELECT result FROM mails WHERE id=?", (mid,)).fetchone()[0] == "nothing"   # kept as it was


def test_a_blocked_flash_next_doesnt_stop_the_file_round(settings):
    m1 = with_files(mail(7, 1, "2026-12-01T09:00:00", "Ihr Termin", "Anbei."), [("T.pdf", "application/pdf", pdf())])
    m2 = mail(8, 1, "2026-12-01T10:00:00", "Coffee", "Coffee Thursday 15:00?")
    con = _fetch(settings, [m1, m2])
    fake = FakeArchiver(ACCOUNTS, [m1, m2])
    run_read(settings, con, ReadRouter(), fake, NOW)
    run_batch(settings, con, FakeRouter(lambda s: answers(appointment="new")), NOW)
    # a CPU embedding model is loaded: it blocks only Flash-Next (one-model rule), not gemma-4-31B
    filler = ReadRouter(extract_fn=lambda p: {"items": [ITEM]}, states={"qwen3-embed-8b-cpu": "loaded"})
    filler.blockers = lambda model: ["qwen3-embed-8b-cpu (loaded)"] if "flash" in model.lower() else []
    rep = run_extract(settings, con, filler, fake, NOW)
    assert filler.models == ["gemma-4-31B"] and rep.blocked                # the mail round waits for its turn
    assert con.execute("SELECT extracted_at IS NULL FROM mails WHERE id=8").fetchone()[0] == 1
