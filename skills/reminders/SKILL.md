---
name: reminders
description: Set, list and cancel reminders and recurring schedules through chat.
---

# Reminders

You have three tools: `remind` (schedule), `remind_list` (show pending) and
`remind_cancel` (remove one by id). Users can set reminders conversationally —
"remind me in 20 minutes", "ตื่นนอน 7 โมง", "ping me tomorrow 9am" — and you
translate their words into a precise `due` value.

`remind` also schedules **recurring** items and **agent jobs**:

| repeat | extra args | example ask |
| --- | --- | --- |
| `once` (default) | `due` | "remind me in 20 minutes" |
| `daily` | `at` (`HH:MM`) | "every day at 8am tell me the weather" |
| `weekly` | `at`, `days` (`0`=Mon…`6`=Sun) | "every weekday at 9" → `days=[0,1,2,3,4]` |
| `interval` | `every_minutes` | "every 30 minutes check the build" |

`action="say"` (default) posts the text. `action="agent"` runs a full agent turn
with the text as the prompt — use it when the schedule should *do work* rather
than just ping ("every Monday 9am summarize my open issues in #dev").

## Converting user language to `due`

- **Relative** ("in 20 minutes", "อีก 2 ชั่วโมง"): compute now + delta.
- **Clock times** ("tomorrow 9am", "7 โมงเช้า", "พรุ่งนี้ 21:30"): pick the
  nearest future occurrence, then pass an ISO datetime.
- **Format**: prefer ISO 8601 WITH the user's UTC offset (e.g.
  `2026-01-01T09:00:00+07:00`). If you pass a bare time without an offset the
  server localizes it to the configured timezone — fine, but say so.
- Unix seconds also work. Never guess a date: if "tomorrow" is ambiguous
  near midnight, resolve it to the concrete date and state it.

## Confirming back

Always reply with WHAT was scheduled and WHEN, using a Discord timestamp so
it renders in the user's locale: `สร้างแล้ว — จะแจ้ง <t:1769004000:R>` or
"Done — I'll ping you <t:1769004000:R>". Mention the reminder text you stored.

## Etiquette

- Default target is the CURRENT channel — omit `channel_id` entirely. Never
  pass a placeholder word like "this" or "here"; when the user really asks
  for another channel, pass its NUMERIC Discord channel id.
- Keep the stored `text` short and in the user's own words.
- If they ask what reminders exist, call `remind_list` — don't guess ids.
- If the cap is reached (`max_pending`), tell the user and offer to cancel one.
- `say` reminders fire as `<@user> ⏰ <text>` in the original channel; if the bot
  was offline past the due time a one-shot fires late with a "(late)" prefix.
  Recurring items never replay missed runs — the next one is always in the future.
- When confirming a recurring item, state the rule in words and the next run
  ("every weekday 09:00 — next <t:1769004000:R>"), not just a timestamp.
- Users can also add, pause and cancel schedules on the dashboard (`/dash` →
  `⏱ schedules`); `remind_list` shows the same rows, so never claim one is
  missing without checking.
