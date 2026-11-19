---
name: notes
description: Save and retrieve the user's long-term notes in the workspace
---

Use this skill when the user asks to remember, note down, or save something for later.

## Saving notes
- Store notes as markdown files under `notes/` in the workspace, one file per day:
  `notes/YYYY-MM-DD.md`.
- Always `read_file` first, then `write_file` with the full updated content
  (write_file replaces the whole file).
- Keep each note short: one `- ` bullet per item, prefixed with a `HH:MM` timestamp.

## Retrieving notes
- Use `list_files` with path `notes/` to see which days exist, newest last.
- Use `read_file` on the relevant day's file; if the request is vague,
  read the last 2–3 files and answer from those.
