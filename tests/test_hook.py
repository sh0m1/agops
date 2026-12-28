from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "agops-hook.mjs"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def run_hook_script(script: str, tmp_path: Path) -> dict:
    program = f"const {{ evaluateHook }} = await import({json.dumps(HOOK.as_uri())});\n{script}"
    output = subprocess.run(
        [shutil.which("node") or "node", "--input-type=module", "-e", program],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ).stdout
    return json.loads(output)


def prompt_context(loaded: str, preferences: list[dict], tmp_path: Path) -> str | None:
    """Run the hook's UserPromptSubmit path with stubbed hub and CLAUDE.md content."""
    script = f"""
let state = null;
const result = evaluateHook(
  {{ session_id: 's', hook_event_name: 'UserPromptSubmit', cwd: {json.dumps(str(tmp_path))} }},
  {{
    projects: [],
    loadState: () => state,
    saveState: (_, next) => {{ state = next; }},
    repositoryFingerprint: () => null,
    hubHead: () => null,
    instructionText: () => {json.dumps(loaded)},
    activePreferences: () => {json.dumps(preferences)},
  }},
);
process.stdout.write(JSON.stringify(result));
"""
    result = run_hook_script(script, tmp_path)
    return result.get("hookSpecificOutput", {}).get("additionalContext")


def test_prompt_hook_skips_preferences_already_in_claude_md(tmp_path: Path) -> None:
    preferences = [
        {"key": "a", "scope": "global", "body": "Answer\n  briefly."},
        {"key": "b", "scope": "global", "body": "Run the tests."},
    ]
    context = prompt_context("## Standing preferences - Answer briefly.", preferences, tmp_path)
    assert context is not None
    assert "Run the tests." in context
    assert "Answer" not in context


def test_prompt_hook_is_silent_when_claude_md_has_every_preference(tmp_path: Path) -> None:
    preferences = [{"key": "a", "scope": "global", "body": "Answer briefly."}]
    assert prompt_context("- Answer briefly.", preferences, tmp_path) is None


def test_compaction_preserves_pending_work_and_prompts_for_checkpoint(tmp_path: Path) -> None:
    result = run_hook_script(
        """
const before = {
  dirty: true,
  attempts: 1,
  project: 'widgets',
  workspace: 'platform',
  repository: { digest: 'before-edit' },
  hubHead: 'before-edit',
  preferenceDigest: 'old-preferences',
};
let state = { ...before };
let checkedHead;
const dependencies = {
  projects: new Map(),
  loadState: () => state,
  saveState: (_, next) => { state = next; },
  repositoryFingerprint: () => ({ digest: 'after-edit' }),
  hubHead: () => 'after-edit',
  hubRecordedSince: (head) => { checkedHead = head; return false; },
};
const session = { session_id: 's' };
const compact = evaluateHook(
  { ...session, hook_event_name: 'SessionStart', source: 'compact' }, dependencies,
);
const after = { ...state };
const stop = evaluateHook({ ...session, hook_event_name: 'Stop' }, dependencies);
evaluateHook({ ...session, hook_event_name: 'SessionStart', source: 'clear' }, dependencies);
process.stdout.write(JSON.stringify({ before, after, compact, stop, checkedHead, cleared: state }));
""",
        tmp_path,
    )

    before = result["before"]
    del before["preferenceDigest"]
    assert result["after"] == before
    assert result["checkedHead"] == before["hubHead"]
    reminder = result["compact"]["hookSpecificOutput"]["additionalContext"]
    assert "hub brief" in reminder and "checkpoint" in reminder
    assert result["stop"]["decision"] == "block"
    assert result["cleared"]["dirty"] is False
    assert result["cleared"]["attempts"] == 0


CAPTURE_HARNESS = """
const { captureLink } = await import(%(hook)s);
const options = {};
const store = new Map(Object.entries(%(seed)s));
const calls = [];
const index = [];
const files = %(files)s;
const dependencies = {
  agent: %(agent)s,
  appendIndex: (entry) => index.push(entry),
  readLink: (agent, session) => structuredClone(store.get(`${agent}-${session}`) ?? null),
  writeLink: (record) => store.set(`${record.agent}-${record.session}`, structuredClone(record)),
  tmux: (args) => {
    calls.push(args);
    if (args[0] === 'show-options') return options[args.at(-1)] ?? '';
    if (args[0] === 'display-message') return %(command)s;
    if (args[0] === 'set-option' && args[1] === '-p') options[args[4]] = args[5];
    if (args[0] === 'set-option' && args[1] === '-pu') delete options[args[4]];
    return '';
  },
  readText: (file) => {
    if (!(file in files)) throw new Error('missing');
    return files[file];
  },
  planIds: () => ['shared-plan', 'shared-plan-extra', 'other-plan'],
  jiraProjects: () => ['PLATFORM', 'OPS'],
  env: { TMUX: '/tmp/tmux-1/default,1,0', TMUX_PANE: '%%9', ...%(env)s },
};
const changed = [];
for (const input of %(events)s) {
  changed.push(captureLink(input, input.hook_event_name, '/work', dependencies) !== null);
}
const records = Object.fromEntries(store);
process.stdout.write(JSON.stringify({ records, calls, options, changed, index }));
"""


def run_capture(
    events: list[dict],
    tmp_path: Path,
    files: dict | None = None,
    agent: str = "claude",
    env: dict | None = None,
    pane_command: str = "claude",
    seed: dict | None = None,
) -> dict:
    """Feed hook events to captureLink with an in-memory link store and a fake tmux."""
    program = CAPTURE_HARNESS % {
        "hook": json.dumps(HOOK.as_uri()),
        "files": json.dumps(files or {}),
        "events": json.dumps(events),
        "agent": json.dumps(agent),
        "env": json.dumps(env or {}),
        "command": json.dumps(pane_command),
        "seed": json.dumps(seed or {}),
    }
    output = subprocess.run(
        [shutil.which("node") or "node", "--input-type=module", "-e", program],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    ).stdout
    return json.loads(output)


def event(name: str, session: str = "s1", **fields) -> dict:
    return {"session_id": session, "hook_event_name": name, **fields}


def tool(name: str, tool_input: dict, response: object = "", session: str = "s1") -> dict:
    return event(
        "PostToolUse", session, tool_name=name, tool_input=tool_input, tool_response=response
    )


def test_stop_records_files_named_on_clip_lines(tmp_path: Path) -> None:
    message = "\n".join(
        [
            "Draft ready. Say go to create the issues.",
            "",
            "/tmp/pad/issues/pkg-B.md",
            "clip /tmp/pad/issues/pkg-B.md",
            "`clip /tmp/pad/notes.txt`",
            "clip /tmp/pad/gone.md",
            "clip /tmp/pad/$f",
            "Run clip /tmp/pad/inline.md if you like.",
        ]
    )
    result = run_capture(
        [event("Stop", last_assistant_message=message), event("Stop", last_assistant_message="ok")],
        tmp_path,
        files={
            "/tmp/pad/issues/pkg-B.md": "# B",
            "/tmp/pad/notes.txt": "n",
            "/tmp/pad/inline.md": "i",
        },
    )

    assert result["changed"] == [True, False]
    files = result["records"]["claude-s1"]["files"]
    assert [entry["path"] for entry in files] == ["/tmp/pad/notes.txt", "/tmp/pad/issues/pkg-B.md"]
    assert files[1]["title"] == "pkg-B.md"


def test_capture_expands_the_home_folder_in_page_add_paths(tmp_path: Path) -> None:
    page = "<html><head><title>Home page</title></head></html>"
    home = str(tmp_path)
    result = run_capture(
        [
            tool("Bash", {"command": "agops page add ~/notes/a.html --plan other-plan"}, "ok"),
            tool("Bash", {"command": 'agops page add "$HOME/notes/b.html" --plan other-plan'}),
            tool("Bash", {"command": "agops page add '~/notes/c.html' --plan other-plan"}, "ok"),
        ],
        tmp_path,
        files={
            f"{home}/notes/a.html": page,
            f"{home}/notes/b.html": page,
            "/work/~/notes/c.html": page,
        },
    )

    paths = [entry["path"] for entry in result["records"]["claude-s1"]["pages"]]
    assert f"{home}/notes/a.html" in paths
    assert f"{home}/notes/b.html" in paths
    # A single-quoted `~` stays literal, as in the shell.
    assert "/work/~/notes/c.html" in paths
    assert all("/work/~/notes/a" not in path for path in paths)


def test_capture_skips_shell_variables_and_missing_page_files(tmp_path: Path) -> None:
    page = "<html><head><title>Real</title></head></html>"
    result = run_capture(
        [
            tool(
                "Bash", {"command": 'for f in a b; do agops page add "$f" --plan other-plan; done'}
            ),
            tool("Bash", {"command": "agops page add ${f%%:*} --plan other-plan"}),
            tool("Bash", {"command": 'agops page add "$W/x.html" --plan other-plan'}),
            tool("Bash", {"command": "agops page add gone.html --plan other-plan"}),
            tool("Bash", {"command": "agops page add real.html --plan other-plan"}),
        ],
        tmp_path,
        files={"/work/real.html": page},
    )

    assert result["changed"] == [False, False, False, False, True]
    pages = result["records"]["claude-s1"]["pages"]
    assert [entry["path"] for entry in pages] == ["/work/real.html"]


def test_capture_records_artifacts_mcp_publishes(tmp_path: Path) -> None:
    page = "<html><head><title>Pilot</title></head></html>"
    url = "https://claude.ai/artifact/pilot-1"
    response = [{"type": "text", "text": json.dumps({"url": url, "version": "1-a"})}]
    result = run_capture(
        [
            tool(
                "mcp__claude-artifacts__publish_files",
                {"title": "Pilot", "files": [{"as": "index.html", "path": "/work/pilot.html"}]},
                response,
            ),
            tool("mcp__claude-artifacts__edit_version", {"slug": "x", "edits": []}, response),
            tool(
                "mcp__claude-artifacts__publish_version",
                {"content": "<html>"},
                [{"type": "text", "text": '{"isError": true}'}],
            ),
        ],
        tmp_path,
        files={"/work/pilot.html": page},
    )

    assert result["changed"] == [True, True, False]
    artifacts = result["records"]["claude-s1"]["artifacts"]
    assert len(artifacts) == 1
    assert (artifacts[0]["url"], artifacts[0]["title"]) == (url, "Pilot")
    assert artifacts[0]["path"] == "/work/pilot.html"


def test_capture_records_claims_pages_artifacts_and_jira_keys(tmp_path: Path) -> None:
    page = "<html><head><title>Design  page</title></head></html>"
    result = run_capture(
        [
            event("SessionStart", source="startup"),
            event("UserPromptSubmit", prompt="Check PLATFORM-563, TASK-14 and OPS-7 please"),
            tool(
                "mcp__agops__hub_claim_task",
                {"plan_id": "shared-plan", "task_id": "first", "cwd": "/work"},
                [{"type": "text", "text": '{"ok": true}'}],
            ),
            tool(
                "Bash",
                {"command": "agops page add docs/other.html --plan other-plan --task t2"},
                {"stdout": "Added", "stderr": ""},
            ),
            tool(
                "Artifact",
                {"file_path": "/work/docs/other.html"},
                "Published https://claude.ai/code/artifact/abc-123 (private)",
            ),
            tool(
                "Bash",
                {"command": "acli jira workitem view OPS-9 --json && echo OPS-11 | head -1"},
                {"stdout": "{}"},
            ),
            tool("Read", {"file_path": "/work/x.html"}),
        ],
        tmp_path,
        files={"/work/docs/other.html": page},
    )

    assert [(e["tool"], e["plan"], e["source"]) for e in result["index"]] == [
        ("Artifact", "shared-plan", "session")
    ]
    record = result["records"]["claude-s1"]
    assert result["changed"] == [True, True, True, True, True, True, False]
    assert (record["plan"], record["task"], record["source"]) == ("shared-plan", "first", "claim")
    assert record["sources"]["page"]["plan"] == "other-plan"
    assert record["sources"]["page"]["task"] == "t2"
    assert record["pages"][0]["path"] == "/work/docs/other.html"
    assert record["pages"][0]["title"] == "Design page"
    assert record["artifacts"][0]["url"] == "https://claude.ai/code/artifact/abc-123"
    assert record["artifacts"][0]["title"] == "Design page"
    assert [entry["key"] for entry in record["jira"]] == ["OPS-9", "PLATFORM-563", "OPS-7"]
    assert {entry["source"] for entry in record["jira"]} == {"acli", "prompt"}
    assert record["tmux"] == {"socket": "/tmp/tmux-1/default", "pane": "%9"}
    assert "please" not in json.dumps(record)
    assert result["options"]["@agops_link"] == "shared-plan/first · OPS-9"
    assert result["options"]["@agops_link_session"] == "claude:s1"


def test_capture_indexes_mcp_artifact_publishes(tmp_path: Path) -> None:
    tagged = (
        '<html><head><meta name="agops-plan" content="other-plan">'
        '<meta name="agops-task" content="t2"><title>Run  report</title></head></html>'
    )
    claim = [{"type": "text", "text": '{"ok": true}'}]
    result = run_capture(
        [
            event("SessionStart", source="startup"),
            tool(
                "mcp__agops__hub_claim_task", {"plan_id": "shared-plan", "task_id": "first"}, claim
            ),
            tool(
                "mcp__claude-artifacts__publish_version",
                {"content": tagged},
                '{"url": "https://claude.ai/artifact/a1"}',
            ),
            tool(
                "mcp__claude-artifacts__publish_files",
                {
                    "files": [
                        {"as": "css/site.css", "path": "/work/site.css"},
                        {"as": "index.html", "path": "/work/page.html"},
                    ]
                },
                '{"url": "https://claude.ai/artifact/b2"}',
            ),
            tool(
                "mcp__claude-artifacts__edit_version",
                {"slug": "a1", "edits": []},
                '{"url": "https://claude.ai/artifact/a1"}',
            ),
            tool(
                "mcp__claude-artifacts__publish_version",
                {"content": "<html></html>"},
                '{"isError": true, "url": "https://claude.ai/artifact/c3"}',
            ),
        ],
        tmp_path,
        files={"/work/page.html": "<title>Page file</title>"},
    )
    index = result["index"]
    assert [(e["url"], e["plan"], e["task"], e["source"], e["tool"]) for e in index] == [
        ("https://claude.ai/artifact/a1", "other-plan", "t2", "meta", "publish_version"),
        ("https://claude.ai/artifact/b2", "shared-plan", "first", "session", "publish_files"),
        ("https://claude.ai/artifact/a1", "shared-plan", "first", "session", "edit_version"),
    ]
    assert index[0]["title"] == "Run report" and index[0]["path"] is None
    assert index[1]["path"] == "/work/page.html" and index[1]["title"] == "Page file"
    assert index[2]["title"] == "Run report"
    assert {e["agent"] for e in index} == {"claude"} and {e["session"] for e in index} == {"s1"}
    assert [a["url"] for a in result["records"]["claude-s1"]["artifacts"]] == [
        "https://claude.ai/artifact/a1",
        "https://claude.ai/artifact/b2",
    ]


def test_artifact_index_append_is_private_and_never_throws(tmp_path: Path) -> None:
    state = tmp_path / "state"
    blocked = tmp_path / "blocked"
    blocked.write_text("file")
    program = f"""
const {{ appendArtifactIndex }} = await import({json.dumps(HOOK.as_uri())});
process.env.AGOPS_STATE_DIR = {json.dumps(str(state))};
appendArtifactIndex({{ url: 'first' }});
appendArtifactIndex({{ url: 'second' }});
process.env.AGOPS_STATE_DIR = {json.dumps(str(blocked))};
appendArtifactIndex({{ url: 'third' }});
"""
    subprocess.run(
        [shutil.which("node") or "node", "--input-type=module", "-e", program],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    index = state / "artifacts.jsonl"
    assert [json.loads(line) for line in index.read_text().splitlines()] == [
        {"url": "first"},
        {"url": "second"},
    ]
    assert index.stat().st_mode & 0o777 == 0o600
    assert state.stat().st_mode & 0o777 == 0o700


def test_capture_skips_failed_commands_and_tool_errors(tmp_path: Path) -> None:
    result = run_capture(
        [
            event("SessionStart", source="startup"),
            tool(
                "Bash",
                {"command": "agops task claim shared-plan first --cwd ."},
                {"stdout": "", "stderr": "agops: Unknown plan: shared-plan"},
            ),
            tool(
                "mcp__agops__hub_complete_task",
                {"plan_id": "shared-plan", "task_id": "first"},
                [{"type": "text", "text": '{"ok": false, "error": "not claimed"}'}],
            ),
            tool(
                "Bash",
                {
                    "command": "cd ~/agops && AGOPS_ACTOR=x uv run agops --json"
                    " task checkpoint other-plan t2 --summary s"
                },
                {"stdout": '{"ok": true}', "stderr": ""},
            ),
            tool(
                "Bash",
                {"command": "cat > t.py <<'EOF'\nagops task claim shared-plan first\nEOF"},
                {"stdout": "", "stderr": ""},
            ),
            tool("Bash", {"command": "agops task claim ghost-plan t1"}, {"stdout": "ok"}),
            tool("Bash", {"command": "agops page add a.html --plan ghost-plan"}, {"stdout": "ok"}),
        ],
        tmp_path,
    )

    record = result["records"]["claude-s1"]
    assert result["changed"] == [True, False, False, True, False, False, False]
    assert (record["plan"], record["task"], record["source"]) == ("other-plan", "t2", "claim")


def test_capture_html_edits_take_the_plan_from_meta_or_file_name(tmp_path: Path) -> None:
    named = "/work/pages/shared-plan-extra-design.html"
    tagged = "/work/pages/notes.html"
    result = run_capture(
        [
            tool("Write", {"file_path": named, "content": "<title>Extra</title>"}),
            tool("Edit", {"file_path": tagged}, session="s2"),
            tool("Edit", {"file_path": "/work/pages/gone.html"}, session="s3"),
            tool("Write", {"file_path": "/work/pages/unrelated.html"}, session="s4"),
        ],
        tmp_path,
        files={
            named: "<title>Extra</title>",
            tagged: '<meta name="agops-plan" content="other-plan"><title>Notes</title>',
            "/work/pages/unrelated.html": "<p>no title</p>",
        },
    )

    records = result["records"]
    assert records["claude-s1"]["plan"] == "shared-plan-extra"
    assert records["claude-s1"]["source"] == "page"
    assert records["claude-s2"]["plan"] == "other-plan"
    assert "claude-s3" not in records
    assert records["claude-s4"]["plan"] is None
    assert records["claude-s4"]["pages"][0]["title"] == "unrelated.html"


def test_clear_in_the_same_pane_carries_the_link_over(tmp_path: Path) -> None:
    result = run_capture(
        [
            event("SessionStart", "old", source="startup"),
            tool(
                "mcp__agops__hub_claim_task",
                {"plan_id": "shared-plan", "task_id": "first"},
                "{}",
                session="old",
            ),
            event("UserPromptSubmit", "old", prompt="PLATFORM-1"),
            event("SessionEnd", "old", reason="clear"),
            event("SessionStart", "new", source="clear"),
            event("SessionEnd", "new", reason="logout"),
        ],
        tmp_path,
    )

    old, new = result["records"]["claude-old"], result["records"]["claude-new"]
    assert old["ended_at"] and new["ended_at"]
    assert (new["plan"], new["task"]) == ("shared-plan", "first")
    assert [entry["key"] for entry in new["jira"]] == ["PLATFORM-1"]
    label_sets = [call for call in result["calls"] if call[:2] == ["set-option", "-p"]]
    carried = ["set-option", "-p", "-t", "%9", "@agops_link", "shared-plan/first · PLATFORM-1"]
    assert carried in label_sets
    assert result["options"].get("@agops_link") is None
    assert result["options"]["@agops_link_session"] == "claude:new"


def test_hook_writes_a_private_link_file_and_survives_bad_input(tmp_path: Path) -> None:
    (tmp_path / ".local/share/agops/repo/memory/plans/shared-plan").mkdir(parents=True)
    node = shutil.which("node") or "node"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "AGOPS_HOOK_STATE_DIR": str(tmp_path / "hook-state"),
    }
    payload = tool(
        "Bash",
        {"command": "agops task claim shared-plan first --cwd ."},
        {"stdout": "claimed", "stderr": ""},
    )
    payload.update(cwd=str(tmp_path), transcript_path=str(tmp_path / ".codex/sessions/x.jsonl"))
    for text in (json.dumps(payload), "not json"):
        done = subprocess.run(
            [node, str(HOOK)], input=text, capture_output=True, text=True, env=env, check=False
        )
        assert done.returncode == 0

    link = tmp_path / ".local/state/agops/links/codex-s1.json"
    assert link.stat().st_mode & 0o777 == 0o600
    assert link.parent.stat().st_mode & 0o777 == 0o700
    record = json.loads(link.read_text())
    assert (record["agent"], record["plan"], record["task"]) == ("codex", "shared-plan", "first")
    assert not list(link.parent.glob(".*.tmp"))


def test_capture_codex_marks_the_pane_only_when_codex_is_its_command(tmp_path: Path) -> None:
    owned = run_capture(
        [event("SessionStart", source="startup")], tmp_path, agent="codex", pane_command="codex"
    )
    assert owned["options"] == {"@agops_link_session": "codex:s1"}
    assert owned["records"]["codex-s1"]["tmux"]["pane"] == "%9"

    worker = run_capture(
        [event("SessionStart", source="startup")], tmp_path, agent="codex", pane_command="claude"
    )
    assert worker["options"] == {}
    assert worker["records"]["codex-s1"]["tmux"] is None
    assert not [call for call in worker["calls"] if call[0] == "set-option"]


def test_capture_headless_claude_leaves_the_pane_alone(tmp_path: Path) -> None:
    events = [event("SessionStart", source="startup"), event("SessionEnd", reason="other")]
    headless = run_capture(events, tmp_path, env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
    assert headless["options"] == {}
    assert headless["records"]["claude-s1"]["tmux"] is None
    assert not [call for call in headless["calls"] if call[0] == "set-option"]
    assert headless["records"]["claude-s1"]["ended_at"]

    for env in ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, {}):
        interactive = run_capture([event("SessionStart", source="startup")], tmp_path, env=env)
        assert interactive["options"]["@agops_link_session"] == "claude:s1"
        assert interactive["records"]["claude-s1"]["tmux"]["pane"] == "%9"


def _sets(result: dict) -> list[list[str]]:
    return [call for call in result["calls"] if call[0] == "set-option"]


def test_capture_a_prompt_creates_the_record_and_marker_without_a_session_start(
    tmp_path: Path,
) -> None:
    result = run_capture([event("UserPromptSubmit", prompt="hello")], tmp_path)
    record = result["records"]["claude-s1"]
    assert record["tmux"] == {"socket": "/tmp/tmux-1/default", "pane": "%9"}
    assert result["options"]["@agops_link_session"] == "claude:s1"
    # A second prompt finds the pane in place and makes no tmux call.
    again = run_capture(
        [event("UserPromptSubmit", prompt="a"), event("UserPromptSubmit", prompt="b")], tmp_path
    )
    assert len([c for c in _sets(again) if "@agops_link_session" in c]) == 1


def test_capture_a_claim_event_repairs_a_record_without_a_pane(tmp_path: Path) -> None:
    claim = tool("mcp__agops__hub_claim_task", {"plan_id": "shared-plan", "task_id": "first"}, "ok")
    headless = run_capture(
        [event("UserPromptSubmit", prompt="hello"), claim],
        tmp_path,
        env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
    )
    assert headless["records"]["claude-s1"]["tmux"] is None
    assert not _sets(headless)

    old = {"version": 1, "agent": "claude", "session": "s1", "tmux": None}
    result = run_capture([claim], tmp_path, seed={"claude-s1": old})
    assert result["records"]["claude-s1"]["tmux"]["pane"] == "%9"
    assert result["options"]["@agops_link_session"] == "claude:s1"
    assert result["options"]["@agops_link"] == "shared-plan/first"


def test_capture_a_changed_pane_updates_the_record_and_the_same_pane_makes_no_call(
    tmp_path: Path,
) -> None:
    start = event("SessionStart", source="startup")
    claim = tool("mcp__agops__hub_claim_task", {"plan_id": "shared-plan", "task_id": "first"}, "ok")
    same = run_capture([start, claim], tmp_path)
    marker_sets = [c for c in _sets(same) if "@agops_link_session" in c]
    assert len(marker_sets) == 1  # only the SessionStart call

    old = {"version": 1, "agent": "claude", "session": "s1", "tmux": {"socket": "x", "pane": "%4"}}
    moved = run_capture([claim], tmp_path, seed={"claude-s1": old})
    assert moved["records"]["claude-s1"]["tmux"] == {"socket": "/tmp/tmux-1/default", "pane": "%9"}
    assert moved["options"]["@agops_link_session"] == "claude:s1"

    current = {**old, "tmux": {"socket": "x", "pane": "%9"}}
    kept = run_capture([claim], tmp_path, seed={"claude-s1": current})
    assert not [c for c in _sets(kept) if "@agops_link_session" in c]


def test_stop_warns_once_for_live_session_claim_despite_hub_commit(tmp_path: Path) -> None:
    result = run_hook_script(
        """
let state = { dirty: true, attempts: 0, hubHead: 'old', repository: null };
let claims = ['example-plan/task'];
const deps = {
  projects: new Map(), loadState: () => state, saveState: (_, next) => { state = next; },
  repositoryFingerprint: () => null, hubHead: () => 'new', hubRecordedSince: () => true,
  sessionClaims: () => claims,
};
const input = { session_id: 's', hook_event_name: 'Stop' };
const first = evaluateHook(input, deps);
const second = evaluateHook({ ...input, stop_hook_active: true }, deps);
claims = [];
evaluateHook(input, deps);
claims = ['example-plan/task'];
const again = evaluateHook(input, deps);
process.stdout.write(JSON.stringify({ first, second, again }));
""",
        tmp_path,
    )
    assert result["first"]["decision"] == "block"
    assert "checkpoint and release" in result["first"]["reason"]
    assert result["second"] == {}
    assert result["again"]["decision"] == "block"


def test_stop_reads_actual_claim_events(tmp_path: Path) -> None:
    events = tmp_path / ".local" / "share" / "agops" / "repo" / "memory" / "events"
    events = events / datetime.now(UTC).strftime("%Y/%m/%d")
    events.mkdir(parents=True)
    (events / "001.json").write_text(json.dumps({
        "type": "task_claimed", "plan_id": "example-plan", "task_id": "task",
        "session": "claim-session", "payload": {"lease_until": "2099-01-01T00:00:00Z"},
    }))
    result = run_hook_script(
        """
let state = { dirty: false, attempts: 0, repository: null };
const deps = { projects: new Map(), loadState: () => state,
  saveState: (_, next) => { state = next; }, repositoryFingerprint: () => null };
const input = { session_id: 's', hook_event_name: 'Stop' };
evaluateHook({ ...input, hook_event_name: 'PostToolUse', tool_name: 'mcp__agops__hub_claim_task',
  tool_response: { content: [{ type: 'text', text: JSON.stringify({ session: 'claim-session' }) }] }
}, deps);
process.stdout.write(JSON.stringify(evaluateHook(input, deps)));
""", tmp_path,
    )
    assert result["decision"] == "block"
    assert "example-plan/task" in result["reason"]


def test_stop_tracks_prefixed_cli_claim_session(tmp_path: Path) -> None:
    result = run_hook_script(
        """
let state = { dirty: false, attempts: 0, repository: null };
let seen = [];
const deps = { projects: new Map(), loadState: () => state,
  saveState: (_, next) => { state = next; }, repositoryFingerprint: () => null,
  sessionClaims: (sessions) => {
    seen = sessions; return sessions.includes('worker') ? ['p/t'] : [];
  } };
const input = { session_id: 'client', hook_event_name: 'PostToolUse', tool_name: 'Bash',
  tool_input: { command: 'AGOPS_SESSION=worker AGOPS_ACTOR=agent agops task claim p t --cwd .' },
  tool_response: { stdout: 'claimed' } };
evaluateHook(input, deps);
const stop = evaluateHook({ ...input, hook_event_name: 'Stop' }, deps);
process.stdout.write(JSON.stringify({ seen, stop }));
""", tmp_path,
    )
    assert "worker" in result["seen"]
    assert result["stop"]["decision"] == "block"
