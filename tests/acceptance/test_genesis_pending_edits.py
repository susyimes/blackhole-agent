"""Compare the checkout before a selection turn with what its successor actually sees."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent.unbound import KernelTurnResult, UnboundMission, run_unbound_turn, save_mission


NOTE = "draft [手稿].bin"
NAMES = ("partial", "removed", "unstaged-delete", "added", NOTE, ".gitignore", "private.note", "rejected")


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE)


def view(work):
    return {
        "head": git(work, "rev-parse", "HEAD").decode().strip(),
        "index": git(work, "ls-files", "--stage", "-z").decode().split("\0")[:-1],
        "status": git(work, "status", "--porcelain=v1", "--no-renames", "-zuall").decode().split("\0")[:-1],
        "working": {name: (work / name).read_bytes().hex() if (work / name).is_file() else None for name in NAMES},
    }


def tick(root):
    work = root / "work"
    entered = {}
    evidence = {}

    def fixture(state, prompt, turn_dir, **kwargs):
        entered.update(view(work))
        if state.iteration == 0:
            original_stage = git(work, "rev-parse", ":partial").decode().strip()
            for name in ("partial", "removed", "unstaged-delete", "added", ".gitignore", "rejected"):
                (work / name).write_bytes(b"candidate\n")
            (work / NOTE).unlink()
            git(work, "add", "-A", "--", *NAMES[:4], ".gitignore", "rejected")
            git(work, "commit", "-qm", "rejected proposal")
            git(work, "prune", "--expire=now")  # The old index was the only owner of the staged draft.
            lookup = subprocess.run(["git", "cat-file", "-e", original_stage], cwd=work, capture_output=True)
            evidence["original_stage_pruned"] = lookup.returncode != 0
            (work / "partial").write_bytes(b"late candidate write")
            decision = {"status": "continue", "mission_goal": "none", "done_when": "none"}
        else:
            decision = {"status": "continue", "mission_goal": "Recover the operator's unfinished manuscript edits.",
                        "done_when": "The exported chapter contains the corrected ending."}
        return KernelTurnResult(state.kernel, json.dumps(decision), "", (), "")

    record = run_unbound_turn(root / "mission/state.json", kernel_runner=fixture)
    return {"accepted": record["selection_gate"]["accepted"], "entered": entered, **evidence}


def observe(root):
    repo, work = root / "repo", root / "work"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    for key, value in (("user.name", "Probe"), ("user.email", "probe@example.invalid"),
                       ("commit.gpgSign", "false"), ("core.autocrlf", "false")):
        git(repo, "config", key, value)
    for name in ("partial", "removed", "unstaged-delete", ".gitignore"):
        (repo / name).write_bytes(b"base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "entry")
    git(repo, "worktree", "add", "-qb", "mission", str(work))
    (work / "partial").write_bytes(b"staged only\x00")
    (work / "added").write_bytes(b"new in index\n")
    git(work, "add", "partial", "added")
    git(work, "rm", "-q", "removed")
    (work / "partial").write_bytes(b"working only\r\n")
    (work / "added").unlink()
    (work / "unstaged-delete").unlink()
    (work / NOTE).write_bytes(bytes(range(8)) + b"\xff")
    (work / ".gitignore").write_bytes(b"private.note\n")
    (work / "private.note").write_bytes(b"local only\x00")
    entry = view(work)
    save_mission(root / "mission/state.json", UnboundMission(
        schema_version=1, mission_id="pending", created_at="", updated_at="", repo_path=str(repo),
        workspace_path=str(work), branch="mission", target_branch="main", base_head=entry["head"],
        last_milestone_head=entry["head"],
    ))
    scratch = root / "scratch"
    scratch.mkdir()
    environment = {**os.environ, "TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch)}

    def fresh_tick():
        raw = subprocess.check_output([sys.executable, __file__, str(root)], env=environment, timeout=45,
                                      stderr=subprocess.PIPE)
        return json.loads(raw)

    first = fresh_tick()
    restored = view(work)
    (work / "rejected").write_bytes(b"left over between attempts")
    second = fresh_tick()
    observed = {
        "rejected": first["accepted"] is False, "successor_accepted": second["accepted"],
        "original_stage_pruned": first["original_stage_pruned"],
        "restored": {key: value == entry[key] for key, value in restored.items()},
        "fresh_controller": {key: value == entry[key] for key, value in second["entered"].items()},
        "staged_blob_restored": git(work, "show", ":partial").hex(),
        "worktree_bytes": restored["working"]["partial"], "untracked_bytes": restored["working"][NOTE],
    }
    passed = (observed["rejected"] and observed["successor_accepted"] and observed["original_stage_pruned"]
              and first["entered"] == entry
              and restored == entry and second["entered"] == entry and git(work, "show", ":partial") == b"staged only\0")
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    if len(sys.argv) == 2:
        print(json.dumps(tick(Path(sys.argv[1]))))
    else:
        with tempfile.TemporaryDirectory(prefix="bh-pending-edits-") as temp:
            try:
                outcome = observe(Path(temp))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                details = getattr(exc, "stderr", None) or str(exc)
                outcome = {"passed": False, "observed": {"error": str(details)[-1600:]}}
            print(json.dumps(outcome))
