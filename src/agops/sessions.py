from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MODEL_ENV = "AGOPS_MODEL"
HOME_ENV = "AGOPS_HOME"


def default_home() -> Path:
    """The user's home for tool configuration; AGOPS_HOME overrides it (tests, sandboxes)."""
    configured = os.environ.get(HOME_ENV)
    return Path(configured).expanduser() if configured else Path.home()


@dataclass(frozen=True)
class SessionRecord:
    session: str
    actor: str
    model: str
    tier: str | None
    declared_at: str


def state_root() -> Path:
    configured = os.environ.get("AGOPS_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path("~/.local/state/agops").expanduser()


def sessions_root() -> Path:
    return state_root() / "sessions"


def _record_path(session: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session)
    return sessions_root() / f"{safe or 'session'}.json"


def load_record(session: str) -> SessionRecord | None:
    path = _record_path(session)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return SessionRecord(**data)


def record_session(session: str, actor: str, model: str, tier: str | None) -> SessionRecord:
    record = SessionRecord(
        session=session,
        actor=actor,
        model=model,
        tier=tier,
        declared_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    )
    path = _record_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(record), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record


def resolve_model(session: str | None, explicit: str | None = None) -> str | None:
    env = os.environ.get(MODEL_ENV, "").strip()
    if env:
        return env
    if explicit and explicit.strip():
        return explicit.strip()
    if session:
        record = load_record(session)
        if record:
            return record.model
    return None


# Link records: one local file per agent session (Claude Code or Codex) that ties the session
# to a plan, a task, pages, Artifacts and Jira keys. The agent hook writes them; `agops
# sessions` reads them and joins them with the live tmux panes. They are never committed.

LINK_VERSION = 1
LINK_AGENTS = ("claude", "codex")
# Precedence for the effective plan and task, highest first. Title and cwd guesses are made
# at read time only and are never stored.
LINK_SOURCES = ("manual", "claim", "page")
LINK_LIST_LIMIT = 20
LINK_KEEP_DAYS = 14


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def links_dir() -> Path:
    return state_root() / "links"


def _safe(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value) or "session"


def link_path(agent: str, session: str) -> Path:
    return links_dir() / f"{_safe(agent)}-{_safe(session)}.json"


def new_link(agent: str, session: str) -> dict[str, Any]:
    now = _now()
    return {
        "version": LINK_VERSION,
        "agent": agent,
        "session": session,
        "cwd": None,
        "project": None,
        "tmux": None,
        "plan": None,
        "task": None,
        "source": None,
        "sources": {},
        "pages": [],
        "artifacts": [],
        "urls": [],
        "files": [],
        "jira": [],
        "started_at": now,
        "updated_at": now,
        "ended_at": None,
    }


def _valid_link(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and data.get("agent") in LINK_AGENTS
        and isinstance(data.get("session"), str)
        and bool(data["session"])
    )


def read_link(agent: str, session: str) -> dict[str, Any] | None:
    try:
        data = json.loads(link_path(agent, session).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if _valid_link(data) else None


def resolve_link(record: dict[str, Any]) -> dict[str, Any]:
    """Set the effective `plan`, `task` and `source` from the stored sources by precedence."""
    sources = record.get("sources") or {}
    record["plan"] = record["task"] = record["source"] = None
    for source in LINK_SOURCES:
        entry = sources.get(source)
        if isinstance(entry, dict) and entry.get("plan"):
            record["plan"] = entry["plan"]
            record["task"] = entry.get("task")
            record["source"] = source
            break
    return record


def set_link_source(
    record: dict[str, Any], source: str, plan: str | None, task: str | None = None
) -> dict[str, Any]:
    """Store one source's plan and task (none clears it) and resolve the effective link."""
    if source not in LINK_SOURCES:
        raise ValueError(f"Unknown link source: {source}")
    sources = dict(record.get("sources") or {})
    if plan:
        sources[source] = {"plan": plan, "task": task, "at": _now()}
    else:
        sources.pop(source, None)
    record["sources"] = sources
    return resolve_link(record)


def add_jira(record: dict[str, Any], keys: list[str], source: str) -> dict[str, Any]:
    """Add Jira keys, newest first, without duplicates, up to the list limit."""
    if not keys:
        return record
    now = _now()
    fresh = [{"key": key, "source": source, "at": now} for key in dict.fromkeys(keys)]
    known = {entry["key"] for entry in fresh}
    kept = [entry for entry in record.get("jira") or [] if entry.get("key") not in known]
    record["jira"] = (fresh + kept)[:LINK_LIST_LIMIT]
    return record


def remove_jira(record: dict[str, Any], keys: list[str] | None = None) -> dict[str, Any]:
    """Remove the given Jira keys, or every key when none are given."""
    drop = set(keys or [])
    record["jira"] = [
        entry for entry in record.get("jira") or [] if drop and entry.get("key") not in drop
    ]
    return record


def add_url(record: dict[str, Any], url: str) -> None:
    """Save a web link at the top of the session's list."""
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme in {"http", "https"} and parsed.hostname
    except ValueError:
        valid = False
    if not valid or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("Paste a complete http:// or https:// URL")
    kept = [entry for entry in record.get("urls") or [] if entry.get("url") != url]
    added = {"url": url, "at": datetime.now(UTC).isoformat(timespec="microseconds")}
    record["urls"] = [added, *kept[: LINK_LIST_LIMIT - 1]]


def write_link(record: dict[str, Any]) -> Path:
    """Write a link record atomically: a temp file in the same folder, then a rename."""
    if not _valid_link(record):
        raise ValueError("A link record needs an agent (claude or codex) and a session id")
    record["version"] = LINK_VERSION
    record["updated_at"] = _now()
    path = link_path(record["agent"], record["session"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return path


def list_links() -> list[dict[str, Any]]:
    """Every readable link record, newest update first."""
    folder = links_dir()
    if not folder.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _valid_link(data):
            records.append(data)
    return sorted(records, key=lambda record: str(record.get("updated_at") or ""), reverse=True)


def prune_links(keep_days: int = LINK_KEEP_DAYS, now: datetime | None = None) -> int:
    """Remove ended records older than `keep_days`; return how many were removed."""
    folder = links_dir()
    if not folder.is_dir():
        return 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=keep_days)
    removed = 0
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ended = data.get("ended_at") if isinstance(data, dict) else None
            if not ended:
                continue
            if datetime.fromisoformat(str(ended).replace("Z", "+00:00")) < cutoff:
                path.unlink()
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


ARTIFACT_URL = re.compile(r"https://claude\.ai/(?:code/)?artifacts?/[\w-]+")


def artifacts_path() -> Path:
    return state_root() / "artifacts.jsonl"


def artifact_id(url: str) -> str | None:
    match = ARTIFACT_URL.fullmatch(url)
    return match.group().rsplit("/", 1)[-1] if match else None


def read_artifacts(path: Path | None = None) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    priority: dict[str, int] = {}
    try:
        lines = (
            (path or artifacts_path()).read_text(encoding="utf-8", errors="replace").splitlines()
        )
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("url"), str):
            rows.append(row)
    rows.sort(key=lambda row: str(row.get("at") or ""))
    for row in rows:
        key = artifact_id(row["url"])
        if not key:
            continue
        current = merged.setdefault(
            key,
            {
                k: None
                for k in (
                    "url",
                    "title",
                    "plan",
                    "task",
                    "source",
                    "path",
                    "agent",
                    "session",
                    "tool",
                    "at",
                )
            },
        )
        for field in ("url", "title", "path", "agent", "session", "tool", "at"):
            value = row.get(field)
            if value and not (field == "title" and value == row["url"]):
                current[field] = value
        rank = 2 if row.get("source") == "meta" and row.get("plan") else 1 if row.get("plan") else 0
        if rank and rank >= priority.get(key, 0):
            current.update({field: row.get(field) for field in ("plan", "task", "source")})
            priority[key] = rank
    return sorted(merged.values(), key=lambda row: row.get("at") or "", reverse=True)


def broken_page(page: Any) -> bool:
    """True for a page row that names no file: shell syntax such as `$f`, or a missing file."""
    path = str(page.get("path") or "") if isinstance(page, dict) else ""
    if not path or "$" in path or "`" in path:
        return True
    try:
        return not Path(path).is_file()
    except OSError:
        return True


def prune_pages() -> int:
    """Remove page rows that name no file from every link record; return how many."""
    removed = 0
    for record in list_links():
        pages = record.get("pages") or []
        kept = [page for page in pages if not broken_page(page)]
        if len(kept) != len(pages):
            removed += len(pages) - len(kept)
            record["pages"] = kept
            write_link(record)
    return removed
