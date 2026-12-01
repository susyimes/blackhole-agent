# replay-input: tests/acceptance/test_budget_reclaims_published_worktrees.py
"""A controller that already fast-forwarded must use the published storage gate.

The 2026-11-01 receipt lacked worktree_reclaim. Recreate its stale import
and observe which of five real worktrees survive the returned gate.
"""

import json
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import Mock, patch

import blackhole_agent
from blackhole_agent import unbound


def observe(root):
    helper = Path(unbound.__file__).resolve().parents[2] / "tests/acceptance/test_budget_reclaims_published_worktrees.py"
    fixture = run_path(str(helper))
    repo = fixture["_init_repo"](root)
    git, make = fixture["_git"], fixture["_make_mission"]
    with (repo / ".git/info/exclude").open("a", encoding="utf-8") as stream:
        stream.write(".blackhole-agent/\n")
    paths = {"repo": repo}
    for day, name in enumerate(("older", "newer", "dirty", "active"), start=1):
        status = "active" if name == "active" else "complete"
        paths[name] = make(repo, name, f"2026-01-{day:02}T00:00:00Z", status=status)
        git(repo, "push", "origin", "HEAD:main")
    (paths["dirty"] / "stray.txt").write_text("unique leftover\n", encoding="utf-8")
    # The fixture merges into the current HEAD. Keep the fifth candidate off main.
    git(repo, "switch", "--detach")
    paths["local_only"] = make(repo, "local-only", "2026-01-05T00:00:00Z", status="complete")
    git(repo, "switch", "main")

    observed = {"family": "published-storage-gate-reimport"}
    try:
        from blackhole_agent.controller_adoption import adopt_remote_controller, reimport_published_storage_budget
    except ImportError:
        observed.update(reason="stale_gate_kept", reimported=False, stale_gate_ran=False,
                        older_exists=paths["older"].exists(), newer_exists=paths["newer"].exists())
        return {"passed": False, "observed": observed}

    from blackhole_agent import storage_budget

    adoption = adopt_remote_controller(repo)
    cap = 10**15
    stale = Mock(return_value={
        "expansion": {"allowed": True, "reason": "stale_gate", "cap_satisfied": True},
        "bytes_before": 0, "bytes_after": 0, "preventive_bytes": cap, "cap_bytes": cap,
        "worktree_reclaim": {"reclaimed": [], "force_removal": False, "remove_commands": []}, "repo_path": str(repo),
    })
    with patch.object(storage_budget, "LOADED_CONTROLLER_SHA", "imported-before-publication", create=True), \
            patch.object(storage_budget, "authorize_mission_worktree", stale):
        module = reimport_published_storage_budget(repo)
        with patch.object(blackhole_agent, "storage_budget", module):
            receipt = fixture["_authorize"](repo, cap_bytes=cap, preventive_bytes=cap)
        observed.update(fixture["_observe"](paths, receipt))
        observed.update(reimported=module.authorize_mission_worktree is not stale, stale_gate_ran=stale.called,
                        bound_sha_matches_head=getattr(module, "LOADED_CONTROLLER_SHA", "") == git(repo, "rev-parse", "HEAD"),
                        loaded_sha=str(getattr(receipt, "loaded_sha", "") or ""), adoption_reason=adoption.get("reason"),
                        adoption_moved=bool(adoption.get("moved")))
    expected = dict(reimported=True, stale_gate_ran=False, older_exists=False, newer_exists=True, dirty_exists=True,
                    stray_exists=True, stray_text="unique leftover\n", active_exists=True, local_only_exists=True,
                    reclaimed_ids=["older"], forced_remove=False, ancestor_refs=["origin/main"], adoption_reason="already_current")
    return {"passed": all(observed[key] == value for key, value in expected.items()), "observed": observed}


def main():
    try:
        with tempfile.TemporaryDirectory(prefix="ba-stale-gate-") as directory:
            return observe(Path(directory))
    except Exception as error:
        return {"passed": False, "observed": {"family": "published-storage-gate-reimport", "error": str(error)}}


if __name__ == "__main__":
    print(json.dumps(main()))
