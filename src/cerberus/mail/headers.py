"""Headers from the full message (/eml): threading and checks that need no model."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from email.policy import compat32
from email.utils import getaddresses, parseaddr

_MSGID = re.compile(r"<[^<>\s]+>")


@dataclass
class Headers:
    message_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = field(default_factory=list)
    spf: str | None = None
    dkim: str | None = None
    dmarc: str | None = None
    list_unsubscribe: bool = False
    list_id: bool = False


def _first(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.I)
    return m[1].lower() if m else None


def parse_headers(data: bytes | None) -> Headers:
    if not data:
        return Headers()
    msg = BytesHeaderParser(policy=compat32).parsebytes(data)
    h = Headers()
    mid = _MSGID.findall(str(msg.get("Message-ID", "")))
    h.message_id = mid[0] if mid else None
    irt = _MSGID.findall(str(msg.get("In-Reply-To", "")))
    h.in_reply_to = irt[0] if irt else None
    h.references = _MSGID.findall(str(msg.get("References", "")))
    # The topmost Authentication-Results is the one written by the receiving server.
    auth = msg.get_all("Authentication-Results") or []
    if auth:
        top = re.sub(r"\s+", " ", str(auth[0]))
        h.spf = _first(r"\bspf=(\w+)", top)
        h.dkim = _first(r"\bdkim=(\w+)", top)
        h.dmarc = _first(r"\bdmarc=(\w+)", top)
    h.list_unsubscribe = bool(msg.get("List-Unsubscribe"))
    h.list_id = bool(msg.get("List-Id"))
    return h


def split_address(value: str | None) -> tuple[str, str]:
    """'Name <a@b.c>' → ('Name', 'a@b.c')."""
    name, addr = parseaddr(value or "")
    return name.strip(), addr.strip().lower()


def addresses(value: str | list | None) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    return [a.lower() for _, a in getaddresses([value]) if a]
