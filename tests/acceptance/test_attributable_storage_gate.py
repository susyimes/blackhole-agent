"""Mission admission charges attributable outputs and custom Git checkouts."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget as budget, validation_env
from blackhole_agent.unbound import create_mission


def observe(root: Path, kind: str) -> tuple[bool, dict]:
    repo, home, temp = (root / name for name in ("repo", "home", "temp"))
    sessions = home / ".grok" / "sessions"
    for folder in (repo, sessions, temp):
        folder.mkdir(parents=True)
    payload = b"payload" * 16384
    (repo / "payload.bin").write_bytes(payload)
    parent, next_parent = root / "mission space Ω", root / "other destination"

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE).decode().strip()

    def create(location: Path) -> Path:
        state = create_mission(repo_path=repo, goal="Create a budgeted mission.", done_when="The checkout fits.",
                               worktree_parent=location, branch_prefix="operator-missions")
        return Path(json.loads(state.read_bytes())["workspace_path"])

    with (
        patch.dict(os.environ, TEMP=str(temp), TMP=str(temp)),
        patch.object(Path, "home", return_value=home),
        patch.object(validation_env, "ensure_validation_environment", return_value={}),
    ):
        git("init", "-qb", "main")
        git("add", "payload.bin")
        git("-c", "user.name=Probe", "-c", "user.email=p@example.invalid", "commit", "-qm", "payload")
        head = git("rev-parse", "HEAD")
        unrelated = parent / "operator-notebook"
        git("worktree", "add", "--detach", str(unrelated), head)
        cap = budget.measure_roots([repo])["logical_bytes"] + len(payload) + 16384
        if kind in {"session", "temp"}:
            owned = sessions / "blackhole-agent-fixture" if kind == "session" else temp / "blackhole-oversize"
            owned.mkdir()
            (owned / "data").write_bytes(b"x" * cap)
        with patch.multiple(budget, LOADED_CONTROLLER_SHA=head, CAP_BYTES=cap, PREVENTIVE_BYTES=cap):
            workspace = create(parent) if kind == "custom" else None
            try:
                create(next_parent)
            except budget.StorageBudgetRefusal as exc:
                reason = exc.reason
                roots = exc.receipt["measurement_after"]["roots"]
            else:
                reason, roots = "", []
    charged = [row["logical_bytes"] for row in roots if Path(row["root"]) == workspace]
    branches = len(git("branch", "--list", "operator-missions/*").splitlines())
    intact = all((path / "payload.bin").read_bytes() == payload for path in (repo, unrelated))
    passed = intact and not next_parent.exists()
    if workspace is not None:
        checkout_bytes = sum(path.stat().st_size for path in workspace.rglob("*") if path.is_file())
        passed &= reason == "would_cross_cap" and charged == [checkout_bytes] and branches == 1
    else:
        passed &= reason == "at_cap" and branches == 0
    return passed, {"refusal": reason, "charged_checkout_bytes": charged, "mission_branches": branches,
                    "second_parent_exists": next_parent.exists(), "operator_files_intact": intact}


def main():
    observed = {}
    passed = True
    try:
        with tempfile.TemporaryDirectory(prefix="ba-attr-gate-") as directory:
            for kind in ("session", "temp", "custom"):
                ok, observed[kind] = observe(Path(directory) / kind, kind)
                passed &= ok
    except Exception as exc:
        observed["probe_error"] = f"{type(exc).__name__}: {exc}"
        passed = False
    print(json.dumps({"passed": passed, "observed": observed}))


if __name__ == "__main__":
    main()
