"""The bot's client for the web part's internal API (the bot has no database and no vault of its own)."""

from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime


class ApiError(Exception):
    def __init__(self, message: str, reason: str = ""):
        super().__init__(message)
        self.reason = reason            # why the web part refused (shown to me), e.g. "not a photo or a PDF"


class CerberusApi:
    def __init__(self, base_url: str, key: str):
        if not key:
            raise ApiError("INTERNAL_API_KEY is not set")
        self.base, self._key = base_url.rstrip("/"), key

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self._key}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ApiError(f"{path}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ApiError(f"{path}: {type(e).__name__}") from None

    def agenda(self, which: str) -> str:
        return self._req("GET", "/internal/agenda?" + urllib.parse.urlencode({"which": which}))["text"]

    def review_next(self, later: set[int], first: int | None = None) -> dict:
        """Going through Incoming: {waiting, later, proposal} — the next waiting proposal not set aside (or `first`)."""
        q = {"later": ",".join(str(i) for i in sorted(later))}
        if first:
            q["first"] = str(first)
        return self._req("GET", "/internal/review/next?" + urllib.parse.urlencode(q))

    def incoming_count(self) -> int:
        return self._req("GET", "/internal/incoming-count")["waiting"]

    def chat(self, text: str, *, forwarded: bool, sent_at: datetime, corrects: int | None) -> dict:
        """{"ok": True, "job": id}, or for a correction of a proposal handled already {"ok": False, "error",
        "proposal"}."""
        return self._req("POST", "/internal/chat", {"text": text, "forwarded": forwarded,
                                                     "sent_at": sent_at.isoformat(), "corrects": corrects})

    def upload(self, files: list[tuple[str, bytes]], *, caption: str, forwarded: bool, sent_at: datetime) -> int:
        """M6: my photo(s) or PDF → a file job. A refused file raises ApiError with the reason."""
        boundary = "cerberus" + secrets.token_hex(12)
        parts = []
        for key, value in (("caption", caption), ("forwarded", "1" if forwarded else ""),
                           ("sent_at", sent_at.isoformat())):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        for name, data in files:
            safe = "".join(ch for ch in name if ch.isalnum() or ch in "._- ")[:80] or "file"
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{safe}"\r\n'
                         f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(self.base + "/internal/upload", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {self._key}",
                                              "Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())["job"]
        except urllib.error.HTTPError as e:
            reason = ""
            try:
                reason = json.loads(e.read() or b"{}").get("detail") or ""
            except ValueError:
                pass
            raise ApiError(f"/internal/upload: HTTP {e.code}", reason) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ApiError(f"/internal/upload: {type(e).__name__}") from None

    def release_file(self, job: int) -> dict:
        return self._req("POST", f"/internal/files/{job}/release")

    def updates(self) -> dict:
        return self._req("GET", "/internal/updates")

    def seen(self, job: int) -> None:
        self._req("POST", f"/internal/jobs/{job}/seen")

    def add(self, proposal_id: int) -> dict:
        return self._req("POST", f"/internal/incoming/{proposal_id}/add")

    def states(self, proposal_ids: list[int]) -> list[dict]:
        return self._req("POST", "/internal/incoming/states", {"ids": proposal_ids})["proposals"]

    def cancel(self, proposal_id: int) -> dict:
        return self._req("POST", f"/internal/incoming/{proposal_id}/cancel")

    def already(self, proposal_id: int) -> dict:
        return self._req("POST", f"/internal/incoming/{proposal_id}/already")

    def dismiss(self, proposal_id: int) -> dict:
        return self._req("POST", f"/internal/incoming/{proposal_id}/dismiss")

    def undo(self, proposal_id: int) -> dict:
        return self._req("POST", f"/internal/incoming/{proposal_id}/undo")

    def morning_claim(self) -> dict:
        """{text, waiting}: the morning message (text None if not now) and how many proposals wait."""
        return self._req("POST", "/internal/morning/claim")

    def morning(self, on: bool) -> dict:
        return self._req("POST", "/internal/morning", {"on": on})
