from __future__ import annotations

import json
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest
from conftest import git, which_for

from agops import cli
from agops.config import Profiles, save_profiles
from agops.health import doctor
from agops.hub import Hub
from agops.setup import (
    INSTRUCTIONS,
    PREFERENCE_HEADING,
    config_path,
    install_skills,
    merge_managed_block,
    refresh_instructions,
    render_instructions,
    setup,
)


def test_managed_instruction_block_is_idempotent_and_preserves_existing(tmp_path: Path) -> None:
    path = tmp_path / "AGENTS.md"
    path.write_text("# Existing\n\nKeep me.\n", encoding="utf-8")
    merge_managed_block(path)
    first = path.read_text(encoding="utf-8")
    merge_managed_block(path)
    assert path.read_text(encoding="utf-8") == first
    assert "Keep me." in first
    assert INSTRUCTIONS.strip() in first


def test_managed_instructions_require_a_stable_cli_session() -> None:
    assert "stable session ID" in INSTRUCTIONS


def test_managed_instructions_require_a_model_declaration() -> None:
    assert "model id" in INSTRUCTIONS
    assert "hub_get_brief" in INSTRUCTIONS
    assert "matching your tier" in INSTRUCTIONS
    assert "## Pages" in INSTRUCTIONS
    assert "agops page add" in INSTRUCTIONS and "hub_add_page" in INSTRUCTIONS


def test_managed_instructions_carry_a_command_reference() -> None:
    for command in (
        "agops brief --cwd",
        "agops session --model",
        "agops task ready --plan",
        "agops task claim",
        "agops task checkpoint",
        "agops task complete",
        "agops plan show",
        "agops search",
        "agops --json task ready",
        "agops page add",
    ):
        assert command in INSTRUCTIONS
    assert "## Tool access order" not in INSTRUCTIONS
    assert len(INSTRUCTIONS.encode()) < 2_000


def test_managed_instruction_commands_parse_with_the_real_cli() -> None:
    parse = cli.build_parser().parse_args
    assert parse(["brief", "--cwd", ".", "--model", "m"]).model == "m"
    assert parse(["session", "--model", "m"]).model == "m"
    assert parse(["task", "ready", "--plan", "p"]).plan == "p"
    assert parse(["task", "claim", "p", "t", "--cwd", "."]).task_id == "t"
    checkpoint = parse(["task", "checkpoint", "p", "t", "--summary", "s", "--evidence", "e"])
    assert checkpoint.evidence == ["e"]
    assert parse(["task", "complete", "p", "t", "--summary", "s", "--evidence", "e"]).evidence
    assert parse(["plan", "show", "p", "--task", "t"]).task == "t"
    assert parse(["search", "two", "words"]).query == ["two", "words"]
    assert parse(["--json", "task", "ready"]).json is True
    assert parse(["page", "add", "f.html", "--plan", "p", "--task", "t"]).task == "t"


# --- end-to-end setup() against a fake home -------------------------------------------------


@pytest.fixture
def bare_remote(hub_repo: Path, tmp_path: Path) -> str:
    return str(tmp_path / "origin.git")


def _setup(remote: str | None, runtime: Path, home: Path, which, runner, **kwargs):
    return setup(remote, runtime, home=home, which=which, runner=runner, **kwargs)


def _configured_remote(home: Path) -> str | None:
    data = json.loads(config_path(home).read_text(encoding="utf-8"))
    return data["profiles"]["default"]["remote"]


def test_setup_remembers_remote_on_second_run(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    first = _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    assert first["remote"] == bare_remote
    config = config_path(fake_home)
    saved = config.read_text(encoding="utf-8")
    second = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert second["remote"] == bare_remote
    assert config.read_text(encoding="utf-8") == saved
    data = json.loads(saved)
    assert data["schema_version"] == 3 and data["default"] == "default"
    assert data["profiles"] == {"default": {"repo": str(runtime.resolve()), "remote": bare_remote}}


def test_setup_without_remote_creates_a_local_hub(
    tmp_path: Path, fake_home: Path, recording_runner, monkeypatch
) -> None:
    monkeypatch.setenv("AGOPS_TESTING", "1")
    monkeypatch.setenv("AGOPS_LOCK_DIR", str(tmp_path / "locks"))
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    summary = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert summary["remote"] is None
    assert summary["ok"] is True
    assert summary["policy"] == "created"
    assert summary["skills"] == {
        str(_skill_manifest(fake_home, client, "agops-notes").parent): "installed"
        for client in (".claude", ".codex")
    }
    assert summary["doctor"]["remote"] is None
    assert (runtime / "memory" / "README.md").exists()
    assert (runtime / "memory" / "policy" / "tiers.yaml").exists()
    assert git(runtime, "status", "--porcelain", "--untracked-files=no") == ""
    assert _configured_remote(fake_home) is None
    again = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert again["remote"] is None and again["policy"] == "already-present"


def test_setup_local_detaches_remote_and_forgets_it(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    assert git(runtime, "remote", "get-url", "origin") == bare_remote

    summary = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner, local=True)
    assert summary["remote"] is None
    assert summary["remote_removed"] == bare_remote
    assert summary["doctor"]["remote"] is None
    assert git(runtime, "remote") == ""
    assert _configured_remote(fake_home) is None

    # A plain re-run must stay local: the old remote is forgotten, not merely detached.
    again = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert again["remote"] is None and again["remote_removed"] is None
    assert git(runtime, "remote") == ""

    # --local on an already-local hub is a no-op.
    once_more = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner, local=True)
    assert once_more["remote_removed"] is None and once_more["ok"] is True


def test_setup_local_and_remote_are_mutually_exclusive(
    tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    with pytest.raises(ValueError, match="--local.*--remote"):
        _setup(
            "https://example.invalid/m.git",
            tmp_path / "rt",
            fake_home,
            which_for(),
            runner,
            local=True,
        )


def test_setup_attaches_a_remote_to_an_existing_local_hub(
    tmp_path: Path, fake_home: Path, recording_runner, monkeypatch
) -> None:
    monkeypatch.setenv("AGOPS_TESTING", "1")
    monkeypatch.setenv("AGOPS_LOCK_DIR", str(tmp_path / "locks"))
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    bare = tmp_path / "later.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True
    )
    summary = _setup(str(bare), runtime, fake_home, which_for("agops-mcp"), runner)
    assert summary["remote"] == str(bare)
    assert summary["doctor"]["remote"] == str(bare)
    assert git(runtime, "remote", "get-url", "origin") == str(bare)
    assert git(bare, "rev-parse", "main") == git(runtime, "rev-parse", "main")
    assert _configured_remote(fake_home) == str(bare)
    hub_summary_after_claimless_mutation = Hub(runtime).ensure_policy()
    assert hub_summary_after_claimless_mutation is None


def test_setup_requires_mcp_executable_with_path_hint(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    with pytest.raises(RuntimeError, match="agops-mcp.*PATH"):
        _setup(bare_remote, tmp_path / "rt", fake_home, which_for(), runner)


def test_setup_skips_tools_not_on_path(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    calls, runner = recording_runner
    summary = _setup(bare_remote, tmp_path / "rt", fake_home, which_for("agops-mcp"), runner)
    assert summary["tools"] == {
        "codex": "skipped-not-installed",
        "claude": "skipped-not-installed",
    }
    assert not any("mcp" in argv for argv in calls)


def test_setup_configures_tools_without_duplicating_entries(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    calls, runner = recording_runner
    which = which_for("agops-mcp", "claude", "codex")
    runtime = tmp_path / "rt"
    summary = _setup(bare_remote, runtime, fake_home, which, runner)
    assert summary["tools"] == {"codex": "configured", "claude": "configured"}
    for tool in ("codex", "claude"):
        mcp_calls = [
            argv for argv in calls if argv[0] == tool and argv[1:3] != ["mcp", "get"]
        ]
        assert [argv[:3] for argv in mcp_calls] == [
            [tool, "mcp", "remove"],
            [tool, "mcp", "add"],
        ]
        add = mcp_calls[1]
        assert not any(arg.startswith("AGOPS_REPO=") for arg in add)
        assert add[-1] == "/fake/bin/agops-mcp"
    first_count = len(calls)
    _setup(None, runtime, fake_home, which, runner)
    assert len(calls) == first_count * 2


def test_setup_summary_matches_doctor_and_scan(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    summary = _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    assert set(summary) == {
        "ok",
        "runtime",
        "remote",
        "config_path",
        "tools",
        "instructions",
        "claude_memory_disabled",
        "policy",
        "doctor",
        "scan",
        "remote_removed",
        "profile",
        "default_profile",
        "skills",
        "migration",
    }
    assert summary["profile"] == "default" and summary["default_profile"] == "default"
    assert summary["remote_removed"] is None
    assert summary["ok"] is True
    assert summary["policy"] == "created"
    assert summary["scan"]["errors"] == 0
    expected = doctor(Hub(runtime, profile="default"), home=fake_home, which=which_for())
    assert summary["doctor"] == expected
    assert summary["doctor"]["mcp_pinned"] == []
    assert summary["doctor"]["codex_instructions"] is True
    again = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert again["policy"] == "already-present"
    assert again["instructions"] == {"codex_agents_md": "unchanged", "claude_md": "unchanged"}


def test_setup_managed_blocks_are_idempotent_and_backed_up_once(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    agents = fake_home / ".codex" / "AGENTS.md"
    agents.parent.mkdir(parents=True)
    agents.write_text("# Mine\n", encoding="utf-8")
    runtime = tmp_path / "rt"
    first = _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    assert first["instructions"] == {"codex_agents_md": "updated", "claude_md": "updated"}
    after_first = {
        path.name: path.read_bytes() for path in (agents, fake_home / ".claude" / "CLAUDE.md")
    }
    backups = sorted(agents.parent.glob("AGENTS.md.bak.*"))
    assert len(backups) == 1
    _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    for path in (agents, fake_home / ".claude" / "CLAUDE.md"):
        assert path.read_bytes() == after_first[path.name]
    assert sorted(agents.parent.glob("AGENTS.md.bak.*")) == backups
    assert "# Mine" in agents.read_text(encoding="utf-8")


def test_setup_claude_memory_toggle(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    settings = fake_home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"autoMemoryEnabled": True, "theme": "dark"}), encoding="utf-8")
    runtime = tmp_path / "rt"
    first = _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    assert first["claude_memory_disabled"] is True
    written = json.loads(settings.read_text(encoding="utf-8"))
    assert written == {"autoMemoryEnabled": False, "theme": "dark"}
    assert len(list(settings.parent.glob("settings.json.bak.*"))) == 1
    second = _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    assert second["claude_memory_disabled"] is False
    assert len(list(settings.parent.glob("settings.json.bak.*"))) == 1

    other_home = tmp_path / "home2"
    other_settings = other_home / ".claude" / "settings.json"
    other_settings.parent.mkdir(parents=True)
    other_settings.write_text(json.dumps({"autoMemoryEnabled": True}), encoding="utf-8")
    kept = _setup(
        bare_remote,
        tmp_path / "rt2",
        other_home,
        which_for("agops-mcp"),
        runner,
        disable_claude_memory=False,
    )
    assert kept["claude_memory_disabled"] is False
    assert json.loads(other_settings.read_text(encoding="utf-8")) == {"autoMemoryEnabled": True}


# --- install_skills() -----------------------------------------------------------------------


OPTIONAL_SKILL_NAMES = ("design-page", "infra-rollout-review")
PACKAGED_SKILL_NAMES = ("agops-notes", *OPTIONAL_SKILL_NAMES)


def _skill_manifest(home: Path, client: str, skill: str) -> Path:
    return home / client / "skills" / skill / "SKILL.md"


def test_skills_install_without_names_installs_the_default(fake_home: Path) -> None:
    result = cli.dispatch(cli.build_parser().parse_args(["skills", "install"]))
    assert result == {
        str(_skill_manifest(fake_home, client, "agops-notes").parent): "installed"
        for client in (".claude", ".codex")
    }
    for client in (".claude", ".codex"):
        assert {path.name for path in (fake_home / client / "skills").iterdir()} == {"agops-notes"}


def test_skills_install_accepts_multiple_names(fake_home: Path) -> None:
    args = cli.build_parser().parse_args(["skills", "install", *OPTIONAL_SKILL_NAMES])
    assert cli.dispatch(args) == {
        str(_skill_manifest(fake_home, client, skill).parent): "installed"
        for client in (".claude", ".codex")
        for skill in OPTIONAL_SKILL_NAMES
    }


def test_skills_install_rejects_unknown_names_before_writing(
    fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["agops", "skills", "install", "design-page", "unknown-skill"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1
    error = capsys.readouterr().err
    assert "unknown-skill" in error
    assert all(skill in error for skill in PACKAGED_SKILL_NAMES)
    assert not list(fake_home.iterdir())


@pytest.mark.parametrize("skill", PACKAGED_SKILL_NAMES)
def test_install_skills_writes_both_clients(fake_home: Path, skill: str) -> None:
    packaged = (resources.files("agops") / "skills" / skill / "SKILL.md").read_bytes()
    result = install_skills(fake_home, names=(skill,))
    claude_manifest = _skill_manifest(fake_home, ".claude", skill)
    codex_manifest = _skill_manifest(fake_home, ".codex", skill)
    assert result == {
        str(claude_manifest.parent): "installed",
        str(codex_manifest.parent): "installed",
    }
    assert b"managed-by: agops" in packaged
    assert claude_manifest.read_bytes() == packaged
    assert codex_manifest.read_bytes() == packaged


@pytest.mark.parametrize("skill", PACKAGED_SKILL_NAMES)
def test_install_skills_second_run_is_unchanged(fake_home: Path, skill: str) -> None:
    install_skills(fake_home, names=(skill,))
    result = install_skills(fake_home, names=(skill,))
    assert result[str(_skill_manifest(fake_home, ".claude", skill).parent)] == "unchanged"
    assert result[str(_skill_manifest(fake_home, ".codex", skill).parent)] == "unchanged"


@pytest.mark.parametrize("skill", PACKAGED_SKILL_NAMES)
def test_install_skills_skips_an_unmanaged_file(fake_home: Path, skill: str) -> None:
    manifest = _skill_manifest(fake_home, ".claude", skill)
    manifest.parent.mkdir(parents=True)
    manifest.write_text(f"---\nname: {skill}\n---\nMy own skill.\n", encoding="utf-8")
    before = manifest.read_bytes()

    result = install_skills(fake_home, names=(skill,))
    assert result[str(manifest.parent)] == "skipped (unmanaged)"
    assert manifest.read_bytes() == before
    assert result[str(_skill_manifest(fake_home, ".codex", skill).parent)] == "installed"


@pytest.mark.parametrize("skill", PACKAGED_SKILL_NAMES)
def test_install_skills_updates_a_stale_managed_file(fake_home: Path, skill: str) -> None:
    packaged = (resources.files("agops") / "skills" / skill / "SKILL.md").read_bytes()
    manifest = _skill_manifest(fake_home, ".codex", skill)
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        f"---\nname: {skill}\nmetadata:\n  managed-by: agops\n---\nOld content.\n",
        encoding="utf-8",
    )
    result = install_skills(fake_home)
    assert result[str(manifest.parent)] == "installed"
    assert manifest.read_bytes() == packaged
    assert _skill_manifest(fake_home, ".claude", skill).exists() == (skill == "agops-notes")


def test_setup_rerun_keeps_an_existing_profiles_notes_target(
    bare_remote: str, tmp_path: Path, fake_home: Path, recording_runner
) -> None:
    _, runner = recording_runner
    runtime = tmp_path / "rt"
    _setup(bare_remote, runtime, fake_home, which_for("agops-mcp"), runner)
    config = config_path(fake_home)
    data = json.loads(config.read_text(encoding="utf-8"))
    vault = str(tmp_path / "vault")
    data["profiles"]["default"]["notes_target"] = vault
    jira = {"site": "https://example.com", "projects": ["EXAMPLE"]}
    data["profiles"]["default"]["jira"] = jira
    config.write_text(json.dumps(data), encoding="utf-8")

    _setup(None, runtime, fake_home, which_for("agops-mcp"), runner)
    again = json.loads(config.read_text(encoding="utf-8"))
    assert again["profiles"]["default"]["notes_target"] == vault
    assert again["profiles"]["default"]["jira"] == jira


def _preference(hub: Hub, key: str, body: str, scope: str = "global") -> None:
    hub.add_knowledge(scope, key, key, body, "codex", "s1", kind="preference")


def test_render_instructions_lists_only_global_preferences(local_hub: Path) -> None:
    hub = Hub(local_hub, profile="default")
    assert render_instructions(hub) == INSTRUCTIONS
    _preference(hub, "visual-pages", "Make a\n  web page.")
    _preference(hub, "repo-style", "Not here.", scope="project:acme")
    rendered = render_instructions(hub)
    section = rendered.split(PREFERENCE_HEADING, 1)[1]
    assert "- Make a web page." in section and "Not here." not in rendered
    assert rendered.rstrip().endswith("<!-- END AGOPS MANAGED -->")


def test_preference_changes_refresh_the_user_instruction_files(
    local_hub: Path, fake_home: Path
) -> None:
    claude = fake_home / ".claude" / "CLAUDE.md"
    claude.parent.mkdir(parents=True)
    merge_managed_block(claude, INSTRUCTIONS, backup=False)
    claude.write_text("# Mine\n\n" + claude.read_text(encoding="utf-8"), encoding="utf-8")
    codex = fake_home / ".codex" / "AGENTS.md"
    codex.parent.mkdir(parents=True)
    codex.symlink_to(claude)
    hub = Hub(local_hub, profile="default")

    # A hub the profile config does not name never rewrites the user's files.
    _preference(hub, "visual-pages", "Make a web page.")
    assert "Make a web page." not in claude.read_text(encoding="utf-8")

    save_profiles(Profiles("default", {"default": {"repo": str(local_hub)}}), fake_home)
    event = hub.add_knowledge(
        "global", "page-links", "Links", "Link the page.", "codex", "s1", kind="preference"
    )
    assert event["instructions_refreshed"] == [str(codex)]  # the symlinked file, once
    text = claude.read_text(encoding="utf-8")
    assert text.startswith("# Mine") and "- Link the page." in text
    assert "- Make a web page." in text and text.count("BEGIN AGOPS MANAGED") == 1
    assert codex.is_symlink()
    assert refresh_instructions(hub, fake_home) == []  # already current

    hub.retire_knowledge("global", "page-links", "merged", "codex", "s1")
    assert "Link the page." not in claude.read_text(encoding="utf-8")


def test_refresh_skips_files_without_the_managed_block(local_hub: Path, fake_home: Path) -> None:
    claude = fake_home / ".claude" / "CLAUDE.md"
    claude.parent.mkdir(parents=True)
    claude.write_text("# Only mine\n", encoding="utf-8")
    hub = Hub(local_hub, profile="default")
    save_profiles(Profiles("default", {"default": {"repo": str(local_hub)}}), fake_home)
    _preference(hub, "visual-pages", "Make a web page.")
    assert claude.read_text(encoding="utf-8") == "# Only mine\n"
    assert not (fake_home / ".codex" / "AGENTS.md").exists()
