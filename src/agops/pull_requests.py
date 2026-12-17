"""GitHub pull requests referenced by picker rows and their background lookups."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from time import monotonic

from .ids import normalize_remote

REPO = r"[a-z0-9][a-z0-9-]*/(?!\.{1,2}(?:/|#|$))[a-z0-9_.-]+"
URL = re.compile(rf"https?://github\.com/({REPO})/pull/([1-9][0-9]*)(?![\w-])", re.I)
SHORTHAND = re.compile(rf"(?<![\w./-])({REPO}|[a-z0-9_.-]+)#([1-9][0-9]*)(?![\w-])", re.I)
FIELDS = "url,title,state,isDraft"
CACHE_SECONDS = 30


@dataclass(frozen=True)
class PullRef:
    repo: str
    number: str

    @property
    def label(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"


@dataclass(frozen=True)
class Mention:
    ref: PullRef
    source: str
    linked: bool = True  # A full PR URL can open before GitHub confirms it.


@dataclass(frozen=True)
class PullInfo:
    ref: PullRef
    title: str
    state: str


@dataclass(frozen=True)
class Result:
    details: dict[PullRef, PullInfo]
    branch: PullRef | None = None
    unavailable: bool = False
    done: bool = False


def github_repo(remote: str) -> str | None:
    try:
        normalized = normalize_remote(remote)
    except ValueError:
        return None
    host, _, repo = normalized.partition("/")
    return repo if host == "github.com" and re.fullmatch(REPO, repo, re.I) else None


def mentions(
    strings: Iterable[str], source: str, alias: Callable[[str], str | None] | None = None
) -> list[Mention]:
    found = {}
    for text in strings:
        for repo, number in URL.findall(text):
            ref = PullRef(repo.lower(), number)
            found[ref] = Mention(ref, source)
        if alias is None:
            continue
        for repo, number in SHORTHAND.findall(text):
            repo = repo.lower()
            qualified = repo if "/" in repo else alias(repo)
            if qualified:
                ref = PullRef(qualified, number)
                found.setdefault(ref, Mention(ref, source, linked=False))
    return list(found.values())


def visible_pulls(
    refs: Iterable[Mention], result: Result
) -> list[tuple[PullRef, PullInfo | None, list[str]]]:
    sources: dict[PullRef, list[str]] = {result.branch: ["branch"]} if result.branch else {}
    for mention in refs:
        if mention.linked or mention.ref in result.details:
            labels = sources.setdefault(mention.ref, [])
            if mention.source not in labels:
                labels.append(mention.source)
    return [(ref, result.details.get(ref), labels) for ref, labels in sources.items()]


class Unavailable(Exception):
    """The CLI could not reach or read GitHub."""


class Cancelled(Exception):
    """The popup closed or switched to another row."""


def command(
    args: list[str], cwd: str | None, env: dict[str, str], cancel: Event
) -> subprocess.CompletedProcess[str]:
    if cancel.is_set():
        raise Cancelled
    deadline = monotonic() + 6
    try:
        with subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        ) as process:
            try:
                while not cancel.is_set() and monotonic() < deadline:
                    try:
                        out, err = process.communicate(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        continue
                    return subprocess.CompletedProcess(args, process.returncode, out, err)
                if cancel.is_set():
                    raise Cancelled
                raise Unavailable
            finally:
                if process.poll() is None:
                    process.kill()
    except OSError as exc:
        raise Unavailable from exc


def fetch(
    run: Callable[..., subprocess.CompletedProcess[str]], ref: PullRef | None, cwd: str | None
) -> PullInfo | None:
    args = ["gh", "pr", "view"]
    if ref:
        args += [ref.number, "--repo", f"github.com/{ref.repo}"]
    response = run([*args, "--json", FIELDS], cwd)
    if response.returncode:
        # gh reports an issue number as an unresolved PullRequest.
        if re.search(
            r"no pull requests? found|could not resolve to a pullrequest",
            response.stderr,
            re.I,
        ):
            return None
        raise Unavailable
    try:
        data = json.loads(response.stdout)
        url = URL.fullmatch(data["url"])
        if url is None:
            raise ValueError
        found = PullRef(url[1].lower(), url[2])
        if ref and found != ref:
            return None
        state = "draft" if data["state"] == "OPEN" and data["isDraft"] else data["state"].lower()
        return PullInfo(found, " ".join(data["title"].split()), state)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Unavailable from exc


def worktree(
    run: Callable[..., subprocess.CompletedProcess[str]], paths: tuple[str, ...]
) -> tuple[str, str] | None:
    for cwd in paths:
        if not Path(cwd).is_dir():
            continue
        root = run(["git", "rev-parse", "--show-toplevel"], cwd)
        if root.returncode:
            continue
        cwd = root.stdout.strip()
        branch = run(["git", "branch", "--show-current"], cwd)
        if branch.returncode or not branch.stdout.strip():
            return None  # The selected checkout is on a detached HEAD.
        remote = run(["git", "remote", "-v"], cwd)
        urls = (line.split()[1] for line in remote.stdout.splitlines() if len(line.split()) >= 2)
        return (cwd, branch.stdout.strip()) if any(github_repo(url) for url in urls) else None
    return None


class Lookup:
    """One selected row at a time. A replaced worker can publish only to its old queue."""

    def __init__(self) -> None:
        self.cancel = Event()
        self.updates: SimpleQueue[Result] = SimpleQueue()
        self.details: dict[PullRef, PullInfo | None] = {}
        self.branches: dict[tuple[str, str], PullInfo | None] = {}
        self.pending = False
        self.cache_until = monotonic() + CACHE_SECONDS
        self.worker: Thread | None = None

    def close(self) -> None:
        self.cancel.set()
        if self.worker is not None:
            self.worker.join(timeout=0.25)

    def select(
        self, paths: tuple[str, ...], refs: Iterable[Mention], *, refresh: bool = False
    ) -> None:
        self.cancel.set()
        now = monotonic()
        if refresh or now >= self.cache_until:
            self.details, self.branches = {}, {}
            self.cache_until = now + CACHE_SECONDS
        unique = tuple(dict.fromkeys(mention.ref for mention in refs))
        self.cancel = Event()
        self.updates = SimpleQueue()
        self.pending = bool(paths or unique)
        if self.pending:
            self.worker = Thread(
                target=lookup,
                args=(paths, unique, self.cancel, self.updates, self.details, self.branches),
                daemon=True,
            )
            self.worker.start()

    def poll(self) -> Result | None:
        result = None
        while True:
            try:
                result = self.updates.get_nowait()
            except Empty:
                break
        if result:
            self.pending = not result.done
        return result


def lookup(
    paths: tuple[str, ...],
    refs: tuple[PullRef, ...],
    cancel: Event,
    updates: SimpleQueue[Result],
    cache: dict[PullRef, PullInfo | None],
    branches: dict[tuple[str, str], PullInfo | None],
) -> None:
    if cancel.wait(0.15):
        return
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_HOST": "github.com"}
    env.pop("GH_REPO", None)  # The selected worktree or explicit repository supplies the context.
    state: dict[PullRef, PullInfo] = {}
    branch = None
    unavailable = False
    deadline = monotonic() + 10

    def run(args: list[str], cwd: str | None) -> subprocess.CompletedProcess[str]:
        return command(args, cwd, env, cancel)

    try:
        tree = worktree(run, paths)
        if (tree or refs) and not shutil.which("gh"):
            raise Unavailable
        if tree:
            try:
                if tree not in branches:
                    branches[tree] = fetch(run, None, tree[0])
                if found := branches[tree]:
                    branch = found.ref
                    cache[found.ref] = state[found.ref] = found
                    updates.put(Result(state.copy(), branch))
            except Unavailable:
                unavailable = True
        for ref in refs:
            if cancel.is_set():
                return
            if monotonic() >= deadline:
                unavailable = True
                break
            try:
                if ref not in cache:
                    cache[ref] = fetch(run, ref, None)
                if found := cache[ref]:
                    state[ref] = found
                    updates.put(Result(state.copy(), branch, unavailable))
            except Unavailable:
                unavailable = True
    except Cancelled:
        return
    except Unavailable:
        unavailable = True
    if not cancel.is_set():
        updates.put(Result(state, branch, unavailable, done=True))
