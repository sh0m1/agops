import curses

from agops.picker_help import SECTIONS, HelpScreen


def test_help_sections_and_scroll():
    help_screen = HelpScreen("Details")
    help_screen.total = 30
    help_screen.height = 5
    help_screen.action("G")
    assert help_screen.top == 25
    help_screen.action("g")
    assert help_screen.top == 0
    help_screen.action("\t")
    assert list(SECTIONS)[help_screen.section] == "Documents"
    help_screen.action(curses.KEY_BTAB)
    assert list(SECTIONS)[help_screen.section] == "Details"
    assert help_screen.action("?")


def test_help_wraps_narrow_screen():
    class Window:
        def __init__(self):
            self.lines = []

        def getmaxyx(self):
            return 8, 24

        def erase(self):
            pass

        def addstr(self, y, x, text, attr):
            self.lines.append((y, text))

    view = HelpScreen("Documents")
    window = Window()
    view.draw(window, {}, {}, "")
    assert view.total > len(SECTIONS["Documents"])
    assert any("Shortcuts" in text for _, text in window.lines)
