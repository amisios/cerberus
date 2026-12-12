"""Side by side: the chat-day prompts of chat_done_compare.py (old = today's prompt, new = with "done in the chat",
all = new + "list every task, also done ones") on the same chat-days, next to what I decided on the first run's
proposals. Writes summary.md in the results folder and prints the totals.

Usage: uv run python prototypes/chat_done_report.py ../devdata/chat-done-eval
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from cerberus.pipeline.extract_batch import similar

VARIANTS = [("old", "The prompt before the change"), ("new", "New prompt"), ("all", "New prompt, listing done tasks too"),
            ("live", "The prompt as built (with the own-message check)")]


def same(a: dict, b: dict) -> bool:
    return a["kind"] == b["kind"] and (similar(a["title"], b["title"], 0.5)
                                       or (a.get("date") and a.get("date") == b.get("date")
                                           and a.get("start_time") == b.get("start_time")))


def fmt(it: dict) -> str:
    when = " ".join(x for x in (it.get("date") or "", it.get("start_time") or "") if x)
    done = f" ✓ done in the chat ({it['done_time'] or '?'})" if it.get("done") else ""
    return f"{it['kind']} \"{it['title']}\"{' ' + when if when else ''}{done}"


def main() -> None:
    d = Path(sys.argv[1])
    global VARIANTS
    VARIANTS = [(v, label) for v, label in VARIANTS if (d / f"results-{v}.json").exists()]
    runs = {v: {r["mail_id"]: r for r in json.loads((d / f"results-{v}.json").read_text())} for v, _ in VARIANTS}
    ids = list(runs["new"])
    tot = {v: {"task open": 0, "task done": 0, "event": 0, "change": 0, "closes": 0, "errors": 0} for v, _ in VARIANTS}
    lost_events = []
    lines = ["# Chat tasks done in the chat — the prompts side by side (dev copy, Flash-Next)", ""]
    for mid in ids:
        base = runs["new"][mid]
        close_only = base["filter"] == "nothing"
        lines.append(f"## {base['chat']} — {base['chat_day']} (filter: {base['filter']})"
                     + (" — would be read only to close tasks" if close_only else ""))
        if base["old"]:
            lines.append("First run, and what I decided: " + "; ".join(
                f"#{o['id']} {o['kind']} \"{o['title']}\" → {o['status']}" for o in base["old"]))
        for v, label in VARIANTS:
            r = runs[v].get(mid)
            if r is None:
                continue
            t = tot[v]
            t["errors"] += bool(r["error"])
            if not close_only:
                for it in r["new"]:
                    key = "task done" if it["kind"] == "task" and it.get("done") else (
                        "task open" if it["kind"] == "task" else it["kind"])
                    t[key] += 1
            t["closes"] += len(r["closes"])
            items = "; ".join(fmt(it) for it in r["new"]) or "nothing"
            closes = "".join(f"; closes #{c['id']} \"{c['title']}\" ({c['done_time'] or '?'})" for c in r["closes"])
            lines.append(f"- **{label}:** {items}{closes}" + (f" — ERROR {r['error'][:80]}" if r["error"] else ""))
        if not close_only:
            for ev in (it for it in runs["old"][mid]["new"] if it["kind"] == "event"):
                if not any(same(ev, it) for it in runs["new"][mid]["new"]):
                    lost_events.append(f"{base['chat']} {base['chat_day']}: {fmt(ev)}")
        lines.append("")
    head = ["Totals (close-only days not counted for items):", ""]
    head += [f"- {label}: " + ", ".join(f"{k} {n}" for k, n in tot[v].items()) for v, label in VARIANTS]
    head += ["", "Events today's prompt gives that the new prompt doesn't:",
             *([f"- {x}" for x in lost_events] or ["- none"]), ""]
    (d / "summary.md").write_text("\n".join(lines[:2] + head + lines[2:]))
    print("\n".join(head))


if __name__ == "__main__":
    main()
