"""Scrollable keyboard map for the curses picker."""

import curses
import textwrap

SECTIONS = {
    "Sessions": [
        ("j/k, arrows", "Move between rows."),
        ("g/G", "Jump to first or last row."),
        ("Tab / Shift-Tab", "Mark or unmark a row and move."),
        ("Enter", "Jump to a pane or open a plan note."),
        ("l / o", "Focus Details."),
        ("a", "Toggle Needs you."),
        ("Ctrl-G", "Cycle grouping."),
        ("P", "Pin or unpin."),
        ("d", "Open Documents."),
        ("S", "Show Parked plans."),
        ("s", "Park selected plans."),
        ("D", "Cancel selected plans after confirmation."),
        ("J", "Open link."),
        ("n", "Open plan note."),
        ("L", "Link a pane."),
        ("r", "Refresh Jira and pull requests."),
        ("/ / i", "Start search."),
        ("Esc", "Stop or clear search, go back, or close."),
        ("q", "Quit."),
        ("Ctrl-D/U", "Scroll Details by half a page."),
        ("Ctrl-E/Y", "Scroll Details by one line."),
        ("? / F1", "Open shortcuts; F1 also works while searching."),
    ],
    "Details": [
        ("j/k, arrows", "Move between openable rows."),
        ("g/G", "Jump to first or last row."),
        ("Tab / Shift-Tab", "Mark or unmark a row and move."),
        ("Enter / o", "Open selected or marked items."),
        ("y", "Copy selected or marked items."),
        ("t", "Fold tasks."),
        ("T", "Show or hide completed tasks."),
        ("[ / ]", "Jump between sections."),
        ("p", "Jump to pull requests."),
        ("Ctrl-D/U", "Move half a page."),
        ("Ctrl-E/Y", "Scroll selected text by a line."),
        ("/ / i", "Start search."),
        ("Esc", "Stop or clear search, or return to Sessions."),
        ("h", "Return to Sessions."),
        ("q", "Quit."),
        ("? / F1", "Open shortcuts; F1 also works while searching."),
    ],
    "Documents": [
        ("1 / 2 / 3 / 4", "Show Agops, Confluence, GitHub, or all documents."),
        ("j/k, arrows", "Move between rows."),
        ("g/G", "Jump to first or last row."),
        ("Enter / l / o", "Open a document; Enter folds groups."),
        ("l / j on a month", "Expand month; j also moves to its first document."),
        ("A", "Open Artifact."),
        ("y", "Copy default path or URL."),
        ("n", "Open plan note."),
        ("P", "Toggle favorite."),
        ("x", "Hide or restore locally."),
        ("X", "Toggle hidden view."),
        ("Tab / Shift-Tab", "Mark rows for bulk actions."),
        ("u", "Clear marks."),
        ("c", "Toggle cancelled plans."),
        ("r", "Reload documents."),
        ("/ / i", "Search all documents, including folded months."),
        ("Esc", "Stop or clear search, or go back."),
        ("h", "Go back."),
        ("q", "Quit."),
        ("Ctrl-D/U", "Scroll by half a page."),
        ("Ctrl-E/Y", "Scroll by a line."),
        ("? / F1", "Open shortcuts; F1 also works while searching."),
    ],
    "Parked": [
        ("S", "Return to Sessions."),
        ("s", "Resume selected or marked plans."),
        ("Tab / Shift-Tab", "Mark or unmark a plan and move."),
        ("j/k, arrows", "Move between rows."),
        ("g/G", "Jump to first or last row."),
        ("Enter / n", "Open plan note."),
        ("l / o", "Focus Details."),
        ("D", "Cancel selected plans after confirmation."),
        ("r", "Refresh."),
        ("/ / i", "Start search."),
        ("Esc", "Stop or clear search, go back, or close."),
        ("q", "Quit."),
        ("? / F1", "Open shortcuts; F1 also works while searching."),
    ],
}


class HelpScreen:
    def __init__(self, section: str) -> None:
        self.section = list(SECTIONS).index(section)
        self.top = 0
        self.height = 1
        self.total = 0

    def action(self, key: str | int) -> bool:
        if key in ("\x1b", "?", curses.KEY_F1):
            return True
        if key in ("\t", curses.KEY_BTAB):
            self.section = (self.section + (1 if key == "\t" else -1)) % len(SECTIONS)
            self.top = 0
        elif key in ("j", curses.KEY_DOWN):
            self.top += 1
        elif key in ("k", curses.KEY_UP):
            self.top -= 1
        elif key in (curses.KEY_NPAGE, "\x04"):
            self.top += self.height
        elif key in (curses.KEY_PPAGE, "\x15"):
            self.top -= self.height
        elif key == "g":
            self.top = 0
        elif key == "G":
            self.top = self.total
        self.top = min(max(0, self.top), max(0, self.total - self.height))
        return False

    def draw(self, window, colors, selected, status):
        from .picker_screen import write_line

        height, width = window.getmaxyx()
        window.erase()
        accent = curses.A_BOLD
        title = list(SECTIONS)[self.section]
        if height < 4 or width < 8:
            write_line(window, 0, 0, max(0, width - 1), "Shortcuts · Esc closes", accent)
            return
        write_line(window, 0, 0, width - 1, f"Shortcuts  /  {title}", accent)
        tabs = "  ".join(f"[{s}]" if s == title else s for s in SECTIONS)
        write_line(window, 1, 0, width - 1, tabs, accent)
        key_width = min(18, max(8, width // 3))
        desc_width = max(1, width - key_width - 3)
        lines = []
        for key, description in SECTIONS[title]:
            keys = textwrap.wrap(key, width=key_width) or [""]
            descriptions = textwrap.wrap(description, width=desc_width) or [""]
            for i in range(max(len(keys), len(descriptions))):
                lines.append(
                    (
                        keys[i] if i < len(keys) else "",
                        descriptions[i] if i < len(descriptions) else "",
                    )
                )
        self.height = max(1, height - 4)
        self.total = len(lines)
        self.top = min(self.top, max(0, self.total - self.height))
        for y, (key, description) in enumerate(lines[self.top : self.top + self.height], 2):
            write_line(window, y, 0, key_width, key, accent)
            write_line(window, y, key_width + 2, desc_width, description)
        start = self.top + 1 if self.total else 0
        end = min(self.top + self.height, self.total)
        position = f"{start}-{end}/{self.total}"
        write_line(window, height - 2, 0, width - 1, position, accent)
        write_line(
            window,
            height - 1,
            0,
            width - 1,
            "Tab sections  j/k scroll  PgUp/PgDn  g/G ends  Esc close",
            accent,
        )
