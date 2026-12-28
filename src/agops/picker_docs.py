"""Document browser for the persistent picker."""

from __future__ import annotations

import curses
import hashlib
import json
import os
import re
import tempfile
import textwrap
import threading
from collections import Counter
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from . import session_view as sv
from . import sessions
from .picker_screen import PaneList, ScreenRow, styled_lines, tint, write_line, write_runs


def clean(value: Any) -> str:
    return " ".join(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value or "")).split())


def short_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return value


def wrap_preview(line: str, width: int) -> list[str]:
    """Wrap visible text at words while carrying the first ANSI style to each line."""
    match = sv.ANSI.search(line)
    style = match.group() if match else ""
    plain = sv.ANSI.sub("", line)
    return [
        style + part + ("\x1b[0m" if style else "")
        for part in (
            textwrap.wrap(
                plain, width=max(1, width), replace_whitespace=False, drop_whitespace=True
            )
            or [""]
        )
    ]


class VisibleHTML(HTMLParser):
    """Extract a small, safe text excerpt from a local page."""

    ignored = {"script", "style", "svg", "head", "nav", "footer", "noscript", "template"}
    blocks = {"h1", "h2", "h3", "h4", "p", "li", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.block = 0
        self.parts: list[str] = []
        self.lines: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.ignored:
            self.skip += 1
        elif not self.skip and tag in self.blocks:
            self.block += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.ignored and self.skip:
            self.skip -= 1
        elif not self.skip and tag in self.blocks and self.block:
            self.block -= 1
            if not self.block:
                line = clean("".join(self.parts))
                if line:
                    self.lines.append(line)
                self.parts = []

    def handle_data(self, data: str) -> None:
        if not self.skip and self.block:
            self.parts.append(data)


def page_excerpt(doc: dict[str, Any]) -> list[str]:
    path = doc.get("path")
    if doc.get("kind") != "page" or not path or Path(path).suffix.lower() not in {".html", ".htm"}:
        return []
    try:
        local = Path(path)
        if local.is_symlink() or not local.is_file():
            return []
        with local.open("rb") as stream:
            data = stream.read(131072).decode("utf-8", errors="replace")
        parser = VisibleHTML()
        parser.feed(data)
    except (OSError, ValueError):
        return []
    title = clean(doc.get("title")).casefold()
    return [line for line in parser.lines if line.casefold() != title][:12]


def doc_key(doc: dict[str, Any]) -> str:
    if doc.get("kind") in {"github", "confluence"}:
        return str(doc.get("id"))
    if doc.get("kind") == "page":
        return "page:" + str(doc.get("path") or doc.get("vault_path") or "")
    return "artifact:" + str(sv.artifact_id(doc.get("url") or ""))


def short_sync(value: str | None) -> str:
    moment = sv.local_time(value)
    return moment.strftime("%d %b %Y %H:%M").lstrip("0") if moment else clean(value)


def folder(doc: dict[str, Any]) -> str:
    path = str(doc.get("path") or "")
    return path if doc.get("kind") == "confluence" else path.rpartition("/")[0]


class DocsScreen:
    def __init__(self, picker: Any) -> None:
        self.picker = picker
        self.left = PaneList()
        self.searching = False
        self.source = "agops"
        self.worker = None
        self.refresh_result = None
        self.hidden = False
        self.expanded: set[str] = set()
        self.preview_top = 0
        self.height = 1
        hub_id = hashlib.sha256(str(picker.hub.root.resolve()).encode()).hexdigest()[:20]
        self.path = sessions.state_root() / f"picker-docs-{hub_id}.json"
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.favorites = set(data.get("favorites", []))
            self.hidden_keys = set(data.get("hidden", []))
        except (OSError, ValueError, AttributeError, TypeError):
            self.favorites, self.hidden_keys = set(), set()
        self.docs: dict[str, dict[str, Any]] = {}
        self.reload()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".picker-docs-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {"favorites": sorted(self.favorites), "hidden": sorted(self.hidden_keys)},
                    stream,
                )
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def reload(self, refresh: bool = False) -> None:
        plans = self.picker.view.plans
        if refresh:
            self.picker._docs = None
            plans = sv.plan_infos(self.picker.hub)
        if self.picker._docs is None:
            self.picker._docs = sv.done_docs(
                self.picker.hub, plans, sv.load_state(self.picker.hub.root)
            )
        raw = self.picker._docs
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for doc in raw:
            groups.setdefault(
                (doc.get("plan"), doc.get("task"), clean(doc.get("title")).casefold()), []
            ).append(doc)
        self.docs = {}
        for group in groups.values():
            pages = [d for d in group if d.get("kind") == "page"]
            artifacts = [d for d in group if d.get("kind") == "artifact"]
            if len(pages) == len(artifacts) == 1:
                doc = dict(pages[0], paired=artifacts[0])
                self.docs[doc_key(doc)] = doc
            else:
                for doc in group:
                    self.docs[doc_key(doc)] = doc
        from . import doc_sources

        for doc in doc_sources.load(self.picker.hub.root):
            self.docs[doc_key(doc)] = doc
        self.rebuild()

    def poll(self) -> bool:
        if self.worker and not self.worker.is_alive():
            self.worker = None
            self.reload()
            self.picker.notify(self.refresh_result or "Documents refreshed")
            return True
        return False

    def rebuild(self) -> None:
        previous = self.left.key
        docs = [
            d
            for k, d in self.docs.items()
            if (
                self.source == "all"
                or (self.source == "agops" and d.get("kind") in {"page", "artifact"})
                or d.get("kind") == self.source
            )
            and (k in self.hidden_keys) == self.hidden
            and (self.picker.show_cancelled or not d.get("cancelled"))
        ]
        docs.sort(key=lambda d: d.get("at") or "", reverse=True)
        if self.left.query:
            candidates = [
                f"{i}\t"
                + " ".join(
                    clean(d.get(k) or "")
                    for k in (
                        "title",
                        "plan",
                        "plan_title",
                        "task",
                        "task_title",
                        "path",
                        "url",
                        "date",
                        "kind",
                        "group",
                        "excerpt",
                    )
                )
                + " "
                + str((d.get("paired") or {}).get("url") or "")
                for i, d in enumerate(docs)
            ]
            code, matches = sv.fzf(
                candidates,
                [
                    "--delimiter",
                    "\t",
                    "--nth=2..",
                    "--no-sort",
                    "--exact",
                    f"--filter={self.left.query}",
                ],
                self.picker.fzf_runner,
            )
            if code == sv.FZF_MISSING:
                raise ValueError("fzf is not installed")
            docs = [
                docs[int(m.split("\t", 1)[0])]
                for m in matches
                if m.split("\t", 1)[0].isdigit() and int(m.split("\t", 1)[0]) < len(docs)
            ]
        buckets: dict[str, list[dict[str, Any]]] = {}
        cutoff = date.today() - timedelta(days=6)
        for doc in docs:
            key = doc_key(doc)
            day = doc.get("date") or "-"
            if key in self.favorites:
                group = "Favorites"
            elif doc.get("kind") in {"github", "confluence"}:
                group = doc.get("group") or "Other"
            elif day >= cutoff.isoformat():
                group = "Last 7 days"
            else:
                group = day[:7] if len(day) >= 7 else "Unknown date"
            buckets.setdefault(group, []).append(doc)
        self.buckets = buckets
        title_counts = Counter(clean(doc.get("title")).casefold() for doc in docs)
        rows = []
        names = [name for name in ("Favorites", "Last 7 days") if name in buckets]
        rest = [name for name in buckets if name not in names]
        months = sorted((n for n in rest if re.fullmatch(r"\d{4}-\d{2}", n)), reverse=True)
        names += months + sorted(n for n in rest if n not in months)

        for name in names:
            month = name not in {"Favorites", "Last 7 days"}
            try:
                label = datetime.strptime(name, "%Y-%m").strftime("%B %Y") if month else name
            except ValueError:
                label = name
            arrow = "▾" if name in self.expanded or self.left.query else "▸"
            rows.append(
                ScreenRow(
                    f"month:{name}" if month and not self.left.query else None,
                    f"{arrow} {label} ({len(buckets[name])})"
                    if month
                    else f"{name} ({len(buckets[name])})",
                )
            )
            if not month or name in self.expanded or self.left.query:
                group_docs = buckets[name]
                if name not in {"Favorites", "Last 7 days"} and any(
                    d.get("kind") in {"github", "confluence"} for d in group_docs
                ):
                    group_docs = sorted(
                        group_docs,
                        key=lambda d: (folder(d).casefold(), clean(d.get("title")).casefold()),
                    )
                last_folder = None
                for doc in group_docs:
                    if doc.get("kind") in {"github", "confluence"} and name not in {
                        "Favorites",
                        "Last 7 days",
                    }:
                        parent = folder(doc)
                        if parent != last_folder:
                            rows.append(ScreenRow(None, "  " + (parent or "Root")))
                            last_folder = parent
                    title = clean(doc.get("title")) or "Untitled"
                    context = (
                        doc.get("task") or doc.get("plan") or doc.get("path") or doc.get("group")
                    )
                    suffix = f" · {context or ''}" if title_counts[title.casefold()] > 1 else ""
                    rows.append(
                        ScreenRow(doc_key(doc), title + suffix, short_date(doc.get("date") or ""))
                    )
        self.match_count = len(docs)
        self.left.rows = rows
        self.left.show(rows, previous)

    def targets(self) -> list[dict[str, Any]]:
        keys = self.left.marks or ({self.left.key} if self.left.key else set())
        return [self.docs[k] for k in self.docs if k in keys]

    def action(self, key: str | int) -> str | None:
        old = self.left.key
        if self.searching:
            if key in ("\x1b", "\r", curses.KEY_ENTER):
                self.searching = False
            elif key in ("\b", "\x7f", curses.KEY_BACKSPACE, "\x15"):
                self.left.query = "" if key == "\x15" else self.left.query[:-1]
                self.rebuild()
            elif isinstance(key, str) and key.isprintable():
                self.left.query += key
                self.rebuild()
        elif key in ("1", "2", "3", "4"):
            self.source = {"1": "agops", "2": "confluence", "3": "github", "4": "all"}[key]
            self.left.marks.clear()
            self.rebuild()
        elif key in ("/", "i"):
            self.searching = True
        elif key == "\x1b":
            if self.left.query:
                self.left.query = ""
                self.rebuild()
            else:
                return "back"
        elif key == "h":
            return "back"
        elif key in ("q", "\x03"):
            return "quit"
        elif key in ("j", "l") and re.fullmatch(r"month:\d{4}-\d{2}", old or ""):
            month = old.removeprefix("month:")
            self.expanded.add(month)
            self.rebuild()
            if key == "j":
                self.left.move(1)
        elif key in ("j", curses.KEY_DOWN, "k", curses.KEY_UP):
            self.left.move(1 if key in ("j", curses.KEY_DOWN) else -1)
        elif key in ("g", "G"):
            self.left.edge(key == "G")
        elif key in ("\t", curses.KEY_BTAB):
            direction = 1 if key == "\t" else -1
            if self.left.key in self.docs:
                self.left.marks.symmetric_difference_update([self.left.key])
            for _ in self.left.visible:
                self.left.move(direction)
                if self.left.key in self.docs:
                    break
        elif key == "u":
            self.left.marks.clear()
        elif key in ("\x04", "\x15", "\x05", "\x19"):
            delta = max(1, self.height // 2) if key in ("\x04", "\x15") else 1
            self.preview_top += delta if key in ("\x04", "\x05") else -delta
        elif key == "X":
            self.hidden = not self.hidden
            self.left.marks.clear()
            self.rebuild()
        elif key == "c":
            self.picker.show_cancelled = not self.picker.show_cancelled
            self.rebuild()
        elif key == "r":
            self.reload(refresh=True)
            if self.source in {"github", "all"} and not self.worker:
                from . import doc_sources

                def refresh():
                    try:
                        self.refresh_result = doc_sources.refresh(self.picker.hub.root)
                    except Exception as exc:
                        self.refresh_result = f"Refresh failed: {exc}"

                self.worker = threading.Thread(target=refresh, daemon=True)
                self.worker.start()
                self.picker.notify("Refreshing GitHub; Confluence needs agent sync")
            elif self.source == "confluence":
                self.picker.notify("Confluence needs agent sync")
        elif key in ("P", "x"):
            values = self.favorites if key == "P" else self.hidden_keys
            before = set(values)
            for doc in self.targets():
                values.symmetric_difference_update([doc_key(doc)])
            try:
                self.save()
                if key == "x":
                    self.left.marks.clear()
            except OSError:
                values.clear()
                values.update(before)
                self.picker.notify("Could not save document preferences")
            self.rebuild()
        elif key in ("\r", curses.KEY_ENTER) and (old or "").startswith("month:"):
            month = old.removeprefix("month:")
            self.expanded.symmetric_difference_update([month])
            self.rebuild()
        elif key in ("\r", curses.KEY_ENTER, "l", "o", "A", "y", "n"):
            items = []
            for doc in self.targets():
                if key == "n":
                    if doc.get("plan"):
                        self.picker.open_note({"plan": doc["plan"]})
                    continue
                target_doc = doc.get("paired") or doc if key == "A" else doc
                target = (
                    target_doc.get("url")
                    if target_doc.get("kind") in {"artifact", "github", "confluence"}
                    else target_doc.get("path")
                )
                if key == "A" and target_doc.get("kind") != "artifact":
                    continue
                if target and key == "y":
                    items.append(
                        sv.DetailItem(
                            "url"
                            if target_doc.get("kind") in {"artifact", "github", "confluence"}
                            else "path",
                            target,
                            target,
                            (),
                        )
                    )
                elif target:
                    self.picker.open(target)
            if items:
                self.picker.copy(items)
        if self.left.key != old:
            self.preview_top = 0
        return None

    def preview(self) -> str:
        key = self.left.key or ""
        if key.startswith("month:"):
            month = key.removeprefix("month:")
            docs = self.buckets.get(month, [])
            try:
                label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
            except ValueError:
                label = month
            dates = sorted(d.get("date") for d in docs if d.get("date") and d.get("date") != "-")
            hint = "Enter: expand or collapse"
            if re.fullmatch(r"\d{4}-\d{2}", month):
                hint += "  ·  l: expand  j: expand and move"
            lines = [tint("heading", label), f"{len(docs)} documents  ·  {hint}"]
            if dates:
                lines.append(f"{short_date(dates[0])} – {short_date(dates[-1])}")

            def project(doc):
                plan = self.picker.view.plans.get(doc.get("plan"))
                names = sorted(getattr(plan, "projects", ()) or ())
                return clean(
                    doc.get("group")
                    or ("Multiple projects" if len(names) > 1 else next(iter(names), "Other"))
                )

            remote = all(d.get("kind") in {"github", "confluence"} for d in docs)
            projects = Counter((folder(d) or "Root") if remote else project(d) for d in docs)
            lines += ["", tint("heading", "Folders" if remote else "Projects")]
            if remote:
                synced = max((d.get("synced_at") or "" for d in docs), default="")
                if synced:
                    lines.append("Synced " + short_sync(synced))
            for name, count in projects.most_common(8):
                bar = "█" * max(1, round(8 * count / len(docs)))
                lines.append(f"  {name}  {bar} {count}")
            remaining = sum(count for _, count in projects.most_common()[8:])
            if remaining:
                lines.append(f"  Other {'folders' if remote else 'projects'}  {remaining}")
            formats = Counter(
                "Page + link" if d.get("paired") else d.get("kind", "Other").title() for d in docs
            )
            lines += [
                "",
                tint("heading", "Formats"),
                "  " + " · ".join(f"{name} {count}" for name, count in formats.items()),
            ]
            return "\n".join(lines)
        doc = self.docs.get(key)
        if not doc:
            return ""
        title = clean(doc.get("title")) or "Untitled"
        if doc.get("kind") in {"github", "confluence"}:
            return "\n".join(
                [
                    tint("heading", title),
                    clean(doc.get("kind")).title() + " · " + clean(doc.get("group")),
                    clean(doc.get("path")),
                    "Updated " + clean(doc.get("date")) if doc.get("date") else "",
                    "",
                    clean(doc.get("excerpt")),
                    "",
                    clean(doc.get("url")),
                    "Synced " + short_sync(doc.get("synced_at")),
                ]
            )
        target = doc.get("url") if doc.get("kind") == "artifact" else doc.get("path")
        artifact = doc.get("paired") or (doc if doc.get("kind") == "artifact" else None)
        kind = (
            "Page + link" if doc.get("paired") else "Page" if doc.get("kind") == "page" else "Link"
        )
        lines = [
            tint("heading", title),
            tint("muted", kind)
            + "  "
            + tint("key", "Enter")
            + " open  "
            + (tint("key", "A") + " artifact" if artifact and artifact is not doc else ""),
        ]
        excerpt = page_excerpt(doc)
        if excerpt:
            lines += [""] + excerpt
        lines += ["", tint("muted", "Enter: ") + clean(target)]
        if artifact and artifact is not doc:
            lines.append(tint("muted", "A: ") + clean(artifact.get("url")))
        metadata = sv.doc_preview(dict(doc, path=None, url=None), [], color=False)
        lines += ["", metadata]
        related = [d for k, d in self.docs.items() if k != key and d.get("plan") == doc.get("plan")]
        if related:
            lines += [tint("heading", "Other docs")] + [
                "  " + clean(d.get("title")) for d in related[:5]
            ]
        return "\n".join(lines)

    def draw_list(
        self, window: Any, width: int, colors: dict[str, int], selected: dict[str, int]
    ) -> None:
        rows = self.left.viewport(self.height, follow=True)
        last_date = None
        for index, row in enumerate(rows, self.left.top):
            y = 2 + index - self.left.top
            active = index == self.left.cursor and row.key is not None
            palette = selected if active else colors
            if active:
                window.addstr(y, 0, " " * width, selected.get("", curses.A_REVERSE))
            doc = self.docs.get(row.key)
            if doc:
                mark = "◆" if row.key in self.left.marks else "›" if active else " "
                star = "★" if row.key in self.favorites else " "
                kind = "+" if doc.get("paired") else "·" if doc.get("kind") == "page" else "↗"
                day = row.age if row.age != last_date or active else ""
                last_date = row.age
                prefix = f"{mark}{star} {day:>6} {kind} "
                available = max(0, width - len(prefix))
                title = (
                    row.text
                    if len(row.text) <= available
                    else row.text[: max(0, available - 1)] + "…"
                )
                text = tint("yellow", mark + star) + tint("muted", prefix[2:9])
                text += tint("kind", prefix[9:]) + title
                write_line(window, y, 0, width, text, colors=palette)
            else:
                last_date = None
                heading = row.text
                rule = " " + "─" * max(0, width - len(heading) - 1)
                write_line(
                    window,
                    y,
                    0,
                    width,
                    tint("heading", heading) + tint("muted", rule),
                    curses.A_BOLD,
                    palette,
                )

    def draw(
        self, window: Any, colors: dict[str, int], selected: dict[str, int], status: str
    ) -> None:
        height, width = window.getmaxyx()
        window.erase()
        accent = colors.get(sv.STYLES["heading"], curses.A_BOLD)
        if height < 9 or width < 24:
            write_line(window, 0, 0, width - 1, "Resize the popup or press q", accent)
            return
        split = min(104, width * 52 // 100)
        right_x = split + 2
        right_width = width - right_x - 1
        self.height = height - 4
        window.vline(1, split, curses.ACS_VLINE, height - 3)
        flags = []
        if self.hidden:
            flags.append("hidden")
        if self.left.marks:
            flags.append(f"{len(self.left.marks)} marked")
        if self.picker.show_cancelled:
            flags.append("cancelled")
        source = "GitHub" if self.source == "github" else self.source.title()
        header = f"Documents · {source} · {self.match_count}"
        if flags:
            header += "  ·  " + " · ".join(flags)
        write_line(window, 0, 0, split, header, accent)
        write_line(window, 0, right_x, right_width, "Preview", accent)
        write_line(window, 1, 0, split, "1 Agops  2 Confluence  3 GitHub  4 All", accent)
        self.draw_list(window, split - 1, colors, selected)
        if not self.left.visible:
            write_line(window, 2, 0, split - 1, "No matching docs", accent)
        preview = self.preview()
        if preview:
            lines = [
                styled_lines(part, right_width, colors)[0]
                for line in preview.splitlines()
                for part in wrap_preview(line, right_width)
            ]
            self.preview_top = min(max(0, self.preview_top), max(0, len(lines) - self.height))
            for y, line in enumerate(lines[self.preview_top : self.preview_top + self.height], 2):
                write_runs(window, y, right_x, line)
        message = (
            f"/{self.left.query} · {self.match_count} results"
            if self.searching or self.left.query
            else status
        )
        write_line(window, height - 2, 0, width - 1, message, accent)
        write_line(
            window,
            height - 1,
            0,
            width - 1,
            tint("key", "? ")
            + "Shortcuts  "
            + tint("key", "j/k ")
            + "move  "
            + tint("key", "Enter ")
            + "open  "
            + tint("key", "/ ")
            + "search  "
            + tint("key", "P ")
            + "favorite  "
            + tint("key", "Tab ")
            + "mark  "
            + tint("key", "x ")
            + "hide",
            accent,
            colors,
        )
