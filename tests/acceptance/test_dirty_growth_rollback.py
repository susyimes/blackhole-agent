"""Exercise the rollback recipe issued for a dirty growth checkout, then retire that checkout."""

import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from blackhole_agent.github_growth import build_self_evolution_plan, prepare_self_evolution_branch


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True).stdout


def contents(path):
    return path.read_bytes() if path.is_file() else None


def exercise(root):
    owner, worker, output = (root / name for name in ("primary", "growth worker", "receipts"))
    git(root, "init", "-qb", "main", str(owner))
    git(owner, "config", "user.name", "Rollback probe")
    git(owner, "config", "user.email", "probe@example.invalid")
    (owner / ".gitattributes").write_bytes(b"*.md text eol=lf\n")
    (owner / "README.md").write_bytes(b"original\n")
    (owner / "retired.txt").write_bytes(b"original")
    git(owner, "add", ".")
    git(owner, "commit", "-qm", "base")
    base = git(owner, "rev-parse", "HEAD")
    git(owner, "worktree", "add", "-qb", "operator", str(worker), "HEAD")

    staged, working, binary = b"ready to commit\n", b"draft\r\nsecond line\n", bytes(range(256))
    loose = Path("drafts") / "model [1].bin"
    (worker / "README.md").write_bytes(staged)
    git(worker, "add", "README.md")
    (worker / "README.md").write_bytes(working)
    git(worker, "rm", "-q", "retired.txt")
    (worker / loose).parent.mkdir()
    (worker / loose).write_bytes(binary)
    staged_oid = git(worker, "rev-parse", ":README.md").decode().strip()
    index = git(worker, "ls-files", "--stage", "-z")
    status = git(worker, "status", "--porcelain=v1", "-zuall")
    plan = build_self_evolution_plan({}, repo_path=worker, force=True)
    prepare_self_evolution_branch(plan, output_dir=output, allow_dirty=True)
    dispatch_intact = git(worker, "ls-files", "--stage", "-z") == index and contents(worker / "README.md") == working
    receipt = json.loads((output / "latest-rollback-point.json").read_bytes())
    (worker / "README.md").write_bytes(b"kernel replacement")
    (worker / loose).unlink()
    git(worker, "add", "-A")
    git(worker, "commit", "-qm", "candidate")
    git(owner, "worktree", "remove", "--force", str(worker))
    git(owner, "reflog", "expire", "--expire=now", "--all")
    git(owner, "gc", "--prune=now", "--quiet")
    pruned = subprocess.run(["git", "cat-file", "-e", staged_oid], cwd=owner, capture_output=True).returncode != 0
    git(owner, "switch", "-q", "operator")
    git(owner, "commit", "--allow-empty", "-qm", "independent operator commit")
    advanced = git(owner, "rev-parse", "HEAD")
    (owner / "later.txt").write_bytes(b"subsequent operator work")

    for command in receipt["restore_commands"]:
        subprocess.run(command, cwd=owner, capture_output=True, check=True)
    recovered = Path(receipt.get("recovery_workspace") or owner)
    observed = {
        "original_checkout_removed": not worker.exists(),
        "staged_object_pruned_before_recovery": pruned,
        "pending_at_dispatch": dispatch_intact,
        "base_restored": git(recovered, "rev-parse", "HEAD") == base,
        "index_restored": git(recovered, "ls-files", "--stage", "-z") == index,
        "staged_bytes_restored": git(recovered, "show", ":README.md") == staged,
        "working_bytes_restored": contents(recovered / "README.md") == working,
        "deletion_restored": not (recovered / "retired.txt").exists(),
        "untracked_binary_restored": contents(recovered / loose) == binary,
        "status_restored": git(recovered, "status", "--porcelain=v1", "-zuall") == status,
        "operator_work_preserved": (git(owner, "rev-parse", "HEAD") == advanced
                                    and git(owner, "rev-parse", "operator") == advanced
                                    and contents(owner / "later.txt") == b"subsequent operator work"),
    }
    return {"passed": all(observed.values()), "observed": observed}


def observe(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    with patch.dict(os.environ, {**env, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}, clear=True):
        try:
            return exercise(root)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            return {"passed": False, "observed": {"error": str(error), "stderr": str(getattr(error, "stderr", "") or "")}}


def test_dirty_growth_rollback(tmp_path):
    result = observe(tmp_path)
    assert result["passed"], result


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(observe(Path(directory))))
