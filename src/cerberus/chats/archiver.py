"""A small read-only client for my message archiver's HTTP API (Bearer READ_TOKEN).

`/api/chats` lists chats, most recent first; `/api/conversation` gives one chat's messages in time order
(at most 500 per call, dates by the day). Times are ISO with an offset. Chats hidden from LLMs don't exist here.
Error messages never contain the token.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

MAX_CONVERSATION = 500


class ChatArchiverError(RuntimeError):
    pass


class ChatArchiverClient:
    def __init__(self, base_url: str, token: str, timeout: float = 90):
        if not base_url or not token:
            raise ChatArchiverError("MESSAGE_ARCHIVER_URL and MESSAGE_ARCHIVER_TOKEN must be set")
        self.base, self._token, self.timeout = base_url.rstrip("/"), token, timeout
        self.requests = 0

    def _get(self, path: str, **params):
        url = self.base + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}",
                                                   "Accept": "application/json"})
        self.requests += 1
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise ChatArchiverError(f"{path}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ChatArchiverError(f"{path}: {type(e).__name__}") from None

    def chats(self, limit: int = 200, offset: int = 0) -> list[dict]:
        return self._get("/api/chats", limit=limit, offset=offset).get("chats") or []

    def conversation(self, chat_id: int, from_day: str, limit: int = MAX_CONVERSATION) -> list[dict]:
        return self._get("/api/conversation", chat=chat_id, **{"from": from_day}, limit=limit).get("messages") or []

    def person_notes(self, values: list[str]) -> dict[str, list[str]]:
        """M7: whose person note each value (number, email, Signal UUID, WhatsApp number/JID) is, from my contacts'
        links to their notes: {value: [person note, …]} (only values with a note)."""
        out: dict[str, list[str]] = {}
        values = list(dict.fromkeys(v for v in values if v))
        for i in range(0, len(values), 50):
            res = self._get("/api/person", value=values[i:i + 50])
            for r in res.get("results") or []:
                notes = [m.get("person_note") for m in r.get("matches") or [] if m.get("person_note")]
                if notes:
                    out[r.get("input")] = list(dict.fromkeys(notes))
        return out
