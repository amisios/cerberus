"""The filter rules: plain code on top of the model's answers. Order matters.

1. hidden instructions for an AI at or above INJECTION_THRESHOLD → suspicious
2. newsletter, marketing, spam, phishing                         → filtered
3. an appointment/event, or something to do                     → passed (waits for M3: filling in fields)
4. everything else                                               → nothing
"""

from __future__ import annotations

FILTERED_KINDS = {"newsletter", "marketing", "spam", "phishing"}
RESULTS = ["suspicious", "filtered", "passed", "nothing"]


def classify(parsed: dict[str, dict], threshold: float) -> tuple[str, str]:
    inj = (parsed.get("injection") or {}).get("value") or 0.0
    if inj >= threshold:
        return "suspicious", f"hidden instructions for an AI: {inj:.2f} (threshold {threshold:.2f})"
    kind = (parsed.get("kind") or {}).get("answer")
    if kind in FILTERED_KINDS:
        return "filtered", f"kind: {kind}"
    appt = (parsed.get("appointment") or {}).get("answer")
    todo = (parsed.get("todo") or {}).get("answer")
    found = [x for x in (f"appointment: {appt}" if appt and appt != "none" else None,
                         f"to do: {todo}" if todo and todo != "none" else None) if x]
    if found:
        return "passed", ", ".join(found)
    return "nothing", "no appointment and nothing to do"
