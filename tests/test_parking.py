from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from conftest import project

from agops.hub import Hub
from agops.state import load_state


def test_park_resume_preserves_active_and_draft(hub_repo: Path, plan_file: Path) -> None:
    hub = Hub(hub_repo)
    hub.draft_plan(plan_file, "agent", "draft")
    hub.park_plan("shared-plan", "waiting")
    assert hub.list_plans()[0]["status"] == "parked"
    with pytest.raises(ValueError, match="parked"):
        hub.approve_plan("shared-plan")
    hub.resume_plan("shared-plan")
    assert hub.list_plans()[0]["status"] == "draft"
    hub.approve_plan("shared-plan")
    hub.park_plan("shared-plan", "waiting again")
    assert hub.ready_tasks("shared-plan") == []
    hub.resume_plan("shared-plan")
    assert hub.list_plans()[0]["status"] == "active"
    assert hub.ready_tasks("shared-plan")
    assert load_state(hub_repo).plans["shared-plan"].park_reason is None


def test_park_blocks_live_claim(hub_repo: Path, plan_file: Path, tmp_path: Path) -> None:
    hub = Hub(hub_repo)
    hub.draft_plan(plan_file, "agent", "draft")
    hub.approve_plan("shared-plan")
    worktree = project(tmp_path / "work")
    hub.claim_task("shared-plan", "first", "agent", "session", worktree)
    with pytest.raises(ValueError, match="active task claims"):
        hub.park_plan("shared-plan", "waiting")
    hub.release_task("shared-plan", "first", "agent", "session")
    hub.park_plan("shared-plan", "waiting")
    with pytest.raises(ValueError, match="not active"):
        hub.claim_task("shared-plan", "first", "agent", "session", worktree)


def test_concurrent_parks_only_one_succeeds(hub_repo: Path, plan_file: Path) -> None:
    hub = Hub(hub_repo)
    hub.draft_plan(plan_file, "agent", "draft")

    def park() -> bool:
        try:
            hub.park_plan("shared-plan", "waiting")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: park(), range(2))) == [False, True]
