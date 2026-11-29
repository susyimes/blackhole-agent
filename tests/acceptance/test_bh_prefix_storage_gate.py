"""Exercise checkout admission with owned and unrelated TEMP children of the same size."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch


def observe(root: Path, child_name: str) -> dict:
    from blackhole_agent import storage_budget as budget
    from blackhole_agent.unbound import create_mission

    repo, home, temp, destination = (root / name for name in ("repo", "home", "temp", "destination"))
    for path in (repo, home, temp / child_name):
        path.mkdir(parents=True)
    payload = repo / "payload.bin"
    data = b"PAYLOAD-BYTES-UNCHANGED"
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
        used = sum(p.stat().st_size for p in repo.rglob("*") if p.is_file())
        cap = used + len(data) + 1000
        scratch = temp / child_name / "temp.bin"
        scratch.write_bytes(b"T" * cap)
        with patch.multiple(budget, create=True, LOADED_CONTROLLER_SHA=head, CAP_BYTES=cap, PREVENTIVE_BYTES=cap):
            try:
                state = create_mission(repo_path=repo, worktree_parent=destination, goal="Price owned scratch",
                                       done_when="The checkout fits the shared budget")
                workspace = Path(json.loads(state.read_bytes())["workspace_path"])
            except budget.StorageBudgetRefusal as exc:
                reason, error_type = exc.reason, type(exc).__name__
    return {"created": workspace is not None, "reason": reason, "error_type": error_type,
            "parent_exists": destination.exists(), "workspace_exists": workspace is not None and workspace.is_dir(),
            "payload_unchanged": payload.read_bytes() == data, "scratch_bytes": scratch.stat().st_size,
            "cap_bytes": cap, "child_name": child_name}


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="ba-prefix-gate-") as folder:
            for label, child in (("plugin", "bh-mcp-plugin-oversize"), ("grok", "ba-grok-oversize"),
                                 ("unrelated", "notes-oversize")):
                observed[label] = observe(Path(folder) / label, child)
        passed = all(
            row["created"] == row["workspace_exists"] == row["parent_exists"] == (label == "unrelated")
            and row["reason"] == ("" if label == "unrelated" else "at_cap")
            and row["error_type"] == ("" if label == "unrelated" else "StorageBudgetRefusal")
            and row["scratch_bytes"] == row["cap_bytes"] and row["payload_unchanged"]
            for label, row in observed.items()
        )
    except Exception as exc:
        observed["probe_error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))


if __name__ == "__main__":
    main()
