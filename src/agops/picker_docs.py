"""Document browser for the persistent picker."""

from __future__ import annotations

import curses
import hashlib
import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from typing import Any

from . import session_view as sv
from . import sessions
from .picker_screen import PaneList, ScreenRow, draw_rows, styled_lines, write_line, write_runs


def clean(value: Any) -> str:
    return " ".join(re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value or "")).split())


def short_date(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return value


def doc_key(doc: dict[str, Any]) -> str:
    if doc.get("kind") == "page":
        return "page:" + str(doc.get("path") or doc.get("vault_path") or "")
    return "artifact:" + str(sv.artifact_id(doc.get("url") or ""))


class DocsScreen:
    def __init__(self, picker: Any) -> None:
        self.picker = picker
        self.left = PaneList()
        self.searching = False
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
            groups.setdefault((doc.get("plan"), doc.get("task"), doc.get("title")), []).append(doc)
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
        self.rebuild()

    def rebuild(self) -> None:
        previous = self.left.key
        docs = [
            d
            for k, d in self.docs.items()
            if (k in self.hidden_keys) == self.hidden
            and (self.picker.show_cancelled or not d.get("cancelled"))
        ]
        docs.sort(key=lambda d: d.get("at") or "", reverse=True)
        if self.left.query:
            candidates = [
                f"{i}\t"
                + " ".join(
                    str(d.get(k) or "")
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
                    )
                )
                + " "
                + str((d.get("paired") or {}).get("url") or "")
                for i, d in enumerate(docs)
            ]
            code, matches = sv.fzf(
                candidates,
                ["--delimiter", "\t", "--nth=2..", "--no-sort", f"--filter={self.left.query}"],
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
            elif day >= cutoff.isoformat():
                group = "Last 7 days"
            else:
                group = day[:7] if len(day) >= 7 else "Unknown date"
            buckets.setdefault(group, []).append(doc)
        self.buckets = buckets
        rows = []
        names = [name for name in ("Favorites", "Last 7 days") if name in buckets]
        names += sorted((name for name in buckets if name not in names), reverse=True)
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
                for doc in buckets[name]:
                    title = clean(doc.get("title")) or "Untitled"
                    star = "★ " if doc_key(doc) in self.favorites else ""
                    rows.append(
                        ScreenRow(doc_key(doc), f"{star}{title}", short_date(doc.get("date") or ""))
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
                    self.picker.open_note({"plan": doc["plan"]})
                    continue
                target_doc = doc.get("paired") or doc if key == "A" else doc
                target = (
                    target_doc.get("url")
                    if target_doc.get("kind") == "artifact"
                    else target_doc.get("path")
                )
                if key == "A" and target_doc.get("kind") != "artifact":
                    continue
                if target and key == "y":
                    items.append(
                        sv.DetailItem(
                            "url" if target_doc.get("kind") == "artifact" else "path",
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
            titles = "\n".join("  " + clean(doc.get("title")) for doc in docs[:5])
            return f"{label} · {len(docs)} documents\nEnter: expand or collapse\n\n{titles}"
        doc = self.docs.get(key)
        if not doc:
            return ""
        title = clean(doc.get("title")) or "Untitled"
        target = doc.get("url") if doc.get("kind") == "artifact" else doc.get("path")
        links = ["Enter: " + clean(target)]
        artifact = doc.get("paired") or (doc if doc.get("kind") == "artifact" else None)
        if artifact and artifact is not doc:
            links.append("A: " + clean(artifact.get("url")))
        metadata = sv.doc_preview(dict(doc, path=None, url=None), [], color=False)
        related = [d for k, d in self.docs.items() if k != key and d.get("plan") == doc.get("plan")]
        if related:
            metadata += "\nOther docs\n" + "\n".join(
                "  " + clean(d.get("title")) for d in related[:5]
            )
        return title + "\n" + "\n".join(links) + "\n\n" + metadata

    def draw(
        self, window: Any, colors: dict[str, int], selected: dict[str, int], status: str
    ) -> None:
        height, width = window.getmaxyx()
        window.erase()
        accent = colors.get(sv.STYLES["heading"], curses.A_BOLD)
        if height < 9 or width < 24:
            write_line(window, 0, 0, width - 1, "Resize the popup or press q", accent)
            return
        split = width * 52 // 100
        right_x = split + 2
        right_width = width - right_x - 1
        self.height = height - 4
        window.vline(1, split, curses.ACS_VLINE, height - 3)
        cancelled = "on" if self.picker.show_cancelled else "off"
        write_line(
            window,
            0,
            0,
            width - 1,
            f"Documents{' · Hidden' if self.hidden else ''} · {self.match_count} · "
            f"{len(self.left.marks)} marked · cancelled {cancelled}",
            accent,
        )
        write_line(window, 1, 0, split, "Documents", accent)
        write_line(window, 1, right_x, right_width, "Preview", accent)
        draw_rows(
            window,
            self.left,
            2,
            0,
            split - 1,
            self.height,
            colors,
            selected,
            follow=True,
            focused=True,
        )
        if not self.left.visible:
            write_line(window, 2, 0, split - 1, "No matching docs", accent)
        preview = self.preview()
        if preview:
            lines = [
                part
                for line in preview.splitlines()
                for part in styled_lines(line, right_width, colors, wrap=True)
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
            "? Shortcuts  j/k move  enter open  P favorite  x hide  X hidden  / search",
            accent,
        )
