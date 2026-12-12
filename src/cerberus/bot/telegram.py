"""A small Telegram Bot API client: HTTPS, long polling, plain text only (no markup, so nothing can be injected
into formatting). The token is part of every URL, so it is never logged or put into an error message.

One connection is kept open and reused (the bot's loop is sequential: long poll, then answers). New connections
try IPv4 first, with a short connect timeout per address: on some networks Telegram's IPv6 route hangs for ~30 s
(measured 2026-11-29: 2 of 12 IPv6 connects hung 29 s, 0 of 12 over IPv4); the server's firewall allows IPv4 only.
"""

from __future__ import annotations

import http.client
import json
import socket
import ssl

MAX_TEXT = 4000          # Telegram's limit is 4096 characters
HOST = "api.telegram.org"
CONNECT_TIMEOUT = 5.0    # per address
STALE = (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.CannotSendRequest)


class TelegramError(Exception):
    pass


Buttons = list[list[tuple[str, str]]]   # rows of (label, callback data ≤ 64 bytes)


def _markup(buttons: Buttons | None) -> dict | None:
    if not buttons:
        return None
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in buttons]}


def ipv4_first(infos: list) -> list:
    return sorted(infos, key=lambda i: i[0] != socket.AF_INET)


class _Connection(http.client.HTTPSConnection):
    def __init__(self, host: str, timeout: float):
        self._ctx = ssl.create_default_context()
        super().__init__(host, 443, timeout=timeout, context=self._ctx)

    def connect(self) -> None:
        last: OSError | None = None
        for fam, typ, proto, _, addr in ipv4_first(socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)):
            sock = socket.socket(fam, typ, proto)
            sock.settimeout(CONNECT_TIMEOUT)
            try:
                sock.connect(addr)
            except OSError as e:
                sock.close()
                last = e
                continue
            sock.settimeout(self.timeout)
            self.sock = self._ctx.wrap_socket(sock, server_hostname=self.host)
            return
        raise last or OSError("no address for " + self.host)


class Telegram:
    def __init__(self, token: str):
        if not token:
            raise TelegramError("TELEGRAM_TOKEN is not set")
        self._path = f"/bot{token}/"
        self._conn: _Connection | None = None

    def _close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def call(self, method: str, params: dict | None = None, wait: float = 30):
        data = json.dumps({k: v for k, v in (params or {}).items() if v is not None}).encode()
        for attempt in (1, 2):
            reused = self._conn is not None
            if self._conn is None:
                self._conn = _Connection(HOST, wait)
            elif self._conn.sock is not None:
                self._conn.sock.settimeout(wait)
            self._conn.timeout = wait
            try:
                self._conn.request("POST", self._path + method, body=data,
                                   headers={"Content-Type": "application/json", "Connection": "keep-alive"})
                resp = self._conn.getresponse()
                raw, status = resp.read(), resp.status
                break
            except STALE:
                self._close()
                if reused and attempt == 1:
                    continue        # the kept connection had been closed by Telegram: once more, fresh
                raise TelegramError(f"{method}: connection lost") from None
            except (http.client.HTTPException, OSError, ValueError) as e:
                self._close()
                raise TelegramError(f"{method}: {type(e).__name__}") from None
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        if status >= 400:
            raise TelegramError(f"{method}: HTTP {status} {body.get('description', '')}".strip())
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'not ok')}")
        return body.get("result")

    def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        return self.call("getUpdates", {"offset": offset, "timeout": timeout,
                                        "allowed_updates": ["message", "callback_query"]}, wait=timeout + 15) or []

    def send(self, chat_id: int, text: str, buttons: Buttons | None = None, reply_to: int | None = None) -> int:
        r = self.call("sendMessage", {"chat_id": chat_id, "text": text[:MAX_TEXT], "reply_markup": _markup(buttons),
                                      "reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}
                                      if reply_to else None})
        return r["message_id"]

    def edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> None:
        try:
            self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text[:MAX_TEXT],
                                          "reply_markup": _markup(buttons)})
        except TelegramError as e:
            if "message is not modified" not in str(e):
                raise

    def answer(self, callback_id: str, text: str | None = None) -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def download(self, file_id: str, max_bytes: int) -> bytes:
        """M6: a file I sent (photo or document): getFile, then a GET from the file path. Bots may download up to
        20 MB; larger files raise TelegramError."""
        info = self.call("getFile", {"file_id": file_id}) or {}
        if (info.get("file_size") or 0) > max_bytes or not info.get("file_path"):
            raise TelegramError("getFile: the file is too large")
        path = "/file" + self._path + info["file_path"]
        for attempt in (1, 2):
            if self._conn is None:
                self._conn = _Connection(HOST, 60)
            elif self._conn.sock is not None:
                self._conn.sock.settimeout(60)
            try:
                self._conn.request("GET", path, headers={"Connection": "keep-alive"})
                resp = self._conn.getresponse()
                data, status = resp.read(), resp.status     # getFile said it's within the limit
                break
            except STALE:
                self._close()
                if attempt == 1:
                    continue
                raise TelegramError("download: connection lost") from None
            except (http.client.HTTPException, OSError) as e:
                self._close()
                raise TelegramError(f"download: {type(e).__name__}") from None
        if status >= 400:
            raise TelegramError(f"download: HTTP {status}")
        if len(data) > max_bytes:
            raise TelegramError("download: the file is too large")
        return data

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in commands]})
