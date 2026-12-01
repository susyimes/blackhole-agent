"""Replay the original preventive-line checkout reclamation contract.

Under pressure the older clean published checkout is removed without force.
The newest, dirty, active and unpublished checkouts stay. With ample space
the original policy retains every checkout.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent.unbound import UnboundMission, mission_root, save_mission


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=repo, stderr=subprocess.PIPE,
                                   encoding="utf-8", errors="replace").strip()


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "budget@test.local")
    _git(repo, "config", "user.name", "Budget Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_text("__pycache__/\n*.egg-info/\n", encoding="utf-8")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "seed")
    bare = root / "origin.git"
    _git(repo, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "HEAD:main")
    return repo


def _make_mission(repo: Path, mission_id: str, created_at: str, *, status: str) -> Path:
    parent = repo.parent / f".{repo.name}-unbound-worktrees"
    parent.mkdir(exist_ok=True)
    workspace = parent / mission_id
    branch = f"unbound/probe-{mission_id}"
    _git(repo, "worktree", "add", "-b", branch, str(workspace), "main")
    base_head = _git(workspace, "rev-parse", "HEAD")
    (workspace / f"{mission_id}.txt").write_text("milestone\n", encoding="utf-8")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-m", f"milestone {mission_id}")
    head = _git(workspace, "rev-parse", "HEAD")
    _git(repo, "merge", "--ff-only", head)
    mission_dir = mission_root(repo, Path(".blackhole-agent/unbound")) / "missions" / mission_id
    save_mission(
        mission_dir / "state.json",
        UnboundMission(
            schema_version=1,
            mission_id=mission_id,
            created_at=created_at,
            updated_at=created_at,
            repo_path=str(repo),
            workspace_path=str(workspace),
            branch=branch,
            target_branch="main",
            goal="probe",
            done_when="probe",
            status=status,
            stage="execution",
            base_head=base_head,
            last_milestone_head=head,
        ),
    )
    return workspace


def _build(root: Path) -> dict[str, Path]:
    repo = _init_repo(root)
    paths = {"repo": repo}
    for day, name in enumerate(("older", "newer", "dirty", "active", "local-only"), start=1):
        workspace = _make_mission(repo, name, f"2026-01-{day:02}T00:00:00Z",
                                  status="active" if name == "active" else "complete")
        paths[name.replace("-", "_")] = workspace
        if name != "local-only":
            _git(repo, "push", "origin", "HEAD:main")
    (paths["dirty"] / "stray.txt").write_text("unique leftover\n", encoding="utf-8")
    cache = paths["older"] / "pkg" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "mod.pyc").write_bytes(b"pyc")
    egg = paths["older"] / "pkg.egg-info"
    egg.mkdir()
    (egg / "PKG-INFO").write_text("Name: pkg\n", encoding="utf-8")
    return paths


def _observe(paths: dict[str, Path], receipt: dict) -> dict[str, object]:
    reclaim = receipt.get("worktree_reclaim") if isinstance(receipt.get("worktree_reclaim"), dict) else {}
    commands = [list(item) for item in reclaim.get("remove_commands") or []]
    forced = bool(reclaim.get("force_removal")) or any(
        part in {"--force", "-f"} for command in commands for part in command
    )
    stray = paths["dirty"] / "stray.txt"
    expansion = receipt.get("expansion") if isinstance(receipt.get("expansion"), dict) else {}
    return {
        "allowed": expansion.get("allowed") is True,
        "older_exists": paths["older"].exists(),
        "newer_exists": paths["newer"].exists(),
        "dirty_exists": paths["dirty"].exists(),
        "stray_exists": stray.is_file(),
        "stray_text": stray.read_text(encoding="utf-8") if stray.is_file() else "",
        "active_exists": paths["active"].exists(),
        "local_only_exists": paths["local_only"].exists(),
        "reclaimed_ids": [item.get("mission_id") for item in reclaim.get("reclaimed") or []],
        "forced_remove": forced,
        "ancestor_refs": list(reclaim.get("ancestor_refs") or []),
        "growth_bytes": expansion.get("additional_bytes"),
    }


def _authorize(repo: Path, *, cap_bytes: int, preventive_bytes: int) -> dict:
    from blackhole_agent import storage_budget as budget

    home = repo.parent / "empty-home"
    temp = repo.parent / "empty-temp"
    home.mkdir(exist_ok=True)
    temp.mkdir(exist_ok=True)
    with patch.dict(os.environ, TEMP=str(temp), TMP=str(temp), USERPROFILE=str(home), HOME=str(home)), \
            patch.multiple(budget, CAP_BYTES=cap_bytes, PREVENTIVE_BYTES=preventive_bytes):
        try:
            return budget.authorize_mission_worktree(repo)
        except budget.StorageBudgetRefusal as exc:
            return {**exc.receipt, "refused": exc.reason}


def _pressure(root: Path) -> dict[str, object]:
    from blackhole_agent.storage_budget import measure_roots, mission_checkout_roots

    paths = _build(root)
    measured = int(measure_roots(mission_checkout_roots(paths["repo"]))["logical_bytes"])
    receipt = _authorize(paths["repo"], cap_bytes=10**15, preventive_bytes=measured + 1)
    observed = _observe(paths, receipt)
    observed["measured_bytes"] = measured
    observed["preventive_bytes"] = measured + 1
    return observed


def _idle(root: Path) -> dict[str, object]:
    paths = _build(root)
    receipt = _authorize(paths["repo"], cap_bytes=10**15, preventive_bytes=10**15)
    return _observe(paths, receipt)


def _passed(pressure: dict[str, object], idle: dict[str, object]) -> bool:
    kept = ("allowed", "newer_exists", "dirty_exists", "active_exists", "local_only_exists")
    for case in (pressure, idle):
        if any(case.get(key) is not True for key in kept):
            return False
        if case.get("stray_text") != "unique leftover\n" or case.get("forced_remove") is not False:
            return False
    return (
        pressure.get("older_exists") is False
        and pressure.get("stray_exists") is True
        and pressure.get("reclaimed_ids") == ["older"]
        and pressure.get("ancestor_refs") == ["origin/main"]
        and idle.get("older_exists") is True
        and idle.get("reclaimed_ids") == []
    )


def main() -> dict[str, object]:
    observed: dict[str, object] = {"family": "budget-worktree-reclaim"}
    try:
        with tempfile.TemporaryDirectory(prefix="ba-budget-wt-") as scratch:
            pressure = _pressure(Path(scratch) / "pressure")
            idle = _idle(Path(scratch) / "idle")
        observed.update(pressure=pressure, idle=idle)
        return {"passed": _passed(pressure, idle), "observed": observed}
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        return {"passed": False, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
