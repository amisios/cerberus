"""Links that open my daily and weekly notes in Obsidian (on a computer; mobile isn't a goal).

`obsidian://open?vault=<name>&file=<folder/note>` opens the note. If it doesn't exist yet, my Periodic Notes +
Templater setup creates it in the right folder from the template.

- Only the vault's NAME goes into the link; it is the same on all my computers, while the full path depends on
  the user account. It comes from OBSIDIAN_VAULT, or else the last folder of OBSIDIAN_VAULT_DIR.
- Folder and name format: DAILY_NOTE_FOLDER / DAILY_NOTE_FORMAT and WEEKLY_NOTE_FOLDER / WEEKLY_NOTE_FORMAT if set;
  else read from the vault's Periodic Notes settings (when OBSIDIAN_VAULT_DIR is readable here); else Periodic
  Notes' own defaults.
- Formats use Periodic Notes' (moment.js) tokens. Weeks count from Monday (ISO weeks), as in my vault.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import quote

from .config import Settings

DEFAULTS = {"daily": ("", "YYYY-MM-DD"), "weekly": ("", "gggg-[W]ww")}
TOKEN = re.compile(r"\[([^\]]*)\]|YYYY|GGGG|gggg|MMMM|MMM|MM|M|DD|D|dddd|ddd|WW|ww|W|w|YY")
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def moment_format(pattern: str, d: date) -> str:
    """The subset of moment.js tokens that daily/weekly note names use; [text] is literal."""
    iso_year, iso_week, _ = d.isocalendar()

    def token(m: re.Match) -> str:
        if m.group(1) is not None:
            return m.group(1)
        t = m.group(0)
        return {"YYYY": f"{d.year:04d}", "YY": f"{d.year % 100:02d}", "GGGG": f"{iso_year:04d}",
                "gggg": f"{iso_year:04d}", "MMMM": MONTHS[d.month - 1], "MMM": MONTHS[d.month - 1][:3],
                "MM": f"{d.month:02d}", "M": str(d.month), "DD": f"{d.day:02d}", "D": str(d.day),
                "dddd": DAYS[d.weekday()], "ddd": DAYS[d.weekday()][:3], "WW": f"{iso_week:02d}",
                "ww": f"{iso_week:02d}", "W": str(iso_week), "w": str(iso_week)}[t]
    return TOKEN.sub(token, pattern)


def vault_dir(settings: Settings) -> Path | None:
    return Path(settings.obsidian_vault_dir).expanduser() if settings.obsidian_vault_dir else None


def vault_name(settings: Settings) -> str:
    if settings.obsidian_vault:
        return settings.obsidian_vault
    d = vault_dir(settings)
    return d.name if d else ""


def _from_vault(settings: Settings, kind: str) -> tuple[str, str] | None:
    d = vault_dir(settings)
    if not d:
        return None
    try:
        data = json.loads((d / ".obsidian/plugins/periodic-notes/data.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    part = data.get(kind) or {}
    if not part.get("format") and not part.get("folder"):
        return None
    return part.get("folder") or "", part.get("format") or DEFAULTS[kind][1]


def note_path(settings: Settings, kind: str, day: date) -> str:
    """The note's path inside the vault, without .md (e.g. daily_notes/2026/11-November/2026-11-30)."""
    env = {"daily": (settings.daily_note_folder, settings.daily_note_format),
           "weekly": (settings.weekly_note_folder, settings.weekly_note_format)}[kind]
    folder, fmt = env if (env[0] or env[1]) else (_from_vault(settings, kind) or DEFAULTS[kind])
    fmt = fmt or DEFAULTS[kind][1]
    name = moment_format(fmt, day)
    return f"{folder.strip('/')}/{name}" if folder.strip("/") else name


def note_link(settings: Settings, kind: str, day: date) -> str | None:
    name = vault_name(settings)
    if not name:
        return None
    return f"obsidian://open?vault={quote(name, safe='')}&file={quote(note_path(settings, kind, day), safe='')}"
