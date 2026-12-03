"""Redmine REST client plugin.

Tools: redmine_status / projects / issues / issue / create_issue /
update_issue / log_time / meta / versions / sprint / agile_sprint /
agile_issues / raw.

Two different notions of "sprint" live in this Redmine:
  * plain Redmine versions  -> `redmine_versions` / `redmine_sprint`
  * Redmine Agile sprints  -> `redmine_agile_sprint` (per issue) /
    `redmine_agile_issues` (list by sprint)

The Agile plugin does not expose sprint attributes in the issue payload (no
include works). The only readable endpoint is `issues/<id>/agile_data.json`,
which returns {id, issue_id, position, story_points, agile_sprint_id, color}.
Sprint moves show up in the journals as property="attr" name="agile_sprint".

Config (plugins.config.redmine in config.yaml, or env vars):
    url: https://redmine.example.com     (or REDMINE_URL)
    api_key: xxxxxxxxxxxxxxxxxxxxxxxxxx  (or REDMINE_API_KEY)
    user_id: 42                          (or REDMINE_USER_ID; nullable - your
                                          Redmine user id, used for "me" so the
                                          plugin can skip users/current.json)
    default_project: myproject           (optional)
    timeout: 25                          (optional)
"""

import asyncio
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

from bot.plugin_api import Plugin as BasePlugin, PluginTool

META_TTL = 300  # seconds to cache trackers/statuses/priorities/projects
STATUS_KEYWORDS = {"open": "open", "closed": "closed", "*": "*", "all": "*", "any": "*"}
ME_ALIASES = {"me", "self", "current", "@me", "my", "mine", "myid", "my id"}
OPEN_VERSION_STATUS = {"open", "locked"}


def _opt_int(value):
    if value in (None, "", False):
        return None
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _d(value):
    s = str(value or "")[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _days_left(due):
    due_d = _d(due)
    if not due_d:
        return ""
    left = (due_d - date.today()).days
    if left > 0:
        return f"{left} day(s) left"
    if left == 0:
        return "due today"
    return f"overdue by {-left} day(s)"


class RedmineError(Exception):
    """Any recoverable Redmine/API problem; surfaced to the model as ERROR text."""


class Plugin(BasePlugin):

    def setup(self) -> None:
        cfg = self.ctx.config or {}
        self.base = str(cfg.get("url") or os.environ.get("REDMINE_URL") or "").strip().rstrip("/")
        self.key = str(cfg.get("api_key") or os.environ.get("REDMINE_API_KEY") or "").strip()
        self.timeout = int(cfg.get("timeout") or 25)
        self.default_project = cfg.get("default_project")
        self.user_id = _opt_int(cfg.get("user_id") or os.environ.get("REDMINE_USER_ID"))
        self._me_cache = None
        self._meta = {}
        self._meta_at = 0.0
        self._projects = None
        self._projects_at = 0.0
        self._agile_cache = {}  # agile_sprint_id -> {ts, issues} for N+1 fallback
        if not self.base or not self.key:
            self.ctx.log.warning(
                "redmine not configured: set plugins.config.redmine.url + api_key "
                "(or REDMINE_URL / REDMINE_API_KEY); tools will report a config error"
            )
        else:
            self.ctx.log.info(
                "redmine plugin ready -> %s (user_id=%s)", self.base, self.user_id or "auto"
            )

    def self_test(self) -> None:
        if not self.base or not self.key:
            return
        data = self._request("GET", "users/current.json")
        if not ((data or {}).get("user") or {}).get("id"):
            raise RedmineError("users/current.json returned no user payload")

    def _request(self, method: str, path: str, params: dict | None = None, body=None, raw_query: str | None = None):
        if not self.base or not self.key:
            raise RedmineError(
                "Redmine is not configured yet - I need the base URL and an API key "
                "(plugins.config.redmine.url / api_key)."
            )
        url = f"{self.base}/{path.lstrip('/')}"
        if raw_query is not None:
            url += "?" + raw_query
        elif params:
            clean = {k: v for k, v in params.items() if v not in (None, "")}
            if clean:
                url += "?" + urllib.parse.urlencode(clean, doseq=True)
        headers = {
            "X-Redmine-API-Key": self.key,
            "Accept": "application/json",
            "User-Agent": "discord-redmine-plugin/1.0",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            hint = ""
            if exc.code in (401, 403):
                hint = " (check the API key and that REST API is enabled in Redmine settings)"
            elif exc.code == 404:
                hint = " (endpoint or object not found)"
            elif exc.code == 422:
                hint = " (validation failed)"
            raise RedmineError(f"HTTP {exc.code} on {method} {path}{hint}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RedmineError(f"cannot reach {self.base}: {exc.reason}") from exc
        except json.JSONDecodeError as exc:
            raise RedmineError(f"non-JSON reply from /{path} (wrong URL or a login page?)") from exc

    async def _call(self, method: str, path: str, params: dict | None = None, body=None, raw_query: str | None = None):
        return await asyncio.to_thread(self._request, method, path, params, body, raw_query)

    async def _run(self, fn, *args) -> str:
        try:
            return await fn(*args)
        except RedmineError as exc:
            return f"ERROR: {exc}"
        except Exception as exc:  # noqa: BLE001
            self.ctx.log.exception("redmine tool failed")
            return f"ERROR: {type(exc).__name__}: {exc}"

    async def _whoami(self) -> dict:
        if self._me_cache is not None:
            return self._me_cache
        if self.user_id:
            try:
                data = await self._call("GET", f"users/{self.user_id}.json")
                me = data.get("user") or {}
            except RedmineError:
                me = {}
            if me:
                me["id"] = me.get("id") or self.user_id
            else:
                me = {"id": self.user_id, "login": f"user#{self.user_id}"}
            me["source"] = "config"
        else:
            me = (await self._call("GET", "users/current.json")).get("user") or {}
            me["source"] = "api"
        self._me_cache = me
        return me

    async def _me_id(self):
        me = await self._whoami()
        return me.get("id") or self.user_id

    async def _load_meta(self, force: bool = False) -> dict:
        now = time.time()
        if not force and self._meta and now - self._meta_at < META_TTL:
            return self._meta
        meta = {}
        meta["trackers"] = (await self._call("GET", "trackers.json")).get("trackers") or []
        meta["statuses"] = (await self._call("GET", "issue_statuses.json")).get("issue_statuses") or []
        prio = await self._call("GET", "enumerations/issue_priorities.json")
        meta["priorities"] = prio.get("issue_priorities") or []
        acts = await self._call("GET", "enumerations/time_entry_activities.json")
        meta["activities"] = acts.get("time_entry_activities") or []
        self._meta, self._meta_at = meta, now
        return meta

    async def _load_projects(self, force: bool = False) -> list:
        now = time.time()
        if not force and self._projects is not None and now - self._projects_at < META_TTL:
            return self._projects
        out, offset = [], 0
        for _ in range(10):
            data = await self._call(
                "GET", "projects.json", {"limit": 100, "offset": offset, "sort": "name"}
            )
            batch = data.get("projects") or []
            out.extend(batch)
            offset += len(batch)
            if not batch or offset >= int(data.get("total_count") or 0):
                break
        self._projects, self._projects_at = out, now
        return out

    @staticmethod
    def _resolve(items: list, value, label: str) -> int:
        s = str(value).strip()
        if s.isdigit():
            return int(s)
        low = s.lower()
        for it in items:
            if str(it.get("name", "")).lower() == low:
                return it["id"]
        for it in items:
            if low in str(it.get("name", "")).lower():
                return it["id"]
        names = ", ".join(str(i.get("name")) for i in items[:12])
        raise RedmineError(f"unknown {label} '{value}'. known: {names}")

    async def _project_id(self, value):
        if value in (None, ""):
            value = self.default_project
        if value in (None, ""):
            raise RedmineError("no project given and no default_project configured")
        s = str(value).strip()
        if s.isdigit():
            return int(s)
        projects = await self._load_projects()
        low = s.lower()
        for p in projects:
            if low in {str(p.get("identifier", "")).lower(), str(p.get("name", "")).lower()}:
                return p["identifier"]
        for p in projects:
            if low in str(p.get("name", "")).lower() or low in str(p.get("identifier", "")).lower():
                return p["identifier"]
        raise RedmineError(f"unknown project '{value}' (try redmine_projects)")

    async def _versions(self, project) -> tuple:
        pid = await self._project_id(project)
        data = await self._call("GET", f"projects/{pid}/versions.json")
        return pid, data.get("versions") or []

    async def _agile_data(self, issue_id: int):
        try:
            data = await self._call("GET", f"issues/{issue_id}/agile_data.json")
        except RedmineError:
            return None
        return data.get("agile_data") or None

    async def _agile_sprints(self, project) -> tuple:
        pid = await self._project_id(project)
        try:
            data = await self._call("GET", f"projects/{pid}/agile_sprints.json")
        except RedmineError:
            return pid, []
        return pid, data.get("sprints") or []

    @staticmethod
    def _sprint_moves(journals: list) -> list:
        moves = []
        for j in journals or []:
            for det in j.get("details") or []:
                if det.get("property") == "attr" and det.get("name") == "agile_sprint":
                    moves.append((str(j.get("created_on", ""))[:16].replace("T", " "),
                                  (j.get("user") or {}).get("name", "?"),
                                  det.get("old_value"), det.get("new_value")))
        return moves

    @staticmethod
    def _pick_sprint(versions: list, wanted=None):
        today = date.today()
        if wanted not in (None, ""):
            s = str(wanted).strip()
            for v in versions:
                if s.isdigit() and str(v.get("id")) == s:
                    return v
            low = s.lower()
            for v in versions:
                if low == str(v.get("name", "")).lower():
                    return v
            for v in versions:
                if low in str(v.get("name", "")).lower():
                    return v
            names = ", ".join(str(v.get("name")) for v in versions[:15])
            raise RedmineError(f"unknown sprint '{wanted}'. known: {names or 'none'}")

        openish = [v for v in versions if str(v.get("status")) in OPEN_VERSION_STATUS]
        if not openish:
            return None

        covering = []
        for v in openish:
            start, due = _d(v.get("start_date")), _d(v.get("due_date"))
            if due and due >= today and (start is None or start <= today):
                covering.append(v)
        if covering:
            return sorted(covering, key=lambda v: str(v.get("due_date")))[0]
        upcoming = sorted((v for v in openish if _d(v.get("due_date")) and _d(v["due_date"]) >= today),
                          key=lambda v: str(v.get("due_date")))
        if upcoming:
            return upcoming[0]
        undated = [v for v in openish if not _d(v.get("due_date"))]
        if undated:
            return undated[0]
        return sorted(openish, key=lambda v: str(v.get("due_date")))[-1]

    async def _user_id(self, value):
        s = str(value).strip()
        if s.lower() in ME_ALIASES:
            me_id = await self._me_id()
            if not me_id:
                raise RedmineError("cannot tell who 'me' is - set plugins.config.redmine.user_id")
            return me_id
        if s.isdigit():
            return int(s)
        try:
            data = await self._call("GET", "users.json", {"name": s, "limit": 25})
        except RedmineError as exc:
            raise RedmineError(
                f"cannot look up user '{value}' by name (needs admin rights) - use the numeric id: {exc}"
            ) from exc
        return self._resolve(data.get("users") or [], value, "user")

    def _fmt_issue(self, item: dict, detailed: bool = False) -> str:
        lines = [
            f"#{item.get('id')} [{item.get('tracker', {}).get('name', '?')}] "
            f"{item.get('subject', '(no subject)')}"
        ]
        meta = [
            f"project={item.get('project', {}).get('name', '?')}",
            f"status={item.get('status', {}).get('name', '?')}",
            f"assignee={(item.get('assigned_to') or {}).get('name') or 'none'}",
        ]
        if item.get("priority"):
            meta.append(f"priority={item['priority'].get('name')}")
        meta.append(f"updated={str(item.get('updated_on', ''))[:10]}")
        if detailed:
            meta.append(f"author={(item.get('author') or {}).get('name', '?')}")
            meta.append(f"done={item.get('done_ratio', 0)}%")
            if item.get("start_date"):
                meta.append(f"start={item['start_date']}")
            if item.get("due_date"):
                meta.append(f"due={item['due_date']}")
            if item.get("estimated_hours"):
                meta.append(f"est={item['estimated_hours']}h")
            if item.get("spent_hours"):
                meta.append(f"spent={item['spent_hours']}h")
        lines.append("  " + " | ".join(meta))
        if item.get("id"):
            lines.append(f"  {self.base}/issues/{item['id']}")
        return "\n".join(lines)

    # ---------- agile sprint helpers ----------

    async def _agile_issues_by_sprint(self, project, agile_sprint_id: int, status_id="open", assignee=None, limit=50):
        """Try UI filter syntax first, fall back to N+1 agile_data scan."""
        pid = await self._project_id(project)
        # Build the UI-style filter query
        q = f"set_filter=1&f[]=status_id&op[status_id]={status_id}&f[]=agile_sprints&op[agile_sprints]==&v[agile_sprints][]={agile_sprint_id}"
        if assignee:
            aid = await self._user_id(assignee)
            q += f"&f[]=assigned_to_id&op[assigned_to_id]==&v[assigned_to_id][]={aid}"
        q += f"&limit={min(limit, 100)}&sort=id:desc"
        try:
            data = await self._call("GET", f"projects/{pid}/issues.json", raw_query=q)
        except RedmineError:
            data = {}
        issues = data.get("issues") or []
        total = int(data.get("total_count") or 0)

        # Check if the filter actually worked: if total == all open issues, filter was ignored
        if total > 0:
            # Verify by checking the first issue's agile_sprint_id
            if issues:
                first = await self._agile_data(issues[0]["id"])
                if first and first.get("agile_sprint_id") == agile_sprint_id:
                    return pid, f"UI filter (fast)", data.get("total_count", len(issues)), issues

        # Fallback: N+1 scan of open issues
        self.ctx.log.info("agile filter ignored by server, falling back to N+1 scan")
        all_data = await self._call("GET", f"projects/{pid}/issues.json",
                                    {"status_id": status_id, "limit": 100, "sort": "id:desc"})
        all_issues = all_data.get("issues") or []
        all_total = int(all_data.get("total_count") or 0)
        matched = []
        for i in all_issues:
            ad = await self._agile_data(i["id"])
            if ad and ad.get("agile_sprint_id") == agile_sprint_id:
                matched.append(i)
            if len(matched) >= limit:
                break
        # Cache result
        self._agile_cache[agile_sprint_id] = {"ts": time.time(), "issues": matched}
        return pid, f"N+1 scan ({len(all_issues)} checked of {all_total} total)", len(matched), matched

    # ---------- tools ----------

    def tools(self) -> list[PluginTool]:
        obj = {"type": "object", "properties": {}, "additionalProperties": False}
        return [
            PluginTool("redmine_status",
                       "Check the Redmine connection: base URL, current user (config user_id or the API), number of open issues assigned to me.",
                       obj, self._t_status),
            PluginTool("redmine_projects",
                       "List Redmine projects (identifier, name, open/closed) to find where to search or file issues.",
                       {"type": "object", "properties": {
                           "limit": {"type": "integer", "description": "max projects to print, default 30"}},
                        "additionalProperties": False}, self._t_projects),
            PluginTool("redmine_versions",
                       "List Redmine versions (the version-based sprints) of a project with status and due date. Open ones first.",
                       {"type": "object", "properties": {
                           "project": {"type": "string", "description": "project identifier, name or id"},
                           "open_only": {"type": "boolean", "description": "only open/locked versions (default true)"},
                           "limit": {"type": "integer", "description": "default 30"}},
                        "additionalProperties": False}, self._t_versions),
            PluginTool("redmine_sprint",
                       "List the current version-based sprint (open version covering today) of a project and its issues. Pass sprint to pick another one.",
                       {"type": "object", "properties": {
                           "project": {"type": "string", "description": "project identifier, name or id"},
                           "sprint": {"type": "string", "description": "version name or id; omit for the current sprint"},
                           "status": {"type": "string", "description": "open (default) | closed | * | status name"},
                           "assignee": {"type": "string", "description": "me, login, name, id or 'none'"},
                           "limit": {"type": "integer", "description": "default 50, max 100"}},
                        "additionalProperties": False}, self._t_sprint),
            PluginTool("redmine_agile_sprint",
                       "Which Redmine Agile sprint (agile_sprint_id) an issue belongs to, its story points/position, and its sprint-move history from the journals.",
                       {"type": "object", "properties": {
                           "issue_id": {"type": "integer"},
                           "moves": {"type": "integer", "description": "how many sprint moves to print, default 10"}},
                        "required": ["issue_id"], "additionalProperties": False}, self._t_agile_sprint),
            PluginTool("redmine_agile_issues",
                       "List issues in a Redmine Agile sprint by agile_sprint_id. Tries the UI filter first (f[]=agile_sprints), falls back to N+1 agile_data scan. Use redmine_agile_sprint on any issue to find its agile_sprint_id first.",
                       {"type": "object", "properties": {
                           "project": {"type": "string", "description": "project identifier, name or id"},
                           "agile_sprint_id": {"type": "integer", "description": "from redmine_agile_sprint output"},
                           "status": {"type": "string", "description": "open (default) | closed | *"},
                           "assignee": {"type": "string", "description": "me, login, name, id or 'none'"},
                           "limit": {"type": "integer", "description": "default 50, max 100"}},
                        "required": ["project", "agile_sprint_id"], "additionalProperties": False}, self._t_agile_issues),
            PluginTool("redmine_raw",
                       "Raw Redmine GET with a pre-encoded query string (escape hatch for filters the REST API ignores, like f[]=agile_sprints). Returns raw JSON.",
                       {"type": "object", "properties": {
                           "path": {"type": "string", "description": "e.g. issues.json or projects/active/issues.json"},
                           "raw_query": {"type": "string", "description": "pre-encoded query string, e.g. f[]=status_id&op[status_id]=o"}},
                        "required": ["path"], "additionalProperties": False}, self._t_raw),
            PluginTool("redmine_issues",
                       "Search Redmine issues. Filters: project, status (open/closed/*/status name), assignee, author, tracker, priority, subject text, updated within N days.",
                       {"type": "object", "properties": {
                           "project": {"type": "string", "description": "project identifier, name or id"},
                           "status": {"type": "string", "description": "open | closed | * | a status name"},
                           "assignee": {"type": "string", "description": "me, login, name, numeric id, or 'none'"},
                           "author": {"type": "string", "description": "me, login, name or numeric id"},
                           "tracker": {"type": "string", "description": "Bug, Feature, ..."},
                           "priority": {"type": "string", "description": "Low, Normal, High, ..."},
                           "text": {"type": "string", "description": "substring matched against the subject"},
                           "updated_within_days": {"type": "integer", "description": "only issues updated in the last N days"},
                           "sort": {"type": "string", "description": "e.g. updated_on:desc (default)"},
                           "limit": {"type": "integer", "description": "default 20, max 100"}},
                        "additionalProperties": False}, self._t_issues),
            PluginTool("redmine_issue",
                       "Read one issue in full: fields, agile sprint data, description, latest comments and attachments.",
                       {"type": "object", "properties": {
                           "issue_id": {"type": "integer"},
                           "include": {"type": "string", "description": "extra includes, e.g. 'journals,attachments,relations' (default journals,attachments)"},
                           "comments": {"type": "integer", "description": "max comments to print, default 10 (latest)"}},
                        "required": ["issue_id"], "additionalProperties": False}, self._t_issue),
            PluginTool("redmine_create_issue",
                       "Create a new Redmine issue. Returns the new issue id and URL.",
                       {"type": "object", "properties": {
                           "project": {"type": "string", "description": "identifier, name or id (defaults to default_project)"},
                           "subject": {"type": "string"},
                           "description": {"type": "string"},
                           "tracker": {"type": "string", "description": "Bug, Feature, Support, ..."},
                           "status": {"type": "string", "description": "status name (optional)"},
                           "priority": {"type": "string", "description": "Low, Normal, High, ..."},
                           "assignee": {"type": "string", "description": "me, login, name or id"},
                           "parent_issue_id": {"type": "integer"},
                           "fixed_version_id": {"type": "integer", "description": "version/sprint id"},
                           "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                           "due_date": {"type": "string", "description": "YYYY-MM-DD"},
                           "estimated_hours": {"type": "number"}},
                        "required": ["subject"], "additionalProperties": False}, self._t_create),
            PluginTool("redmine_update_issue",
                       "Update an issue (status, assignee, priority, progress, subject/description, due date, version) and/or add a comment via notes.",
                       {"type": "object", "properties": {
                           "issue_id": {"type": "integer"},
                           "status": {"type": "string", "description": "new status name, e.g. In Progress, Closed"},
                           "assignee": {"type": "string", "description": "me, login, name, id, or 'none' to unassign"},
                           "priority": {"type": "string"},
                           "done_ratio": {"type": "integer", "description": "0-100"},
                           "subject": {"type": "string"},
                           "description": {"type": "string"},
                           "due_date": {"type": "string", "description": "YYYY-MM-DD"},
                           "fixed_version_id": {"type": "integer", "description": "move to version/sprint id"},
                           "notes": {"type": "string", "description": "comment to append"},
                           "private_notes": {"type": "boolean"}},
                        "required": ["issue_id"], "additionalProperties": False}, self._t_update),
            PluginTool("redmine_log_time",
                       "Log spent time on an issue.",
                       {"type": "object", "properties": {
                           "issue_id": {"type": "integer"},
                           "hours": {"type": "number"},
                           "activity": {"type": "string", "description": "activity name, e.g. Development"},
                           "comments": {"type": "string"},
                           "spent_on": {"type": "string", "description": "YYYY-MM-DD, default today"}},
                        "required": ["issue_id", "hours"], "additionalProperties": False}, self._t_log_time),
            PluginTool("redmine_meta",
                       "List Redmine metadata: trackers, statuses, priorities, time activities and optionally users.",
                       {"type": "object", "properties": {
                           "include_users": {"type": "boolean", "description": "also list users (needs an admin key)"},
                           "refresh": {"type": "boolean", "description": "bypass the 5 minute cache"}},
                        "additionalProperties": False}, self._t_meta),
        ]

    async def _t_status(self, args, session) -> str:
        async def _impl():
            me = await self._whoami()
            mine = await self._call("GET", "issues.json", {
                "assigned_to_id": me.get("id") or "me", "status_id": "open", "limit": 1})
            name = " ".join(p for p in (me.get("firstname"), me.get("lastname")) if p)
            who = name or me.get("login") or "?"
            src = "config user_id" if me.get("source") == "config" else "users/current.json"
            return "\n".join([
                f"Redmine: {self.base}",
                f"user: {who} ({me.get('login', '?')}) id={me.get('id')} admin={me.get('admin', False)}",
                f"identity from: {src}",
                f"open issues assigned to me: {mine.get('total_count', 0)}",
            ])
        return await self._run(_impl)

    async def _t_projects(self, args, session) -> str:
        async def _impl():
            projects = await self._load_projects()
            limit = min(int(args.get("limit") or 30), 100)
            if not projects:
                return "no visible projects"
            rows = [f"{len(projects)} project(s):"]
            for p in projects[:limit]:
                flag = "" if p.get("status", 1) == 1 else " [closed]"
                rows.append(f"- {p.get('identifier')} - {p.get('name')}{flag} (id={p.get('id')})")
            if len(projects) > limit:
                rows.append(f"... {len(projects) - limit} more")
            return "\n".join(rows)
        return await self._run(_impl)

    async def _t_versions(self, args, session) -> str:
        async def _impl():
            pid, versions = await self._versions(args.get("project"))
            if not versions:
                return f"project {pid} has no versions/sprints"
            open_only = args.get("open_only")
            open_only = True if open_only is None else bool(open_only)
            pool = [v for v in versions if str(v.get("status")) in OPEN_VERSION_STATUS] \
                if open_only else list(versions)
            pool.sort(key=lambda v: (str(v.get("status")) not in OPEN_VERSION_STATUS,
                                     str(v.get("due_date") or "9999"),
                                     str(v.get("name"))))
            limit = min(int(args.get("limit") or 30), 200)
            head = (f"project {pid}: {len(versions)} version(s), "
                    f"{len([v for v in versions if str(v.get('status')) in OPEN_VERSION_STATUS])} open")
            if not pool:
                return head + "\nno open versions - every version/sprint is closed"
            rows = [head]
            for v in pool[:limit]:
                rows.append(f"- {v.get('name')} (id={v.get('id')}) status={v.get('status')} "
                            f"start={v.get('start_date') or '-'} due={v.get('due_date') or '-'} "
                            f"{_days_left(v.get('due_date'))}".strip())
            if len(pool) > limit:
                rows.append(f"... {len(pool) - limit} more")
            return "\n".join(rows)
        return await self._run(_impl)

    async def _t_sprint(self, args, session) -> str:
        async def _impl():
            pid, versions = await self._versions(args.get("project"))
            if not versions:
                return f"project {pid} has no versions/sprints - cannot tell the current sprint"
            v = self._pick_sprint(versions, args.get("sprint"))
            if not v:
                return (f"project {pid}: no open version/sprint right now (all "
                        f"{len(versions)} version(s) are closed). Pass sprint=<name or id> to read one, "
                        f"or use redmine_agile_sprint for Redmine Agile sprints.")
            base = {"project_id": pid, "fixed_version_id": v["id"],
                    "limit": min(int(args.get("limit") or 50), 100),
                    "sort": "priority:desc,updated_on:desc"}
            status = str(args.get("status") or "open").strip().lower()
            params = dict(base)
            params["status_id"] = STATUS_KEYWORDS.get(status, status)
            if args.get("assignee"):
                val = str(args["assignee"]).strip()
                params["assigned_to_id"] = None if val.lower() == "none" else await self._user_id(val)
            data = await self._call("GET", "issues.json", params)
            issues = data.get("issues") or []
            total_params = dict(base)
            total_params["status_id"] = "*"
            total_params["limit"] = 1
            total = (await self._call("GET", "issues.json", total_params)).get("total_count", 0)
            head = [
                f"sprint (version): {v.get('name')} (id={v.get('id')}) in project {pid}",
                f"status={v.get('status')} start={v.get('start_date') or '-'} "
                f"due={v.get('due_date') or '-'} {_days_left(v.get('due_date'))}".strip(),
                f"issues: {data.get('total_count', len(issues))} shown of {total} in sprint",
            ]
            if not issues:
                head.append("no issues for this filter")
                return "\n".join(head)
            return "\n".join(head + [self._fmt_issue(i) for i in issues])
        return await self._run(_impl)

    async def _t_agile_sprint(self, args, session) -> str:
        async def _impl():
            issue_id = int(args["issue_id"])
            data = await self._call("GET", f"issues/{issue_id}.json", {"include": "journals"})
            it = data.get("issue") or {}
            agile = await self._agile_data(issue_id)
            lines = [f"issue #{issue_id}: {it.get('subject', '?')}",
                     f"project: {(it.get('project') or {}).get('name', '?')}"]
            if agile is None:
                lines.append("agile_data: not available (Redmine Agile plugin not enabled for this project?)")
            else:
                lines.append(f"agile_data_id={agile.get('id')} agile_sprint_id={agile.get('agile_sprint_id')} "
                             f"position={agile.get('position')} story_points={agile.get('story_points')}")
                sid = agile.get("agile_sprint_id")
                if sid:
                    for url in (f"agile_sprints/{sid}.json", f"projects/"
                                f"{(it.get('project') or {}).get('id')}/agile_sprints/{sid}.json"):
                        try:
                            sd = await self._call("GET", url)
                        except RedmineError:
                            continue
                        sp = sd.get("agile_sprint") or sd.get("sprint") or {}
                        if sp:
                            lines.append(f"sprint: {sp.get('name')} "
                                         f"start={sp.get('start_date') or '-'} "
                                         f"due={sp.get('end_date') or sp.get('due_date') or '-'}")
                        break
                    else:
                        lines.append("sprint detail: endpoint not readable via REST "
                                     "(GET /agile_sprints/<id>.json returns 404) - only the id is exposed")
            moves = self._sprint_moves(it.get("journals"))
            if moves:
                limit = min(int(args.get("moves") or 10), 50)
                lines.append(f"sprint moves ({len(moves)}):")
                for when, who, old, new in moves[-limit:]:
                    lines.append(f"- {when} {who}: {old or '(none)'} -> {new or '(none)'}")
            else:
                lines.append("sprint moves: none recorded")
            return "\n".join(lines)
        return await self._run(_impl)

    async def _t_agile_issues(self, args, session) -> str:
        async def _impl():
            project = args["project"]
            sid = int(args["agile_sprint_id"])
            status = str(args.get("status") or "open").strip().lower()
            status_id = STATUS_KEYWORDS.get(status, status)
            limit = min(int(args.get("limit") or 50), 100)
            assignee = args.get("assignee")
            pid, method, total, issues = await self._agile_issues_by_sprint(
                project, sid, status_id=status_id, assignee=assignee, limit=limit)
            if not issues:
                return f"project {pid}: no issues in agile sprint #{sid} (method: {method})"
            lines = [
                f"project {pid}: agile sprint #{sid} — {total} issue(s) via {method}:"
            ]
            for i in issues:
                lines.append(self._fmt_issue(i))
            return "\n".join(lines)
        return await self._run(_impl)

    async def _t_raw(self, args, session) -> str:
        async def _impl():
            path = args["path"]
            raw_query = args.get("raw_query")
            data = await self._call("GET", path, raw_query=raw_query)
            return json.dumps(data, ensure_ascii=False, indent=2, default=str)[:6000]
        return await self._run(_impl)

    async def _t_issues(self, args, session) -> str:
        async def _impl():
            params = {
                "limit": min(int(args.get("limit") or 20), 100),
                "sort": args.get("sort") or "updated_on:desc",
            }
            if args.get("project"):
                params["project_id"] = await self._project_id(args["project"])
            status = args.get("status")
            if status:
                low = str(status).strip().lower()
                if low in STATUS_KEYWORDS:
                    params["status_id"] = STATUS_KEYWORDS[low]
                else:
                    meta = await self._load_meta()
                    params["status_id"] = self._resolve(meta["statuses"], status, "status")
            if args.get("assignee"):
                val = str(args["assignee"]).strip()
                params["assigned_to_id"] = None if val.lower() == "none" else await self._user_id(val)
            if args.get("author"):
                params["author_id"] = await self._user_id(args["author"])
            if args.get("tracker"):
                meta = await self._load_meta()
                params["tracker_id"] = self._resolve(meta["trackers"], args["tracker"], "tracker")
            if args.get("priority"):
                meta = await self._load_meta()
                params["priority_id"] = self._resolve(meta["priorities"], args["priority"], "priority")
            if args.get("text"):
                params["subject"] = f"~{args['text']}"
            days = args.get("updated_within_days")
            if days:
                params["updated_on"] = f">={(date.today() - timedelta(days=int(days))).isoformat()}"
            data = await self._call("GET", "issues.json", params)
            issues = data.get("issues") or []
            if not issues:
                return "no issues matched"
            head = f"{data.get('total_count', len(issues))} issue(s) matched, showing {len(issues)}:"
            return "\n".join([head] + [self._fmt_issue(i) for i in issues])
        return await self._run(_impl)

    async def _t_issue(self, args, session) -> str:
        async def _impl():
            issue_id = int(args["issue_id"])
            include = str(args.get("include") or "journals,attachments")
            data = await self._call("GET", f"issues/{issue_id}.json", {"include": include})
            it = data.get("issue") or {}
            lines = [self._fmt_issue(it, detailed=True)]
            if it.get("fixed_version"):
                lines.append(f"version: {it['fixed_version'].get('name')} "
                             f"(id={it['fixed_version'].get('id')})")
            agile = await self._agile_data(issue_id)
            if agile is not None:
                lines.append(f"agile sprint: id={agile.get('agile_sprint_id')} "
                             f"position={agile.get('position')} "
                             f"story_points={agile.get('story_points')} "
                             f"(read from issues/{issue_id}/agile_data.json)")
            desc = (it.get("description") or "").strip()
            lines.append("description:\n" + (desc if desc else "(empty)"))
            journals = [j for j in (it.get("journals") or []) if (j.get("notes") or "").strip()]
            if journals:
                limit = min(int(args.get("comments") or 10), 50)
                lines.append(f"\ncomments (last {min(limit, len(journals))} of {len(journals)}):")
                for j in journals[-limit:]:
                    who = (j.get("user") or {}).get("name", "?")
                    when = str(j.get("created_on", ""))[:16].replace("T", " ")
                    lines.append(f"- {when} {who}: {j['notes'].strip()}")
            atts = it.get("attachments") or []
            if atts:
                lines.append("\nattachments: " + ", ".join(
                    f"{a.get('filename')} ({a.get('filesize')}B)" for a in atts))
            return "\n".join(lines)
        return await self._run(_impl)

    async def _t_create(self, args, session) -> str:
        async def _impl():
            issue = {
                "subject": str(args["subject"])[:255],
                "project_id": await self._project_id(args.get("project")),
            }
            if args.get("description"):
                issue["description"] = args["description"]
            if args.get("start_date"):
                issue["start_date"] = args["start_date"]
            if args.get("due_date"):
                issue["due_date"] = args["due_date"]
            if args.get("estimated_hours") is not None:
                issue["estimated_hours"] = float(args["estimated_hours"])
            if args.get("parent_issue_id"):
                issue["parent_issue_id"] = int(args["parent_issue_id"])
            if args.get("fixed_version_id"):
                issue["fixed_version_id"] = int(args["fixed_version_id"])
            if args.get("tracker") or args.get("status") or args.get("priority"):
                meta = await self._load_meta()
                if args.get("tracker"):
                    issue["tracker_id"] = self._resolve(meta["trackers"], args["tracker"], "tracker")
                if args.get("status"):
                    issue["status_id"] = self._resolve(meta["statuses"], args["status"], "status")
                if args.get("priority"):
                    issue["priority_id"] = self._resolve(meta["priorities"], args["priority"], "priority")
            if args.get("assignee"):
                issue["assigned_to_id"] = await self._user_id(args["assignee"])
            data = await self._call("POST", "issues.json", body={"issue": issue})
            new_id = (data.get("issue") or {}).get("id")
            return f"created issue #{new_id}: {issue['subject']}\n{self.base}/issues/{new_id}"
        return await self._run(_impl)

    async def _t_update(self, args, session) -> str:
        async def _impl():
            issue_id = int(args["issue_id"])
            patch = {}
            if args.get("subject"):
                patch["subject"] = args["subject"]
            if args.get("description"):
                patch["description"] = args["description"]
            if args.get("due_date"):
                patch["due_date"] = args["due_date"]
            if args.get("done_ratio") is not None:
                patch["done_ratio"] = max(0, min(100, int(args["done_ratio"])))
            if args.get("fixed_version_id"):
                patch["fixed_version_id"] = int(args["fixed_version_id"])
            if args.get("notes"):
                patch["notes"] = args["notes"]
            if args.get("private_notes") is not None:
                patch["private_notes"] = bool(args["private_notes"])
            if args.get("status") or args.get("priority"):
                meta = await self._load_meta()
                if args.get("status"):
                    patch["status_id"] = self._resolve(meta["statuses"], args["status"], "status")
                if args.get("priority"):
                    patch["priority_id"] = self._resolve(meta["priorities"], args["priority"], "priority")
            if args.get("assignee"):
                val = str(args["assignee"]).strip()
                patch["assigned_to_id"] = "" if val.lower() == "none" else await self._user_id(val)
            if not patch:
                return "ERROR: nothing to update - pass at least one field or notes"
            await self._call("PUT", f"issues/{issue_id}.json", body={"issue": patch})
            return (f"issue #{issue_id} updated ({', '.join(sorted(patch))})\n"
                    f"{self.base}/issues/{issue_id}")
        return await self._run(_impl)

    async def _t_log_time(self, args, session) -> str:
        async def _impl():
            entry = {
                "issue_id": int(args["issue_id"]),
                "hours": float(args["hours"]),
                "spent_on": args.get("spent_on") or date.today().isoformat(),
            }
            if args.get("comments"):
                entry["comments"] = args["comments"]
            if args.get("activity"):
                meta = await self._load_meta()
                entry["activity_id"] = self._resolve(meta["activities"], args["activity"], "activity")
            data = await self._call("POST", "time_entries.json", body={"time_entry": entry})
            te = data.get("time_entry") or {}
            return (f"logged {entry['hours']}h on #{entry['issue_id']} for {entry['spent_on']} "
                    f"(time entry id {te.get('id')})")
        return await self._run(_impl)

    async def _t_meta(self, args, session) -> str:
        async def _impl():
            meta = await self._load_meta(bool(args.get("refresh")))
            lines = []
            for key, label in (("trackers", "trackers"), ("statuses", "statuses"),
                               ("priorities", "priorities"), ("activities", "activities")):
                items = meta.get(key) or []
                lines.append(f"{label}: " + ", ".join(
                    f"{i.get('name')}#{i.get('id')}" for i in items))
            if args.get("include_users"):
                try:
                    data = await self._call("GET", "users.json", {"limit": 100, "status": 1})
                    users = data.get("users") or []
                    lines.append("users: " + ", ".join(
                        f"{u.get('login')}#{u.get('id')}" for u in users[:60]))
                except RedmineError as exc:
                    lines.append(f"users: unavailable ({exc})")
            return "\n".join(lines)
        return await self._run(_impl)
