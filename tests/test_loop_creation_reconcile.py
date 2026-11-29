"""Tests for interrupted mission-creation reconciliation at loop startup."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from blackhole_agent.loop_creation_reconcile import (
    INTERRUPTED_EVENT,
    orphan_inventory_path,
    reconcile_interrupted_creations,
)
from blackhole_agent.unbound import (
    continuous_loop_events_path,
    load_mission,
    mission_root,
    run_continuous_loop,
    save_mission,
)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    repo, parent = tmp_path / "repo", tmp_path / "worktrees"
    repo.mkdir()
    parent.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    for key in ("HOME", "USERPROFILE", "TEMP", "TMP"):
        monkeypatch.setenv(key, str(scratch))
    git(repo, "init", "-qb", "main")
    (repo / "seed.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(repo, "add", "seed.py")
    git(repo, "-c", "user.name=Blackhole Test", "-c", "user.email=blackhole@example.invalid", "commit", "-qm", "seed")
    return repo, parent


def add_orphan_worktree(repo: Path, parent: Path, mission_id: str) -> tuple[Path, str]:
    branch = f"unbound/autonomous-genesis-{mission_id[-8:]}"
    workspace = parent / mission_id
    git(repo, "worktree", "add", "-b", branch, str(workspace), "main")
    return workspace, branch


def read_events(repo: Path) -> list[dict]:
    path = continuous_loop_events_path(repo)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_stateless_worktree_is_recorded_once_and_preserved(repository):
    repo, parent = repository
    mission_id = "20260910T191600Z-deadbeef"
    workspace, branch = add_orphan_worktree(repo, parent, mission_id)
    report = reconcile_interrupted_creations(repo, worktree_parent=parent)
    assert report["ok"] and report["scanned"] == 1
    (entry,) = report["new_orphans"]
    assert entry["mission_id"] == mission_id
    assert entry["branch"] == branch
    assert entry["git_registered"] is True
    inventory_path = orphan_inventory_path(repo)
    inventory_before = inventory_path.read_bytes()
    assert json.loads(inventory_before)["orphans"] == [entry]
    second = reconcile_interrupted_creations(repo, worktree_parent=parent)
    assert second["new_orphans"] == []
    assert second["known_orphans"] == 1
    assert inventory_path.read_bytes() == inventory_before
    (event,) = [event for event in read_events(repo) if event["event"] == INTERRUPTED_EVENT]
    assert event["workspace"] == str(workspace)
    assert workspace.is_dir() and branch in git(repo, "branch", "--list", branch)


def test_registered_mission_worktree_is_untouched(repository):
    repo, parent = repository
    workspace, _branch = add_orphan_worktree(repo, parent, "20260912T000000Z-livebeef")
    state_dir = mission_root(repo) / "missions" / "20260912T000000Z-livebeef"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text("{}", encoding="utf-8")

    report = reconcile_interrupted_creations(repo, worktree_parent=parent)

    assert report["registered_skipped"] == 1
    assert report["new_orphans"] == []
    assert not orphan_inventory_path(repo).exists()
    assert read_events(repo) == []
    assert workspace.is_dir()


def test_empty_or_missing_worktree_parent_is_a_noop(repository):
    repo, parent = repository
    for path in (parent, parent / "absent"):
        report = reconcile_interrupted_creations(repo, worktree_parent=path)
        assert report["ok"] and report["scanned"] == 0 and report["new_orphans"] == []
    assert not orphan_inventory_path(repo).exists()


def test_loop_startup_reconciles_interrupted_creation_before_next_mission(repository):
    repo, worktrees = repository
    orphan_workspace, orphan_branch = add_orphan_worktree(repo, worktrees, "20260910T191600Z-deadbeef")

    def completing_runner(state_path, **kwargs):
        state = load_mission(state_path)
        state.status = "complete"
        save_mission(state_path, state)
        return 0

    result = run_continuous_loop(
        repo_path=repo,
        max_missions=1,
        resume_latest=False,
        worktree_parent=worktrees,
        mission_runner=completing_runner,
        interval_waiter=lambda seconds, stop_path: False,
    )

    assert result == 0
    inventory = json.loads(orphan_inventory_path(repo).read_text(encoding="utf-8"))
    assert [item["mission_id"] for item in inventory["orphans"]] == ["20260910T191600Z-deadbeef"]
    assert inventory["orphans"][0]["branch"] == orphan_branch
    events = read_events(repo)
    interrupted = [e for e in events if e["event"] == INTERRUPTED_EVENT]
    assert len(interrupted) == 1
    assert interrupted[0]["workspace"] == str(orphan_workspace)
    started = next(e for e in events if e["event"] == "continuous_loop.started")
    assert started["interrupted_creations_reconciled"] == 1
    assert orphan_workspace.is_dir()


def _worktree_admin(workspace: Path) -> Path:
    gitfile = (workspace / ".git").read_text(encoding="utf-8")
    return Path(gitfile.split("gitdir:", 1)[1].strip())


def _worktree_block(repo: Path, workspace: Path) -> str:
    for block in git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        if block.startswith("worktree ") and Path(block.partition("\n")[0][9:]) == workspace:
            return block
    return ""


def test_missing_initializing_registration_is_released_and_branch_stays(repository):
    repo, parent = repository
    missing, missing_branch = add_orphan_worktree(repo, parent, "20260910T111645Z-2594c2eb")
    kept, kept_branch = add_orphan_worktree(repo, parent, "20261029T000000Z-keeplock")
    held, held_branch = add_orphan_worktree(repo, parent, "20261029T000000Z-holdlock")
    (_worktree_admin(missing) / "locked").write_text("initializing\n", encoding="utf-8")
    shutil.rmtree(missing)
    for workspace in (kept, held):
        git(repo, "worktree", "lock", "--reason", "operator hold", str(workspace))
    shutil.rmtree(held)

    report = reconcile_interrupted_creations(repo, worktree_parent=parent)
    again = reconcile_interrupted_creations(repo, worktree_parent=parent)

    assert [item["mission_id"] for item in report["released_registrations"]] == ["20260910T111645Z-2594c2eb"]
    assert again["released_registrations"] == []
    assert not _worktree_block(repo, missing)
    assert kept.is_dir()
    assert not missing.exists()
    assert not held.exists()
    for branch in (missing_branch, kept_branch, held_branch):
        assert branch in git(repo, "branch", "--list", branch)
    for workspace in (kept, held):
        assert "locked operator hold" in _worktree_block(repo, workspace)
    (event,) = [event for event in read_events(repo) if event["event"] == "continuous_loop.initializing_registration_released"]
    assert event["branch"] == missing_branch


def test_present_initializing_lock_is_not_removed(repository):
    repo, parent = repository
    workspace, _branch = add_orphan_worktree(repo, parent, "20260910T111645Z-2594c2eb")
    (_worktree_admin(workspace) / "locked").write_text("initializing\n", encoding="utf-8")

    report = reconcile_interrupted_creations(repo, worktree_parent=parent)

    assert report["released_registrations"] == []
    assert workspace.is_dir()
    assert "locked initializing" in _worktree_block(repo, workspace)
