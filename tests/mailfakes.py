"""Fake mail-archiver and fake llama.cpp router for tests (made-up mails only)."""

from __future__ import annotations

from datetime import date


def eml(message_id: str, *, in_reply_to: str | None = None, refs: str | None = None, dmarc: str = "pass",
        unsubscribe: bool = False, ics: str | None = None) -> bytes:
    lines = [
        "Authentication-Results: mx.example.net; dkim=pass header.i=@example.org; spf=pass smtp.mailfrom=example.org;"
        f" dmarc={dmarc} header.from=example.org",
        f"Message-ID: {message_id}",
    ]
    if in_reply_to:
        lines.append(f"In-Reply-To: {in_reply_to}")
    if refs:
        lines.append(f"References: {refs}")
    if unsubscribe:
        lines.append("List-Unsubscribe: <mailto:unsub@example.org>")
    if ics:
        lines += ["Subject: x", "MIME-Version: 1.0", 'Content-Type: multipart/mixed; boundary="B"', "", "--B",
                  "Content-Type: text/plain", "", "body", "--B", 'Content-Type: text/calendar; method=REQUEST; charset="UTF-8"',
                  "", ics.replace("\n", "\r\n"), "--B--", ""]
    else:
        lines += ["Subject: x", "", "body"]
    return "\r\n".join(lines).encode()


def mail(mid: int, account: int, sent: str, subject: str, text: str, *, sender: str = "Sam Example <sam@example.org>",
         to: str = "me@example.net", folder: str = "INBOX", html: str | None = None, message_id: str | None = None,
         in_reply_to: str | None = None, refs: str | None = None, outgoing: bool = False, raw: bool = True,
         ics: str | None = None) -> dict:
    message_id = message_id or f"<m{mid}@example.org>"
    return {
        "list": {"id": mid, "accountId": account, "subject": subject, "from": sender, "to": to, "sentDate": sent,
                 "isOutgoing": outgoing, "hasAttachments": False, "folderName": folder},
        "detail": {"id": mid, "accountId": account, "subject": subject, "from": sender, "to": to, "cc": "",
                   "sentDate": sent, "receivedDate": sent, "isOutgoing": outgoing, "folderName": folder,
                   "messageId": message_id.strip("<>"), "textBody": text, "htmlBody": html, "attachments": [],
                   "hasRawMessage": False},
        "eml": eml(message_id, in_reply_to=in_reply_to, refs=refs, ics=ics) if raw else None,
    }


class FakeArchiver:
    def __init__(self, accounts: list[dict], mails: list[dict]):
        self._accounts = accounts
        self.mails = {m["list"]["id"]: m for m in mails}
        self.requests = 0
        self.detail_calls: list[int] = []

    def accounts(self):
        self.requests += 1
        return self._accounts

    def pages_sent_since(self, since: date, page_size: int = 100, max_pages: int = 100):
        self.requests += 1
        items = [m["list"] for m in self.mails.values() if m["list"]["sentDate"][:10] >= since.isoformat()]
        yield sorted(items, key=lambda i: i["id"], reverse=True)

    def detail(self, mail_id: int) -> dict:
        self.requests += 1
        self.detail_calls.append(mail_id)
        return self.mails[mail_id]["detail"]

    def message(self, mail_id: int):
        self.requests += 1
        return self.mails[mail_id]["eml"]


def answers(kind="personal", money="none", importance=2.0, appointment="none", todo="none", injection=0.01):
    def choice(c):
        return {"choice": c, "probabilities": {c: 0.9}}
    return {"injection": {"noul": injection}, "kind": choice(kind), "money": choice(money),
            "importance": {"score": importance}, "appointment": choice(appointment), "todo": choice(todo)}


class FakeRouter:
    def __init__(self, answer_fn=None, states: dict | None = None, blocker_seq: list | None = None, extract_fn=None):
        self.answer_fn = answer_fn or (lambda state: answers())
        self.extract_fn = extract_fn or (lambda prompt: {"items": []})
        self.states_ = states or {}
        self.blocker_seq = list(blocker_seq or [])
        self.calls: list[str] = []
        self.unloaded: list[str] = []

    def blockers(self, model):
        if self.blocker_seq:
            return self.blocker_seq.pop(0)
        return [f"{m} ({s})" for m, s in self.states_.items() if m != model and s in ("loaded", "loading")]

    def is_loaded(self, model):
        return self.states_.get(model) in ("loaded", "loading")

    def unload(self, model):
        self.unloaded.append(model)

    def chat_json(self, model, system, user, schema, max_tokens=900):
        self.calls.append(user)
        return self.extract_fn(user)

    def systemone(self, model, state, questions):
        self.calls.append(state)
        a = self.answer_fn(state)
        return {k: v for k, v in a.items() if k in questions}


# ---------- M5: the message archiver ----------

class FakeMessageArchiver:
    """Like chats/archiver.py: chats most recent first; a chat's messages from a day on, in time order."""

    def __init__(self, chats: list[dict], messages: dict[int, list[dict]]):
        self.chats_, self.messages = chats, messages
        self.requests = 0
        self.conversation_calls: list[tuple[int, str]] = []

    def chats(self, limit: int = 200, offset: int = 0) -> list[dict]:
        self.requests += 1
        ordered = sorted(self.chats_, key=lambda c: c.get("last_message") or "", reverse=True)
        return ordered[offset:offset + limit]

    def conversation(self, chat_id: int, from_day: str, limit: int = 500) -> list[dict]:
        self.requests += 1
        self.conversation_calls.append((chat_id, from_day))
        msgs = [m for m in self.messages.get(chat_id, []) if m["time"][:10] >= from_day]
        return sorted(msgs, key=lambda m: m["time"])[:limit]


def chat(chat_id: int, name: str, last: str, kind: str = "direct", network: str = "whatsapp",
         account: str = "Personal") -> dict:
    return {"chat_id": chat_id, "network": network, "account": account, "kind": kind, "name": name,
            "identifier": f"id-{chat_id}", "messages": 10, "last_message": last}


def cmsg(mid: int, chat_id: int, time: str, text: str, sender: str = "Anna", from_me: bool = False,
         contact: bool = True, sender_id: str = "+491700000001", **extra) -> dict:
    m = {"message_id": mid, "chat_id": chat_id, "time": time, "sender": "me" if from_me else sender,
         "sender_identifier": sender_id, "from_me": from_me, "text": text}
    if not from_me:
        m["sender_in_address_book"] = contact
    m.update(extra)
    return m
