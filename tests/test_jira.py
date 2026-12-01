from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agops import jira
from agops.config import jira_settings

ITEM = {
    "key": "PLATFORM-563",
    "fields": {
        "assignee": {"displayName": "Dana Example"},
        "status": {"name": "Open", "statusCategory": {"key": "new", "name": "To Do"}},
        "summary": "Rotate the build cache keys",
    },
}
START = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


class FakeAcli:
    """Answers `acli jira workitem view` with canned output and counts the calls."""

    def __init__(self, stdout: str = json.dumps(ITEM), stderr: str = "", code: int = 0):
        self.stdout, self.stderr, self.code = stdout, stderr, code
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], **_: object) -> subprocess.CompletedProcess:
        self.calls.append(command)
        return subprocess.CompletedProcess(command, self.code, self.stdout, self.stderr)


@pytest.fixture(autouse=True)
def cache_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(jira, "ACLI_RUNNER", FakeAcli(code=99, stderr="real acli must not run"))
    return tmp_path / "cache" / "agops" / "jira"


def test_keys_come_from_the_configured_projects_only() -> None:
    text = "See PLATFORM-563, TASK-14, OPS-7 and PLATFORM-563 again; XPLATFORM-1 is not a key."
    assert jira.extract_keys(text, ["PLATFORM", "OPS"]) == ["PLATFORM-563", "OPS-7"]
    assert jira.extract_keys([text, "WEB-2"], ["WEB", "bad-project"]) == ["WEB-2"]
    assert jira.extract_keys(text, []) == []


def test_fetch_reads_summary_status_and_assignee() -> None:
    acli = FakeAcli()
    entry = jira.fetch("PLATFORM-563", acli, START)
    assert acli.calls[0][:5] == ["acli", "jira", "workitem", "view", "PLATFORM-563"]
    assert entry["summary"] == "Rotate the build cache keys"
    assert (entry["status"], entry["category"]) == ("Open", "new")
    assert entry["assignee"] == "Dana Example"
    assert entry["hint"] is None
    assert entry["fetched_at"] == "2026-11-27T09:00:00Z"


@pytest.mark.parametrize(
    ("acli", "hint"),
    [
        (
            FakeAcli(stdout="", stderr="✗ Error: unauthorized: please run acli auth login", code=1),
            "acli login needed",
        ),
        (
            FakeAcli(
                stdout="✗ Error: Issue does not exist or you do not have permission to see it.",
                code=1,
            ),
            "not found or no access",
        ),
        (FakeAcli(stdout="✗ Error: something odd", code=1), "acli: something odd"),
        (FakeAcli(stdout="not json"), "acli: not json"),
    ],
)
def test_fetch_turns_acli_errors_into_hints(acli: FakeAcli, hint: str) -> None:
    entry = jira.fetch("PLATFORM-563", acli, START)
    assert entry["hint"] == hint
    assert entry["summary"] is None


def test_fetch_without_acli_gives_a_hint() -> None:
    def missing(*_: object, **__: object) -> subprocess.CompletedProcess:
        raise FileNotFoundError("acli")

    assert jira.fetch("OPS-1", missing, START)["hint"] == "acli not installed"


def test_cache_is_fresh_for_fifteen_minutes(cache_home: Path) -> None:
    acli = FakeAcli()
    first = jira.status(["PLATFORM-563"], "now", acli, START)
    again = jira.status(["PLATFORM-563"], "now", acli, START + timedelta(minutes=14))
    assert len(acli.calls) == 1
    assert first == again
    jira.status(["PLATFORM-563"], "now", acli, START + timedelta(minutes=15))
    assert len(acli.calls) == 2

    path = cache_home / "PLATFORM-563.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert cache_home.stat().st_mode & 0o777 == 0o700
    assert not list(cache_home.glob(".*.tmp"))


def test_a_failed_refresh_keeps_the_last_good_status() -> None:
    jira.status(["PLATFORM-563"], "now", FakeAcli(), START)
    expired = FakeAcli(stdout="", stderr="401 Unauthorized", code=1)
    later = START + timedelta(minutes=20)
    entry = jira.status(["PLATFORM-563"], "now", expired, later)["PLATFORM-563"]
    assert entry["summary"] == "Rotate the build cache keys"
    assert entry["hint"] == "acli login needed"
    assert entry["fetched_at"] == "2026-11-27T09:20:00Z"


def test_background_mode_returns_at_once_and_spawns_one_refresh(cache_home: Path) -> None:
    jira.status(["PLATFORM-563"], "now", FakeAcli(), START)
    spawned: list[list[str]] = []

    def spawn(keys: list[str]) -> bool:
        spawned.append(keys)
        for key in keys:
            jira._marker(key).touch()
        return True

    later = datetime.now(UTC) + timedelta(hours=1)
    result = jira.status(["PLATFORM-563", "OPS-7", "TASK-14"], "background", now=later, spawn=spawn)
    assert result["PLATFORM-563"]["summary"] == "Rotate the build cache keys"
    assert result["OPS-7"] == {"key": "OPS-7", "hint": "refreshing"}
    assert "TASK-14" in result  # a valid key shape; the project filter happens at extraction
    assert spawned == [["PLATFORM-563", "OPS-7", "TASK-14"]]

    soon = datetime.now(UTC) + timedelta(seconds=30)
    jira.status(["PLATFORM-563", "OPS-7"], "background", now=soon, spawn=spawn)
    assert len(spawned) == 1
    assert jira.status(["OPS-7"], "never", now=soon) == {}


def test_refresh_entry_point_writes_the_cache(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(jira, "ACLI_RUNNER", FakeAcli())
    assert jira.main(["refresh", "PLATFORM-563", "not-a-key"]) == 0
    assert jira.main(["show", "PLATFORM-563"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["PLATFORM-563"]["status"] == "Open"
    assert jira.main([]) == 2
    with pytest.raises(ValueError):
        jira.write_cached({"key": "../escape"})


def test_jira_settings_come_from_the_active_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".config" / "agops" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "default": "work",
                "profiles": {
                    "work": {
                        "repo": str(tmp_path / "hub"),
                        "jira": {
                            "site": "https://example.atlassian.net/",
                            "projects": ["PLATFORM", "OPS", "bad-key", "OPS"],
                        },
                    },
                    "home": {"repo": str(tmp_path / "other")},
                },
            }
        )
    )
    monkeypatch.delenv("AGOPS_PROFILE", raising=False)
    settings = jira_settings(tmp_path)
    assert settings == {"site": "example.atlassian.net", "projects": ["PLATFORM", "OPS"]}
    assert (
        jira.browse_url("OPS-7", settings["site"]) == "https://example.atlassian.net/browse/OPS-7"
    )
    monkeypatch.setenv("AGOPS_PROFILE", "home")
    assert jira_settings(tmp_path) == {"site": None, "projects": []}
