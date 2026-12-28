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
        assert "--exact" in options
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
    assert "/tmp/report.html" in view.preview()
    assert "https://example.com/artifact/123" in view.preview()
    assert "/tmp/vault/report.html" in view.preview()
    assert "Old" in view.preview()
    assert view.left.visible[1].age == picker_docs.short_date(date.today().isoformat())
    view.action("j")
    assert "Enter: expand or collapse" in view.preview()
    assert "Projects" in view.preview()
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


def test_local_html_excerpt_ignores_scripts_and_repeated_title(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    path = tmp_path / "report.html"
    path.write_text(
        "<html><head><title>Hidden</title></head><body><h1>Report</h1>"
        "<p>Useful <b>content</b>.</p><script>SECRET</script>"
        "<style>bad</style><svg><text>bad</text></svg></body></html>"
    )
    view.picker._docs[0]["path"] = str(path)
    view.reload()
    preview = view.preview()
    assert "Useful content." in preview
    assert "SECRET" not in preview and "Hidden" not in preview
    assert preview.count("Report") == 1
    path.unlink()
    assert "Useful content" not in view.preview()


def test_pair_case_insensitive_and_disambiguates_plans(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    view.picker._docs[1]["title"] = "report"
    view.picker._docs.append(
        dict(view.picker._docs[0], plan="another", task="other", path="/tmp/other.html")
    )
    view.reload()
    assert len(view.docs) == 3
    texts = [row.text for row in view.left.visible]
    assert "Report · task" in texts
    assert "Report · other" in texts


def test_month_highlights_grouped_by_day(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    old = view.picker._docs[-1]
    view.picker._docs.extend(
        [dict(old, title=f"More {i}", path=f"/tmp/{i}.html") for i in range(3)]
    )
    view.reload()
    view.action("j")
    preview = view.preview()
    assert "4 documents" in preview
    assert "Projects" in preview
    assert "Formats" in preview
    assert "More 0" not in preview
    assert "1 Jan" in preview


def test_wrapping_preserves_words_and_styles():
    wrapped = picker_docs.wrap_preview(picker_docs.tint("heading", "Several short words here"), 13)
    assert [picker_docs.sv.ANSI.sub("", line) for line in wrapped] == [
        "Several short",
        "words here",
    ]
    assert all(line.startswith("\x1b[") for line in wrapped)


def test_page_excerpt_rejects_symlink(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    original = tmp_path / "original.html"
    original.write_text("<p>Do not read</p>")
    link = tmp_path / "link.html"
    link.symlink_to(original)
    assert picker_docs.page_excerpt(dict(view.picker._docs[0], path=str(link))) == []


def test_list_date_once_per_run_and_selected_row(monkeypatch, tmp_path):
    view, _, _ = screen(monkeypatch, tmp_path)
    first = view.picker._docs[0]
    view.picker._docs.extend(
        [
            dict(first, title="Another", path="/tmp/another.html"),
            dict(first, title="Third", path="/tmp/third.html"),
        ]
    )
    view.reload()
    written = []
    monkeypatch.setattr(
        picker_docs,
        "write_line",
        lambda window, y, x, width, text, *a, **k: written.append(
            (y, picker_docs.sv.ANSI.sub("", text))
        ),
    )
    window = SimpleNamespace(addstr=lambda *args: None)
    view.height = 10
    view.draw_list(window, 40, {}, {})
    day = picker_docs.short_date(date.today().isoformat())
    doc_rows = [
        text for _, text in written if any(t in text for t in ("Report", "Another", "Third"))
    ]
    assert sum(day in row for row in doc_rows) == 1
    view.action("j")
    written.clear()
    view.draw_list(window, 40, {}, {})
    doc_rows = [
        text for _, text in written if any(t in text for t in ("Report", "Another", "Third"))
    ]
    assert sum(day in row for row in doc_rows) == 2
    assert any("›" in row for row in doc_rows)


def test_remote_views_group_search_and_open(monkeypatch, tmp_path):
    from agops import doc_sources

    remote = [
        dict(
            kind="github",
            id="github:1",
            title="Guide",
            group="example/repo",
            path="docs/setup/guide.md",
            url="https://example.com/guide",
            date="",
            excerpt="Instructions",
            synced_at="today",
        ),
        dict(
            kind="confluence",
            id="confluence:1",
            title="Notes",
            group="Example",
            path="Parent/Notes",
            url="https://example.com/notes",
            date="2020-01-02",
            excerpt="Meeting",
            synced_at="today",
        ),
    ]
    monkeypatch.setattr(doc_sources, "load", lambda root: remote)
    view, opened, _ = screen(monkeypatch, tmp_path)
    view.action("3")
    assert view.match_count == 1
    assert view.left.key == "month:example/repo"
    assert "docs/setup" in view.preview()
    assert "Synced today" in view.preview()
    view.action("\r")
    assert any("docs/setup" in row.text for row in view.left.visible)
    view.action("j")
    assert "Instructions" in view.preview()
    view.action("n")
    assert not opened
    view.action("\r")
    assert opened == ["https://example.com/guide"]
    view.action("2")
    assert view.left.key == "month:Example"
    assert "Parent/Notes" in view.preview()
    view.action("\r")
    assert any("Parent/Notes" in row.text for row in view.left.visible)
    view.action("j")
    assert "2020-01-02" in view.preview()
    view.action("4")
    assert view.match_count == 4
    assert "month:example/repo" in [r.key for r in view.left.visible]


def test_month_navigation_expands_and_preserves_selection(monkeypatch, tmp_path):
    import curses

    view, opened, _ = screen(monkeypatch, tmp_path)
    view.action("j")
    assert view.left.key == "month:2020-01"
    view.left.marks.add("page:/tmp/report.html")
    assert "l: expand" in view.preview()
    view.action("l")
    assert view.left.key == "month:2020-01"
    assert "page:/tmp/old.html" in [row.key for row in view.left.visible]
    view.action("l")
    assert view.left.key == "month:2020-01"
    view.action("j")
    assert view.left.key == "page:/tmp/old.html"
    assert view.left.marks == {"page:/tmp/report.html"}
    view.action("u")
    view.action("l")
    assert opened == ["/tmp/old.html"]
    view.action("k")
    view.action("\r")
    assert "page:/tmp/old.html" not in [row.key for row in view.left.visible]
    view.action(curses.KEY_DOWN)
    assert "2020-01" not in view.expanded
    view.action("k")
    view.action("j")
    assert view.left.key == "page:/tmp/old.html"
