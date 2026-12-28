"""The persistent two-pane terminal screen for the session picker."""

from __future__ import annotations

import copy
import curses
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from queue import Empty, SimpleQueue
from typing import TypeVar

from . import picker_data
from . import session_view as sv
from .pull_requests import Lookup, Result
from .session_view import (
    ANSI,
    FZF_MISSING,
    STYLES,
    DetailItem,
    Picker,
    color_wanted,
    current_pane,
    detail_rows,
    fzf,
    pane_heading,
)

T = TypeVar("T")
ENTER = ("\r", curses.KEY_ENTER)
ColorMap = dict[str, int]
Run = tuple[str, int, int]  # text, terminal attribute, display width


def tint(style: str, text: str) -> str:
    return f"\x1b[{STYLES[style]}m{text}\x1b[0m"


def identity(entry: dict | None) -> tuple:
    return tuple((entry or {}).get(key) for key in ("pane", "session", "cwd"))


@dataclass(frozen=True)
class ScreenRow:
    key: str | None
    text: str
    age: str = ""


@dataclass
class PaneList:
    rows: list[ScreenRow] = field(default_factory=list)
    visible: list[ScreenRow] = field(default_factory=list)
    cursor: int = 0
    top: int = 0
    query: str = ""
    marks: set[str] = field(default_factory=set)

    @property
    def key(self) -> str | None:
        return self.visible[self.cursor].key if self.visible else None

    def show(self, rows: list[ScreenRow], selected: str | None) -> None:
        self.visible = rows
        self.cursor = next(
            (index for index, row in enumerate(rows) if row.key and row.key == selected),
            min(self.cursor, max(0, len(rows) - 1)),
        )
        if rows and rows[self.cursor].key is None:
            self.move(1)

    def move(self, count: int) -> None:
        choices = [index for index, row in enumerate(self.visible) if row.key is not None]
        if choices:
            try:
                current = choices.index(self.cursor)
            except ValueError:
                current = -1 if count > 0 else 0
            self.cursor = choices[(current + count) % len(choices)]

    def edge(self, last: bool) -> None:
        indices = range(len(self.visible) - 1, -1, -1) if last else range(len(self.visible))
        self.cursor = next((index for index in indices if self.visible[index].key), 0)

    def page(self, distance: int) -> None:
        choices = [index for index, row in enumerate(self.visible) if row.key is not None]
        if not choices:
            return
        target = self.cursor + distance
        if distance > 0:
            self.cursor = next((index for index in choices if index >= target), choices[-1])
        else:
            self.cursor = next(
                (index for index in reversed(choices) if index <= target), choices[0]
            )

    def mark(self, direction: int) -> None:
        if self.key:
            self.marks.symmetric_difference_update([self.key])
            self.move(direction)

    def targets(self) -> list[str]:
        marked = [row.key for row in self.visible if row.key and row.key in self.marks]
        return marked or ([self.key] if self.key else [])

    def viewport(self, height: int, *, follow: bool) -> list[ScreenRow]:
        if follow:
            self.top = min(self.cursor, max(self.top, self.cursor - height + 1))
        self.top = min(max(self.top, 0), max(0, len(self.visible) - height))
        return self.visible[self.top : self.top + height]


class PickerScreen:
    def __init__(self, picker: Picker, selected: str | None, lookup: Lookup | None = None) -> None:
        self.picker = picker
        self.left = PaneList()
        self.right = PaneList()
        self.right_focused = False
        self.searching = False
        self.selected_top = 0
        self.height = 1
        self.entries = {}
        self.items: dict[str, DetailItem] = {}
        self.heading: list[str] = []
        self.lookup = lookup
        self.pr_result: Result | None = None
        self.folded_plans: set[str] = set()
        self.expanded_done: set[str] = set()
        self.group = "status"
        self.attention = False
        self.parked = False
        self.unparked_selection = None
        self.saved_view = None
        self.help = None
        self.docs_screen = None
        self.pins = picker_data.load_pins()
        self.counts: Counter[str] = Counter()
        self.reload_rows(selected)

    @property
    def active(self) -> PaneList:
        return self.right if self.right_focused else self.left

    def filter_rows(self, pane: PaneList, selected: str | None) -> None:
        rows = pane.rows
        if pane.query:
            candidates = [
                f"{index}\t{row.text.replace(chr(9), ' ')} "
                + " ".join(
                    str(self.entries.get(row.key, {}).get(k) or "")
                    for k in (
                        "target",
                        "label",
                        "agent_status",
                        "bucket",
                        "plan_title",
                        "plan",
                        "project",
                        "task",
                    )
                )
                for index, row in enumerate(rows)
                if row.key
            ]
            code, matches = fzf(
                candidates,
                ["--ansi", "--delimiter", "\t", "--nth=2..", "--no-sort", f"--filter={pane.query}"],
                self.picker.fzf_runner,
            )
            if code == FZF_MISSING:
                raise ValueError("fzf is not installed")
            indices = [line.split("\t", 1)[0] for line in matches]
            rows = [rows[int(i)] for i in indices if i.isdecimal() and int(i) < len(rows)]
        pane.show(rows, selected)

    def reload_rows(
        self, selected: str | None, *, refresh_prs: bool = False, idle: bool = False
    ) -> None:
        previous_identity = identity(self.entries.get(self.left.key))
        data = picker_data.rows(self.picker)
        if self.parked:
            data = [
                sv.plan_entry(info)
                for info in self.picker.view.plans.values()
                if info.status == "parked"
            ]
            for row in data:
                state = self.picker.view.states.get(row["plan"])
                row.update(
                    bucket="Parked",
                    summary=row["name"],
                    updated=row["last_activity"],
                    park_reason=getattr(state, "park_reason", None),
                )
        self.entries = {row["pane"]: row for row in data}
        self.counts = Counter(row.get("bucket", "Other") for row in data)
        entries = [row for row in data if not self.attention or row.get("bucket") == "Needs you"]

        def group_name(row: dict) -> str:
            if picker_data.pin_key(row) in self.pins:
                return "Pinned"
            if self.group == "status":
                return row.get("bucket", "Other")
            if self.group == "project":
                return row.get("project") or "Other"
            return "All" if self.pins else ""

        order = {
            name: index
            for index, name in enumerate(
                ("Pinned", "Needs you", "Working", "Idle", "Plans", "Review idle", "Other")
            )
        }
        if self.group != "default":

            def sort_key(row):
                moment = sv.local_time(row.get("updated"))
                return (
                    order.get(group_name(row), 6),
                    group_name(row),
                    -moment.timestamp() if moment else float("inf"),
                )

            entries.sort(key=sort_key)
        else:
            entries.sort(key=lambda row: group_name(row) != "Pinned")
        self.left.rows = []
        last_group = None
        for row in entries:
            group = group_name(row)
            if (
                group != last_group
                and group
                and not (
                    group == "Other"
                    and len(self.counts) == 1
                    and self.group == "status"
                    and not any(picker_data.pin_key(item) in self.pins for item in entries)
                )
            ):
                self.left.rows.append(
                    ScreenRow(
                        None,
                        tint(
                            {"Needs you": "yellow", "Working": "task", "Idle": "blue"}.get(
                                group, "heading"
                            ),
                            f"{group} {sum(group_name(item) == group for item in entries)}",
                        ),
                    )
                )
            last_group = group
            bucket = row.get("bucket", "Other")
            glyph = {"Needs you": "!", "Working": "●", "Idle": "○"}.get(bucket, "·")
            agent = row.get("agent") or row.get("kind") or "pane"
            title = row.get("summary") or row.get("target") or row["pane"]
            age = ""
            if row.get("updated"):
                try:
                    then = datetime.fromisoformat(row["updated"].replace("Z", "+00:00"))
                    if then.tzinfo is None:
                        then = then.replace(tzinfo=UTC)
                    minutes = max(0, int((datetime.now(UTC) - then).total_seconds() // 60))
                    age = (
                        "now"
                        if not minutes
                        else f"{minutes}m"
                        if minutes < 60
                        else f"{minutes // 60}h"
                    )
                except (ValueError, TypeError):
                    pass
            color = {"Needs you": "yellow", "Working": "task", "Idle": "blue"}.get(bucket, "muted")
            if row["pane"].startswith("blocker-"):
                color = "red"
            agent_style = agent if agent in ("codex", "claude") else "plan"
            text = f"{tint(color, glyph)} {tint(agent_style, f'{agent:<7}')} {title}"
            self.left.rows.append(ScreenRow(row["pane"], text, age))
        self.left.marks.intersection_update(self.entries)
        self.filter_rows(self.left, selected)
        changed = previous_identity != identity(self.entries.get(self.left.key))
        if idle and changed and self.lookup is not None:
            self.lookup.select((), ())
        self.load_details(
            keep=self.left.key == selected and not changed,
            refresh_prs=refresh_prs,
            new_selection=not idle,
        )

    def load_details(
        self, *, keep: bool = False, new_selection: bool = True, refresh_prs: bool = False
    ) -> None:
        selected = self.right.key if keep else None
        if not keep:
            self.right = PaneList()
            self.selected_top = 0
            self.pr_result = None
        previous_cursor = self.right.cursor
        refs = self.picker.view.pull_mentions.get(self.left.key, ())
        if self.lookup is not None and new_selection:
            paths = self.picker.view.pull_paths.get(self.left.key, ())
            self.lookup.select(paths, refs, refresh=refresh_prs)
        self.items = {}
        self.right.rows = []
        entry = self.entries.get(self.left.key)
        self.heading = pane_heading(entry, color=True) if entry else []
        if entry:
            occurrences: Counter[tuple[str, str, str]] = Counter()
            site = self.picker.jira_settings["site"]
            rows = detail_rows(
                entry,
                self.picker.jira,
                color=True,
                site=site,
                pr_mentions=refs,
                pr_result=self.pr_result,
                tasks_folded=entry.get("plan") in self.folded_plans,
                done_expanded=entry.get("plan") in self.expanded_done,
            )
            for text, item in rows:
                key = None
                if item:
                    identity = (item.kind, item.target, item.copy)
                    occurrences[identity] += 1
                    key = repr((identity, occurrences[identity]))
                    self.items[key] = item
                self.right.rows.append(ScreenRow(key, text))
        self.right.marks.intersection_update(self.items)
        self.filter_rows(self.right, selected)
        if selected and self.right.key == selected:
            self.right.top = max(0, self.right.top + self.right.cursor - previous_cursor)

    def toggle_tasks(self) -> None:
        entry = self.entries.get(self.left.key)
        if not entry or not entry.get("tasks") or not (plan := entry.get("plan")):
            return
        pane = self.right
        selection = self.items.get(pane.key)
        fallback = None
        if plan in self.folded_plans:
            self.folded_plans.remove(plan)
        else:
            self.folded_plans.add(plan)
            if selection and selection.section == "tasks":
                nearby = [*pane.visible[pane.cursor + 1 :], *reversed(pane.visible[: pane.cursor])]
                fallback = next(
                    (
                        row.key
                        for row in nearby
                        if row.key and self.items[row.key].section != "tasks"
                    ),
                    None,
                )
        self.load_details(keep=True, new_selection=False)
        if fallback:
            pane.show(pane.visible, fallback)

    def jump_details(self, key: str) -> None:
        starts: dict[str, int] = {}
        for index, row in enumerate(self.right.visible):
            if row.key:
                starts.setdefault(self.items[row.key].section, index)
        if key == "p":
            if "pulls" in starts:
                self.right.cursor = starts["pulls"]
            else:
                self.picker.notify("No visible pull requests")
        elif current := self.items.get(self.right.key):
            sections = list(starts)
            target = sections.index(current.section) + (1 if key == "]" else -1)
            if 0 <= target < len(sections):
                self.right.cursor = starts[sections[target]]

    def poll_prs(self) -> bool:
        if self.lookup is None or (result := self.lookup.poll()) is None:
            return False
        if result == self.pr_result:
            return False
        self.pr_result = result
        self.load_details(keep=True, new_selection=False)
        return True

    def refresh(self, mode: str = "background") -> None:
        self.picker.load(mode, previews=False)
        self.left.marks.clear()
        self.right.marks.clear()
        self.reload_rows(self.left.key, refresh_prs=mode == "now")

    def navigation(self, key: str | int) -> bool:
        """Handle keys shared by both panes, including typing into a search."""
        pane = self.active
        previous = pane.key
        if key in (curses.KEY_DOWN, curses.KEY_UP, "\n", "\x0b"):
            pane.move(1 if key in (curses.KEY_DOWN, "\n") else -1)
        elif self.searching:
            if key == "\x1b" or key in ENTER:
                self.searching = False
            elif key in ("\b", "\x7f", curses.KEY_BACKSPACE, "\x15"):
                pane.query = "" if key == "\x15" else pane.query[:-1]
                self.filter_rows(pane, previous)
            elif isinstance(key, str) and key.isprintable():
                pane.query += key
                self.filter_rows(pane, previous)
        elif key in ("/", "i"):
            self.searching = True
        elif key in ("j", "k"):
            pane.move(1 if key == "j" else -1)
        elif key in ("g", "G"):
            pane.edge(last=key == "G")
        elif key in ("\t", curses.KEY_BTAB):
            pane.mark(1 if key == "\t" else -1)
        elif key == "\x1b" and pane.query:
            pane.query = ""
            self.filter_rows(pane, previous)
        elif self.right_focused and key == "T":
            entry = self.entries.get(self.left.key) or {}
            if plan := entry.get("plan"):
                self.expanded_done.symmetric_difference_update([plan])
                self.load_details(keep=True, new_selection=False)
        elif self.right_focused and key == "t":
            self.toggle_tasks()
        elif self.right_focused and key in ("[", "]", "p"):
            self.jump_details(key)
        elif key in ("\x04", "\x15", "\x05", "\x19"):
            direction = 1 if key in ("\x04", "\x05") else -1
            half = key in ("\x04", "\x15")
            if not self.right_focused:
                self.right.top += direction * (max(1, self.height // 2) if half else 1)
            elif half:
                pane.page(direction * max(1, self.height // 2))
            else:
                self.selected_top += direction
        else:
            return False
        if pane.key != previous:
            if pane is self.left:
                self.load_details()
            else:
                self.selected_top = 0
        return True

    def action(self, key: str | int, dialog: Callable[..., T]) -> bool:
        """Return True when the popup should close."""
        if self.help is not None:
            if self.help.action(key):
                self.help = None
            return False
        searching = self.docs_screen.searching if self.docs_screen else self.searching
        if key == curses.KEY_F1 or (key == "?" and not searching):
            from .picker_help import HelpScreen

            section = (
                "Documents"
                if self.docs_screen
                else ("Details" if self.right_focused else "Parked" if self.parked else "Sessions")
            )
            self.help = HelpScreen(section)
            return False
        if self.docs_screen is not None:
            result = self.docs_screen.action(key)
            if result == "back":
                self.docs_screen = None
            return result == "quit"
        if (
            not self.searching
            and key == "\x1b"
            and self.attention
            and not self.right_focused
            and not self.active.query
        ):
            key = "a"
            self.right_focused = False
        if not self.searching and not self.right_focused and key == "S":
            if not self.parked:
                self.unparked_selection = self.left.key
            self.parked = not self.parked
            self.attention = False
            self.left.query = ""
            self.left.marks.clear()
            self.reload_rows(None if self.parked else self.unparked_selection)
            return False
        if not self.searching and not self.right_focused and key == "a":
            if not self.attention:
                self.saved_view = (
                    copy.deepcopy(self.left),
                    copy.deepcopy(self.right),
                    self.selected_top,
                    self.pr_result,
                )
                self.attention = True
                self.left.query = ""
                self.reload_rows(self.left.key)
            else:
                self.attention = False
                if self.saved_view is not None:
                    self.left, self.right, self.selected_top, self.pr_result = self.saved_view
                self.reload_rows(self.left.key)
            return False
        if not self.searching and not self.right_focused and key == "\x07":
            modes = ("status", "project", "default")
            self.group = modes[(modes.index(self.group) + 1) % len(modes)]
            self.reload_rows(self.left.key)
            return False
        if not self.searching and not self.right_focused and key == "P":
            entry = self.entries.get(self.left.key)
            pin = picker_data.pin_key(entry) if entry else None
            if pin:
                old = set(self.pins)
                self.pins.symmetric_difference_update([pin])
                try:
                    picker_data.save_pins(self.pins)
                except OSError:
                    self.pins = old
                    self.picker.notify("Could not save pins")
                self.reload_rows(self.left.key)
            else:
                self.picker.notify("Cannot pin a pane without a stable ID")
            return False
        if self.navigation(key):
            return False
        if key in ("q", "\x03"):
            return True
        if self.right_focused:
            if key in ("h", "\x1b"):
                self.right_focused = False
            elif key == "y" or key == "o" or key in ENTER:
                items = [self.items[item] for item in self.right.targets()]
                if key == "y":
                    self.picker.copy(items)
                    return False
                targets = {(item.kind, item.target): item for item in items if item.kind != "pane"}
                entry = self.entries.get(self.left.key)
                if entry is None:
                    return False
                for item in targets.values():
                    self.picker.open_item(entry, item)
                if any(item.kind == "pane" for item in items):
                    return self.picker.jump(entry)
            return False
        if key == "\x1b":
            return True
        if key == "d":
            from .picker_docs import DocsScreen

            self.docs_screen = DocsScreen(self.picker)
            return False
        if key == "r":
            self.picker.notify("Refreshing Jira and pull requests…")
            self.picker._docs = None
            self.refresh("now")
            return False
        entry = self.entries.get(self.left.key)
        if entry is None:
            return False
        if key in ("l", "o"):
            self.right_focused = True
        elif key in ENTER:
            if entry.get("kind") == "plan":
                self.picker.open_note(entry)
            else:
                return self.picker.jump(entry)
        elif key == "J":
            if entry.get("urls") or not entry.get("jira"):
                self.picker.open_link(entry)
            else:
                dialog(self.picker.open_link, entry)
        elif key == "n":
            self.picker.open_note(entry)
        elif key == "L":
            if entry.get("kind") == "plan":
                self.picker.notify("A link needs a pane: select a pane row")
            elif dialog(self.picker.relink, entry):
                self.refresh()
        elif key == "s":
            chosen = [self.entries[item] for item in self.left.targets()]
            action = self.picker.resume if self.parked else self.picker.park
            if dialog(action, chosen):
                self.left.marks.clear()
                self.refresh()
        elif key == "D":
            chosen = [self.entries[item] for item in self.left.targets()]
            if dialog(self.picker.cancel, chosen):
                self.left.marks.clear()
                self.picker._docs = None
                self.refresh()
        return False

    def draw(
        self, window: curses.window, colors: ColorMap, selected: ColorMap, status: str
    ) -> None:
        if self.help is not None:
            self.help.draw(window, colors, selected, status)
            return
        if self.docs_screen is not None:
            self.docs_screen.draw(window, colors, selected, status)
            return
        height, width = window.getmaxyx()
        accent = colors.get(STYLES["heading"], curses.A_BOLD)
        window.erase()
        if height < 9 or width < 24:
            write_line(window, 0, 0, width - 1, "Resize the popup or press q", accent)
            return
        split = width * 2 // 5
        right_x = split + 2
        right_width = width - right_x - 1
        body_bottom = height - 2
        selected_height = min(5, max(1, (height - 7) // 3))
        selected_y = body_bottom - selected_height - 1
        self.height = max(1, selected_y - 4)
        window.vline(1, split, curses.ACS_VLINE, body_bottom - 1)
        labels = [f"{'[All]' if not self.attention else 'All'} {sum(self.counts.values())}"]
        groups = (
            (("Parked", "muted"),)
            if self.parked
            else (
                ("Needs you", "yellow"),
                ("Working", "task"),
                ("Idle", "blue"),
                ("Plans", "muted"),
                ("Review idle", "muted"),
                ("Other", "muted"),
            )
        )
        for name, color in groups:
            if name in {"Other", "Review idle"} and not self.counts[name]:
                continue
            label = f"[{name}]" if name == "Needs you" and self.attention else name
            labels.append(tint(color, f"{label} {self.counts[name]}"))
        write_line(window, 0, 0, width - 1, "  ".join(labels), colors=colors)
        write_line(window, 1, 0, split, "Sessions", accent if not self.right_focused else 0)
        write_line(window, 1, right_x, right_width, "Details", accent if self.right_focused else 0)
        for y, line in enumerate(self.heading[:2], 2):
            write_line(window, y, right_x, right_width, line, colors=colors)
        draw_rows(
            window,
            self.left,
            2,
            0,
            split - 1,
            body_bottom - 2,
            colors,
            selected,
            follow=True,
            focused=not self.right_focused,
        )
        draw_rows(
            window,
            self.right,
            4,
            right_x,
            right_width,
            self.height,
            colors,
            selected,
            follow=False,
            focused=self.right_focused,
        )
        if not self.left.visible:
            write_line(window, 2, 0, split - 1, "No matching sessions", accent)
        item = self.items.get(self.right.key)
        if item:
            write_line(window, selected_y, right_x, right_width, "Selected", accent)
            full = [
                part
                for text in item.full
                for part in styled_lines(text, right_width, colors, wrap=True)
            ]
            self.selected_top = min(max(self.selected_top, 0), max(0, len(full) - selected_height))
            for y, line in enumerate(
                full[self.selected_top : self.selected_top + selected_height], selected_y + 1
            ):
                write_runs(window, y, right_x, line)
        message = status
        if self.searching or (self.active.query and not status):
            label = "Details" if self.right_focused else "Sessions"
            message = f"{label} /{self.active.query}"
        if message:
            write_line(window, height - 2, 0, width - 1, message, accent)
        hints = (
            "? Shortcuts  h back  j/k move  t tasks  ^D/^U page  [/] section  p PRs  "
            "enter open  y copy  / search  q quit"
            if self.right_focused
            else "? Shortcuts  d Docs  a filter  ^G group  P pin  j/k move  l details  / search"
        )
        write_line(window, height - 1, 0, width - 1, hints, accent)


def styled_lines(
    text: str, width: int, colors: ColorMap, *, style: int = 0, wrap: bool = False
) -> list[list[Run]]:
    """Translate the existing preview styles and fit their text to terminal cells."""
    lines: list[list[Run]] = [[]]
    offset = column = 0
    base = colors.get("", 0) | style
    attr = base
    spans = [(match.start(), match.end(), match[0][2:-1]) for match in ANSI.finditer(text)]
    spans.append((len(text), len(text), ""))
    for start, end, sgr in spans:
        chars = []
        used = 0
        for char in text[offset:start]:
            if unicodedata.category(char).startswith("C"):
                char = " "
            wide = unicodedata.east_asian_width(char) in "WF"
            cells = 0 if unicodedata.combining(char) else 1 + wide
            if column + cells > width:
                if chars:
                    lines[-1].append(("".join(chars), attr, used))
                    chars, used = [], 0
                if not wrap:
                    return lines
                lines.append([])
                column = 0
            chars.append(char)
            used += cells
            column += cells
        if chars:
            lines[-1].append(("".join(chars), attr, used))
        attr = colors.get(sgr, base) | style
        offset = end
    return lines


def write_runs(window: curses.window, y: int, x: int, runs: list[Run]) -> None:
    for text, attr, width in runs:
        window.addstr(y, x, text, attr)
        x += width


def write_line(
    window: curses.window,
    y: int,
    x: int,
    width: int,
    text: str,
    style: int = 0,
    colors: ColorMap | None = None,
) -> None:
    if width > 0:
        write_runs(window, y, x, styled_lines(text, width, colors or {}, style=style)[0])


def draw_rows(
    window: curses.window,
    pane: PaneList,
    y: int,
    x: int,
    width: int,
    height: int,
    colors: ColorMap,
    active_colors: ColorMap,
    *,
    follow: bool,
    focused: bool,
) -> None:
    for index, row in enumerate(pane.viewport(height, follow=follow), pane.top):
        selected = row.key is not None and index == pane.cursor
        mark = "*" if row.key in pane.marks else " "
        pointer = "›" if selected and focused else "•" if selected else " "
        palette = active_colors if selected and focused else colors
        style = curses.A_BOLD if selected else 0
        text = f"{pointer}{mark} {row.text}"
        if row.age and width > len(row.age) + 4:
            available = width - len(row.age) - 1
            runs = styled_lines(text, available, palette, style=style)[0]
            write_runs(window, y + index - pane.top, x, runs)
            write_line(
                window,
                y + index - pane.top,
                x + width - len(row.age),
                len(row.age),
                row.age,
                style,
                palette,
            )
        else:
            write_line(window, y + index - pane.top, x, width, text, style, palette)


def xterm_color(red: int, green: int, blue: int) -> int:
    levels = (0, 95, 135, 175, 215, 255)
    cube = tuple(
        min(range(6), key=lambda i: abs(levels[i] - value)) for value in (red, green, blue)
    )
    gray = min(range(24), key=lambda i: sum((8 + 10 * i - v) ** 2 for v in (red, green, blue)))
    gray_error = sum((8 + 10 * gray - value) ** 2 for value in (red, green, blue))
    cube_error = sum(
        (levels[i] - value) ** 2 for i, value in zip(cube, (red, green, blue), strict=True)
    )
    return 232 + gray if gray_error < cube_error else 16 + 36 * cube[0] + 6 * cube[1] + cube[2]


def terminal_colors() -> tuple[ColorMap, ColorMap]:
    reverse = {"": curses.A_REVERSE}
    if not color_wanted() or not curses.has_colors():
        return {}, reverse
    try:
        curses.use_default_colors()
    except curses.error:
        return {}, reverse

    basic = {
        "heading": curses.COLOR_MAGENTA,
        "plan": curses.COLOR_MAGENTA,
        "task": curses.COLOR_CYAN,
        "kind": curses.COLOR_CYAN,
        "claude": curses.COLOR_YELLOW,
        "codex": curses.COLOR_GREEN,
        "green": curses.COLOR_GREEN,
        "yellow": curses.COLOR_YELLOW,
        "key": curses.COLOR_BLUE,
        "blue": curses.COLOR_BLUE,
        "red": curses.COLOR_RED,
    }
    extended = curses.COLORS >= 256
    pairs: dict[tuple[int, int], int] = {}

    def attribute(foreground: int, background: int) -> int:
        key = foreground, background
        if key not in pairs:
            index = len(pairs) + 1
            curses.init_pair(index, foreground, background)
            pairs[key] = curses.color_pair(index)
        return pairs[key]

    colors: ColorMap = {}
    selected_bg = xterm_color(69, 71, 90)
    try:
        selected = {"": attribute(-1, selected_bg)} if extended else reverse
        for name, sgr in STYLES.items():
            effects, _, rgb = sgr.partition("38;2;")
            style = curses.A_BOLD if "1" in effects.split(";") else 0
            if "4" in effects.split(";"):
                style |= curses.A_UNDERLINE
            red, green, blue = (int(value) for value in rgb.split(";"))
            foreground = xterm_color(red, green, blue) if extended else basic.get(name, -1)
            colors[sgr] = attribute(foreground, -1) | style
            if extended:
                selected[sgr] = attribute(foreground, selected_bg) | style
    except curses.error:
        return colors, reverse
    return colors, selected


class LocalPoller:
    """Run one isolated local refresh at a time."""

    def __init__(self) -> None:
        self.results = SimpleQueue()
        self.running = False

    def start(self, picker: Picker) -> None:
        if self.running:
            return
        self.running = True
        original_view = picker.view
        snapshot = copy.copy(picker)
        snapshot.entries = [dict(entry) for entry in picker.entries]
        snapshot.plan_rows = [dict(entry) for entry in picker.plan_rows]
        snapshot.action_rows = [dict(entry) for entry in picker.action_rows]
        by_id = {entry["pane"]: entry for entry in [*snapshot.entries, *snapshot.plan_rows]}
        snapshot.rows = [by_id[row["pane"]] if row else None for row in picker.rows]
        snapshot.panes = dict(picker.panes)

        def work() -> None:
            changed = False
            try:
                changed = picker_data.poll_local(snapshot)
            except (OSError, ValueError):
                pass
            finally:
                self.results.put((original_view, snapshot, changed))

        threading.Thread(target=work, daemon=True).start()

    def apply(self, picker: Picker) -> bool:
        try:
            original_view, snapshot, changed = self.results.get_nowait()
        except Empty:
            return False
        self.running = False
        if picker.view is not original_view or not changed:
            return False
        # A local edit after the worker read must not be overwritten by its result.
        current = picker_data._signature(picker, list(picker.panes.values()))
        if current[1:] != snapshot._local_signature[1:]:
            return False
        for key in (
            "view",
            "panes",
            "entries",
            "plan_rows",
            "action_rows",
            "rows",
            "attention",
            "_local_signature",
        ):
            setattr(picker, key, getattr(snapshot, key))
        return True


def run_screen(picker: Picker) -> int:
    lookup = Lookup()

    def loop(window: curses.window) -> None:
        curses.nonl()
        with suppress(curses.error):
            curses.curs_set(0)
        colors, selected = terminal_colors()
        screen = PickerScreen(picker, current_pane(picker.runner, picker.pane_query), lookup)

        def dialog(action: Callable[..., T], *args: object) -> T:
            curses.def_prog_mode()
            curses.endwin()
            try:
                return action(*args)
            finally:
                curses.reset_prog_mode()
                window.clearok(True)

        status = ""
        redraw = True
        deadline = time.monotonic() + 2
        minute = int(time.time()) // 60
        poller = LocalPoller()
        while True:
            if time.monotonic() >= deadline:
                deadline = time.monotonic() + 2
                poller.start(picker)
                if int(time.time()) // 60 != minute:
                    minute = int(time.time()) // 60
                    screen.reload_rows(screen.left.key, idle=True)
                    redraw = True
            if poller.apply(picker):
                screen.reload_rows(screen.left.key, idle=True)
                redraw = True
            redraw = screen.poll_prs() or redraw
            if (
                screen.docs_screen
                and hasattr(screen.docs_screen, "poll")
                and screen.docs_screen.poll()
            ):
                redraw = True
            if picker.status:
                status, picker.status = picker.status, None
            if redraw:
                try:
                    screen.draw(window, colors, selected, status)
                    window.refresh()
                except curses.error:
                    # A resize can invalidate the dimensions between getmaxyx and drawing.
                    window.clearok(True)
            window.timeout(
                min(
                    100 if lookup.pending or poller.running else 2000,
                    max(1, int((deadline - time.monotonic()) * 1000)),
                )
            )
            try:
                key = window.get_wch()
            except curses.error:
                redraw = False
                continue
            redraw = True
            if key == curses.KEY_RESIZE:
                continue
            status = ""
            # Keep the cursor visible after navigation in the right pane. A focus
            # switch alone does not scroll either pane.
            previous = screen.right.key
            if screen.action(key, dialog):
                return
            if screen.right_focused and screen.right.key != previous:
                screen.right.viewport(screen.height, follow=True)

    try:
        curses.setupterm()
    except curses.error:
        return picker.run_fzf()

    try:
        picker.load(previews=False)
        curses.wrapper(loop)
    except KeyboardInterrupt:
        pass
    finally:
        lookup.close()
        picker.cleanup()
    return 0
