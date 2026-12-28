from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import project as make_project

from agops import cli, pull_requests
from agops import jira as jira_cache
from agops.config import config_path
from agops.hub import Hub
from agops.notes import NotesBridge
from agops.picker_screen import PickerScreen, styled_lines
from agops.session_view import (
    MARKER_FORMAT,
    NOTIFY_MS,
    PANE_FORMAT,
    PICK_ACTIONS,
    STYLES,
    Pane,
    Picker,
    PlanInfo,
    SessionView,
    agent_panes,
    backfill_markers,
    color_wanted,
    current_pane,
    detail_lines,
    detail_preview,
    detail_rows,
    find_pane,
    guess_from_project,
    guess_from_title,
    label_for,
    link_session,
    local_time,
    match_record,
    pane_heading,
    parse_panes,
    plan_entry,
    plan_jira,
    render,
    render_table,
    session_block,
    set_labels,
    skip_script,
    todo_text,
    vim_options,
)
from agops.sessions import (
    LINK_LIST_LIMIT,
    add_jira,
    link_path,
    links_dir,
    list_links,
    new_link,
    prune_links,
    read_link,
    remove_jira,
    set_link_source,
    write_link,
)
from agops.state import TaskState, load_state
from agops.todos import parse_todos

CLAUDE = "3900b659-3a26-40f2-9975-d4d7b4eacfb4"
CODEX = "019abcde-1234-7890-abcd-0123456789ab"


def _line(*fields: str) -> str:
    return "\t".join(fields)


PANES = "\n".join(
    [
        _line(
            "%0", "0:1.1", "zsh", "2.1.332", "/w/a", "✳ Shared plan cooperation", CLAUDE, "", "", ""
        ),
        _line(
            "%3",
            "0:2.1",
            "codex",
            "codex",
            "/w/b",
            f"codex | fixing things | {CODEX[:29]}...",
            "",
            "",
            f"{CODEX[:29]}...",
            "",
        ),
        _line("%4", "0:3.1", "zsh", "zsh", "/w/c", "host.local", "", "", "", ""),
    ]
)


class FakeTmux:
    """Answers `tmux list-panes`, `display-message` and `set-option`, recording the calls.

    `current` is the pane that `display-message -p` with no target names: the pane under
    the popup.
    """

    def __init__(
        self, panes: str = PANES, labels: dict[str, str] | None = None, current: str = ""
    ) -> None:
        self.panes = panes
        self.labels = dict(labels or {})
        self.current = current
        self.socket = "/tmp/tmux-1/default"
        self.markers: dict[str, str] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        args = argv[1:]
        out = ""
        if args[:2] == ["list-panes", "-a"]:
            if args[3] == PANE_FORMAT:
                out = "".join(
                    "\t".join(
                        (fields := line.split(chr(9)))[:9]
                        + [self.markers.get(fields[0], fields[9])]
                    )
                    + "\n"
                    for line in self.panes.splitlines()
                )
            elif args[3] == MARKER_FORMAT:
                out = "".join(
                    "\t".join(
                        [
                            (fields := line.split(chr(9)))[0],
                            self.markers.get(fields[0], fields[9]),
                            fields[6],
                            fields[8],
                            fields[3],
                            fields[4],
                        ]
                    )
                    + "\n"
                    for line in self.panes.splitlines()
                )
            else:
                out = "".join(
                    f"{line.split(chr(9))[0]}\t{self.labels.get(line.split(chr(9))[0], '')}\n"
                    for line in self.panes.splitlines()
                )
        elif args[:3] == ["display-message", "-p", "#{socket_path}"]:
            out = self.socket + "\n"
        elif args[:3] == ["display-message", "-p", "#{pane_id}"]:
            out = self.current + "\n" if self.current else ""
        elif args[0] == "display-message" and args[1] == "-p":
            pane = args[3]
            out = "".join(line + "\n" for line in self.panes.splitlines() if line.startswith(pane))
        elif args[0] == "set-option" and args[4] == "@agops_link_session":
            self.markers[args[3]] = args[5]
        elif args[0] == "set-option":
            if args[1] == "-pu":
                self.labels.pop(args[3], None)
            else:
                self.labels[args[3]] = args[5]
        return subprocess.CompletedProcess(argv, 0, out, "")


def _plans() -> dict[str, PlanInfo]:
    def info(plan_id: str, title: str, status: str, projects: set[str]) -> PlanInfo:
        from agops.session_view import tokens

        return PlanInfo(
            plan_id,
            title,
            status,
            frozenset(projects),
            {"t1": "Task one"},
            frozenset(tokens(plan_id) | tokens(title)),
        )

    return {
        "billing-production-service": info(
            "billing-production-service",
            "Billing production service for multiple customers",
            "draft",
            {"acme-billing"},
        ),
        "payments-billing-comms": info(
            "payments-billing-comms",
            "Payments <-> Billing communication hardening",
            "active",
            {"acme-billing", "acme-infra"},
        ),
        "billing-old-thing": info(
            "billing-old-thing", "Billing production preparation", "cancelled", {"acme-infra"}
        ),
        "network-isolation": info(
            "network-isolation", "Network isolation", "active", {"acme-network"}
        ),
    }


@pytest.fixture(autouse=True)
def no_live_tmux(monkeypatch: pytest.MonkeyPatch) -> FakeTmux:
    """No test may read or label the user's real tmux panes, or change the clipboard."""
    fake = FakeTmux()
    monkeypatch.setattr("agops.session_view.TMUX_RUNNER", fake)
    monkeypatch.setattr("agops.session_view.COPY_RUNNER", Recorder("real pbcopy must not run", 99))
    monkeypatch.delenv("TMUX_PANE", raising=False)
    return fake


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGOPS_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def hub(local_hub: Path, plan_file: Path) -> Hub:
    hub = Hub(local_hub, profile="default")
    hub.draft_plan(plan_file, "codex", "one")
    return hub


# Panes


def test_parse_panes_detects_claude_and_codex_and_ignores_shells() -> None:
    panes = parse_panes(PANES + "\nbroken line\n")
    assert [pane.agent for pane in panes] == ["claude", "codex", None]
    claude, codex, _ = panes
    assert claude.session == CLAUDE and claude.name == "Shared plan cooperation"
    assert codex.codex_prefix == CODEX[:29] and codex.name == "fixing things"
    assert find_pane("0:2", panes) is codex and find_pane("%4", panes) is None


def test_codex_prefix_falls_back_to_the_title_marker() -> None:
    pane = Pane("%9", "1:1.1", "w", "codex", "/", f"codex | x | {CODEX[:29]}...")
    assert pane.codex_prefix == CODEX[:29]
    assert Pane("%9", "1:1.1", "w", "codex", "/", "codex").codex_prefix is None


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Ready | Review release notes | project", "Review release notes"),
        ("Working | Tasks 0/2 | Fix | picker ⠦ project", "Fix | picker"),
        ("Ready", "Ready"),
    ],
)
def test_codex_pane_uses_the_conversation_title(title: str, name: str) -> None:
    pane = replace(parse_panes(PANES)[1], title=f"codex | {title} | {CODEX[:29]}...")
    assert pane.name == name


def _marker_line(command: str, marker: str, claude: str = "", codex: str = "") -> str:
    return _line("%7", "0:4.1", "w", command, "/w/d", "title", claude, "", codex, marker)


def test_marker_alone_makes_an_agent_pane_and_joins_its_record() -> None:
    claude, codex, shell = (
        parse_panes(_marker_line("2.1.0", f"claude:{CLAUDE}"))[0],
        parse_panes(_marker_line("codex", f"codex:{CODEX}"))[0],
        parse_panes(_marker_line("2.1.0", f"codex:{CODEX}"))[0],
    )
    assert (claude.agent, claude.session) == ("claude", CLAUDE)
    assert (codex.agent, codex.session) == ("codex", CODEX)
    assert (shell.agent, shell.session) == ("codex", CODEX)
    records = [new_link("claude", CLAUDE), new_link("codex", CODEX), new_link("codex", "x" * 40)]
    assert match_record(claude, records)["session"] == CLAUDE
    assert match_record(codex, records)["session"] == CODEX
    assert match_record(claude, records[1:]) is None
    assert agent_panes([claude, codex]) == [claude, codex]


def test_a_codex_pane_with_no_session_id_still_shows() -> None:
    # Two Codex panes in one folder: the backfill cannot mark either, and the title has no
    # session id. The pane must still show in the list and the picker, with no record.
    pane = parse_panes(_marker_line("codex", ""))[0]
    assert (pane.agent, pane.session) == ("codex", None)
    assert agent_panes([pane]) == [pane]
    assert match_record(pane, [new_link("codex", CODEX)]) is None
    assert (
        "no session id"
        in pane_heading(
            {"agent": "codex", "target": "0:4.1", "pane": "%7", "name": "title", "session": None}
        )[1]
    )
    with pytest.raises(ValueError, match="no session id"):
        link_session(None, None, pane=pane)  # type: ignore[arg-type]


def test_claude_session_option_wins_over_a_different_marker() -> None:
    other = "11111111-2222-3333-4444-555555555555"
    pane = parse_panes(_marker_line("2.1.0", f"claude:{other}", claude=CLAUDE))[0]
    assert (pane.agent, pane.session) == ("claude", CLAUDE)
    mixed = parse_panes(_marker_line("codex", f"claude:{other}", codex=f"{CODEX[:29]}..."))[0]
    assert (mixed.agent, mixed.session) == ("codex", CODEX[:29])


def test_empty_or_malformed_marker_is_not_an_agent_pane() -> None:
    for marker in ("", "claude:", ":abc", "gemini:abc", "claude", "plain text"):
        pane = parse_panes(_marker_line("zsh", marker))[0]
        assert pane.agent is None and pane.session is None, marker
        assert agent_panes([pane]) == []


def test_backfill_sets_the_marker_only_for_an_open_record_on_the_same_pane_and_socket() -> None:
    def record(agent: str, session: str, pane: str, socket: str, **extra: Any) -> dict:
        link = new_link(agent, session)
        link["tmux"] = {"socket": socket, "pane": pane}
        link.update(extra)
        return link

    here = "/tmp/tmux-1/default"
    panes = "\n".join(
        [
            _marker_line("zsh", "").replace("%7", "%1"),
            _marker_line("zsh", "").replace("%7", "%2"),
            _marker_line("zsh", "").replace("%7", "%3"),
            _marker_line("zsh", "").replace("%7", "%4"),
            _marker_line("zsh", f"claude:{CLAUDE}").replace("%7", "%5"),
            _marker_line("zsh", "", claude=CLAUDE).replace("%7", "%6"),
            _marker_line("codex", "").replace("%7", "%8"),
        ]
    )
    older = record("claude", "old", "%1", here, updated_at="2026-11-01T00:00:00Z")
    newer = record("claude", "new", "%1", here, updated_at="2026-11-02T00:00:00Z")
    records = [
        older,
        newer,
        record("claude", "ended", "%2", here, ended_at="2026-11-03T00:00:00Z"),
        record("claude", "other-socket", "%3", "/tmp/tmux-2/default"),
        record("claude", "other-pane", "%99", here),
        record("claude", "marked", "%5", here),
        record("claude", "tracked", "%6", here),
        new_link("claude", "no-tmux"),
        record("codex", "wrong-agent", "%4", here),  # a Codex record never follows its pane id
        record("claude", "on-codex", "%8", here),  # a Claude record never marks a Codex pane
    ]
    fake = FakeTmux(panes)
    assert backfill_markers(records, fake) == 1
    assert fake.markers == {"%1": "claude:new"}
    assert backfill_markers(records[:0], fake) == 0


def test_backfill_marks_a_codex_pane_from_the_newest_open_record_of_its_folder() -> None:
    def record(session: str, cwd: str, updated: str, **extra: Any) -> dict:
        link = new_link("codex", session)
        # The Codex hook can name a pane that is not its own: the pane id must not count.
        link.update(cwd=cwd, updated_at=updated, tmux={"socket": "/s", "pane": "%1"}, **extra)
        return link

    def pane(pane_id: str, command: str, marker: str, cwd: str, codex: str = "") -> str:
        line = _marker_line(command, marker, codex=codex)
        return line.replace("%7", pane_id).replace("/w/d", cwd)

    panes = "\n".join(
        [
            pane("%1", "zsh", "", "/w/one"),  # not a Codex pane
            pane("%2", "codex", "", "/w/one"),
            pane("%3", "codex", "codex:ended-session", "/w/two"),  # stale marker is replaced
            pane("%4", "codex", "", "/w/twins"),  # two Codex panes in one folder: no marker
            pane("%5", "codex", "", "/w/twins"),
            pane("%6", "codex", "", "/w/three", codex="tracked-by-status-tool"),
            pane("%8", "codex", "claude:other", "/w/four"),  # another agent's marker stays
            pane("%9", "codex", "", "/w/none"),  # no record for the folder
        ]
    )
    records = [
        record("one-old", "/w/one", "2026-11-01T00:00:00Z"),
        record("one-new", "/w/one", "2026-11-02T00:00:00Z"),
        record("one-ended", "/w/one", "2026-11-03T00:00:00Z", ended_at="2026-11-03T00:00:00Z"),
        record("two", "/w/two", "2026-11-01T00:00:00Z"),
        record("twin", "/w/twins", "2026-11-01T00:00:00Z"),
        record("three", "/w/three", "2026-11-01T00:00:00Z"),
        record("four", "/w/four", "2026-11-01T00:00:00Z"),
    ]
    fake = FakeTmux(panes)
    assert backfill_markers(records, fake) == 2
    assert fake.markers == {"%2": "codex:one-new", "%3": "codex:two"}
    assert backfill_markers(records, fake) == 0  # nothing left to change


def test_link_round_trip_is_atomic_and_private(state_dir: Path) -> None:
    record = set_link_source(new_link("claude", CLAUDE), "claim", "plan-a", "t1")
    path = write_link(record)
    assert path == link_path("claude", CLAUDE) and path.parent == links_dir()
    assert read_link("claude", CLAUDE)["plan"] == "plan-a"
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no temp file left
    assert path.stat().st_mode & 0o077 == 0
    path.write_text("{not json")
    assert read_link("claude", CLAUDE) is None and list_links() == []
    with pytest.raises(ValueError):
        write_link({"agent": "other", "session": "x"})


def test_manual_wins_over_claim_and_clear_restores_the_claim(state_dir: Path) -> None:
    record = new_link("claude", CLAUDE)
    set_link_source(record, "page", "plan-page")
    assert (record["plan"], record["source"]) == ("plan-page", "page")
    set_link_source(record, "claim", "plan-claim", "t2")
    assert (record["plan"], record["task"], record["source"]) == ("plan-claim", "t2", "claim")
    set_link_source(record, "manual", "plan-manual")
    set_link_source(record, "claim", "plan-later", "t3")  # a later claim does not override
    assert (record["plan"], record["task"], record["source"]) == ("plan-manual", None, "manual")
    set_link_source(record, "manual", None)
    assert (record["plan"], record["source"]) == ("plan-later", "claim")
    with pytest.raises(ValueError):
        set_link_source(record, "title", "x")


def test_jira_keys_are_deduplicated_newest_first_and_capped() -> None:
    record = new_link("codex", CODEX)
    add_jira(record, ["PLATFORM-1", "PLATFORM-2", "PLATFORM-1"], "prompt")
    add_jira(record, ["PLATFORM-2"], "manual")
    assert [(e["key"], e["source"]) for e in record["jira"]] == [
        ("PLATFORM-2", "manual"),
        ("PLATFORM-1", "prompt"),
    ]
    add_jira(record, [f"OPS-{n}" for n in range(30)], "acli")
    assert len(record["jira"]) == LINK_LIST_LIMIT
    remove_jira(record, ["OPS-0"])
    assert "OPS-0" not in {e["key"] for e in record["jira"]}
    remove_jira(record)
    assert record["jira"] == []


def test_prune_removes_only_old_ended_records(state_dir: Path) -> None:
    now = datetime.now(UTC)
    old = new_link("claude", "old")
    old["ended_at"] = (now - timedelta(days=20)).isoformat().replace("+00:00", "Z")
    recent = new_link("claude", "recent")
    recent["ended_at"] = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    for record in (old, recent, new_link("codex", "live")):
        write_link(record)
    assert prune_links(now=now) == 1
    assert sorted(r["session"] for r in list_links()) == ["live", "recent"]


# Join and guesses


def test_match_record_joins_claude_by_id_and_merges_codex_records() -> None:
    claude, codex, shell = parse_panes(PANES)
    full = set_link_source(new_link("codex", CODEX), "claim", "plan-a", "t1")
    full["updated_at"] = "2026-11-27T10:00:00Z"
    partial = set_link_source(new_link("codex", CODEX[:29]), "manual", "plan-b")
    partial["updated_at"] = "2026-11-27T11:00:00Z"
    add_jira(partial, ["PLATFORM-5"], "manual")
    records = [new_link("claude", CLAUDE), full, partial]
    assert match_record(claude, records)["session"] == CLAUDE
    merged = match_record(codex, records)
    assert merged["session"] == CODEX
    assert (merged["plan"], merged["source"]) == ("plan-b", "manual")
    assert set(merged["sources"]) == {"claim", "manual"}
    assert [e["key"] for e in merged["jira"]] == ["PLATFORM-5"]
    assert match_record(shell, records) is None
    assert match_record(claude, [full]) is None


def test_title_guess_needs_two_shared_words_no_tie_and_an_open_plan() -> None:
    plans = _plans()
    assert guess_from_title("Billing production preparation", plans) == (
        "billing-production-service"
    )
    assert guess_from_title("billing-dependency-diagram-plan", plans) is None  # one word
    assert guess_from_title("network isolation", plans) == "network-isolation"
    assert guess_from_title("", plans) is None


def test_project_guess_prefers_the_only_active_plan() -> None:
    plans = _plans()
    assert guess_from_project("acme-network", plans) == "network-isolation"
    assert guess_from_project("acme-infra", plans) == "payments-billing-comms"  # cancelled skipped
    assert guess_from_project("acme-billing", plans) == "payments-billing-comms"  # only active
    assert guess_from_project("unknown", plans) is None and guess_from_project(None, plans) is None


def test_label_marks_guesses_and_adds_the_first_jira_key() -> None:
    assert label_for({"plan": None}) == ""
    assert label_for({"plan": "p", "task": "t", "jira": [{"key": "OPS-1"}]}) == "p/t · OPS-1"
    assert label_for({"plan": "p", "guess": True, "jira": []}) == "p?"


def test_entries_join_records_and_guess_without_storing(
    hub: Hub, state_dir: Path, tmp_path: Path
) -> None:
    repo = make_project(tmp_path / "widgets")  # its origin is the plan's acme-widgets project
    record = set_link_source(new_link("codex", CODEX), "claim", "shared-plan", "first")
    record["pages"] = [{"path": "/w/p.html", "title": "Page", "at": "2026-11-27T10:00:00Z"}]
    write_link(record)
    view = SessionView(hub, runner=FakeTmux(PANES.replace("/w/a", str(repo))))
    claude, codex = view.entries()
    assert claude["project"] == "acme-widgets"
    assert (claude["plan"], claude["source"], claude["guess"]) == ("shared-plan", "cwd", True)
    assert claude["label"] == "shared-plan?" and claude["linked"] is False
    assert (codex["plan"], codex["task"], codex["source"]) == ("shared-plan", "first", "claim")
    assert codex["task_title"] == "First task" and codex["plan_status"] == "draft"
    assert [r["session"] for r in list_links()] == [CODEX]  # the guess was not stored
    view.enrich([codex])
    # A draft plan has no task state yet.
    assert codex["task_status"] is None and codex["docs"] == [] and codex["todos"] == []
    add_jira(codex, ["PLATFORM-1"], "prompt")
    text = render(codex, {"PLATFORM-1": {"hint": "acli login needed"}})
    assert "task     first\n" in text and "Pages (this session)" in text
    assert "PLATFORM-1    acli login needed" in text
    assert "guess" in render(claude)
    assert view.find("0:1", [claude, codex]) is claude
    assert view.find(CODEX[:8], [claude, codex]) is codex
    assert "shared-plan?" in render_table([claude, codex])


def test_set_labels_changes_only_what_differs() -> None:
    tmux = FakeTmux(labels={"%0": "same", "%3": "stale"})
    entries = [
        {"pane": "%0", "label": "same"},
        {"pane": "%3", "label": ""},
        {"pane": "%4", "label": "new"},
    ]
    assert set_labels(entries, runner=tmux) == 2
    assert tmux.labels == {"%0": "same", "%4": "new"}


# Manual link


def test_link_session_validates_and_reuses_the_full_codex_record(hub: Hub, state_dir: Path) -> None:
    _, codex, _ = parse_panes(PANES)
    with pytest.raises(ValueError, match="Unknown plan"):
        link_session(hub, "missing", pane=codex)
    with pytest.raises(ValueError, match="Unknown task"):
        link_session(hub, "shared-plan", "nope", pane=codex)
    with pytest.raises(ValueError, match="needs a plan"):
        link_session(hub, None, "first", pane=codex)
    with pytest.raises(ValueError, match="No agent session"):
        link_session(hub, "shared-plan")
    write_link(set_link_source(new_link("codex", CODEX), "claim", "shared-plan", "first"))
    record = link_session(hub, "shared-plan", "second", ["PLATFORM-9"], pane=codex)
    assert record["session"] == CODEX and record["source"] == "manual"
    assert record["tmux"] == {"pane": "%3", "target": "0:2.1"}
    cleared = link_session(hub, None, jira=["PLATFORM-9"], clear=True, pane=codex)
    assert (cleared["task"], cleared["source"], cleared["jira"]) == ("first", "claim", [])
    assert [r["session"] for r in list_links()] == [CODEX]


def test_cli_link_and_show_by_pane(hub: Hub, state_dir: Path, no_live_tmux: FakeTmux) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(
        ["--repo", str(hub.root), "sessions", "link", "shared-plan", "--pane", "%0"]
    )
    out = cli.dispatch(args)
    assert out == f"claude {CLAUDE[:8]} (%0): shared-plan (manual)"
    args = parser.parse_args(["--repo", str(hub.root), "--json", "sessions", "show", "%0"])
    entry = cli.dispatch(args)
    assert (entry["plan"], entry["source"]) == ("shared-plan", "manual")
    json.dumps(entry)  # JSON-safe after enrich
    assert no_live_tmux.labels == {"%0": "shared-plan"}


def test_plan_docs_is_read_only(
    hub: Hub, fake_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / "reference"
    docs.mkdir()
    (docs / "shared-plan-design.html").write_text(
        '<meta charset="utf-8"><title>Design</title>', encoding="utf-8"
    )
    (docs / "other.md").write_text("# Other\n", encoding="utf-8")
    vault = tmp_path / "vault"
    bridge = NotesBridge(hub)
    bridge.connect(vault)
    (vault / "notes.yaml").write_text(f"docs:\n  reference: {docs}\n", encoding="utf-8")
    before = sorted(p.relative_to(vault) for p in vault.rglob("*"))
    found = bridge.plan_docs(["shared-plan", "missing", "shared-plan"])
    assert list(found) == ["shared-plan", "missing"]
    assert [(d["kind"], d["title"]) for d in found["shared-plan"]] == [("page", "Design")]
    assert found["shared-plan"][0]["path"] == str(docs / "shared-plan-design.html")
    assert found["missing"] == []
    assert sorted(p.relative_to(vault) for p in vault.rglob("*")) == before


def test_picker_doc_cache_tracks_file_and_folder_changes(
    hub: Hub, fake_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    page = docs / "shared-plan-design.html"
    page.write_text("<title>First</title><p>Body</p>", encoding="utf-8")
    vault = tmp_path / "vault"
    bridge = NotesBridge(hub)
    bridge.connect(vault)
    settings = vault / "notes.yaml"
    settings.write_text(f"docs:\n  reference: {docs}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    reads = []
    read_text = Path.read_text

    def track_read(path, *args, **kwargs):
        if path.parent == docs:
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track_read)

    def found():
        return NotesBridge(hub).plan_docs(["shared-plan"], cache=True)["shared-plan"]

    assert found()[0]["title"] == "First"
    assert found()[0]["title"] == "First"
    assert reads == [page]
    cache = next((tmp_path / "cache").rglob("*.json"))
    assert "Body" not in cache.read_text()
    assert cache.stat().st_mode & 0o777 == 0o600

    page.write_text("<title>Updated</title>", encoding="utf-8")
    assert found()[0]["title"] == "Updated"
    renamed = page.with_name("shared-plan-new.html")
    page.rename(renamed)
    assert [doc["path"] for doc in found()] == [str(renamed)]
    cache.write_text("{", encoding="utf-8")
    assert found()[0]["title"] == "Updated"
    assert reads == [page, page, renamed, renamed]
    renamed.unlink()
    assert found() == []
    page.write_text("<title>Restored</title>", encoding="utf-8")
    assert found()[0]["title"] == "Restored"
    monkeypatch.setenv("XDG_CACHE_HOME", str(page))  # A file cannot contain a cache directory.
    assert found()[0]["title"] == "Restored"
    settings.write_text("docs: []\n", encoding="utf-8")
    assert found() == []


# Picker

ITEM = {
    "key": "PLATFORM-7",
    "fields": {
        "summary": "Rotate the build cache keys",
        "status": {"name": "Open", "statusCategory": {"key": "new"}},
        "assignee": None,
    },
}


def plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


NOTIFY = ["tmux", "display-message", "-d", str(NOTIFY_MS)]  # a message in the status line


def _said(tmux: FakeTmux, message: str) -> bool:
    """True when the picker showed the message in the tmux status line."""
    return [*NOTIFY, message] in tmux.calls


class FakeFzf:
    """Answers each fzf call in turn and keeps the argv, the input and the preview files."""

    def __init__(self, *answers: tuple[int, str]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], str]] = []
        self.previews: list[dict[str, str]] = []

    def __call__(self, argv: list[str], input: str = "", **_: Any) -> subprocess.CompletedProcess:
        self.calls.append((argv, input))
        if "--preview" in argv:
            folder = Path(argv[argv.index("--preview") + 1].split()[1].rsplit("/", 1)[0])
            self.previews.append(
                {f.stem: f.read_text() for f in sorted(folder.iterdir()) if f.is_file()}
            )
        code, out = self.answers.pop(0)
        return subprocess.CompletedProcess(argv, code, out, "")


class Recorder:
    def __init__(self, stdout: str = "", code: int = 0) -> None:
        self.stdout, self.code = stdout, code
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.code, self.stdout, "")


@pytest.fixture
def pick_env(
    hub: Hub, state_dir: Path, fake_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[list[str]]:
    """A vault with the plan note, a Jira profile and cache; no real acli or refresh process."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    spawned: list[list[str]] = []
    monkeypatch.setattr(jira_cache, "spawn_refresh", lambda keys: spawned.append(keys) or True)
    monkeypatch.setattr(jira_cache, "ACLI_RUNNER", Recorder("real acli must not run", 99))
    vault = tmp_path / "Vault"
    (vault / ".obsidian").mkdir(parents=True)
    NotesBridge(hub).connect(vault / "agops")
    note = vault / "agops" / "plans" / "active" / "shared-plan.md"
    if not note.exists():
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("# Shared plan\n", encoding="utf-8")
    config = config_path(fake_home)
    data = json.loads(config.read_text(encoding="utf-8"))
    data["profiles"]["default"]["jira"] = {
        "site": "example.atlassian.net",
        "projects": ["PLATFORM", "OPS"],
    }
    config.write_text(json.dumps(data), encoding="utf-8")
    return spawned


def _codex_record() -> dict[str, Any]:
    record = set_link_source(new_link("codex", CODEX), "claim", "shared-plan", "first")
    record["pages"] = [{"path": "/w/p.html", "title": "Design", "at": "2026-11-27T10:00:00Z"}]
    record["artifacts"] = [{"url": "https://claude.ai/code/artifact/abc", "title": "Design"}]
    return add_jira(record, ["PLATFORM-7"], "prompt")


def test_dry_run_writes_one_preview_per_pane_and_prunes_stale_labels(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    write_link(_codex_record())
    tmux = FakeTmux(labels={"%4": "archive-demo", "%3": "stale"})
    result = Picker(hub, runner=tmux).dry_run()
    assert result["previews"] == 2 and len(result["lines"]) == 2
    assert result["lines"][1].startswith("0:2.1  codex ")
    assert result["lines"][1].endswith("shared-plan/first · PLATFORM-7")
    assert tmux.labels == {"%3": "shared-plan/first · PLATFORM-7"}  # %4 is not an agent pane
    assert pick_env == [["PLATFORM-7"]]  # a missing cache entry refreshes in the background


def test_picker_backfills_the_marker_of_a_codex_pane_before_it_lists_panes(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    # Codex in a plain folder: no tmux-agent-status option, no title marker, no hook marker.
    panes = _line("%5", "0:3.1", "codex", "codex", "/w/e", "Check things | user", *[""] * 4)
    record = new_link("codex", CODEX)
    record.update(cwd="/w/e", updated_at="2026-11-27T10:00:00Z")
    write_link(record)
    tmux = FakeTmux(panes)
    result = Picker(hub, runner=tmux).dry_run()
    assert tmux.markers == {"%5": f"codex:{CODEX}"}
    assert result["lines"][0].startswith("0:3.1  codex ")


def test_enter_jumps_to_the_pane_and_removes_the_previews(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    write_link(_codex_record())
    tmux = FakeTmux()
    fzf = FakeFzf((0, "\n%3\t0:2.1  codex\n"))
    assert Picker(hub, runner=tmux, fzf_runner=fzf).run() == 0
    argv, lines = fzf.calls[0]
    binds = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--bind"]
    assert "--no-input" in argv and "--expect" not in argv
    assert {
        "enter:print()+accept",
        "J:print(open-link)+accept",
        "D:print(cancel)+accept",
    } <= set(binds)
    assert f"j:down+transform:{skip_script('down')}" in binds  # past the group line
    assert "load:pos(1)" in binds  # no pane under the popup
    # tab marks and moves like j and k, so it never stops on the group line
    assert f"tab:toggle+down+transform:{skip_script('down')}" in binds
    assert f"btab:toggle+up+transform:{skip_script('up')}" in binds
    assert not any(bind.startswith(("ctrl-j:", "ctrl-k:", "ctrl-n:", "ctrl-p:")) for bind in binds)
    assert plain(lines).splitlines()[0].startswith("%0\t0:1.1  claude")
    preview = fzf.previews[0]["%3"]
    assert "\x1b[" in preview  # the preview is in color
    assert "plan     shared-plan" in plain(preview)
    assert "PLATFORM-7    refreshing" in plain(preview)
    jumps = [call[1:] for call in tmux.calls if call[1] in {"switch-client", "select-window"}]
    assert jumps == [["switch-client", "-t", "%3"], ["select-window", "-t", "%3"]]
    assert ["tmux", "select-pane", "-t", "%3"] in tmux.calls
    preview = argv[argv.index("--preview") + 1]
    assert not Path(preview.split()[1].rsplit("/", 1)[0]).exists()


def test_cli_show_text_includes_the_cached_jira_status(hub: Hub, pick_env: list[list[str]]) -> None:
    write_link(_codex_record())
    jira_cache.write_cached(
        {"key": "PLATFORM-7", "summary": "Rotate cache", "status": "Open",
         "fetched_at": datetime.now(UTC).isoformat()}
    )  # fmt: skip
    args = cli.build_parser().parse_args(["--repo", str(hub.root), "sessions", "show", "%3"])
    out = cli.dispatch(args)
    assert "PLATFORM-7    Open  Rotate cache" in out
    assert pick_env == []  # a fresh entry starts no refresh


def _binds(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "--bind"]


def _detail_position(lines: str, key: int) -> str:
    position = next(
        index for index, row in enumerate(lines.splitlines()[3:], 1) if row.startswith(f"{key}\t")
    )
    return f"load:pos({position})"


def test_l_goes_into_the_details_and_rows_open_their_targets(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    write_link(_codex_record())
    jira_cache.write_cached(
        {"key": "PLATFORM-7", "summary": "Rotate cache", "status": "Open",
         "fetched_at": datetime.now(UTC).isoformat()}
    )  # fmt: skip
    opener = Recorder()
    fzf = FakeFzf(
        (0, "details\n%3\tx\n"),  # l on the Codex pane
        (0, "open\n5\tx\n"),  # o on the page row
        (0, "\n2\tx\n6\tx\n"),  # enter with the Jira and Artifact rows marked
        (0, "open\n0\tx\n3\tx\n"),  # the plan and task rows share one note
        (0, "back\n3\tx\n"),  # h
        (0, "open-link\n%3\tx\n"),  # J opens Jira on a pane without a saved URL
        (0, "PLATFORM-7\tx\n"),
        (0, "note\n%3\tx\n"),
        (130, ""),
    )
    assert Picker(hub, runner=FakeTmux(), fzf_runner=fzf, open_runner=opener).run() == 0
    note = "obsidian://open?vault=Vault&file=agops%2Fplans%2Factive%2Fshared-plan"
    browse = "https://example.atlassian.net/browse/PLATFORM-7"
    assert [call[1] for call in opener.calls] == [
        "/w/p.html", browse, "https://claude.ai/code/artifact/abc", note, browse, note,
    ]  # fmt: skip
    argv, lines = fzf.calls[1]
    assert {"--multi", "left,40%,wrap,border-right"} <= set(argv)
    assert argv[argv.index("--header-lines") + 1] == "3"
    assert argv[argv.index("--pointer") + 1] == "" and argv[argv.index("--marker") + 1] == ""
    binds = _binds(argv)
    assert {"h:print(back)+accept", "y:print(copy)+accept", "q:print(quit)+accept"} <= set(binds)
    assert "o:print(open)+accept" in binds and not any(bind.startswith("l:") for bind in binds)
    assert f"j:down+transform:{skip_script('down')}" in binds
    assert f"k:up+transform:{skip_script('up')}" in binds
    assert "q:abort" not in binds and "load:pos(1)" in binds
    # The details show the lines of the preview, colors included; the name has its own
    # foreground, so the fzf header color does not change it.
    rows = lines.splitlines()
    assert [row.split("\t", 1)[1] for row in rows] == fzf.previews[0]["%3"].splitlines()
    assert rows[0] == "-\t\x1b[1;38;2;205;214;244mfixing things\x1b[0m"
    selectable = [row for row in rows if row[0].isdigit()]
    assert [row.split("\t", 1)[0] for row in selectable] == list("0123456")
    assert "first  [current]  First task" in plain(selectable[3])
    assert "second  Second task" in plain(selectable[4])
    assert "PLATFORM-7    Open  Rotate cache" in plain(lines)
    selected = plain(fzf.previews[1]["5"])
    assert "▌ 0:2.1  codex" in selected and "  0:1.1  claude" in selected
    assert "Selected" in selected and "path     /w/p.html" in selected
    assert "url      https://example.atlassian.net/browse/PLATFORM-7" in plain(fzf.previews[1]["2"])
    assert plain(fzf.previews[1]["sessions"]) in selected  # for a row that opens nothing
    assert _detail_position(lines, 5) in _binds(fzf.calls[2][0])  # stays on the opened row
    assert _detail_position(lines, 2) in _binds(fzf.calls[3][0])
    assert "load:pos(1)" in _binds(fzf.calls[4][0])
    assert "load:pos(2)" in _binds(fzf.calls[5][0])  # h is back on the codex pane
    assert pick_env == []  # the cached entry is fresh


def test_details_y_copies_q_closes_esc_goes_back_and_the_cwd_row_jumps(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    write_link(_codex_record())
    copied: list[str] = []

    def copier(argv: list[str], input: str = "", **_: Any) -> subprocess.CompletedProcess:
        copied.append(input)
        return subprocess.CompletedProcess(argv, 0, "", "")

    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "details\n%3\tx\n"),
        (0, "copy\n5\tx\n"),
        (0, "copy\n2\tx\n6\tx\n"),
        (0, "copy\n1\tx\n"),  # the cwd row copies the folder
        (0, "open\ns:down:up\tx\n"),  # a row that opens nothing, in a filtered list
        (0, "quit\n6\tx\n"),
    )
    assert Picker(hub, runner=tmux, fzf_runner=fzf, copy_runner=copier).run() == 0
    assert len(fzf.calls) == 6  # q closed the popup, not only the details
    assert copied == ["/w/p.html", "PLATFORM-7\nhttps://claude.ai/code/artifact/abc", "/w/b"]
    assert ["tmux", "set-buffer", "-w", "--", "/w/p.html"] in tmux.calls
    assert _said(tmux, "Copied /w/p.html")
    assert _said(tmux, "Copied 2 rows")
    # the details show the message above the rows of the next list
    argv = fzf.calls[2][0]
    assert plain(argv[argv.index("--header") + 1]) == "Copied /w/p.html"
    for call in fzf.calls[4:6]:
        assert _detail_position(fzf.calls[1][1], 1) in _binds(call[0])
    assert not any(call[1] == "switch-client" for call in tmux.calls)

    fzf = FakeFzf((0, "details\n%3\tx\n"), (130, ""), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    assert len(fzf.calls) == 3 and "load:pos(2)" in _binds(fzf.calls[2][0])

    tmux = FakeTmux()
    fzf = FakeFzf((0, "details\n%3\tx\n"), (0, "\n1\tx\n"))
    assert Picker(hub, runner=tmux, fzf_runner=fzf).run() == 0
    assert ["tmux", "switch-client", "-t", "%3"] in tmux.calls


@pytest.mark.parametrize(
    ("field", "matches", "down", "up"),
    [
        ("s:down+down:up", 8, "down+down", "up"),  # a blank line before a heading
        ("s:down:up+up", 8, "down", "up+up"),  # a heading
        ("s:down:down", 8, "down", "down"),  # the first row, with nothing above it
        ("s:down+down:up", 3, "", ""),  # a filter is on: the moves do not apply
        ("2", 8, "", ""),  # a row that opens something
    ],
)
def test_j_and_k_move_on_past_rows_that_open_nothing(
    field: str, matches: int, down: str, up: str
) -> None:
    env = {"PATH": "/usr/bin:/bin", "FZF_MATCH_COUNT": str(matches), "FZF_TOTAL_COUNT": "8"}
    for direction, expected in (("down", down), ("up", up)):
        # fzf puts the field in single quotes in place of {1}
        script = skip_script(direction).replace("{1}", f"'{field}'")
        done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
        assert done.stdout == (expected + "\n" if expected else "")


def test_detail_rows_are_the_preview_lines_and_keep_the_full_text() -> None:
    entry = {
        "pane": "%3", "target": "0:2.1", "agent": "codex", "name": "Fixing things",
        "cwd": "/w/b", "project": None, "plan": "shared-plan", "plan_status": "active",
        "plan_title": "Shared plan", "task": "first", "task_title": "First", "source": "claim",
        "label": "shared-plan", "jira": [{"key": "PLATFORM-7", "source": "plan"}],
        "docs": [
            {"kind": "page", "title": "Old", "path": "/w/old.html", "modified": "2026-11-01"},
            {"kind": "diagram", "title": "New", "path": None, "modified": "2026-11-29"},
        ],
        "todos": [
            {"text": "Ship [[shared-plan]] " + "word " * 40, "date": "2026-11-30", "line": 7}
        ],
    }  # fmt: skip
    rows = detail_rows(entry)
    assert render(entry).splitlines()[3:] == [line for line, _ in rows]
    items = [item for _, item in rows if item]
    assert [(item.kind, item.target, item.copy) for item in items[:-1]] == [
        ("note", "shared-plan", "shared-plan"), ("note", "shared-plan", "shared-plan/first"),
        ("pane", "%3", "/w/b"), ("jira", "PLATFORM-7", "PLATFORM-7"), ("none", "", ""),
        ("path", "/w/old.html", "/w/old.html"),
    ]  # fmt: skip
    todo_line, todo = rows[-1]
    assert todo_line.endswith("…") and todo.copy.startswith("Ship word")
    assert todo.copy in todo.full and len(todo.copy) > 110
    unlinked = {**entry, "plan": None, "docs": [], "todos": [], "label": None}
    # (none; link one with L), cwd, a blank line, the Jira heading, the key
    assert [line.split("\t", 1)[0] for line in detail_lines(detail_rows(unlinked))] == [
        "s:down:down", "0", "s:down+down:up", "s:down:up+up", "1",
    ]  # fmt: skip
    other = {**entry, "pane": "%0", "target": "0:1.1", "agent": "claude", "name": "x" * 80}
    sessions = session_block([entry, other], "%3", 30)
    assert sessions[0].startswith("▌ 0:2.1") and sessions[1].startswith("  0:1.1")
    assert all(len(line) <= 30 for line in sessions) and sessions[1].endswith("…")
    wide = session_block([entry, other], "%3", 60)
    assert wide[0].endswith("shared-plan") and all(len(line) <= 60 for line in wide)
    preview = detail_preview(todo, sessions, 30)
    assert preview.index("Selected") > preview.index("0:1.1") and "line     7" in preview


def test_shift_l_links_a_task_adds_typed_jira_keys_and_clears(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "link\n%0\tx\n"),
        (0, "\nshared-plan/second\tx\n"),
        (0, "link\n%0\tx\n"),
        (1, "platform-12, OPS-3\n"),
        (0, "link\n%0\tx\n"),
        (1, "TASK-14\n"),  # not a configured project: nothing changes
        (130, ""),
    )
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    record = read_link("claude", CLAUDE)
    assert record is not None
    assert (record["plan"], record["task"], record["source"]) == ("shared-plan", "second", "manual")
    assert [item["key"] for item in record["jira"]] == ["PLATFORM-12", "OPS-3"]
    assert tmux.labels["%0"] == "shared-plan/second · PLATFORM-12"
    choices = fzf.calls[1][1].splitlines()
    assert choices[0].startswith("(clear)\t")
    assert "shared-plan/second\t  shared-plan/second  " in fzf.calls[1][1]
    assert "--print-query" in fzf.calls[1][0]

    fzf = FakeFzf((0, "link\n%0\tx\n"), (0, "\n(clear)\tx\n"), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    cleared = read_link("claude", CLAUDE)
    assert cleared is not None and cleared["plan"] is None
    preview = plain(fzf.previews[1]["%0"])
    assert "plan     shared-plan" not in preview or "guess" in preview


def test_shift_l_saves_urls_and_j_opens_the_latest_after_reopening(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    record = _codex_record()
    del record["urls"]  # Existing session records predate saved URLs.
    write_link(record)
    pull = "https://github.com/example/repo/pull/42?diff=split#files"
    issue = "https://github.com/example/repo/issues/40"
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "link\n%3\tx\n"),
        (1, f"{issue}\n"),
        (0, "link\n%3\tx\n"),
        (1, f"{pull}\n"),
        (0, "link\n%3\tx\n"),
        (1, "https://[\n"),
        (130, ""),
    )
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    saved = read_link("codex", CODEX)
    assert saved is not None
    assert [item["url"] for item in saved["urls"]] == [pull, issue]
    assert saved["sources"] == record["sources"]
    assert saved["artifacts"] == record["artifacts"]
    assert _said(tmux, "Saved link · press J to open")
    assert _said(tmux, "Paste a complete http:// or https:// URL")

    opener = Recorder()
    fzf = FakeFzf(
        (0, "open-link\n%0\tx\n"),  # the selected pane has no saved links
        (0, "open-link\n%3\tx\n"),
        (0, "details\n%3\tx\n"),
        (0, "back\n"),
        (130, ""),
    )
    Picker(hub, runner=tmux, fzf_runner=fzf, open_runner=opener).run()
    assert [call[1] for call in opener.calls] == [pull]
    assert _said(tmux, "No link for this pane · press L to add one")
    assert "J:clear-selection+print(open-link)+accept" in _binds(fzf.calls[0][0])
    assert "Saved links" in plain(fzf.previews[0]["%3"])
    assert pull in plain(fzf.calls[3][1])
    assert "example/repo#42" in plain(fzf.calls[3][1])
    assert issue in plain(fzf.calls[3][1])


def test_picker_shares_plan_overview_for_standalone_and_linked_rows(
    hub: Hub, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _codex_record()
    record["urls"] = [{"url": "https://github.com/example/repo/pull/42"}]
    write_link(record)
    state = load_state(hub.root)
    state.plans["shared-plan"].tasks.update(
        first=TaskState(
            status="claimed",
            owner="codex",
            lease_until=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
            evidence=["https://github.com/example/repo/pull/42"],
        ),
        second=TaskState(status="completed", evidence=["https://github.com/example/repo/pull/43"]),
    )
    monkeypatch.setattr("agops.session_view.load_state", lambda _: state)
    todos = parse_todos(
        "- [x] Review https://github.com/other/changes/pull/10 [[shared-plan]]\n"
        "- [ ] Check repo#55 [[shared-plan]]\n"
        "- [ ] Other https://github.com/other/changes/pull/11\n",
        {"shared-plan"},
        "Inbox",
        "Todo/ALL.md",
    )
    monkeypatch.setattr(NotesBridge, "todo_list", lambda _: (todos, []))
    projects = hub.root / "memory" / "projects"
    projects.mkdir(parents=True, exist_ok=True)
    (projects / "sample.yaml").write_text("remote: github.com/example/repo\n", encoding="utf-8")
    view = SessionView(hub, runner=FakeTmux())
    _, codex = view.entries()
    plan = plan_entry(view.plans["shared-plan"])
    view.enrich([codex, plan], overview=True)
    for field in ("tasks", "plan_progress", "last_activity", "created", "docs", "todos"):
        assert codex[field] == plan[field]
    assert codex["tasks"] is plan["tasks"]
    assert codex["plan_progress"] == "1/2 tasks done"
    mentions = view.pull_mentions["%3"]
    assert {(ref.ref.label, ref.source, ref.linked) for ref in mentions} == {
        ("example/repo#42", "saved link", True),
        ("example/repo#42", "task evidence", True),
        ("example/repo#43", "task evidence", True),
        ("example/repo#55", "todo", False),
        ("other/changes#10", "todo", True),
    }
    plan_mentions = view.pull_mentions[plan["pane"]]
    assert plan_mentions == [ref for ref in mentions if ref.source != "saved link"]
    rows = detail_rows(codex, pr_mentions=mentions)
    plan_rows = detail_rows(plan, pr_mentions=plan_mentions)
    for preview in (rows, plan_rows):
        assert any("1/2 tasks done" in text for text, _ in preview)
        assert any("example/repo#43" in text for text, _ in preview)
    assert [item.copy for _, item in rows if item and item.copy == "shared-plan/first"] == [
        "shared-plan/first"
    ]
    assert any("[current]" in text for text, _ in rows)
    assert not any("[current]" in text for text, _ in plan_rows)
    assert any(item and item.kind == "pane" for _, item in rows)
    assert not any(item and item.kind == "pane" for _, item in plan_rows)
    linked = [item for _, item in rows if item and item.target == record["urls"][0]["url"]]
    assert len(linked) == 1
    assert linked[0].copy == linked[0].target
    assert any("saved link, task evidence" in text for text in linked[0].full)


def test_persistent_picker_switches_focus_and_reuses_link_and_search_actions(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    url = "https://github.com/example/repo/pull/42"
    record = _codex_record()
    record["urls"] = [{"url": url}]
    write_link(record)
    tmux, opener = FakeTmux(), Recorder()
    fzf = FakeFzf()
    picker = Picker(hub, runner=tmux, open_runner=opener, fzf_runner=fzf)

    def dialog(action, *args):
        return action(*args)

    try:
        picker.load("never", previews=False)
        screen = PickerScreen(picker, "%3")
        index = next(i for i, row in enumerate(screen.left.rows) if row.key == "%3")
        assert STYLES["codex"] in screen.left.rows[index].text
        fzf.answers.append((0, f"{index}\tfixing things\n"))
        assert any(STYLES["url"] in text for item in screen.items.values() for text in item.full)
        screen.left.top = 1
        screen.right.top = 2
        assert not screen.action("l", dialog)
        assert screen.active is screen.right
        assert not screen.action("j", dialog)
        selected = screen.right.key
        ref = pull_requests.PullRef("example/repo", "42")
        lookup = pull_requests.Lookup()
        screen.lookup = lookup
        lookup.updates.put(
            pull_requests.Result(
                {
                    ref: pull_requests.PullInfo(ref, "Tidy picker", "draft"),
                },
                ref,
                done=True,
            )
        )
        assert screen.poll_prs()
        assert screen.right.key == selected
        assert any("Tidy picker" in row.text for row in screen.right.visible)
        assert not screen.action("h", dialog)
        assert screen.active is screen.left
        assert not screen.action("J", dialog)
        assert opener.calls[0][1] == url
        assert not screen.action("l", dialog)
        assert (screen.left.top, screen.right.top, screen.right.key) == (1, 2, selected)
        assert fzf.calls == []  # Navigation and direct URL opens do not start fzf.
        assert not screen.action("h", dialog)
        assert not screen.action("/", dialog)
        assert not screen.action("f", dialog)
        assert "--filter=f" in fzf.calls[0][0]
        assert not screen.action("\x1b", dialog)
        assert screen.left.query == "f"
        assert screen.left.key == "%3"
        assert not screen.searching
    finally:
        picker.cleanup()


def test_picker_colors_preserve_wrapping_and_reset_on_plain_text() -> None:
    sgr = STYLES["url"]
    text = f"\x1b[{sgr}m界abcd\x1b[0m!"
    assert styled_lines(text, 4, {sgr: 42, "": 9}, wrap=True) == [
        [("界ab", 42, 4)],
        [("cd", 42, 2), ("!", 9, 1)],
    ]
    assert styled_lines(text, 4, {}) == [[("界ab", 0, 4)]]


def test_task_fold_follows_the_plan_when_a_session_links_to_it(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    picker = Picker(hub, runner=FakeTmux())

    def dialog(action, *args):
        return action(*args)

    try:
        picker.load("never", previews=False)
        screen = PickerScreen(picker, "plan-shared-plan")
        screen.action("l", dialog)
        screen.action("]", dialog)
        assert screen.items[screen.right.key].copy == "shared-plan/first"
        screen.right.marks.add(screen.right.key)
        screen.action("t", dialog)
        assert screen.items[screen.right.key].copy == "shared-plan"
        assert screen.right.marks == set()
        assert any("Tasks (2 hidden)" in row.text for row in screen.right.visible)

        write_link(_codex_record())
        picker.load("never", previews=False)
        screen.reload_rows("%3")
        assert any("Tasks (2 hidden)" in row.text for row in screen.right.visible)
        screen.action("t", dialog)
        assert screen.items[screen.right.key].copy == "shared-plan"
        screen.action("]", dialog)
        assert screen.items[screen.right.key].copy == "/w/b"
        screen.action("]", dialog)
        assert screen.items[screen.right.key].copy == "PLATFORM-7"
        screen.action("]", dialog)
        assert screen.items[screen.right.key].copy == "shared-plan/first"
        screen.action("t", dialog)
        assert screen.items[screen.right.key].section == "pages"
        assert all(item.section != "tasks" for item in screen.items.values())
    finally:
        picker.cleanup()


def test_right_pane_pages_and_jumps_between_visible_sections(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    saved = pull_requests.PullRef("example/repo", "42")
    branch = pull_requests.PullRef("example/repo", "43")
    record = _codex_record()
    record["urls"] = [{"url": saved.url}]
    write_link(record)
    fzf = FakeFzf()
    picker = Picker(hub, runner=FakeTmux(), fzf_runner=fzf)

    def dialog(action, *args):
        return action(*args)

    try:
        picker.load("never", previews=False)
        screen = PickerScreen(picker, "%3")
        screen.action("l", dialog)
        screen.height = 8
        first = screen.right.key
        screen.action("\x15", dialog)
        assert screen.right.key == first
        screen.action("\x04", dialog)
        assert screen.items[screen.right.key].section == "session"
        screen.action("G", dialog)
        last = screen.right.key
        screen.action("\x04", dialog)
        assert screen.right.key == last

        screen.action("t", dialog)
        lookup = pull_requests.Lookup()
        screen.lookup = lookup
        lookup.updates.put(
            pull_requests.Result(
                {
                    branch: pull_requests.PullInfo(branch, "Branch PR", "draft"),
                },
                branch,
                done=True,
            )
        )
        assert screen.poll_prs()
        assert screen.right.key == last
        assert "shared-plan" in screen.folded_plans
        screen.action("p", dialog)
        assert screen.items[screen.right.key].target == branch.url

        filtered = [
            f"{index}\tx"
            for index, row in enumerate(screen.right.rows)
            if row.key and screen.items[row.key].section in {"pulls", "artifacts"}
        ]
        fzf.answers.append((0, "\n".join(filtered)))
        screen.right.query = "filtered"
        screen.filter_rows(screen.right, screen.right.key)
        screen.action("]", dialog)
        assert screen.items[screen.right.key].section == "artifacts"
        screen.action("[", dialog)
        assert screen.items[screen.right.key].target == branch.url
        assert "First task" not in plain(fzf.calls[0][1])
    finally:
        picker.cleanup()


def test_r_refreshes_jira_now_and_redraws_the_previews(
    hub: Hub, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_link(_codex_record())
    acli = Recorder(json.dumps(ITEM))
    monkeypatch.setattr(jira_cache, "ACLI_RUNNER", acli)
    fzf = FakeFzf((0, "refresh\n%3\tx\n"), (130, ""))
    tmux = FakeTmux()
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    assert _said(tmux, "Refreshing Jira...")
    assert [call[4] for call in acli.calls] == ["PLATFORM-7"]
    assert "refreshing" in plain(fzf.previews[0]["%3"])
    assert "PLATFORM-7    Open  Rotate the build cache keys" in plain(fzf.previews[1]["%3"])


def test_picker_reports_a_missing_fzf_and_cleans_up(hub: Hub, pick_env: list[list[str]]) -> None:
    def missing(*_: Any, **__: Any) -> subprocess.CompletedProcess:
        raise FileNotFoundError("fzf")

    picker = Picker(hub, runner=FakeTmux(), fzf_runner=missing)
    with pytest.raises(ValueError, match="fzf is not installed"):
        picker.run()
    assert picker.preview_dir is None


def test_plan_and_todo_jira_keys_follow_the_session_keys(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    session = [{"key": "OPS-3", "source": "prompt"}]
    merged = plan_jira(session, ["PLATFORM-5", "OPS-3"], ["PLATFORM-5", "OPS-9"])
    assert merged == [
        {"key": "OPS-3", "source": "prompt"},
        {"key": "PLATFORM-5", "source": "plan"},
        {"key": "OPS-9", "source": "todo"},
    ]
    write_link(_codex_record())
    view = SessionView(hub, runner=FakeTmux())
    view.plans["shared-plan"].title = "Shared plan for PLATFORM-5, not TASK-14"
    _, codex = view.enrich(view.entries())
    assert [(item["key"], item["source"]) for item in codex["jira"]] == [
        ("PLATFORM-7", "prompt"),
        ("PLATFORM-5", "plan"),
    ]
    assert codex["label"] == "shared-plan/first · PLATFORM-7"
    assert "PLATFORM-5    " in render(codex) and "(plan)" in render(codex)
    assert read_link("codex", CODEX)["jira"] == [  # type: ignore[index]
        item for item in codex["jira"] if item["source"] == "prompt"
    ]


def test_plan_jira_extracts_goal_criteria_and_task_text(
    hub: Hub, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agops import session_view

    original = session_view.load_plan

    def load_with_text(*args, **kwargs):
        plan = original(*args, **kwargs)
        plan["goal"] = "PLATFORM-11 TASK-99"
        plan["acceptance_criteria"] = [{"text": "PLATFORM-12 PLATFORM-11"}, {}]
        plan["tasks"][0]["summary"] = "PLATFORM-13"
        plan["tasks"][0]["acceptance"] = ["PLATFORM-14", "PLATFORM-7"]
        plan["tasks"][1]["acceptance"] = "PLATFORM-15"
        return plan

    monkeypatch.setattr(session_view, "load_plan", load_with_text)
    write_link(_codex_record())
    view = SessionView(hub, runner=FakeTmux())
    _, codex = view.enrich(view.entries())
    assert [item["key"] for item in codex["jira"]] == [
        "PLATFORM-7",
        "PLATFORM-11",
        "PLATFORM-12",
        "PLATFORM-13",
        "PLATFORM-14",
        "PLATFORM-15",
    ]


def test_jira_precedes_tasks_even_when_tasks_folded() -> None:
    entry = _full_entry()
    entry["tasks"] = [{"id": "first", "title": "First", "status": "ready"}]
    for folded in (False, True):
        rows = detail_rows(entry, tasks_folded=folded)
        lines = [line for line, _ in rows]
        assert lines.index("Jira") < next(i for i, line in enumerate(lines) if "Tasks" in line)
        assert any(item and item.kind == "jira" for _, item in rows)


def test_set_labels_prune_removes_labels_from_panes_that_left(no_live_tmux: FakeTmux) -> None:
    tmux = FakeTmux(labels={"%0": "a", "%4": "left"})
    assert set_labels([{"pane": "%0", "label": "a"}], runner=tmux) == 0
    assert set_labels([{"pane": "%0", "label": "a"}], runner=tmux, prune=True) == 1
    assert tmux.labels == {"%0": "a"}


def test_cli_pick_dry_run(hub: Hub, pick_env: list[list[str]]) -> None:
    args = cli.build_parser().parse_args(["--repo", str(hub.root), "sessions", "pick", "--dry-run"])
    out = cli.dispatch(args)
    assert out.startswith("0:1.1  claude")
    # No pane shows the draft plan, so it is in the group below the panes.
    assert re.search(r"\nPlans without a live pane\ndraft  \d{4}-\d\d-\d\d  Shared plan ", out)
    assert "2 panes, 1 plan without a pane, 3 previews, " in out
    args = cli.build_parser().parse_args(
        ["--json", "--repo", str(hub.root), "sessions", "pick", "--dry-run"]
    )
    assert "docs_ms" in cli.dispatch(args)


def _full_entry() -> dict[str, Any]:
    return {
        "name": "Review the cache", "agent": "claude", "target": "0:1.1", "pane": "%0",
        "session": CLAUDE, "cwd": "/w/a", "project": "acme-widgets",
        "plan": "shared-plan", "plan_status": "active", "plan_title": "Shared plan",
        "task": "first", "task_status": "claimed", "task_owner": "bot",
        "task_title": "First task", "source": "claim", "guess": False,
        "jira": [{"key": "PLATFORM-7", "source": "prompt"}, {"key": "OPS-3", "source": "plan"}],
        "pages": [{"path": "/w/p.html", "title": "Design", "at": "2026-11-27T10:00:00Z"}],
        "artifacts": [{"url": "https://claude.ai/code/artifact/abc", "title": "Design"}],
        "docs": [{"modified": "2026-11-28", "kind": "page", "title": "Overview"}],
        "todos": [{"date": "2026-11-29", "text": "Ship it"}],
    }  # fmt: skip


def test_color_render_keeps_the_plain_text_and_adds_rules_after_headings() -> None:
    entry = _full_entry()
    jira = {"PLATFORM-7": {"status": "In Progress", "summary": "Rotate cache"},
            "OPS-3": {"hint": "acli login needed"}}  # fmt: skip
    text = render(entry, jira)
    colored = render(entry, jira, color=True)
    assert "\x1b[" not in text and "\x1b[" in colored
    assert "task     first  [claimed by bot]" in text
    assert "PLATFORM-7    In Progress  Rotate cache" in text
    assert "OPS-3         acli login needed  (plan)" in text
    for line, painted in zip(text.splitlines(), plain(colored).splitlines(), strict=True):
        assert painted == line or (painted.startswith(line + " \u2500") and line)
    assert "\x1b[38;2;243;139;168macli login needed" in colored  # a hint is red
    assert "\x1b[38;2;249;226;175mIn Progress" in colored


def test_color_wanted_needs_a_terminal_and_no_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    class Tty:
        def isatty(self) -> bool:
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    assert color_wanted(Tty()) and not color_wanted(object())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not color_wanted(Tty())


@pytest.mark.parametrize(
    ("state", "query", "matches", "expected"),
    [
        ("enabled", "air", 2, "hide-input+rebind({keys})+change-header:filter: air  (esc clears)"),
        ("enabled", "", 5, "hide-input+rebind({keys})"),
        ("hidden", "air", 2, "search()+change-header()"),
        # fzf keeps the query of a cleared filter, so the match count decides
        ("hidden", "air", 5, "abort"),
        ("hidden", "", 5, "abort"),
    ],
)
def test_esc_goes_from_search_to_normal_mode_then_clears_then_closes(
    state: str, query: str, matches: int, expected: str
) -> None:
    options = vim_options(PICK_ACTIONS, "preview", "help")
    binds = [options[i + 1] for i, arg in enumerate(options) if arg == "--bind"]
    script = next(bind for bind in binds if bind.startswith("esc:transform:")).split(":", 2)[2]
    env = {
        "PATH": "/usr/bin:/bin",
        "FZF_INPUT_STATE": state,
        "FZF_QUERY": query,
        "FZF_MATCH_COUNT": str(matches),
        "FZF_TOTAL_COUNT": "5",
    }
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
    assert done.stdout == expected.format(keys="j,k,g,G,q,/,i,l,o,J,n,L,r,a,D,d") + "\n"


def test_todo_text_drops_link_syntax_and_the_plan_link() -> None:
    text = "Ship [[shared-plan]] ([[2026-11-30 notes|11-30 Ship]]) [Report](../r.html)  now"
    assert todo_text(text, "shared-plan") == "Ship (11-30 Ship) Report now"
    assert todo_text("x" * 200).endswith("\u2026") and len(todo_text("x" * 200)) == 110


# Preselect, plans without a pane, cancel


def _second_plan(hub: Hub, plan_file: Path, plan_id: str, title: str) -> None:
    """Draft and approve a second plan with the tasks of the fixture plan."""
    text = plan_file.read_text(encoding="utf-8")
    text = text.replace("id: shared-plan", f"id: {plan_id}").replace("Shared plan", title)
    path = plan_file.with_name(f"{plan_id}.yaml")
    path.write_text(text, encoding="utf-8")
    hub.draft_plan(path, "codex", "one")
    hub.approve_plan(plan_id)


def test_the_list_opens_on_the_pane_under_the_popup_or_the_given_pane(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    write_link(_codex_record())
    tmux = FakeTmux(current="%3")
    assert current_pane(tmux) == "%3"
    assert current_pane(tmux, "0:1") == "%0" and current_pane(tmux, "0:3") is None
    assert current_pane(FakeTmux(current="%4"), None) == "%4"  # a shell pane
    assert current_pane(FakeTmux()) is None
    cases = [(FakeTmux(current="%3"), None, 2), (FakeTmux(current="%3"), "%0", 1)]
    cases.append((FakeTmux(current="%4"), None, 1))  # not in the list: the first row
    for tmux, pane, row in cases:
        fzf = FakeFzf((130, ""))
        Picker(hub, runner=tmux, fzf_runner=fzf, pane=pane).run()
        assert f"load:pos({row})" in _binds(fzf.calls[0][0])
    args = cli.build_parser().parse_args(["sessions", "pick", "--pane", "%3"])
    assert args.pane == "%3"


def test_plans_without_a_pane_follow_a_group_line_that_j_and_k_skip(
    hub: Hub, plan_file: Path, pick_env: list[list[str]]
) -> None:
    _second_plan(hub, plan_file, "second-plan", "Second plan")
    opener = Recorder()
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "\nplan-shared-plan\tx\n"),  # enter on a plan row opens the note
        (0, "link\nplan-second-plan\tx\n"),  # L needs a pane
        (0, "open\ns:down:up\tx\n"),  # the group line, in a filtered list
        (130, ""),
    )
    assert Picker(hub, runner=tmux, fzf_runner=fzf, open_runner=opener).run() == 0
    argv, lines = fzf.calls[0]
    rows = plain(lines).splitlines()
    assert [row.split("\t", 1)[0] for row in rows] == [
        "%0", "%3", "s:down:up", "plan-second-plan", "plan-shared-plan",
    ]  # the newest activity first  # fmt: skip
    assert rows[2].endswith("\tPlans without a live pane")
    assert re.match(r"active  \d{4}-\d\d-\d\d  Second plan", rows[3].split("\t", 1)[1])
    assert rows[3].endswith("  second-plan") and rows[4].endswith("  shared-plan")
    assert f"k:up+transform:{skip_script('up')}" in _binds(argv)
    assert argv[argv.index("--preview") + 1].endswith(".txt 2>/dev/null")
    preview = plain(fzf.previews[0]["plan-second-plan"]).splitlines()
    assert preview[:2] == ["Second plan", "plan · active"]
    assert "plan     second-plan  [active]  0/2 tasks done" in preview
    assert any(line.startswith("Tasks ─") for line in preview)
    assert "  ready     first  First task" in preview
    assert not any(line.startswith("cwd") for line in preview)
    assert "  draft     second  Second task" in plain(fzf.previews[0]["plan-shared-plan"])
    assert [call[1] for call in opener.calls] == [
        "obsidian://open?vault=Vault&file=agops%2Fplans%2Factive%2Fshared-plan"
    ]
    assert _said(tmux, "A link needs a pane: select a pane row")
    assert not any(call[1] == "switch-client" for call in tmux.calls)
    assert "load:pos(5)" in _binds(fzf.calls[1][0])  # enter on a plan row keeps the list
    assert all("plan-" not in label for label in tmux.labels)  # labels only on panes

    # The picker passes the plans of the panes as a generator: each one is left out.
    view = SessionView(hub, runner=tmux)
    assert view.plan_entries(plan for plan in ("shared-plan", "second-plan")) == []
    assert [entry["plan"] for entry in view.plan_entries(iter(["second-plan"]))] == ["shared-plan"]

    # No agent pane: the group line comes first and has nothing above it.
    fzf = FakeFzf((130, ""))
    Picker(hub, runner=FakeTmux(panes=PANES.splitlines()[-1]), fzf_runner=fzf).run()
    assert fzf.calls[0][1].split("\t", 1)[0] == "s:down:down"


def test_shift_d_confirms_then_cancels_the_plan_and_ends_its_live_claims(
    hub: Hub, pick_env: list[list[str]], project_paths: tuple[Path, Path, Path]
) -> None:
    write_link(_codex_record())
    hub.approve_plan("shared-plan")
    hub.claim_task("shared-plan", "first", "codex", CODEX, project_paths[0])
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "cancel\n%3\tx\n"),
        (0, "keep\tkeep the plan\n"),  # keep
        (0, "cancel\n%3\tx\n"),
        (130, ""),  # esc or q keeps the plan too
        (0, "cancel\n%3\tx\n"),
        (0, "cancel\tcancel plan shared-plan\n"),
        (130, ""),
    )
    assert Picker(hub, runner=tmux, fzf_runner=fzf).run() == 0
    argv, lines = fzf.calls[1]
    assert lines.splitlines() == ["keep\tkeep the plan", "cancel\tcancel plan shared-plan"]
    header = argv[argv.index("--header") + 1].splitlines()
    assert header[0] == "Cancel plan shared-plan: Shared plan?"
    assert header[-2] == "Live claims end: first (codex)"
    assert header[-1].startswith("To cancel, press j, then enter.")
    assert "load:pos(1)" in _binds(argv) and "q:abort" in _binds(argv)
    assert "--preview" not in argv and len(fzf.calls) == 7
    # keep and esc say so: in the tmux status line and in the header of the next list
    assert tmux.calls.count([*NOTIFY, "Kept plan shared-plan"]) == 2
    assert "--header" not in fzf.calls[0][0]
    for index in (2, 4):
        argv = fzf.calls[index][0]
        assert plain(argv[argv.index("--header") + 1]) == "Kept plan shared-plan"
    argv = fzf.calls[6][0]
    assert plain(argv[argv.index("--header") + 1]) == "Cancelled plan shared-plan"
    plan = load_state(hub.root).plans["shared-plan"]
    assert plan.cancelled
    first = plan.tasks["first"]
    assert (first.status, first.owner, first.lease_until) == ("ready", None, None)
    assert _said(tmux, "Cancelled plan shared-plan")
    # The pane drops the cancelled plan; its pages, Artifacts and Jira keys stay.
    argv, lines = fzf.calls[6]
    assert "load:pos(2)" in _binds(argv)
    assert plain(lines).splitlines()[1].endswith("  -")
    assert "Plans without a live pane" not in lines
    preview = plain(fzf.previews[-1]["%3"])
    assert "(none; shared-plan was cancelled; link a plan with L)" in preview
    assert "Pages (this session; plan cancelled)" in preview
    assert "PLATFORM-7" in preview and "/w/p.html" not in preview and "Design" in preview
    assert tmux.labels.get("%3") is None


def test_shift_d_names_a_guess_and_refuses_without_a_plan_or_in_an_agent_session(
    hub: Hub, plan_file: Path, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _second_plan(hub, plan_file, "cooperation", "Shared cooperation")
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "cancel\n%0\tx\n"),  # the claude pane guesses the plan from its title
        (130, ""),
        (0, "cancel\n%3\tx\n"),  # the codex pane has no plan
        (0, "cancel\nplan-shared-plan\tx\n"),  # a plan row; its group line goes away
        (0, "cancel\tcancel plan shared-plan\n"),
        (130, ""),
    )
    assert Picker(hub, runner=tmux, fzf_runner=fzf).run() == 0
    header = fzf.calls[1][0][fzf.calls[1][0].index("--header") + 1].splitlines()
    assert header[0] == "Cancel plan cooperation: Shared cooperation?"
    assert header[1] == "This pane does not link the plan: it is a guess from the title."
    assert not header[-1].startswith("Live claims")
    assert _said(tmux, "No plan for this pane; nothing to cancel")
    assert "load:pos(2)" in _binds(fzf.calls[3][0])
    # D was on row 4; after the cancel, the plan row and its group line are gone.
    assert "load:pos(2)" in _binds(fzf.calls[5][0])
    assert "Plans without a live pane" not in fzf.calls[5][1]
    assert load_state(hub.root).plans["shared-plan"].cancelled
    assert not load_state(hub.root).plans["cooperation"].cancelled

    monkeypatch.setenv("AGOPS_AGENT_SESSION", "x")
    tmux = FakeTmux()
    fzf = FakeFzf((0, "cancel\n%0\tx\n"), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    assert len(fzf.calls) == 2
    message = "Plan cancellation is unavailable inside an agent session"
    assert _said(tmux, message)


def test_plan_entry_details_have_tasks_and_no_cwd_row() -> None:
    info = PlanInfo(
        "plan-a", "Plan A", "active", frozenset(), {"t1": "One", "t2": "Two"}, frozenset()
    )
    entry = plan_entry(info)
    entry["tasks"] = [
        {"id": "t1", "title": "One", "status": "completed", "owner": None},
        {"id": "t2", "title": "Two", "status": "claimed", "owner": "codex"},
    ]
    assert render(entry).splitlines() == [
        "Plan A", "plan · active · 1/2 tasks done", "",
        "plan     plan-a  [active]", "         Plan A", "", "Tasks",
        "  working   t2  Two", "", "Done (1) · T hide", "  done      t1  One",
    ]  # fmt: skip
    items = [item for _, item in detail_rows(entry) if item]
    assert [(item.kind, item.copy) for item in items] == [
        ("note", "plan-a"), ("note", "plan-a/t2"), ("note", "plan-a/t1"),
    ]  # fmt: skip
    assert "status   [working by codex]" in items[1].full


def _dated_plan(plan_id: str, status: str, last: str | None, created: str | None) -> PlanInfo:
    return PlanInfo(
        plan_id, plan_id.title(), status, frozenset(), {}, frozenset(),
        last_activity=last, created=created,
    )  # fmt: skip


def test_plans_without_a_pane_sort_by_last_activity_and_show_the_date(hub: Hub) -> None:
    view = SessionView(hub, runner=FakeTmux())
    view._plans = {
        info.id: info
        for info in (
            _dated_plan("p-old-active", "active", "2026-01-05T10:00:00+00:00", None),
            _dated_plan("p-new-draft", "draft", "2026-03-05T10:00:00+00:00", None),
            _dated_plan("p-created", "active", None, "2026-02-05T10:00:00+00:00"),
            _dated_plan("p-none-b", "active", None, None),
            _dated_plan("p-none-a", "draft", None, None),
            _dated_plan("p-tie-b", "draft", "2025-12-05T10:00:00+00:00", None),
            _dated_plan("p-tie-a", "active", "2025-12-05T10:00:00+00:00", None),
            _dated_plan("p-done", "completed", "2026-09-05T10:00:00+00:00", None),
        )
    }
    entries = view.plan_entries([])
    assert [entry["plan"] for entry in entries] == [
        "p-new-draft", "p-created", "p-old-active", "p-tie-a", "p-tie-b", "p-none-a", "p-none-b",
    ]  # status does not count; ties by id; no time last  # fmt: skip
    assert entries[0]["last_activity"] == "2026-03-05T10:00:00+00:00"

    picker = Picker(hub, runner=FakeTmux())
    pane = {**entries[0], "kind": "pane", "agent": "claude", "pane": "%1"}
    picker.entries = [pane]
    picker.rows = [pane, None, *entries]
    rows = [plain(line).split("\t", 1)[1] for line in picker.lines()]
    assert "claude" in rows[0]
    dates = [row.split()[1] for row in rows[2:]]
    day = lambda value: local_time(value).strftime("%Y-%m-%d")  # noqa: E731
    assert dates[:4] == [
        day("2026-03-05T10:00:00+00:00"), day("2026-02-05T10:00:00+00:00"),
        day("2026-01-05T10:00:00+00:00"), day("2025-12-05T10:00:00+00:00"),
    ]  # fmt: skip
    assert dates[5:] == ["-", "-"] and "plan " not in rows[2]
    text = plain(render(entries[1]))
    assert f"Created: {local_time('2026-02-05T10:00:00+00:00'):%Y-%m-%d}" in text
    assert "Last activity" not in text
    text = plain(render(entries[0]))
    stamp = local_time("2026-03-05T10:00:00+00:00")
    assert f"Last activity: {stamp:%Y-%m-%d %H:%M}" in text and "Created" not in text
    assert "Last activity" not in plain(render(entries[-1]))


# Cancel several plans with tab marks


def _three_plans(hub: Hub, plan_file: Path) -> None:
    _second_plan(hub, plan_file, "second-plan", "Second plan")
    _second_plan(hub, plan_file, "third-plan", "Third plan")
    hub.approve_plan("shared-plan")


MARKED = "cancel\nplan-second-plan\tx\nplan-shared-plan\tx\nplan-third-plan\tx\n"


def test_marked_rows_use_multi_and_only_d_keeps_the_marks(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    fzf = FakeFzf((130, ""))
    Picker(hub, runner=FakeTmux(), fzf_runner=fzf).run()
    argv = fzf.calls[0][0]
    binds = _binds(argv)
    assert "--multi" in argv
    assert "D:print(cancel)+accept" in binds  # no clear-selection: D acts on the marks
    # The last bind of a key wins: the other keys clear the marks, so fzf prints the cursor row.
    assert binds.index("enter:clear-selection+print()+accept") > binds.index("enter:print()+accept")
    assert "l:clear-selection+print(details)+accept" in binds
    assert "o:clear-selection+print(details)+accept" in binds
    assert "D:clear-selection+print(cancel)+accept" not in binds
    assert "tab" in plain(argv[argv.index("--footer") + 1])


def test_d_cancels_all_marked_plans_after_one_confirm(
    hub: Hub, plan_file: Path, pick_env: list[list[str]], project_paths: tuple[Path, Path, Path]
) -> None:
    _three_plans(hub, plan_file)
    hub.claim_task("shared-plan", "first", "codex", CODEX, project_paths[0])
    tmux = FakeTmux()
    fzf = FakeFzf((0, MARKED), (0, "cancel\tcancel 3 plans\n"), (130, ""))
    assert Picker(hub, runner=tmux, fzf_runner=fzf).run() == 0
    assert len(fzf.calls) == 3  # one confirm for all
    argv, lines = fzf.calls[1]
    assert lines.splitlines() == ["keep\tkeep the plans", "cancel\tcancel 3 plans"]
    header = argv[argv.index("--header") + 1].splitlines()
    assert header[0] == "Cancel 3 plans?"
    assert header[1:4] == [
        "  second-plan: Second plan",
        "  shared-plan: Shared plan",
        "  third-plan: Third plan",
    ]
    assert "Live claims end: shared-plan: first (codex)" in header
    assert header[-1].startswith("To cancel, press j, then enter.")
    assert "load:pos(1)" in _binds(argv)
    states = load_state(hub.root).plans
    assert all(states[p].cancelled for p in ("second-plan", "shared-plan", "third-plan"))
    assert _said(tmux, "Cancelled 3 plans")
    argv = fzf.calls[2][0]
    assert plain(argv[argv.index("--header") + 1]) == "Cancelled 3 plans"


def test_keep_cancels_none_of_the_marked_plans(
    hub: Hub, plan_file: Path, pick_env: list[list[str]]
) -> None:
    _three_plans(hub, plan_file)
    tmux = FakeTmux()
    fzf = FakeFzf((0, MARKED), (0, "keep\tkeep the plans\n"), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    states = load_state(hub.root).plans
    assert not any(states[p].cancelled for p in ("second-plan", "shared-plan", "third-plan"))
    assert _said(tmux, "Kept the plans")


def test_a_marked_pane_without_a_plan_is_skipped_and_named(
    hub: Hub, plan_file: Path, pick_env: list[list[str]]
) -> None:
    _three_plans(hub, plan_file)
    tmux = FakeTmux()
    fzf = FakeFzf(
        (0, "cancel\n%3\tx\nplan-second-plan\tx\nplan-third-plan\tx\n"),
        (0, "cancel\tcancel 2 plans\n"),
        (0, "cancel\n%3\tx\n"),  # only a pane without a plan: nothing to ask
        (130, ""),
    )
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    header = fzf.calls[1][0][fzf.calls[1][0].index("--header") + 1].splitlines()
    assert header[0] == "Cancel 2 plans?"
    assert "No plan, skipped: 0:2.1" in header
    states = load_state(hub.root).plans
    assert states["second-plan"].cancelled and states["third-plan"].cancelled
    assert not states["shared-plan"].cancelled
    assert _said(tmux, "Cancelled 2 plans; no plan: 0:2.1")
    assert _said(tmux, "No plan for this pane; nothing to cancel")
    assert len(fzf.calls) == 4


def test_one_failed_cancel_does_not_stop_the_others(
    hub: Hub, plan_file: Path, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_plans(hub, plan_file)
    real = hub.cancel_plan

    def flaky(plan: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if plan == "shared-plan":
            raise ValueError("Plan is busy")
        return real(plan, *args, **kwargs)

    monkeypatch.setattr(hub, "cancel_plan", flaky)
    tmux = FakeTmux()
    fzf = FakeFzf((0, MARKED), (0, "cancel\tcancel 3 plans\n"), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    states = load_state(hub.root).plans
    assert states["second-plan"].cancelled and states["third-plan"].cancelled
    assert not states["shared-plan"].cancelled
    assert _said(tmux, "Cancelled 2 plans; failed: shared-plan: Plan is busy")


def test_many_marked_plans_list_twelve_and_count_the_rest(
    hub: Hub, plan_file: Path, pick_env: list[list[str]]
) -> None:
    for index in range(14):
        _second_plan(hub, plan_file, f"extra-{index:02d}", f"Extra {index}")
    ids = "".join(f"plan-extra-{index:02d}\tx\n" for index in range(14))
    fzf = FakeFzf((0, f"cancel\n{ids}"), (0, "keep\tkeep the plans\n"), (130, ""))
    Picker(hub, runner=FakeTmux(), fzf_runner=fzf).run()
    header = fzf.calls[1][0][fzf.calls[1][0].index("--header") + 1].splitlines()
    assert header[0] == "Cancel 14 plans?" and header[12] == "  extra-11: Extra 11"
    assert header[13] == "  and 2 more"


def test_read_artifacts_merges_lines_and_skips_bad_lines(tmp_path: Path) -> None:
    from agops.sessions import read_artifacts

    path = tmp_path / "artifacts.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "url": "https://claude.ai/code/artifact/a1",
                        "title": "Report",
                        "plan": "shared-plan",
                        "task": "first",
                        "source": "meta",
                        "at": "2026-01-01",
                    }
                ),
                "{bad",
                json.dumps(
                    {
                        "url": "https://claude.ai/artifact/a1",
                        "title": "https://claude.ai/artifact/a1",
                        "plan": "other-plan",
                        "source": "session",
                        "at": "2026-01-02",
                    }
                ),
            ]
        )
    )
    row = read_artifacts(path)[0]
    assert (row["title"], row["plan"], row["task"], row["source"], row["at"]) == (
        "Report",
        "shared-plan",
        "first",
        "meta",
        "2026-01-02",
    )


def test_page_index_is_empty_without_a_pages_folder(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge = NotesBridge(hub)
    monkeypatch.setattr(bridge, "pages_dir", lambda target=None: (tmp_path / "missing", False, ""))
    assert bridge.page_index() == []


def test_done_docs_joins_and_filters(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    from agops.session_view import done_docs, plan_infos

    plans = plan_infos(hub)
    plan = next(iter(plans.values()))
    plan.status = "completed"
    monkeypatch.setattr(
        NotesBridge,
        "page_index",
        lambda self, plan_ids=None: [
            {
                "title": "Page",
                "plan": plan.id,
                "task": None,
                "path": "/tmp/page.html",
                "source": "meta",
                "at": "2026-01-01T00:00:00Z",
            },
            {
                "title": "Gone",
                "plan": "gone-plan",
                "task": None,
                "path": "/tmp/gone.html",
                "source": "meta",
                "at": "2026-01-01T00:00:00Z",
            },
        ],
    )
    monkeypatch.setattr("agops.session_view.read_artifacts", lambda: [])
    docs = done_docs(hub, plans, load_state(hub.root))
    assert [doc["title"] for doc in docs] == ["Page"]
    assert docs[0]["plan_status"] == "completed"


def test_page_index_reads_tags_and_falls_back_to_the_file_name(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge = NotesBridge(hub)
    monkeypatch.setattr(bridge, "pages_dir", lambda target=None: (tmp_path, False, "pages"))
    (tmp_path / "x.html").write_text(
        '<meta name="agops-plan" content="shared-plan">'
        '<meta name="agops-task" content="first"><title>Report</title>'
    )
    (tmp_path / "shared-plan-notes.html").write_text("no title")
    (tmp_path / "big.html").write_bytes(
        b'<meta name="agops-plan" content="shared-plan">' + b"\xff" * 200000
    )
    (tmp_path / ".hidden.html").write_text("hidden")
    rows = {Path(row["path"]).name: row for row in bridge.page_index()}
    assert set(rows) == {"x.html", "shared-plan-notes.html", "big.html"}
    assert (rows["x.html"]["plan"], rows["x.html"]["task"], rows["x.html"]["source"]) == (
        "shared-plan",
        "first",
        "meta",
    )
    assert (rows["shared-plan-notes.html"]["title"], rows["shared-plan-notes.html"]["source"]) == (
        "shared-plan-notes",
        "name",
    )
    assert rows["big.html"]["title"] == "big"


def test_docs_lines_keep_one_line_per_doc() -> None:
    from agops.session_view import docs_lines

    lines = docs_lines(
        [
            {
                "date": "2026-01-01",
                "kind": "page",
                "plan": "shared-plan",
                "task": None,
                "title": "a\tb\nc\x1b[31m",
                "cancelled": False,
            }
        ]
    )
    assert len(lines) == 1 and lines[0].count("\t") == 1
    assert "a b c" in lines[0]


def test_d_with_no_docs_notifies_and_stays(
    hub: Hub, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agops.session_view.done_docs", lambda *args: [])
    tmux = FakeTmux()
    fzf = FakeFzf((0, "docs\n%0\tx\n"), (130, ""))
    Picker(hub, runner=tmux, fzf_runner=fzf).run()
    assert _said(tmux, "No docs from done work yet")
    assert len(fzf.calls) == 2


def test_d_opens_docs_and_shows_cancelled(
    hub: Hub, pick_env: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agops.session_view import OPENER

    def doc(plan: str, kind: str, cancelled: bool, path: str | None, url: str | None) -> dict:
        return {
            "plan": plan,
            "plan_title": "Plan",
            "plan_status": "cancelled" if cancelled else "completed",
            "task": "first",
            "task_title": "First",
            "task_status": "completed",
            "kind": kind,
            "title": "Report",
            "date": "2026-01-01",
            "at": "2026-01-01T00:00:00Z",
            "source": "meta",
            "cancelled": cancelled,
            "path": path,
            "url": url,
            "vault_path": None,
        }

    docs = [
        doc("shared-plan", "artifact", False, None, "https://claude.ai/artifact/a1"),
        doc("other-plan", "page", True, "/tmp/example.html", None),
    ]
    monkeypatch.setattr("agops.session_view.done_docs", lambda *args: docs)
    fzf = FakeFzf(
        (0, "docs\n%0\tx\n"),
        (0, "cancelled\n0\tx\n"),
        (0, "\n1\tx\n"),
        (0, "copy\n0\tx\n"),
        (0, "back\n0\tx\n"),
        (130, ""),
    )
    opener, copier = Recorder(), Recorder()
    Picker(hub, runner=FakeTmux(), fzf_runner=fzf, open_runner=opener, copy_runner=copier).run()
    assert "other-plan" not in fzf.calls[1][1]
    assert "other-plan" in fzf.calls[2][1]
    assert any("+1 cancelled" in option for option in fzf.calls[2][0])
    assert [OPENER, "/tmp/example.html"] in opener.calls
    assert copier.calls
    assert PICK_ACTIONS["d"] == "docs"


def test_cli_sessions_docs_hides_cancelled_unless_asked(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {
            "plan": "shared-plan",
            "cancelled": False,
            "date": "2026-01-01",
            "kind": "page",
            "task": None,
            "title": "Report",
        },
        {
            "plan": "other-plan",
            "cancelled": True,
            "date": "2026-01-01",
            "kind": "page",
            "task": None,
            "title": "Other",
        },
    ]
    monkeypatch.setattr(cli, "done_docs", lambda *args: rows)

    def run(*extra: str) -> Any:
        args = cli.build_parser().parse_args(["--repo", str(hub.root), "sessions", "docs", *extra])
        return cli.dispatch(args)

    assert "other-plan" not in run()
    assert "other-plan" in run("--cancelled")
    assert "other-plan" in run("--plan", "other-plan")
    args = cli.build_parser().parse_args(
        ["--json", "--repo", str(hub.root), "sessions", "docs", "--limit", "1"]
    )
    assert cli.dispatch(args) == rows[:1]


def test_done_docs_joins_evidence_and_completed_tasks(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agops.session_view import done_docs
    from agops.state import State, TaskState

    def info(plan: str, status: str) -> PlanInfo:
        return PlanInfo(
            plan, plan, status, frozenset(), {"first": "First", "second": "Second"}, frozenset()
        )

    plans = {
        p: info(p, status)
        for p, status in [
            ("shared-plan", "completed"),
            ("other-plan", "cancelled"),
            ("open-plan", "active"),
        ]
    }
    state = State()
    state.plan("shared-plan").tasks["first"] = TaskState(
        status="completed",
        evidence=["https://claude.ai/artifact/ev1", "https://claude.ai/artifact/indexed"],
    )
    state.plan("shared-plan").completed_at = "2026-01-01T00:00:00Z"
    state.plan("open-plan").tasks["first"] = TaskState(status="completed")
    state.plan("open-plan").tasks["second"] = TaskState(status="ready")
    monkeypatch.setattr(
        NotesBridge,
        "page_index",
        lambda self, plan_ids=None: [
            {
                "plan": "other-plan",
                "task": None,
                "title": "Cancelled",
                "path": "/tmp/page.html",
                "source": "meta",
                "at": "2026-01-02T00:00:00Z",
            },
            {
                "plan": "open-plan",
                "task": "second",
                "title": "Open",
                "path": "/tmp/open.html",
                "source": "meta",
                "at": "2026-01-03T00:00:00Z",
            },
        ],
    )
    monkeypatch.setattr(
        "agops.session_view.read_artifacts",
        lambda: [
            {
                "url": "https://claude.ai/code/artifact/indexed",
                "plan": "open-plan",
                "task": "first",
                "title": "Indexed",
                "source": "meta",
                "at": "2026-01-04T00:00:00Z",
            },
            {
                "url": "https://claude.ai/artifact/gone",
                "plan": "gone-plan",
                "task": None,
                "title": "Gone",
                "source": "meta",
                "at": "2026-01-05T00:00:00Z",
            },
        ],
    )
    docs = done_docs(hub, plans, state)
    assert [(row["plan"], row["source"]) for row in docs] == [
        ("open-plan", "meta"),
        ("other-plan", "meta"),
        ("shared-plan", "evidence"),
    ]
    assert docs[1]["cancelled"]
    assert docs[2]["url"] == "https://claude.ai/artifact/ev1"


def test_missing_pages_are_marked_and_sorted_last(tmp_path: Path) -> None:
    real = tmp_path / "real.html"
    real.write_text("<title>Real</title>", encoding="utf-8")
    pages = [
        {"path": str(tmp_path / "gone.html"), "title": "Gone", "at": "2026-12-04T10:00:00Z"},
        {"path": str(real), "title": "Real", "at": "2026-12-03T10:00:00Z"},
    ]
    entry = {"kind": "pane", "agent": "claude", "target": "0:1.1", "pane": "%1"}
    entry |= {"cwd": str(tmp_path), "pages": pages}
    lines = [line for line, _ in detail_rows(entry)]
    real_line = next(i for i, line in enumerate(lines) if line.endswith("  Real"))
    gone_line = next(i for i, line in enumerate(lines) if line.endswith("Gone (missing)"))
    assert real_line < gone_line


def test_prune_pages_drops_shell_variables_and_missing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agops.sessions import prune_pages

    monkeypatch.setenv("AGOPS_STATE_DIR", str(tmp_path / "state"))
    real = tmp_path / "real.html"
    real.write_text("<title>Real</title>", encoding="utf-8")
    record = new_link("claude", "s-prune")
    record["pages"] = [
        {"path": str(tmp_path / "$f"), "title": "$f"},
        {"path": str(tmp_path / "gone.html"), "title": "Gone"},
        {"path": str(real), "title": "Real"},
    ]
    write_link(record)

    assert prune_pages() == 2
    assert [page["title"] for page in read_link("claude", "s-prune")["pages"]] == ["Real"]
    assert prune_pages() == 0


def test_session_files_have_their_own_section(tmp_path: Path) -> None:
    kept = tmp_path / "pkg-B.md"
    kept.write_text("# B", encoding="utf-8")
    files = [
        {"path": str(tmp_path / "gone.md"), "title": "gone.md", "at": "2026-12-07T10:00:00Z"},
        {"path": str(kept), "title": "pkg-B.md", "at": "2026-12-06T10:00:00Z"},
    ]
    entry = {"kind": "pane", "agent": "claude", "target": "0:1.1", "pane": "%1"}
    entry |= {"cwd": str(tmp_path), "files": files}
    rows = detail_rows(entry)
    lines = [line for line, _ in rows]
    assert "Files (this session)" in lines
    assert lines.index("Files (this session)") < next(
        i for i, line in enumerate(lines) if line.endswith("  pkg-B.md")
    )
    assert lines[-1].endswith("gone.md (missing)")
    item = next(item for line, item in rows if line.endswith("  pkg-B.md"))
    assert item is not None and (item.kind, item.target) == ("path", str(kept))


@pytest.mark.parametrize(
    ("title", "name", "status"),
    [
        ("codex | Review pilot", "Review pilot", None),
        ("codex | Ready | Review pilot | project", "Review pilot", "Ready"),
        ("codex | Working | Tasks 0/2 | Review | pilot ⠋ project", "Review | pilot", "Working"),
        ("codex | Waiting | project", "codex", "Waiting"),
        (
            "[ ! ] Action Required | codex | Review pilot | project",
            "Review pilot",
            "Action Required",
        ),
        (
            "[ . ] Action Required | codex | Tasks 1/2 | Review pilot | project",
            "Review pilot",
            "Action Required",
        ),
    ],
)
def test_codex_title_separates_the_conversation_from_activity(
    title: str, name: str, status: str | None
) -> None:
    pane = replace(parse_panes(PANES)[1], title=f"{title} | {CODEX[:29]}...")
    assert pane.name == name and pane.codex_heading[1] == status
    assert pane.session == CODEX[:29]


def test_attention_joins_explicit_input_approvals_and_approved_blockers(
    hub: Hub, plan_file: Path, pick_env: list[list[str]], project_paths: tuple[Path, Path, Path]
) -> None:
    hub.approve_plan("shared-plan")
    hub.claim_task("shared-plan", "first", "codex", CODEX, project_paths[0])
    hub.block_task("shared-plan", "first", "codex", CODEX, "Waiting on access")
    plan = plan_file.read_text()
    plan_file.write_text(plan.replace("First task", "Draft task title"))
    hub.draft_plan(plan_file, "codex", CODEX)
    plan_file.write_text(
        plan.replace("shared-plan", "draft-plan").replace("Shared plan", "Draft plan")
    )
    hub.draft_plan(plan_file, "codex", CODEX)
    panes = PANES.replace(
        "codex | fixing things", "[ . ] Action Required | codex | Review pilot | widgets"
    )
    tmux = FakeTmux(panes)
    fzf = FakeFzf((0, "attention\n%0\tx\n"), (0, "0\tCodex needs input\n"))
    picker = Picker(hub, runner=tmux, fzf_runner=fzf)
    assert picker.run() == 0
    assert [label for label, _ in picker.attention] == [
        "Codex needs input · 0:2.1 · Review pilot",
        "Approve revision 1 · Draft plan",
        "Approve revision 2 · Shared plan",
        "Blocked · Shared plan / First task · Waiting on access",
    ]
    assert ["tmux", "select-pane", "-t", "%3"] in tmux.calls
    tmux.panes = panes.replace("[ . ] Action Required | codex", "codex | Waiting")
    try:
        picker.load()
        assert len(picker.attention) == 3
    finally:
        picker.cleanup()


def test_checkpoint_uses_the_linked_task_and_the_latest_event_for_the_plan(
    hub: Hub, project_paths: tuple[Path, Path, Path]
) -> None:
    hub.approve_plan("shared-plan")
    cwd = project_paths[0]
    hub.claim_task("shared-plan", "first", "codex", CODEX, cwd)
    hub.checkpoint_task("shared-plan", "first", "codex", CODEX, "Old progress", [])
    url = "https://example.com/evidence"
    hub.checkpoint_task("shared-plan", "first", "codex", CODEX, "First progress", [url])
    hub.complete_task("shared-plan", "first", "codex", CODEX, "First done", ["Tests passed"])
    view = SessionView(hub)
    [plan] = view.enrich(view.plan_entries([]))
    assert plan["next_action"] == "Second task"
    hub.claim_task("shared-plan", "second", "codex", CODEX, cwd)
    hub.checkpoint_task("shared-plan", "second", "codex", CODEX, "Second progress", [])
    view = SessionView(hub)
    pane = parse_panes(PANES)[1]
    entry = view.entry(pane, _codex_record())
    [linked, plan] = view.enrich([entry, *view.plan_entries([])])
    assert linked["checkpoint"]["summary"] == "First progress"
    assert linked["checkpoint"]["evidence"] == [url]
    assert plan["checkpoint"]["summary"] == "Second progress"
    assert any(
        item and item.kind == "url" and item.target == url for _, item in detail_rows(linked)
    )


def test_link_picker_ranks_the_conversation_title_then_the_project(
    hub: Hub, pick_env: list[list[str]]
) -> None:
    panes = PANES.replace(
        "codex | fixing things", "codex | Working | Billing production service | widgets"
    )
    fzf = FakeFzf((130, ""))
    picker = Picker(hub, runner=FakeTmux(panes), fzf_runner=fzf)
    try:
        picker.load()
        plans = _plans()
        best = plans["billing-production-service"]
        plans["billing-project-match"] = replace(
            best, id="billing-project-match", projects=frozenset({"acme-network"})
        )
        picker.view._plans = plans
        entry = next(row for row in picker.entries if row["agent"] == "codex")
        entry["project"] = "acme-network"
        assert not picker.relink(entry)
        choices = fzf.calls[0][1].splitlines()
        assert choices[1].startswith("billing-project-match\t")
        assert choices[3].startswith("billing-production-service\t")
    finally:
        picker.cleanup()


def test_waiting_dep_and_done_hidden():
    from agops.session_view import plan_tasks
    from agops.state import PlanState, TaskState

    info = PlanInfo(
        "p",
        "Plan",
        "active",
        frozenset(),
        {"a": "A", "b": "B"},
        frozenset(),
        dependencies={"b": ["a"]},
    )
    state = PlanState("p")
    assert plan_tasks(info, state)[1]["status"] == "waiting"
    state.tasks["a"] = TaskState(status="completed")
    assert plan_tasks(info, state)[1]["status"] == "ready"
    entry = plan_entry(info)
    entry["tasks"] = plan_tasks(info, state)
    hidden = "\n".join(text for text, _ in detail_rows(entry, done_expanded=False))
    shown = "\n".join(text for text, _ in detail_rows(entry, done_expanded=True))
    assert "Done (1) · T show" in hidden
    assert "  done      a" not in hidden
    assert "  done      a" in shown
