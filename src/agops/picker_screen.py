"""The persistent two-pane terminal screen for the session picker."""

from __future__ import annotations

import curses
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic
from typing import TypeVar

from .pull_requests import CACHE_SECONDS, Lookup, Mention, Result
from .session_view import (
    ANSI,
    FZF_MISSING,
    STYLES,
    DetailItem,
    Picker,
    PickerSnapshot,
    color_wanted,
    current_pane,
    detail_rows,
    fzf,
    pane_heading,
)

T = TypeVar("T")
ENTER = ("\r", curses.KEY_ENTER)
LOCAL_REFRESH_SECONDS = 2
ColorMap = dict[str, int]
Run = tuple[str, int, int]  # text, terminal attribute, display width


@dataclass(frozen=True)
class ScreenRow:
    key: str | None
    text: str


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
        self.pr_selection: tuple[str | None, str | None, tuple[str, ...]] | None = None
        self.pr_mentions: tuple[Mention, ...] = ()
        self.pr_due = monotonic()
        self.snapshot_due = monotonic() + LOCAL_REFRESH_SECONDS
        self.snapshot_pending = False
        self.snapshot_generation = 0
        self.snapshots: SimpleQueue[tuple[int, PickerSnapshot | None]] = SimpleQueue()
        self.folded_plans: set[str] = set()
        self.reload_rows(selected)

    @property
    def active(self) -> PaneList:
        return self.right if self.right_focused else self.left

    def filter_rows(self, pane: PaneList, selected: str | None) -> None:
        rows = pane.rows
        if pane.query:
            candidates = [
                f"{index}\t{row.text.replace(chr(9), ' ')}"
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

    def reload_rows(self, selected: str | None, *, refresh_prs: bool = False) -> None:
        self.entries = {row["pane"]: row for row in self.picker.rows if row}
        self.left.rows = []
        for line in self.picker.lines(color=True):
            key, text = line.split("\t", 1)
            self.left.rows.append(ScreenRow(key if key in self.entries else None, text))
        self.left.marks.intersection_update(self.entries)
        self.filter_rows(self.left, selected)
        self.load_details(keep=self.left.key == selected, refresh_prs=refresh_prs)

    def load_details(
        self, *, keep: bool = False, new_selection: bool = True, refresh_prs: bool = False
    ) -> None:
        selected = self.right.key if keep else None
        if not keep:
            self.right = PaneList()
            self.selected_top = 0
            self.pr_result = None
        previous_cursor = self.right.cursor
        refs = tuple(self.picker.view.pull_mentions.get(self.left.key, ()))
        entry = self.entries.get(self.left.key)
        if self.lookup is not None and new_selection:
            paths = self.picker.view.pull_paths.get(self.left.key, ())
            selection = (self.left.key, entry.get("session") if entry else None, paths)
            if selection != self.pr_selection:
                self.pr_result = None
            if selection != self.pr_selection or refs != self.pr_mentions or refresh_prs:
                self.lookup.select(paths, refs, refresh=refresh_prs)
                self.pr_selection, self.pr_mentions = selection, refs
                self.pr_due = monotonic() + CACHE_SECONDS
        self.items = {}
        self.right.rows = []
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
                nearby = [
                    *pane.visible[pane.cursor + 1 :], *reversed(pane.visible[: pane.cursor])
                ]
                fallback = next(
                    (
                        row.key for row in nearby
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

    def _read_snapshot(self, generation: int) -> None:
        snapshot = None
        try:
            snapshot = self.picker.read_snapshot()
        except (OSError, ValueError):
            # A local read can race with a hub update or a stopped tmux server.
            pass
        finally:
            self.snapshots.put((generation, snapshot))

    def poll_snapshot(self) -> bool:
        try:
            generation, snapshot = self.snapshots.get_nowait()
        except Empty:
            return False
        self.snapshot_pending = False
        if snapshot is None or generation != self.snapshot_generation:
            return False
        picker = self.picker
        changed = (
            snapshot.entries != picker.entries
            or snapshot.plans != picker.plan_rows
            or snapshot.jira != picker.jira
            or snapshot.view.pull_paths != picker.view.pull_paths
            or snapshot.view.pull_mentions != picker.view.pull_mentions
        )
        picker.apply_snapshot(snapshot)
        if changed:
            self.reload_rows(self.left.key)
        return changed

    def poll_updates(self) -> bool:
        redraw = self.poll_snapshot()
        now = monotonic()
        if not self.snapshot_pending and now >= self.snapshot_due:
            self.snapshot_pending = True
            self.snapshot_due = now + LOCAL_REFRESH_SECONDS
            worker = Thread(
                target=self._read_snapshot, args=(self.snapshot_generation,), daemon=True
            )
            worker.start()
        if self.lookup and not self.lookup.pending and now >= self.pr_due:
            self.load_details(keep=True, refresh_prs=True)
        return self.poll_prs() or redraw

    def refresh(self, mode: str = "background") -> None:
        self.snapshot_generation += 1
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
                entry = self.entries[self.left.key]
                for item in targets.values():
                    self.picker.open_item(entry, item)
                if any(item.kind == "pane" for item in items):
                    self.picker.jump(entry)
                    return True
            return False
        if key == "\x1b":
            return True
        if key == "d":
            return dialog(self.picker.docs) == "quit"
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
                self.picker.jump(entry)
                return True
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
        self.height = max(1, selected_y - 3)
        window.vline(0, split, curses.ACS_VLINE, body_bottom)
        write_line(window, 0, 0, split, "Sessions", accent if not self.right_focused else 0)
        write_line(window, 0, right_x, right_width, "Details", accent if self.right_focused else 0)
        for y, line in enumerate(self.heading[:2], 1):
            write_line(window, y, right_x, right_width, line, colors=colors)
        draw_rows(
            window,
            self.left,
            1,
            0,
            split - 1,
            body_bottom - 1,
            colors,
            selected,
            follow=True,
            focused=not self.right_focused,
        )
        draw_rows(
            window,
            self.right,
            3,
            right_x,
            right_width,
            self.height,
            colors,
            selected,
            follow=False,
            focused=self.right_focused,
        )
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
            "h back  j/k move  t tasks  ^D/^U page  [/] section  p PRs  "
            "enter open  y copy  / search  q quit"
            if self.right_focused
            else "l details  j/k move  J open link  L add link  / search  q quit"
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
        write_line(
            window, y + index - pane.top, x, width, f"{pointer}{mark} {row.text}", style, palette
        )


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
        while True:
            redraw = screen.poll_updates() or redraw
            if picker.status:
                status, picker.status = picker.status, None
            if redraw:
                try:
                    screen.draw(window, colors, selected, status)
                    window.refresh()
                except curses.error:
                    # A resize can invalidate the dimensions between getmaxyx and drawing.
                    window.clearok(True)
            window.timeout(100 if lookup.pending or screen.snapshot_pending else 250)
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
        if picker.rows:
            curses.wrapper(loop)
        else:
            picker.notify("No Claude Code or Codex panes and no open plans")
    except KeyboardInterrupt:
        pass
    finally:
        lookup.close()
        picker.cleanup()
    return 0
