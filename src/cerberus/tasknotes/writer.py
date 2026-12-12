"""Safe changes to task files.

Every change:
1. checks the file is still exactly what was read (hash), otherwise Conflict;
2. keeps the old copy in DATA_DIR/versions/YYYY-MM-DD/;
3. changes only the given frontmatter lines (plus dateModified); the rest stays byte for byte;
4. writes a hidden temp file next to it and swaps it in (os.replace);
5. logs the change in the database.

Values are written plain (dates, status names). Anything taken from outside text must go through
`quote()` first (M3).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from ..config import Settings
from ..db import log_write
from . import fields as F
from .dates import modified_stamp
from .model import Task


class Conflict(RuntimeError):
    """The file changed since it was read (an edit in Obsidian, or a sync tool)."""


class NoFrontmatter(ValueError):
    pass


def quote(value: str) -> str:
    """A double-quoted YAML string (JSON strings are valid YAML)."""
    return json.dumps(value, ensure_ascii=False)


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _split(text: str) -> tuple[str, list[str], list[str], list[str]]:
    nl = _newline(text)
    lines = text.split(nl)
    if not lines or lines[0].strip() != "---":
        raise NoFrontmatter("file has no frontmatter")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return nl, lines[:1], lines[1:i], lines[i:]
    raise NoFrontmatter("frontmatter is not closed")


def _key_index(fm: list[str], key: str) -> int | None:
    pat = re.compile(rf"^{re.escape(key)}\s*:(\s|$)")
    for i, line in enumerate(fm):
        if pat.match(line):
            return i
    return None


def _block_end(fm: list[str], i: int) -> int:
    """Index after the key at i and its continuation lines (indented lines or '- ' items)."""
    j = i + 1
    while j < len(fm) and fm[j] and (fm[j][0] in " \t" or fm[j].startswith("-")):
        j += 1
    return j


def set_scalar(fm: list[str], key: str, value: str) -> None:
    i = _key_index(fm, key)
    line = f"{key}: {value}"
    if i is None:
        fm.append(line)
    else:
        fm[i:_block_end(fm, i)] = [line]


def set_list(fm: list[str], key: str, items: list[str]) -> None:
    i = _key_index(fm, key)
    prefix = "  - "
    if i is not None:
        end = _block_end(fm, i)
        for line in fm[i + 1:end]:
            m = re.match(r"^(\s*-\s+)", line)
            if m:
                prefix = m[1]
                break
    new = [f"{key}: []"] if not items else [f"{key}:"] + [f"{prefix}{x}" for x in items]
    if i is None:
        fm.extend(new)
    else:
        fm[i:_block_end(fm, i)] = new


def remove_key(fm: list[str], key: str) -> None:
    i = _key_index(fm, key)
    if i is not None:
        del fm[i:_block_end(fm, i)]


def edit_text(text: str, scalars: dict[str, str] | None = None, lists: dict[str, list[str]] | None = None,
              remove: list[str] | None = None) -> str:
    nl, head, fm, rest = _split(text)
    for k in remove or []:
        remove_key(fm, k)
    for k, v in (scalars or {}).items():
        set_scalar(fm, k, v)
    for k, v in (lists or {}).items():
        set_list(fm, k, v)
    return nl.join(head + fm + rest)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def keep_version(settings: Settings, rel: str, data: bytes, now: datetime) -> Path:
    stamp = now.strftime("%H%M%S")
    dest = settings.versions_dir / now.strftime("%Y-%m-%d") / f"{rel}.{stamp}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while dest.exists():
        dest = dest.with_name(f"{Path(rel).name}.{stamp}-{n}")
        n += 1
    dest.write_bytes(data)
    return dest


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".cerberus-tmp-{path.name}")
    tmp.write_bytes(data)
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def update_task(settings: Settings, con: sqlite3.Connection, task: Task, *, action: str, now: datetime,
                scalars: dict[str, str] | None = None, lists: dict[str, list[str]] | None = None,
                remove: list[str] | None = None) -> str:
    """Apply a change to one task file. The caller holds the write lock. Returns the new file hash."""
    data = task.path.read_bytes()
    if sha256(data) != task.file_hash:
        log_write(con, now, task.rel, action, {"scalars": scalars, "lists": lists, "remove": remove}, None, "conflict")
        raise Conflict(f"{task.rel} changed since it was read")
    scalars = dict(scalars or {})
    scalars[F.DATE_MODIFIED] = modified_stamp(now, settings.tz)
    new_text = edit_text(data.decode("utf-8"), scalars, lists, remove)
    new_data = new_text.encode("utf-8")
    version = keep_version(settings, task.rel, data, now)
    atomic_write(task.path, new_data)
    log_write(con, now, task.rel, action, {"scalars": scalars, "lists": lists, "remove": remove},
              str(version.relative_to(settings.data_dir)), "ok")
    return sha256(new_data)
