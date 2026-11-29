"""Observe mission admission before and after a helper-only controller release."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROBE = Path(__file__).resolve()
HELPER = Path("src/blackhole_agent/kernel_resume.py")
GOALS = ["Scan the north queue", "Scan the south queue"]
CONTRACTS = ["North queue is empty", "South queue is empty"]


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()


def create_release(repo, source):
    shutil.copytree(source, repo / "src" / "blackhole_agent", ignore=shutil.ignore_patterns("__pycache__"))
    git(repo, "init", "-qb", "main")
    for key, value in (("user.name", "Acceptance Probe"), ("user.email", "probe@example.invalid"),
                       ("core.autocrlf", "false")):
        git(repo, "config", key, value)
    (repo / ".gitignore").write_text(".blackhole-agent/\n__pycache__/\n", encoding="utf-8")
    helper = repo / HELPER
    original = helper.read_bytes()
    for index, branch in enumerate(("main", "release")):
        if index:
            git(repo, "switch", "-qc", branch)
        helper.write_bytes(original + (
            "\ndef bind_create_fields(*args, **kwargs):\n"
            f"    return {GOALS[index]!r}, {CONTRACTS[index]!r}, 'fixture'\n"
        ).encode())
        git(repo, "add", ".")
        git(repo, "commit", "-qm", f"Update queue policy for {branch}")
    git(repo, "switch", "-q", "main")
    return git(repo, "diff", "--name-only", "main", "release").splitlines()


def controller(repo, scratch):
    from blackhole_agent.controller_adoption import adopt_published_controller
    from blackhole_agent.unbound import load_mission, run_continuous_loop, save_mission

    helper = repo / HELPER
    original_times = helper.stat()
    revisions = [git(repo, "rev-parse", branch) for branch in ("main", "release")]
    runs = []

    def run_mission(path, **_):
        mission = load_mission(path)
        checkout = Path(mission.workspace_path)
        runs.append({"goal": mission.goal, "done_when": mission.done_when, "stage": mission.stage,
                     "pinned": mission.base_head == git(checkout, "rev-parse", "HEAD") == revisions[len(runs)],
                     "creation_events": [json.loads(line)["event"]
                                         for line in (path.parent / "events.jsonl").read_text().splitlines()]})
        mission.status = "complete"
        save_mission(path, mission)
        return 0

    def next_wake(*_):
        if runs and git(repo, "rev-parse", "HEAD") == revisions[0]:
            if not adopt_published_controller(repo, revisions[1])["adopted"]:
                raise RuntimeError("fixture release did not fast-forward")
            os.utime(helper, ns=(original_times.st_atime_ns, original_times.st_mtime_ns))
            return False
        return True

    code = run_continuous_loop(repo_path=repo, worktree_parent=scratch / "worktrees", kernel="local",
                               max_missions=2, worktree_gc=False, mission_runner=run_mission, interval_waiter=next_wake)
    return {"runs": runs, "exit": code}


def observe(scratch):
    import blackhole_agent

    repo = scratch / "controller"
    changed = create_release(repo, Path(blackhole_agent.__file__).parent)
    temp = scratch / "tmp"
    temp.mkdir()
    env = dict(os.environ, PYTHONPATH=str(repo / "src"), TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp), UV_OFFLINE="1")
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPYCACHEPREFIX", None)
    process = subprocess.run([sys.executable, str(PROBE), str(repo), str(scratch)],
                             cwd=repo, env=env, capture_output=True, timeout=45)
    if process.returncode:
        raise RuntimeError(process.stderr.decode(errors="replace")[-1500:])
    return {"changed": changed, **json.loads(process.stdout.splitlines()[-1])}


if __name__ == "__main__":
    if len(sys.argv) == 3:
        print(json.dumps(controller(*map(Path, sys.argv[1:]))))
    else:
        with tempfile.TemporaryDirectory(prefix="bh-admission-release-") as directory:
            observed = observe(Path(directory).resolve())
        expected = [{"goal": goal, "done_when": contract, "stage": "execution", "pinned": True,
                     "creation_events": ["mission.created"]} for goal, contract in zip(GOALS, CONTRACTS)]
        passed = observed == {"changed": [HELPER.as_posix()], "runs": expected, "exit": 0}
        print(json.dumps({"passed": passed, "observed": observed}))
