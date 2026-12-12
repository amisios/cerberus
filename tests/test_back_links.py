"""8 Dec: Incoming names the Telegram bot; the detail pages' "←" goes back where I came from (Incoming or the Filter),
and the pages carry what the browser needs to return to the same spot (row and card ids, data-back). The returning
itself happens in the browser (static/app.js) and was checked in headless Chrome."""

from fastapi.testclient import TestClient

from cerberus.db import connect
from cerberus.web.app import create_app

from test_m3 import web  # noqa: F401  (the fixture)
from test_m4 import SENT, _item, _run, api  # noqa: F401  (api: the fixture)
from test_m5 import chats_web  # noqa: F401  (the fixture)
from test_m6 import _run_files, _upload, png


def _login(vault):
    c = TestClient(create_app(vault), follow_redirects=False)
    c.post("/login", data={"password": "pw-test"})
    return c


def test_incoming_names_the_telegram_bot(api, vault):
    api.post("/internal/chat", json={"text": "dentist Thursday 3pm", "sent_at": SENT})
    _run(vault, [_item()])
    _upload(api, [("poster.jpg", png())], caption="for Friday")
    _run_files(vault, items=[])
    web = _login(vault)
    page = web.get("/incoming").text
    assert "typed in the Telegram bot" in page and "from a photo or PDF you sent the Telegram bot" in page
    assert "Sent to the Telegram bot:" in page and "Not filtered: you sent it to the Telegram bot." in page
    con = connect(vault.db_path)
    note, file = con.execute("SELECT id, mail_id FROM incoming ORDER BY id").fetchall()
    assert f'id="p-{note["id"]}"' in page and f'href="/mail/{file["mail_id"]}?from=incoming"' in page
    fp = web.get(f"/mail/{file['mail_id']}?from=incoming").text
    assert 'data-back="incoming">← Incoming</a>' in fp and "sent to the Telegram bot" in fp


def test_the_mail_page_goes_back_where_it_came_from(web, vault):
    assert 'href="/mail/2?from=incoming"' in web.get("/incoming").text
    assert '<a href="/incoming" data-back="incoming">← Incoming</a>' in web.get("/mail/2?from=incoming").text
    assert '<a href="/mail" data-back="mail">← Filter</a>' in web.get("/mail/2").text
    assert '<a href="/mail" data-back="mail">' in web.get("/mail/2?from=elsewhere").text      # only "incoming"
    # a press on the mail page keeps where it came from, so "←" still says Incoming afterwards
    r = web.post("/mail/2/release", data={"from": "incoming"})
    assert r.headers["location"].startswith("/mail/2?from=incoming&msg=")
    assert web.post("/mail/2/release").headers["location"].startswith("/mail/2?msg=")
    r = web.post("/mail/2/labels", data={"from": "incoming", "kind": "personal"})
    assert r.headers["location"].startswith("/mail/2?from=incoming&msg=")
    page = web.get("/mail/2?from=incoming").text
    assert page.count('<input type="hidden" name="from" value="incoming">') >= 1
    assert 'id="m-2"' in web.get("/mail?period=all").text                    # the Filter's rows can be found again


def test_a_chat_day_goes_back_to_incoming_or_the_chats(chats_web):
    c, con = chats_web
    day = con.execute("SELECT id FROM mails WHERE kind='chat' ORDER BY id LIMIT 1").fetchone()[0]
    assert '<a href="/incoming" data-back="incoming">← Incoming</a>' in c.get(f"/mail/{day}?from=incoming").text
    assert '<a href="/mail?src=chats" data-back="mail">← Filter: chats</a>' in c.get(f"/mail/{day}").text


def test_the_new_form_cancel_goes_back_to_its_page(web):
    assert 'href="/tasks" data-back="tasks">Cancel</a>' in web.get("/new?back_to=tasks").text
    assert 'data-back="calendar">Cancel</a>' in web.get("/new").text


def test_a_chat_switch_comes_back_to_the_same_list_with_its_message(chats_web):
    c, con = chats_web
    r = c.post("/chats/20", data={"enabled": "1", "chats": "all", "q": "Lab"})
    assert r.headers["location"] == "/accounts?chats=all&q=Lab&msg=Saved."      # before: "/accounts#chats?msg=…"
    assert 'name="chats" value="all"' in c.get("/accounts?chats=all").text
