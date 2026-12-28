"""Join the live tmux agent panes with their link records, the hub, plan docs and todos.

A pane belongs to an agent session when it carries a marker. The agops hook marks each
agent pane with `@agops_link_session` (`claude:<session id>` or `codex:<session id>`).
`tmux-agent-status` options are used when present and are optional: Claude Code panes carry
the session id in `@claude_session`; Codex panes carry the first 29 characters of the
session id in `@codex_session` and at the end of the pane title. The link record of that
session (see `sessions.py`) gives the plan, task, pages, Artifacts and Jira keys. A pane
with no linked plan gets a guess from its title or its cwd project; a guess is marked and
never stored.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from yaml import YAMLError

from . import jira as jira_cache
from . import pull_requests
from .config import jira_settings
from .sessions import (
    ARTIFACT_URL,
    LINK_LIST_LIMIT,
    add_jira,
    add_url,
    artifact_id,
    list_links,
    new_link,
    read_artifacts,
    read_link,
    remove_jira,
    resolve_link,
    set_link_source,
    write_link,
)
from .state import PlanState, State, load_plan, load_state, load_yaml, parse_time
from .views import collapse, task_status

if TYPE_CHECKING:
    from .hub import Hub

Runner = Callable[..., subprocess.CompletedProcess]
# Every tmux call goes through this runner unless one is passed; tests replace it.
TMUX_RUNNER: Runner = subprocess.run
# The picker runs fzf and the system opener through these; tests replace them.
FZF_RUNNER: Runner = subprocess.run
OPEN_RUNNER: Runner = subprocess.run
OPENER = "open" if sys.platform == "darwin" else "xdg-open"
# y in the details copies with this command when it exists, and always to a tmux buffer.
COPY_RUNNER: Runner = subprocess.run
COPIER = "pbcopy"

PANE_FIELDS = (
    "pane",
    "target",
    "window",
    "command",
    "cwd",
    "title",
    "claude_session",
    "claude_title",
    "codex_session",
    "link_session",
)
LINK_SESSION_OPTION = "@agops_link_session"
PANE_FORMAT = "\t".join(
    (
        "#{pane_id}",
        "#{session_name}:#{window_index}.#{pane_index}",
        "#{window_name}",
        "#{pane_current_command}",
        "#{pane_current_path}",
        "#{pane_title}",
        "#{@claude_session}",
        "#{@claude_title}",
        "#{@codex_session}",
        f"#{{{LINK_SESSION_OPTION}}}",
    )
)
CODEX_MARKER = re.compile(r" \| ([\w-]{8,64})\.\.\.$")
CODEX_ACTION = re.compile(r"^(?:● )?\[ [!.] \] Action Required(?: \| |$)")
CODEX_STATES = frozenset({"Starting", "Ready", "Working", "Waiting", "Thinking"})
CODEX_PROGRESS = re.compile(r"Tasks \d+/\d+")
CODEX_ACTIVITY = re.compile(r" (?:(?:● )?[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]|●) ")
LABEL_OPTION = "@agops_link"
MARKER_FORMAT = "\t".join(
    f"#{{{name}}}"
    for name in (
        "pane_id", LINK_SESSION_OPTION, "@claude_session", "@codex_session",
        "pane_current_command", "pane_current_path",
    )
)  # fmt: skip
OPEN_STATUSES = frozenset({"active", "draft"})
GUESS_MIN_SHARED = 2
STOPWORDS = frozenset(
    {
        "and",
        "the",
        "for",
        "with",
        "from",
        "into",
        "onto",
        "all",
        "new",
        "plan",
        "plans",
        "design",
        "review",
        "work",
        "task",
        "tasks",
        "session",
        "fix",
        "add",
        "update",
        "via",
        "per",
        "not",
        "its",
    }
)
TODO_LIMIT = 6
DOC_LIMIT = 12


@dataclass(frozen=True)
class Pane:
    pane: str
    target: str
    window: str
    command: str
    cwd: str
    title: str
    claude_session: str = ""
    claude_title: str = ""
    codex_session: str = ""
    link_session: str = ""

    @property
    def marker(self) -> tuple[str, str] | None:
        """The agops hook marker as (agent, session id); anything malformed is no marker."""
        agent, _, session = self.link_session.partition(":")
        return (agent, session) if agent in {"claude", "codex"} and session else None

    @property
    def agent(self) -> str | None:
        if self.claude_session:
            return "claude"
        if self.command == "codex" or self.codex_session:
            return "codex"
        return self.marker[0] if self.marker else None

    @property
    def codex_prefix(self) -> str | None:
        """The leading part of the Codex session id that tmux-agent-status put on the pane."""
        if self.codex_session:
            return self.codex_session.removesuffix("...") or None
        found = CODEX_MARKER.search(self.title)
        return found.group(1) if found else None

    @property
    def session(self) -> str | None:
        found = self.claude_session or self.codex_prefix
        if found:
            return found
        marker = self.marker
        return marker[1] if marker and marker[0] == self.agent else None

    @cached_property
    def codex_heading(self) -> tuple[str, str | None]:
        title = CODEX_MARKER.sub("", self.title)
        action = CODEX_ACTION.match(title)
        if action:
            title = title[action.end() :]
        status = "Action Required" if action else None
        prefix = "codex | "
        if not title.startswith(prefix):
            return (title if action else self.title) or self.window, status

        payload = title.removeprefix(prefix)
        # Activity sits between the conversation and the project in our title layout.
        activity = list(CODEX_ACTIVITY.finditer(payload))
        if activity:
            separator = activity[-1]
            payload = payload[: separator.start()] + " | " + payload[separator.end() :]
        first, _, rest = payload.partition(" | ")
        if first in CODEX_STATES and (rest or not self.codex_prefix):
            status, payload = status or first, rest
        elif not action:
            return payload or self.window, status  # older codex | title | session layout
        first, _, rest = payload.partition(" | ")
        if CODEX_PROGRESS.fullmatch(first):
            payload = rest
        conversation, _, _ = payload.rpartition(" | ")
        return conversation.strip() or self.window, status

    @property
    def name(self) -> str:
        """A short human name: the Claude session title, else the pane title, else the window."""
        if self.claude_title:
            return self.claude_title
        if self.agent == "codex":
            return self.codex_heading[0]
        title = self.title
        # Claude Code prefixes its pane title with a status glyph.
        title = re.sub(r"^[^\w(\[]+\s*", "", title).strip()
        return title or self.window


def claude_states() -> dict[str, tuple[str, str | None]]:
    """Read native Claude session state, keyed by its exact session ID."""
    folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
    states: dict[str, tuple[str, str | None]] = {}
    for path in folder.glob("*.json"):
        if not path.stem.isdigit():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("sessionId"), str):
                continue
            raw = data.get("status")
            waiting = data.get("waitingFor")
            status = (
                "Action Required"
                if waiting in {"permission", "input", "permission prompt", "input needed"}
                or raw == "waiting"
                else "Working"
                if raw in {"busy", "running", "shell"}
                else "Idle"
                if raw == "idle"
                else None
            )
            if status is None:
                continue
            times = [
                value
                for value in (data.get("updatedAt"), data.get("statusUpdatedAt"))
                if isinstance(value, int | float) and not isinstance(value, bool)
            ]
            try:
                updated = (
                    datetime.fromtimestamp(max(times) / 1000, UTC).isoformat() if times else None
                )
            except (ValueError, OverflowError, OSError):
                updated = None
            session = data["sessionId"]
            if session not in states or (updated or "") > (states[session][1] or ""):
                states[session] = status, updated
        except (OSError, ValueError, TypeError):
            continue
    return states


def pane_status(
    pane: Pane, states: dict[str, tuple[str, str | None]]
) -> tuple[str, str | None, bool]:
    if pane.agent == "claude" and pane.session in states:
        status, updated = states[pane.session]
        return status, updated, True
    if pane.agent == "codex" and pane.codex_heading[1]:
        return pane.codex_heading[1], None, True
    return "Idle", None, False


def tmux(*args: str, runner: Runner | None = None) -> str | None:
    """Run tmux; return stdout, or None when tmux is missing, not running or fails."""
    try:
        result = (runner or TMUX_RUNNER)(
            ["tmux", *args], check=False, text=True, capture_output=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def parse_panes(output: str) -> list[Pane]:
    panes: list[Pane] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != len(PANE_FIELDS):
            continue
        panes.append(Pane(**dict(zip(PANE_FIELDS, fields, strict=True))))
    return panes


def list_panes(runner: Runner | None = None) -> list[Pane]:
    """Every tmux pane on the current server, or none when tmux does not answer."""
    output = tmux("list-panes", "-a", "-F", PANE_FORMAT, runner=runner)
    return parse_panes(output) if output else []


def agent_panes(panes: Iterable[Pane]) -> list[Pane]:
    """Every pane that runs an agent. A pane with no session id stays, with no record:
    two Codex panes in one folder get no marker, and hiding them hid live sessions."""
    return [pane for pane in panes if pane.agent]


def find_pane(query: str, panes: Iterable[Pane]) -> Pane | None:
    """The agent pane with this pane id (%21) or target (0:5 or 0:5.1)."""
    for pane in agent_panes(panes):
        if query in {pane.pane, pane.target, pane.target.rsplit(".", 1)[0]}:
            return pane
    return None


def merge_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """One record from several of the same session (a Codex record keyed by the pane's
    session prefix next to the full record the hook wrote). The newest wins per field."""
    ordered = sorted(records, key=lambda record: str(record.get("updated_at") or ""))
    merged = dict(ordered[-1])
    sources: dict[str, Any] = {}
    for kind, identity in (
        ("pages", "path"),
        ("artifacts", "url"),
        ("files", "path"),
        ("jira", "key"),
        ("urls", "url"),
    ):
        seen: dict[str, dict[str, Any]] = {}
        for record in ordered:
            for entry in record.get(kind) or []:
                if isinstance(entry, dict) and entry.get(identity):
                    seen[str(entry[identity])] = entry
        merged[kind] = sorted(seen.values(), key=lambda e: str(e.get("at") or ""), reverse=True)[
            :LINK_LIST_LIMIT
        ]
    for record in ordered:
        for source, entry in (record.get("sources") or {}).items():
            current = sources.get(source)
            if isinstance(entry, dict) and (
                current is None or str(entry.get("at") or "") >= str(current.get("at") or "")
            ):
                sources[source] = entry
    merged["sources"] = sources
    full = [record["session"] for record in ordered if len(record["session"]) > 29]
    if full:
        merged["session"] = full[-1]
    return resolve_link(merged)


def match_record(pane: Pane, records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The link record of the pane's agent session, if one exists."""
    if pane.agent == "claude":
        found = [
            record
            for record in records
            if record["agent"] == "claude" and record["session"] == pane.session
        ]
        return found[0] if found else None
    marker = pane.marker
    prefix = pane.codex_prefix or (marker[1] if marker and marker[0] == "codex" else None)
    if pane.agent != "codex" or not prefix:
        return None
    found = [
        record
        for record in records
        if record["agent"] == "codex"
        and (record["session"].startswith(prefix) or prefix.startswith(record["session"]))
    ]
    if not found:
        return None
    return found[0] if len(found) == 1 else merge_records(found)


def tokens(text: str) -> set[str]:
    words = re.split(r"[^a-z0-9]+", text.lower())
    return {word for word in words if len(word) >= 3 and word not in STOPWORDS}


@dataclass
class PlanInfo:
    id: str
    title: str
    status: str
    projects: frozenset[str]
    tasks: dict[str, str]
    words: frozenset[str]
    last_activity: str | None = None
    created: str | None = None
    approval_revision: int | None = None
    approved_tasks: dict[str, str] | None = None
    dependencies: dict[str, list[str]] = field(default_factory=dict)
    jira_text: tuple[str, ...] = ()


def local_time(value: str | None) -> datetime | None:
    """An ISO timestamp as an aware local time; None for a missing or bad value."""
    if not value:
        return None
    try:
        return parse_time(value).astimezone()
    except ValueError:
        return None


def plan_date(entry: dict[str, Any]) -> str:
    """The last-activity date of a plan entry (else its created date), `-` with none."""
    moment = local_time(entry.get("last_activity")) or local_time(entry.get("created"))
    return moment.strftime("%Y-%m-%d") if moment else "-"


def plan_infos(hub: Hub) -> dict[str, PlanInfo]:
    """Every plan with its status, projects and task titles; open plans get guess words."""
    infos: dict[str, PlanInfo] = {}
    plan_states = load_state(hub.root).plans
    for summary in hub.list_plans():
        plan_id = str(summary["id"])
        try:
            plan = load_plan(hub.root, plan_id)
        except ValueError:
            continue
        scope = plan.get("scope") or {}
        projects = {str(project) for project in scope.get("projects") or []}
        extra_text = [str(plan.get("goal") or "")]
        for criterion in plan.get("acceptance_criteria") or []:
            if isinstance(criterion, dict):
                extra_text.append(str(criterion.get("text") or ""))
        tasks: dict[str, str] = {}
        for task in plan.get("tasks") or []:
            if isinstance(task, dict) and task.get("id"):
                tasks[str(task["id"])] = str(task.get("title") or "")
                extra_text.append(str(task.get("summary") or ""))
                acceptance = task.get("acceptance") or []
                if not isinstance(acceptance, list):
                    acceptance = [acceptance]
                extra_text.extend(str(item) for item in acceptance)
                if task.get("project"):
                    projects.add(str(task["project"]))
        title = str(summary.get("title") or plan.get("title") or "")
        plan_state = plan_states.get(plan_id)
        status = summary["status"]
        approval_revision = None
        if status == "draft":
            approval_revision = summary["latest_revision"]
        elif status == "active":
            approval_revision = summary["pending_revision"]
        approved_tasks = None
        if approval_revision and status == "active":
            approved = load_plan(hub.root, plan_id, summary["approved_revision"])
            approved_tasks = {task["id"]: task["title"] for task in approved["tasks"]}
        infos[plan_id] = PlanInfo(
            id=plan_id,
            title=title,
            status=status,
            projects=frozenset(projects),
            tasks=tasks,
            words=frozenset(tokens(plan_id) | tokens(title)),
            last_activity=plan_state.last_event_at if plan_state else None,
            created=plan_state.first_event_at if plan_state else None,
            approval_revision=approval_revision,
            approved_tasks=approved_tasks,
            dependencies={
                str(t["id"]): t.get("depends_on", [])
                for t in (approved if approved_tasks is not None else plan).get("tasks", [])
                if isinstance(t, dict) and t.get("id")
            },
            jira_text=tuple(extra_text),
        )
    return infos


def guess_from_title(title: str, plans: dict[str, PlanInfo]) -> str | None:
    """The open plan that shares the most words with the title: at least two, and no tie."""
    words = tokens(title)
    if not words:
        return None
    scored = sorted(
        (
            (len(words & info.words), info.id)
            for info in plans.values()
            if info.status in OPEN_STATUSES
        ),
        reverse=True,
    )
    if not scored or scored[0][0] < GUESS_MIN_SHARED:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


def guess_from_project(project: str | None, plans: dict[str, PlanInfo]) -> str | None:
    """The only active plan that lists the project, else the only open one."""
    if not project:
        return None
    for statuses in ({"active"}, OPEN_STATUSES):
        found = [
            info.id
            for info in plans.values()
            if info.status in statuses and project in info.projects
        ]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
    return None


def label_for(entry: dict[str, Any]) -> str:
    """The short pane label: `plan/task · KEY`, with `?` after a guessed plan."""
    plan = entry.get("plan")
    if not plan:
        return ""
    text = f"{plan}/{entry['task']}" if entry.get("task") else str(plan)
    if entry.get("guess"):
        text += "?"
    keys = [item["key"] for item in entry.get("jira") or [] if item.get("key")]
    if keys:
        text += f" · {keys[0]}"
    return text


def _home(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path


class SessionView:
    """Builds the joined view; one instance caches hub reads for one command."""

    def __init__(self, hub: Hub, runner: Runner | None = None) -> None:
        self.hub = hub
        self.runner = runner
        self._plans: dict[str, PlanInfo] | None = None
        self._projects: dict[str, str | None] = {}
        self._github_repos: dict[str, set[str]] | None = None
        self.pull_mentions: dict[str, list[pull_requests.Mention]] = {}
        self.pull_paths: dict[str, tuple[str, ...]] = {}

    def github_alias(self, name: str) -> str | None:
        if self._github_repos is None:
            repos: dict[str, set[str]] = {}
            for path in (self.hub.root / "memory" / "projects").glob("*.yaml"):
                try:
                    definition = load_yaml(path.read_text(encoding="utf-8"))
                except (OSError, ValueError, YAMLError):
                    continue
                remote = definition.get("remote") if isinstance(definition, dict) else None
                if isinstance(remote, str) and (repo := pull_requests.github_repo(remote)):
                    for alias in (path.stem.lower(), repo.split("/", 1)[1]):
                        repos.setdefault(alias, set()).add(repo)
            self._github_repos = repos
        matches = self._github_repos.get(name, set())
        return next(iter(matches)) if len(matches) == 1 else None

    @cached_property
    def claude_states(self) -> dict[str, tuple[str, str | None]]:
        return claude_states()

    @property
    def plans(self) -> dict[str, PlanInfo]:
        if self._plans is None:
            self._plans = plan_infos(self.hub)
        return self._plans

    def project_for(self, cwd: str) -> str | None:
        if cwd not in self._projects:
            project: str | None = None
            if cwd and Path(cwd).is_dir():
                try:
                    project, _ = self.hub.project_for_path(Path(cwd))
                except OSError:
                    project = None
            self._projects[cwd] = project
        return self._projects[cwd]

    @cached_property
    def states(self) -> dict[str, PlanState]:
        return load_state(self.hub.root).plans

    def blockers(self, info: PlanInfo) -> Iterable[tuple[str, str, str]]:
        plan = self.states.get(info.id)
        if info.status != "active" or plan is None:
            return
        tasks = info.tasks if info.approved_tasks is None else info.approved_tasks
        for task_id, title in tasks.items():
            state = plan.tasks.get(task_id)
            if state and state.status == "blocked":
                yield task_id, title, state.reason or "Blocked"

    def entry(self, pane: Pane, record: dict[str, Any] | None) -> dict[str, Any]:
        """One pane joined with its record, or with a guess when no plan is linked."""
        record = resolve_link(dict(record)) if record else None
        project = (
            (record or {}).get("project")
            or self.project_for(pane.cwd)
            or self.project_for(str((record or {}).get("cwd") or ""))
        )
        agent_status, status_updated_at, status_verified = pane_status(pane, self.claude_states)
        entry: dict[str, Any] = {
            "pane": pane.pane,
            "target": pane.target,
            "agent": pane.agent,
            "session": (record or {}).get("session") or pane.session,
            "name": pane.name,
            "agent_status": agent_status,
            "status_updated_at": status_updated_at,
            "updated_at": max(
                filter(None, ((record or {}).get("updated_at"), status_updated_at)), default=None
            ),
            "status_verified": status_verified,
            "cwd": pane.cwd,
            "project": project,
            "linked": record is not None,
            "plan": None,
            "task": None,
            "source": None,
            "guess": False,
            "pages": (record or {}).get("pages") or [],
            "artifacts": (record or {}).get("artifacts") or [],
            "urls": (record or {}).get("urls") or [],
            "files": (record or {}).get("files") or [],
            "jira": (record or {}).get("jira") or [],
            "cancelled_plan": None,
        }
        linked = self.plans.get(str((record or {}).get("plan") or ""))
        if record and record.get("plan") and not (linked and linked.status == "cancelled"):
            entry.update(plan=record["plan"], task=record.get("task"), source=record["source"])
        else:  # no plan, or a cancelled one: the pages, Artifacts and Jira keys stay
            if record and record.get("plan"):
                entry["cancelled_plan"] = record["plan"]
            guessed = guess_from_title(pane.name, self.plans)
            source = "title"
            if guessed is None:
                guessed, source = guess_from_project(project, self.plans), "cwd"
            if guessed:
                entry.update(plan=guessed, source=source, guess=True)
        info = self.plans.get(entry["plan"] or "")
        entry["plan_title"] = info.title if info else None
        entry["plan_status"] = info.status if info else None
        entry["task_title"] = info.tasks.get(entry["task"] or "") if info else None
        entry["label"] = label_for(entry)
        self.pull_paths[pane.pane] = tuple(
            dict.fromkeys(
                cwd for cwd in (pane.cwd, (record or {}).get("cwd")) if isinstance(cwd, str) and cwd
            )
        )
        self.pull_mentions[pane.pane] = pull_requests.mentions(
            (item["url"] for item in entry["urls"]), "saved link"
        )
        return entry

    def plan_entries(self, shown: Iterable[str]) -> list[dict[str, Any]]:
        """One entry per open plan that no pane shows, newest activity first.

        A plan with no activity uses its created time, and one with neither comes last.
        Ties break by plan id. The status does not affect the order.
        """
        shown = set(shown)  # read the iterable once: it can be a generator
        hidden = [
            info
            for info in self.plans.values()
            if info.status in OPEN_STATUSES and info.id not in shown
        ]

        def newest(info: PlanInfo) -> tuple[float, str]:
            moment = local_time(info.last_activity) or local_time(info.created)
            return (-moment.timestamp() if moment else float("inf"), info.id)

        hidden.sort(key=newest)
        return [plan_entry(info) for info in hidden]

    def entries(
        self,
        panes: list[Pane] | None = None,
        records: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        records = list_links() if records is None else records
        if panes is None:
            backfill_markers(records, self.runner)
        panes = agent_panes(list_panes(self.runner) if panes is None else panes)
        return [self.entry(pane, match_record(pane, records)) for pane in panes]

    def enrich(
        self, entries: list[dict[str, Any]], *, cache_docs: bool = False, overview: bool = False
    ) -> list[dict[str, Any]]:
        """Add task state, plan docs and linked todos; read-only, once per plan."""
        from .notes import NotesBridge

        by_plan: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            if plan_id := entry.get("plan"):
                by_plan.setdefault(plan_id, []).append(entry)
        if not by_plan:
            return entries
        bridge = NotesBridge(self.hub)
        try:
            docs = bridge.plan_docs(by_plan, cache=cache_docs)
        except (OSError, ValueError):
            docs = {}
        try:
            todos, _ = bridge.todo_list()
        except (OSError, ValueError):
            todos = None
        first_ready: dict[str, str] = {}
        if any(
            entry.get("kind") == "plan" and entry["plan_status"] == "active" for entry in entries
        ):
            for ready in self.hub.ready_tasks():
                first_ready.setdefault(ready["plan_id"], ready["title"])
        try:
            projects = jira_settings()["projects"]
        except (OSError, ValueError):
            projects = []
        for plan_id, linked_entries in by_plan.items():
            plan_state = self.states.get(plan_id) or PlanState(plan_id)
            info = self.plans.get(plan_id)
            tasks = plan_tasks(info, plan_state) if info else []
            completed = sum(task["status"] == "completed" for task in tasks)
            progress = f"{completed}/{len(tasks)} tasks done"
            plan_docs = [
                {
                    "kind": doc["kind"],
                    "title": doc["title"],
                    "path": doc.get("path"),
                    "vault_path": doc.get("vault_path"),
                    "modified": doc["modified"].isoformat()
                    if isinstance(doc.get("modified"), date)
                    else doc.get("modified"),
                }
                for doc in docs.get(plan_id, [])[:DOC_LIMIT]
            ]
            items = todos.for_plan(plan_id) if todos is not None else []
            linked_todos = todos.for_plan(plan_id, state=None) if todos is not None else []
            evidence = pull_requests.mentions(
                (text for task in plan_state.tasks.values() for text in task.evidence),
                "task evidence",
                self.github_alias,
            )
            todo_refs = pull_requests.mentions(
                (item.text for item in linked_todos),
                "todo",
                self.github_alias,
            )
            plan_keys = jira_cache.extract_keys(
                [info.title, *info.tasks.values(), *info.jira_text] if info else [], projects
            )
            todo_keys = jira_cache.extract_keys([item.text for item in items], projects)
            plan_todos = [
                {"text": item.text, "date": item.date, "line": item.line}
                for item in sorted(items, key=lambda item: item.date or "", reverse=True)[
                    :TODO_LIMIT
                ]
            ]
            for entry in linked_entries:
                task = plan_state.tasks.get(entry.get("task") or "")
                status = task_status(plan_state, entry.get("task")) if task else None
                entry["task_status"] = status
                entry["task_owner"] = task.owner if task and status == "claimed" else None
                task_id = entry.get("task")
                checkpoints = (
                    (key, task_state.checkpoint)
                    for key, task_state in plan_state.tasks.items()
                    if task_state.checkpoint and (task_id is None or key == task_id)
                )
                latest = max(checkpoints, key=lambda item: parse_time(item[1].at), default=None)
                if latest:
                    entry["checkpoint"] = {"task": latest[0], **asdict(latest[1])}
                if entry.get("kind") == "plan" and info is not None:
                    if plan_id in first_ready:
                        entry["next_action"] = first_ready[plan_id]
                    elif blocked := next(self.blockers(info), None):
                        entry["next_action"] = f"{blocked[1]} · {blocked[2]}"
                    elif info.approval_revision is not None:
                        entry["next_action"] = f"Approve revision {info.approval_revision}"
                    else:
                        entry["next_action"] = "No ready task"
                if overview and info is not None:
                    entry.update(
                        tasks=tasks,
                        plan_progress=progress,
                        last_activity=info.last_activity,
                        created=info.created,
                    )
                elif entry.get("kind") == "plan" and info is not None:
                    entry["tasks"] = tasks
                entry["docs"] = plan_docs
                entry["todos"] = plan_todos
                entry["jira"] = plan_jira(entry.get("jira") or [], plan_keys, todo_keys)
                self.pull_mentions.setdefault(entry["pane"], []).extend([*evidence, *todo_refs])
        return entries

    def find(self, query: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The entry for a pane id (%21), a target (0:5 or 0:5.1) or a session id prefix."""
        for entry in entries:
            target = str(entry["target"])
            if query in {entry["pane"], target, target.rsplit(".", 1)[0]}:
                return entry
        found = [
            entry
            for entry in entries
            if query and str(entry.get("session") or "").startswith(query)
        ]
        return found[0] if len(found) == 1 else None


def plan_entry(info: PlanInfo) -> dict[str, Any]:
    """An entry for a plan that no pane shows, in the fields of a pane entry.

    Its `pane` is `plan-<id>`: the row id in the picker and the name of its preview file.
    Pane ids start with %, so the two cannot clash.
    """
    return {
        "kind": "plan",
        "pane": f"plan-{info.id}",
        "target": info.status,
        "agent": "plan",
        "last_activity": info.last_activity,
        "created": info.created,
        "session": None,
        "name": info.title or info.id,
        "cwd": None,
        "project": next(iter(info.projects)) if len(info.projects) == 1 else None,
        "linked": False,
        "plan": info.id,
        "task": None,
        "source": None,
        "guess": False,
        "pages": [],
        "artifacts": [],
        "files": [],
        "jira": [],
        "plan_title": info.title,
        "plan_status": info.status,
        "task_title": None,
        "label": info.id,
    }


def plan_tasks(info: PlanInfo, plan_state: PlanState) -> list[dict[str, Any]]:
    """The tasks of a plan with their hub status and owner; the tasks of a draft are draft."""
    tasks = []
    for task_id, title in info.tasks.items():
        task = plan_state.tasks.get(task_id)
        status = task_status(plan_state, task_id)
        if info.status == "draft" and task is None:
            status = "draft"
        owner = task.owner if task and status == "claimed" else None
        if status == "ready" and any(
            task_status(plan_state, dep) != "completed"
            for dep in info.dependencies.get(task_id, [])
        ):
            status = "waiting"
        tasks.append({"id": task_id, "title": title, "status": status, "owner": owner})
    return tasks


def plan_jira(
    session: list[dict[str, Any]], plan: list[str], todo: list[str]
) -> list[dict[str, Any]]:
    """The session's Jira keys, then the keys named by the plan and its todos; read-only."""
    merged = [dict(item) for item in session if item.get("key")]
    seen = {item["key"] for item in merged}
    for source, keys in (("plan", plan), ("todo", todo)):
        for key in keys:
            if key not in seen:
                seen.add(key)
                merged.append({"key": key, "source": source})
    return merged


# Colors for the picker preview and for `sessions show` on a terminal. The palette is
# Catppuccin Mocha, so the text suits the dark fzf theme; NO_COLOR turns it off.
STYLES = {
    "name": "1;38;2;205;214;244",
    "muted": "38;2;127;132;156",
    "label": "38;2;147;153;178",
    "sub": "38;2;166;173;200",
    "heading": "1;38;2;203;166;247",
    "rule": "38;2;88;91;112",
    "plan": "1;38;2;180;190;254",
    "task": "38;2;148;226;213",
    "key": "1;38;2;137;180;250",
    "kind": "38;2;137;220;235",
    "url": "4;38;2;127;132;156",
    "claude": "38;2;250;179;135",
    "codex": "38;2;166;227;161",
    "green": "38;2;166;227;161",
    "yellow": "38;2;249;226;175",
    "blue": "38;2;137;180;250",
    "red": "38;2;243;139;168",
}
STATUS_STYLES = {
    "green": {"active", "completed", "done", "closed", "resolved", "merged", "approved"},
    "yellow": {"claimed", "in progress", "in review", "review", "in development", "testing"},
    "blue": {"ready", "open", "to do", "todo", "backlog", "new", "selected for development"},
    "red": {"blocked", "failed", "rejected"},
}
RULE_WIDTH = 48
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def color_wanted(stream: Any = None) -> bool:
    """True when the stream is a terminal and NO_COLOR is not set."""
    stream = stream or sys.stdout
    return not os.environ.get("NO_COLOR") and bool(getattr(stream, "isatty", lambda: False)())


def status_style(status: str) -> str:
    word = status.strip().lower()
    return next((style for style, words in STATUS_STYLES.items() if word in words), "muted")


WIKI_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
TODO_WIDTH = 110


def todo_text(text: str, plan: str | None = None, width: int | None = TODO_WIDTH) -> str:
    """A todo line for the preview: link syntax removed, the plan's own link dropped, short.

    With width None the text is not cut.
    """
    text = WIKI_LINK.sub(lambda m: "" if m[1] == plan else (m[2] or m[1]), text)
    text = MARKDOWN_LINK.sub(r"\1", text).replace("()", "")
    text = " ".join(text.split())
    if width is None or len(text) <= width:
        return text
    return text[: width - 1].rstrip() + "\u2026"


def newest_first(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Plan docs sorted by modification date, newest first."""
    return sorted(docs, key=lambda doc: str(doc.get("modified") or ""), reverse=True)


def pages_present(pages: list[dict[str, Any]]) -> list[tuple[dict[str, Any], bool]]:
    """The session pages with a flag that the file exists; missing files come last."""
    flagged = []
    for page in pages:
        try:
            present = Path(str(page.get("path") or "")).is_file()
        except OSError:
            present = False
        flagged.append((page, present))
    return sorted(flagged, key=lambda item: not item[1])  # stable: newest first in each group


def _painter(color: bool) -> Callable[[str, str], str]:
    def paint(style: str, text: str) -> str:
        return f"\x1b[{STYLES[style]}m{text}\x1b[0m" if color and text else text

    return paint


def pane_heading(entry: dict[str, Any], color: bool = False) -> list[str]:
    """The name line and the meta line (agent, target, pane, session) of one pane.

    For a plan without a pane, the meta line is `plan · <status> · <done>/<all> tasks done`.
    """
    paint = _painter(color)
    if entry.get("kind") == "plan":
        status = entry.get("plan_status") or ""
        meta = [paint("plan", "plan"), paint(status_style(status), status)]
        if "plan_progress" not in entry:
            tasks = entry.get("tasks") or []
            done = sum(task["status"] == "completed" for task in tasks)
            meta.append(paint("muted", f"{done}/{len(tasks)} tasks done"))
        return [paint("name", entry["name"]), paint("muted", " · ").join(meta)]
    meta = [paint(entry["agent"] if entry["agent"] in STYLES else "muted", entry["agent"])]
    if status := entry.get("agent_status"):
        meta.append(
            paint(
                "yellow" if status == "Action Required" else "muted",
                status if entry.get("status_verified", True) else f"{status} (unverified)",
            )
        )
    meta += [paint("muted", part) for part in (entry["target"], entry["pane"])]
    if entry.get("session"):
        meta.append(paint("muted", str(entry["session"])[:8]))
    else:
        meta.append(paint("yellow", "no session id"))
    return [paint("name", entry["name"]), paint("muted", " · ").join(meta)]


@dataclass(frozen=True)
class DetailItem:
    """What one row of the details opens (enter) and copies (y).

    `kind` is pane (jump), note (the vault plan note), jira, path, url or none.
    `full` holds the lines for the Selected block on the left.
    """

    kind: str
    target: str
    copy: str
    full: tuple[str, ...]
    section: str = "overview"


Row = tuple[str, DetailItem | None]


def detail_rows(
    entry: dict[str, Any],
    jira: dict[str, dict[str, Any]] | None = None,
    color: bool = False,
    site: str | None = None,
    *,
    pr_mentions: Iterable[pull_requests.Mention] = (),
    pr_result: pull_requests.Result | None = None,
    tasks_folded: bool = False,
    done_expanded: bool = True,
) -> list[Row]:
    """The lines of one pane below its name and meta lines, for the preview and the details.

    A line that opens something carries its DetailItem. Headings, blank lines and the
    title and source lines carry None, so that the cursor in the details skips them.
    With color, the text is the same, with ANSI colors and a rule after each heading.
    """
    jira = jira or {}
    paint = _painter(color)

    def label(name: str) -> str:
        return paint("label", f"{name:<9}")

    def heading(title: str) -> list[Row]:
        rule = " " + "─" * max(RULE_WIDTH - len(title) - 1, 3) if color else ""
        return [("", None), (paint("heading", title) + paint("rule", rule), None)]

    def state(text: str, style: str | None = None) -> str:
        return paint(style or status_style(text), f"[{text}]")

    def hint(text: str) -> str:
        return paint("muted", text)

    rows: list[Row] = []
    if next_action := entry.get("next_action"):
        rows.append((label("next") + collapse(next_action), None))
    if checkpoint := entry.get("checkpoint"):
        moment = local_time(checkpoint["at"])
        when = moment.strftime("%Y-%m-%d %H:%M") if moment else checkpoint["at"]
        rows.append((label("last work") + f" {when} · {checkpoint['task']}", None))
        if checkpoint["summary"]:
            rows.append((" " * 9 + collapse(checkpoint["summary"]), None))
        for evidence in checkpoint["evidence"]:
            path = Path(evidence)
            kind = "none"
            try:
                url = urlsplit(evidence)
                if url.scheme in {"http", "https"} and url.hostname:
                    kind = "url"
                elif path.is_absolute() and path.exists():
                    kind = "path"
            except (OSError, ValueError):
                pass
            line = label("evidence") + collapse(evidence)
            rows.append((line, DetailItem(kind, evidence, evidence, (line,))))
    plan = entry.get("plan")
    cancelled = entry.get("cancelled_plan")  # the pages and Artifacts below came from it
    note_hint = hint("enter opens the plan note in the vault; y copies the id")
    if plan:
        line = label("plan") + paint("plan", plan)
        if entry.get("plan_status"):
            line += "  " + state(entry["plan_status"])
        progress = entry.get("plan_progress")
        if progress:
            line += "  " + hint(progress)
        when = []
        if progress or entry.get("kind") == "plan":
            active, made = local_time(entry.get("last_activity")), local_time(entry.get("created"))
            when = [f"Last activity: {active:%Y-%m-%d %H:%M}"] if active else []
            when += [f"Created: {made:%Y-%m-%d}"] if made else []
            if when and not progress:
                line += "  " + hint("  ".join(when))
        if entry.get("guess"):
            line += "  " + paint("yellow", f"(guess from {entry['source']})")
        title = entry.get("plan_title") or ""
        full = [line, *([label("title") + title] if title else [])]
        if progress and when:
            full.extend(hint(text) for text in when)
        shown_source = entry.get("source") and not entry.get("guess")
        full += [label("source") + entry["source"]] if shown_source else []
        rows.append((line, DetailItem("note", plan, plan, (*full, "", note_hint))))
        if title:
            rows.append((" " * 9 + paint("sub", title), None))
        if entry.get("park_reason"):
            rows.append((label("reason") + entry["park_reason"], None))
        if progress and when:
            rows.extend((" " * 9 + hint(text), None) for text in when)
        if entry.get("task") and not any(
            task["id"] == entry["task"] for task in entry.get("tasks") or []
        ):
            line = label("task") + paint("task", entry["task"])
            status = entry.get("task_status") or ""
            owner = f" by {entry['task_owner']}" if entry.get("task_owner") else ""
            if status or owner:
                line += "  " + state((status + owner).strip(), status_style(status))
            title = entry.get("task_title") or ""
            full = [line, *([label("title") + title] if title else [])]
            task = f"{plan}/{entry['task']}"
            rows.append((line, DetailItem("note", plan, task, (*full, "", note_hint))))
            if title:
                rows.append((" " * 9 + paint("sub", title), None))
        if shown_source:
            rows.append((label("source") + paint("muted", entry["source"]), None))
        if cancelled:
            rows.append((" " * 9 + paint("muted", f"{cancelled} was cancelled"), None))
    else:
        none = (
            f"(none; {cancelled} was cancelled; link a plan with L)"
            if cancelled
            else "(none; link one with L or `agops sessions link <plan>`)"
        )
        rows.append((label("plan") + paint("muted", none), None))
    if entry.get("kind") != "plan":
        agent = paint(entry["agent"] if entry["agent"] in STYLES else "muted", entry["agent"])
        project = "  " + paint("muted", f"({entry['project']})") if entry.get("project") else ""
        cwd = label("cwd") + _home(entry["cwd"]) + project
        full = [
            label("pane") + f"{entry['target']}  {paint('muted', entry['pane'])}",
            label("agent") + agent,
            cwd,
            "",
            hint("enter jumps to this pane and closes the popup; y copies the folder"),
        ]
        rows.append((cwd, DetailItem("pane", entry["pane"], entry["cwd"], tuple(full), "session")))
    if entry.get("jira"):
        rows += heading("Jira")
    for item in entry.get("jira") or []:
        key = item["key"]
        cached = jira.get(key) or {}
        problem = cached.get("hint") or ""
        status_text = cached.get("status") or ""
        status = paint(status_style(status_text), status_text) if status_text else ""
        note = paint("muted" if problem == "refreshing" else "red", problem)
        parts = (status, cached.get("summary") or "", note)
        origin = item.get("source") or "-"
        line = (
            "  "
            + paint("key", key)
            + " " * max(14 - len(key), 1)
            + "  ".join(part for part in parts if part)
            + ("  " + paint("muted", f"({origin})") if origin in {"plan", "todo"} else "")
        )
        url = jira_cache.browse_url(key, site) if site else None
        full = [label("key") + paint("key", key)]
        full += [label("status") + status] if status_text else []
        full += [label("summary") + cached["summary"]] if cached.get("summary") else []
        full += [label("assignee") + cached["assignee"]] if cached.get("assignee") else []
        full += [label("source") + origin]
        full += [label("url") + paint("url", url)] if url else []
        full += [label("note") + note] if problem else []
        full += ["", hint("enter opens the issue; y copies the key")]
        rows.append((line, DetailItem("jira", key, key, tuple(full), section="jira")))
    tasks = entry.get("tasks") or []
    if tasks:
        rows += heading(f"Tasks ({len(tasks)} hidden)" if tasks_folded else "Tasks")
    unfinished = [task for task in tasks if task["status"] != "completed"]
    done = [task for task in tasks if task["status"] == "completed"]
    for task in () if tasks_folded else unfinished + done:
        if done and task is done[0]:
            rows += heading(f"Done ({len(done)}) · T {'hide' if done_expanded else 'show'}")
        if task["status"] == "completed" and not done_expanded:
            continue
        status = task["status"]
        status = {"claimed": "working", "completed": "done"}.get(status, status)
        owner = f" by {task['owner']}" if task.get("owner") else ""
        current = task["id"] == entry.get("task")
        marker = "  " + paint("yellow", "[current]") if current else ""
        line = (
            f"  {paint(status_style(status), f'{status:<9}')} "
            f"{paint('task', task['id'])}{marker}  {task['title']}"
        )
        full = [label("task") + paint("task", task["id"]), label("title") + task["title"]]
        full += [label("status") + state(status + owner, status_style(status))]
        if current:
            full += [label("session") + "Current task"]
        full += ["", note_hint]
        copy = f"{plan}/{task['id']}"
        rows.append((line, DetailItem("note", str(plan), copy, tuple(full), section="tasks")))
    pulls = pull_requests.visible_pulls(pr_mentions, pr_result or pull_requests.Result({}))
    if pulls or (pr_result and pr_result.unavailable):
        rows += heading("Pull requests")
    for ref, info, sources in pulls:
        status = info.state if info else ""
        status_color = {"draft": "muted", "merged": "plan", "closed": "red"}.get(status, "green")
        shown_status = state(status, status_color) if status else ""
        title = info.title if info else ""
        name = paint("key", ref.label)
        line = "  " + "  ".join(part for part in (name, shown_status, title) if part)
        full = [label("PR") + name]
        full += [label("status") + shown_status] if shown_status else []
        full += [label("title") + title] if title else []
        full += [label("source") + ", ".join(sources), label("url") + paint("url", ref.url)]
        full += ["", hint("enter opens the pull request; y copies the URL")]
        rows.append((line, DetailItem("url", ref.url, ref.url, tuple(full), section="pulls")))
    if pr_result and pr_result.unavailable:
        rows.append(("  " + hint("Some GitHub lookups were unavailable"), None))
    if entry.get("pages"):
        rows += heading("Pages (this session" + ("; plan cancelled)" if cancelled else ")"))
    for page, present in pages_present(entry.get("pages") or []):
        title = page.get("title") or Path(page["path"]).name
        added = str(page.get("at") or "")
        full = [label("page") + title, label("path") + _home(page["path"])]
        full += [label("added") + added] if added else []
        full += [label("note") + paint("red", "the file is missing")] if not present else []
        full += ["", hint("enter opens the page; y copies the path")]
        shown = title if present else paint("muted", f"{title} (missing)")
        line = f"  {paint('muted', added[:10])}  {shown}"
        rows.append((line, DetailItem("path", page["path"], page["path"], tuple(full), "pages")))
    pr_urls = {ref.url for ref, _, _ in pulls}
    saved_links = [item for item in entry.get("urls") or [] if item["url"].lower() not in pr_urls]
    if saved_links:
        rows += heading("Saved links")
    for item in saved_links:
        url = item["url"]
        line = "  " + paint("url", url)
        full = (label("url") + paint("url", url), "", hint("enter opens the link; y copies it"))
        rows.append((line, DetailItem("url", url, url, full, section="links")))
    if entry.get("artifacts"):
        rows += heading("Artifacts" + (" (plan cancelled)" if cancelled else ""))
    for artifact in entry.get("artifacts") or []:
        title = artifact.get("title") or ""
        url = artifact["url"]
        full = [label("artifact") + (title or "-"), label("url") + paint("url", url)]
        full += ["", hint("enter opens the Artifact; y copies the URL")]
        line = "  " + "  ".join(part for part in (title, paint("url", url)) if part)
        rows.append((line, DetailItem("url", url, url, tuple(full), section="artifacts")))
    if entry.get("files"):
        rows += heading("Files (this session)")
    for file, present in pages_present(entry.get("files") or []):
        title = file.get("title") or Path(file["path"]).name
        added = str(file.get("at") or "")
        full = [label("file") + title, label("path") + _home(file["path"])]
        full += [label("added") + added] if added else []
        full += [label("note") + paint("red", "the file is missing")] if not present else []
        full += ["", hint("enter opens the file; y copies the path")]
        shown = title if present else paint("muted", f"{title} (missing)")
        line = f"  {paint('muted', added[:10])}  {shown}"
        rows.append((line, DetailItem("path", file["path"], file["path"], tuple(full), "files")))
    if entry.get("docs"):
        rows += heading("Plan docs")
    for doc in newest_first(entry.get("docs") or []):
        path = doc.get("path") or doc.get("vault_path") or ""
        modified = str(doc.get("modified") or "")
        full = [label(doc["kind"]) + doc["title"]]
        full += [label("path") + _home(path)] if path else []
        if doc.get("vault_path") and doc["vault_path"] != path:
            full.append(label("vault") + _home(doc["vault_path"]))
        full += [label("modified") + modified] if modified else []
        full += ["", hint("enter opens the file; y copies the path")]
        line = (
            f"  {paint('muted', f'{modified:<10}')}  "
            f"{paint('kind', f'{doc["kind"]:<7}')} {doc['title']}"
        )
        rows.append((line, DetailItem("path" if path else "none", path, path, tuple(full), "docs")))
    if entry.get("todos"):
        rows += heading("Todos")
    for todo in entry.get("todos") or []:
        day = str(todo.get("date") or "")
        whole = todo_text(todo["text"], plan, width=None)
        full = [whole, ""]
        full += [label("date") + day] if day else []
        full += [label("line") + str(todo["line"])] if todo.get("line") else []
        full += ["", hint("enter opens the plan note; y copies the text")]
        line = f"  {paint('muted', f'{day:<10}')}  {todo_text(todo['text'], plan)}"
        item = DetailItem("note" if plan else "none", plan or "", whole, tuple(full), "todos")
        rows.append((line, item))
    return rows


def render(
    entry: dict[str, Any],
    jira: dict[str, dict[str, Any]] | None = None,
    color: bool = False,
    *,
    pr_mentions: Iterable[pull_requests.Mention] = (),
) -> str:
    """The details of one pane, for `sessions show` and the picker preview."""
    rows = detail_rows(entry, jira, color, pr_mentions=pr_mentions)
    return "\n".join([*pane_heading(entry, color), "", *(line for line, _ in rows)]) + "\n"


def detail_lines(rows: list[Row]) -> list[str]:
    """One fzf line per row of the details: an id, a tab, then the line of `render`.

    The id of a row that opens something is its item number. The id of another row is
    `s:<down>:<up>`: the moves from it to the nearest row below or above that opens
    something, so that j and k skip it (see `skip_script`).
    """
    stops = [index for index, (_, item) in enumerate(rows) if item is not None]
    lines = []
    for index, (text, item) in enumerate(rows):
        if item is not None:
            field = str(stops.index(index))
        else:
            below = next((stop - index for stop in stops if stop > index), None)
            above = next((index - stop for stop in reversed(stops) if stop < index), None)
            down = ["down"] * below if below else ["up"] * (above or 0)
            up = ["up"] * above if above else ["down"] * (below or 0)
            field = f"s:{'+'.join(down)}:{'+'.join(up)}"
        lines.append(f"{field}\t{text}")
    return lines


def skip_script(direction: str) -> str:
    """The fzf transform that moves on from a row that opens nothing, after a move.

    It reads the moves from the row id (see `detail_lines`). While a filter is on, the
    rows are a subset and the moves do not apply, so it does nothing.
    """
    moves = "${x%%:*}" if direction == "down" else "${x#*:}"
    return (
        'x={1}; case "$x" in s:*) if [ "$FZF_MATCH_COUNT" = "$FZF_TOTAL_COUNT" ]; then '
        f'x=${{x#s:}}; printf "%s\\n" "{moves}"; fi;; esac'
    )


def cut(text: str, width: int) -> str:
    """The text, cut to `width` characters with an ellipsis."""
    return text if len(text) <= width else text[: max(width - 1, 0)].rstrip() + "…"


CURSOR_BAR = "▌"
CURSOR_BAR_STYLE = "38;2;245;224;220"
CURSOR_BACKGROUND = "48;2;49;50;68"


def session_block(
    entries: list[dict[str, Any]], current: str, width: int, color: bool = False
) -> list[str]:
    """The session list for the left side of the details, in the columns of the main list.

    The current pane has the cursor bar (and with color the cursor background). Each line
    is cut to `width`, so that the list does not wrap.
    """
    paint = _painter(color)
    if not entries:
        return []
    target_width = max(len(entry["target"]) for entry in entries)
    agent_width = max(len(entry["agent"]) for entry in entries)
    names = [" ".join(entry["name"].split())[:44] for entry in entries]
    labels = [entry.get("label") or "-" for entry in entries]
    room = max(width - (2 + target_width + 2 + agent_width + 2), 4)
    name_width = min(max(len(name) for name in names), max(room - 2 - max(map(len, labels)), 16))
    name_width = min(name_width, room)
    label_room = room - name_width - 2
    lines = []
    for entry, name, label in zip(entries, names, labels, strict=True):
        here = entry["pane"] == current
        name = f"{cut(name, name_width):<{name_width}}"
        label = cut(label, label_room) if label_room >= 4 else ""
        if entry.get("label") and label:
            label = paint("yellow" if entry.get("guess") else "plan", label)
        agent_style = entry["agent"] if entry["agent"] in STYLES else "muted"
        line = (
            f"{paint('muted', f'{entry["target"]:<{target_width}}')}  "
            f"{paint(agent_style, f'{entry["agent"]:<{agent_width}}')}  "
            + (paint("name", name) if here else name)
            + (f"  {label}" if label else "")
        )
        if here and color:
            bar = f"\x1b[{CURSOR_BAR_STYLE}m{CURSOR_BAR}\x1b[0m "
            line = bar + line
            fill = " " * max(width - len(ANSI.sub("", line)), 0)
            line = line.replace("\x1b[0m", f"\x1b[0;{CURSOR_BACKGROUND}m")
            line = f"\x1b[{CURSOR_BACKGROUND}m{line}{fill}\x1b[0m"
        else:
            line = (f"{CURSOR_BAR} " if here else "  ") + line
        lines.append(line if here and color else line.rstrip())
    return lines


def detail_preview(item: DetailItem, sessions: list[str], width: int, color: bool = False) -> str:
    """The left side of the details: the session list, then the full text of one row."""
    paint = _painter(color)
    title = "Selected"
    rule = " " + "─" * max(min(RULE_WIDTH, width) - len(title) - 1, 3) if color else ""
    lines = [*sessions, "", paint("heading", title) + paint("rule", rule), *item.full]
    return "\n".join(lines) + "\n"


def preview_width() -> int:
    """The width of the details' left side: 40% of the terminal, less the border."""
    return max(int(shutil.get_terminal_size((100, 30)).columns * 0.4) - 3, 20)


def render_table(entries: list[dict[str, Any]]) -> str:
    """One line per agent pane for `sessions list`."""
    if not entries:
        return "No Claude Code or Codex panes found in tmux.\n"
    rows = []
    for entry in entries:
        link = entry["label"] or "-"
        if entry.get("source") and not entry.get("guess"):
            link += f"  ({entry['source']})"
        rows.append((entry["target"], entry["agent"], entry["name"][:40], link))
    widths = [max(len(row[index]) for row in rows) for index in range(3)]
    return "".join(
        f"{row[0]:<{widths[0]}}  {row[1]:<{widths[1]}}  {row[2]:<{widths[2]}}  {row[3]}\n"
        for row in rows
    )


def set_labels(
    entries: list[dict[str, Any]], runner: Runner | None = None, prune: bool = False
) -> int:
    """Set `@agops_link` on each agent pane; return how many labels changed.

    With `prune`, also remove the label from every pane that is not in `entries`, for
    example a pane where the agent has exited. Pass it only with the full list of panes.
    """
    changed = 0
    current = tmux("list-panes", "-a", "-F", f"#{{pane_id}}\t#{{{LABEL_OPTION}}}", runner=runner)
    known = dict(line.split("\t", 1) for line in (current or "").splitlines() if "\t" in line)
    for entry in entries:
        label = entry.get("label") or ""
        if known.get(entry["pane"], "") == label:
            continue
        if label:
            tmux("set-option", "-p", "-t", entry["pane"], LABEL_OPTION, label, runner=runner)
        else:
            tmux("set-option", "-pu", "-t", entry["pane"], LABEL_OPTION, runner=runner)
        changed += 1
    if prune:
        listed = {entry["pane"] for entry in entries}
        for pane, label in known.items():
            if label and pane not in listed:
                tmux("set-option", "-pu", "-t", pane, LABEL_OPTION, runner=runner)
                changed += 1
    return changed


def backfill_markers(records: list[dict[str, Any]], runner: Runner | None = None) -> int:
    """Set `@agops_link_session` from the open link records; return how many were set.

    Only a pane with no tmux-agent-status option qualifies.

    Claude: a pane with no marker that does not run Codex gets the newest open record that
    names it (same pane id and tmux socket).

    Codex: the hook often cannot name the pane. Codex can run its hooks in a background
    server with the environment of another pane, and its sandbox can block the tmux socket.
    So a pane that runs `codex` gets the newest open Codex record with the same folder, and
    the marker of another Codex session is replaced. Two Codex panes in one folder cannot
    be told apart, so they get no marker here.
    """
    open_records = [record for record in records if not record.get("ended_at")]
    if not open_records:
        return 0
    socket = (tmux("display-message", "-p", "#{socket_path}", runner=runner) or "").strip()
    if not socket:
        return 0
    output = tmux("list-panes", "-a", "-F", MARKER_FORMAT, runner=runner)
    rows = [(line.split("\t") + [""] * 6)[:6] for line in (output or "").splitlines()]

    def newest(found: list[dict[str, Any]]) -> dict[str, Any] | None:
        return max(found, key=lambda record: str(record.get("updated_at") or ""), default=None)

    def folder(path: Any) -> str:
        return os.path.realpath(str(path)) if path else ""

    codex_folders = [folder(row[5]) for row in rows if row[4] == "codex"]
    changed = 0
    for pane, marker, claude_option, codex_option, command, path in rows:
        if claude_option or codex_option:
            continue
        if command == "codex":
            where = folder(path)
            if not where or codex_folders.count(where) > 1:
                continue
            if marker and not marker.startswith("codex:"):
                continue
            record = newest(
                [
                    record
                    for record in open_records
                    if record["agent"] == "codex" and folder(record.get("cwd")) == where
                ]
            )
        elif marker:
            continue
        else:
            record = newest(
                [
                    record
                    for record in open_records
                    if record["agent"] == "claude"
                    and isinstance(record.get("tmux"), dict)
                    and record["tmux"].get("pane") == pane
                    and record["tmux"].get("socket") == socket
                ]
            )
        if record is None:
            continue
        value = f"{record['agent']}:{record['session']}"
        if marker != value and (
            tmux("set-option", "-p", "-t", pane, LINK_SESSION_OPTION, value, runner=runner)
            is not None
        ):
            changed += 1
    return changed


def own_pane(runner: Runner | None = None) -> Pane | None:
    """The agent pane this command runs in, from TMUX_PANE."""
    pane_id = os.environ.get("TMUX_PANE")
    if not pane_id:
        return None
    output = tmux("display-message", "-p", "-t", pane_id, PANE_FORMAT, runner=runner)
    panes = parse_panes(output or "")
    return panes[0] if panes and panes[0].agent else None


def current_pane(runner: Runner | None = None, query: str | None = None) -> str | None:
    """The pane id for the first cursor row of the picker.

    `query` (a pane id or target) wins. Else tmux names the pane: in a popup tmux sets no
    TMUX_PANE, and display-message with no target gives the active pane of the client,
    which is the pane under the popup. In a pane, tmux reads TMUX_PANE itself.
    """
    if query:
        pane = find_pane(query, list_panes(runner))
        return pane.pane if pane else None
    output = (tmux("display-message", "-p", "#{pane_id}", runner=runner) or "").strip()
    return output if PANE_ID.match(output) else None


def link_session(
    hub: Hub,
    plan: str | None,
    task: str | None = None,
    jira: list[str] | None = None,
    clear: bool = False,
    pane: Pane | None = None,
    agent: str | None = None,
    session: str | None = None,
    *,
    url: str | None = None,
) -> dict[str, Any]:
    """Set, change or clear the manual link of one agent session and return its record.

    The session is the explicit `agent` and `session`, else the agent session of `pane`.
    A manual link wins over claims and pages; `clear` removes it, so they apply again.
    """
    if session:
        if agent not in {"claude", "codex"}:
            raise ValueError("--session needs --agent claude or codex")
    elif pane is not None and pane.agent and pane.session:
        agent, session = pane.agent, pane.session
    elif pane is not None and pane.agent:
        raise ValueError(
            f'This {pane.agent} pane has no session id. For Codex, add "session-id" to '
            "tui.terminal_title in ~/.codex/config.toml, or pass --agent and --session"
        )
    else:
        raise ValueError(
            "No agent session found: run this in a Claude Code or Codex tmux pane, "
            "or pass --pane, or --agent and --session"
        )
    assert agent is not None
    if plan:
        infos = plan_infos(hub)
        if plan not in infos:
            raise ValueError(f"Unknown plan: {plan}")
        if task and task not in infos[plan].tasks:
            raise ValueError(f"Unknown task {task} in plan {plan}")
    elif task:
        raise ValueError("--task needs a plan")
    record = read_link(agent, session)
    if record is None and agent == "codex":
        # The pane shows only a prefix of the Codex session id: reuse the hook's full record.
        record = next(
            (
                found
                for found in list_links()
                if found["agent"] == "codex" and found["session"].startswith(session)
            ),
            None,
        )
    record = record or new_link(agent, session)
    if pane is not None:
        record["cwd"] = record.get("cwd") or pane.cwd
        record["tmux"] = {"pane": pane.pane, "target": pane.target}
    if clear:
        set_link_source(record, "manual", None)
        if jira:
            remove_jira(record, jira)
    if plan:
        set_link_source(record, "manual", plan, task)
    if jira and not clear:
        add_jira(record, jira, "manual")
    if url is not None:
        add_url(record, url)
    write_link(record)
    return record


def done_docs(hub: Hub, plans: dict[str, PlanInfo], state: State) -> list[dict[str, Any]]:
    """The pages and Artifacts of done plans and tasks, newest first.

    A doc is done when its plan is completed or cancelled, or its task is completed. Pages
    come from the pages folder, Artifacts from the index the hook writes and from completed
    tasks' evidence; an index row wins over an evidence row for the same Artifact.
    """
    from .notes import NotesBridge

    rows = [dict(row, kind="page", url=None) for row in NotesBridge(hub).page_index(set(plans))]
    artifacts = read_artifacts()
    ids = {artifact_id(row["url"]) for row in artifacts}
    rows.extend(dict(row, kind="artifact", vault_path=None) for row in artifacts)
    for plan_id, plan_state in state.plans.items():
        info = plans.get(plan_id)
        if not info:
            continue
        for task_id, task in plan_state.tasks.items():
            if task_status(plan_state, task_id) != "completed":
                continue
            for evidence in task.evidence:
                for match in ARTIFACT_URL.finditer(evidence):
                    url = match.group()
                    key = artifact_id(url)
                    if key in ids:
                        continue
                    ids.add(key)
                    rows.append(
                        {
                            "kind": "artifact",
                            "url": url,
                            "path": None,
                            "vault_path": None,
                            "plan": plan_id,
                            "task": task_id,
                            "title": info.tasks.get(task_id, task_id),
                            "source": "evidence",
                            "at": plan_state.completed_at or plan_state.last_event_at,
                        }
                    )
    result = []
    for row in rows:
        plan_id = row.get("plan")
        info = plans.get(plan_id)
        if not info:
            continue
        task = row.get("task")
        status = task_status(state.plans.get(plan_id), task) if task else None
        if info.status not in {"completed", "cancelled"} and status != "completed":
            continue
        at = row.get("at") or ""
        moment = local_time(at)
        result.append(
            {
                "kind": row["kind"],
                "title": row.get("title") or row.get("url") or "",
                "path": row.get("path"),
                "url": row.get("url"),
                "vault_path": row.get("vault_path"),
                "plan": plan_id,
                "plan_title": info.title,
                "plan_status": info.status,
                "task": task,
                "task_title": info.tasks.get(task) if task else None,
                "task_status": status,
                "date": moment.strftime("%Y-%m-%d") if moment else "-",
                "at": at,
                "source": row.get("source"),
                "cancelled": info.status == "cancelled",
            }
        )
    result.sort(key=lambda row: (row["plan"], row["title"]))
    result.sort(key=lambda row: row["at"], reverse=True)
    return result


def render_docs_table(docs: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"{d['date']}  {d['kind']}  {d['plan']}"
        + (f"/{d['task']}" if d["task"] else "")
        + f"  {d['title']}"
        for d in docs
    )


DOC_LABEL_WIDTH = 44  # the plan/task column of the docs list, cut with an ellipsis


def docs_lines(docs: list[dict[str, Any]], color: bool = False) -> list[str]:
    """One fzf line per doc: its index, a tab, then date, kind, plan/task and title.

    The plan/task column is padded to the widest label (at most DOC_LABEL_WIDTH), so the
    titles line up. Tabs, newlines and ANSI codes in a title become single spaces.
    """
    paint = _painter(color)
    labels = [doc["plan"] + (f"/{doc['task']}" if doc.get("task") else "") for doc in docs]
    width = min(max(map(len, labels), default=0), DOC_LABEL_WIDTH)
    lines = []
    for index, (doc, label) in enumerate(zip(docs, labels, strict=True)):
        title = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", " ", doc["title"])
        title = " ".join(title.split())
        cell = f"{cut(label, width):<{width}}"
        style = "red" if doc.get("cancelled") else "green"
        lines.append(
            f"{index}\t{paint('muted', doc['date'])}  {paint('kind', f'{doc["kind"]:<8}')} "
            f"{paint(style, cell)}  {title}"
        )
    return lines


def doc_preview(doc: dict[str, Any], docs: list[dict[str, Any]], color: bool = False) -> str:
    """The preview of one doc: plan, task, where it is, and up to 5 other docs of its plan."""
    paint = _painter(color)

    def label(name: str) -> str:
        return paint("label", f"{name:<9}")

    def state(text: str | None) -> str:
        return paint(status_style(text or ""), f"[{text}]") if text else ""

    lines = [label("plan") + paint("plan", doc["plan"]) + "  " + state(doc["plan_status"])]
    lines += [" " * 9 + paint("sub", doc["plan_title"])] if doc.get("plan_title") else []
    if doc.get("task"):
        lines.append(label("task") + paint("task", doc["task"]) + "  " + state(doc["task_status"]))
        lines += [" " * 9 + paint("sub", doc["task_title"])] if doc.get("task_title") else []
    lines.append(label("kind") + paint("kind", doc["kind"]))
    if doc.get("url"):
        lines.append(label("url") + paint("url", doc["url"]))
    if doc.get("path"):
        lines.append(label("path") + _home(doc["path"]))
    if doc.get("vault_path"):
        lines.append(label("vault") + _home(doc["vault_path"]))
    lines.append(label("date") + doc["date"] + paint("muted", f"  ({doc.get('source') or '-'})"))
    others = [row for row in docs if row is not doc and row["plan"] == doc["plan"]][:5]
    if others:
        rule = " " + "─" * max(RULE_WIDTH - len(doc["plan"]) - 15, 3) if color else ""
        lines += ["", paint("heading", f"Other docs of {doc['plan']}") + paint("rule", rule)]
        lines += [f"  {paint('muted', f'{row["kind"]:<8}')} {row['title']}" for row in others]
    return "\n".join(lines) + "\n"


# Picker

# The lists open in normal mode, as in vim: j and k move, letters run actions, and / or i
# shows the input for a search. esc goes back to normal mode, then clears the filter,
# then closes the list. ctrl-j, ctrl-k and the arrow keys move in both modes.
# l or o moves into the details, and h or esc
# comes back. L links a plan, a task, Jira keys or a URL. tab marks rows; D cancels the plans
# of the marked rows, or of the row under the cursor when no row has a mark.
PICK_ACTIONS = {
    "l": "details", "o": "details", "J": "open-link", "n": "note", "L": "link", "r": "refresh",
    "a": "attention", "D": "cancel", "d": "docs",
}  # fmt: skip
PICK_HELP = (
    (("j/k", "move"), ("enter", "jump"), ("l", "details"), ("/", "search"),
     ("esc", "back"), ("q", "quit")),
    (("tab", "mark"), ("J", "open link"), ("n", "note"), ("L", "link"), ("D", "cancel plan(s)"),
     ("r", "refresh"), ("d", "docs")),
)  # fmt: skip
DOCS_ACTIONS = {"l": "open", "o": "open", "y": "copy", "n": "note", "c": "cancelled", "h": "back"}
DOCS_HELP = (
    (
        ("j/k", "move"),
        ("enter/l/o", "open"),
        ("y", "copy"),
        ("n", "note"),
        ("tab", "mark"),
        ("h/esc", "back"),
        ("q", "quit"),
    ),
)
CONFIRM_HELP = ((("j", "down to cancel"), ("enter", "choose"), ("esc/q", "keep")),)
CANCEL_REASON = "Cancelled in the sessions popup"
CANCEL_LIST_CAP = 12  # plans named in the confirm list before "and N more"
NOTIFY_MS = 3000  # how long a message stays in the tmux status line
PLAN_GROUP = "Plans without a live pane"
PICK_FIELDS = ("--delimiter", "\t", "--with-nth", "2..", "--no-sort")
DETAIL_ACTIONS = {"o": "open", "y": "copy", "h": "back"}
SELECTED_BACKGROUND = "#45475a"  # the marked rows in the details (tab)
DETAILS_HELP = (
    (("j/k", "move"), ("enter/o", "open"), ("y", "copy"), ("tab", "mark"), ("h", "back"),
     ("/", "search"), ("q", "quit")),
)  # fmt: skip
CHOOSE_HELP = (
    (("j/k", "move"), ("enter", "open"), ("tab", "mark"), ("/", "search"), ("esc", "back")),
)  # fmt: skip
CLEAR_CHOICE = "(clear)"
PANE_ID = re.compile(r"^%\d+$")
FZF_MISSING = 127


def fzf(
    lines: list[str], options: list[str], runner: Runner | None = None
) -> tuple[int, list[str]]:
    """Run fzf on the lines; return its exit code and its output lines (127: no fzf).

    fzf draws on /dev/tty, so only stdout is captured.
    """
    try:
        done = (runner or FZF_RUNNER)(
            ["fzf", *options],
            input="".join(line + "\n" for line in lines),
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError:
        return FZF_MISSING, []
    return done.returncode, (done.stdout or "").splitlines()


def key_help(rows: Iterable[Iterable[tuple[str, str]]]) -> str:
    """The key hints for the fzf footer, one line per row: each key in color, then its use."""
    key, text = STYLES["heading"], STYLES["muted"]
    return "\n".join(
        "  ".join(f"\x1b[{key}m{k}\x1b[0m \x1b[{text}m{v}\x1b[0m" for k, v in row) for row in rows
    )


def vim_options(
    actions: dict[str, str],
    scroll: str,
    help_text: str,
    quit: str | None = None,
    skip: bool = False,
    marks_for: str | None = None,
) -> list[str]:
    """fzf options for a list that opens in normal mode; see PICK_ACTIONS.

    Each action key prints its name and accepts, so the first output line names the action
    (empty for enter). `scroll` is "preview" or "list": what ctrl-d and ctrl-u move. q
    aborts, or with `quit` prints that name and accepts, so that esc and q can differ.
    With `skip`, the moves go on past the rows that open nothing (see `detail_lines`).
    With `marks_for` (a list run with --multi), fzf prints the marked rows instead of the
    row under the cursor when any row has a mark. So enter and every action key except
    `marks_for` clear the marks first and keep acting on the row under the cursor.
    """
    letters = ",".join(["j", "k", "g", "G", "q", "/", "i", *actions])
    half = "preview-half-page" if scroll == "preview" else "half-page"
    # A search starts empty: fzf ignores clear-query while the input is hidden, so the
    # query of a cleared filter is still there.
    search = f"show-input+clear-query+search()+unbind({letters})+change-header()"
    normal = f"hide-input+rebind({letters})"
    # search -> normal (keep the filter) -> clear the filter -> close. A filter is on
    # while fewer rows match than the list has; search() with no text shows them all.
    escape = (
        f'if [ "$FZF_INPUT_STATE" != hidden ] && [ -n "$FZF_QUERY" ]; then '
        f'printf "%s\\n" "{normal}+change-header:filter: $FZF_QUERY  (esc clears)"; '
        f'elif [ "$FZF_INPUT_STATE" != hidden ]; then printf "%s\\n" "{normal}"; '
        'elif [ "$FZF_MATCH_COUNT" != "$FZF_TOTAL_COUNT" ]; then '
        'printf "%s\\n" "search()+change-header()"; '
        'else printf "%s\\n" abort; fi'
    )
    down = f"+transform:{skip_script('down')}" if skip else ""
    up = f"+transform:{skip_script('up')}" if skip else ""
    moves = [
        f"j:down{down}", f"k:up{up}", f"g:first{down}", f"G:last{up}",
        f"ctrl-d:{half}-down{down}", f"ctrl-u:{half}-up{up}",
    ]  # fmt: skip
    if skip:  # the arrow keys move in a search too
        moves += [f"down:down{down}", f"up:up{up}"]
    binds = [
        *moves,
        "q:abort" if quit is None else f"q:print({quit})+accept",
        "ctrl-e:preview-down", "ctrl-y:preview-up",
        f"/:{search}", f"i:{search}", f"esc:transform:{escape}",
        *(f"{key}:print({name})+accept" for key, name in actions.items()),
    ]  # fmt: skip
    if actions:
        binds.append("enter:print()+accept")
    options = [
        "--no-input", "--with-shell", "sh -c", "--ansi", "--highlight-line",
        "--footer", help_text,
    ]  # fmt: skip
    if marks_for is not None:
        # The last bind of a key wins in fzf, so these replace the plain ones above.
        binds.append("enter:clear-selection+print()+accept")
        if skip:  # tab marks and moves like j and k, so it does not stop on the group line
            binds += [f"tab:toggle+down{down}", f"btab:toggle+up{up}"]
        binds += [
            f"{key}:clear-selection+print({name})+accept"
            for key, name in actions.items()
            if name != marks_for
        ]
    for bind in binds:  # one option each: a transform takes the rest of its option
        options += ["--bind", bind]
    return options


class Picker:
    """The `sessions pick` popup: an fzf list of the agent panes and its key actions.

    Below the panes, a group lists the open plans that no pane shows.

    Jira status comes from the cache. Stale keys refresh in the background, and r
    refreshes them now.
    """

    def __init__(
        self,
        hub: Hub,
        runner: Runner | None = None,
        fzf_runner: Runner | None = None,
        open_runner: Runner | None = None,
        copy_runner: Runner | None = None,
        pane: str | None = None,
    ) -> None:
        self.hub = hub
        self.pane_query = pane
        self.runner = runner
        self.fzf_runner = fzf_runner
        self.open_runner = open_runner
        self.copy_runner = copy_runner
        self.view = SessionView(hub, runner)
        self.panes: dict[str, Pane] = {}
        self.entries: list[dict[str, Any]] = []  # the agent panes
        self.plan_rows: list[dict[str, Any]] = []  # the open plans that no pane shows
        self.action_rows: list[dict[str, Any]] = []
        # The list in fzf order: the panes, then None for the group line, then the plans.
        self.rows: list[dict[str, Any] | None] = []
        self.jira: dict[str, dict[str, Any]] = {}
        self.preview_dir: Path | None = None
        self.status: str | None = None  # the last message, for the header of the next list
        self.attention: list[tuple[str, dict[str, Any]]] = []
        self._jira_settings: dict[str, Any] | None = None
        self._docs: list[dict[str, Any]] | None = None
        self.show_cancelled = False

    @property
    def jira_settings(self) -> dict[str, Any]:
        if self._jira_settings is None:
            try:
                self._jira_settings = jira_settings()
            except (OSError, ValueError):
                self._jira_settings = {"site": None, "projects": []}
        return self._jira_settings

    def load(self, refresh: str = "background", *, previews: bool = True) -> None:
        """Read the panes, links, hub and caches, then prepare the requested previews."""
        self.view = SessionView(self.hub, self.runner)  # a cancel changes the plans
        records = list_links()
        # A Codex pane often has no marker until this sets one; without it the pane is hidden.
        backfill_markers(records, self.runner)
        panes = [pane for pane in agent_panes(list_panes(self.runner)) if PANE_ID.match(pane.pane)]
        self.panes = {pane.pane: pane for pane in panes}
        from .picker_data import action_entries, finish_actions, picker_entries

        entries = picker_entries(self.view, panes, records)
        plans = self.view.plan_entries(entry["plan"] for entry in entries if entry["plan"])
        actions = action_entries(self.view)
        self.view.enrich([*entries, *plans, *actions], cache_docs=True, overview=True)
        finish_actions(actions)
        self.action_rows = actions
        self.entries, self.plan_rows = entries, plans
        self.rows = [*entries, *([None, *plans] if plans else [])]
        self.attention = self.attention_items()
        from .picker_data import _signature

        self._local_signature = _signature(self, panes)
        set_labels(self.entries, self.runner, prune=True)
        shown = [row for row in self.rows if row]
        keys = [item["key"] for entry in shown for item in entry.get("jira") or []]
        self.jira = jira_cache.status(keys, refresh) if keys else {}
        if self.preview_dir is None:
            self.preview_dir = Path(tempfile.mkdtemp(prefix="agops-pick-"))
        if previews:
            for entry in shown:
                (self.preview_dir / f"{entry['pane']}.txt").write_text(
                    render(
                        entry,
                        self.jira,
                        color=True,
                        pr_mentions=self.view.pull_mentions.get(entry["pane"], ()),
                    ),
                    encoding="utf-8",
                )

    def cleanup(self) -> None:
        if self.preview_dir is not None:
            shutil.rmtree(self.preview_dir, ignore_errors=True)
            self.preview_dir = None

    def lines(self, color: bool = False) -> list[str]:
        """One fzf line per row: the row id, a tab, then aligned columns.

        A pane row has the pane id. A plan row has `plan-<id>`, with the plan status, `plan`,
        the title and the plan id in the columns. The group line before the plans has the
        id `s:down:up` (`s:down:down` with no pane above it), so that j and k skip it.
        """

        def paint(style: str, text: str) -> str:
            return f"\x1b[{STYLES[style]}m{text}\x1b[0m" if color else text

        shown = [row for row in self.rows if row]
        columns = [
            (
                entry["target"],
                plan_date(entry) if entry.get("kind") == "plan" else entry["agent"],
                collapse(" · ".join(filter(None, (entry.get("agent_status"), entry["name"]))), 44),
                entry["label"] or "-",
            )
            for entry in shown
        ]
        if not columns:
            return []
        widths = [max(len(column[index]) for column in columns) for index in range(3)]
        cells = iter(columns)
        lines = []
        for entry in self.rows:
            if entry is None:
                skip = "s:down:up" if self.entries else "s:down:down"
                lines.append(f"{skip}\t{paint('heading', PLAN_GROUP)}")
                continue
            target, agent, name, label = next(cells)
            agent_style = agent if agent in STYLES else "muted"
            if entry.get("kind") == "plan":
                target_style, agent_style = status_style(target), "plan"
            else:
                target_style = "muted"
            label_style = "yellow" if entry.get("guess") else "plan"
            lines.append(
                f"{entry['pane']}\t{paint(target_style, f'{target:<{widths[0]}}')}  "
                f"{paint(agent_style, f'{agent:<{widths[1]}}')}  {name:<{widths[2]}}  "
                + (paint(label_style, label) if entry["label"] else label)
            )
        return lines

    def notify(self, message: str) -> None:
        """Show a message in the tmux status line and in the header of the next list.

        The popup covers the status line, so the header is the place where the message
        shows for sure.
        """
        self.status = message
        tmux("display-message", "-d", str(NOTIFY_MS), message, runner=self.runner)

    def take_status(self) -> list[str]:
        """fzf options that show the last message above the list, once (see `notify`)."""
        if not self.status:
            return []
        message, self.status = self.status, None
        return ["--header", f"\x1b[{STYLES['yellow']}m{message}\x1b[0m"]

    def open(self, target: str) -> None:
        try:
            done = (self.open_runner or OPEN_RUNNER)(
                [OPENER, target], check=False, capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            done = None
        if done is None or done.returncode != 0:
            self.notify(f"Could not open {target}")

    def choose(self, lines: list[str], title: str, prompt: str, multi: bool = False) -> list[str]:
        """A sub-list; return the first field of each chosen line. One line opens at once."""
        options = [
            "--delimiter", "\t", "--with-nth", "2..", "--layout", "reverse", "--select-1",
            "--prompt", prompt, "--border-label", f" {title} ",
            *vim_options({}, "list", key_help(CHOOSE_HELP)),
        ]  # fmt: skip
        if multi:
            options.append("--multi")
        code, out = fzf(lines, options, self.fzf_runner)
        return [line.split("\t", 1)[0] for line in out if line] if code == 0 else []

    def attention_items(self) -> list[tuple[str, dict[str, Any]]]:
        prompts = [
            (f"Codex needs input · {row['target']} · {row['name']}", row)
            for row in self.entries
            if row.get("agent_status") == "Action Required"
        ]
        approvals = []
        blockers = []
        for info in self.view.plans.values():
            if info.status not in OPEN_STATUSES:
                continue
            entry = plan_entry(info)
            if info.approval_revision is not None:
                approvals.append(
                    (f"Approve revision {info.approval_revision} · {info.title}", entry)
                )
            for _, title, reason in self.view.blockers(info):
                blockers.append((f"Blocked · {info.title} / {title} · {reason}", entry))
        return prompts + approvals + blockers

    def open_attention(self) -> bool:
        """Open an attention item. Return true when the picker should close."""
        self.load()
        if not self.attention:
            self.notify("Nothing needs attention")
            return False
        lines = [f"{i}\t{collapse(title)}" for i, (title, _) in enumerate(self.attention)]
        help_text = key_help(((("enter", "open"), ("esc", "back"), ("q", "quit")),))
        options = [
            *PICK_FIELDS, "--layout", "reverse", "--wrap", "--prompt", "/",
            "--border-label", " needs attention ", "--border", "rounded",
            *vim_options({}, "list", help_text, quit="quit"),
        ]  # fmt: skip
        code, out = fzf(lines, options, self.fzf_runner)
        if code != 0 or not out:
            return False
        item = out[0].split("\t", 1)[0]
        if item == "quit":
            return True
        if item.isdigit() and int(item) < len(self.attention):
            entry = self.attention[int(item)][1]
            if entry.get("kind") == "plan":
                self.open_note(entry)
            else:
                return self.jump(entry)
        return False

    def run(self) -> int:
        """Open an interactive picker, with a fallback for terminals without curses."""
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                from .picker_screen import run_screen
            except ImportError:
                pass
            else:
                return run_screen(self)
        return self.run_fzf()

    def run_fzf(self) -> int:
        """Show the list until enter jumps to a pane or esc closes it.

        The cursor starts on the pane the popup was opened from (see `current_pane`).
        """
        try:
            self.load()
            here = current_pane(self.runner, self.pane_query)
            position = next(
                (index + 1 for index, row in enumerate(self.rows) if row and row["pane"] == here),
                1,
            )
            while True:
                if not self.rows:
                    self.notify("No Claude Code or Codex panes and no open plans")
                    return 0
                help_rows = (*PICK_HELP, (("a", f"attention ({len(self.attention)})"),))
                options = [
                    *PICK_FIELDS, "--layout", "reverse",
                    "--cycle", "--multi", "--prompt", "/", "--border=none",
                    "--color", f"selected-bg:{SELECTED_BACKGROUND}", "--ellipsis", "\u2026",
                    "--preview",
                    f"cat {shlex.quote(str(self.preview_dir))}/{{1}}.txt 2>/dev/null",
                    "--preview-window", "right,60%,wrap,border-left",
                    *vim_options(
                        PICK_ACTIONS, "preview", key_help(help_rows), skip=True,
                        marks_for="cancel",
                    ),
                    "--bind", f"load:pos({position})",
                    *self.take_status(),
                ]  # fmt: skip
                code, out = fzf(self.lines(color=True), options, self.fzf_runner)
                if code == FZF_MISSING:
                    raise ValueError("fzf is not installed")
                if code != 0 or len(out) < 2:
                    return 0  # esc, ctrl-c or no match
                key = out[0]
                chosen = []  # the rows of the output: the marked rows, or the cursor row
                for line in out[1:]:
                    row_id = line.split("\t", 1)[0]
                    found = next((r for r in self.rows if r and r["pane"] == row_id), None)
                    if found is not None and found not in chosen:
                        chosen.append(found)
                if key == "attention":
                    if self.open_attention():
                        return 0
                    continue
                if not chosen:
                    continue  # the group line, in a filtered list
                entry = chosen[0]
                position = self.rows.index(entry) + 1
                plan_row = entry.get("kind") == "plan"
                if key == "" and plan_row:
                    self.open_note(entry)  # no pane to jump to
                elif key == "":
                    if self.jump(entry):
                        return 0
                    continue
                if key == "docs":
                    if self.docs() == "quit":
                        return 0
                elif key == "details":
                    if self.details(entry) != "back":
                        return 0  # q closed the popup, or the pane row jumped
                elif key == "open-link":
                    self.open_link(entry)
                elif key == "note":
                    self.open_note(entry)
                elif key == "link" and plan_row:
                    self.notify("A link needs a pane: select a pane row")
                elif key == "link":
                    if self.relink(entry):
                        self.load()
                        position = next(
                            (
                                i
                                for i, row in enumerate(self.rows, 1)
                                if row and row["pane"] == entry["pane"]
                            ),
                            self.stop(position),
                        )
                elif key == "cancel":
                    if self.cancel(chosen):
                        self._docs = None
                        self.load()
                        position = self.stop(position)
                elif key == "refresh":
                    self.notify("Refreshing Jira...")
                    self._docs = None
                    self.load("now")
        finally:
            self.cleanup()

    def dry_run(self) -> dict[str, Any]:
        """Build the list and the previews without fzf, and time it."""
        start = time.perf_counter()
        try:
            self.load()
            lines = self.lines()
            previews = len(list(self.preview_dir.iterdir())) if self.preview_dir else 0
            elapsed = round((time.perf_counter() - start) * 1000)
            docs_start = time.perf_counter()
            docs = done_docs(self.hub, self.view.plans, load_state(self.hub.root))
            docs_ms = round((time.perf_counter() - docs_start) * 1000)
        finally:
            self.cleanup()
        return {
            "lines": [line.split("\t", 1)[1] for line in lines],
            "panes": len(self.entries),
            "plans": len(self.plan_rows),
            "previews": previews,
            "ms": elapsed,
            "docs": len(docs),
            "docs_ms": docs_ms,
        }

    def docs(self) -> str:
        if self._docs is None:
            self._docs = done_docs(self.hub, self.view.plans, load_state(self.hub.root))
        docs = self._docs
        if not docs:
            self.notify("No docs from done work yet")
            return "back"
        assert self.preview_dir is not None
        folder = self.preview_dir / "docs"
        folder.mkdir(exist_ok=True)
        position = 1
        selected = None
        while True:
            shown = [doc for doc in docs if self.show_cancelled or not doc["cancelled"]]
            if selected in shown:
                position = shown.index(selected) + 1
            else:
                position = min(position, max(1, len(shown)))
            cancelled = sum(bool(doc["cancelled"]) for doc in docs)
            label = f" docs from done work ({len(docs) - cancelled}"
            if self.show_cancelled and cancelled:
                label += f", +{cancelled} cancelled"
            label += ") "
            hint = ""
            if cancelled:
                hint = (
                    "c hide cancelled" if self.show_cancelled else f"c show {cancelled} cancelled"
                )
            for index, doc in enumerate(shown):
                (folder / f"{index}.txt").write_text(
                    doc_preview(doc, docs, color=True), encoding="utf-8"
                )
            options = [
                "--delimiter",
                "\t",
                "--with-nth",
                "2..",
                "--layout",
                "reverse",
                "--no-sort",
                "--cycle",
                "--multi",
                "--prompt",
                "/",
                "--border=top",
                "--border-label",
                label,
                "--border-label-pos",
                "3",
                "--color",
                f"selected-bg:{SELECTED_BACKGROUND}",
                "--ellipsis",
                "\u2026",
                "--preview",
                f"cat {shlex.quote(str(folder))}/{{1}}.txt 2>/dev/null",
                "--preview-window",
                "right,45%,wrap,border-left",
                *vim_options(
                    DOCS_ACTIONS,
                    "list",
                    key_help(DOCS_HELP) + ("\n" + hint if hint else ""),
                    quit="quit",
                    marks_for="open",
                ),
                "--bind",
                "enter:print()+accept",
                "--bind",
                "y:print(copy)+accept",
                "--bind",
                f"load:pos({position})",
                *self.take_status(),
            ]
            code, out = fzf(docs_lines(shown, color=True), options, self.fzf_runner)
            action = out[0] if out else ""
            if code not in {0, 1} or action == "back":
                return "back"
            if action == "quit":
                return "quit"
            chosen = [
                shown[int(field)]
                for field in (line.split("\t", 1)[0] for line in out[1:])
                if field.isdigit() and int(field) < len(shown)
            ]
            if chosen:
                selected = chosen[0]
                position = shown.index(selected) + 1
            if action == "cancelled":
                self.show_cancelled = not self.show_cancelled
            elif action == "note":
                for doc in chosen:
                    self.open_note({"plan": doc["plan"]})
            elif action == "copy":
                items = []
                for doc in chosen:
                    target = doc.get("path") if doc["kind"] == "page" else doc.get("url")
                    if target:
                        items.append(
                            DetailItem(
                                "path" if doc["kind"] == "page" else "url", target, target, ()
                            )
                        )
                self.copy(items)
            elif action in {"", "open"}:
                for doc in chosen:
                    target = doc.get("path") if doc["kind"] == "page" else doc.get("url")
                    if target:
                        self.open(target)

    def jump(self, entry: dict[str, Any]) -> bool:
        pane = entry["pane"]
        for command in ("switch-client", "select-window", "select-pane"):
            if tmux(command, "-t", pane, runner=self.runner) is None:
                self.notify(f"Could not jump to {pane}")
                return False
        return True

    def stop(self, position: int) -> int:
        """The row number nearest to `position` that is a pane or a plan, from 1."""
        position = max(min(position, len(self.rows)), 1)
        if self.rows and self.rows[position - 1] is None:  # the group line
            position += 1 if position < len(self.rows) else -1
        return position

    def park(self, entries: list[dict[str, Any]]) -> bool:
        """Ask for a reason and confirm before parking the selected plans."""
        if os.environ.get("AGOPS_AGENT_SESSION"):
            self.notify("Plan parking is unavailable inside an agent session")
            return False
        plans = list(dict.fromkeys(e["plan"] for e in entries if e.get("plan")))
        if not plans:
            self.notify("No plan selected")
            return False
        code, out = fzf(
            ["Press enter to continue"],
            [
                "--print-query",
                "--disabled",
                "--prompt",
                "Reason and next step: ",
                "--header",
                "Enter a reason and next step; escape keeps the plans.",
            ],
            self.fzf_runner,
        )
        reason = out[0].strip() if code == 0 and out else ""
        if not reason:
            self.notify("A reason and next step are required")
            return False
        code, out = fzf(
            ["keep\tKeep plans", "park\tPark plans"],
            [
                "--delimiter",
                "\t",
                "--with-nth",
                "2..",
                "--layout",
                "reverse",
                "--header",
                "Park " + ", ".join(plans) + "?\n" + reason,
                "--bind",
                "load:pos(1)",
            ],
            self.fzf_runner,
        )
        if code != 0 or not out or out[0].split("\t", 1)[0] != "park":
            self.notify("Kept the plans")
            return False
        return self._change_parked(plans, reason)

    def resume(self, entries: list[dict[str, Any]]) -> bool:
        if os.environ.get("AGOPS_AGENT_SESSION"):
            self.notify("Plan resume is unavailable inside an agent session")
            return False
        plans = list(dict.fromkeys(e["plan"] for e in entries if e.get("plan")))
        return self._change_parked(plans, None)

    def _change_parked(self, plans: list[str], reason: str | None) -> bool:
        done = 0
        failed = []
        for plan in plans:
            try:
                if reason is None:
                    self.hub.resume_plan(plan)
                else:
                    self.hub.park_plan(plan, reason)
            except ValueError as exc:
                failed.append(f"{plan}: {exc}")
            else:
                done += 1
        message = f"{'Resumed' if reason is None else 'Parked'} {done} plan(s)"
        self.notify(message + "".join(f"; failed: {item}" for item in failed))
        return bool(done)

    def cancel(self, entries: list[dict[str, Any]]) -> bool:
        """Ask once, then cancel the plans of the rows; return True when one was cancelled.

        The confirm list opens on keep. Live claims of a plan end in the same hub event as
        its cancel. Rows without a plan are skipped and named in the message. A plan that
        cannot be cancelled does not stop the others.
        """
        plans: dict[str, dict[str, Any]] = {}  # the first row of each plan
        for entry in entries:
            if entry.get("plan"):
                plans.setdefault(entry["plan"], entry)
        skipped = [entry["target"] for entry in entries if not entry.get("plan")]
        if not plans:
            self.notify("No plan for this pane; nothing to cancel")
            return False
        if os.environ.get("AGOPS_AGENT_SESSION"):
            self.notify("Plan cancellation is unavailable inside an agent session")
            return False
        many = len(plans) > 1
        states = load_state(self.hub.root).plans
        title_of = {}
        for plan in plans:
            info = self.view.plans.get(plan)
            title_of[plan] = f": {info.title}" if info and info.title else ""
        claims_of = {
            plan: sorted(
                (task_id, task.owner or "-")
                for task_id, task in (states.get(plan) or PlanState(plan)).tasks.items()
                if task.actively_claimed()
            )
            for plan in plans
        }
        if many:
            header = [f"Cancel {len(plans)} plans?"]
            header += [f"  {plan}{title_of[plan]}" for plan in list(plans)[:CANCEL_LIST_CAP]]
            if len(plans) > CANCEL_LIST_CAP:
                header.append(f"  and {len(plans) - CANCEL_LIST_CAP} more")
        else:
            (plan,) = plans
            header = [f"Cancel plan {plan}{title_of[plan]}?"]
        for plan, entry in plans.items():
            if entry.get("guess"):
                prefix = f"The pane of {plan} does not" if many else "This pane does not"
                header.append(f"{prefix} link the plan: it is a guess from the {entry['source']}.")
        if skipped:
            header.append("No plan, skipped: " + ", ".join(skipped))
        header.append(
            "They leave the active plans, the brief and this list. Their history and notes stay."
            if many
            else "It leaves the active plans, the brief and this list. Its history and note stay."
        )
        for plan, claims in claims_of.items():
            if claims:
                ending = ", ".join(f"{task} ({owner})" for task, owner in claims)
                header.append(
                    f"Live claims end: {plan}: {ending}" if many else f"Live claims end: {ending}"
                )
        keep = "keep the plans" if many else "keep the plan"
        header.append(
            "To cancel, press j, then enter. Enter on keep, esc or q keeps "
            + ("the plans." if many else "the plan.")
        )
        what = f"{len(plans)} plans" if many else f"plan {next(iter(plans))}"
        lines = [f"keep\t{keep}", f"cancel\tcancel {what}"]
        options = [
            "--delimiter", "\t", "--with-nth", "2..", "--layout", "reverse", "--no-sort",
            "--header", "\n".join(header),
            "--border-label", " cancel plans " if many else " cancel plan ", "--prompt", "/",
            *vim_options({}, "list", key_help(CONFIRM_HELP)),
            "--bind", "load:pos(1)",
        ]  # fmt: skip
        code, out = fzf(lines, options, self.fzf_runner)
        if code != 0 or not out or out[0].split("\t", 1)[0] != "cancel":
            self.notify("Kept the plans" if many else f"Kept plan {next(iter(plans))}")
            return False
        done: list[str] = []
        failed: list[str] = []
        for plan in plans:
            try:
                self.hub.cancel_plan(plan, CANCEL_REASON, release_claims=True)
            except ValueError as exc:
                failed.append(f"{plan}: {exc}")
            else:
                done.append(plan)
        if not many:
            message = failed[0] if failed else f"Cancelled plan {done[0]}"
            self.notify(message + ("; no plan: " + ", ".join(skipped) if skipped else ""))
            return bool(done)
        message = f"Cancelled {len(done)} plans"
        message += "".join(f"; failed: {item}" for item in failed)
        if skipped:
            message += "; no plan: " + ", ".join(skipped)
        self.notify(message)
        return bool(done)

    def details(self, entry: dict[str, Any]) -> str:
        """The rows of one pane with a cursor; return back, quit or jump.

        The left side shows the session list and the full text of the row under the cursor.
        After an open or a copy, the rows show again on the same row.
        """
        assert self.preview_dir is not None
        rows = detail_rows(
            entry,
            self.jira,
            color=True,
            site=self.jira_settings["site"],
            pr_mentions=self.view.pull_mentions.get(entry["pane"], ()),
        )
        items = [item for _, item in rows if item is not None]
        # fzf positions (from 1, without the header lines) of the rows that open something
        positions = [index + 1 for index, (_, item) in enumerate(rows) if item is not None]
        folder = self.preview_dir / "details"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        width = preview_width()
        shown = [row for row in self.rows if row]
        sessions = session_block(shown, entry["pane"], width, color=True)
        (folder / "sessions.txt").write_text("\n".join(sessions) + "\n", encoding="utf-8")
        for index, item in enumerate(items):
            (folder / f"{index}.txt").write_text(
                detail_preview(item, sessions, width, color=True), encoding="utf-8"
            )
        # The lines are the preview's lines. The name and meta lines (and a blank line) are
        # header lines, so that a search header does not replace them. No pointer or marker
        # column, so the text starts where it does in the preview; the cursor row and the
        # marked rows show by their background.
        lines = [f"-\t{line}" for line in (*pane_heading(entry, color=True), "")]
        lines += detail_lines(rows)
        quoted = shlex.quote(str(folder))
        preview = f"cat {quoted}/{{1}}.txt 2>/dev/null || cat {quoted}/sessions.txt"
        position = positions[0]
        while True:
            options = [
                "--delimiter", "\t", "--with-nth", "2..", "--layout", "reverse",
                "--no-sort", "--cycle", "--multi", "--header-lines", "3",
                "--prompt", "/", "--border=none", "--pointer", "", "--marker", "",
                "--color", f"selected-bg:{SELECTED_BACKGROUND}", "--ellipsis", "…",
                "--preview", preview,
                "--preview-window", "left,40%,wrap,border-right",
                *vim_options(
                    DETAIL_ACTIONS, "list", key_help(DETAILS_HELP), quit="quit", skip=True
                ),
                "--bind", f"load:pos({position})",
                *self.take_status(),
            ]  # fmt: skip
            code, out = fzf(lines, options, self.fzf_runner)
            action = out[0] if out else ""
            if code not in {0, 1} or action == "back":
                return "back"  # h, esc or ctrl-c
            if action == "quit":
                return "quit"
            chosen = [
                int(field)
                for field in (line.split("\t", 1)[0] for line in out[1:])
                if field.isdigit() and int(field) < len(items)
            ]
            if not chosen:
                continue  # enter on an empty search
            position = positions[chosen[0]]
            picked = [items[index] for index in chosen]
            if action == "copy":
                self.copy(picked)
                continue
            targets = {(row.kind, row.target): row for row in picked if row.kind != "pane"}
            for item in targets.values():  # plan, task and todo rows share one note
                self.open_item(entry, item)
            if any(row.kind == "pane" for row in picked) and self.jump(entry):
                return "jump"

    def open_item(self, entry: dict[str, Any], item: DetailItem) -> None:
        if item.kind == "note":
            self.open_note(entry)
        elif item.kind == "jira":
            site = self.jira_settings["site"]
            url = jira_cache.browse_url(item.target, site) if site else None
            if url:
                self.open(url)
            else:
                self.notify("Set jira.site in the agops profile to open Jira issues")
        elif item.kind in {"path", "url"} and item.target:
            self.open(item.target)
        else:
            self.notify("Nothing to open for this row")

    def copy(self, items: list[DetailItem]) -> None:
        """Copy the rows' text to the clipboard (pbcopy) and to a tmux buffer."""
        text = "\n".join(item.copy for item in items if item.copy)
        if not text:
            self.notify("Nothing to copy for this row")
            return
        copied = False
        if self.copy_runner is not None or shutil.which(COPIER):
            try:
                done = (self.copy_runner or COPY_RUNNER)(
                    [COPIER], input=text, text=True, check=False, capture_output=True, timeout=5
                )
                copied = done.returncode == 0
            except (OSError, subprocess.SubprocessError):
                copied = False
        # -w also sends it to the terminal clipboard where tmux can (set-clipboard).
        buffered = tmux("set-buffer", "-w", "--", text, runner=self.runner) is not None
        if not (copied or buffered):
            self.notify("Could not copy")
        elif len(items) == 1:
            shown = text if len(text) <= 60 else text[:59] + "\u2026"
            self.notify(f"Copied {shown}")
        else:
            self.notify(f"Copied {len(items)} rows")

    def open_link(self, entry: dict[str, Any]) -> None:
        if urls := entry.get("urls"):
            self.open(urls[0]["url"])
            return
        keys = [item["key"] for item in entry.get("jira") or [] if item.get("key")]
        if not keys:
            plan_row = entry.get("kind") == "plan"
            self.notify(
                "No link for this plan"
                if plan_row
                else "No link for this pane · press L to add one"
            )
            return
        site = self.jira_settings["site"]
        if not site:
            self.notify("Set jira.site in the agops profile to open Jira issues")
            return
        lines = []
        for key in keys:
            cached = self.jira.get(key) or {}
            detail = "  ".join(
                part for part in (cached.get("status"), cached.get("summary")) if part
            )
            lines.append(f"{key}\t{key:<14}{detail}")
        for key in self.choose(lines, "jira", "jira> ", True):
            url = jira_cache.browse_url(key, site)
            if url:
                self.open(url)

    def open_note(self, entry: dict[str, Any]) -> None:
        from .notes import NotesBridge

        plan = entry.get("plan")
        if not plan:
            self.notify("No plan for this pane; link one with L")
            return
        url = NotesBridge(self.hub).plan_note_url(plan)
        if url is None:
            self.notify(f"No vault note for {plan}; run agops notes sync")
            return
        self.open(url)

    def relink(self, entry: dict[str, Any]) -> bool:
        """Pick a plan or task, or enter Jira keys or a web URL."""
        pane = self.panes.get(entry["pane"])
        if pane is None:
            return False
        lines = [f"{CLEAR_CHOICE}\t(clear the manual link; claims and pages apply again)"]
        words = tokens(pane.name)
        project = entry.get("project")
        plans = (info for info in self.view.plans.values() if info.status in OPEN_STATUSES)

        def rank(info: PlanInfo) -> tuple[int, bool, str, str]:
            overlap = len(words & info.words)
            return (
                -overlap if overlap >= GUESS_MIN_SHARED else 0,
                project not in info.projects,
                info.status,
                info.id,
            )

        for info in sorted(plans, key=rank):
            lines.append(f"{info.id}\t{info.id}  [{info.status}] {info.title}")
            lines += [
                f"{info.id}/{task}\t  {info.id}/{task}  {title}"
                for task, title in info.tasks.items()
            ]
        options = [
            "--delimiter", "\t", "--with-nth", "2..", "--layout", "reverse", "--print-query",
            "--header",
            f"{entry['target']}  {entry['name']}\n"
            "select plan/task, type Jira keys, or paste URL · enter save · esc back",
            "--prompt", "link> ", "--border-label", " link ",
        ]  # fmt: skip
        code, out = fzf(lines, options, self.fzf_runner)
        if code not in {0, 1}:
            return False
        query = out[0].strip() if out else ""
        choice = out[1].split("\t", 1)[0] if len(out) > 1 else ""
        words = [word.upper() for word in query.replace(",", " ").split()]
        projects = set(self.jira_settings["projects"])
        keys = [
            word
            for word in words
            if jira_cache.KEY.match(word) and (not projects or word.rsplit("-", 1)[0] in projects)
        ]
        try:
            if query.lower().startswith(("http://", "https://")):
                link_session(self.hub, None, pane=pane, url=query)
                self.notify("Saved link · press J to open")
            elif keys and len(keys) == len(words):
                link_session(self.hub, None, jira=keys, pane=pane)
            elif choice == CLEAR_CHOICE:
                link_session(self.hub, None, clear=True, pane=pane)
            elif choice:
                plan, _, task = choice.partition("/")
                link_session(self.hub, plan, task or None, pane=pane)
            else:
                if query:
                    self.notify("Select a plan or task, enter Jira keys, or paste a web URL")
                return False
        except ValueError as exc:
            self.notify(str(exc))
            return False
        return True
