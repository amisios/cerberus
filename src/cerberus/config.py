"""Settings, read from the environment (the deploy folder's .env)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        return default
    return tuple(x.strip() for x in value.split(",") if x.strip())


class Statuses(tuple):
    """Status values, compared without regard to case (a hand-edited `cancelled` still counts as `Cancelled`;
    otherwise the ticker would tick such an event to done). Written exactly as spelled in the settings."""

    def __contains__(self, value: object) -> bool:
        return isinstance(value, str) and value.casefold() in {s.casefold() for s in self}


def _time(value: str) -> time:
    hh, mm = value.strip().split(":")
    return time(int(hh), int(mm))


def _times(value: str | None, default: tuple[time, ...]) -> tuple[time, ...]:
    if not value:
        return default
    return tuple(sorted(_time(x) for x in value.split(",") if x.strip()))


@dataclass
class Settings:
    tasknotes_dir: Path
    data_dir: Path
    backup_dir: Path
    tz_default: str = "Europe/Berlin"
    tick_every_min: int = 15
    tick_enabled: bool = True
    backup_at: time = field(default_factory=lambda: time(8, 30))
    backup_keep: int = 14
    web_password: str = ""
    web_secret: str = ""
    web_bind: str = "127.0.0.1"
    web_port: int = 8080
    cookie_secure: bool = False
    jobs_enabled: bool = True
    event_default_min: int = 60
    completed_statuses: tuple[str, ...] = ("done", "Cancelled")   # TaskNotes' status values
    task_tag: str = "task"
    event_tag: str = "event"
    archive_tag: str = "archived"
    # --- M2: mail ---
    mail_archiver_url: str = ""
    mail_archiver_key: str = ""
    mail_archiver_public_url: str = ""          # for links in the browser; defaults to mail_archiver_url
    api_min_interval: float = 0.7               # seconds between mail-archiver requests (its limit: 120/min)
    llama_url: str = ""
    decision_model: str = "OpenJev"
    extract_model: str = "Qwen3.8-Flash-Next"
    cerberus_public_url: str = ""               # the web page's address, for links in task files
    fetch_every_min: int = 30
    # fixed times (M5): the night run (chats + waiting mail) and the mail batches during the day
    night_run_at: time = field(default_factory=lambda: time(7, 0))
    mail_batch_at: tuple[time, ...] = (time(10), time(13), time(16), time(19), time(22))
    backfill_days: int = 7
    injection_threshold: float = 0.3
    thread_max_mails: int = 3
    thread_max_days: int = 7
    # who I am, for the models (12 Dec): my names, and addresses of mine that aren't mail-archiver accounts (e.g. a
    # work address I forward from); my accounts' addresses count anyway
    my_names: tuple[str, ...] = ()
    my_addresses: tuple[str, ...] = ()
    skip_folders: tuple[str, ...] = ("Trash", "Drafts", "Κάδος", "Πρόχειρα", "Papierkorb", "Entwürfe")
    spam_folders: tuple[str, ...] = ("Spam", "Junk", "Ανεπιθύμητα")
    # --- M4: Telegram bot ---
    telegram_token: str = ""                    # from @BotFather; only the bot container needs it
    telegram_user_id: int = 0                   # the only Telegram account that gets answers
    internal_api_key: str = ""                  # shared secret: bot → web part's /internal API (off if empty)
    # M8: LLM tools (MCP at /mcp, HTTP at /api/v1). Empty = that role is off; both empty = no API at all.
    cerberus_read_token: str = ""               # reads Incoming, the source texts and the calendar
    cerberus_decide_token: str = ""             # the same, plus the choices (Add, Reject, Apply, Undo, Release)
    cerberus_api_url: str = "http://web:8080"   # where the bot reaches the web part
    morning_at: time = field(default_factory=lambda: time(8, 0))
    chat_model_linger_min: float = 5.0          # keep the model loaded this long after a chat, if Cerberus loaded it
    # --- M5: WhatsApp and Signal from the message archiver ---
    message_archiver_url: str = ""
    message_archiver_token: str = ""            # its READ_TOKEN; only the worker needs it
    message_archiver_public_url: str = ""       # for links in the browser; defaults to message_archiver_url
    chat_day_ends: time = field(default_factory=lambda: time(5, 0))
    chat_context_messages: int = 40             # context: the larger of these messages …
    chat_context_days: int = 5                  # … or these days
    chat_context_max: int = 150                 # … but never more messages than this
    chat_backfill_days: int = 10                # first start: chats active in these days
    keep_text_months: int = 6                   # mail and chat texts older than this are deleted (0 = keep)
    # --- M6: photos and PDFs (Telegram files, mail attachments) ---
    read_model: str = "dots.mocr"               # reads every page (OCR); its text feeds the filter and the fields
    file_extract_model: str = "gemma-4-31B"     # fills the fields for anything with file text
    read_max_pages: int = 5                     # pages read per file
    read_max_files: int = 3                     # files read per mail (or per Telegram album: READ_MAX_PAGES)
    read_min_image_kb: int = 30                 # smaller pictures in mail are logos and signatures: not read
    read_max_file_mb: int = 20                  # larger files are refused (Telegram's own limit for bots is 20 MB)
    # --- links to my daily and weekly notes in Obsidian ---
    obsidian_vault_dir: str = ""                # e.g. ${HOME}/…/<vault name>; only its last folder (the name) is used
    obsidian_vault: str = ""                    # the vault's name, if different from that folder
    daily_note_folder: str = ""                 # empty: from the vault's Periodic Notes settings
    daily_note_format: str = ""
    weekly_note_folder: str = ""
    weekly_note_format: str = ""

    def __post_init__(self) -> None:
        self.completed_statuses = Statuses(self.completed_statuses)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.tz_default)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cerberus.sqlite"

    @property
    def versions_dir(self) -> Path:
        return self.data_dir / "versions"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "cerberus.lock"

    @property
    def files_dir(self) -> Path:
        """Telegram photos and PDFs (M6), one folder per file item, deleted after KEEP_TEXT_MONTHS."""
        return self.data_dir / "files"

    def ensure_dirs(self, backups: bool = True) -> None:
        """The data folders; the backup folder only where backups are made (the web part — the worker's container
        has no backup folder and a read-only filesystem)."""
        for d in (self.data_dir, self.versions_dir, self.files_dir, *((self.backup_dir,) if backups else ())):
            d.mkdir(parents=True, exist_ok=True)

    def session_secret(self) -> str:
        """WEB_SECRET, or a random one kept in the data folder (so sessions survive restarts)."""
        if self.web_secret:
            return self.web_secret
        path = self.data_dir / "web_secret"
        if not path.exists():
            self.data_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(secrets.token_urlsafe(48))
            path.chmod(0o600)
        return path.read_text().strip()

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = dict(os.environ if env is None else env)

        def get(name: str, default: str | None = None) -> str | None:
            v = e.get(name)
            return v if v not in (None, "") else default

        tasknotes = get("TASKNOTES_DIR", "/vault/TaskNotes")  # not used by the worker
        data = get("DATA_DIR")
        if not data:
            raise SystemExit("DATA_DIR must be set (see .env.example)")
        data_dir = Path(data).expanduser()
        s = cls(
            tasknotes_dir=Path(tasknotes).expanduser(),
            data_dir=data_dir,
            backup_dir=Path(get("BACKUP_DIR", str(data_dir / "backups"))).expanduser(),
            tz_default=get("TZ_DEFAULT", "Europe/Berlin"),
            tick_every_min=int(get("TICK_EVERY_MIN", "15")),
            tick_enabled=_bool(get("TICK_ENABLED", "true")),
            backup_at=_time(get("BACKUP_AT", "08:30")),
            backup_keep=int(get("BACKUP_KEEP", "14")),
            web_password=get("WEB_PASSWORD", ""),
            web_secret=get("WEB_SECRET", ""),
            web_bind=get("WEB_BIND", "127.0.0.1"),
            web_port=int(get("WEB_PORT", "8080")),
            cookie_secure=_bool(get("COOKIE_SECURE", "false")),
            jobs_enabled=_bool(get("JOBS_ENABLED", "true")),
            event_default_min=int(get("EVENT_DEFAULT_MIN", "60")),
            completed_statuses=tuple(x.strip() for x in get("COMPLETED_STATUSES", "done,Cancelled").split(",") if x.strip()),
            task_tag=get("TASK_TAG", "task"),
            event_tag=get("EVENT_TAG", "event"),
            archive_tag=get("ARCHIVE_TAG", "archived"),
            mail_archiver_url=(get("MAIL_ARCHIVER_URL", "") or "").rstrip("/"),
            mail_archiver_key=get("MAIL_ARCHIVER_KEY", "") or "",
            mail_archiver_public_url=(get("MAIL_ARCHIVER_PUBLIC_URL", "") or get("MAIL_ARCHIVER_URL", "") or "").rstrip("/"),
            api_min_interval=float(get("API_MIN_INTERVAL", "0.7")),
            llama_url=(get("LLAMA_CPP_URL", "") or "").rstrip("/"),
            decision_model=get("DECISION_MODEL", "OpenJev"),
            extract_model=get("EXTRACT_MODEL", "Qwen3.8-Flash-Next"),
            cerberus_public_url=(get("CERBERUS_PUBLIC_URL", "") or "").rstrip("/"),
            fetch_every_min=int(get("FETCH_EVERY_MIN", "30")),
            night_run_at=_time(get("NIGHT_RUN_AT", "07:00")),
            mail_batch_at=_times(get("MAIL_BATCH_AT"), cls.mail_batch_at),
            backfill_days=int(get("BACKFILL_DAYS", "7")),
            injection_threshold=float(get("INJECTION_THRESHOLD", "0.3")),
            thread_max_mails=int(get("THREAD_MAX_MAILS", "3")),
            thread_max_days=int(get("THREAD_MAX_DAYS", "7")),
            my_names=_list(get("MY_NAMES"), ()),
            my_addresses=tuple(a.lower() for a in _list(get("MY_ADDRESSES"), ())),
            skip_folders=_list(get("SKIP_FOLDERS"), cls.skip_folders),
            spam_folders=_list(get("SPAM_FOLDERS"), cls.spam_folders),
            telegram_token=get("TELEGRAM_TOKEN", "") or "",
            telegram_user_id=int(get("TELEGRAM_USER_ID", "0") or "0"),
            internal_api_key=get("INTERNAL_API_KEY", "") or "",
            cerberus_read_token=(get("CERBERUS_READ_TOKEN", "") or "").strip(),
            cerberus_decide_token=(get("CERBERUS_DECIDE_TOKEN", "") or "").strip(),
            cerberus_api_url=(get("CERBERUS_API_URL", "http://web:8080") or "").rstrip("/"),
            morning_at=_time(get("MORNING_AT", "08:00")),
            chat_model_linger_min=float(get("CHAT_MODEL_LINGER_MIN", "5")),
            message_archiver_url=(get("MESSAGE_ARCHIVER_URL", "") or "").rstrip("/"),
            message_archiver_token=(get("MESSAGE_ARCHIVER_TOKEN", "") or "").strip(),
            message_archiver_public_url=(get("MESSAGE_ARCHIVER_PUBLIC_URL", "") or get("MESSAGE_ARCHIVER_URL", "")
                                         or "").rstrip("/"),
            chat_day_ends=_time(get("CHAT_DAY_ENDS", "05:00")),
            chat_context_messages=int(get("CHAT_CONTEXT_MESSAGES", "40")),
            chat_context_days=int(get("CHAT_CONTEXT_DAYS", "5")),
            chat_context_max=int(get("CHAT_CONTEXT_MAX", "150")),
            chat_backfill_days=int(get("CHAT_BACKFILL_DAYS", "10")),
            keep_text_months=int(get("KEEP_TEXT_MONTHS", "6")),
            read_model=get("READ_MODEL", "dots.mocr") or "dots.mocr",
            file_extract_model=get("FILE_EXTRACT_MODEL", "gemma-4-31B") or "gemma-4-31B",
            read_max_pages=int(get("READ_MAX_PAGES", "5")),
            read_max_files=int(get("READ_MAX_FILES", "3")),
            read_min_image_kb=int(get("READ_MIN_IMAGE_KB", "30")),
            read_max_file_mb=int(get("READ_MAX_FILE_MB", "20")),
            obsidian_vault_dir=os.path.expandvars(get("OBSIDIAN_VAULT_DIR", "") or ""),
            obsidian_vault=get("OBSIDIAN_VAULT", "") or "",
            daily_note_folder=get("DAILY_NOTE_FOLDER", "") or "",
            daily_note_format=get("DAILY_NOTE_FORMAT", "") or "",
            weekly_note_folder=get("WEEKLY_NOTE_FOLDER", "") or "",
            weekly_note_format=get("WEEKLY_NOTE_FORMAT", "") or "",
        )
        ZoneInfo(s.tz_default)  # fail early on a wrong zone name
        return s
