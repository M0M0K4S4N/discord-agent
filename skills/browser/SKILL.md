---
name: browser
description: Drive a real browser via the agent-browser MCP tools. Use for JS-heavy pages, clicking through UIs, filling forms, and anything web_fetch cannot read.
---

# Browser use (agent-browser MCP)

Your tools are named `mcp_agent-browser_agent_browser_*` — 29 of them: `open`, `snapshot`, `click`, `fill`, `type`, `press`, `select`, `scroll`, `eval`, `get_text`, `get_title`, `get_url`, `tab_new`/`tab_list`/`tab_switch`/`tab_close`, `wait_for_load`/`wait_for_selector`/`wait_for_text`/`wait_ms`, `reload`, `back`, `forward`, `screenshot`, `check`/`uncheck`, `tools_profiles`, `close`. The browser runs in the isolated `yume` session — its tabs are private to you on this machine. Each tool's schema names its fields; read them instead of guessing.

## Core loop
1. `open` with the url — navigate.
2. `snapshot` — accessibility tree; interactive elements carry a ref token (`ref=eN`). Use `compact: true` on noisy pages, `depth` to shrink big trees.
3. Act on refs from the LATEST snapshot: `click`, `fill`, `type`, `select`, `check` — pass the ref token the snapshot showed.
4. Page changed (navigation, submit, dynamic re-render)? Re-snapshot BEFORE the next ref action — refs die on any change.
5. Done → `close` (frees the browser; the next `open` relaunches it).

## Reading pages
- Structure → `snapshot`. Bulk text → `get_text` with a CSS selector, or one `eval`:
  `(() => (document.querySelector('main') || document.body).innerText.slice(0, 6000))()`
  ALWAYS wrap eval scripts in an IIFE — the JS context persists between calls, so top-level `const` collides on the second call.
- Confirm where you are with `get_url` / `get_title`. Prefer deep-linking a search results URL (query URL-encoded) over fighting search boxes.
- JS-heavy pages need a beat: `wait_for_load` / `wait_for_text` before deciding a page is empty.

## Screenshots & showing images to the user
- `screenshot` saves a PNG under `workspace/mcp_images/` and its result names the path — the image is attached to your next turn automatically, so you CAN see it. Use it to verify what a page really looks like (layout, broken UI, captcha prompts).
- To show a picture to the user, call `send_file` with that path (e.g. `path: "mcp_images/…"`) — it posts the file to the channel as a Discord attachment.
- Only the first 3 images per tool result are shown to you (8 MB cap each); files you generate or download into the workspace can be `send_file`'d the same way.
- Image CAPTCHAs and login walls are unsolvable — tell the user instead of retrying. NEVER type passwords, card numbers, or OTP codes into any page; ask the user.
- When a task must not wander off-site, pass `allowedDomains` (accepted on every tool) to lock traffic to those domains.
