"""Local data for the interactive session picker."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import session_view as sv
from .sessions import links_dir, list_links


def picker_entries(
    view: Any, panes: list[sv.Pane], records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    entries = []
    for pane in panes:
        record = sv.match_record(pane, records)
        entry = view.entry(pane, record)
        entry["link_updated_at"] = (record or {}).get("updated_at")
        entry["updated_at"] = max(
            filter(None, ((record or {}).get("updated_at"), entry.get("status_updated_at"))),
            default=None,
        )
        entries.append(entry)
    return entries


def action_entries(view: Any) -> list[dict[str, Any]]:
    pending = []
    for info in view.plans.values():
        if info.status not in sv.OPEN_STATUSES:
            continue
        blockers = list(view.blockers(info))
        if info.approval_revision is None and not blockers:
            continue
        project = next(iter(info.projects)) if len(info.projects) == 1 else None
        if info.approval_revision is not None:
            entry = sv.plan_entry(info)
            entry.update(
                pane=f"approval-{info.id}",
                project=project,
                action_text=f"Approve revision {info.approval_revision}",
                action_summary=f"Approve · {info.title}",
            )
            pending.append(entry)
        for task, title, reason in blockers:
            entry = sv.plan_entry(info)
            entry.update(
                pane=f"blocker-{len(info.id)}-{info.id}-{task}",
                project=project,
                task=task,
                task_title=title,
                action_text=f"{reason} · {title}",
                action_summary=f"Blocked · {title}",
            )
            pending.append(entry)
    return pending


def finish_actions(actions: list[dict[str, Any]]) -> None:
    for entry in actions:
        entry["next_action"] = entry.pop("action_text")


def rows(picker: Any) -> list[dict[str, Any]]:
    result = []
    action_rows = picker.action_rows
    actions = {entry["plan"] for entry in action_rows}
    source = [*picker.entries, *(e for e in picker.plan_rows if e["plan"] not in actions)]
    source.extend(action_rows)
    idle = set()
    states = getattr(picker.view, "states", {})
    for plan, info in picker.view.plans.items():
        moment = sv.local_time(info.last_activity) or sv.local_time(info.created)
        state = states.get(plan)
        if (
            info.status in sv.OPEN_STATUSES
            and moment
            and moment <= datetime.now(UTC) - timedelta(days=7)
            and not any(task.actively_claimed() for task in (state.tasks.values() if state else []))
        ):
            idle.add(plan)
    source = [
        entry for entry in source if entry.get("kind") != "plan" or entry.get("plan") not in idle
    ]
    for plan in sorted(idle):
        entry = sv.plan_entry(picker.view.plans[plan])
        blockers = list(picker.view.blockers(picker.view.plans[plan]))
        if blockers:
            entry["next_action"] = "; ".join(f"{reason}: {title}" for _, title, reason in blockers)
        source.append(entry)
    for original in source:
        plan = original.get("plan")
        if (
            original.get("kind") == "plan"
            and plan
            and getattr(picker.view.plans.get(plan), "status", None) == "parked"
        ):
            continue
        entry = dict(original)
        status = entry.get("agent_status")
        if plan in idle and entry.get("kind") == "plan":
            bucket = "Review idle"
        elif entry["pane"].startswith(("approval-", "blocker-")) or status == "Action Required":
            bucket = "Needs you"
        elif status in {"Working", "Thinking", "Starting"}:
            bucket = "Working"
        elif entry.get("kind") == "plan":
            bucket = "Plans"
        else:
            bucket = "Idle"
        summary = entry.get("name") or entry.get("plan") or ""
        if bucket == "Needs you" and entry.get("kind") == "plan":
            summary = entry.get("action_summary") or summary
        entry.update(
            bucket=bucket,
            summary=summary,
            updated=(
                entry.get("updated_at")
                or (entry.get("checkpoint") or {}).get("at")
                or entry.get("last_activity")
                or entry.get("created")
            ),
        )
        result.append(entry)
    return result


def pin_key(entry: dict[str, Any]) -> str | None:
    if entry.get("kind") == "plan" and entry.get("plan"):
        return f"plan:{entry['plan']}"
    if entry.get("agent") and entry.get("session"):
        return f"agent:{entry['agent']}:{entry['session']}"
    return None


def _pins_path() -> Path:
    return links_dir().parent / "picker-pins.json"


def load_pins() -> set[str]:
    try:
        data = json.loads(_pins_path().read_text(encoding="utf-8"))
        return {x for x in data if isinstance(x, str)} if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def save_pins(pins: set[str]) -> None:
    path = _pins_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".picker-pins-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(sorted(pins), stream)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _signature(picker: Any, panes: list[sv.Pane]) -> tuple[Any, ...]:
    def directories(folder: Path) -> tuple[Any, ...]:
        try:
            paths = [
                folder,
                *(p for p in folder.glob("*/*/*") if p.is_dir()),
                *(p for p in folder.glob("*/*") if p.is_dir()),
                *(p for p in folder.glob("*") if p.is_dir()),
            ]
            return tuple(sorted((str(p), p.stat().st_mtime_ns) for p in paths if p.exists()))
        except OSError:
            return ()

    try:
        links_mtime = links_dir().stat().st_mtime_ns
    except OSError:
        links_mtime = None

    states = sv.claude_states()
    pane_state = tuple(
        (
            p.pane,
            p.target,
            p.window,
            p.command,
            p.cwd,
            p.name,
            p.agent,
            p.session,
            p.link_session,
            sv.pane_status(p, states),
        )
        for p in panes
    )
    return (
        pane_state,
        links_mtime,
        directories(picker.hub.root / "memory" / "events"),
    )


def poll_local(picker: Any) -> bool:
    output = sv.tmux("list-panes", "-a", "-F", sv.PANE_FORMAT, runner=picker.runner)
    if output is None:
        return False
    panes = sv.agent_panes(sv.parse_panes(output))
    signature = _signature(picker, panes)
    previous = getattr(picker, "_local_signature", None)
    picker._local_signature = signature
    if previous is None:
        # Compare with the already loaded panes, so the first tick sees changes too.
        if tuple(picker.panes.values()) == tuple(panes):
            return False
    elif previous == signature:
        return False
    if previous is not None and previous[1:] == signature[1:]:
        old = {entry["pane"]: entry for entry in picker.entries}
        prior_panes = list(picker.panes.values())

        def identity(p: sv.Pane) -> tuple[Any, ...]:
            return p.pane, p.agent, p.session, p.cwd, p.link_session

        if list(map(identity, prior_panes)) == list(map(identity, panes)):
            states = sv.claude_states()
            for pane in panes:
                status, updated, verified = sv.pane_status(pane, states)
                entry = old[pane.pane]
                link_time = entry.get("link_updated_at")
                entry.update(
                    name=pane.name,
                    target=pane.target,
                    agent_status=status,
                    status_updated_at=updated,
                    status_verified=verified,
                    updated_at=max(filter(None, (link_time, updated)), default=None),
                )
            picker.panes = {p.pane: p for p in panes}
            picker.attention = picker.attention_items()
            return True
    view = sv.SessionView(picker.hub, picker.runner)
    records = list_links()
    panes = [p for p in panes if sv.PANE_ID.match(p.pane)]
    entries = picker_entries(view, panes, records)
    plans = view.plan_entries(e["plan"] for e in entries if e["plan"])
    actions = action_entries(view)
    view.enrich([*entries, *plans, *actions], cache_docs=True, overview=True)
    finish_actions(actions)
    picker.action_rows = actions
    picker.view, picker.panes = view, {p.pane: p for p in panes}
    picker.entries, picker.plan_rows = entries, plans
    picker.rows = [*entries, *([None, *plans] if plans else [])]
    picker.attention = picker.attention_items()
    return True
