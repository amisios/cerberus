import pytest
from fastapi.testclient import TestClient

from cerberus.tasknotes.reader import read_tasks
from cerberus.web.app import create_app

from conftest import write


@pytest.fixture
def client(vault):
    with TestClient(create_app(vault), follow_redirects=False) as c:
        yield c


def login(c, pw="pw-test"):
    return c.post("/login", data={"password": pw, "next": "/tasks"})


def test_login_required(client):
    r = client.get("/calendar")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/api/calendar?start=2026-12-01&end=2026-12-31").status_code == 401
    assert client.get("/healthz").json()["ok"] is True


def test_wrong_password(client):
    assert login(client, "nope").status_code == 401
    assert client.get("/tasks").status_code == 303


def test_pages_after_login(client):
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/tasks"
    for path in ("/calendar", "/tasks", "/recurring", "/backups"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "script-src 'self'" in r.headers["content-security-policy"]
    assert "every year on 20 October" in client.get("/recurring").text


def test_calendar_api_and_timezone(client):
    login(client)
    r = client.get("/api/calendar", params={"start": "2026-11-30T00:00:00Z", "end": "2027-01-11T00:00:00Z",
                                            "tz": "Europe/London"})
    dentist = next(i for i in r.json() if i["title"] == "Dentist")
    assert dentist["start"] == "2026-12-03T14:00:00"
    assert client.get("/api/calendar", params={"start": "2026-01-01", "end": "2028-01-01"}).status_code == 400


def test_titles_and_notes_are_escaped(client, vault):
    write(vault.tasknotes_dir, "Tasks/Evil.md",
          '---\ntitle: "<script>alert(1)</script>"\nstatus: open\ntags: [task]\n---\n<img src=x onerror=alert(2)>\n')
    login(client)
    page = client.get("/tasks").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    tid = next(t for t in read_tasks(vault).tasks if t.rel == "Tasks/Evil.md").id
    details = client.get(f"/details/{tid}").text
    assert "<img src=x" not in details and "&lt;img src=x onerror=alert(2)&gt;" in details


def test_tasks_filter_partial(client):
    login(client)
    r = client.get("/tasks", params={"tag": "freelance"}, headers={"HX-Request": "true"})
    assert "Pay invoice" in r.text and "<header" not in r.text


def test_backup_now_and_restore_file(client, vault):
    login(client)
    r = client.post("/backups/now")
    assert r.status_code == 303
    name = r.headers["location"].split("Backup%20made%3A%20")[1]
    assert name in client.get("/backups").text
    p = vault.tasknotes_dir / "Tasks/Dentist.md"
    original = p.read_text()
    p.write_text("oops")
    r = client.post(f"/backups/{name}/restore-file", data={"file": "Tasks/Dentist.md"})
    assert r.status_code == 303 and p.read_text() == original
    r = client.post(f"/backups/{name}/restore-file", data={"file": "../../etc/passwd"})
    assert "Not%20restored" in r.headers["location"]


def test_whole_folder_restore_needs_confirmation(client, vault):
    login(client)
    name = client.post("/backups/now").headers["location"].split("Backup%20made%3A%20")[1]
    (vault.tasknotes_dir / "Tasks/Dentist.md").write_text("changed")
    plan = client.post(f"/backups/{name}/plan-tasknotes")
    assert "Tasks/Dentist.md" in plan.text
    r = client.post(f"/backups/{name}/restore-tasknotes", data={})
    assert "confirm" in r.headers["location"]
    assert (vault.tasknotes_dir / "Tasks/Dentist.md").read_text() == "changed"
    client.post(f"/backups/{name}/restore-tasknotes", data={"confirm": "yes"})
    assert (vault.tasknotes_dir / "Tasks/Dentist.md").read_text().startswith("---")
