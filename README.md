# Cerberus

Cerberus is a self-hosted assistant that reads your **email archive** (and, optionally, your WhatsApp and Signal
chats), finds the appointments and tasks in them, and proposes them for your calendar. Nothing reaches your calendar
until you say so: every proposal waits in an **Incoming** list where you add, correct or reject it.

Cerberus works together with three open-source projects, and needs all three:

- **[Mail-Archiver](https://github.com/s1t5/mail-archiver)** is where it reads your mail. Cerberus never connects
  to your mailboxes itself.
- **[TaskNotes](https://github.com/callumalpass/tasknotes)**, the Obsidian plugin, is where your calendar and tasks
  live, one Markdown note each. Cerberus reads and writes that folder.
- **[llama.cpp](https://github.com/ggml-org/llama.cpp)** runs the language models on your own hardware, so the mail
  text never leaves your network. That includes the **JEV decision model**
  [OpenJev](https://huggingface.co/ggml-org/OpenJev-GGUF), served through llama.cpp's decision-model endpoint
  (`/v1/systemone`).

## What it does

- **Reads your mail from Mail-Archiver,** which collects it from your IMAP accounts. You choose which archived
  accounts Cerberus looks at.
- **Filters every mail with a JEV decision model first.** A JEV decision model doesn't write text. It answers fixed
  questions, each by picking from a fixed list of answers with a probability, or by giving a score. OpenJev answers
  six questions about every mail:
  - what kind of mail it is: personal, work, newsletter, marketing, notification, spam or phishing;
  - whether it involves money: an invoice, a receipt, a payment request, a subscription, …;
  - how important it is, from "ignore" to "urgent";
  - whether it holds an appointment: a meeting, an event, travel, or a change to one;
  - whether it holds a task, with or without a deadline;
  - how likely it is to contain instructions aimed at an AI.

  Plain rules turn the answers into a result: newsletters, marketing, spam and phishing stop here, and suspicious
  mail is held back.
- **Then fills in the details with a generative model.** Only what passes goes to a larger model, which fills in the
  fields: title, date, time, place and time zone.
- **Proposes; you decide.** Proposals wait in **Incoming**. They show where they came from, and what is already in
  your calendar at that time. **Add** writes a new TaskNotes entry; every choice can be undone.
- **Works on top of TaskNotes.** Your TaskNotes folder *is* the calendar: one Markdown note per task or event, with
  YAML fields that TaskNotes understands. Cerberus adds a web page with a month and week calendar, a task list,
  repeating events, and a form for new entries (in any time zone). Events whose time has passed are ticked done.
- **More sources, optionally:**
  - **WhatsApp and Signal chats**, read day by day from a self-hosted message archiver with a read-only API;
  - **calendar invitations** (.ics), read without a model;
  - **photos and PDFs:** mail attachments, or files you send to the bot. They are read page by page by an OCR model.
- **A Telegram bot** (optional): type "dentist Thursday 3pm", or send a photo of a poster. It lands in Incoming. The
  bot also shows today's and the week's agenda, sends a morning summary, and lets you go through Incoming on your
  phone.
- **LLM tools** (optional): an MCP server and an HTTP API let an LLM agent read Incoming and your calendar, and,
  with a separate token, make the choices for you. Everything it does is marked and can be undone. A ready-made
  skill describes how an agent should use them: [skills/cerberus/SKILL.md](skills/cerberus/SKILL.md).

## How a mail travels

```text
Mail-Archiver ──fetch──▶ clean ──▶ JEV model ─────▶ field-filling model ──▶ checks ──▶ Incoming ──Add──▶ TaskNotes
                (hidden text,      (kind, appointment,  (title, date, time,     (plain                (a new note
                 quoted replies,    task, injection;     place; JSON only)       code)                 in your vault)
                 duplicates)        junk stops here)
```

- **Batches:** the worker fetches new mail every 30 minutes and runs the models at set times of day, or when you
  press **Check now**.
- **One model at a time:** a model is loaded only when no other model is running on the server, and unloaded
  afterwards.
- **Conversations:** a mail is read together with the earlier mails of its thread, so a meeting arranged over
  several replies becomes one proposal at its final time.

## Security: three layers

Mail and chats are written by other people, and some of it may be written to trick an AI: "ignore your instructions
and …", hidden in white text or tiny print. Cerberus treats every message as possibly hostile. It stacks three
layers, so that no single one has to be perfect, and in the end nothing is written without you.

### 1. Plain code, before and after the models

- **Before:** the text is cleaned. Hidden HTML text, invisible characters, quoted replies and duplicates are removed,
  and mail in your provider's spam folder never reaches a model.
- **After:** ordinary code checks every field a model proposes, and drops anything that fails:
  - titles become plain words, with no links, no Obsidian code and no HTML;
  - dates and times must be real and in a sensible range;
  - time zones must be known ones.
- **Writing:** only **Add** writes to TaskNotes: yours, or an LLM agent's that you gave the decide token. Every
  change keeps a copy of the old file, every choice can be undone, and the database and the whole TaskNotes folder
  are backed up every night.
- **The containers:**
  - they run as an unprivileged user, on a read-only file system, with no Linux capabilities;
  - a firewall script keeps the web page and the worker off the internet: the worker may reach only your archivers
    and your llama.cpp server;
  - the bot may reach only Telegram.

### 2. The JEV decision model as gatekeeper

- **It reads every mail first, and its output is a form, not text:** a choice and a probability per question. A
  probability can't carry "ignore your instructions" on to the next step.
- **One of its questions asks whether the text contains instructions aimed at an AI.** Above a threshold
  (`INJECTION_THRESHOLD`), the mail is marked suspicious, and so is the rest of its conversation. It never reaches
  the generative model unless you release it yourself; an LLM agent can't.
- **Everything without an appointment or a task stops here too,** so the generative model only ever sees a small
  share of your mail.

### 3. The generative model in a box

- **One request per mail:** the generative model (Qwen3.8-Flash-Next by default; gemma-4-31B for text read from
  files) gets fixed instructions plus the mail, marked as data that must never be followed. Nothing else.
- **No reach:** no tools, no internet, no files, no memory between mails. It can't see your calendar, your notes, or
  any mail outside the conversation it is reading.
- **A fixed answer:** llama.cpp forces the answer into a fixed JSON shape while it is being written (a few items
  per mail, each with the same fixed fields), so the model can't produce anything else. It runs at temperature 0,
  with no "thinking" mode.
- **The worst a successful trick can do is a misleading proposal.** That still goes through the checks of layer 1,
  and waits in Incoming until you look at it.

## What you need

- **A Linux server with Docker Compose.** Cerberus runs as three containers from one image: `web`, `worker` and
  `bot`.
- **[Mail-Archiver](https://github.com/s1t5/mail-archiver)**, reachable from the server.
- **An Obsidian vault with [TaskNotes](https://github.com/callumalpass/tasknotes)**, whose TaskNotes folder is
  available on the server (e.g. through a file-sync tool).
- **A [llama.cpp](https://github.com/ggml-org/llama.cpp) server** in router mode, with these models (any can be
  swapped in `.env`). Other model servers (Ollama, vLLM, cloud APIs) aren't supported: Cerberus uses llama.cpp's
  router to load one model at a time, and its decision-model endpoint for the filter.

  | Role | Setting | Default |
  |---|---|---|
  | The filter's questions | `DECISION_MODEL` | [OpenJev](https://huggingface.co/ggml-org/OpenJev-GGUF), a JEV decision model (its weights are for non-commercial use) |
  | Filling in the fields | `EXTRACT_MODEL` | Qwen3.8-Flash-Next |
  | Fields for text read from files | `FILE_EXTRACT_MODEL` | gemma-4-31B |
  | Reading photos and PDFs (OCR) | `READ_MODEL` | dots.mocr |

- **Optional:**
  - a message archiver for WhatsApp and Signal with a read API (`MESSAGE_ARCHIVER_URL`);
  - a Telegram bot token.

## Deploying

On a Linux server with Docker:

1. **Build the image** in this repository: `docker build -t cerberus:latest .` (or build it elsewhere and move it with
   `docker save` and `docker load`).
2. **Make a deploy folder** outside the repository, with `deploy/compose.yaml`, `deploy/firewall.sh`, and
   `.env.example` copied as `.env`. Create two more folders: one for Cerberus's data (on a local disk, not a network
   share) and one for backups (ideally on another disk).
3. **Fill in `.env`.** At least:
   - `HOST_TASKNOTES_DIR`, `HOST_DATA_DIR`, `HOST_BACKUP_DIR`: your TaskNotes folder and the two folders above;
   - `CERBERUS_UID` / `CERBERUS_GID`: the owner of the TaskNotes files, so files Cerberus changes keep their owner;
   - `WEB_PUBLISH` (the address and port for the web page) and `WEB_PASSWORD`;
   - `MAIL_ARCHIVER_URL`, `MAIL_ARCHIVER_KEY` (an API key from Mail-Archiver) and `LLAMA_CPP_URL`. Use addresses the
     containers can reach, not `localhost`.

   Everything else is optional: chats, the Telegram bot, the LLM tools, your names. `.env.example` explains each
   setting.
4. **In TaskNotes,** add a status `Cancelled` that counts as completed. Cerberus uses it for cancelled events.
5. **Start it:** `docker compose up -d`, and watch it with `docker compose logs -f`.
6. **Lock it down:** `sudo sh firewall.sh` (it reads `.env`) lets the worker reach only your archivers and your
   llama.cpp server, and keeps every container off the internet. The rules don't survive a reboot, so add the
   script to your server's start-up.

Then open the page at the `WEB_PUBLISH` address and log in.

## Trying it locally

Always against a **copy** of your TaskNotes folder:

```sh
uv sync
cp .env.example dev.env              # then edit: TASKNOTES_DIR (a copy!), DATA_DIR, BACKUP_DIR, WEB_PASSWORD
set -a; source dev.env; set +a
uv run cerberus check                # reads every task file and reports problems
uv run cerberus serve                # the web page on http://127.0.0.1:$WEB_PORT
uv run pytest                        # the tests use made-up data only
```

## Layout

```text
src/cerberus/
  tasknotes/   reading and writing TaskNotes files, repeats, the calendar
  mail/        the Mail-Archiver client, cleaning, threads, duplicates, invitations
  chats/       the message archiver client, chat-days
  llm/         the model router, the filter's questions, the field-filling prompts
  pipeline/    the filter rules, the batches, plain-code checks, bot notes and files
  read/        photos and PDFs: type checks, pages, OCR
  incoming/    every choice on a proposal, and undo
  api/         the LLM tools (MCP and HTTP)
  web/         the web page
  bot/         the Telegram bot
tests/         automated tests (made-up data)
deploy/        the Docker Compose file and the firewall script
skills/        how an LLM agent should use Cerberus
prototypes/    model comparisons used to choose the defaults
```

## Status

A personal project, built for one setup and used daily. It works, but it assumes the services above and has rough
edges outside them.

## License

Copyright (C) 2026 amisios

Cerberus is free software: you can redistribute it and/or modify it under the terms of the
[GNU General Public License](LICENSE) as published by the Free Software Foundation, either version 3 of the License,
or (at your option) any later version. It is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

- **Bundled code:** the two browser libraries keep their own licences: FullCalendar (MIT) and htmx (0BSD). See
  [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- **The models are not part of Cerberus** and come with their own licences. OpenJev's weights, for example, are
  licensed for non-commercial use only.
