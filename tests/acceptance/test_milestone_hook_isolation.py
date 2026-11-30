"""A Git hook can refuse a milestone without stranding the mission."""

import json
import subprocess
import tempfile
from pathlib import Path

from blackhole_agent import unbound
from blackhole_agent.unbound import KernelTurnResult, UnboundMission, load_mission, run_unbound_turn, save_mission


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()


def observe(root, hook_exit):
    repo = root / "checkout"
    repo.mkdir(parents=True)
    git(repo, "init", "-qb", "mission")
    for key, value in (
        ("user.name", "Probe"), ("user.email", "probe@example.invalid"),
        ("commit.gpgSign", "false"), ("core.hooksPath", ".git/test-hooks"),
    ):
        git(repo, "config", key, value)
    source = repo / "src/result.py"
    source.parent.mkdir()
    source.write_bytes(b"VALUE = 0\n")
    git(repo, "add", "src/result.py")
    git(repo, "commit", "-qm", "Original")
    base, index = git(repo, "rev-parse", "HEAD"), repo / ".git/index"
    source.write_bytes(b"VALUE = 1\n")
    git(repo, "add", "src/result.py")
    addition = repo / "src/added.py"
    addition.write_bytes(b"ADDED = True\n")
    before_index = index.read_bytes()

    hooks = repo / ".git/test-hooks"
    hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_bytes(
        b"#!/bin/sh\n"
        b"echo mutation >> .git/hook-log\n"
        b"blob=$(printf 'VALUE = 9\\n' | git hash-object -w --stdin) || exit 1\n"
        b"git update-index --cacheinfo \"100644,$blob,src/result.py\" || exit 1\n"
        + f"exit {hook_exit}\n".encode()
    )
    hook.chmod(0o755)
    path = root / "state.json"
    save_mission(path, UnboundMission(
        1, "hook-probe", "", "", str(repo), str(repo), "mission", "mission",
        goal="Deliver the approved result", done_when="The checkout reads the approved result.",
        stage="execution", selection_checked=True, operator_supplied=True, base_head=base, last_milestone_head=base,
    ))

    def decide(state, *args, **kwargs):
        return KernelTurnResult(state.kernel, json.dumps({
            "status": "complete", "done_when_met": True, "capability_delta": "Deliver the checked result.",
            "outcome_evidence": ["The validation reads both approved modules."],
            "validation": [{"exit_code": 0, "command": 'python -c "import runpy; '
                            "assert runpy.run_path('src/result.py')['VALUE']==1; "
                            'assert runpy.run_path(\'src/added.py\')[\'ADDED\']"'}],
        }), "", (), "")

    try:
        first = run_unbound_turn(path, kernel_runner=decide)
        result = first["effective_status"]
        reasons = first["milestone_gate"]["reasons"]
    except RuntimeError as exc:
        result, reasons = "error", [str(exc)]
    observed = {
        "result": result, "reasons": reasons, "head_unchanged": git(repo, "rev-parse", "HEAD") == base,
        "branch_history_unchanged": git(repo, "reflog", "--format=%H", "mission").splitlines() == [base],
        "index_unchanged": index.read_bytes() == before_index,
        "staged_result": git(repo, "show", ":src/result.py"),
        "working_result": source.read_text().strip(), "originally_untracked": addition.exists(),
        "milestones": load_mission(path).milestone_count,
    }
    refused = (
        result == "continue" and any("milestone commit failed" in reason for reason in reasons)
        and observed["head_unchanged"] and observed["branch_history_unchanged"] and observed["index_unchanged"]
        and observed["working_result"] == observed["staged_result"] == "VALUE = 1"
        and addition.exists() and not observed["milestones"]
    )
    if refused:
        hook.write_bytes(b"#!/bin/sh\necho clean >> .git/hook-log\n")
        retry = run_unbound_turn(path, kernel_runner=decide)
        observed["retry"] = {
            "result": retry["effective_status"], "commits": git(repo, "rev-list", "--count", f"{base}..HEAD"),
            "result_file": git(repo, "show", "HEAD:src/result.py"),
            "added_file": git(repo, "show", "HEAD:src/added.py"),
            "clean_checkout": not git(repo, "status", "--short"),
            "hook_runs": (repo / ".git/hook-log").read_text().splitlines(),
            "milestones": load_mission(path).milestone_count,
        }
    return refused and observed["retry"] == {
        "result": "complete", "commits": "1", "result_file": "VALUE = 1", "added_file": "ADDED = True",
        "clean_checkout": True, "hook_runs": ["mutation", "clean"], "milestones": 1,
    }, observed


if __name__ == "__main__":
    # This small repository has no capabilities. Its validation still runs through Git and the real gate.
    unbound.run_workspace_goal_watchdog = lambda _: {"ok": True}
    with tempfile.TemporaryDirectory(prefix="bh-hook-probe-") as directory:
        rows = {code: observe(Path(directory) / str(code), code) for code in (0, 1)}
    print(json.dumps({"passed": all(passed for passed, _ in rows.values()),
                      "observed": {code: result for code, (_, result) in rows.items()}}))
