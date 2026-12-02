"""Live payload builders for dashboard widgets.

A widget can name a feed (``live="resources"``); the dashboard recomputes that
payload on a timer and pushes it to open browsers only when the numbers moved.
Everything here is computed from the running process and its own databases —
stdlib only, no network, no new dependency.
"""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


# ---------- helpers ----------

def _rss_bytes() -> int:
    """Resident memory of this process (guarded: not every platform has resource)."""
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss if platform.system() == "Darwin" else rss * 1024)
    except Exception:
        return 0


def mem_total_bytes() -> int:
    """Total physical memory; 0 when it cannot be read without dependencies."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                 text=True, timeout=3).stdout.strip()
            return int(out or 0)
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        return 0
    return 0


def _short(n: float) -> str:
    n = float(n)
    for unit in ("", "k", "M", "B"):
        if abs(n) < 1000 or unit == "B":
            return f"{n:.0f}{unit}" if unit in ("", "k") else f"{n:.1f}{unit}"
        n /= 1000.0
    return f"{n:.1f}B"


def _pct(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 1)


def uptime_text(started_at: float, now: float | None = None) -> str:
    secs = max(0, int((now or time.time()) - started_at))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days:
        return f"{days}d{hours:02d}h"
    return f"{hours}h{mins:02d}m" if hours else f"{mins}m"


# ---------- feeds ----------

def uptime(started_at: float) -> dict:
    """metric: how long the gateway has been up."""
    return {"value": uptime_text(started_at), "delta": "since boot", "trend": "up"}


def resources(root: str | Path = ".") -> dict:
    """progress: disk, process memory share, load average."""
    items: list[dict] = []
    try:
        du = shutil.disk_usage(str(root))
        items.append({"label": "disk", "value": _pct(du.used / du.total * 100), "max": 100})
    except OSError:
        pass
    total = mem_total_bytes()
    rss = _rss_bytes()
    if total and rss:
        items.append({"label": "ram", "value": _pct(rss / total * 100), "max": 100})
    cores = os.cpu_count() or 1
    try:
        load = os.getloadavg()[0]
    except (OSError, AttributeError):
        load = 0.0
    items.append({"label": "cpu", "value": _pct(load / cores * 100), "max": 100})
    return {"items": items}


def tokens(stats: Any) -> dict:
    """stats: token/call counters for every channel (bot.stats.Stats)."""
    totals = stats.totals()
    return {"items": [
        {"label": "IN", "value": _short(totals.prompt_tokens)},
        {"label": "OUT", "value": _short(totals.completion_tokens)},
        {"label": "CALLS", "value": totals.llm_calls},
        {"label": "MSGS", "value": totals.messages},
    ]}


def activity(history_db: str | Path, days: int = 7, now: float | None = None) -> dict:
    """bars: messages per day over the last `days` days (needs history.db)."""
    days = max(1, min(31, int(days)))
    end = now or time.time()
    start = end - days * 86400
    counts: dict[str, int] = {}
    path = Path(history_db)
    if path.exists():
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                rows = conn.execute(
                    "SELECT date(ts, 'unixepoch', 'localtime') AS d, COUNT(*) FROM messages"
                    " WHERE ts >= ? AND role = 'user' GROUP BY d", (start,)).fetchall()
            finally:
                conn.close()
            counts = {str(d): int(c) for d, c in rows}
        except sqlite3.Error:
            counts = {}
    items = []
    for offset in range(days - 1, -1, -1):
        ts = end - offset * 86400
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        label = DAY_NAMES[(time.localtime(ts).tm_wday) % 7]
        items.append({"label": label, "value": counts.get(day, 0)})
    return {"items": items}


def feeds(started_at: float, stats: Any, history_db: str | Path | None = None,
          root: str | Path = ".") -> dict[str, Callable[[], dict]]:
    """The feed table handed to Dashboard.set_live_sources()."""
    out: dict[str, Callable[[], dict]] = {
        "uptime": lambda: uptime(started_at),
        "resources": lambda: resources(root),
    }
    if stats is not None:
        out["tokens"] = lambda: tokens(stats)
    if history_db is not None:
        out["activity"] = lambda: activity(history_db)
    return out
