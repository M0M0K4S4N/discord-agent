---
name: knowledge
description: Search and grow the shared knowledge base with the kb_* tools.
---

# Knowledge base

The bot keeps a small reference library (SQLite + FTS5) that everyone in the
server shares. Use it like notes you can look up later, not like chat memory.

## Search first

Before answering a factual question about this server, a project, a machine,
a procedure, or something the user said "I told you before", call
`kb_search` with a few distinctive words (Thai or English both work — the
index is trigram-based, so any substring of 3+ chars matches).

- 1–2 hits that look relevant → `kb_get(id)` and answer from the text.
- Nothing relevant → say so, then answer normally. Do not pretend the doc exists.
- Never dump a whole doc into chat unless the user asked for the full text;
  summarize and cite `[#id] title`.

## Save what is worth keeping

Call `kb_add` when the user hands over durable reference material:

- credentials layout, hostnames, ports, URLs, runbooks, deployment steps
- policies, naming conventions, recurring procedures
- a long explanation they will obviously ask about again

Tips:

- `title` = short and searchable ("Deploy runbook — dev01"), not a sentence.
- `content` = full text, markdown is fine; keep it self-contained.
- `tags` = space-separated keywords (hostnames, projects, langs).
- `source` = a stable key (URL, or `file:<path>`). Adding again with the same
  `source` **updates** that doc instead of duplicating it — use this after a
  correction.
- Do **not** store: casual chat, one-off questions, secrets the user did not
  ask to keep, or anything you would not want everyone in the server to read.

## Maintenance

- `kb_list(limit)` shows the most recently updated docs — check for near
  duplicates before adding a new one.
- Wrong or superseded info → `kb_add` with the same `source`, or ask an admin
  to run `kb_delete` (admin-only tool).
- Files dropped into `knowledge/` on disk are imported on boot and on
  `/reload`; those are read-mostly — edit the file, then `/reload`, rather
  than fighting with `kb_add`.
- The web dashboard has a **Knowledge** tab with the same search index.
