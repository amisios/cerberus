"""Links that open the daily and weekly notes in Obsidian."""

import json
from datetime import date

from fastapi.testclient import TestClient

from cerberus.obsidian import moment_format, note_link, note_path, vault_name
from cerberus.web.app import create_app


def test_note_names_follow_periodic_notes_formats():
    assert moment_format("YYYY/MM-MMMM/YYYY-MM-DD", date(2026, 11, 30)) == "2026/11-November/2026-11-30"
    assert moment_format("GGGG/GGGG-[W]ww", date(2026, 11, 30)) == "2026/2026-W49"      # weeks start on Monday
    assert moment_format("GGGG/GGGG-[W]ww", date(2026, 11, 29)) == "2026/2026-W48"      # Sunday: the week before
    assert moment_format("GGGG/GGGG-[W]ww", date(2027, 1, 1)) == "2026/2026-W53"        # the year of the week
    assert moment_format("gggg-[W]ww, ddd D MMM YY", date(2026, 3, 2)) == "2026-W10, Mon 2 Mar 26"


def _vault(tmp_path, data):
    v = tmp_path / "my vault"
    (v / ".obsidian/plugins/periodic-notes").mkdir(parents=True)
    (v / ".obsidian/plugins/periodic-notes/data.json").write_text(json.dumps(data))
    return v


def test_paths_come_from_the_vault_or_the_settings(settings, tmp_path):
    assert note_link(settings, "daily", date(2026, 11, 30)) is None                     # no vault set: no link
    settings.obsidian_vault_dir = str(_vault(tmp_path, {
        "daily": {"folder": "daily_notes", "format": "YYYY/MM-MMMM/YYYY-MM-DD"},
        "weekly": {"folder": "weekly_notes", "format": "GGGG/GGGG-[W]ww"}}))
    assert vault_name(settings) == "my vault"
    assert note_path(settings, "daily", date(2026, 11, 30)) == "daily_notes/2026/11-November/2026-11-30"
    assert note_link(settings, "weekly", date(2026, 11, 30)) == \
        "obsidian://open?vault=my%20vault&file=weekly_notes%2F2026%2F2026-W49"
    settings.weekly_note_folder, settings.weekly_note_format = "Weeks", "gggg-[W]ww"     # .env wins
    assert note_path(settings, "weekly", date(2026, 11, 30)) == "Weeks/2026-W49"
    settings.obsidian_vault_dir = str(tmp_path / "elsewhere" / "Notes")                  # not readable here
    assert note_path(settings, "daily", date(2026, 11, 30)) == "2026-11-30"              # Periodic Notes' default
    assert vault_name(settings) == "Notes"


def test_the_buttons_forward_to_obsidian(vault, tmp_path):
    with TestClient(create_app(vault), follow_redirects=False) as c:
        c.post("/login", data={"password": "pw-test"})
        assert "Daily note" not in c.get("/calendar").text                               # no vault: no buttons
        r = c.get("/obsidian/daily?day=2026-11-30")
        assert "OBSIDIAN_VAULT_DIR" in r.headers["location"]
        vault.obsidian_vault_dir = str(_vault(tmp_path, {"daily": {"folder": "daily_notes",
                                                                   "format": "YYYY/MM-MMMM/YYYY-MM-DD"}}))
        page = c.get("/calendar").text
        assert 'id="daily-note"' in page and 'id="weekly-note"' in page
        r = c.get("/obsidian/daily?day=2026-11-30")
        assert r.status_code == 303 and r.headers["location"] == \
            "obsidian://open?vault=my%20vault&file=daily_notes%2F2026%2F11-November%2F2026-11-30"
        assert "Today&#39;s note" in c.get("/tasks").text or "Today's note" in c.get("/tasks").text
