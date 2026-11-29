"""Interrupt the continuous controller around a real Git checkout and restart it."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.STDOUT).strip()


def controller(root, phase):
    from blackhole_agent import unbound

    if phase == "state":
        write = unbound.atomic_write_json

        def interrupt_pointer(path, data):
            if path.name == "latest-mission.json":
                os._exit(73)
            return write(path, data)

        unbound.atomic_write_json = interrupt_pointer

    def runner(command, **kwargs):
        if command[-6:-3] != ["worktree", "add", "-b"]:
            return subprocess.run(command, **kwargs)
        with (root / "allocations").open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(command[-3:]) + "\n")
        if phase == "before":
            os._exit(73)
        result = subprocess.run(command, **kwargs)
        if result.returncode == 0 and phase == "after":
            os._exit(73)
        return result

    def run_mission(path, **_):
        mission = unbound.load_mission(path)
        worktree = Path(mission.workspace_path)
        (root / "executed.json").write_text(json.dumps({"path": str(worktree), "branch": mission.branch,
            "head": git(worktree, "rev-parse", "HEAD"), "model": mission.model,
            "payload": (worktree / "payload.txt").read_text(encoding="utf-8"),
            "created_events": len((path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()),
        }), encoding="utf-8")
        mission.status = "complete"
        unbound.save_mission(path, mission)
        return 0

    return unbound.run_continuous_loop(repo_path=root / "repo", worktree_parent=root / "trees", kernel="grok",
        model="original" if phase != "restart" else "replacement", max_missions=1, worktree_gc=False,
        command_runner=runner, mission_runner=run_mission, interval_waiter=lambda *_: False)


def observe(root, phase):
    repo, home, tmp = (root / name for name in ("repo", "home", "tmp"))
    for directory in (repo, home, tmp):
        directory.mkdir(parents=True)
    git(repo, "init", "-qb", "main")
    git(repo, "config", "user.name", "Acceptance Probe")
    git(repo, "config", "user.email", "probe@example.invalid")
    content = repo / "payload.txt"
    content.write_text("original", encoding="utf-8")
    git(repo, "add", "payload.txt")
    git(repo, "commit", "-qm", "initial")
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), TEMP=str(tmp), TMP=str(tmp), UV_OFFLINE="1")
    command = [sys.executable, str(Path(__file__).resolve()), str(root)]
    interrupt = "after" if phase in {"dirty", "partial"} else phase
    first = subprocess.run([*command, interrupt],
                           env=env, capture_output=True, timeout=30)
    if first.returncode != 73:
        return {"interruption_exit": first.returncode, "error": first.stderr.decode(errors="replace")[-500:]}
    trace = root / "allocations"
    branch, initial, pinned = json.loads(trace.read_text(encoding="utf-8").splitlines()[0])
    draft = Path(initial) / "operator.txt"
    if phase in {"dirty", "partial"}:
        draft.write_bytes(b"unpublished notes")
    if phase == "partial":
        (Path(initial) / "payload.txt").unlink()
        git(repo, "worktree", "lock", "--reason", "initializing", initial)
    content.write_text("new target", encoding="utf-8")
    git(repo, "commit", "-qam", "advance main")
    again = subprocess.run([*command, "restart"], env=env, capture_output=True, timeout=30)
    if again.returncode:
        return {"restart_exit": again.returncode, "error": again.stderr.decode(errors="replace")[-500:]}
    run = json.loads((root / "executed.json").read_bytes())
    return dict(same_checkout=Path(run["path"]) == Path(initial) and run["branch"] == branch,
                pinned_git_head=run["head"] == pinned, model=run["model"], payload=run["payload"],
                created_events=run["created_events"], allocations=len(trace.read_text(encoding="utf-8").splitlines()),
                draft_preserved=draft.is_file() and draft.read_bytes() == b"unpublished notes",
                initializing_lock_preserved="locked initializing" in git(repo, "worktree", "list", "--porcelain"))


def main():
    with tempfile.TemporaryDirectory(prefix="bh-interrupted-create-") as directory:
        observed = {phase: observe(Path(directory) / phase, phase)
                    for phase in ("before", "after", "state", "dirty", "partial")}
    resumed = dict(same_checkout=True, pinned_git_head=True, model="original", payload="original",
                   created_events=1, draft_preserved=False, initializing_lock_preserved=False)
    replaced = dict(same_checkout=False, pinned_git_head=False, model="replacement", payload="new target",
                    created_events=1, allocations=2, draft_preserved=True, initializing_lock_preserved=False)
    return {"passed": observed == {"before": dict(resumed, allocations=2), "after": dict(resumed, allocations=1),
                                   "state": dict(resumed, allocations=1), "dirty": replaced,
                                   "partial": dict(replaced, initializing_lock_preserved=True)}, "observed": observed}


if __name__ == "__main__":
    if len(sys.argv) == 3:
        raise SystemExit(controller(Path(sys.argv[1]), sys.argv[2]))
    print(json.dumps(main()))
