import json
from datetime import timedelta

import pytest

from cerberus.backup import (RestoreError, list_backups, nightly_due, plan_restore_tasknotes, prune, restore_db,
                             restore_file, restore_tasknotes, run_backup)
from cerberus.db import connect, get_meta, set_meta

from conftest import berlin


def test_backup_contents(vault):
    dest = run_backup(vault, berlin(2026, 12, 1, 3, 0))
    assert dest.name == "2026-12-01"
    assert {p.name for p in dest.iterdir()} == {"cerberus.sqlite", "tasknotes.tar.gz", "manifest.json"}
    manifest = json.loads((dest / "manifest.json").read_text())
    assert "Tasks/Dentist.md" in manifest["files"] and "Views/tasks-default.base" in manifest["files"]
    assert list_backups(vault)[0].reason == "nightly"


def test_restore_one_file_keeps_current_version(vault):
    run_backup(vault, berlin(2026, 12, 1, 3, 0))
    p = vault.tasknotes_dir / "Tasks/Dentist.md"
    original = p.read_text()
    p.write_text("ruined")
    restore_file(vault, "2026-12-01", "Tasks/Dentist.md", berlin(2026, 12, 1, 9, 0))
    assert p.read_text() == original
    kept = [v for v in vault.versions_dir.rglob("*") if v.is_file()]
    assert [v.read_text() for v in kept] == ["ruined"]


def test_restore_rejects_bad_paths(vault):
    run_backup(vault, berlin(2026, 12, 1, 3, 0))
    for bad in ("../outside.md", "/etc/passwd", ".hidden.md", "Tasks/../../x.md"):
        with pytest.raises(RestoreError):
            restore_file(vault, "2026-12-01", bad, berlin(2026, 12, 1, 9, 0))
    with pytest.raises(RestoreError):
        restore_file(vault, "../x", "Tasks/Dentist.md", berlin(2026, 12, 1, 9, 0))


def test_restore_whole_folder_with_plan_first(vault):
    run_backup(vault, berlin(2026, 12, 1, 3, 0))
    root = vault.tasknotes_dir
    (root / "Tasks/Dentist.md").write_text("changed")
    (root / "Tasks/Pay invoice.md").unlink()
    (root / "Tasks/New after backup.md").write_text("new")
    plan = plan_restore_tasknotes(vault, "2026-12-01")
    assert plan.overwrite == ["Tasks/Dentist.md"]
    assert plan.create == ["Tasks/Pay invoice.md"]
    assert plan.delete == ["Tasks/New after backup.md"]
    plan2, safety = restore_tasknotes(vault, "2026-12-01", berlin(2026, 12, 1, 9, 0))
    assert plan2 == plan
    assert (root / "Tasks/Pay invoice.md").exists() and not (root / "Tasks/New after backup.md").exists()
    assert (root / "Tasks/Dentist.md").read_text().startswith("---")
    assert safety.name.endswith("before-restore")
    assert plan_restore_tasknotes(vault, "2026-12-01").overwrite == []


def test_restore_database(vault):
    con = connect(vault.db_path)
    set_meta(con, "probe", "before")
    run_backup(vault, berlin(2026, 12, 1, 3, 0))
    set_meta(con, "probe", "after")
    con.close()
    restore_db(vault, "2026-12-01", berlin(2026, 12, 1, 9, 0))
    con = connect(vault.db_path)
    assert get_meta(con, "probe") == "before"


def test_prune_keeps_the_newest_nightlies(vault):
    vault.backup_keep = 3
    start = berlin(2026, 12, 1, 3, 0)
    for i in range(5):
        run_backup(vault, start + timedelta(days=i))
    names = [b.name for b in list_backups(vault) if b.reason == "nightly"]
    assert names == ["2026-12-05", "2026-12-04", "2026-12-03"]
    assert prune(vault, start + timedelta(days=5)) == []


def test_nightly_due(vault):
    from datetime import datetime, time
    vault.backup_at = time(3, 0)                                   # the test's own time, not the default
    assert nightly_due(vault, datetime(2026, 12, 1, 2, 0))        # no backup at all yet → due now
    run_backup(vault, berlin(2026, 12, 1, 3, 0))
    assert not nightly_due(vault, datetime(2026, 12, 1, 23, 0))   # today's exists
    assert not nightly_due(vault, datetime(2026, 12, 2, 2, 0))    # before 03:00, last one is 23 h old
    assert nightly_due(vault, datetime(2026, 12, 2, 3, 1))        # after 03:00


def test_only_the_web_part_needs_the_backup_folder(tmp_path):
    """The worker's container has no backup folder and a read-only filesystem: it must not try to create one."""
    from cerberus import cli
    from cerberus.config import Settings
    s = Settings(tasknotes_dir=tmp_path / "TaskNotes", data_dir=tmp_path / "data", backup_dir=tmp_path / "backups")
    s.ensure_dirs(backups=False)
    assert (tmp_path / "data").is_dir() and not (tmp_path / "backups").exists()
    assert "worker" not in cli.BACKUP_COMMANDS and "tick" not in cli.BACKUP_COMMANDS
    assert {"serve", "backup", "backups", "restore"} <= set(cli.BACKUP_COMMANDS)
