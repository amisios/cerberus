from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from cerberus.db import connect, get_meta
from cerberus.mail.fetch import fetch_new
from cerberus.pipeline.batch import run_batch
from cerberus.web.app import create_app

from mailfakes import FakeArchiver, FakeRouter, answers, mail

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
ACCOUNTS = [{"id": 1, "name": "Main", "emailAddress": "me@example.net", "provider": "IMAP", "isEnabled": True,
             "lastSync": "2026-11-29T00:28:24"}]


@pytest.fixture
def client(vault):
    now = datetime.now(timezone.utc)
    sent = now.strftime("%Y-%m-%dT%H:%M:%S")
    con = connect(vault.db_path)
    fetch_new(vault, con, FakeArchiver(ACCOUNTS, [
        mail(1, 1, sent, "<script>alert(1)</script> Meeting", "Meet Tuesday 14:00 <b>room</b>"),
        mail(2, 1, sent, "Sale!", "50% off everything"),
    ]), now)
    run_batch(vault, con, FakeRouter(lambda s: answers(kind="marketing") if "50%" in s
                                     else answers(kind="work", appointment="meeting")), now)
    con.close()
    with TestClient(create_app(vault), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        yield c


def test_mail_list_and_escaping(client):
    r = client.get("/mail")
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
    assert "passed" in r.text and "filtered" in r.text
    assert "Sale!" not in client.get("/mail?result=passed").text
    assert "Sale!" in client.get("/mail?kind=marketing").text


def test_mail_detail_and_labels(client, vault):
    r = client.get("/mail/1")
    assert r.status_code == 200 and "Meet Tuesday 14:00 &lt;b&gt;room&lt;/b&gt;" in r.text
    r = client.post("/mail/1/labels", data={"kind": "personal", "appointment": "meeting", "injection": "no",
                                            "money": ""})
    assert r.status_code == 303
    con = connect(vault.db_path)
    labels = dict(con.execute("SELECT question, answer FROM labels WHERE mail_id=1").fetchall())
    assert labels == {"kind": "personal", "appointment": "meeting", "injection": "no"}
    assert "Kind: 1 of 1 differ" in client.get("/mail").text
    assert "Appointment: 0 of 1 differ" in client.get("/mail").text
    client.post("/mail/1/labels", data={"kind": "not-an-option"})
    assert dict(con.execute("SELECT question, answer FROM labels WHERE mail_id=1").fetchall())["kind"] == "personal"


def test_accounts_and_check_now(client, vault):
    assert "me@example.net" in client.get("/accounts").text
    client.post("/accounts/1", data={"default_tag": "work"})          # checkbox missing → off
    con = connect(vault.db_path)
    row = con.execute("SELECT enabled, default_tag FROM accounts WHERE id=1").fetchone()
    assert (row["enabled"], row["default_tag"]) == (0, "work")
    assert "msg=" in client.post("/accounts/1", data={"enabled": "1", "default_tag": "bad tag!"}).headers["location"]
    client.post("/mail/check-now")
    assert get_meta(con, "check_now") == "1"


def test_mail_list_period_and_sort_by_importance():
    from datetime import date

    from cerberus.web.mail_routes import date_range

    today = date(2026, 11, 29)
    assert date_range("7", "", "", today) == (date(2026, 11, 23), today, "7")
    assert date_range("yesterday", "", "", today) == (date(2026, 11, 28), date(2026, 11, 28), "yesterday")
    assert date_range("all", "", "", today) == (None, None, "all")
    assert date_range("7", "2026-11-26", "2026-11-20", today) == (date(2026, 11, 20), date(2026, 11, 26), "custom")
    assert date_range("7", "2026-11-26", "", today) == (date(2026, 11, 26), None, "custom")
    assert date_range("nonsense", "bad", "", today) == (date(2026, 11, 23), today, "7")


def test_mail_list_sorts_by_importance_within_the_period(vault):
    import re
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    early, late = now - timedelta(hours=2), now - timedelta(hours=1)
    con = connect(vault.db_path)
    fetch_new(vault, con, FakeArchiver(ACCOUNTS, [
        mail(1, 1, early.strftime("%Y-%m-%dT%H:%M:%S"), "Important early", "the contract, urgent"),
        mail(2, 1, late.strftime("%Y-%m-%dT%H:%M:%S"), "Trivial late", "a newsletter"),
    ]), now)
    run_batch(vault, con, FakeRouter(lambda s: answers(importance=3.5) if "contract" in s else answers(importance=0.5)),
              now)
    con.close()
    with TestClient(create_app(vault), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        newest = c.get("/mail?period=3").text
        assert newest.index("Trivial late") < newest.index("Important early")
        by_imp = c.get("/mail?period=3&sort=importance").text
        assert by_imp.index("Important early") < by_imp.index("Trivial late") and "most important first" in by_imp
        passed_tab = re.search(r'href="([^"]*)">Passed', by_imp)[1]
        assert "result=passed" in passed_tab and "sort=importance" in passed_tab and "period=3" in passed_tab
        assert "Important early" not in c.get("/mail?from=2020-01-01&to=2020-01-31").text
        today = now.astimezone(vault.tz).date()
        assert "Important early" in c.get(f"/mail?from={today - timedelta(days=1)}&to={today}").text
