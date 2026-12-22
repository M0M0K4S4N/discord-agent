"""Plugin manager: discovery, validation, hot load/unload of in-process plugins.

Plugins run in-process with the bot's privileges. Operator-installed packages
are trusted; bot-authored code is stored separately and only runs after an
admin approves an exact revision. PluginContext is not a sandbox.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import ModuleType

import yaml

from .plugin_api import API_VERSION, Plugin, PluginContext, PluginTool
from .text_files import replace_text
from .tools import Tool, ToolRegistry, current_tool_session

log = logging.getLogger("plugins")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
REVISION_RE = re.compile(r"[0-9a-f]{12}")
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
ALLOWED_SUFFIXES = {".py", ".yaml", ".yml", ".md", ".txt", ".json"}
DEFAULT_MANIFEST = (
    "# written by plugin_create (no manifest supplied)\n"
    f"api_version: {API_VERSION}\nentry: main.py\n"
)


def _wrap_tool(plugin_name: str, t: PluginTool) -> Tool:
    async def handler(ctx, **kwargs) -> str:  # Tool.handler signature
        return await t.handler(kwargs, current_tool_session())

    return Tool(t.name, t.description, t.parameters, handler)


@dataclass
class LoadedPlugin:
    name: str
    instance: Plugin
    module: ModuleType
    tool_names: list[str]
    tasks: list[asyncio.Task] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    self_test_error: str = ""


class PluginManager:
    def __init__(self, root: Path, cfg, registry: ToolRegistry):
        self.root = root
        self.cfg = cfg  # PluginsCfg; swapped by /reload
        self.registry = registry
        self.loaded: dict[str, LoadedPlugin] = {}
        self.errors: dict[str, str] = {}  # last load error per plugin name
        self._started = False             # gateway on_ready passed (tasks may run)
        self._dying: list[asyncio.Task] = []  # cancelled tasks awaiting a final gather

    # ---------- discovery / listing ----------

    def _revision_root(self, name: str) -> Path:
        return self.root / ".revisions" / name

    def _state(self, name: str) -> dict[str, str]:
        path = self._revision_root(name) / "state.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or any(
            k not in {"active", "pending"} or not isinstance(v, str)
            or not (REVISION_RE.fullmatch(v) or (k == "active" and v == "installed"))
            for k, v in data.items()
        ):
            raise ValueError("invalid revision state")
        return data

    def _save_state(self, name: str, state: dict[str, str]) -> None:
        replace_text(self._revision_root(name) / "state.json", json.dumps(state) + "\n")

    def discover(self) -> list[str]:
        roots = (self.root, self.root / ".revisions")
        return sorted({p.name for root in roots if root.is_dir() for p in root.iterdir()
                       if NAME_RE.fullmatch(p.name) and p.is_dir() and not p.is_symlink()
                       and (p / ("plugin.yaml" if root == self.root else "state.json")).is_file()})

    def list(self) -> str:
        names = sorted(set(self.discover()) | set(self.loaded) | set(self.errors))
        if not names:
            return "(no plugins — the agent can create one with plugin_create)"
        lines = []
        disabled = set(self.cfg.disabled or [])
        for name in names:
            try:
                state = self._state(name)
            except (OSError, ValueError):
                lines.append(f"- {name}: invalid revision state")
                continue
            lp = self.loaded.get(name)
            status = ("disabled by config" if name in disabled else
                      f"loaded ({len(lp.tool_names)} tool(s))" if lp else "not loaded")
            if (active := state.get("active")) and active != "installed":
                status += f", active revision {active}"
            if pending := state.get("pending"):
                status += f", PENDING APPROVAL: {pending}"
            if name in self.errors:
                status += f", error: {self.errors[name]}"
            lines.append(f"- {name}: {status}")
        return "\n".join(lines)

    # ---------- loading ----------

    def load_all(self) -> str:
        names = [n for n in self.discover() if n not in self.loaded]
        ok = failed = disabled = 0
        for n in names:
            msg = self.load(n)
            if msg.startswith("ERROR"):
                failed += 1
            elif msg.startswith("SKIP"):
                disabled += 1
            else:
                ok += 1
        return f"{ok} loaded, {failed} failed, {disabled} disabled"

    def _read_manifest(self, name: str, pdir: Path) -> dict | str:
        manifest = pdir / "plugin.yaml"
        if pdir.is_symlink() or manifest.is_symlink():
            return f"ERROR: invalid source directory for plugin '{name}'"
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError) as e:
            return f"ERROR: bad plugin.yaml for '{name}': {e}"
        if not isinstance(data, dict):
            return f"ERROR: plugin.yaml for '{name}' must be a mapping"
        return data

    def load(self, name: str) -> str:
        if not NAME_RE.fullmatch(name):
            return f"ERROR: invalid plugin name '{name}' (lowercase letters, digits, _)"
        if name in (self.cfg.disabled or []):
            if name in self.loaded:
                self.unload(name)
            return f"SKIP: plugin '{name}' is disabled by config"
        try:
            state = self._state(name)
        except (OSError, ValueError):
            return f"ERROR: invalid revision state for '{name}'"
        active = state.get("active")
        installed = self.root / name
        if not active and "pending" in state:
            return f"SKIP: plugin '{name}' is pending approval"
        source = self._revision_root(name) / active if active and active != "installed" else installed
        cand, err = self._prepare(name, source)
        if cand is None:
            return err
        prev = self.loaded.get(name)
        if prev is not None and not prev.self_test_error and cand.self_test_error:
            self._discard_candidate(cand)
            return (f"ERROR: self_test of plugin '{name}' failed: "
                    f"{cand.self_test_error} — kept the running version")
        return self._activate(cand)

    def _discard_candidate(self, cand: LoadedPlugin) -> None:
        self._discard_module(cand.module.__name__)
        try:
            cand.instance.teardown()
        except Exception:
            log.exception("teardown of candidate '%s' failed", cand.name)

    def _activate(self, cand: LoadedPlugin) -> str:
        name = cand.name
        prev = self.loaded.pop(name, None)
        if prev is not None:
            self._retire(prev)
        self.registry.add_plugin_tools(cand.tools)
        self.loaded[name] = cand
        if cand.self_test_error:
            self.errors[name] = f"self_test failed: {cand.self_test_error}"
        else:
            self.errors.pop(name, None)
        if self._started:
            self._start_tasks(cand)
        log.info("loaded plugin '%s' (%d tools)", name, len(cand.tool_names))
        msg = f"loaded plugin '{name}' ({len(cand.tool_names)} tool(s))"
        if cand.self_test_error:
            msg += f" — WARNING: self_test failed: {cand.self_test_error}"
        return msg

    def _prepare(self, name: str, pdir: Path) -> tuple[LoadedPlugin | None, str]:
        """Build a candidate version without touching the live registry.

        Everything that can fail happens here — manifest, compile, import,
        Plugin subclass, tool names, setup() — so load() only swaps once the
        candidate is known good. A broken rewrite therefore leaves the version
        that is already running in place instead of taking the plugin offline.
        """
        m = self._read_manifest(name, pdir)
        if isinstance(m, str):
            return None, m
        ver = m.get("api_version")
        if ver != API_VERSION:
            return None, (f"ERROR: plugin '{name}' needs api_version {ver}, "
                          f"this bot speaks {API_VERSION}")
        entry = str(m.get("entry") or "main.py")
        entry_path = pdir / entry
        if (Path(entry).suffix != ".py" or pdir.is_symlink()
                or not entry_path.resolve().is_relative_to(pdir.resolve())):
            return None, f"ERROR: invalid entry in plugin '{name}'"
        if not entry_path.is_file():
            return None, f"ERROR: entry '{entry}' not found in plugin '{name}'"
        try:
            source = entry_path.read_text(encoding="utf-8")
            code = compile(source, str(entry_path), "exec", dont_inherit=True)
        except SyntaxError as e:
            msg = f"SyntaxError in {entry}: {e.msg} (line {e.lineno})"
            self.errors[name] = msg
            return None, f"ERROR: {msg}"
        except (OSError, ValueError) as e:
            return None, f"ERROR: cannot read {entry}: {e}"

        mod_name = f"botplug_{name}_{uuid.uuid4().hex[:6]}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, entry_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            exec(code, module.__dict__)
            cls = getattr(module, "Plugin", None)
            if cls is None:
                raise ImportError(f"'{entry}' must define class Plugin")
            if not (isinstance(cls, type) and issubclass(cls, Plugin)):
                raise ImportError("Plugin must subclass bot.plugin_api.Plugin")
            ctx = PluginContext(
                name=name, dir=self.root / name, source_dir=pdir,
                log=logging.getLogger(f"plugin.{name}"),
                config=dict((self.cfg.config or {}).get(name, {})),
            )
            instance = cls(ctx)
            ptools = list(instance.tools() or [])
        except Exception as e:  # noqa: BLE001 — agent gets the full detail back
            sys.modules.pop(mod_name, None)
            msg = f"{type(e).__name__}: {e}"
            self.errors[name] = msg
            log.warning("plugin '%s' failed to load: %s", name, msg)
            return None, f"ERROR: loading plugin '{name}' failed: {msg}"

        current = self.loaded.get(name)
        owned = set(current.tool_names) if current is not None else set()
        names: list[str] = []
        tools: list[Tool] = []
        for t in ptools:
            if not TOOL_NAME_RE.fullmatch(t.name or ""):
                self._discard_module(mod_name)
                return None, f"ERROR: plugin '{name}' tool name '{t.name}' is invalid"
            # The version being replaced still owns its names in the registry —
            # only a name belonging to *something else* is a real collision.
            if t.name in names or any(
                x.name == t.name and (x.name not in owned or not current or x not in current.tools)
                for x in self.registry.tools
            ):
                self._discard_module(mod_name)
                return None, (f"ERROR: tool name '{t.name}' (plugin '{name}') "
                              f"already exists — pick another")
            tools.append(_wrap_tool(name, t))
            names.append(t.name)

        try:
            instance.ctx.dir.mkdir(parents=True, exist_ok=True)
            instance.setup()
        except Exception as e:  # noqa: BLE001
            self._discard_module(mod_name)
            msg = f"{type(e).__name__}: {e}"
            self.errors[name] = msg
            log.warning("plugin '%s' setup failed: %s", name, msg)
            return None, f"ERROR: setup of plugin '{name}' failed: {msg}"

        test = getattr(instance, "self_test", None)
        if callable(test):
            try:
                test()
            except Exception as e:  # noqa: BLE001 — the whole point: fail here, not live
                # Not fatal on a first load (the bot boots with a flaky network);
                # fatal on a rewrite, where a working version is already serving.
                err = f"{type(e).__name__}: {e}"
                log.warning("plugin '%s' self_test failed: %s", name, err)
                return LoadedPlugin(name=name, instance=instance, module=module,
                                    tool_names=names, tools=tools,
                                    self_test_error=err), ""

        return LoadedPlugin(name=name, instance=instance, module=module,
                            tool_names=names, tools=tools), ""

    def _retire(self, lp: LoadedPlugin) -> None:
        """Stop tasks, tear down, drop the tools and the module of a version."""
        for t in lp.tasks:
            t.cancel()
            self._dying.append(t)
        try:
            lp.instance.teardown()
        except Exception:  # noqa: BLE001 — a broken teardown must not block the swap
            log.exception("teardown of plugin '%s' failed", lp.name)
        self.registry.remove_plugin_tools(lp.tools)
        self._discard_module(lp.module.__name__)

    def unload(self, name: str) -> str:
        lp = self.loaded.pop(name, None)
        if lp is None:
            return f"plugin '{name}' is not loaded"
        self._retire(lp)
        log.info("unloaded plugin '%s'", name)
        return f"unloaded plugin '{name}'"

    def reload(self, name: str) -> str:
        if not NAME_RE.fullmatch(name):
            return f"ERROR: invalid plugin name '{name}'"
        if name not in self.discover() and name not in self.loaded:
            return f"ERROR: no plugin '{name}' under {self.root}"
        return self.load(name)

    def reload_all(self) -> str:
        names = self.discover()
        for gone in [n for n in self.loaded if n not in names]:
            self.unload(gone)  # directory removed from disk
        if not names:
            return "no plugins installed"
        ok = failed = skipped = 0
        for n in names:
            msg = self.load(n)  # prepare-first: a broken version keeps the old one running
            if msg.startswith("ERROR"):
                failed += 1
            elif msg.startswith("SKIP"):
                skipped += 1
            else:
                ok += 1
        return f"{ok} loaded, {failed} failed, {skipped} disabled"

    # ---------- agent-facing create / delete / read / approve ----------

    def create(self, name: str, files: dict[str, str]) -> str:
        if not NAME_RE.fullmatch(name or ""):
            return f"ERROR: invalid plugin name '{name}' — use [a-z][a-z0-9_] (2-32 chars)"
        if not isinstance(files, dict) or not files:
            return "ERROR: files must be a non-empty {relative path: content} object"
        if len(files) > self.cfg.max_files:
            return f"ERROR: too many files ({len(files)} > max_files {self.cfg.max_files})"
        updates = {}
        for rel, content in files.items():
            path = PurePosixPath(str(rel))
            if path.is_absolute() or any(x.startswith(".") for x in path.parts) or not path.parts:
                return f"ERROR: invalid file path '{rel}'"
            if path.suffix.lower() not in ALLOWED_SUFFIXES:
                return (f"ERROR: file '{rel}' has an unsupported type — "
                        f"allowed: {', '.join(sorted(ALLOWED_SUFFIXES))}")
            if not isinstance(content, str):
                return f"ERROR: file '{rel}' must be text"
            if len(content.encode("utf-8")) > self.cfg.max_file_bytes:
                return f"ERROR: file '{rel}' is over max_file_bytes ({self.cfg.max_file_bytes})"
            if path.suffix.lower() == ".py":
                try:
                    compile(content, str(path), "exec")
                except (SyntaxError, ValueError) as e:
                    return f"ERROR: {rel}: SyntaxError: {e}"
            updates[str(path)] = content
        rdir = self._revision_root(name)
        try:
            state = self._state(name)
            installed = self.root / name
            if not state and (installed / "plugin.yaml").is_file():
                state["active"] = "installed"
            base = state.get("pending") or state.get("active")
            if base == "installed":
                base = None
            if installed.is_symlink():
                raise ValueError("plugin directory is a symlink")
            source = rdir / base if base else installed
            if base and not source.is_dir():
                raise ValueError("base revision is missing")
            snap = self._snapshot(source)
            candidate = {**snap, **updates}
            candidate.setdefault("plugin.yaml", DEFAULT_MANIFEST)
            if base and candidate == snap:
                if not state.get("pending"):
                    return f"No changes to active revision {base} of plugin '{name}'"
                revision = base
            else:
                revision = uuid.uuid4().hex[:12]
                rdir.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=rdir) as tmp:
                    staged = Path(tmp) / "source"
                    staged.mkdir(mode=0o700)
                    for rel, text in candidate.items():
                        target = staged / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(text, encoding="utf-8")
                    os.rename(staged, rdir / revision)
                self._save_state(name, {**state, "pending": revision})
        except (OSError, ValueError) as e:
            return f"ERROR: could not save plugin revision: {e}"
        return (f"plugin '{name}' revision {revision} — PENDING APPROVAL\n"
                f"/plugins action:approve name:{name} revision:{revision}")

    @staticmethod
    def _snapshot(pdir: Path) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in sorted(pdir.rglob("*")):
            if any(x.startswith(".") or x == "__pycache__" for x in p.relative_to(pdir).parts):
                continue
            if p.is_symlink():
                raise ValueError("plugin source must not contain symlinks")
            if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES:
                out[p.relative_to(pdir).as_posix()] = p.read_text(encoding="utf-8")
        return out

    def delete(self, name: str) -> str:
        if not NAME_RE.fullmatch(name or ""):
            return f"ERROR: invalid plugin name '{name}'"
        paths = [path for path in (self.root / name, self._revision_root(name)) if path.is_dir()]
        if not paths or any(path.is_symlink() for path in paths):
            return f"ERROR: no deletable plugin '{name}'"
        self.unload(name)
        for path in paths:
            shutil.rmtree(path)
        self.errors.pop(name, None)
        return f"deleted plugin '{name}'"

    def pending_revision(self, name: str) -> str | None:
        if not NAME_RE.fullmatch(name or ""):
            return None
        try:
            return self._state(name).get("pending")
        except (OSError, ValueError):
            return None

    def approve(self, name: str, revision: str) -> str:
        if not NAME_RE.fullmatch(name or "") or not REVISION_RE.fullmatch(revision or ""):
            return "ERROR: specify a plugin name and an exact revision from /plugins list"
        if name in (self.cfg.disabled or []):
            return f"ERROR: plugin '{name}' is disabled by config"
        try:
            state = self._state(name)
        except (OSError, ValueError):
            return f"ERROR: invalid revision state for '{name}'"
        if state.get("pending") != revision:
            return f"ERROR: revision {revision} is not the pending revision for '{name}'"
        cand, err = self._prepare(name, self._revision_root(name) / revision)
        if cand is None:
            return err
        if cand.self_test_error:
            self._discard_candidate(cand)
            return f"ERROR: self_test failed: {cand.self_test_error} — revision not activated"
        try:
            self._save_state(name, {"active": revision})
        except OSError as e:
            self._discard_candidate(cand)
            return f"ERROR: could not activate revision: {e}"
        return f"{self._activate(cand)} — approved revision {revision}"

    def read(self, name: str, rel: str = ".", revision: str = "", *,
             draft: bool = False, limit: int | None = 20000) -> str:
        if not NAME_RE.fullmatch(name or ""):
            return f"ERROR: invalid plugin name '{name}'"
        try:
            state = self._state(name)
            selected = revision or (state.get("pending") if draft else None) or state.get("active")
            source = self.root / name
            if selected and (selected != "installed" or revision):
                if not REVISION_RE.fullmatch(selected):
                    return "ERROR: invalid revision ID"
                source = self._revision_root(name) / selected
            if source.is_symlink() or not source.is_dir():
                return f"ERROR: no plugin source for '{name}'"
            pdir = source.resolve()
            path = (pdir / rel).resolve()
            if not path.is_relative_to(pdir):
                return "ERROR: path escapes the plugin directory"
            if path.is_dir():
                entries = sorted(e for e in path.iterdir() if e.name != "__pycache__")
                return "\n".join(f"{e.name + '/' if e.is_dir() else e.name}" for e in entries) or "(empty)"
            if not path.is_file() or path.suffix.lower() not in ALLOWED_SUFFIXES:
                return f"ERROR: no such source file: {rel}"
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            return f"ERROR: could not read plugin source for '{name}'"
        return "\n".join(f"{i + 1}|{line}" for i, line in enumerate(lines))[:limit]

    # ---------- lifecycle: tasks + message hook ----------

    def start_all_tasks(self) -> None:
        self._started = True
        for lp in self.loaded.values():
            self._start_tasks(lp)

    def _start_tasks(self, lp: LoadedPlugin) -> None:
        try:
            items = lp.instance.tasks() or []
        except Exception:
            log.exception("listing tasks of plugin '%s' failed", lp.name)
            return
        for item in items:
            try:
                # Accept a callable that makes the coroutine (preferred) or an
                # already-created coroutine: `return [self._watch()]` is the shape
                # agent-written plugins keep producing, and refusing it only turns
                # a working plugin into a silent no-op.
                coro = item if inspect.iscoroutine(item) else item()
                if not inspect.iscoroutine(coro):
                    raise TypeError(
                        "tasks() must return async callables or coroutines, "
                        f"got {type(coro).__name__} from {item!r}")
                task = asyncio.get_running_loop().create_task(
                    coro, name=f"plugin:{lp.name}")
                lp.tasks.append(task)
            except Exception:  # noqa: BLE001
                log.exception("starting task of plugin '%s' failed", lp.name)

    async def stop_all_tasks(self) -> None:
        self._started = False
        for lp in self.loaded.values():
            for t in lp.tasks:
                t.cancel()
                self._dying.append(t)
            lp.tasks.clear()
        dying, self._dying = self._dying, []
        if dying:
            await asyncio.gather(*dying, return_exceptions=True)

    def emit_message(self, author: str, text: str) -> None:
        for lp in self.loaded.values():
            try:
                lp.instance.on_message(author, text)
            except Exception:  # noqa: BLE001 — observers must never break the bot
                log.exception("on_message of plugin '%s' failed", lp.name)

    # ---------- helpers ----------

    def _discard_module(self, mod_name: str) -> None:
        sys.modules.pop(mod_name, None)
