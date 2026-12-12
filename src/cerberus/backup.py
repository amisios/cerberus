"""Nightly backup of Cerberus's database and the TaskNotes folder, and restoring from it.

A backup is a folder in BACKUP_DIR:
  YYYY-MM-DD/                          the nightly one
  YYYY-MM-DD_HHMMSS-<reason>/          extra ones ("manual", "before-restore")
each with cerberus.sqlite, tasknotes.tar.gz and manifest.json (every file with its hash).
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import tarfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from .config import Settings
from .db import connect, log_write, set_meta
from .tasknotes.writer import atomic_write, keep_version, sha256

ARCHIVE = "tasknotes.tar.gz"
DBFILE = "cerberus.sqlite"
MANIFEST = "manifest.json"
NIGHTLY = "nightly"


class RestoreError(RuntimeError):
    pass


@dataclass
class BackupInfo:
    name: str
    path: Path
    created: str
    reason: str
    files: int
    size: int


def _tasknotes_files(root: Path) -> dict[str, Path]:
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        out[rel.as_posix()] = p
    return out


def run_backup(settings: Settings, now: datetime, reason: str = NIGHTLY) -> Path:
    """Make a backup. The caller holds the write lock."""
    settings.ensure_dirs()
    name = now.strftime("%Y-%m-%d") if reason == NIGHTLY else f"{now:%Y-%m-%d_%H%M%S}-{reason}"
    dest = settings.backup_dir / name
    if dest.exists():
        dest = settings.backup_dir / f"{name}_{now:%H%M%S}"
    tmp = dest.with_name(dest.name + ".partial")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    # database: SQLite's own online backup
    src = connect(settings.db_path)
    try:
        out = sqlite3.connect(tmp / DBFILE)
        with out:
            src.backup(out)
        out.close()
    finally:
        src.close()
    # TaskNotes folder
    files = _tasknotes_files(settings.tasknotes_dir)
    manifest = {"created": now.isoformat(timespec="seconds"), "reason": reason, "files": {}}
    with tarfile.open(tmp / ARCHIVE, "w:gz") as tar:
        for rel, path in files.items():
            data = path.read_bytes()
            manifest["files"][rel] = sha256(data)
            info = tarfile.TarInfo(name=f"TaskNotes/{rel}")
            info.size = len(data)
            info.mtime = int(path.stat().st_mtime)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    (tmp / MANIFEST).write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    tmp.rename(dest)
    con = connect(settings.db_path)
    try:
        if reason == NIGHTLY:
            set_meta(con, "last_backup", now.isoformat(timespec="seconds"))
        log_write(con, now, dest.name, "backup", {"reason": reason, "files": len(files)}, None, "ok")
    finally:
        con.close()
    prune(settings, now)
    return dest


def list_backups(settings: Settings) -> list[BackupInfo]:
    out = []
    if not settings.backup_dir.is_dir():
        return out
    for d in sorted(settings.backup_dir.iterdir(), reverse=True):
        mf = d / MANIFEST
        if not d.is_dir() or not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text())
        except (OSError, ValueError):
            continue
        size = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
        out.append(BackupInfo(d.name, d, m.get("created", ""), m.get("reason", ""), len(m.get("files", {})), size))
    return out


def prune(settings: Settings, now: datetime) -> list[str]:
    """Keep the newest BACKUP_KEEP nightly backups; extra backups older than BACKUP_KEEP days go."""
    removed = []
    backups = list_backups(settings)
    nightly = [b for b in backups if b.reason == NIGHTLY]
    for b in nightly[settings.backup_keep:]:
        shutil.rmtree(b.path)
        removed.append(b.name)
    cutoff = now - timedelta(days=settings.backup_keep)
    for b in backups:
        if b.reason != NIGHTLY and b.created and datetime.fromisoformat(b.created) < cutoff:
            shutil.rmtree(b.path)
            removed.append(b.name)
    return removed


def nightly_due(settings: Settings, now_local: datetime) -> bool:
    """Is a nightly backup due? (today's is missing and BACKUP_AT has passed, or the last one is >26 h old)."""
    nightly = [b for b in list_backups(settings) if b.reason == NIGHTLY]
    today = now_local.strftime("%Y-%m-%d")
    if any(b.name.startswith(today) for b in nightly):
        return False
    if now_local.time() >= settings.backup_at:
        return True
    if not nightly:
        return True
    last = datetime.fromisoformat(nightly[0].created).replace(tzinfo=None)
    return now_local - last > timedelta(hours=26)


def _get_backup(settings: Settings, name: str) -> tuple[Path, dict]:
    if "/" in name or name.startswith(".") or not name:
        raise RestoreError("invalid backup name")
    d = settings.backup_dir / name
    mf = d / MANIFEST
    if not mf.exists():
        raise RestoreError(f"no backup named {name}")
    return d, json.loads(mf.read_text())


def _safe_rel(rel: str) -> str:
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts or any(part.startswith(".") for part in p.parts):
        raise RestoreError(f"invalid path {rel!r}")
    return p.as_posix()


def _read_member(backup: Path, rel: str) -> bytes:
    with tarfile.open(backup / ARCHIVE, "r:gz") as tar:
        try:
            member = tar.getmember(f"TaskNotes/{rel}")
        except KeyError as e:
            raise RestoreError(f"{rel} is not in this backup") from e
        f = tar.extractfile(member)
        if f is None:
            raise RestoreError(f"{rel} is not a file in this backup")
        return f.read()


def restore_file(settings: Settings, name: str, rel: str, now: datetime) -> str:
    """Put one file back as it was in a backup. The current version goes to versions/ first."""
    rel = _safe_rel(rel)
    backup, manifest = _get_backup(settings, name)
    if rel not in manifest["files"]:
        raise RestoreError(f"{rel} is not in backup {name}")
    data = _read_member(backup, rel)
    target = settings.tasknotes_dir / rel
    version = None
    if target.exists():
        version = keep_version(settings, rel, target.read_bytes(), now)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, data)
    con = connect(settings.db_path)
    try:
        log_write(con, now, rel, "restore-file", {"backup": name},
                  str(version.relative_to(settings.data_dir)) if version else None, "ok")
    finally:
        con.close()
    return rel


def restore_db(settings: Settings, name: str, now: datetime) -> Path:
    """Put the database back as it was. A fresh backup is made first."""
    backup, _ = _get_backup(settings, name)
    safety = run_backup(settings, now, reason="before-restore")
    src = sqlite3.connect(backup / DBFILE)
    dst = connect(settings.db_path)
    try:
        with dst:
            src.backup(dst)
        log_write(dst, now, DBFILE, "restore-db", {"backup": name, "safety": safety.name}, None, "ok")
    finally:
        src.close()
        dst.close()
    return safety


@dataclass
class RestorePlan:
    overwrite: list[str]
    create: list[str]
    delete: list[str]
    unchanged: int


def plan_restore_tasknotes(settings: Settings, name: str) -> RestorePlan:
    _, manifest = _get_backup(settings, name)
    backup_files: dict[str, str] = manifest["files"]
    current = {rel: sha256(p.read_bytes()) for rel, p in _tasknotes_files(settings.tasknotes_dir).items()}
    overwrite = sorted(r for r in backup_files if r in current and current[r] != backup_files[r])
    create = sorted(r for r in backup_files if r not in current)
    delete = sorted(r for r in current if r not in backup_files)
    unchanged = sum(1 for r in backup_files if current.get(r) == backup_files[r])
    return RestorePlan(overwrite, create, delete, unchanged)


def restore_tasknotes(settings: Settings, name: str, now: datetime) -> tuple[RestorePlan, Path]:
    """Put the whole TaskNotes folder back as it was. A fresh backup is made first."""
    backup, _ = _get_backup(settings, name)
    plan = plan_restore_tasknotes(settings, name)
    safety = run_backup(settings, now, reason="before-restore")
    root = settings.tasknotes_dir
    for rel in plan.overwrite + plan.create:
        target = root / _safe_rel(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, _read_member(backup, rel))
    for rel in plan.delete:
        (root / _safe_rel(rel)).unlink(missing_ok=True)
    con = connect(settings.db_path)
    try:
        log_write(con, now, "TaskNotes/", "restore-tasknotes",
                  {"backup": name, "safety": safety.name, "overwrite": len(plan.overwrite),
                   "create": len(plan.create), "delete": len(plan.delete)}, None, "ok")
    finally:
        con.close()
    return plan, safety


def backup_files(settings: Settings, name: str) -> list[str]:
    _, manifest = _get_backup(settings, name)
    return sorted(manifest["files"])
