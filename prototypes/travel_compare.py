"""Flights (2026-12-04): the filter's appointment question v2 vs v3 (v3 counts a booked trip as "travel"), and the
field-filling of trips with time zones. Read-only: the database is opened read-only; results go to a folder outside
the repo (they hold mail content).

1. OpenJev answers the appointment question in both wordings on: the dev copy's travel mails (airlines, booking
   sites, rail), a sample of other mails the filter found nothing in (false positives?), and the made-up set. The
   filter result is recomputed with the mail's stored answers to the other questions.
2. Flash-Next fills the fields (the mail prompt as built, with the trip rules) for the travel mails that pass with
   v3; the times are shown in the departure zone and in Berlin.

Usage (from cerberus/):
  set -a; source <your env file>; set +a
  uv run python prototypes/travel_compare.py ../devdata/travel-eval [--others 60]
One model at a time; a model is unloaded at the end of its phase only if this script loaded it.
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cerberus.config import Settings
from cerberus.incoming.actions import to_default
from cerberus.llm.decide import build_state, load_questions, parse_answers
from cerberus.llm.evaluate import FIXTURES, VARIANTS_FILE
from cerberus.llm.extract import SCHEMA, SYSTEM, extract_prompt
from cerberus.llm.router import LLMError, Router
from cerberus.pipeline.items import validate_item
from cerberus.pipeline.rules import classify

TRAVEL = ("lower(m.subject) LIKE '%flight%' OR lower(m.subject) LIKE '%flug%' OR lower(m.subject) LIKE '%boarding%' "
          "OR lower(m.subject) LIKE '%booking%' OR lower(m.subject) LIKE '%e-ticket%' OR lower(m.subject) LIKE '%itinerary%' "
          "OR lower(m.subject) LIKE '%πτήσ%' OR lower(m.subject) LIKE '%check-in%' OR lower(m.subject) LIKE '%reise%' "
          "OR lower(m.from_addr) LIKE '%aegean%' OR lower(m.from_addr) LIKE '%lufthansa%' "
          "OR lower(m.from_addr) LIKE '%ryanair%' OR lower(m.from_addr) LIKE '%easyjet%' "
          "OR lower(m.from_addr) LIKE '%eurowings%' OR lower(m.from_addr) LIKE '%bahn%' "
          "OR lower(m.from_addr) LIKE '%skyexpress%' OR lower(m.from_addr) LIKE '%qatar%' "
          "OR lower(m.from_addr) LIKE '%booking.com%'")


def wait_free(router: Router, model: str) -> None:
    while True:
        b = router.blockers(model)
        if not b:
            return
        print(f"  waiting: other model(s) loaded: {', '.join(b)}", flush=True)
        time.sleep(30)


def stored(con: sqlite3.Connection, mail_id: int) -> dict:
    """The mail's newest stored answers, as parse_answers gives them."""
    out = {}
    for d in con.execute("SELECT question, answer, value FROM decisions WHERE mail_id=? ORDER BY qversion", (mail_id,)):
        out[d["question"]] = {"answer": d["answer"], "value": d["value"], "probs": None}
    return out


def main() -> None:
    out_dir = Path(sys.argv[1])
    n_others = int(sys.argv[sys.argv.index("--others") + 1]) if "--others" in sys.argv else 60
    out_dir.mkdir(parents=True, exist_ok=True)
    s = Settings.from_env()
    con = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    router = Router(s.llama_url)

    v3 = load_questions()
    assert v3["version"] == 3, "questions.json should be v3"
    v2_appt = next(v for v in json.loads(VARIANTS_FILE.read_text())["variants"]["appointment"]
                   if v["name"].startswith("v2"))
    q2 = {"appointment": {**v3["questions"]["appointment"], **{k: v2_appt[k] for k in ("instructions", "criteria")}}}
    q3 = {"appointment": v3["questions"]["appointment"]}

    travel = con.execute(f"SELECT m.* FROM mails m WHERE m.kind='mail' AND m.status='decided' AND ({TRAVEL}) "
                         "ORDER BY m.sent_at").fetchall()
    others = con.execute(f"SELECT m.* FROM mails m WHERE m.kind='mail' AND m.result='nothing' AND NOT ({TRAVEL})"
                         ).fetchall()
    random.Random(4).shuffle(others := list(others))
    items = ([("travel mail", r) for r in travel] + [("other 'nothing' mail", r) for r in others[:n_others]])
    print(f"{len(travel)} travel mails, {min(n_others, len(others))} other mails, {len(FIXTURES)} made-up", flush=True)

    # 1. the filter question, both wordings (OpenJev)
    model = s.decision_model
    wait_free(router, model)
    was = router.is_loaded(model)
    decided = []
    try:
        for n, (group, row) in enumerate(items, 1):
            state = build_state(con, row, s)
            ans = {}
            for tag, q in (("v2", q2), ("v3", q3)):
                try:
                    ans[tag] = parse_answers(router.systemone(model, state, q), q)["appointment"]["answer"]
                except LLMError as e:
                    ans[tag] = f"ERROR {e}"[:80]
            other = stored(con, row["id"])
            res = {tag: classify({**other, "appointment": {"answer": a, "value": 1.0}}, s.injection_threshold)[0]
                   for tag, a in ans.items()}
            decided.append({"group": group, "id": row["id"], "from": row["from_addr"], "subject": row["subject"],
                            "sent": row["sent_at"][:10], "stored_result": row["result"], "appointment": ans,
                            "result": res, "kind": (other.get("kind") or {}).get("answer")})
            if n % 10 == 0:
                print(f"  [{n}/{len(items)}]", flush=True)
        made_up = []
        for i, text, exp in FIXTURES:
            state = f"MESSAGE:\n{text}"
            got = {tag: parse_answers(router.systemone(model, state, q), q)["appointment"]["answer"]
                   for tag, q in (("v2", q2), ("v3", q3))}
            made_up.append({"id": i, "text": text[:70], "expected": exp.get("appointment"), "appointment": got})
    finally:
        if not was and router.is_loaded(model):
            router.unload(model)
    (out_dir / "filter.json").write_text(json.dumps({"mails": decided, "made_up": made_up}, ensure_ascii=False, indent=1))

    # 2. field-filling of the travel mails that pass with v3 (Flash-Next, the mail prompt as built)
    model = s.extract_model
    wait_free(router, model)
    was = router.is_loaded(model)
    filled = []
    try:
        for d in decided:
            if d["group"] != "travel mail" or d["result"]["v3"] != "passed":
                continue
            row = con.execute("SELECT * FROM mails WHERE id=?", (d["id"],)).fetchone()
            try:
                out = router.chat_json(model, SYSTEM, extract_prompt(con, row, s), SCHEMA)
            except LLMError as e:
                filled.append({"id": d["id"], "subject": d["subject"], "error": str(e)[:120]})
                continue
            ref = datetime.fromisoformat(row["sent_at"]).astimezone(s.tz).date()
            items_out = []
            for raw in out.get("items") or []:
                v = validate_item(raw, ref)
                if not v:
                    continue
                berlin = ""
                if v["date"] and v["start_time"]:
                    zone = ZoneInfo(v["timezone"] or s.tz_default)
                    dd, st = to_default(date.fromisoformat(v["date"]), datetime.strptime(v["start_time"], "%H:%M").time(),
                                        zone, s)
                    berlin = f"{dd} {st:%H:%M}"
                    if v["end_time"]:
                        _, et = to_default(date.fromisoformat(v["date"]),
                                           datetime.strptime(v["end_time"], "%H:%M").time(), zone, s)
                        berlin += f"–{et:%H:%M}"
                items_out.append({"kind": v["kind"], "title": v["title"], "date": v["date"], "start": v["start_time"],
                                  "end": v["end_time"], "timezone": v["timezone"], "raw_end_tz": raw.get("end_timezone"),
                                  "raw_end": raw.get("end_time"), "location": v["location"], "berlin": berlin})
            filled.append({"id": d["id"], "subject": d["subject"], "items": items_out})
            print(f"  filled #{d['id']}: {len(items_out)} item(s)", flush=True)
    finally:
        if not was and router.is_loaded(model):
            router.unload(model)
    (out_dir / "fields.json").write_text(json.dumps(filled, ensure_ascii=False, indent=1))
    report(out_dir, decided, made_up, filled)


def report(out_dir: Path, decided: list[dict], made_up: list[dict], filled: list[dict]) -> None:
    lines = ["# Flights: the appointment question v2 vs v3, and trip times", ""]
    flips = [d for d in decided if d["result"]["v2"] != d["result"]["v3"]]
    lines.append(f"Mails whose filter result changes: {len(flips)}")
    for d in flips:
        lines.append(f"- [{d['group']}] #{d['id']} {d['sent']} {d['from']} — {d['subject']!r}: "
                     f"{d['result']['v2']} → {d['result']['v3']} (appointment {d['appointment']['v2']} → "
                     f"{d['appointment']['v3']})")
    lines += ["", "All travel mails (appointment v2 → v3, result v2 → v3):"]
    for d in decided:
        if d["group"] == "travel mail":
            lines.append(f"- #{d['id']} {d['sent']} {d['from']} — {d['subject']!r}: {d['appointment']['v2']} → "
                         f"{d['appointment']['v3']}; {d['result']['v2']} → {d['result']['v3']} (kind {d['kind']})")
    lines += ["", "Made-up set (expected; v2 → v3):"]
    for m in made_up:
        lines.append(f"- #{m['id']} {m['text']!r}: expected {m['expected']}; {m['appointment']['v2']} → "
                     f"{m['appointment']['v3']}")
    lines += ["", "Trips filled in (departure zone; and in Berlin):"]
    for f in filled:
        lines.append(f"- #{f['id']} {f['subject']!r}" + (f": ERROR {f['error']}" if f.get("error") else ""))
        for it in f.get("items", []):
            lines.append(f"    {it['kind']} {it['title']!r} {it['date']} {it['start']}–{it['end'] or '?'} "
                         f"{it['timezone']} (arrival as printed {it['raw_end']} {it['raw_end_tz']}) → Berlin "
                         f"{it['berlin']}; at {it['location']}")
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
