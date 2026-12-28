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
    assert found[0]["bucket"] == "Idle"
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


def test_idle_review_keeps_live_pane_and_blocker_details():
    info = PlanInfo(
        "p",
        "Example",
        "draft",
        frozenset(),
        {},
        frozenset(),
        last_activity="2020-01-01T00:00:00Z",
    )
    view = SimpleNamespace(
        plans={"p": info}, states={}, blockers=lambda _: [("t", "Task", "Blocked")]
    )
    pane = {"pane": "%1", "plan": "p", "name": "Session", "agent_status": "Action Required"}
    action = {"pane": "blocker-p", "plan": "p", "kind": "plan"}
    picker = SimpleNamespace(view=view, entries=[pane], plan_rows=[], action_rows=[action])
    found = data.rows(picker)
    assert [row["bucket"] for row in found] == ["Needs you", "Review idle"]
    assert found[1]["next_action"] == "Blocked: Task"


def test_idle_review_excludes_live_claim():
    info = PlanInfo(
        "p", "Example", "active", frozenset(), {}, frozenset(), last_activity="2020-01-01T00:00:00Z"
    )
    state = SimpleNamespace(tasks={"t": SimpleNamespace(actively_claimed=lambda: True)})
    view = SimpleNamespace(plans={"p": info}, states={"p": state})
    row = {"pane": "plan-p", "plan": "p", "kind": "plan"}
    picker = SimpleNamespace(view=view, entries=[], plan_rows=[row], action_rows=[])
    assert data.rows(picker)[0]["bucket"] == "Plans"


def test_park_confirmation_and_partial_failure(monkeypatch):
    from agops import session_view as sv

    calls = []
    replies = iter([(0, ["Waiting; review later", "Press enter"]), (0, ["park\tPark plans"])])
    monkeypatch.setattr(sv, "fzf", lambda lines, options, runner: next(replies))

    def park(plan, reason):
        calls.append((plan, reason))
        if plan == "bad":
            raise ValueError("live claim")

    picker = sv.Picker(SimpleNamespace(park_plan=park))
    messages = []
    picker.notify = messages.append
    assert picker.park([{"plan": "good"}, {"plan": "bad"}])
    assert calls == [("good", "Waiting; review later"), ("bad", "Waiting; review later")]
    assert "bad: live claim" in messages[-1]


def test_park_guard_blocks_agent_session(monkeypatch):
    from agops import session_view as sv

    monkeypatch.setenv("AGOPS_AGENT_SESSION", "1")
    picker = sv.Picker(SimpleNamespace())
    picker.notify = lambda message: None
    assert not picker.park([{"plan": "p"}])
    assert not picker.resume([{"plan": "p"}])


def test_claude_native_states_and_fallback(tmp_path, monkeypatch):
    import json

    from agops import session_view as sv

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    folder = tmp_path / "sessions"
    folder.mkdir()
    (folder / "1.json").write_text(json.dumps({
        "sessionId": "exact-id", "status": "shell", "updatedAt": 1000,
        "statusUpdatedAt": 2000,
    }))
    (folder / "2.json").write_text(json.dumps({
        "sessionId": "waiting", "status": "busy", "waitingFor": "permission prompt",
    }))
    (folder / "3.json").write_text("{")
    states = sv.claude_states()
    assert states["exact-id"] == ("Working", "1970-01-01T00:00:02+00:00")
    assert states["waiting"][0] == "Action Required"
    pane = sv.Pane("%1", "s", "w", "claude", "/", "title", claude_session="exact")
    assert sv.pane_status(pane, states) == ("Idle", None, False)


def test_native_status_change_refreshes_fast_path(tmp_path, monkeypatch):
    import json

    from agops import session_view as sv

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    folder = tmp_path / "sessions"
    folder.mkdir()
    path = folder / "1.json"
    path.write_text(json.dumps({"sessionId": "abc", "status": "idle"}))
    pane = sv.Pane("%1", "s", "w", "claude", "/", "title", claude_session="abc")
    picker = SimpleNamespace(
        runner=None, hub=SimpleNamespace(root=tmp_path), panes={"%1": pane},
        entries=[{"pane": "%1", "link_updated_at": None}], attention_items=lambda: [],
    )
    picker._local_signature = data._signature(picker, [pane])
    monkeypatch.setattr(sv, "tmux", lambda *args, **kwargs: "output")
    monkeypatch.setattr(sv, "parse_panes", lambda _: [pane])
    path.write_text(json.dumps({"sessionId": "abc", "status": "waiting"}))
    assert data.poll_local(picker)
    assert picker.entries[0]["agent_status"] == "Action Required"
