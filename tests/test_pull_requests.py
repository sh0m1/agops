from __future__ import annotations

import json
from pathlib import Path
from queue import SimpleQueue
from subprocess import CompletedProcess
from threading import Event

import pytest

from agops import pull_requests as pr


def test_pr_references_are_deduplicated_and_unconfirmed_issues_are_hidden() -> None:
    saved = pr.mentions(["https://GitHub.com/Owner/Repo/pull/42/files?diff=split"], "saved link")
    evidence = pr.mentions(["[Review](https://github.com/owner/repo/pull/42)"], "task evidence")
    todos = pr.mentions(
        ["repo#42 owner/repo#88 ambiguous#3 https://github.com/owner/repo/issues/9"],
        "todo",
        lambda name: "owner/repo" if name == "repo" else None,
    )
    ref = pr.PullRef("owner/repo", "42")
    info = pr.PullInfo(ref, "Tidy the picker", "merged")
    assert pr.visible_pulls([*saved, *evidence, *todos], pr.Result({ref: info}, ref)) == [
        (ref, info, ["branch", "saved link", "task evidence", "todo"])
    ]
    assert [mention.ref.number for mention in todos] == ["42", "88"]


def test_background_load_resolves_branch_and_reuses_confirmed_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr.shutil, "which", lambda _: "/fake/gh")
    ref = pr.PullRef("owner/repo", "42")
    issue = pr.PullRef("owner/repo", "88")
    calls = []

    def command(args, cwd, env, cancel):
        calls.append((args, cwd))
        assert env["GH_PROMPT_DISABLED"] == "1"
        if args[:2] == ["git", "rev-parse"]:
            return CompletedProcess(args, 0, cwd + "\n", "")
        if args[:2] == ["git", "branch"]:
            return CompletedProcess(args, 0, "fix/picker\n", "")
        if args[:2] == ["git", "remote"]:
            return CompletedProcess(args, 0, "origin git@github.com:Owner/Repo.git (fetch)\n", "")
        if args[3] == "88":
            return CompletedProcess(args, 1, "", "Could not resolve to a PullRequest")
        assert cwd == str(tmp_path)
        data = {"url": ref.url, "title": "Tidy picker", "state": "OPEN", "isDraft": True}
        return CompletedProcess(args, 0, json.dumps(data), "")

    monkeypatch.setattr(pr, "command", command)
    cache, branches = {}, {}
    for _ in range(2):
        updates = SimpleQueue()
        pr.lookup((str(tmp_path),), (ref, issue), Event(), updates, cache, branches)
        while not (result := updates.get_nowait()).done:
            pass
        assert result.branch == ref
        assert result.details == {ref: pr.PullInfo(ref, "Tidy picker", "draft")}
        assert not result.unavailable
    assert len([args for args, _ in calls if args[0] == "gh"]) == 2


def test_detached_head_and_offline_lookup_keep_saved_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr.shutil, "which", lambda _: "/fake/gh")
    ref = pr.PullRef("owner/repo", "12")

    def command(args, cwd, env, cancel):
        if args[0] == "git":
            output = str(tmp_path) + "\n" if args[1] == "rev-parse" else ""
            return CompletedProcess(args, 0, output, "")
        assert args[3:6] == ["12", "--repo", "github.com/owner/repo"]
        return CompletedProcess(args, 1, "", "authentication unavailable")

    monkeypatch.setattr(pr, "command", command)
    updates = SimpleQueue()
    pr.lookup((str(tmp_path),), (ref,), Event(), updates, {}, {})
    result = updates.get_nowait()
    assert result.done and result.unavailable and result.branch is None
    assert pr.visible_pulls([pr.Mention(ref, "saved link")], result) == [
        (ref, None, ["saved link"])
    ]


def test_switching_rows_discards_late_results(monkeypatch: pytest.MonkeyPatch) -> None:
    class Thread:
        def __init__(self, *, target, args, daemon):
            pass

        def start(self):
            pass

        def join(self, **kwargs):
            pass

    monkeypatch.setattr(pr, "Thread", Thread)
    lookup = pr.Lookup()
    lookup.select(("/first",), ())
    previous, cancelled = lookup.updates, lookup.cancel
    lookup.select(("/second",), ())
    previous.put(pr.Result({}, pr.PullRef("owner/old", "1"), done=True))
    assert cancelled.is_set()
    assert lookup.poll() is None
    current = pr.Result({}, pr.PullRef("owner/new", "2"), done=True)
    lookup.updates.put(current)
    assert lookup.poll() == current and not lookup.pending


def test_branch_miss_expires_so_a_new_pr_can_appear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr.shutil, "which", lambda _: "/fake/gh")
    now = 0.0
    opened = False
    ref = pr.PullRef("owner/repo", "42")

    class InlineThread:
        def __init__(self, *, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    def command(args, cwd, env, cancel):
        if args[0] == "git":
            output = {
                "rev-parse": str(tmp_path),
                "branch": "fix/picker",
                "remote": "origin git@github.com:Owner/Repo.git (fetch)",
            }[args[1]]
            return CompletedProcess(args, 0, output, "")
        if not opened:
            return CompletedProcess(args, 1, "", "no pull requests found")
        data = {"url": ref.url, "title": "New PR", "state": "OPEN", "isDraft": False}
        return CompletedProcess(args, 0, json.dumps(data), "")

    monkeypatch.setattr(pr, "Thread", InlineThread)
    monkeypatch.setattr(pr, "command", command)
    monkeypatch.setattr(pr, "monotonic", lambda: now)
    lookup = pr.Lookup()
    lookup.select((str(tmp_path),), ())
    assert lookup.poll().branch is None

    opened = True
    lookup.select((str(tmp_path),), ())
    assert lookup.poll().branch is None

    now += pr.CACHE_SECONDS
    lookup.select((str(tmp_path),), ())
    assert lookup.poll().branch == ref
