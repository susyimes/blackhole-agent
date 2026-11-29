"""Replay the 2026-08-26 Git timeout and recover eligible published worktrees."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent.unbound import reclaim_mission_worktrees
from blackhole_agent.worktree_gc_resilience import _init_repo, _make_complete_mission

STUCK = "20260825T162001Z-581c83d3"
RECOVERS = "recovers"
EDITED = "edited"


def exercise(directory: Path) -> tuple[bool, dict[str, object]]:
    repo = _init_repo(directory)

    def checkout(name: str, hour: int) -> Path:
        return _make_complete_mission(repo, name, created_at=f"2026-08-25T{hour:02}:00:00Z")

    stuck, recovers, edited = (checkout(name, hour) for name, hour in [(STUCK, 16), (RECOVERS, 15), (EDITED, 14)])
    checkout("first-peer", 13)
    failures = {STUCK, RECOVERS, EDITED}
    calls: list[tuple[str, int]] = []
    forced = False

    def runner(command: list[str], **kwargs):
        nonlocal forced
        if command[:3] == ["git", "worktree", "remove"]:
            forced |= any(flag in command for flag in ("--force", "-f"))
            name = Path(command[-1]).name
            calls.append((name, kwargs["timeout"]))
            if name in failures:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.run(command, **kwargs)

    def collect(*, dry_run: bool = False):
        calls.clear()
        report = reclaim_mission_worktrees(repo, keep_recent=0, command_runner=runner, dry_run=dry_run)
        return {
            "calls": list(calls),
            "reclaimed": [row["mission_id"] for row in report["reclaimed"]],
            "deferred": [row["mission_id"] for row in report["deferred_timeouts"]],
            "timeouts": [row["mission_id"] for row in report["errors"] if row.get("timed_out")],
        }

    first = collect()
    failures = {STUCK}
    immediate = collect()
    deferrals = repo / ".blackhole-agent/unbound/worktree-remove-deferrals.json"
    data = json.loads(deferrals.read_text(encoding="utf-8"))
    for hour, name in enumerate((STUCK, RECOVERS, EDITED)):
        data["deferrals"][name]["recorded_at"] = f"2026-08-25T{hour:02}:00:00Z"
    deferrals.write_text(json.dumps(data), encoding="utf-8")
    edit = edited / "unique.txt"
    edit.write_text("keep my work", encoding="utf-8")
    checkout("later-peer", 12)
    dry_run = collect(dry_run=True)
    due = collect()
    recovery = collect()
    observed = {"first": first, "immediate": immediate, "dry_run": dry_run, "due": due,
                "recovery": recovery, "recovered_on_disk": not recovers.exists(), "stuck_on_disk": stuck.exists(),
                "edits_preserved": edit.read_text(encoding="utf-8") == "keep my work", "forced": forced}
    passed = (
        first["timeouts"] == [STUCK, RECOVERS, EDITED]
        and first["reclaimed"] == ["first-peer"]
        and immediate["calls"] == []
        and set(immediate["deferred"]) == {STUCK, RECOVERS, EDITED}
        and dry_run["calls"] == []
        and dry_run["reclaimed"] == ["later-peer", STUCK]
        and [name for name, _ in due["calls"]] == ["later-peer", STUCK]
        and 0 < due["calls"][-1][1] < first["calls"][0][1]
        and due["timeouts"] == [STUCK]
        and due["reclaimed"] == ["later-peer"]
        and recovery["reclaimed"] == [RECOVERS]
        and not recovers.exists() and stuck.exists() and observed["edits_preserved"] and not forced
    )
    return bool(passed), observed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-wt-defer-") as temp:
        passed, observed = exercise(Path(temp))
    print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))
