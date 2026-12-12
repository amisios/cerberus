"""Calendar invitations (text/calendar parts and .ics attachments), read with plain code — no model.

A REQUEST/PUBLISH becomes an event; a CANCEL (or STATUS:CANCELLED) becomes a "changes an existing
appointment" item. Times with a zone are converted to the default zone. A repeating invitation
keeps its rule in TaskNotes format (DTSTART:…;FREQ=…).
"""

from __future__ import annotations

import email
import email.policy
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from icalendar import Calendar

from ..pipeline.items import plain
from .threads import PREFIX
from .archiver import ArchiverClient, ArchiverError


def calendar_texts(raw: bytes | None) -> list[str]:
    if not raw:
        return []
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    out = []
    for part in msg.walk():
        ctype = part.get_content_type()
        name = (part.get_filename() or "").lower()
        if ctype == "text/calendar" or name.endswith(".ics"):
            data = part.get_payload(decode=True) or b""
            text = data.decode(part.get_content_charset() or "utf-8", errors="replace")
            if "BEGIN:VCALENDAR" in text and text not in out:
                out.append(text)
    return out


def attachment_calendars(client: ArchiverClient, mail_id: int, attachments_json: str | None) -> list[str]:
    """Fallback when the exported message has no calendar part: download .ics attachments."""
    out = []
    for a in json.loads(attachments_json or "[]"):
        if a.get("id") is None:
            continue
        if "calendar" in (a.get("type") or "") or (a.get("name") or "").lower().endswith(".ics"):
            try:
                text = client.attachment(mail_id, a["id"]).decode("utf-8", errors="replace")
            except ArchiverError:
                continue
            if "BEGIN:VCALENDAR" in text:
                out.append(text)
    return out


def _local(value, tz: ZoneInfo) -> datetime | date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(tz).replace(tzinfo=None)
        return value
    return value


def parse_invites(texts: list[str], tz: ZoneInfo) -> list[dict]:
    items, seen = [], set()
    for text in texts:
        try:
            cal = Calendar.from_ical(text)
        except Exception:  # noqa: BLE001 - a broken invitation is skipped
            continue
        method = str(cal.get("METHOD", "")).upper()
        for ev in cal.walk("VEVENT"):
            uid = str(ev.get("UID", ""))
            key = (uid, str(ev.get("RECURRENCE-ID", "")), str(ev.get("SEQUENCE", "")))
            if key in seen:
                continue
            seen.add(key)
            if ev.get("DTSTART") is None:
                continue
            start = _local(ev.decoded("DTSTART"), tz)
            if ev.get("DTEND") is not None:
                end = _local(ev.decoded("DTEND"), tz)
            elif ev.get("DURATION") is not None:
                end = start + ev.decoded("DURATION")
            else:
                end = None
            cancelled = method == "CANCEL" or str(ev.get("STATUS", "")).upper() == "CANCELLED"
            timed = isinstance(start, datetime)
            day = start.date() if timed else start
            item = {
                "kind": "change" if cancelled else "event",
                "title": plain(PREFIX.sub("", str(ev.get("SUMMARY", ""))), 80) or "Invitation",
                "date": day.isoformat(),
                "start_time": start.strftime("%H:%M") if timed else None,
                "end_time": end.strftime("%H:%M") if timed and isinstance(end, datetime) and end.date() == day
                and end > start else None,
                "location": plain(str(ev.get("LOCATION", "")), 120) or None,
                "timezone": None,  # already converted to the default zone
                "recurrence": None,
                "cancelled": cancelled,
                "uid": uid,
            }
            if not timed and isinstance(end, date) and (end - day) > timedelta(days=1):
                item["multi_day_until"] = (end - timedelta(days=1)).isoformat()
            rrule = ev.get("RRULE")
            if rrule and not cancelled:
                rule = rrule.to_ical().decode()
                stamp = day.strftime("%Y%m%d")
                item["recurrence"] = f"DTSTART:{stamp};{rule}"
            items.append(item)
    return items
