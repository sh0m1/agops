from __future__ import annotations

import json
from pathlib import Path

import yaml

from agops.state import load_plan, load_state, load_yaml

PLAN = """id: example-plan
title: Example plan
goal: Check the loader.
tasks:
  - id: first
    title: First task
    read_only: true
    depends_on: []
    note: "quoted: value"
"""


def write_revision(root: Path, number: int, text: str) -> None:
    revisions = root / "memory" / "plans" / "example-plan" / "revisions"
    revisions.mkdir(parents=True, exist_ok=True)
    (revisions / f"{number:04d}.yaml").write_text(text, encoding="utf-8")


def write_event(root: Path, name: str, kind: str, payload: dict) -> None:
    directory = root / "memory" / "events" / "2026" / "12" / "02"
    directory.mkdir(parents=True, exist_ok=True)
    event = {
        "id": name,
        "type": kind,
        "plan_id": "example-plan",
        "actor": "tester",
        "session": "s1",
        "occurred_at": "2026-12-02T10:00:00+00:00",
        "payload": payload,
    }
    (directory / f"{name}.json").write_text(json.dumps(event), encoding="utf-8")


def test_load_yaml_matches_safe_load() -> None:
    assert load_yaml(PLAN) == yaml.safe_load(PLAN)
    assert load_yaml("") == yaml.safe_load("")


def test_load_plan_cache_returns_independent_copies(tmp_path: Path) -> None:
    write_revision(tmp_path, 1, PLAN)
    first = load_plan(tmp_path, "example-plan")
    assert first == yaml.safe_load(PLAN)
    first["tasks"][0]["title"] = "changed"
    first["extra"] = True
    second = load_plan(tmp_path, "example-plan")
    assert second == yaml.safe_load(PLAN)


def test_load_plan_sees_new_revision_and_edited_file(tmp_path: Path) -> None:
    write_revision(tmp_path, 1, PLAN)
    assert load_plan(tmp_path, "example-plan")["title"] == "Example plan"
    write_revision(tmp_path, 2, PLAN.replace("Example plan", "Second revision"))
    assert load_plan(tmp_path, "example-plan")["title"] == "Second revision"
    assert load_plan(tmp_path, "example-plan", revision=1)["title"] == "Example plan"
    write_revision(tmp_path, 2, PLAN.replace("Example plan", "Edited in place longer"))
    assert load_plan(tmp_path, "example-plan")["title"] == "Edited in place longer"


def test_load_state_cache_is_independent_and_sees_new_events(tmp_path: Path) -> None:
    write_event(tmp_path, "a-001", "plan_approved", {"revision": 1})
    state = load_state(tmp_path)
    assert state.plans["example-plan"].approved_revision == 1
    assert not state.plans["example-plan"].cancelled
    state.plans["example-plan"].cancelled = True
    state.plan("other")
    again = load_state(tmp_path)
    assert not again.plans["example-plan"].cancelled
    assert "other" not in again.plans
    write_event(tmp_path, "a-002", "plan_cancelled", {})
    assert load_state(tmp_path).plans["example-plan"].cancelled
    # An event that sorts before the last one is seen too (the file count changes).
    write_event(tmp_path, "a-000", "plan_approved", {"revision": 7})
    assert load_state(tmp_path).plans["example-plan"].approved_revision == 1
