"""Local data for the interactive session picker."""

from __future__ import annotations

import json
import os
import tempfile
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
        entry["updated_at"] = (record or {}).get("updated_at")
        entries.append(entry)
    return entries


def rows(picker: Any) -> list[dict[str, Any]]:
    result = []
    actions = getattr(picker.view, "_picker_actions", None)
    if actions is None:
        actions = {}
        pending = []
        for info in picker.view.plans.values():
            if info.status not in sv.OPEN_STATUSES:
                continue
            blockers = list(picker.view.blockers(info))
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
                actions.setdefault(info.id, []).append(entry)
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
                actions.setdefault(info.id, []).append(entry)
        if pending:
            picker.view.enrich(pending, cache_docs=True, overview=True)
            for entry in pending:
                entry["next_action"] = entry.pop("action_text")
        picker.view._picker_actions = actions
    source = [*picker.entries, *(e for e in picker.plan_rows if e["plan"] not in actions)]
    source.extend(e for group in actions.values() for e in group)
    for original in source:
        entry = dict(original)
        status = entry.get("agent_status")
        if entry["pane"].startswith(("approval-", "blocker-")) or status == "Action Required":
            bucket = "Needs you"
        elif status in {"Working", "Thinking", "Starting"}:
            bucket = "Working"
        elif status == "Ready":
            bucket = "Ready"
        else:
            bucket = "Other"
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
            p.codex_heading[1] if p.agent == "codex" else None,
        )
        for p in panes
    )
    return (
        pane_state,
        links_dir().stat().st_mtime_ns if links_dir().exists() else None,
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
            for pane in panes:
                old[pane.pane].update(
                    name=pane.name,
                    target=pane.target,
                    agent_status=pane.codex_heading[1] if pane.agent == "codex" else None,
                )
            picker.panes = {p.pane: p for p in panes}
            picker.attention = picker.attention_items()
            return True
    view = sv.SessionView(picker.hub, picker.runner)
    records = list_links()
    panes = [p for p in panes if sv.PANE_ID.match(p.pane)]
    entries = picker_entries(view, panes, records)
    plans = view.plan_entries(e["plan"] for e in entries if e["plan"])
    view.enrich([*entries, *plans], cache_docs=True, overview=True)
    picker.view, picker.panes = view, {p.pane: p for p in panes}
    picker.entries, picker.plan_rows = entries, plans
    picker.rows = [*entries, *([None, *plans] if plans else [])]
    picker.attention = picker.attention_items()
    return True
