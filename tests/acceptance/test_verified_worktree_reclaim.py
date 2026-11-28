"""Outcome probe: completed worktrees are removed only when they are clean.

A published completed mission worktree with an untracked file stays on disk,
including that file. A completed worktree whose tip is only on the local
branch, not on the verified remote, also stays. A completed worktree whose
commits are on that remote and whose checkout has no unique or uncommitted
work is removed with ``git worktree remove`` and without ``--force``.

On the previous milestone every one of those directories is deleted with
``git worktree remove --force``, so this probe reports passed=false. Both
outcomes exit 0.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from blackhole_agent.worktree_gc_resilience import _git, _init_repo, _make_complete_mission

from blackhole_agent.unbound import reclaim_mission_worktrees


def _repo_with_remote(root: Path) -> Path:
    repo = _init_repo(root)
    bare = root / "origin.git"
    _git(repo, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "HEAD:main")
    return repo


def main() -> dict[str, object]:
    scratch = tempfile.TemporaryDirectory(prefix="verified-worktree-reclaim-")
    observed: dict[str, object] = {"family": "verified-worktree-reclaim"}
    try:
        repo = _repo_with_remote(Path(scratch.name))
        clean = _make_complete_mission(repo, "clean", created_at="2026-01-01T00:00:00Z")
        _git(repo, "push", "origin", "HEAD:main")
        dirty = _make_complete_mission(repo, "dirty", created_at="2026-01-02T00:00:00Z")
        _git(repo, "push", "origin", "HEAD:main")
        (dirty / "stray.txt").write_text("unique leftover\n", encoding="utf-8")
        local_only = _make_complete_mission(repo, "local-only", created_at="2026-01-03T00:00:00Z")
        report = reclaim_mission_worktrees(
            repo,
            ancestor_refs=("main", "origin/main"),
            keep_recent=0,
        )
        commands = [list(item.get("remove_command") or []) for item in report.get("reclaimed") or []]
        forced = any("--force" in command or "-f" in command for command in commands)
        stray = dirty / "stray.txt"
        observed.update(
            {
                "ok": report.get("ok"),
                "force_removal": report.get("force_removal"),
                "clean_exists": clean.exists(),
                "dirty_exists": dirty.exists(),
                "stray_exists": stray.is_file(),
                "stray_text": stray.read_text(encoding="utf-8") if stray.is_file() else "",
                "local_only_exists": local_only.exists(),
                "reclaimed_ids": [item.get("mission_id") for item in report.get("reclaimed") or []],
                "kept_reasons": {
                    item.get("mission_id"): item.get("reason") for item in report.get("kept") or []
                },
                "remove_commands": commands,
                "forced_remove": forced,
                "errors": report.get("errors"),
            }
        )
        passed = (
            observed["ok"] is True
            and observed["clean_exists"] is False
            and observed["dirty_exists"] is True
            and observed["stray_exists"] is True
            and observed["stray_text"] == "unique leftover\n"
            and observed["local_only_exists"] is True
            and observed["reclaimed_ids"] == ["clean"]
            and forced is False
        )
        observed["checks_passed"] = passed
        return {"passed": passed, "observed": observed}
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
        return {"passed": False, "observed": observed}
    finally:
        scratch.cleanup()


if __name__ == "__main__":
    try:
        result = main()
    except Exception as exc:
        result = {
            "passed": False,
            "observed": {"family": "verified-worktree-reclaim", "error": f"{type(exc).__name__}: {exc}"},
        }
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0)
