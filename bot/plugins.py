"""Plugin manager: discovery, validation, hot load/unload of in-process plugins.

Safety model: plugins are admin-approved code running in-process with the
bot's privileges. The manager enforces only mechanical safety — name/path
validation, syntax checks before writing, api_version pinning, size caps,
unique tool names — plus an optional approval gate (`plugins.auto_approve: false`)
for plugins the agent creates at runtime. Everything a plugin *does* is its
author's responsibility; the capability-scoped PluginContext is the fence.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import logging
import re
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import ModuleType

import yaml

from .plugin_api import API_VERSION, Plugin, PluginContext, PluginTool
from .tools import Tool, ToolRegistry, current_tool_session

log = logging.getLogger("plugins")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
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
        self.pending: set[str] = set()    # written but awaiting admin approval
        self._started = False             # gateway on_ready passed (tasks may run)
        self._dying: list[asyncio.Task] = []  # cancelled tasks awaiting a final gather

    # ---------- discovery / listing ----------

    def discover(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir()
                      if p.is_dir() and (p / "plugin.yaml").is_file())

    def list(self) -> str:
        names = sorted(set(self.discover()) | set(self.loaded) | set(self.pending)
                       | set(self.errors))
        if not names:
            return "(no plugins — the agent can create one with plugin_create)"
        lines = []
        disabled = set(self.cfg.disabled or [])
        for n in names:
            lp = self.loaded.get(n)
            if lp is not None:
                lines.append(f"- {n}: loaded ({len(lp.tool_names)} tool(s))")
            elif n in disabled:
                lines.append(f"- {n}: disabled by config")
            elif n in self.pending:
                lines.append(f"- {n}: written, PENDING APPROVAL (/plugins approve {n})")
            elif n in self.errors:
                lines.append(f"- {n}: error: {self.errors[n]}")
            else:
                lines.append(f"- {n}: on disk, not loaded")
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

    def _read_manifest(self, name: str) -> tuple[dict, str] | str:
        pdir = self.root / name
        manifest = pdir / "plugin.yaml"
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as e:
            return f"ERROR: bad plugin.yaml for '{name}': {e}"
        if not isinstance(data, dict):
            return f"ERROR: plugin.yaml for '{name}' must be a mapping"
        return data, str(pdir)

    def load(self, name: str) -> str:
        if not NAME_RE.fullmatch(name):
            return f"ERROR: invalid plugin name '{name}' (lowercase letters, digits, _)"
        if name in (self.cfg.disabled or []):
            return f"SKIP: plugin '{name}' is disabled by config"
        if self.cfg.auto_approve is False and name in self.pending:
            return (f"SKIP: plugin '{name}' is pending approval "
                    f"(/plugins approve {name})")
        cand, err = self._prepare(name)
        if cand is None:
            return err
        prev = self.loaded.pop(name, None)
        if prev is not None and not prev.self_test_error and cand.self_test_error:
            # A version that is serving fine is never replaced by one whose own
            # smoke test fails — that is exactly how a half-finished rewrite
            # used to go live and start throwing at tool-call time.
            self.loaded[name] = prev
            self._discard_module(cand.module.__name__)
            try:
                cand.instance.teardown()
            except Exception:  # noqa: BLE001 — never loaded, nothing to stop
                pass
            return (f"ERROR: self_test of plugin '{name}' failed: "
                    f"{cand.self_test_error} — kept the running version")
        if prev is not None:
            self._retire(prev)
        self.registry.add_plugin_tools(cand.tools)
        self.loaded[name] = cand
        self.pending.discard(name)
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

    def _prepare(self, name: str) -> tuple[LoadedPlugin | None, str]:
        """Build a candidate version without touching the live registry.

        Everything that can fail happens here — manifest, compile, import,
        Plugin subclass, tool names, setup() — so load() only swaps once the
        candidate is known good. A broken rewrite therefore leaves the version
        that is already running in place instead of taking the plugin offline.
        """
        m = self._read_manifest(name)
        if isinstance(m, str):
            return None, m
        data, _ = m
        ver = data.get("api_version")
        if ver != API_VERSION:
            return None, (f"ERROR: plugin '{name}' needs api_version {ver}, "
                          f"this bot speaks {API_VERSION}")
        entry = str(data.get("entry") or "main.py")
        pdir = self.root / name
        entry_path = pdir / entry
        if not entry_path.is_file():
            return None, f"ERROR: entry '{entry}' not found in plugin '{name}'"
        try:
            source = entry_path.read_text(encoding="utf-8")
            compile(source, str(entry_path), "exec")
        except SyntaxError as e:
            msg = f"SyntaxError in {entry}: {e.msg} (line {e.lineno})"
            self.errors[name] = msg
            return None, f"ERROR: {msg}"
        except OSError as e:
            return None, f"ERROR: cannot read {entry}: {e}"

        mod_name = f"botplug_{name}_{uuid.uuid4().hex[:6]}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, entry_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
            cls = getattr(module, "Plugin", None)
            if cls is None:
                raise ImportError(f"'{entry}' must define class Plugin")
            if not (isinstance(cls, type) and issubclass(cls, Plugin)):
                raise ImportError("Plugin must subclass bot.plugin_api.Plugin")
            ctx = PluginContext(
                name=name, dir=pdir,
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
            if any(x.name == t.name and x.name not in owned for x in self.registry.tools):
                self._discard_module(mod_name)
                return None, (f"ERROR: tool name '{t.name}' (plugin '{name}') "
                              f"already exists — pick another")
            tools.append(_wrap_tool(name, t))
            names.append(t.name)

        try:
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
        self.registry.remove_plugin_tools(lp.tool_names)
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
        if not names:
            return "no plugins installed"
        for gone in [n for n in self.loaded if n not in names]:
            self.unload(gone)  # directory removed from disk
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
            return (f"ERROR: invalid plugin name '{name}' — use [a-z][a-z0-9_] "
                    f"(2-32 chars)")
        if not isinstance(files, dict) or not files:
            return "ERROR: files must be a non-empty {relative path: content} object"
        if len(files) > self.cfg.max_files:
            return f"ERROR: too many files ({len(files)} > max_files {self.cfg.max_files})"
        pdir = self.root / name
        for rel, content in files.items():
            p = PurePosixPath(str(rel))
            if p.is_absolute() or ".." in p.parts or not p.parts:
                return f"ERROR: invalid file path '{rel}'"
            if p.suffix.lower() not in ALLOWED_SUFFIXES:
                return (f"ERROR: file '{rel}' has an unsupported type — "
                        f"allowed: {', '.join(sorted(ALLOWED_SUFFIXES))}")
            if len(str(content).encode("utf-8")) > self.cfg.max_file_bytes:
                return (f"ERROR: file '{rel}' is over max_file_bytes "
                        f"({self.cfg.max_file_bytes})")
            if p.suffix.lower() == ".py":
                try:
                    compile(str(content), str(p), "exec")
                except SyntaxError as e:
                    return (f"ERROR: {rel}: SyntaxError: {e.msg} (line {e.lineno}) "
                            f"— fix it and call plugin_create again")
        was_loaded = name in self.loaded
        snap = self._snapshot(name) if was_loaded else {}
        pdir.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            target = pdir / str(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        if not (pdir / "plugin.yaml").is_file():
            (pdir / "plugin.yaml").write_text(DEFAULT_MANIFEST, encoding="utf-8")
        if self.cfg.auto_approve is False:
            self.pending.add(name)
            return (f"plugin '{name}' written ({len(files)} file(s)) — PENDING "
                    f"APPROVAL: an admin must run /plugins approve {name}")
        msg = self.load(name)
        if not msg.startswith("ERROR") or not snap:
            return msg
        # The rewrite did not load. Put the previous files back so the running
        # version and the disk agree — a failed edit never half-lands.
        self._restore(name, snap)
        back = self.load(name)
        return (f"{msg}\nThe previous version of '{name}' was restored ({back}). "
                f"Fix the error and call plugin_create again.")

    def _snapshot(self, name: str) -> dict[str, str]:
        """Read the text files of a plugin directory for rollback."""
        pdir = self.root / name
        out: dict[str, str] = {}
        if not pdir.is_dir():
            return out
        for p in pdir.rglob("*"):
            if "__pycache__" in p.parts or not p.is_file():
                continue
            if p.suffix.lower() not in ALLOWED_SUFFIXES and p.name != "plugin.yaml":
                continue
            try:
                out[str(p.relative_to(pdir))] = p.read_text(encoding="utf-8")
            except OSError:
                pass
        return out

    def _restore(self, name: str, snap: dict[str, str]) -> None:
        """Write a snapshot back, dropping files the failed edit added."""
        pdir = self.root / name
        current = self._snapshot(name)
        for rel in set(current) - set(snap):
            try:
                (pdir / rel).unlink()
            except OSError:
                pass
        for rel, text in snap.items():
            target = pdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def delete(self, name: str) -> str:
        if not NAME_RE.fullmatch(name or ""):
            return f"ERROR: invalid plugin name '{name}'"
        pdir = self.root / name
        if name in self.loaded:
            self.unload(name)
        self.pending.discard(name)
        self.errors.pop(name, None)
        if pdir.is_dir():
            shutil.rmtree(pdir, ignore_errors=True)
            return f"deleted plugin '{name}'"
        return f"no plugin directory '{name}'"

    def approve(self, name: str) -> str:
        if self.cfg.auto_approve:
            return "auto-approve is on — new plugins load immediately"
        if name not in self.pending:
            return f"plugin '{name}' is not pending approval"
        self.pending.discard(name)  # before load(), or the pending guard skips it
        return self.load(name)

    def read(self, name: str, rel: str = ".") -> str:
        if not NAME_RE.fullmatch(name or ""):
            return f"ERROR: invalid plugin name '{name}'"
        pdir = (self.root / name).resolve()
        if not pdir.is_dir():
            return f"ERROR: no plugin directory '{name}'"
        p = (pdir / rel).resolve()
        if not p.is_relative_to(pdir):
            return "ERROR: path escapes the plugin directory"
        if p.is_dir():
            entries = sorted(e for e in p.iterdir() if e.name != "__pycache__")
            if not entries:
                return "(empty)"
            return "\n".join(f"{e.name + '/' if e.is_dir() else e.name}" for e in entries)
        if not p.is_file():
            return f"no such file: {rel}"
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            return f"ERROR: {e}"
        return "\n".join(f"{i + 1}|{line}" for i, line in enumerate(lines))[:20000]

    # ---------- lifecycle: tasks + message hook ----------

    def start_all_tasks(self) -> None:
        self._started = True
        for lp in self.loaded.values():
            self._start_tasks(lp)

    def _start_tasks(self, lp: LoadedPlugin) -> None:
        for item in lp.instance.tasks() or []:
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
