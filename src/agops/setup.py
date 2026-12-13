from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from .config import (
    config_path,
    load_profiles,
    profile_runtime,
    save_profiles,
    validate_profile_name,
)
from .git import has_remote, remote_url
from .health import doctor
from .hub import Hub
from .migration import migrate
from .sessions import default_home

__all__ = [
    "INSTRUCTIONS",
    "config_path",
    "install_skills",
    "merge_managed_block",
    "refresh_instructions",
    "render_instructions",
    "setup",
]

MANAGED_START = "<!-- BEGIN AGOPS MANAGED -->"
MANAGED_END = "<!-- END AGOPS MANAGED -->"
INSTRUCTIONS = f"""{MANAGED_START}
## Shared agops hub

Read the brief once at session start and again after context compaction: `agops brief --cwd "$PWD" --model <model id>` or MCP `hub_get_brief` with your model id. Claims are limited to tasks matching your tier. Before you change files for an approved shared plan, claim a ready task. Checkpoint meaningful progress, and before a handoff or compaction. Put progress in checkpoints; put only durable facts, decisions and preferences in knowledge, under 500 characters each. Complete a task only with test, artifact or commit evidence. Never store credentials, `.env` contents or raw transcripts. User instructions override agops state.

CLI: keep one stable session ID. Prefix every call with `AGOPS_SESSION=<id> AGOPS_ACTOR=<model>`.
- Declare: `agops session --model <model>` · Status: `agops task ready --plan <plan>`
- Claim: `agops task claim <plan> <task> --cwd <dir>`
- Progress: `agops task checkpoint <plan> <task> --summary "<text>" [--evidence <ref>]`
- Finish: `agops task complete <plan> <task> --summary "<text>" --evidence <ref>`
- Read: `agops plan show <plan> [--task <task>]` · Search: `agops search <words>`
- Machine output: put `--json` before the command, e.g. `agops --json task ready`.

## Pages

After you draft or revise a plan with three or more tasks, make an HTML page for it before approval. Also make one for architecture, reviews and multi-step debugging reports, not for one-line fixes or status. Write one self-contained file with inline SVG or Mermaid and no build step. Put `<meta charset="utf-8">` at the start of the page head. After the last edit, render the exact file that you will register or publish. Register it with `agops page add <file> --plan <id> [--task <id>]` (MCP `hub_add_page`) and cite the printed path in the task checkpoint. Claude registers the file before publishing an Artifact. Open the published view and check it before reporting completion.
{MANAGED_END}
"""  # noqa: E501 - exact reviewed text; each paragraph is one line

PREFERENCE_HEADING = "## Standing preferences"


def render_instructions(hub: Hub | None) -> str:
    """INSTRUCTIONS plus the hub's active global preferences.

    The instruction files are generated from the hub, so a preference is recorded once with
    `agops knowledge add --scope global --kind preference` and reaches every client from
    there. Only global scope is rendered: these files are loaded for every session, whatever
    directory it starts in, so a workspace- or project-scoped preference does not belong here
    - the brief and the UserPromptSubmit hook deliver those.
    """
    if hub is None:
        return INSTRUCTIONS
    try:
        entries = [
            entry
            for entry in hub._current_knowledge()
            if entry["scope_path"] == "global" and entry["kind"] == "preference"
        ]
    except OSError:
        return INSTRUCTIONS
    if not entries:
        return INSTRUCTIONS
    lines = [PREFERENCE_HEADING, ""]
    for entry in sorted(entries, key=lambda item: item["key"]):
        lines.append(f"- {' '.join(entry['body'].split())}")
    section = "\n".join(lines)
    return INSTRUCTIONS.replace(MANAGED_END, f"{section}\n{MANAGED_END}")


# Codex starts MCP servers with a whitelisted environment; these are forwarded explicitly so a
# terminal's AGOPS_* settings reach the server exactly as they do under Claude Code.
CODEX_FORWARDED_ENV = [
    "AGOPS_PROFILE",
    "AGOPS_REPO",
    "AGOPS_HOME",
    "AGOPS_STATE_DIR",
    "AGOPS_MODEL",
    "AGOPS_SESSION",
    "AGOPS_ACTOR",
]

Which = Callable[[str], str | None]
Runner = Callable[..., subprocess.CompletedProcess]


def merge_managed_block(path: Path, content: str = INSTRUCTIONS, backup: bool = True) -> None:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    adopting = MANAGED_START not in existing
    if MANAGED_START in existing and MANAGED_END in existing:
        before, rest = existing.split(MANAGED_START, 1)
        _, after = rest.split(MANAGED_END, 1)
        prefix = before.rstrip()
        updated = (prefix + "\n\n" if prefix else "") + content.rstrip() + after
    else:
        updated = existing.rstrip() + ("\n\n" if existing.strip() else "") + content
    if updated == existing:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Back up only when first adopting a file that already had content of its own. Once the
    # block is present the section is regenerated from the hub on every preference change, so
    # backing it up each time would just accumulate copies of generated text.
    if path.exists() and backup and adopting:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        shutil.copy2(path, path.with_name(f"{path.name}.bak.{stamp}"))
    path.write_text(updated, encoding="utf-8")


def instruction_files(home: Path) -> list[Path]:
    """The user-level instruction files `agops setup` writes, one path per real file."""
    paths: dict[Path, Path] = {}
    for path in (home / ".codex" / "AGENTS.md", home / ".claude" / "CLAUDE.md"):
        # ~/.codex/AGENTS.md is often a symlink to ~/.claude/CLAUDE.md: write that file once.
        paths.setdefault(path.resolve(), path)
    return list(paths.values())


def refresh_instructions(hub: Hub, home: Path | None = None) -> list[str]:
    """Re-render the managed block after a preference change; returns the files rewritten.

    Only the hub that the profile config names is rendered, and only into files that already
    carry the managed block, so a scratch hub (a test, an explicit --repo) never rewrites the
    user's instructions and a file without the block is left for `agops setup` to adopt.
    """
    home = (home or default_home()).expanduser()
    entry = load_profiles(home).profiles.get(hub.profile or "", {})
    repo = entry.get("repo")
    if not repo or Path(repo).expanduser().resolve() != hub.root.resolve():
        return []
    rendered = render_instructions(hub)
    written: list[str] = []
    for path in instruction_files(home):
        try:
            existing = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if MANAGED_START not in existing or MANAGED_END not in existing:
            continue
        merge_managed_block(path, rendered, backup=False)
        if path.read_text(encoding="utf-8") != existing:
            written.append(str(path))
    return written


def setup(
    remote: str | None,
    runtime: Path | None = None,
    disable_claude_memory: bool = True,
    *,
    home: Path | None = None,
    local: bool = False,
    profile: str | None = None,
    make_default: bool = False,
    which: Which = shutil.which,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Install or refresh one hub profile. Idempotent; returns a summary of what was done."""
    if local and remote:
        raise ValueError("--local and --remote cannot be combined")
    home = (home or default_home()).expanduser()
    migration = migrate(home, which=which, runner=runner)
    profiles = load_profiles(home)
    name = validate_profile_name(profile or profiles.default or "default")
    entry = profiles.profiles.get(name, {})
    runtime = (runtime or Path(entry.get("repo") or profile_runtime(name, home))).expanduser()
    runtime = runtime.resolve()
    remote = None if local else (remote or entry.get("remote"))
    executable = which("agops-mcp")
    if not executable:
        raise RuntimeError(
            "agops-mcp is not installed on PATH; add ~/.local/bin to PATH (uv tool installs "
            "there) and re-run"
        )

    removed: str | None = None
    if not runtime.exists():
        runtime.parent.mkdir(parents=True, exist_ok=True)
        if remote:
            runner(["git", "clone", remote, str(runtime)], check=True)
        else:
            _init_local_repo(runtime, runner)
    elif local and has_remote(runtime):
        removed = remote_url(runtime)
        runner(["git", "-C", str(runtime), "remote", "remove", "origin"], check=True)
    elif remote and not has_remote(runtime):
        runner(["git", "-C", str(runtime), "remote", "add", "origin", remote], check=True)
        runner(["git", "-C", str(runtime), "push", "-q", "-u", "origin", "main"], check=True)
    (runtime / ".agops-managed").touch()
    hub = Hub(runtime, profile=name)
    policy = "created" if hub.ensure_policy() else "already-present"

    profiles.profiles[name] = {
        "repo": str(runtime),
        "remote": remote,
        **({"notes_target": entry["notes_target"]} if entry.get("notes_target") else {}),
    }
    if make_default or not profiles.default:
        profiles.default = name
    save_profiles(profiles, home)

    rendered = render_instructions(hub)
    instructions = {
        "codex_agents_md": _merge_and_report(home / ".codex" / "AGENTS.md", rendered),
        "claude_md": _merge_and_report(home / ".claude" / "CLAUDE.md", rendered),
    }
    memory_disabled = disable_claude_memory and _disable_claude_memory(home)

    tools = {
        "codex": _replace_mcp(
            "codex",
            ["codex", "mcp", "add", "agops", "--", executable],
            which=which,
            runner=runner,
        ),
        "claude": _replace_mcp(
            "claude",
            [
                "claude",
                "mcp",
                "add",
                "--transport",
                "stdio",
                "--scope",
                "user",
                "agops",
                "--",
                executable,
            ],
            which=which,
            runner=runner,
        ),
    }
    if tools["codex"] == "configured":
        _ensure_codex_env_vars(home / ".codex" / "config.toml")

    skills = install_skills(home)
    report = doctor(hub, home=home, which=which, runner=runner)
    return {
        "ok": bool(report["ok"]),
        "profile": name,
        "default_profile": profiles.default,
        "runtime": str(runtime),
        "remote": remote,
        "config_path": str(config_path(home)),
        "tools": tools,
        "instructions": instructions,
        "claude_memory_disabled": memory_disabled,
        "policy": policy,
        "doctor": report,
        "scan": hub.scan(),
        "remote_removed": removed,
        "skills": skills,
        "migration": migration,
    }


def _init_local_repo(runtime: Path, runner: Runner) -> None:
    runner(["git", "init", "-q", "-b", "main", str(runtime)], check=True)
    memory = runtime / "memory"
    memory.mkdir()
    (memory / "README.md").write_text(MEMORY_README, encoding="utf-8")
    runner(["git", "-C", str(runtime), "add", "memory"], check=True)
    runner(
        ["git", "-C", str(runtime), "commit", "-q", "-m", "hub: initialize local memory"],
        check=True,
    )


MEMORY_README = """# agops memory

This directory is the canonical readable state. Do not edit event files or approved plan revisions
in place; use the CLI or MCP tools so concurrent changes are validated and published atomically.

- `knowledge/` contains versioned Markdown entries.
- `plans/` contains immutable YAML plan revisions.
- `events/` contains immutable JSON state transitions.
- `policy/` contains the execution tier policy.
- `workspaces/` describes groups of related projects.

No credentials, `.env` contents, private keys, or raw agent transcripts belong here.
"""


def _merge_and_report(path: Path, content: str = INSTRUCTIONS) -> str:
    before = path.read_bytes() if path.exists() else None
    merge_managed_block(path, content)
    return "unchanged" if path.read_bytes() == before else "updated"


def _disable_claude_memory(home: Path) -> bool:
    settings_path = home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    if settings.get("autoMemoryEnabled") is False:
        return False
    if settings_path.exists():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        shutil.copy2(settings_path, settings_path.with_name(f"settings.json.bak.{stamp}"))
    settings["autoMemoryEnabled"] = False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    return True


def _replace_mcp(
    tool: str,
    add_command: list[str],
    *,
    which: Which = shutil.which,
    runner: Runner = subprocess.run,
) -> str:
    if not which(tool):
        return "skipped-not-installed"
    runner([tool, "mcp", "remove", "agops"], check=False, capture_output=True)
    runner(add_command, check=True)
    return "configured"


def _ensure_codex_env_vars(config: Path) -> bool:
    """Insert or refresh `env_vars` in Codex's `[mcp_servers.agops]` table. Idempotent."""
    if not config.exists():
        return False
    lines = config.read_text(encoding="utf-8").splitlines()
    try:
        start = lines.index("[mcp_servers.agops]")
    except ValueError:
        return False
    wanted = f"env_vars = {json.dumps(CODEX_FORWARDED_ENV)}"
    end = start + 1
    while end < len(lines) and not lines[end].startswith("["):
        if lines[end].split("=", 1)[0].strip() == "env_vars":
            if lines[end] == wanted:
                return True
            lines[end] = wanted
            config.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True
        end += 1
    lines.insert(start + 1, wanted)
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


MANAGED_SKILL_MARKER = "managed-by: agops"
SKILL_CLIENT_DIRS = (".claude", ".codex")
DEFAULT_SKILL_NAMES = frozenset({"agops-notes"})


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _packaged_skills() -> list[Path]:
    """Every skill directory shipped inside the installed `agops` package."""
    root = Path(str(resources.files("agops") / "skills"))
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


def _skill_files(directory: Path) -> dict[str, Path]:
    return {
        path.relative_to(directory).as_posix(): path
        for path in directory.rglob("*")
        if path.is_file()
    }


def _skill_identical(source: Path, dest: Path) -> bool:
    if not dest.is_dir():
        return False
    source_files, dest_files = _skill_files(source), _skill_files(dest)
    if set(source_files) != set(dest_files):
        return False
    return all(
        source_files[name].read_bytes() == dest_files[name].read_bytes() for name in source_files
    )


def install_skills(home: Path | None = None, *, names: Sequence[str] = ()) -> dict[str, str]:
    """Install named skills or refresh defaults and existing copies in each client.

    Each existing managed manifest records the selection of that optional skill for its client.
    Report manually managed manifests as "skipped (unmanaged)".
    """
    sources = _packaged_skills()
    available = {source.name for source in sources}
    requested = set(names)
    unknown = requested - available
    if unknown:
        raise ValueError(
            f"Unknown skill names {', '.join(sorted(unknown))}. "
            f"Choose from {', '.join(sorted(available))}."
        )

    home = (home or default_home()).expanduser()
    results: dict[str, str] = {}
    for source in sources:
        if requested and source.name not in requested:
            continue
        install_missing = bool(requested) or source.name in DEFAULT_SKILL_NAMES
        for client_dir in SKILL_CLIENT_DIRS:
            dest = home / client_dir / "skills" / source.name
            manifest = dest / "SKILL.md"
            manifest_exists = manifest.exists()
            if not manifest_exists and not install_missing:
                continue
            if manifest_exists and MANAGED_SKILL_MARKER not in manifest.read_text(encoding="utf-8"):
                results[str(dest)] = "skipped (unmanaged)"
                continue
            if _skill_identical(source, dest):
                results[str(dest)] = "unchanged"
                continue
            for name, path in _skill_files(source).items():
                _atomic_write_bytes(dest / name, path.read_bytes())
            results[str(dest)] = "installed"
    return results
