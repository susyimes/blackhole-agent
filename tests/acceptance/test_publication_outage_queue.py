"""Keep local reviewed work moving while Git delivery is offline."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import unbound


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def worker(root, phase):
    completed, waits = 0, 0

    def transport(command, **kwargs):
        if phase == "offline" and command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 1, "", "fatal: Could not resolve host: receiver.invalid")
        if command[:2] == ["git", "push"]:
            with (root / "pushes").open("a", encoding="utf-8") as log:
                log.write(command[-1].partition(":")[0] + "\n")
        return subprocess.run(command, **kwargs)

    def run_mission(path, **kwargs):
        nonlocal completed
        completed += 1
        state = unbound.load_mission(path)
        checkout = Path(state.workspace_path)
        file = f"invoice-{completed}.txt"
        (checkout / file).write_text(f"invoice {completed}\n", encoding="utf-8")
        git(checkout, "add", file)
        git(checkout, "commit", "-qm", f"Review invoice {completed}")
        state.status, state.milestone_count = "complete", 1
        state.last_milestone_head = git(checkout, "rev-parse", "HEAD")
        with (root / "missions").open("a", encoding="utf-8") as log:
            log.write(state.last_milestone_head + "\n")
        unbound.save_mission(path, state)
        if phase == "offline" and completed == 2:
            os._exit(73)  # The mission is durable. The loop has not queued it yet.
        return 0

    def wait(*args):
        nonlocal waits
        waits += 1
        return phase != "offline" or waits >= 4

    return unbound.run_continuous_loop(
        repo_path=root / "publisher", publish_remote="receiver", worktree_parent=root / "worktrees",
        worktree_gc=False, wait_first=phase != "offline", interval_waiter=wait,
        mission_runner=run_mission, command_runner=transport,
    )


def observe(root):
    repo, receiver = root / "publisher", root / "receiver.git"
    git(root, "init", "-qb", "main", str(repo))
    git(repo, "config", "user.name", "Invoice reviewer")
    git(repo, "config", "user.email", "reviewer@example.invalid")
    git(repo, "commit", "--allow-empty", "-qm", "Seed")
    seed = git(repo, "rev-parse", "HEAD")
    git(root, "clone", "--bare", "--no-local", "-q", str(repo), str(receiver))
    git(repo, "remote", "add", "receiver", receiver.as_posix())

    def start(phase):
        # Keep unrelated worktree activity outside the fixture's storage admission scan.
        env = dict(os.environ, PYTHONPATH=str(Path(unbound.__file__).resolve().parents[1]),
                   TEMP=str(root), TMP=str(root), TMPDIR=str(root))
        result = subprocess.run([sys.executable, __file__, str(root), phase], env=env, capture_output=True, timeout=30)
        return result.returncode, result.stderr.decode("utf-8", errors="replace")[-500:]

    offline = start("offline")
    unchanged = git(receiver, "rev-parse", "main") == seed
    delivered, repeated = start("recovery"), start("recovery")
    missions, pushes = [log.read_text(encoding="utf-8").splitlines() if log.exists() else []
                        for log in (root / "missions", root / "pushes")]
    history = git(receiver, "rev-list", "--reverse", f"{seed}..main").splitlines()
    files = git(receiver, "ls-tree", "--name-only", "main").splitlines()
    passed = (offline == (73, "") and unchanged and delivered == repeated == (0, "")
              and len(missions) == 2 and history == pushes == missions and files == ["invoice-1.txt", "invoice-2.txt"])
    return {"passed": passed, "observed": {"workers": [offline, delivered, repeated], "receiver_unchanged": unchanged,
                                            "local_revisions": missions, "pushes": pushes, "receiver_history": history,
                                            "receiver_files": files}}


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if len(sys.argv) > 1:
        sys.exit(worker(Path(sys.argv[1]), sys.argv[2]))
    with tempfile.TemporaryDirectory(prefix="bh-delivery-outage-") as directory:
        print(json.dumps(observe(Path(directory))))
