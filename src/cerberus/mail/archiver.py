"""A small read-only client for mail-archiver's REST API (/api/v1, Bearer key).

- It paces its requests (mail-archiver allows 120 per minute) and waits on 429.
- Times from the API carry no zone marker and are UTC (checked 2026-11-29).
- `/raw` is often missing (404); `/eml` carries the headers.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from typing import Iterator


class ArchiverError(RuntimeError):
    pass


def parse_utc(value: str | None) -> datetime | None:
    """'2026-11-29T00:28:24.529681' (UTC, no marker) → aware UTC datetime. Years < 1980 → None."""
    if not value:
        return None
    s = value.strip().replace("Z", "+00:00")
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # .NET may send 7 fractional digits
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt.year < 1980:
        return None
    return dt.astimezone(timezone.utc)


class ArchiverClient:
    def __init__(self, base_url: str, key: str, min_interval: float = 0.7, timeout: float = 30,
                 max_retries: int = 6, sleep=time.sleep, clock=time.monotonic):
        if not base_url or not key:
            raise ArchiverError("MAIL_ARCHIVER_URL and MAIL_ARCHIVER_KEY must be set")
        self.base = base_url.rstrip("/")
        self.key = key
        self.min_interval = min_interval
        self.timeout = timeout
        self.max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._last = 0.0
        self.requests = 0

    def _open(self, path: str) -> bytes:
        req = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {self.key}",
                                                                "Accept": "application/json, message/rfc822"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.read()

    def _get(self, path: str) -> bytes:
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = self._clock()
            self.requests += 1
            try:
                return self._open(path)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < self.max_retries:
                    retry = e.headers.get("Retry-After") if e.headers else None
                    self._sleep(int(retry) if retry and retry.isdigit() else 20)
                    continue
                raise
        raise ArchiverError("rate limited")

    def _json(self, path: str):
        try:
            return json.loads(self._get(path))
        except urllib.error.HTTPError as e:
            raise ArchiverError(f"GET {path.split('?')[0]}: HTTP {e.code}") from e

    def accounts(self) -> list[dict]:
        data = self._json("/api/v1/accounts")
        return data if isinstance(data, list) else data.get("items", [])

    def pages_sent_since(self, since: date, page_size: int = 100, max_pages: int = 100) -> Iterator[list[dict]]:
        """Mail sent on or after `since`, newest archived first, one page at a time."""
        for page in range(1, max_pages + 1):
            q = urllib.parse.urlencode({"from": since.isoformat(), "pageSize": page_size, "page": page,
                                        "sortBy": "receivedDate", "sortOrder": "desc"})
            data = self._json(f"/api/v1/emails?{q}")
            items = data.get("items", [])
            if not items:
                return
            yield items
            if page >= int(data.get("totalPages") or page):
                return

    def detail(self, mail_id: int) -> dict:
        return self._json(f"/api/v1/emails/{int(mail_id)}")

    def attachment(self, mail_id: int, attachment_id: int) -> bytes:
        try:
            return self._get(f"/api/v1/emails/{int(mail_id)}/attachments/{int(attachment_id)}")
        except urllib.error.HTTPError as e:
            raise ArchiverError(f"GET attachment {attachment_id} of {mail_id}: HTTP {e.code}") from e

    def message(self, mail_id: int) -> bytes | None:
        """The message with its headers: /raw if stored, else /eml. None if neither exists."""
        for ep in ("raw", "eml"):
            try:
                return self._get(f"/api/v1/emails/{int(mail_id)}/{ep}")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise ArchiverError(f"GET /emails/{mail_id}/{ep}: HTTP {e.code}") from e
        return None
