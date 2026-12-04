"""Start and recover a writable mission with only enough space for Git's selected files."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import storage_budget, unbound


MISSION = "20300101T000000Z-abcdef01"
TOOL = "apps/report [v2]"
ROWS = f"{TOOL}/rows.tsv"


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE)


def start(root):
    repo = root / "repo"
    cap = int((root / "cap").read_text())
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    with patch.multiple(storage_budget, CAP_BYTES=cap, PREVENTIVE_BYTES=cap, LOADED_CONTROLLER_SHA=head):
        return unbound.create_mission(repo_path=repo, worktree_parent=root / "trees", creation_id=MISSION,
                                      target_branch="release", goal="Edit the report", done_when="Run the report")


def exercise(root):
    repo = root / "repo"
    repo.mkdir()
    environment = dict(HOME=str(root), USERPROFILE=str(root), TEMP=str(root), TMP=str(root), TMPDIR=str(root),
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_COUNT="0", UV_OFFLINE="1")
    with patch.dict(os.environ, environment):
        git(repo, "init", "-qb", "main")
        git(repo, "config", "user.name", "Probe")
        git(repo, "config", "user.email", "probe@example.invalid")
        (repo / ".gitignore").write_bytes(b".blackhole-agent/\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "controller")
        git(repo, "switch", "-qc", "release")
        selected = {".gitignore": b".blackhole-agent/\n", ".gitattributes": b"* -text\n*.tsv text eol=crlf\n",
                    "apps/settings": b"parent", ROWS: b"1\t2\r\n" * 16384, f"{TOOL}/label": b"ready"}
        omitted = {"apps/other/data": bytes(1 << 20), "archive/assets": b"x" * (2 << 20)}
        for name, data in (selected | omitted).items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "report and assets")
        pinned = git(repo, "rev-parse", "HEAD").strip()
        git(repo, "switch", "-q", "main")
        used = sum(p.stat().st_size for p in repo.rglob("*") if p.is_file())
        (root / "cap").write_text(str(used + 320 * 1024))
        results = {}
        tree = root / "trees" / MISSION
        for scope in ("full", "apps"):
            if scope == "apps":
                git(repo, "sparse-checkout", "set", "--cone", scope)
            try:
                start(root)
            except storage_budget.StorageBudgetRefusal as error:
                results[scope] = error.reason
            if tree.exists() or git(repo, "branch", "--list", "unbound/*"):
                return False, dict(results, premature_allocation=True)

        git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "--skip-checks", TOOL)
        child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(root)],
                               capture_output=True, timeout=120)
        results["interruption_exit"] = child.returncode
        if child.returncode == 0:
            results.update(json.loads(child.stdout))
            return False, results
        if child.returncode != 73:
            child.check_returncode()

        receipt = repo / ".blackhole-agent/unbound/storage-budget.json"
        results["initial_bytes"] = json.loads(receipt.read_bytes())["expansion"]["additional_bytes"]

        def matching_files():
            return sorted(k for k, v in selected.items() if (tree / k).is_file() and (tree / k).read_bytes() == v)

        results["initial_files"] = matching_files()
        if (results["initial_files"] != sorted(selected) or any((tree / k).exists() for k in omitted)
                or git(tree, "rev-parse", "HEAD").strip() != pinned or git(tree, "status", "--porcelain")):
            return False, results
        kept = tree / "apps/settings"
        stamp = kept.stat()
        index = Path(os.fsdecode(git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index").rstrip()))
        index.unlink()
        (tree / ROWS).unlink()
        git(repo, "sparse-checkout", "set", "--cone", "archive")
        mission = unbound.load_mission(start(root))
        results["restored_bytes"] = json.loads(receipt.read_bytes())["expansion"]["additional_bytes"]
        results["preserved_file"] = (kept.stat().st_ino, kept.stat().st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)
        results["selected"] = matching_files()
        results["skipped"] = sorted(os.fsdecode(row[2:]) for row in git(tree, "ls-files", "-t", "-z").split(b"\0")
                                    if row.startswith(b"S ") and not (tree / os.fsdecode(row[2:])).exists())
        results["pinned_clean"] = (Path(mission.workspace_path) == tree and git(tree, "rev-parse", "HEAD").strip() == pinned
                                   and not git(tree, "status", "--porcelain"))
        kept.write_bytes(b"edited")
        git(tree, "commit", "-qam", "edit report settings")
        results["committed"] = (git(tree, "show", "HEAD:apps/settings") == b"edited"
                                and git(tree, "diff", "--name-only", "release", "HEAD").splitlines() == [b"apps/settings"])
        passed = (results.get("full") == results.get("apps") == "would_cross_cap"
                  and results["selected"] == sorted(selected) and results["skipped"] == sorted(omitted)
                  and results["initial_bytes"] == sum(map(len, selected.values())) and results["restored_bytes"] == len(selected[ROWS])
                  and all(results[key] for key in ("pinned_clean", "preserved_file", "committed")))
        return passed, results


def verdict():
    with tempfile.TemporaryDirectory(prefix="sparse-mission-") as scratch:
        passed, observed = exercise(Path(scratch))
    return {"passed": passed, "observed": observed}


def test_sparse_mission_checkout():
    result = verdict()
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    if len(sys.argv) == 2:
        try:
            # Kill the creator after the checkout and before the mission state is published.
            unbound.validation_env.ensure_validation_environment = lambda *args, **kwargs: os._exit(73)
            start(Path(sys.argv[1]))
        except storage_budget.StorageBudgetRefusal as error:
            print(json.dumps({"sparse_refusal": error.reason, "quoted_bytes": error.receipt["expansion"]["additional_bytes"]}))
    else:
        print(json.dumps(verdict()))
