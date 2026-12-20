"""Seed persistent deployment data once, then exec the existing gateway."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import yaml


APP = Path("/app")
DATA = Path("/data")


def initialize(app: Path, data: Path) -> Path:
    config = data / "config.yaml"
    if config.exists():
        return config

    token = os.environ.get("YUME_WEBUI_TOKEN", "").strip()
    user_id = os.environ.get("YUME_DISCORD_USER_ID", "").strip()
    if len(token) < 24:
        raise SystemExit("Set YUME_WEBUI_TOKEN to a random value of at least 24 characters in .env.")
    if not user_id.isascii() or not user_id.isdecimal():
        raise SystemExit("Set YUME_DISCORD_USER_ID to your Discord User ID in .env.")

    settings = yaml.safe_load((app / "config.yaml.example").read_text(encoding="utf-8"))
    settings["discord"].update(allow_users=[user_id], admin_users=[user_id])
    settings["llm"]["base_url"] = os.environ.get("YUME_LLM_BASE_URL", "http://host.docker.internal:20128/v1")
    settings["llm"]["model"] = os.environ.get("YUME_LLM_MODEL", "auto")
    settings["webui"].update(enabled=True, host="0.0.0.0", token=token)
    settings["plugins"]["auto_approve"] = False
    settings["mcp"]["servers"]["agent-browser"] = {
        "command": "agent-browser",
        "args": ["mcp", "--tools", "core"],
        "env": {
            "AGENT_BROWSER_EXECUTABLE_PATH": "/usr/bin/chromium",
            "AGENT_BROWSER_SESSION": "yume",
        },
        "cwd": str(data / "workspace"),
    }

    for folder in ("skills", "plugins"):
        if not (data / folder).exists():
            shutil.copytree(app / folder, data / folder)
    for name in ("SYSTEM.md", "SOUL.md"):
        if not (data / name).exists():
            shutil.copyfile(app / name, data / name)
    (data / "workspace").mkdir(exist_ok=True)
    # Same-volume rename prevents a half-written first-run config after interruption.
    temp = data / ".config.yaml.new"
    temp.write_text(yaml.safe_dump(settings, sort_keys=False, allow_unicode=True), encoding="utf-8")
    temp.replace(config)
    return config


if __name__ == "__main__":
    os.umask(0o077)
    if not os.environ.get("DISCORD_BOT_TOKEN", "").strip():
        raise SystemExit("Set DISCORD_BOT_TOKEN in .env before starting the container.")
    config = initialize(APP, DATA)
    os.execv(sys.executable, [sys.executable, str(APP / "main.py"), str(config)])
