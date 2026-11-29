"""Recover Git delivery across transport loss, peer commits and controller restarts."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import unbound


def git(repo, *args, env=None):
    return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()


def peer_commit(receiver, parent=""):
    tree = git(receiver, "rev-parse", "main^{tree}")
    return git(receiver, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid",
               "commit-tree", tree, *(["-p", parent] if parent else []), "-m", "peer release")


def worker(root, phase):
    repo = root / "publisher"

    def transport(command, **kwargs):
        if command[:2] == ["git", "push"]:
            destination = git(repo, "remote", "get-url", "--push", "release", env=kwargs.get("env"))
            if phase == "first" and destination.endswith("mirror.git"):
                os._exit(73)
            with (root / "pushes.txt").open("a", encoding="utf-8") as log:
                log.write(f"{phase} {Path(destination).name}\n")
            if phase == "lost" and destination.endswith("primary.git"):
                subprocess.run(command, **kwargs, check=True)
                primary = root / "primary.git"
                release = git(primary, "rev-parse", "main")
                git(primary, "update-ref", "refs/heads/main", peer_commit(primary, release), release)
                return subprocess.CompletedProcess(command, 1, "", "fatal: Empty reply from server")
        return subprocess.run(command, **kwargs)

    return unbound.run_continuous_loop(
        repo_path=repo, publish_remote="release", worktree_gc=False, wait_first=True,
        interval_waiter=lambda *_: True, command_runner=transport,
    )


def observe(root, case):
    root.mkdir()
    repo, primary, mirror = (root / name for name in ("publisher", "primary.git", "mirror.git"))
    git(root, "init", "-qb", "main", str(repo))
    git(repo, "config", "user.name", "Publication fixture")
    git(repo, "config", "user.email", "publication@example.invalid")
    git(repo, "commit", "--allow-empty", "-qm", "seed")
    seed = git(repo, "rev-parse", "HEAD")
    for peer in (primary, mirror):
        git(root, "clone", "--bare", "--no-local", "-q", str(repo), str(peer))
    git(repo, "remote", "add", "release", primary.as_posix())
    for peer in (primary, mirror):
        git(repo, "remote", "set-url", "--add", "--push", "release", peer.as_posix())
    git(repo, "commit", "--allow-empty", "-qm", "reviewed release")
    release = git(repo, "rev-parse", "HEAD")
    unbound_dir = unbound.mission_root(repo)
    mission = unbound_dir / "missions" / "release" / "state.json"
    unbound.save_mission(mission, unbound.UnboundMission(
        1, "release", "", "", str(repo), str(repo), "release", "main",
        status="complete", milestone_count=1, last_milestone_head=release,
    ))
    unbound.latest_pointer_path(repo).write_text(json.dumps({"state_path": str(mission)}), encoding="utf-8")

    def start(phase):
        env = dict(os.environ, PYTHONPATH=str(Path(unbound.__file__).resolve().parents[1]), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, __file__, str(root), phase], env=env, capture_output=True, timeout=35)
        return result.returncode, result.stderr.decode("utf-8", errors="replace")[-600:]

    def heads():
        seen = [git(peer, "for-each-ref", "--format=%(objectname)", "refs/heads/main") for peer in (primary, mirror)]

        def contains(peer, tip):
            return tip and subprocess.run(
                ["git", "merge-base", "--is-ancestor", release, tip], cwd=peer, stderr=subprocess.PIPE,
            ).returncode == 0

        labels = {seed: "seed", release: "reviewed", "": "absent"}
        return [labels.get(tip) or ("advanced" if contains(peer, tip) else "unrelated")
                for peer, tip in zip((primary, mirror), seen)]

    first_exit, first_error = start("lost" if case == "lost" else "first")
    partial = heads()
    if case == "deleted":
        git(mirror, "update-ref", "-d", "refs/heads/main", seed)
    if case in {"advanced", "unrelated"}:
        descendant = peer_commit(primary, release if case == "advanced" else "")
        git(primary, "update-ref", "refs/heads/main", descendant, release)
    primary_before = git(primary, "rev-parse", "main")
    if case == "lost":
        second_exit, second_error = None, ""
    else:
        git(repo, "commit", "--allow-empty", "-qm", "later local commit")
        second_exit, second_error = start("restart")
    state = json.loads(unbound.continuous_loop_state_path(repo).read_bytes())
    pushes = root / "pushes.txt"
    return {
        "exits": [first_exit, second_exit], "process_errors": [first_error, second_error],
        "before_restart": partial, "after_restart": heads(),
        "pushes": pushes.read_text(encoding="utf-8").splitlines() if pushes.exists() else [],
        "published": state["publish_count"] == 1,
        "terminal_refusal": bool(state["last_publish_error"] and not state["pending_publish_ref"]),
        "primary_preserved": git(primary, "rev-parse", "main") == primary_before,
        "published_primary": state["last_published_ref"] == primary_before,
    }


def acceptance(root):
    paths = {"unchanged": ["reviewed", "reviewed"], "advanced": ["advanced", "reviewed"],
             "lost": ["advanced", "reviewed"], "deleted": ["reviewed", "absent"],
             "unrelated": ["unrelated", "seed"]}
    cases = {name: observe(root / name, name) for name in paths}
    passed = True
    for name, row in cases.items():
        refused = name in {"deleted", "unrelated"}
        lost = name == "lost"
        pushes = ["lost primary.git", "lost mirror.git"] if lost else ["first primary.git"]
        if not (lost or refused):
            pushes.append("restart mirror.git")
        passed &= (
            row["exits"] == ([0, None] if lost else [73, 0])
            and row["before_restart"] == (paths[name] if lost else ["reviewed", "seed"])
            and row["after_restart"] == paths[name] and row["pushes"] == pushes
            and row["published"] == row["published_primary"] == (not refused)
            and row["primary_preserved"] and row["terminal_refusal"] == refused
        )
    return {"passed": passed, "observed": cases}


def test_publication_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    result = acceptance(tmp_path)
    assert result["passed"], result["observed"]


if __name__ == "__main__":
    os.environ.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if len(sys.argv) > 1:
        sys.exit(worker(Path(sys.argv[1]), sys.argv[2]))
    with tempfile.TemporaryDirectory(prefix="publication restart ") as temporary:
        print(json.dumps(acceptance(Path(temporary))))
