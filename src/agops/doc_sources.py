"""Private indexes of external documents for the picker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

from . import security, sessions


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "svg"}:
            self.skip += 1
        elif not self.skip:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "svg"} and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _excerpt(text: str, name: str, html: bool = False) -> str:
    try:
        security.validate_content(text, name)
    except ValueError:
        return ""
    if html:
        parser = TextHTML()
        parser.feed(text)
        text = " ".join("".join(parser.parts).split())
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)[:4096]


def _folder(root: Path) -> Path:
    key = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:20]
    return sessions.state_root() / f"document-sources-{key}"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".index-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def configure(root: Path, repos: dict[str, str]) -> None:
    _write(_folder(root) / "config.json", {"repos": repos})


def load(root: Path) -> list[dict]:
    rows = _read(_folder(root) / "index.json", [])
    return rows if isinstance(rows, list) else []


def _now() -> str:
    return datetime.now(UTC).isoformat()


def import_confluence(root: Path, site: str, space: str, pages: list[dict]) -> None:
    stamp = _now()
    by_id = {str(p["id"]): p for p in pages if p.get("id")}
    rows = [
        r for r in load(root) if not (r.get("kind") == "confluence" and r.get("group") == space)
    ]
    for key, page in by_id.items():
        ancestors = []
        seen = {key}
        parent = str(page.get("parentId") or "")
        while parent in by_id and parent not in seen:
            seen.add(parent)
            item = by_id[parent]
            ancestors.insert(0, item.get("title") or "Untitled")
            parent = str(item.get("parentId") or "")
        at = (page.get("version") or {}).get("createdAt") or page.get("createdAt") or ""
        body = page.get("body") or ""
        if isinstance(body, dict):
            body = body.get("value") or (body.get("storage") or {}).get("value") or ""
        rows.append(
            dict(
                kind="confluence",
                id=f"confluence:{site}:{key}",
                title=page.get("title") or "Untitled",
                url=f"https://{site}/wiki/spaces/{quote(space)}/pages/{quote(key)}",
                group=space,
                path=" / ".join(ancestors),
                at=at,
                date=at[:10],
                excerpt=_excerpt(str(body), "page.md", isinstance(page.get("body"), dict)),
                synced_at=stamp,
            )
        )
    _write(_folder(root) / "index.json", rows)


def refresh(root: Path) -> str:
    folder = _folder(root)
    repos = _read(folder / "config.json", {}).get("repos", {})
    replacements = {}
    failures = []
    done = 0
    for repo, checkout in repos.items():
        try:
            meta = subprocess.run(
                ["gh", "repo", "view", repo, "--json", "defaultBranchRef"],
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
            )
            branch = json.loads(meta.stdout)["defaultBranchRef"]["name"]
            result = subprocess.run(
                ["gh", "api", f"repos/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"],
                capture_output=True,
                text=True,
                timeout=45,
                check=True,
            )
            tree = json.loads(result.stdout)
            if tree.get("truncated"):
                raise ValueError("repository tree truncated")
            stamp = _now()
            fresh = []
            for entry in tree["tree"]:
                path = entry.get("path", "")
                ext = Path(path).suffix.lower()
                if entry.get("type") != "blob" or not (
                    ("/" not in path and re.fullmatch(r"readme(?:\.[a-z0-9]+)?", path, re.I))
                    or (
                        path.startswith("docs/")
                        and ext in {".md", ".mdx", ".html", ".htm", ".rst", ".adoc", ".txt", ".pdf"}
                    )
                ):
                    continue
                excerpt = ""
                if (
                    ext in {".md", ".mdx", ".rst", ".adoc", ".txt", ".html", ".htm"}
                    and checkout
                    and entry.get("size", 0) <= 1024 * 1024
                ):
                    blob = subprocess.run(
                        ["git", "-C", checkout, "show", entry["sha"]],
                        capture_output=True,
                        timeout=5,
                    )
                    if blob.returncode == 0:
                        excerpt = _excerpt(
                            blob.stdout.decode("utf-8", errors="replace"),
                            path,
                            ext in {".html", ".htm"},
                        )
                fresh.append(
                    dict(
                        kind="github",
                        id=f"github:{repo}:{path}",
                        title=Path(path).name,
                        url=(
                            f"https://github.com/{repo}/blob/"
                            f"{quote(branch, safe='')}/{quote(path, safe='/')}"
                        ),
                        group=repo,
                        path=path,
                        at="",
                        date="",
                        excerpt=excerpt,
                        synced_at=stamp,
                    )
                )
            replacements[repo] = fresh
            done += 1
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            failures.append(repo)
    rows = [
        r for r in load(root) if not (r.get("kind") == "github" and r.get("group") in replacements)
    ]
    for fresh in replacements.values():
        rows.extend(fresh)
    _write(folder / "index.json", rows)
    return f"Refreshed {done} repositories" + (
        f"; unavailable: {', '.join(failures)}" if failures else ""
    )
