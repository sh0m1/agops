from types import SimpleNamespace

from agops import picker_screen


def screen(monkeypatch):
    data = [
        {"pane": "%1", "bucket": "Working", "summary": "Work", "kind": "pane"},
        {"pane": "%2", "bucket": "Needs you", "summary": "Review", "kind": "pane"},
    ]
    monkeypatch.setattr(picker_screen.picker_data, "rows", lambda picker: data)
    monkeypatch.setattr(picker_screen.picker_data, "load_pins", lambda: set())
    monkeypatch.setattr(picker_screen.picker_data, "pin_key", lambda row: row["pane"])
    monkeypatch.setattr(picker_screen, "pane_heading", lambda *a, **k: [])
    monkeypatch.setattr(picker_screen, "detail_rows", lambda *a, **k: [])
    picker = SimpleNamespace(
        lines=lambda **kwargs: ["%1\tWork", "%2\tReview"],
        view=SimpleNamespace(pull_mentions={}, pull_paths={}),
        jira_settings={"site": ""},
        jira={},
        fzf_runner=None,
        jump=lambda entry: False,
        notify=lambda message: None,
    )
    return picker_screen.PickerScreen(picker, "%1")


def test_attention_restores_selection_and_marks(monkeypatch):
    view = screen(monkeypatch)
    view.left.marks.add("%1")
    view.action("a", lambda *args: None)
    assert view.left.key == "%2"
    view.action("\x1b", lambda *args: None)
    assert view.left.key == "%1"
    assert view.left.marks == {"%1"}


def test_failed_jump_keeps_popup_open(monkeypatch):
    view = screen(monkeypatch)
    assert view.action("\r", lambda *args: None) is False


def test_grouping_and_pin_save_failure(monkeypatch):
    view = screen(monkeypatch)
    original = view.left.key
    view.action("\x07", lambda *args: None)
    assert view.group == "project"
    monkeypatch.setattr(
        picker_screen.picker_data, "save_pins", lambda pins: (_ for _ in ()).throw(OSError())
    )
    view.action("P", lambda *args: None)
    assert not view.pins
    assert view.left.key == original


def test_idle_identity_change_cancels_pr_and_keeps_popup_safe(monkeypatch):
    view = screen(monkeypatch)
    calls = []
    view.lookup = SimpleNamespace(select=lambda *args, **kwargs: calls.append(args))
    view.pr_result = object()
    monkeypatch.setattr(picker_screen.picker_data, "rows", lambda picker: [])
    view.right_focused = True
    view.reload_rows(view.left.key, idle=True)
    assert calls == [((), ())]
    assert view.pr_result is None
    assert view.action("\r", lambda *args: None) is False
    assert not view.left.visible


def test_other_rows_keep_order_without_headings(monkeypatch):
    view = screen(monkeypatch)
    monkeypatch.setattr(
        picker_screen.picker_data,
        "rows",
        lambda picker: [
            {"pane": "%1", "bucket": "Other", "summary": "first", "agent": "codex"},
            {"pane": "%2", "bucket": "Other", "summary": "second", "agent": "claude"},
        ],
    )
    view.reload_rows("%1")
    assert [row.key for row in view.left.visible] == ["%1", "%2"]
    assert picker_screen.STYLES["codex"] in view.left.visible[0].text


def test_right_escape_leaves_focus_before_attention(monkeypatch):
    view = screen(monkeypatch)
    view.action("a", lambda *args: None)
    view.right_focused = True
    view.action("\x1b", lambda *args: None)
    assert view.attention and not view.right_focused
    view.action("\x1b", lambda *args: None)
    assert not view.attention


def test_pinned_group_has_separate_unpinned_heading(monkeypatch):
    view = screen(monkeypatch)
    monkeypatch.setattr(
        picker_screen.picker_data,
        "rows",
        lambda picker: [
            {"pane": "%1", "bucket": "Other", "summary": "first"},
            {"pane": "%2", "bucket": "Other", "summary": "second"},
        ],
    )
    view.pins = {"%1"}
    for group in ("status", "default"):
        view.group = group
        view.reload_rows("%1")
        assert [row.key for row in view.left.visible] == [None, "%1", None, "%2"]


def test_no_color_keeps_text_without_terminal_attributes(monkeypatch):
    view = screen(monkeypatch)
    row = next(row for row in view.left.visible if row.key == "%1")
    runs = picker_screen.styled_lines(row.text, 80, {})[0]
    assert all(attr == 0 for _, attr, _ in runs)
    assert "Work" in "".join(text for text, _, _ in runs)


def test_filtered_empty_state_preserves_marks_on_idle(monkeypatch):
    view = screen(monkeypatch)
    view.left.marks.add("%1")
    monkeypatch.setattr(picker_screen, "fzf", lambda *args: (0, []))
    view.left.query = "absent"
    view.filter_rows(view.left, view.left.key)
    view.reload_rows(view.left.key, idle=True)
    assert view.left.visible == []
    assert view.left.marks == {"%1"}
    assert view.action("\r", lambda *args: None) is False


def test_idle_reused_pane_cancels_old_pull_lookup(monkeypatch):
    view = screen(monkeypatch)
    calls = []
    view.lookup = SimpleNamespace(select=lambda *args, **kwargs: calls.append(args))
    view.pr_result = object()
    monkeypatch.setattr(
        picker_screen.picker_data,
        "rows",
        lambda picker: [{"pane": "%1", "session": "new", "bucket": "Working", "summary": "Work"}],
    )
    view.reload_rows("%1", idle=True)
    assert calls == [((), ())]
    assert view.pr_result is None


def test_local_poller_is_nonblocking_and_discards_stale(monkeypatch, tmp_path):
    import threading
    import time
    from types import SimpleNamespace

    from agops import picker_data
    from agops.picker_screen import LocalPoller

    entered, release = threading.Event(), threading.Event()
    entry = {"pane": "%1", "name": "old"}
    picker = SimpleNamespace(
        view=object(),
        entries=[entry],
        plan_rows=[],
        action_rows=[],
        rows=[entry],
        panes={},
        hub=SimpleNamespace(root=tmp_path),
    )
    picker._local_signature = ((), (), ())

    def slow(snapshot):
        entered.set()
        release.wait(5)
        snapshot.entries[0]["name"] = "new"
        return True

    monkeypatch.setattr(picker_data, "poll_local", slow)
    poller = LocalPoller()
    poller.start(picker)
    assert entered.wait(1)
    assert not poller.apply(picker)
    assert entry["name"] == "old"
    picker.view = object()
    release.set()
    for _ in range(100):
        if not poller.results.empty():
            break
        time.sleep(0.01)
    assert not poller.apply(picker)
    assert entry["name"] == "old"
    assert not poller.running


def test_local_poller_recovers_after_error(monkeypatch, tmp_path):
    import time
    from types import SimpleNamespace

    from agops import picker_data
    from agops.picker_screen import LocalPoller

    picker = SimpleNamespace(
        view=object(),
        entries=[],
        plan_rows=[],
        action_rows=[],
        rows=[],
        panes={},
        hub=SimpleNamespace(root=tmp_path),
    )

    def fail(_):
        raise OSError("temporary")

    monkeypatch.setattr(picker_data, "poll_local", fail)
    poller = LocalPoller()
    poller.start(picker)
    for _ in range(100):
        if not poller.results.empty():
            break
        time.sleep(0.01)
    assert not poller.apply(picker)
    assert not poller.running
    poller.start(picker)
    assert poller.running


def test_local_poller_discards_result_after_hub_edit(monkeypatch, tmp_path):
    import time
    from types import SimpleNamespace

    from agops import picker_data
    from agops.picker_screen import LocalPoller

    entry = {"pane": "%1", "name": "old"}
    picker = SimpleNamespace(
        view=object(),
        entries=[entry],
        plan_rows=[],
        action_rows=[],
        rows=[entry],
        panes={},
        hub=SimpleNamespace(root=tmp_path),
    )
    picker._local_signature = ((), 1, 1)

    def changed(snapshot):
        snapshot.entries[0]["name"] = "new"
        return True

    monkeypatch.setattr(picker_data, "poll_local", changed)
    monkeypatch.setattr(picker_data, "_signature", lambda *args: ((), 1, 2))
    poller = LocalPoller()
    poller.start(picker)
    for _ in range(100):
        if not poller.results.empty():
            break
        time.sleep(0.01)
    assert not poller.apply(picker)
    assert entry["name"] == "old"


def test_parked_view_opens_details_and_resumes(monkeypatch):
    from agops.session_view import PlanInfo

    view = screen(monkeypatch)
    info = PlanInfo("p", "Parked plan", "parked", frozenset(), {}, frozenset())
    view.picker.view.plans = {"p": info}
    view.picker.view.states = {"p": SimpleNamespace(park_reason="Waiting; review later")}
    seen = []
    monkeypatch.setattr(
        picker_screen, "detail_rows", lambda entry, *a, **k: seen.append(entry) or []
    )
    resumed = []
    view.picker.resume = lambda entries: resumed.extend(entries) or True
    monkeypatch.setattr(view, "refresh", lambda *a: None)
    view.action("S", lambda fn, *args: fn(*args))
    assert view.left.key == "plan-p"
    assert seen[-1]["park_reason"] == "Waiting; review later"
    view.action("s", lambda fn, *args: fn(*args))
    assert resumed[0]["plan"] == "p"
    view.action("S", lambda fn, *args: fn(*args))
    assert view.left.key == "%1"


def test_status_groups_sort_newest_first_and_preserve_selection(monkeypatch):
    view = screen(monkeypatch)
    monkeypatch.setattr(picker_screen.picker_data, "rows", lambda picker: [
        {"pane": "%1", "bucket": "Working", "summary": "old", "updated": "2020-01-01T00:00:00Z"},
        {"pane": "%2", "bucket": "Working", "summary": "new", "updated": "2022-01-01T00:00:00Z"},
        {"pane": "%3", "bucket": "Working", "summary": "unknown"},
    ])
    view.reload_rows("%1")
    assert [row.key for row in view.left.visible if row.key] == ["%2", "%1", "%3"]
    assert view.left.key == "%1"


def test_help_preserves_search_and_selection(monkeypatch):
    view = screen(monkeypatch)
    view.searching = True
    view.left.query = "work"
    view.left.marks.add("%1")
    view.action(picker_screen.curses.KEY_F1, lambda *args: None)
    assert view.help is not None
    view.action("\t", lambda *args: None)
    view.action("\x1b", lambda *args: None)
    assert view.help is None
    assert view.searching and view.left.query == "work"
    assert view.left.key == "%1" and view.left.marks == {"%1"}


def test_docs_overlay_routes_and_preserves_sessions(monkeypatch):
    import sys

    class Docs:
        searching = False

        def __init__(self, picker):
            self.keys = []

        def action(self, key):
            self.keys.append(key)
            return "back" if key == "h" else None

    monkeypatch.setitem(sys.modules, "agops.picker_docs", SimpleNamespace(DocsScreen=Docs))
    view = screen(monkeypatch)
    view.left.marks.add("%1")
    view.action("d", lambda *args: None)
    docs = view.docs_screen
    view.action("?", lambda *args: None)
    assert view.help is not None
    view.action("?", lambda *args: None)
    view.action("j", lambda *args: None)
    view.action("h", lambda *args: None)
    assert docs.keys == ["j", "h"]
    assert view.docs_screen is None and view.left.marks == {"%1"}
