"""Exercise real mission creation on both sides of the shared checkout cap."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch


def observe(root: Path, cap: int) -> dict:
    from blackhole_agent import storage_budget as budget
    from blackhole_agent.unbound import create_mission

    repo, home, temp, parent = (root / name for name in ("repo", "home", "temp", "worktrees"))
    for path in (repo, home, temp):
        path.mkdir(parents=True)
    data = b"PAYLOAD-BYTES-UNCHANGED"
    payload = repo / "payload.bin"
    payload.write_bytes(data)
    workspace = None
    reason = error_type = ""
    with patch.dict(os.environ, dict(HOME=str(home), USERPROFILE=str(home), TEMP=str(temp), TMP=str(temp),
                                     UV_OFFLINE="1")):
        git = ["git", "-C", str(repo)]
        subprocess.run([*git, "init", "-qb", "main"], check=True)
        subprocess.run([*git, "add", "payload.bin"], check=True)
        subprocess.run([*git, "-c", "user.name=Probe", "-c", "user.email=p@example.invalid",
                        "commit", "-qm", "seed"], check=True)
        head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        with patch.multiple(budget, create=True, LOADED_CONTROLLER_SHA=head, CAP_BYTES=cap, PREVENTIVE_BYTES=cap):
            try:
                state = create_mission(repo_path=repo, worktree_parent=parent, goal="Check the storage cap",
                                       done_when="An affordable checkout is ready")
                workspace = Path(json.loads(state.read_bytes())["workspace_path"])
            except budget.StorageBudgetRefusal as exc:
                reason, error_type = exc.reason, type(exc).__name__
    return {"created": workspace is not None, "reason": reason, "error_type": error_type,
            "parent_exists": parent.exists(), "workspace_exists": workspace is not None and workspace.is_dir(),
            "payload_unchanged": payload.read_bytes() == data}


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="ba-wt-gate-") as folder:
            at = observed["at_cap"] = observe(Path(folder) / "at", 1)
            under = observed["under_cap"] = observe(Path(folder) / "under", 50_000_000)
        passed = (at["reason"] == "at_cap" and at["error_type"] == "StorageBudgetRefusal"
                  and not any(at[k] for k in ("created", "parent_exists", "workspace_exists"))
                  and all(under[k] for k in ("created", "parent_exists", "workspace_exists"))
                  and at["payload_unchanged"] and under["payload_unchanged"])
    except Exception as exc:
        observed["probe_error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))


if __name__ == "__main__":
    main()
