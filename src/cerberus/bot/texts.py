"""What the bot says. Plain text only, made by code from checked fields (never mail text)."""

from __future__ import annotations

from datetime import date

HELP = """I'm Cerberus. Type an appointment or a task, e.g.
  dentist Thursday 3pm
  pay rent by the 1st #personal
  call Anna tomorrow 18:00
I show what I understood and put it into Incoming, with your own words as the entry's note: decide there (on the
web page) or here with /incoming. Reply to my message to correct it; what I can't fill in, you fill in there.

Or send a photo or a PDF (a poster, a letter, a ticket), with a note as caption if you like ("only the talk on
Thursday #work"). Several photos at once are read as one document. Send a letter as a file for the best quality.

/today · /tomorrow · /week — what's planned
/incoming — go through Incoming, one at a time: Add, Reject, Edit…
/morning on|off — the morning message"""

NOTHING = ("I couldn't find an appointment or a task in that. Try e.g. \"dentist Thursday 3pm\" "
           "or \"pay rent by the 1st\".")
EDIT_HELP = ("What should change? Just write it, e.g. \"at 4pm\", \"on Friday\", \"title: Dentist Dr. Example\", "
             "\"it's a task\". (Or edit it in Cerberus under Incoming.)")
NOT_TEXT = "I read typed text, photos and PDFs — not this kind of message."
NOT_FILE = "I can read photos (JPEG, PNG, WebP) and PDFs, not this kind of file."
TOO_LARGE = "That file is too large for me (at most {mb} MB)."
READING_FILE = "Reading it… (a minute or two: the models load one after the other)"
FILE_NOTHING = "I read it, but found no appointment or task in it ({why})."
FILE_HELD = ("⚠ I held it back: it contains instructions for an AI (a prompt injection). Read anyway only if you "
             "trust it; the proposals will carry a warning.")
FILE_EMPTY = "I read it, but found nothing to add."
READ_ANYWAY = "📖 Read anyway"


def _day(iso: str | None) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    return f"{d:%a} {d.day} {d:%b %Y}"


def when_text(p: dict) -> str:
    day, s, e = _day(p.get("date")), p.get("start_time"), p.get("end_time")
    if p.get("kind") == "task":
        if not day:
            return "no deadline"
        return f"due {day}" + (f" by {s}" if s else "")
    if not day:
        return "no date"
    return f"{day}, " + (f"{s}–{e}" if s and e else (s if s else "all day"))


def proposal_text(p: dict, default_tz: str, change_note: str = "Change it in TaskNotes yourself if it's there.") -> str:
    head = {"event": "📅 Event", "task": "☑️ Task"}.get(p.get("kind"), "🔁 Changes an existing appointment")
    lines = [f"{head}: {p.get('title')}", when_text(p)]
    if p.get("location"):
        lines.append(f"📍 {p['location']}")
    if p.get("timezone") and p["timezone"] != default_tz and p.get("start_time"):
        lines.append(f"(times in {p['timezone']}; they go into TaskNotes in {default_tz})")
    if p.get("tag"):
        lines.append(" ".join(f"#{t}" for t in p["tag"].split()))
    if p.get("warning"):
        lines.append(f"⚠ {p['warning']}")
    if p.get("kind") == "change" and change_note:
        lines.append(change_note)
    return "\n".join(lines)


# ---------- a note or file I sent: it waits in Incoming (no buttons; 7 Dec) ----------

IN_INCOMING = "📥 In Incoming"
DECIDE_HINT = "Decide in Incoming or with /incoming. Reply to this message to correct it."
CORRECTION_EMPTY = "I couldn't apply that correction; the proposal in Incoming is unchanged."
NOT_CORRECTED = "Not corrected: that proposal was already handled{state}. Send a new note if something changed."
STATES = {"added": "✅ Added to TaskNotes", "rejected": "✖ Not added", "already": "📅 Already in your calendar",
          "replaced": "✏️ Replaced by a newer version", "applied": "🔁 Applied", "dismissed": "✖ Dismissed",
          "resolved": "☑️ Done in the chat", "repeat": "🔁 Already a repeat"}
BY = {"web": "on the web page", "bot": "here in the chat", "llm": "by the LLM"}


def incoming_text(p: dict, default_tz: str) -> str:
    return "\n".join([IN_INCOMING, proposal_text(p, default_tz, "Apply it in Incoming on the web page."), "",
                      DECIDE_HINT])


def state_line(p: dict) -> str:
    """What became of a proposal, and where: "✅ Added to TaskNotes — on the web page"."""
    line = STATES.get(p.get("status"), p.get("status") or "handled")
    by = BY.get(p.get("decided_by") or "")
    return f"{line} — {by}" if by else line


def handled_text(p: dict, default_tz: str) -> str:
    return f"{state_line(p)}\n" + proposal_text(p, default_tz, "")


def buttons(p: dict) -> list[list[tuple[str, str]]]:
    pid = p["id"]
    if p.get("kind") == "change":
        return [[("✖ Dismiss", f"c:{pid}")]]
    return [[("✅ Add", f"a:{pid}"), ("✏️ Edit", f"e:{pid}"), ("✖ Cancel", f"c:{pid}")]]


# ---------- going through Incoming, one at a time, in one message ----------

REVIEW_DONE = {"ia": "✅ Added", "ir": "✖ Rejected", "ik": "📅 Already in your calendar", "id": "✖ Dismissed"}


def review_text(r: dict, default_tz: str, last: str | None = None, web: str = "") -> str:
    """r = {waiting, later, proposal}; last = what the previous press did."""
    lines = [f"Incoming: {r['waiting']} waiting" + (f" ({r['later']} for later)" if r.get("later") else "")]
    if last:
        lines.append(last)
    p = r.get("proposal")
    lines.append("")
    if p is None:
        lines.append(f"Nothing more for now: {r['later']} set aside for later (they still wait)." if r.get("later")
                     else "Nothing more waiting.")
        return "\n".join(lines)
    apply = "Apply it on the web page" + (f": {web}/incoming/{p['id']}/apply" if web else " (Incoming → Apply…).")
    lines.append(proposal_text(p, default_tz, change_note=apply))
    if p.get("source"):
        lines.append(p["source"])
    if p.get("people"):
        lines.append("👥 " + ", ".join(p["people"]))
    if p.get("overlaps"):
        lines.append("⚠ Already at that time: " + "; ".join(p["overlaps"]))
    return "\n".join(lines)


def review_buttons(p: dict | None, undo: int | None = None) -> list[list[tuple[str, str]]] | None:
    rows: list[list[tuple[str, str]]] = []
    if p is not None:
        pid = p["id"]
        if p.get("kind") == "change":
            rows.append([("✖ Dismiss", f"id:{pid}"), ("⏭ Later", f"il:{pid}")])
        else:
            rows.append([("✅ Add", f"ia:{pid}"), ("✖ Reject", f"ir:{pid}"), ("📅 Already", f"ik:{pid}")])
            rows.append([("✏️ Edit", f"ie:{pid}"), ("⏭ Later", f"il:{pid}")])
    if undo:
        rows.append([("↩ Undo", f"iu:{undo}")])
    return rows or None

