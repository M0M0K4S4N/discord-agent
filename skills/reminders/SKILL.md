---
name: reminders
description: Set, list and cancel scheduled reminders through chat using the remind tools.
---

# Reminders

You have three tools: `remind` (schedule), `remind_list` (show pending) and
`remind_cancel` (remove one by id). Users can set reminders conversationally —
"remind me in 20 minutes", "ตื่นนอน 7 โมง", "ping me tomorrow 9am" — and you
translate their words into a precise `due` value.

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
- Reminders fire as `<@user> ⏰ <text>` in the original channel; if the bot
  was offline past the due time it fires late with a "(late)" prefix.
