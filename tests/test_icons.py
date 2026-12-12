"""The crest: browser tab icon (also before logging in), header and login page, home-screen manifest."""

from fastapi.testclient import TestClient

from cerberus.web.app import create_app


def test_icons_are_served_and_linked(settings):
    c = TestClient(create_app(settings), follow_redirects=False)
    r = c.get("/favicon.ico")                                   # not logged in
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon" and r.content[:4] == b"\x00\x00\x01\x00"
    login = c.get("/login").text
    assert 'rel="icon"' in login and "icons/favicon.svg" in login and "site.webmanifest" in login
    assert c.get("/static/icons/favicon.svg").headers["content-type"].startswith("image/svg+xml")
    m = c.get("/static/icons/site.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json") and m.json()["start_url"] == "/calendar"
    c.post("/login", data={"password": "pw-test"})
    page = c.get("/tasks").text
    assert '<a class="brand" href="/calendar"><img class="crest crest-for-light" src="/static/icons/crest-color.svg' in page
    assert 'class="crest crest-for-dark" src="/static/icons/crest-color-light.svg' in page


def test_the_chosen_theme_is_rendered_into_the_page(settings):
    c = TestClient(create_app(settings), follow_redirects=False)
    c.post("/login", data={"password": "pw-test"})
    auto = c.get("/tasks").text
    assert "<html lang=\"en\">" in auto and "◐ Auto" in auto and 'media="(prefers-color-scheme: dark)"' in auto
    c.cookies.set("theme", "dark")
    dark = c.get("/tasks").text
    assert '<html lang="en" data-theme="dark">' in dark and "☾ Dark" in dark
    assert '<meta name="theme-color" content="#1f1f1f">' in dark and "prefers-color-scheme" not in dark
    assert "crest-for-light" in dark and "crest-for-dark" in dark          # CSS shows the right one
    c.cookies.set("theme", '"><script>alert(1)</script>')                  # anything else: Auto
    odd = c.get("/tasks").text
    assert "<html lang=\"en\">" in odd and "<script>alert" not in odd
    c.cookies.set("theme", "light")
    assert 'data-theme="light"' in c.get("/login").text
