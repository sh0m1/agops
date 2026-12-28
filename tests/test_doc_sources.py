import json
from types import SimpleNamespace

from agops import doc_sources


def test_confluence_hierarchy_and_private_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_sources.sessions, "state_root", lambda: tmp_path / "state")
    root = tmp_path / "hub"
    doc_sources.import_confluence(
        root,
        "example.com",
        "DOC",
        [
            {"id": "1", "title": "Parent"},
            {"id": "2", "title": "Child", "parentId": "1", "body": "Excerpt"},
        ],
    )
    rows = doc_sources.load(root)
    assert rows[1]["path"] == "Parent"
    assert rows[1]["excerpt"] == "Excerpt"
    assert doc_sources.load(tmp_path / "other") == []


def test_refresh_preserves_cache_on_truncated_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_sources.sessions, "state_root", lambda: tmp_path / "state")
    root = tmp_path / "hub"
    doc_sources.configure(root, {"example/project": ""})
    index = doc_sources._folder(root) / "index.json"
    doc_sources._write(index, [{"kind": "github", "group": "example/project", "title": "old"}])
    results = iter([{"defaultBranchRef": {"name": "main"}}, {"truncated": True}])
    monkeypatch.setattr(
        doc_sources.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=json.dumps(next(results)), returncode=0),
    )
    assert "unavailable" in doc_sources.refresh(root)
    assert doc_sources.load(root)[0]["title"] == "old"


def test_refresh_filters_excerpts_and_preserves_new_confluence(tmp_path, monkeypatch):
    monkeypatch.setattr(doc_sources.sessions, "state_root", lambda: tmp_path / "state")
    root = tmp_path / "hub"
    doc_sources.configure(root, {"example/project": "/checkout"})

    def run(args, **kwargs):
        if args[:2] == ["gh", "repo"]:
            return SimpleNamespace(stdout=json.dumps({"defaultBranchRef": {"name": "main"}}))
        if args[:2] == ["gh", "api"]:
            doc_sources.import_confluence(
                root, "example.com", "DOC", [{"id": "1", "title": "Page"}]
            )
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "tree": [
                            {"type": "blob", "path": "README.env", "sha": "1"},
                            {"type": "blob", "path": "READMEhidden", "sha": "2"},
                            {"type": "blob", "path": "docs/page.html", "sha": "3"},
                            {"type": "blob", "path": "docs/huge.md", "sha": "4", "size": 2000000},
                        ]
                    }
                )
            )
        return SimpleNamespace(returncode=0, stdout=b"<p>Hello</p><script>hidden</script>\x1b")

    monkeypatch.setattr(doc_sources.subprocess, "run", run)
    doc_sources.refresh(root)
    rows = doc_sources.load(root)
    assert any(r["kind"] == "confluence" for r in rows)
    assert not any(r.get("path") == "READMEhidden" for r in rows)
    assert next(r for r in rows if r.get("path") == "README.env")["excerpt"] == ""
    assert next(r for r in rows if r.get("path") == "docs/page.html")["excerpt"] == "Hello"
    assert next(r for r in rows if r.get("path") == "docs/huge.md")["excerpt"] == ""
