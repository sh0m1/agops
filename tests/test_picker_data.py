from types import SimpleNamespace

from agops import picker_data as data
from agops.session_view import PlanInfo


def test_actions_preserve_pane_and_have_distinct_keys():
    info = PlanInfo("p", "Example", "active", frozenset(), {}, frozenset(), approval_revision=2)
    view = SimpleNamespace(
        plans={"p": info},
        pull_mentions={},
        blockers=lambda _: [("t", "Task", "reason")],
        enrich=lambda *a, **k: None,
    )
    pane = {"pane": "%1", "plan": "p", "name": "Session", "agent_status": "Waiting"}
    actions = data.action_entries(view)
    data.finish_actions(actions)
    picker = SimpleNamespace(view=view, entries=[pane], plan_rows=[], action_rows=actions)
    found = data.rows(picker)
    assert len(found) == 3
    assert len({row["pane"] for row in found}) == 3
    assert found[0]["bucket"] == "Other"
    assert all(row["bucket"] == "Needs you" for row in found[1:])
    assert found[2]["next_action"].startswith("reason")
    assert found[2]["summary"] == "Blocked · Task"


def test_pins_round_trip_and_missing_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "_pins_path", lambda: tmp_path / "pins.json")
    data.save_pins({"plan:p", "agent:codex:abc"})
    assert data.load_pins() == {"plan:p", "agent:codex:abc"}
    assert data.pin_key({"agent": "codex"}) is None


def test_changed_session_rebuilds_even_when_pane_id_is_same(tmp_path, monkeypatch):
    from agops import session_view as sv

    old = sv.Pane("%1", "s:1.0", "w", "codex", "/one", "title", codex_session="old")
    new = sv.Pane("%1", "s:1.0", "w", "codex", "/one", "title", codex_session="new")
    picker = SimpleNamespace(
        runner=None,
        hub=SimpleNamespace(root=tmp_path),
        panes={"%1": old},
        entries=[{"pane": "%1"}],
        plan_rows=[],
    )
    picker._local_signature = data._signature(picker, [old])
    monkeypatch.setattr(sv, "tmux", lambda *args, **kwargs: "output")
    monkeypatch.setattr(sv, "parse_panes", lambda _: [new])
    monkeypatch.setattr(data, "list_links", lambda: [])
    monkeypatch.setattr(sv, "match_record", lambda *args: None)

    class View:
        def __init__(self, *args):
            self.plans = {}

        def entry(self, pane, record):
            return {"pane": pane.pane, "plan": None, "session": pane.session}

        def plan_entries(self, shown):
            return []

        def enrich(self, *args, **kwargs):
            pass

    monkeypatch.setattr(sv, "SessionView", View)
    picker.attention_items = lambda: []
    assert data.poll_local(picker)
    assert picker.entries[0]["session"] == "new"


def test_failed_jump_stops_and_notifies(monkeypatch):
    from agops import session_view as sv

    calls = []
    monkeypatch.setattr(sv, "tmux", lambda *args, **kwargs: calls.append(args) or None)
    picker = sv.Picker(SimpleNamespace())
    messages = []
    picker.notify = messages.append
    assert not picker.jump({"pane": "%1"})
    assert calls == [("switch-client", "-t", "%1")]
    assert messages


def test_idle_and_first_hub_event(tmp_path, monkeypatch):
    from agops import session_view as sv

    pane = sv.Pane("%1", "s:1.0", "w", "codex", "/one", "title", codex_session="old")
    picker = SimpleNamespace(
        runner=None,
        hub=SimpleNamespace(root=tmp_path),
        panes={"%1": pane},
        entries=[{"pane": "%1", "name": "title"}],
        plan_rows=[],
    )
    picker._local_signature = data._signature(picker, [pane])
    monkeypatch.setattr(sv, "tmux", lambda *args, **kwargs: "output")
    monkeypatch.setattr(sv, "parse_panes", lambda _: [pane])
    assert not data.poll_local(picker)
    events = tmp_path / "memory" / "events" / "2026" / "12" / "17"
    events.mkdir(parents=True)
    monkeypatch.setattr(data, "list_links", lambda: [])
    monkeypatch.setattr(sv, "match_record", lambda *args: None)

    class View:
        def __init__(self, *args):
            self.plans = {}

        def entry(self, pane, record):
            return {"pane": pane.pane, "plan": None}

        def plan_entries(self, shown):
            return []

        def enrich(self, *args, **kwargs):
            pass

    monkeypatch.setattr(sv, "SessionView", View)
    picker.attention_items = lambda: []
    assert data.poll_local(picker)


def test_changed_poll_enriches_actions_in_one_batch(tmp_path, monkeypatch):
    from agops import session_view as sv

    info = PlanInfo("p", "Example", "active", frozenset(), {}, frozenset(), approval_revision=2)
    calls = []

    class View:
        plans = {"p": info}

        def __init__(self, *args):
            pass

        def blockers(self, info):
            return [("task", "Task", "reason")]

        def entry(self, pane, record):
            return {"pane": pane.pane, "plan": "p"}

        def plan_entries(self, shown):
            return []

        def enrich(self, entries, **kwargs):
            calls.append(entries)

    pane = sv.Pane("%1", "s:1.0", "w", "codex", "/one", "title", codex_session="new")
    picker = SimpleNamespace(
        runner=None,
        hub=SimpleNamespace(root=tmp_path),
        panes={},
        entries=[],
        plan_rows=[],
        attention_items=lambda: [],
    )
    monkeypatch.setattr(sv, "tmux", lambda *args, **kwargs: "output")
    monkeypatch.setattr(sv, "parse_panes", lambda _: [pane])
    monkeypatch.setattr(sv, "SessionView", View)
    monkeypatch.setattr(data, "list_links", lambda: [])
    monkeypatch.setattr(sv, "match_record", lambda *args: None)
    assert data.poll_local(picker)
    assert len(calls) == 1
    assert len(calls[0]) == 3
    assert calls[0][-1]["task"] == "task"
    data.rows(picker)
    assert len(calls) == 1
