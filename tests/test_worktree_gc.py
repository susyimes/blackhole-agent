"""Tests for mission-worktree reclamation (hermetic; throwaway git repos)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from blackhole_agent.unbound import (
    PublicationResult,
    UnboundMission,
    continuous_loop_events_path,
    continuous_loop_state_path,
    mission_root,
    reclaim_mission_worktrees,
    run_continuous_loop,
    save_mission,
)

DEFAULT_OUTPUT_DIR = Path(".blackhole-agent/unbound")


def _git(repo: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return (completed.stdout or "").strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "gc@test.local")
    _git(repo, "config", "user.name", "GC Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "seed")
    return repo


def _make_mission(
    repo: Path,
    mission_id: str,
    *,
    status: str,
    created_at: str,
    milestone: bool = True,
    merge_into_main: bool = True,
) -> Path:
    """Create a real mission worktree + durable state under the repo."""

    parent = repo.parent / f".{repo.name}-unbound-worktrees"
    parent.mkdir(exist_ok=True)
    workspace = parent / mission_id
    branch = f"unbound/test-{mission_id}"
    _git(repo, "worktree", "add", "-b", branch, str(workspace), "main")
    base_head = _git(workspace, "rev-parse", "HEAD")
    head = base_head
    if milestone:
        (workspace / f"{mission_id}.txt").write_text("milestone\n", encoding="utf-8")
        _git(workspace, "add", ".")
        _git(workspace, "commit", "-m", f"milestone {mission_id}")
        head = _git(workspace, "rev-parse", "HEAD")
    if milestone and merge_into_main:
        _git(repo, "merge", "--ff-only", head)
    mission_dir = mission_root(repo, DEFAULT_OUTPUT_DIR) / "missions" / mission_id
    state = UnboundMission(
        schema_version=1,
        mission_id=mission_id,
        created_at=created_at,
        updated_at=created_at,
        repo_path=str(repo),
        workspace_path=str(workspace),
        branch=branch,
        target_branch="main",
        goal="test goal",
        done_when="test done",
        status=status,
        stage="execution",
        base_head=base_head,
        last_milestone_head=head,
    )
    save_mission(mission_dir / "state.json", state)
    return workspace


def test_reclaims_only_published_complete_missions(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    published = _make_mission(repo, "m1-published", status="complete", created_at="2026-01-01T00:00:00Z")
    active = _make_mission(repo, "m2-active", status="active", created_at="2026-01-02T00:00:00Z")
    blocked = _make_mission(repo, "m3-blocked", status="blocked", created_at="2026-01-03T00:00:00Z")
    unpublished = _make_mission(
        repo,
        "m4-unpublished",
        status="complete",
        created_at="2026-01-04T00:00:00Z",
        merge_into_main=False,
    )

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["scanned"] == 4
    assert [item["mission_id"] for item in report["reclaimed"]] == ["m1-published"]
    assert report["reclaimed"][0]["removed"] is True
    assert report["force_removal"] is False
    remove_command = report["reclaimed"][0]["remove_command"]
    assert remove_command[:3] == ["git", "worktree", "remove"]
    assert "--force" not in remove_command
    assert "-f" not in remove_command
    assert not published.exists()
    assert active.exists()
    assert blocked.exists()
    assert unpublished.exists()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m2-active"] == "status_active"
    assert kept_reasons["m3-blocked"] == "status_blocked"
    assert kept_reasons["m4-unpublished"] == "milestones_not_in_lineage"
    # The branch survives by default so milestone commits stay referenced.
    assert "unbound/test-m1-published" in _git(repo, "branch", "--list", "unbound/test-m1-published")


def test_keep_recent_preserves_newest_reclaimable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    older = _make_mission(repo, "m1-old", status="complete", created_at="2026-01-01T00:00:00Z")
    newer = _make_mission(repo, "m2-new", status="complete", created_at="2026-02-01T00:00:00Z")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=1)

    assert [item["mission_id"] for item in report["reclaimed"]] == ["m1-old"]
    assert not older.exists()
    assert newer.exists()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m2-new"] == "keep_recent"


def test_dry_run_removes_nothing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m1", status="complete", created_at="2026-01-01T00:00:00Z")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0, dry_run=True)

    assert report["dry_run"] is True
    assert [item["mission_id"] for item in report["reclaimed"]] == ["m1"]
    assert report["reclaimed"][0]["removed"] is False
    assert workspace.exists()


def test_unique_uncommitted_file_is_kept(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m1", status="complete", created_at="2026-01-01T00:00:00Z")
    (workspace / "stray.txt").write_text("leftover\n", encoding="utf-8")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["reclaimed"] == []
    assert workspace.exists()
    assert (workspace / "stray.txt").read_text(encoding="utf-8") == "leftover\n"
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m1"] == "unique_or_uncommitted_work"


@pytest.mark.parametrize("relative", [False, True])
def test_resume_between_directory_move_and_git_registration_update(tmp_path: Path, relative: bool) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "config", "worktree.useRelativePaths", str(relative).lower())
    (repo / ".gitignore").write_bytes(b".blackhole-agent/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore mission evidence")
    tree = _make_mission(repo, "torn", status="complete", created_at="2026-01-01")
    if relative and Path((tree / ".git").read_text().strip().removeprefix("gitdir: ")).is_absolute():
        pytest.skip("installed Git creates absolute worktree links")
    unrelated = tmp_path / "other-checkout"
    _git(repo, "worktree", "add", "--detach", str(unrelated), "main")
    (unrelated / ".git").rename(unrelated / "original-marker")
    (unrelated / ".git").write_bytes(b"gitdir: unrelated-missing-registration\n")
    record = mission_root(repo) / "missions" / tree.name
    name = Path(".blackhole-agent/rollback.bin")
    (tree / name).parent.mkdir()
    (tree / name).write_bytes(b"latest\0")
    earlier = record / "worktree-evidence" / "earlier" / name
    earlier.parent.mkdir(parents=True)
    earlier.write_bytes(b"earlier\0")
    parked = tmp_path / ".repo-retiring-worktrees" / tree.name
    parked.parent.mkdir()
    tree.rename(parked)  # The filesystem move survived, the gitdir backlink still names tree.
    before = _git(repo, "worktree", "list", "--porcelain")
    preview = reclaim_mission_worktrees(repo, keep_recent=3, dry_run=True)
    assert _git(repo, "worktree", "list", "--porcelain") == before
    assert [item["mission_id"] for item in preview["reclaimed"]] == ["torn"]
    report = reclaim_mission_worktrees(repo, keep_recent=3)
    assert [item["mission_id"] for item in report["reclaimed"]] == ["torn"], report
    assert sorted(p.read_bytes() for p in earlier.parents[2].rglob("rollback.bin")) == [b"earlier\0", b"latest\0"]
    assert not parked.exists() and not tree.exists()
    assert "branch refs/heads/unbound/test-torn" not in _git(repo, "worktree", "list", "--porcelain")
    assert (unrelated / ".git").read_bytes() == b"gitdir: unrelated-missing-registration\n"


def test_delete_branches_removes_merged_branch_only(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _make_mission(repo, "m1", status="complete", created_at="2026-01-01T00:00:00Z")

    report = reclaim_mission_worktrees(
        repo,
        ancestor_refs=("main",),
        keep_recent=0,
        delete_branches=True,
    )

    assert report["reclaimed"][0]["branch_deleted"] is True
    assert _git(repo, "branch", "--list", "unbound/test-m1") == ""


def _detach_gitdir(repo: Path, workspace: Path) -> None:
    import shutil

    gitdir = workspace / ".git"
    if gitdir.is_dir():
        shutil.rmtree(gitdir)
    elif gitdir.exists():
        gitdir.unlink()
    subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True, check=False)


def test_stale_directory_matching_published_tree_is_reclaimed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    stale = _make_mission(repo, "m1-stale", status="complete", created_at="2026-01-01T00:00:00Z")
    live = _make_mission(repo, "m2-live", status="complete", created_at="2026-01-02T00:00:00Z")
    _detach_gitdir(repo, stale)

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["errors"] == []
    stale_entry = next(item for item in report["reclaimed"] if item["mission_id"] == "m1-stale")
    assert stale_entry["stale_not_a_working_tree"] is True
    assert "--force" not in stale_entry["remove_command"]
    assert not stale.exists()
    assert not live.exists()


def test_stale_directory_with_unique_file_is_kept(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    stale = _make_mission(repo, "m1-stale", status="complete", created_at="2026-01-01T00:00:00Z")
    _detach_gitdir(repo, stale)
    (stale / "STALE.txt").write_text("leftover\n", encoding="utf-8")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["errors"] == []
    assert report["reclaimed"] == []
    assert stale.exists()
    assert (stale / "STALE.txt").read_text(encoding="utf-8") == "leftover\n"
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m1-stale"] == "stale_directory_has_unique_work"


def test_missing_workspace_is_pruned_from_registry(tmp_path: Path) -> None:
    import shutil

    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m1", status="complete", created_at="2026-01-01T00:00:00Z")
    shutil.rmtree(workspace)

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert [item["mission_id"] for item in report["pruned_missing"]] == ["m1"]
    assert workspace.as_posix() not in _git(repo, "worktree", "list", "--porcelain")


def test_unreadable_state_is_kept_and_reported(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    mission_dir = mission_root(repo, DEFAULT_OUTPUT_DIR) / "missions" / "m1-broken"
    mission_dir.mkdir(parents=True)
    (mission_dir / "state.json").write_text("{not json", encoding="utf-8")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True
    assert report["reclaimed"] == []
    assert report["kept"][0]["mission_id"] == "m1-broken"
    assert report["kept"][0]["reason"].startswith("unreadable_state")


def test_continuous_loop_runs_worktree_gc_after_publication(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    calls: list[dict[str, object]] = []

    def mission_creator(**kwargs) -> Path:
        _make_mission(
            repo,
            "loop-m1",
            status="active",
            created_at="2026-01-01T00:00:00Z",
            milestone=False,
        )
        return mission_root(repo, DEFAULT_OUTPUT_DIR) / "missions" / "loop-m1" / "state.json"

    def mission_runner(state_path: Path, **kwargs) -> int:
        state_file = Path(state_path)
        payload = json.loads(state_file.read_text(encoding="utf-8"))
        payload["status"] = "complete"
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        return 0

    def lineage_publisher(repo_path: Path, commit_sha: str, remote: str, branch: str, **kwargs) -> PublicationResult:
        return PublicationResult(
            ok=True,
            commit_sha=commit_sha,
            remote=remote,
            branch=branch,
            remote_before="",
            remote_after=commit_sha,
            error="",
            command=(),
        )

    def worktree_reclaimer(repo_path: Path, **kwargs) -> dict[str, object]:
        calls.append({"repo_path": Path(repo_path), **kwargs})
        return {
            "ok": True,
            "scanned": 1,
            "reclaimed": [{"mission_id": "loop-m1", "removed": True}],
            "kept": [],
            "errors": [],
            "pruned_missing": [],
            "ancestor_refs": list(kwargs.get("ancestor_refs") or ()),
        }

    exit_code = run_continuous_loop(
        repo_path=repo,
        kernel="grok",
        publish_remote="origin",
        max_missions=1,
        wait_first=False,
        resume_latest=False,
        worktree_gc_keep_recent=2,
        mission_creator=mission_creator,
        mission_runner=mission_runner,
        lineage_publisher=lineage_publisher,
        worktree_reclaimer=worktree_reclaimer,
        interval_waiter=lambda seconds, stop_path: False,
    )

    assert exit_code == 0
    assert len(calls) == 1, calls
    assert calls[0]["keep_recent"] == 2
    assert "main" in tuple(calls[0]["ancestor_refs"])
    assert "origin/main" in tuple(calls[0]["ancestor_refs"])

    loop_state = json.loads(continuous_loop_state_path(repo, DEFAULT_OUTPUT_DIR).read_text(encoding="utf-8"))
    assert loop_state["worktree_gc_count"] == 1
    assert loop_state["worktree_reclaimed_count"] == 1
    assert loop_state["last_worktree_gc_error"] == ""

    events = [
        json.loads(line)
        for line in continuous_loop_events_path(repo, DEFAULT_OUTPUT_DIR)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    gc_events = [event for event in events if event["event"] == "continuous_loop.worktree_gc"]
    assert len(gc_events) == 1
    assert gc_events[0]["trigger"] == "publication"
    assert gc_events[0]["reclaimed_ids"] == ["loop-m1"]


def test_continuous_loop_gc_failure_never_breaks_the_loop(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    def mission_creator(**kwargs) -> Path:
        _make_mission(repo, "loop-m1", status="active", created_at="2026-01-01T00:00:00Z", milestone=False)
        return mission_root(repo, DEFAULT_OUTPUT_DIR) / "missions" / "loop-m1" / "state.json"

    def mission_runner(state_path: Path, **kwargs) -> int:
        state_file = Path(state_path)
        payload = json.loads(state_file.read_text(encoding="utf-8"))
        payload["status"] = "complete"
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        return 0

    def lineage_publisher(repo_path: Path, commit_sha: str, remote: str, branch: str, **kwargs) -> PublicationResult:
        return PublicationResult(
            ok=True,
            commit_sha=commit_sha,
            remote=remote,
            branch=branch,
            remote_before="",
            remote_after=commit_sha,
            error="",
            command=(),
        )

    def broken_reclaimer(repo_path: Path, **kwargs) -> dict[str, object]:
        raise RuntimeError("gc exploded")

    exit_code = run_continuous_loop(
        repo_path=repo,
        kernel="grok",
        publish_remote="origin",
        max_missions=1,
        wait_first=False,
        resume_latest=False,
        mission_creator=mission_creator,
        mission_runner=mission_runner,
        lineage_publisher=lineage_publisher,
        worktree_reclaimer=broken_reclaimer,
        interval_waiter=lambda seconds, stop_path: False,
    )

    assert exit_code == 0
    loop_state = json.loads(continuous_loop_state_path(repo, DEFAULT_OUTPUT_DIR).read_text(encoding="utf-8"))
    assert loop_state["worktree_gc_count"] == 0
    assert loop_state["last_worktree_gc_error"] == "gc exploded"
    events = [
        json.loads(line)
        for line in continuous_loop_events_path(repo, DEFAULT_OUTPUT_DIR)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert any(event["event"] == "continuous_loop.worktree_gc_failed" for event in events)


def test_local_lineage_is_not_enough_when_remote_is_behind(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    bare = tmp_path / "origin.git"
    _git(repo, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "HEAD:main")
    published = _make_mission(repo, "m-pushed", status="complete", created_at="2026-01-01T00:00:00Z")
    _git(repo, "push", "origin", "HEAD:main")
    withheld = _make_mission(repo, "m-local", status="complete", created_at="2026-01-02T00:00:00Z")

    report = reclaim_mission_worktrees(
        repo,
        ancestor_refs=("main", "origin/main"),
        keep_recent=0,
    )

    assert report["ok"] is True, report
    assert not published.exists()
    assert withheld.exists()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m-local"] == "commits_not_in_remote_lineage"
    remove_command = report["reclaimed"][0]["remove_command"]
    assert "--force" not in remove_command


def test_unmerged_branch_commit_is_kept(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m1", status="complete", created_at="2026-01-01T00:00:00Z")
    (workspace / "later.txt").write_text("not published\n", encoding="utf-8")
    _git(workspace, "add", "later.txt")
    _git(workspace, "commit", "-m", "unpublished follow-up")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert workspace.exists()
    assert (workspace / "later.txt").is_file()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m1"] == "commits_not_in_lineage"


def test_ignored_secret_is_kept_and_pycache_is_not(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    secret = _make_mission(repo, "m-secret", status="complete", created_at="2026-01-01T00:00:00Z")
    (secret / ".gitignore").write_text("__pycache__/\n.env\n", encoding="utf-8")
    _git(secret, "add", ".gitignore")
    _git(secret, "commit", "-m", "ignore caches and env")
    _git(repo, "merge", "--ff-only", _git(secret, "rev-parse", "HEAD"))
    cache = _make_mission(repo, "m-cache", status="complete", created_at="2026-01-02T00:00:00Z")
    (secret / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    cache_dir = cache / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "mod.pyc").write_bytes(b"\x00pyc")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert secret.exists()
    assert (secret / ".env").read_text(encoding="utf-8") == "TOKEN=secret\n"
    assert not cache.exists()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m-secret"] == "unique_or_uncommitted_work"


def test_ignored_egg_info_is_not_unique_work(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".gitignore").write_text("*.egg-info/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore egg-info")
    workspace = _make_mission(repo, "m-egg", status="complete", created_at="2026-01-01T00:00:00Z")
    egg = workspace / "src" / "pkg.egg-info"
    egg.mkdir(parents=True)
    (egg / "PKG-INFO").write_text("Metadata-Version: 2.1\n", encoding="utf-8")
    dirty = _make_mission(repo, "m-dirty", status="complete", created_at="2026-01-02T00:00:00Z")
    (dirty / "src" / "pkg.egg-info").mkdir(parents=True)
    (dirty / "src" / "pkg.egg-info" / "PKG-INFO").write_text("Metadata-Version: 2.1\n", encoding="utf-8")
    (dirty / "README.md").write_text("local edit\n", encoding="utf-8")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["errors"] == []
    assert not workspace.exists()
    assert dirty.exists()
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m-dirty"] == "unique_or_uncommitted_work"
    remove_command = report["reclaimed"][0]["remove_command"]
    assert "--force" not in remove_command
    assert "-f" not in remove_command


def test_dead_gitfile_matching_published_tree_is_reclaimed(tmp_path: Path) -> None:
    import shutil

    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m-dead", status="complete", created_at="2026-01-01T00:00:00Z")
    kept = _make_mission(repo, "m-dead-extra", status="complete", created_at="2026-01-02T00:00:00Z")
    for checkout in (workspace, kept):
        gitfile = checkout / ".git"
        target = Path(gitfile.read_text(encoding="utf-8").strip().split(":", 1)[1].strip())
        shutil.rmtree(target)
    (kept / "STALE.txt").write_text("leftover\n", encoding="utf-8")

    report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)

    assert report["ok"] is True, report
    assert report["errors"] == []
    assert not workspace.exists()
    assert kept.exists()
    assert (kept / "STALE.txt").read_text(encoding="utf-8") == "leftover\n"
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m-dead-extra"] == "stale_directory_has_unique_work"
    reclaimed = report["reclaimed"][0]
    assert reclaimed["mission_id"] == "m-dead"
    assert reclaimed["stale_not_a_working_tree"] is True
    assert "--force" not in reclaimed["remove_command"]


def test_process_using_the_directory_blocks_removal(tmp_path: Path) -> None:
    import sys

    repo = _init_repo(tmp_path)
    workspace = _make_mission(repo, "m-busy", status="complete", created_at="2026-01-01T00:00:00Z")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=workspace,
    )
    try:
        report = reclaim_mission_worktrees(repo, ancestor_refs=("main",), keep_recent=0)
    finally:
        proc.kill()
        proc.wait(timeout=10)

    assert report["ok"] is True, report
    assert workspace.exists()
    assert report["reclaimed"] == []
    kept_reasons = {item["mission_id"]: item["reason"] for item in report["kept"]}
    assert kept_reasons["m-busy"] == "directory_in_use"
