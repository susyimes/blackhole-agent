"""Outcome probe: a mission-turn reclaim stops counting a removed checkout.

The 2026-11-01 23:47 storage receipt records removed worktrees while
bytes_after still equals bytes_before and expansion.additional_bytes is 0.
This probe seeds that receipt. One case has no worktree_reclaim key, so the
turn removes the checkout and must remeasure. The other case already records
the removal while the checkout is gone and the after-figure still names it.
Both outcomes exit 0. A checkout with a unique untracked source file stays.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from blackhole_agent.worktree_gc_resilience import _git, _init_repo, _make_complete_mission

STALE_BYTES = 9_000_000_000


def _repo_with_remote(root: Path) -> Path:
    repo = _init_repo(root)
    bare = root / "origin.git"
    _git(repo, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "HEAD:main")
    return repo


def _make_mission(repo: Path, mission_id: str, created_at: str) -> Path:
    tree = _make_complete_mission(repo, mission_id, created_at=created_at)
    _git(repo, "push", "origin", "HEAD:main")
    return tree


def _file_bytes(root: Path, *, omit_git: bool = False) -> int:
    total = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        parent = Path(directory)
        dirs[:] = [name for name in dirs if not (parent / name).is_symlink()
                   and not (omit_git and parent == root and name == ".git")]
        for name in files:
            path = parent / name
            if not path.is_symlink() and path.is_file():
                total += path.stat().st_size
    return total


def _case(reclaim, *, recorded: bool) -> tuple[bool, dict]:
    with tempfile.TemporaryDirectory(prefix="turn-receipt-") as directory:
        repo = _repo_with_remote(Path(directory))
        older = _make_mission(repo, "older", "2026-01-01T00:00:00Z")
        parent = older.parent
        receipt_path = repo / ".blackhole-agent/unbound/storage-budget.json"
        stale_child = {"name": "older", "logical_bytes": STALE_BYTES - 1000, "files": 10}
        seed = {
            "bytes_before": STALE_BYTES, "bytes_after": STALE_BYTES,
            "file_count_before": 800000, "file_count_after": 800000,
            "expansion": {"allowed": True, "reason": "within_cap", "additional_bytes": 0, "cap_satisfied": True},
            "measurement_after": {"logical_bytes": STALE_BYTES,
                                  "roots": [{"root": str(parent), "top_children": [stale_child]}]},
            "roots": [str(repo), str(parent)], "cleanup_targets": [],
        }
        if recorded:
            command = ["git", "worktree", "remove", str(older)]
            _git(repo, *command[1:])
            removed = {"mission_id": "older", "workspace": str(older), "removed": True, "remove_command": command}
            seed["worktree_reclaim"] = {"ok": True, "force_removal": False, "keep_recent": 1,
                                        "reclaimed": [removed], "kept": [], "errors": []}
        else:
            newer = _make_mission(repo, "newer", "2026-01-02T00:00:00Z")
            dirty = _make_mission(repo, "dirty", "2026-01-03T00:00:00Z")
            source = dirty / "notes.py"
            source.write_text('VALUE = "keep"\n', encoding="utf-8")

        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(seed), encoding="utf-8")
        old_size = receipt_path.stat().st_size
        compact = reclaim(repo)
        receipt = json.loads(receipt_path.read_bytes())
        # The receipt was measured before its own contents were replaced.
        adjustment = old_size - receipt_path.stat().st_size
        expected_after = _file_bytes(repo) + _file_bytes(parent) + adjustment
        expected_growth = _file_bytes(repo, omit_git=True) + adjustment
        roots = receipt["measurement_after"]["roots"]
        names = sorted({child["name"] for root in roots for child in root["top_children"] if child.get("name")})
        removed_rows = (receipt.get("worktree_reclaim") or {}).get("reclaimed", [])
        forced = any(flag in {"--force", "-f"} for row in removed_rows for flag in row.get("remove_command", []))
        after, growth = receipt.get("bytes_after"), receipt.get("expansion", {}).get("additional_bytes")
        observed = dict(bytes_after=after, bytes_before=receipt.get("bytes_before"), additional_bytes=growth,
                        expected_after=expected_after, expected_growth=expected_growth, child_names=names,
                        older_exists=older.exists(), forced=forced)
        passed = (not older.exists() and not forced and "older" not in names and receipt["bytes_before"] == STALE_BYTES
                  and isinstance(after, int) and after == expected_after < STALE_BYTES
                  and isinstance(growth, int) and growth == expected_growth > 0)
        if not recorded:
            removed_ids = [r.get("mission_id") for r in removed_rows if r.get("removed") is True]
            returned_ids = [r.get("mission_id") for r in compact["reclaimed"] if r.get("removed") is True]
            text = source.read_text(encoding="utf-8") if source.is_file() else ""
            observed.update(newer_exists=newer.exists(), dirty_exists=dirty.exists(), source_text=text,
                            removed_ids=removed_ids, returned_removed_ids=returned_ids)
            passed &= (newer.exists() and dirty.exists() and text == 'VALUE = "keep"\n'
                       and removed_ids == returned_ids == ["older"])
        return passed, observed


def main() -> int:
    try:
        from blackhole_agent.storage_budget import reclaim_published_checkouts_on_turn
    except ImportError as error:
        print(json.dumps({"passed": False, "observed": f"import failed: {error}"}))
        return 0
    observed = {}
    passed = True
    for label, recorded in (("absent_key", False), ("already_recorded", True)):
        try:
            ok, observed[label] = _case(reclaim_published_checkouts_on_turn, recorded=recorded)
            passed &= ok
        except Exception as error:
            observed[label] = {"error": f"{type(error).__name__}: {error}"}
            passed = False
    print(json.dumps({"passed": passed, "observed": observed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
