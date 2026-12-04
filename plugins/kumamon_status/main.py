"""Uptime Kuma status-page reader + downtime watcher for kumamon.punsarn.com.

- `kumamon_status` tool: read the public status page (config + heartbeats).
- background task: polls every POLL_SEC and pushes a dashboard notification
  whenever any monitor goes DOWN (and when it recovers). State is kept in
  data/ so restarts do not re-alarm for known downs.
"""

import asyncio
import inspect
import json
import os
import time
import urllib.request

from bot.plugin_api import Plugin as BasePlugin, PluginContext, PluginTool

BASE = "https://kumamon.punsarn.com/api/status-page"
CACHE_TTL = 60          # seconds for tool-level cache
POLL_SEC = 180          # watcher interval (status page auto-refresh is 300s)
STATUS_LABEL = {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINT"}


def _get_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"User-Agent": "kumamon-status-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _avg(values):
    values = [v for v in values if isinstance(v, (int, float))]
    return round(sum(values) / len(values), 1) if values else None


def _pct(value):
    if isinstance(value, (int, float)):
        return f"{value * 100:.2f}%"
    return "n/a"


def _build(slug: str) -> dict:
    config = _get_json(f"{BASE}/{slug}")
    beats = _get_json(f"{BASE}/heartbeat/{slug}")

    heartbeats = beats.get("heartbeatList") or {}
    uptimes = beats.get("uptimeList") or {}

    groups = []
    monitors = []
    for group in config.get("publicGroupList") or []:
        group_name = group.get("name") or "?"
        groups.append(group_name)
        for mon in group.get("monitorList") or []:
            mid = mon.get("id")
            series = heartbeats.get(str(mid)) or []
            series = [h for h in series if isinstance(h, dict)]
            last = series[-1] if series else None
            recent = series[-20:]
            monitors.append({
                "id": mid,
                "name": mon.get("name") or f"monitor {mid}",
                "group": group_name,
                "type": mon.get("type") or "http",
                "status": STATUS_LABEL.get(last.get("status") if last else -1, "UNKNOWN"),
                "last_time": (last or {}).get("time"),
                "ping": (last or {}).get("ping"),
                "avg_ping_1h": _avg([h.get("ping") for h in recent]),
                "uptime_24h": uptimes.get(f"{mid}_24"),
                "msg": (last or {}).get("msg") or "",
                "samples": len(series),
            })

    counts = {"total": len(monitors), "up": 0, "down": 0, "pending": 0, "maint": 0, "unknown": 0}
    for m in monitors:
        key = {"UP": "up", "DOWN": "down", "PENDING": "pending", "MAINT": "maint"}.get(m["status"], "unknown")
        counts[key] += 1

    pings = [m["avg_ping_1h"] or m["ping"] or 0 for m in monitors]
    slowest = max(monitors, key=lambda m: m["avg_ping_1h"] or m["ping"] or 0)
    lowest_uptime = min(
        monitors,
        key=lambda m: m["uptime_24h"] if isinstance(m["uptime_24h"], (int, float)) else 1,
    )
    return {
        "slug": slug,
        "title": (config.get("config") or {}).get("title") or slug,
        "fetched": time.strftime("%H:%M"),
        "groups": groups,
        "counts": counts,
        "avg_ping": _avg(pings),
        "incidents": len(config.get("incidents") or []),
        "slowest": {"name": slowest["name"], "ping": slowest["avg_ping_1h"] or slowest["ping"]},
        "lowest_uptime": {"name": lowest_uptime["name"], "uptime": _pct(lowest_uptime["uptime_24h"])},
        "monitors": monitors,
    }


class Plugin(BasePlugin):
    def setup(self) -> None:
        self._cache = {}
        data_dir = os.path.join(self.ctx.dir, "data")
        os.makedirs(data_dir, exist_ok=True)
        self._state_file = os.path.join(data_dir, "down_state.json")
        self._known_down = set()
        try:
            with open(self._state_file, "r", encoding="utf-8") as fh:
                self._known_down = set(json.load(fh))
        except Exception:
            self._known_down = set()
        self._dash_notify = getattr(self.ctx, "dash_notify", None)
        self._dash_put = getattr(self.ctx, "dash_put", None)
        self.ctx.log.info(
            "kumamon_status ready (watch every %ss, dash_notify=%s, dash_put=%s)",
            POLL_SEC,
            callable(self._dash_notify),
            callable(self._dash_put),
        )

    def teardown(self) -> None:
        self._save_state()

    def _save_state(self) -> None:
        try:
            with open(self._state_file, "w", encoding="utf-8") as fh:
                json.dump(sorted(self._known_down), fh)
        except Exception:
            pass

    async def _notify(self, title: str, body: str, level: str) -> None:
        """Push a dashboard notification if the host exposes a helper."""
        if not callable(self._dash_notify):
            self.ctx.log.warning("dash_notify unavailable, alert skipped: %s (%s)", title, body)
            return
        try:
            res = self._dash_notify(title=title, body=body, level=level)
        except TypeError:
            res = self._dash_notify(title, body, level)
        if inspect.isawaitable(res):
            await res

    async def _refresh_widget(self, data: dict) -> None:
        """Keep the overview widget fresh if the host exposes dash_put."""
        if not callable(self._dash_put):
            return
        c = data["counts"]
        down_names = [m["name"] for m in data["monitors"] if m["status"] == "DOWN"]
        payload = {
            "items": [
                {"label": "Sites UP", "value": f"{c['up']}/{c['total']}", "hint": data["slug"]},
                {"label": "DOWN", "value": str(c["down"]), "hint": ", ".join(down_names) or "none"},
                {"label": "Avg ping", "value": f"{data['avg_ping']} ms", "hint": "1h average"},
                {"label": "Slowest", "value": f"{data['slowest']['ping']} ms", "hint": data["slowest"]["name"]},
                {"label": "Lowest 24h", "value": data["lowest_uptime"]["uptime"], "hint": data["lowest_uptime"]["name"]},
                {"label": "Last check", "value": data["fetched"], "hint": "auto 3 min"},
            ]
        }
        try:
            res = self._dash_put(
                key="kumamon-overview",
                type="stats",
                title="kumamon \u2615\u263a status overview",
                subtitle=f"kumamon.punsarn.com/status/{data['slug']} \u2014 fetched {data['fetched']} ICT",
                payload=payload,
                accent="lime" if c["down"] == 0 else "amber",
                w=12,
            )
            if inspect.isawaitable(res):
                await res
        except TypeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self.ctx.log.warning("widget refresh failed: %s", exc)

    def tasks(self):
        return [self._watch()]

    def tools(self) -> list[PluginTool]:
        params = {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "status page slug, default 'world'"},
                "format": {
                    "type": "string",
                    "enum": ["summary", "json"],
                    "description": "summary = human readable, json = full payload for building widgets",
                },
            },
            "additionalProperties": False,
        }
        return [
            PluginTool(
                name="kumamon_status",
                description=(
                    "Read the kumamon.punsarn.com Uptime Kuma status page. Returns current "
                    "status, ping and 24h uptime for every monitored site. Use format='json' "
                    "when building or refreshing dashboard widgets."
                ),
                parameters=params,
                handler=self._status,
            )
        ]

    async def _watch(self):
        """Poll the status page; push dash notifications on down/recovery."""
        await asyncio.sleep(15)  # let the bot finish booting
        first = True
        while True:
            try:
                data = await asyncio.to_thread(_build, "world")
                self._cache["world"] = (time.time(), data)

                current_down = {f"{m['id']}" for m in data["monitors"] if m["status"] == "DOWN"}
                names = {f"{m['id']}": m["name"] for m in data["monitors"]}

                new_down = current_down - self._known_down
                recovered = self._known_down - current_down

                if new_down and not first:
                    down_list = ", ".join(sorted(names[i] for i in new_down))
                    still = current_down & self._known_down
                    body = f"DOWN: {down_list}"
                    if still:
                        body += f" | still down: {', '.join(sorted(names[i] for i in still))}"
                    await self._notify(
                        title=f"kumamon: {len(new_down)} site(s) DOWN",
                        body=body,
                        level="error",
                    )
                    self.ctx.log.warning("kumamon down: %s", body)

                if recovered and not first:
                    rec_list = ", ".join(sorted(names[i] for i in recovered))
                    await self._notify(
                        title="kumamon: site recovered",
                        body=f"UP again: {rec_list} | now down: {len(current_down)}",
                        level="success",
                    )

                if new_down or recovered:
                    self._known_down = current_down
                    self._save_state()

                if callable(self._dash_put) or first:
                    await self._refresh_widget(data)
                first = False
            except Exception as exc:  # noqa: BLE001
                self.ctx.log.warning("kumamon watch failed: %s", exc)
            await asyncio.sleep(POLL_SEC)

    async def _status(self, args: dict, session) -> str:
        slug = str(args.get("slug") or "world").strip() or "world"
        fmt = str(args.get("format") or "summary")

        cached = self._cache.get(slug)
        if cached and time.time() - cached[0] < CACHE_TTL:
            data = cached[1]
        else:
            try:
                data = await asyncio.to_thread(_build, slug)
            except Exception as exc:  # noqa: BLE001
                return f"ERROR: cannot read status page '{slug}': {exc}"
            self._cache[slug] = (time.time(), data)

        if fmt == "json":
            return json.dumps(data, ensure_ascii=False)

        counts = data["counts"]
        lines = [
            f"{data['title']} ({data['slug']}) \u2014 fetched {data['fetched']}",
            f"total {counts['total']} | up {counts['up']} | down {counts['down']} | "
            f"avg ping {data['avg_ping']} ms",
        ]
        for group in data["groups"]:
            rows = [m for m in data["monitors"] if m["group"] == group]
            if not rows:
                continue
            lines.append(f"\n[{group}]")
            for m in rows:
                lines.append(
                    f"- {m['name']}: {m['status']} | ping {m['ping']} ms | 24h {_pct(m['uptime_24h'])}"
                )
        down = [m["name"] for m in data["monitors"] if m["status"] == "DOWN"]
        if down:
            lines.append("\nDOWN: " + ", ".join(down))
        return "\n".join(lines)
