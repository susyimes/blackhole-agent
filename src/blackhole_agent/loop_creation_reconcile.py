"""Inventory abandoned checkouts and release stale Git administration entries.

After the 2026-09-10 reboot, mission 20260910T111645Z-2594c2eb was left without
mission state and with an ``initializing`` lock that survived its directory.
Reconciliation inventories stateless checkouts once and releases missing,
initializing registrations while retaining their Git branches.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from blackhole_agent.revision_checkout import parse_worktrees

SCHEMA_VERSION = 1
ORPHAN_INVENTORY_NAME = "orphaned-creations.json"
INTERRUPTED_EVENT = "continuous_loop.mission_create_interrupted"
REGISTRATION_RELEASED_EVENT = "continuous_loop.initializing_registration_released"
_INITIALIZING_LOCK = "initializing"
_REPARSE_ATTRIBUTE = 0x400

__all__ = [
    "INTERRUPTED_EVENT",
    "ORPHAN_INVENTORY_NAME",
    "REGISTRATION_RELEASED_EVENT",
    "orphan_inventory_path",
    "reconcile_interrupted_creations",
]


def orphan_inventory_path(repo_path: Path, output_dir: Path | None = None) -> Path:
    from blackhole_agent.unbound import DEFAULT_OUTPUT_DIR, mission_root

    root = mission_root(repo_path, DEFAULT_OUTPUT_DIR if output_dir is None else output_dir)
    return root / ORPHAN_INVENTORY_NAME


def _load_inventory(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    orphans = payload.get("orphans")
    if not isinstance(orphans, list):
        orphans = []
    return {"schema_version": SCHEMA_VERSION, "orphans": orphans}


def _git(repo_path: Path, command_runner: Callable[..., Any], *args: str) -> subprocess.CompletedProcess:
    return command_runner(["git", *args], cwd=repo_path, capture_output=True, text=True, timeout=60, check=False)


def _same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _is_reparse(path: Path) -> bool:
    """Identify an existing link or reparse point without following it."""

    try:
        info = path.lstat()
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_ATTRIBUTE) or path.is_symlink()


def _inside_parent(parent: Path, candidate: str) -> bool:
    parent_abs = os.path.normcase(os.path.abspath(parent))
    candidate_abs = os.path.normcase(os.path.abspath(candidate))
    try:
        return os.path.commonpath((parent_abs, candidate_abs)) == parent_abs and candidate_abs != parent_abs
    except ValueError:
        return False


def _worktree_admin(common_dir: Path, workspace: Path) -> Path | None:
    worktrees = common_dir / "worktrees"
    if _is_reparse(worktrees) or not worktrees.is_dir():
        return None
    expected = workspace / ".git"
    for child in worktrees.iterdir():
        if _is_reparse(child) or not child.is_dir():
            continue
        gitdir = child / "gitdir"
        try:
            recorded = gitdir.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if recorded and _same_path(recorded, expected):
            return child
    return None


def _drop_worktree_admin(common_dir: Path, admin: Path) -> bool:
    """Remove one worktree admin directory. Never removes the worktrees root."""

    worktrees = (common_dir / "worktrees").resolve()
    if _is_reparse(admin):
        return False
    target = admin.resolve()
    if target == worktrees or target.parent != worktrees:
        return False
    if not target.is_dir():
        return False
    shutil.rmtree(target)
    return not target.exists()


def _release_missing_initializing_registrations(
    repo_path: Path,
    parent: Path,
    missions_dir: Path,
    pending_creation_id: str,
    records: list[dict[str, str]],
    *,
    command_runner: Callable[..., Any],
) -> list[dict[str, str]]:
    """Release missing, stateless registrations with an initializing lock or prunable marker."""

    if not records or _is_reparse(parent) or not parent.is_dir():
        return []
    common = _git(repo_path, command_runner, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode or not common.stdout.strip():
        return []
    common_dir = Path(common.stdout.strip()).resolve()
    released: list[dict[str, str]] = []
    for record in records:
        workspace_text = record["worktree"]
        initializing = record.get("locked") == _INITIALIZING_LOCK
        # A previous unlock can leave the entry prunable. Drop that admin
        # entry too, still only when the directory is already gone.
        already_prunable = "locked" not in record and "prunable" in record
        if not initializing and not already_prunable:
            continue
        if not _inside_parent(parent, workspace_text):
            continue
        workspace = Path(workspace_text)
        if workspace.exists() or _is_reparse(workspace):
            continue
        if workspace.name == pending_creation_id or (missions_dir / workspace.name / "state.json").is_file():
            continue
        admin = _worktree_admin(common_dir, workspace)
        if admin is None:
            continue
        if initializing:
            unlocked = _git(repo_path, command_runner, "worktree", "unlock", str(workspace))
            if unlocked.returncode:
                continue
            if (admin / "locked").exists() or workspace.exists():
                continue
        if not _drop_worktree_admin(common_dir, admin):
            continue
        released.append(
            {
                "mission_id": workspace.name,
                "workspace": str(workspace),
                "branch": record.get("branch", "").removeprefix("refs/heads/"),
                "head": record.get("HEAD", ""),
            }
        )
    return released


def reconcile_interrupted_creations(
    repo_path: Path,
    output_dir: Path | None = None,
    worktree_parent: Path | None = None,
    *,
    command_runner: Callable[..., Any] = subprocess.run,
    pending_creation_id: str = "",
) -> dict[str, Any]:
    """Record abandoned checkouts while leaving the controller's pending intent for recovery."""

    from blackhole_agent.unbound import (
        DEFAULT_OUTPUT_DIR,
        append_jsonl,
        atomic_write_json,
        continuous_loop_events_path,
        mission_root,
        utc_now_iso,
    )

    repo_path = Path(repo_path).resolve()
    output = DEFAULT_OUTPUT_DIR if output_dir is None else output_dir
    parent = Path(worktree_parent).resolve() if worktree_parent is not None else (
        repo_path.parent / f".{repo_path.name}-unbound-worktrees"
    )
    missions_dir = mission_root(repo_path, output) / "missions"
    inventory_path = orphan_inventory_path(repo_path, output)
    inventory = _load_inventory(inventory_path)
    known = {
        str(entry.get("mission_id", "")): entry
        for entry in inventory["orphans"]
        if isinstance(entry, dict)
    }
    report: dict[str, Any] = {
        "ok": True,
        "action": "reconcile_interrupted_creations",
        "worktree_parent": str(parent),
        "inventory_path": str(inventory_path),
        "scanned": 0,
        "registered_skipped": 0,
        "known_orphans": 0,
        "new_orphans": [],
        "released_registrations": [],
    }
    if not parent.is_dir():
        return report

    listing = _git(repo_path, command_runner, "worktree", "list", "--porcelain", "-z")
    records = parse_worktrees(listing.stdout) if listing.returncode == 0 else []
    registered = {Path(record["worktree"]): record for record in records}
    now = utc_now_iso()
    for workspace in sorted(parent.iterdir()):
        if not workspace.is_dir():
            continue
        report["scanned"] += 1
        mission_id = workspace.name
        if (missions_dir / mission_id / "state.json").is_file():
            report["registered_skipped"] += 1
            continue
        if mission_id == pending_creation_id and (missions_dir / mission_id / "creation.json").is_file():
            continue
        if mission_id in known:
            report["known_orphans"] += 1
            continue
        record = registered.get(workspace, {})
        registration = {
            "mission_id": mission_id,
            "workspace": str(workspace),
            "branch": record.get("branch", "HEAD" if "detached" in record else "").removeprefix("refs/heads/"),
            "head": record.get("HEAD", ""),
            "git_registered": bool(record),
        }
        entry = {**registration, "first_seen_at": now}
        inventory["orphans"].append(entry)
        known[mission_id] = entry
        report["new_orphans"].append(entry)
        append_jsonl(
            continuous_loop_events_path(repo_path, output),
            {"event": INTERRUPTED_EVENT, "at": now, **registration},
        )

    released = _release_missing_initializing_registrations(
        repo_path,
        parent,
        missions_dir,
        pending_creation_id,
        records,
        command_runner=command_runner,
    )
    report["released_registrations"] = released
    inventory_changed = False
    for entry in inventory["orphans"]:
        if not isinstance(entry, dict):
            continue
        workspace = str(entry.get("workspace") or "")
        if not workspace or not any(_same_path(workspace, item["workspace"]) for item in released):
            continue
        if entry.get("git_registered") is False and entry.get("registration_released_at"):
            continue
        entry["git_registered"] = False
        entry["registration_released_at"] = now
        inventory_changed = True
    for item in released:
        append_jsonl(
            continuous_loop_events_path(repo_path, output),
            {"event": REGISTRATION_RELEASED_EVENT, "at": now, **item},
        )
    if report["new_orphans"] or inventory_changed:
        atomic_write_json(inventory_path, inventory)
    return report
