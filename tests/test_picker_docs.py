from datetime import date
from types import SimpleNamespace

from agops import picker_docs


def screen(monkeypatch, tmp_path):
    monkeypatch.setattr(picker_docs.sessions, "state_root", lambda: tmp_path)
    today = date.today().isoformat()
    base = dict(
        plan="example",
        task="task",
        title="Report",
        date=today,
        at=today,
        plan_title="Example",
        plan_status="completed",
        task_status="completed",
        task_title="Task",
        cancelled=False,
        vault_path=None,
        source="test",
    )
    docs = [
        dict(base, kind="page", path="/tmp/report.html", url=None),
        dict(base, kind="artifact", path=None, url="https://example.com/artifact/123"),
        dict(
            base,
            kind="page",
            title="Old",
            path="/tmp/old.html",
            url=None,
            date="2020-01-01",
            at="2020-01-01",
        ),
    ]
    opened, copied = [], []
    picker = SimpleNamespace(
        hub=SimpleNamespace(root=tmp_path),
        _docs=docs,
        view=SimpleNamespace(plans={}),
        show_cancelled=False,
        fzf_runner=None,
        open=opened.append,
        copy=copied.append,
        open_note=lambda value: None,
        notify=lambda value: None,
    )
    return picker_docs.DocsScreen(picker), opened, copied


def test_pair_favorite_hidden_and_persistence(monkeypatch, tmp_path):
    view, opened, copied = screen(monkeypatch, tmp_path)
    assert len(view.docs) == 2
    view.action("\r")
    view.action("A")
    view.action("y")
    assert opened == ["/tmp/report.html", "https://example.com/artifact/123"]
    assert copied[0][0].target == "/tmp/report.html"
    view.action("P")
    assert view.favorites == {"page:/tmp/report.html"}
    view.action("x")
    assert view.hidden_keys == {"page:/tmp/report.html"}
    other, _, _ = screen(monkeypatch, tmp_path)
    assert other.hidden_keys == view.hidden_keys
    assert other.favorites == view.favorites
    other.action("X")
    other.action("x")
    assert not other.hidden_keys


def test_month_fold_and_marks_survive_filters(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    view.action("\t")
    assert view.left.marks == {"page:/tmp/report.html"}
    view.action("j")
    assert view.left.key == "month:2020-01"
    view.action("\r")
    assert "page:/tmp/old.html" in [row.key for row in view.left.visible]
    view.action("c")
    assert view.left.marks == {"page:/tmp/report.html"}
    view.action("u")
    assert not view.left.marks


def test_ambiguous_pairs_are_not_combined(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    page = view.picker._docs[0]
    view.picker._docs.append(dict(page, path="/tmp/second.html"))
    view.reload()
    assert len(view.docs) == 4


def test_search_finds_folded_docs_and_paired_url(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)

    def fake_fzf(candidates, options, runner):
        query = next(
            option.removeprefix("--filter=") for option in options if option.startswith("--filter=")
        )
        return 0, [line for line in candidates if query.lower() in line.lower()]

    monkeypatch.setattr(picker_docs.sv, "fzf", fake_fzf)
    view.action("/")
    for char in "Old":
        view.action(char)
    assert view.left.key == "page:/tmp/old.html"
    assert view.match_count == 1
    view.action("\x1b")
    view.action("\x1b")
    view.action("/")
    for char in "artifact/123":
        view.action(char)
    assert view.left.key == "page:/tmp/report.html"


def test_reload_uses_fresh_plans_and_preserves_marks(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    original = list(view.picker._docs)
    view.left.marks.add("page:/tmp/report.html")
    plans = {"example": object()}
    state = object()
    monkeypatch.setattr(picker_docs.sv, "plan_infos", lambda hub: plans)
    monkeypatch.setattr(picker_docs.sv, "load_state", lambda root: state)
    calls = []
    monkeypatch.setattr(
        picker_docs.sv,
        "done_docs",
        lambda hub, actual_plans, actual_state: calls.append((actual_plans, actual_state))
        or original,
    )
    view.action("r")
    assert calls == [(plans, state)]
    assert view.left.marks == {"page:/tmp/report.html"}


def test_bulk_hide_restore_and_preview(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    view.picker._docs[0]["vault_path"] = "/tmp/vault/report.html"
    view.reload()
    assert "Enter: /tmp/report.html" in view.preview()
    assert "A: https://example.com/artifact/123" in view.preview()
    assert "/tmp/vault/report.html" in view.preview()
    assert "Old" in view.preview()
    assert view.left.visible[1].age == picker_docs.short_date(date.today().isoformat())
    view.action("j")
    assert "Enter: expand or collapse" in view.preview()
    assert "Old" in view.preview()
    view.action("\r")
    view.left.marks.update({"page:/tmp/report.html", "page:/tmp/old.html"})
    view.action("x")
    assert len(view.hidden_keys) == 2
    assert not view.left.marks
    view.action("X")
    view.left.marks.update(view.hidden_keys)
    view.action("x")
    assert not view.hidden_keys
    assert not view.left.marks
