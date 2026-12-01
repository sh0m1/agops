"""Jira status for the keys linked to agent sessions, read through acli and cached.

Keys match only the configured projects (`jira.projects` in the profile), so task ids
such as TASK-14 never pass for Jira keys. Each key has one cache file under
~/.cache/agops/jira. A cached entry is fresh for 15 minutes; readers get the cached entry
at once, and stale or missing keys refresh in a detached process (`python -m agops.jira
refresh KEY...`), so the picker never waits for Jira. acli errors become a short hint,
for example "acli login needed", and never an exception.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import JIRA_PROJECT, jira_settings

CACHE_TTL = timedelta(minutes=15)
REFRESH_GRACE = timedelta(minutes=2)
ACLI_TIMEOUT = 20
FIELDS = "summary,status,assignee"
AUTH_ERROR = re.compile(
    r"unauthori[sz]ed|not authenticated|not logged in|auth(?:entication)? (?:login|required)"
    r"|token (?:has )?expired|\b401\b",
    re.IGNORECASE,
)
KEY = re.compile(r"^[A-Z][A-Z0-9]{1,19}-\d+$")

Runner = Callable[..., subprocess.CompletedProcess]
ACLI_RUNNER: Runner = subprocess.run


def key_pattern(projects: Iterable[str]) -> re.Pattern[str] | None:
    valid = [project for project in dict.fromkeys(projects) if JIRA_PROJECT.match(project)]
    if not valid:
        return None
    return re.compile(rf"\b(?:{'|'.join(map(re.escape, valid))})-\d+\b")


def extract_keys(texts: str | Iterable[str], projects: Iterable[str]) -> list[str]:
    """Jira keys of the configured projects, in first-seen order, without duplicates."""
    pattern = key_pattern(projects)
    if pattern is None:
        return []
    items = [texts] if isinstance(texts, str) else list(texts)
    found = (match for text in items if text for match in pattern.findall(text))
    return list(dict.fromkeys(found))


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".cache") / "agops" / "jira"


def _cache_file(key: str) -> Path:
    if not KEY.match(key):
        raise ValueError(f"Not a Jira key: {key}")
    return cache_dir() / f"{key}.json"


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse(stamp: object) -> datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def browse_url(key: str, site: str | None = None) -> str | None:
    site = site if site is not None else jira_settings()["site"]
    return f"https://{site}/browse/{key}" if site else None


def read_cached(key: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_cache_file(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("key") == key else None


def write_cached(entry: dict[str, Any]) -> Path:
    """Write one cache entry atomically: a temp file in the same folder, then a rename."""
    path = _cache_file(entry["key"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{entry['key']}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(entry, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return path


def is_stale(entry: dict[str, Any] | None, now: datetime | None = None) -> bool:
    fetched = _parse((entry or {}).get("fetched_at"))
    return fetched is None or (now or _now()) - fetched >= CACHE_TTL


def _error_hint(text: str) -> str:
    if AUTH_ERROR.search(text):
        return "acli login needed"
    if re.search(r"does not exist|do not have permission", text, re.IGNORECASE):
        return "not found or no access"
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    line = re.sub(r"^[^\w]*(?:Error:\s*)?", "", line)
    return f"acli: {line[:80]}" if line else "acli failed"


def fetch(key: str, runner: Runner | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Read one work item with acli. Failures come back as an entry with a hint."""
    entry: dict[str, Any] = {
        "key": key,
        "summary": None,
        "status": None,
        "category": None,
        "assignee": None,
        "hint": None,
        "fetched_at": _stamp(now or _now()),
    }
    command = ["acli", "jira", "workitem", "view", key, "--fields", FIELDS, "--json"]
    try:
        done = (runner or ACLI_RUNNER)(
            command, capture_output=True, text=True, timeout=ACLI_TIMEOUT, check=False
        )
    except FileNotFoundError:
        entry["hint"] = "acli not installed"
        return entry
    except subprocess.TimeoutExpired:
        entry["hint"] = "acli timed out"
        return entry
    output = f"{done.stdout or ''}\n{done.stderr or ''}"
    if done.returncode != 0:
        entry["hint"] = _error_hint(output)
        return entry
    try:
        fields = json.loads(done.stdout).get("fields") or {}
    except (ValueError, AttributeError):
        entry["hint"] = _error_hint(output)
        return entry
    status = fields.get("status") or {}
    entry["summary"] = fields.get("summary")
    entry["status"] = status.get("name")
    entry["category"] = (status.get("statusCategory") or {}).get("key")
    entry["assignee"] = (fields.get("assignee") or {}).get("displayName")
    return entry


def refresh(
    keys: Iterable[str], runner: Runner | None = None, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Fetch and cache each key now. A failed fetch keeps the last good summary and status."""
    entries = []
    for key in dict.fromkeys(keys):
        if not KEY.match(key):
            continue
        entry = fetch(key, runner, now)
        previous = read_cached(key)
        if entry["hint"] and previous and previous.get("summary"):
            entry = {**previous, "hint": entry["hint"], "fetched_at": entry["fetched_at"]}
        write_cached(entry)
        with contextlib.suppress(OSError):
            _marker(key).unlink()
        entries.append(entry)
    return entries


def _marker(key: str) -> Path:
    return cache_dir() / f".{key}.refreshing"


def _refreshing(key: str, now: datetime) -> bool:
    try:
        started = datetime.fromtimestamp(_marker(key).stat().st_mtime, UTC)
    except OSError:
        return False
    return now - started < REFRESH_GRACE


def spawn_refresh(keys: list[str]) -> bool:
    """Start one detached refresh process for the keys. Returns False when it cannot start."""
    if not keys:
        return False
    cache_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    for key in keys:
        _marker(key).touch()
    try:
        subprocess.Popen(  # noqa: S603 - fixed argv, validated keys
            [sys.executable, "-m", "agops.jira", "refresh", *keys],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def status(
    keys: Iterable[str],
    refresh_mode: str = "background",
    runner: Runner | None = None,
    now: datetime | None = None,
    spawn: Callable[[list[str]], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Cached entries for the keys. Stale or missing keys refresh by `refresh_mode`.

    `background` returns at once and refreshes in a detached process; `now` fetches
    before it returns; `never` reads the cache only.
    """
    moment = now or _now()
    wanted = [key for key in dict.fromkeys(keys) if KEY.match(key)]
    result = {key: read_cached(key) for key in wanted}
    stale = [key for key in wanted if is_stale(result[key], moment)]
    if stale and refresh_mode == "now":
        for entry in refresh(stale, runner, moment):
            result[entry["key"]] = entry
    elif stale and refresh_mode == "background":
        due = [key for key in stale if not _refreshing(key, moment)]
        if due:
            (spawn or spawn_refresh)(due)
        for key in stale:
            if result[key] is None:
                result[key] = {"key": key, "hint": "refreshing"}
    return {key: entry for key, entry in result.items() if entry is not None}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in {"refresh", "show"}:
        print("usage: python -m agops.jira refresh|show KEY...", file=sys.stderr)
        return 2
    keys = [key for key in args[1:] if KEY.match(key)]
    if args[0] == "refresh":
        refresh(keys)
        return 0
    print(json.dumps(status(keys, refresh_mode="never"), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
