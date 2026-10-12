from __future__ import annotations

from pathlib import Path

import pytest

from agops.todos import (
    display_text,
    heading_link,
    load_todos,
    normalize_settings,
    parse_todos,
    resolve_todo_file,
)

PLANS = {"release-kit", "reader-ui", "archive-demo"}

# A synthetic list with hand-written formatting: tabs, 1- and 2-space nesting, tag group lines,
# caps labels, plain-bullet answers, blank lines inside groups and non-ASCII text.
SAMPLE = """﻿## Inbox
- [ ] Send the diagram [[release-kit]] ([[2030-01-08 Planning|01-08 planning]])
- [ ] Prepare the design [[reader-ui]]
\t- [ ] add diagram labels
\t- [x] check the dimensions

## Writing

- [x] Vérifier la mise en page
- [ ] check heading numbers
\t- [x]  check appendix labels
\t-  the appendix starts at B
- [ ] collect format examples
\t- [ ] include a table?


NEXT DRAFT
#layout #draft
- the table wraps at narrow widths
#plan
- [ ] improve the index - remove duplicate headings

## Platform [[release-kit]]

 - [x] update the release checklist
 - [ ] review sample-writer#43

#release #docs [[reader-ui]]
 - [ ] share the draft for review
  - [ ] send the link to reviewers
  - [-] dropped idea
 - [ ] choose a cover image

OPEN Q

- [ ] Question about the index
\t- [ ] how should headings sort?
\t\t- [ ] sort by title?
- [ ] own link wins [[archive-demo]]
\t- [ ] child of own link

LINKS
https://example.com/board/968

```
- [ ] not an item inside a fence
```
- [ ]
"""


def _find(todos, text: str):
    return next(item for item in todos.items if item.text.startswith(text))


def _children(todos, item):
    index = todos.items.index(item)
    return [other for other in todos.items if other.parent == index]


def test_counts_states_and_inbox() -> None:
    todos = parse_todos(SAMPLE, PLANS)
    assert todos.counts() == {
        "open": 16,
        "done": 4,
        "cancelled": 1,
        "inbox": 3,
        "linked": 12,
    }
    assert not any("fence" in item.text for item in todos.items)


def test_nesting_uses_relative_indentation() -> None:
    todos = parse_todos(SAMPLE, PLANS)
    share = _find(todos, "share the draft")
    assert [child.text for child in _children(todos, share)] == [
        "send the link to reviewers",
        "dropped idea",
    ]
    assert _find(todos, "sort by title?").depth == 2
    assert len(_children(todos, _find(todos, "Question about the index"))) == 1


def test_plain_bullets_are_context_not_items() -> None:
    todos = parse_todos(SAMPLE, PLANS)
    assert not any(item.text.startswith("the appendix starts at B") for item in todos.items)
    assert not any(item.text.startswith("the table wraps at narrow widths") for item in todos.items)
    refresh = _find(todos, "check heading numbers")
    assert [child.state for child in _children(todos, refresh)] == ["done"]


def test_tag_lines_and_labels_form_groups_not_headings() -> None:
    todos = parse_todos(SAMPLE, PLANS)
    share = _find(todos, "share the draft")
    assert share.headings == ("Platform",)
    assert share.group == "#release #docs"
    assert {"release", "docs"} <= set(share.tags)
    assert _find(todos, "improve the index").group == "NEXT DRAFT › #plan"
    assert _find(todos, "Question about the index").group == "OPEN Q"
    # A heading resets groups; the URL under LINKS creates nothing.
    assert _find(todos, "review sample-writer").group is None
    assert todos.items[-1].text == "child of own link"


def test_plan_links_inherit_nearest_scope_first() -> None:
    todos = parse_todos(SAMPLE, PLANS)
    assert _find(todos, "Send the diagram").plans == ("release-kit",)
    assert _find(todos, "add diagram labels").plans == ("reader-ui",)
    assert _find(todos, "review sample-writer").plans == ("release-kit",)  # from the heading
    assert _find(todos, "share the draft").plans == ("reader-ui",)  # the group line wins
    assert _find(todos, "sort by title?").plans == ("release-kit",)
    assert _find(todos, "own link wins").plans == ("archive-demo",)
    assert _find(todos, "child of own link").plans == ("archive-demo",)
    assert _find(todos, "collect format examples").plans == ()
    assert _find(todos, "Send the diagram").links == ("2030-01-08 Planning",)


@pytest.mark.parametrize(
    "line, expected",
    [
        ("- [ ] a [[release-kit]]", ("release-kit",)),
        ("- [ ] a [[release-kit|NI]]", ("release-kit",)),
        ("- [ ] a [[agops/plans/active/release-kit|x]]", ("release-kit",)),
        ("- [ ] a [[agops/plans/archive/ws/release-kit]]", ("release-kit",)),
        ("- [ ] a [[release-kit#Tasks]]", ("release-kit",)),
        ("- [ ] a [plan](agops/plans/active/release-kit.md)", ("release-kit",)),
        ("- [ ] a ![[release-kit]]", ()),
        ("- [ ] a [[docs/release-kit]]", ()),
        ("- [ ] a [[unknown-plan]]", ()),
    ],
)
def test_plan_link_forms(line: str, expected: tuple[str, ...]) -> None:
    assert parse_todos(line, PLANS).items[0].plans == expected


def test_tags_ignore_refs_numbers_and_urls() -> None:
    item = parse_todos(
        "- [ ] fix repo#105 and #123 see https://x.io/a#frag `#code` #sec-net-inc #č-tag", PLANS
    ).items[0]
    assert item.tags == ("sec-net-inc", "č-tag")


def test_frontmatter_crlf_and_custom_inbox() -> None:
    text = "---\ntitle: x\n---\r\n## Neu\r\n- [X] done\r\n- [ ] new\r\n"
    todos = parse_todos(text, PLANS, inbox="neu")
    assert [(item.state, item.in_inbox) for item in todos.items] == [
        ("done", True),
        ("open", True),
    ]


def test_heading_link_and_display_text() -> None:
    todos = parse_todos(SAMPLE, PLANS, file="Todo/ALL.md")
    share = _find(todos, "share the draft")
    # The heading holds a link, so Obsidian has no stable anchor: link the file only.
    assert heading_link("Todo/ALL.md", share) == "[[Todo/ALL|ALL › Platform › #release #docs]]"
    writing = _find(todos, "check heading numbers")
    assert heading_link("Todo/ALL.md", writing) == "[[Todo/ALL#Writing|ALL › Writing]]"
    unsafe = parse_todos("## Net [[release-kit]]\n- [ ] x\n", PLANS).items[0]
    assert heading_link("Todo/ALL.md", unsafe) == "[[Todo/ALL|ALL › Net]]"
    other = parse_todos("## Net [[Some note|alias]]\n- [ ] x\n", PLANS).items[0]
    assert heading_link("Todo/ALL.md", other) == "[[Todo/ALL|ALL › Net alias]]"
    diagram = _find(todos, "Send the diagram")
    assert display_text(diagram, "release-kit") == (
        "Send the diagram ([[2030-01-08 Planning|01-08 planning]])"
    )


def test_normalize_settings() -> None:
    assert normalize_settings(None) == (None, [])
    assert normalize_settings("Todo/ALL.md")[0] == {
        "file": "Todo/ALL.md",
        "inbox": "Inbox",
        "sweep_exclude": [],
    }
    for bad in ("/abs/ALL.md", "~/ALL.md", "../ALL.md", "Todo/ALL.txt", "a\\b.md"):
        settings, warnings = normalize_settings({"file": bad})
        assert settings is None and warnings, bad
    assert normalize_settings({"file": "x.md", "sweep_exclude": "Meetings"})[0] is None


def test_resolve_and_load_guard_the_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "Todo").mkdir(parents=True)
    (vault / "agops").mkdir()
    (vault / "Todo" / "ALL.md").write_text("- [ ] one [[release-kit]]\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("- [ ] secret\n", encoding="utf-8")
    (vault / "Todo" / "link.md").symlink_to(outside)
    (vault / "agops" / "own.md").write_text("- [ ] x\n", encoding="utf-8")

    settings = normalize_settings("Todo/ALL.md")[0]
    todos = load_todos(vault, settings, PLANS, vault / "agops")
    assert todos.file == "Todo/ALL.md" and len(todos.sha256) == 64
    assert todos.for_plan("release-kit")[0].text == "one [[release-kit]]"
    with pytest.raises(ValueError, match="symlink"):
        resolve_todo_file(vault, "Todo/link.md")
    with pytest.raises(ValueError, match="agops notes folder"):
        resolve_todo_file(vault, "agops/own.md", vault / "agops")
    with pytest.raises(FileNotFoundError):
        load_todos(vault, normalize_settings("Todo/missing.md")[0], PLANS)


def test_dates_come_from_source_links_parents_and_headings() -> None:
    text = (
        "## Inbox\n"
        "- [ ] a ([[2026-10-05 0900 Standup|10-05 standup]])\n"
        "\t- [ ] child of a\n"
        "- [ ] b ([[Team weekly#2026-09-28|09-28 weekly]])\n"
        "- [ ] c no date ([[Some note|2026-01-01 alias only]])\n"
        "## 2026-09-01\n"
        "- [ ] d under a dated heading\n"
        "- [ ] e [bad](2026-13-40.md) [link](Meetings/2026-08-17%20x.md)\n"
    )
    dates = [item.date for item in parse_todos(text, PLANS).items]
    # An invalid date is skipped; the next link's date wins over the heading's.
    assert dates == ["2026-10-05", "2026-10-05", "2026-09-28", None, "2026-09-01", "2026-08-17"]


def test_keys_are_stable_across_links_and_tags_and_unique_per_occurrence() -> None:
    one = parse_todos("- [ ] Fix the cover\n- [ ] Fix the cover\n", PLANS).items
    two = parse_todos("- [x] Fix the cover [[release-kit]] #release\n", PLANS).items
    assert one[0].key != one[1].key
    assert one[0].key == two[0].key


def test_first_seen_keeps_known_dates_and_drops_gone_items() -> None:
    todos = parse_todos("- [ ] old\n- [ ] new\n- [ ] dated ([[2026-10-05 x]])\n", PLANS)
    old, new, dated = todos.items
    seen = todos.first_seen({old.key: "2026-01-01", "gone": "2025-01-01"}, "2026-10-08")
    assert seen == {old.key: "2026-01-01", new.key: "2026-10-08"}
    assert todos.dates(seen, "2026-10-08") == ["2026-01-01", "2026-10-08", "2026-10-05"]


def test_page_links_are_kept_without_changing_plan_links_or_keys() -> None:
    text = (
        "## Inbox\n"
        "- [ ] Review the flow [[release-kit]] [flow](<../agops/docs/x/release-kit flow.html>) "
        "![[board.drawio]] [site](https://x.test/a.html) [[2026-10-05 page.html]] "
        "`[code](skip.html)`\n"
    )
    item = parse_todos(text, PLANS).items[0]
    assert item.plans == ("release-kit",)
    assert [(page.label, page.target, page.wiki) for page in item.pages] == [
        ("flow", "../agops/docs/x/release-kit flow.html", False),
        ("board.drawio", "board.drawio", True),
        ("2026-10-05 page.html", "2026-10-05 page.html", True),
    ]
    assert item.date is None  # a dated page name is not a source date
    plain = parse_todos("## Inbox\n- [ ] Review the flow [[release-kit]] flow\n", PLANS).items[0]
    linked = parse_todos(
        "## Inbox\n- [ ] Review the flow [[release-kit]] [flow](a/b.html)\n", PLANS
    ).items[0]
    assert linked.key == plain.key  # adding a page link keeps the first-seen date
    assert display_text(linked, "release-kit", drop_pages=True) == "Review the flow flow"
    assert display_text(linked, "release-kit") == "Review the flow [flow](a/b.html)"


def test_done_seen_dates_new_ticks_and_keeps_removed_ones() -> None:
    seeded = parse_todos("- [x] old\n- [ ] next\n").done_seen(None, "2026-10-01", "2026-08-01")
    assert [record["date"] for record in seeded.values()] == [None]
    seen = parse_todos("- [x] old\n- [x] next\n").done_seen(seeded, "2026-10-02", "2026-08-01")
    assert sorted(str(record["date"]) for record in seen.values()) == ["2026-10-02", "None"]
    removed = parse_todos("- [x] old\n")
    assert len(removed.done_seen(seen, "2026-10-03", "2026-08-01")) == 2
    assert len(removed.done_seen(seen, "2026-12-30", "2026-11-01")) == 1  # expired
    reopened = parse_todos("- [x] old\n- [ ] next\n")
    assert len(reopened.done_seen(seen, "2026-10-03", "2026-08-01")) == 1
