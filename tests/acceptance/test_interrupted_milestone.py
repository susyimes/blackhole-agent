"""Recover Unbound turns interrupted while committing or writing their journals."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import mission_journal_bound, unbound

ORDINARY = {"continue_before_event": "continue", "continue_after_event": "continue", "blocked_after_event": "blocked"}


def git(workspace, *args):
    return subprocess.check_output(["git", *args], cwd=workspace, stderr=subprocess.PIPE, text=True).strip()


def worker(path, mode, crash):
    def kernel(state, prompt, turn_dir, **kwargs):
        with path.with_name("kernel.log").open("a", encoding="utf-8") as log:
            log.write(f"{state.session_id or 'fresh'}\n")
        decision = {
            "status": "complete",
            "done_when_met": True,
            "capability_delta": "Publish the approved result.",
            "outcome_evidence": ["The validator reads the approved result from the checkout."],
            "validation": [{
                "command": 'python -c "from pathlib import Path; Path(\'checks.log\').open(\'a\').write(\'run\'+chr(10)); '
                           'assert Path(\'result.txt\').read_text().strip() == \'approved\'"',
                "exit_code": 0,
            }],
        }
        if mode in ORDINARY:
            decision = {"status": ORDINARY[mode], "summary": "Provider returned the original decision."}
        elif mode == "followup":
            decision["status"] = "milestone"
        return unbound.KernelTurnResult(state.kernel, json.dumps(decision), "approved-session", (), "")

    def commands(command, **kwargs):
        commit = command[:2] == ["git", "commit"]
        if crash and commit and mode in {"before_commit", "conflict"}:
            os._exit(57)
        result = subprocess.run(command, **kwargs)
        if crash and commit and mode == "after_commit" and result.returncode == 0:
            os._exit(57)
        return result

    save = unbound.save_mission

    def checkpoint(state_path, state):
        if crash and (mode == "after_journal" or mode.endswith("_after_event")) and state.iteration:
            os._exit(57)
        save(state_path, state)

    unbound.save_mission = checkpoint
    if crash and mode == "continue_before_event":
        write_record = mission_journal_bound._atomic_json

        def exit_after_record(path, record):
            write_record(path, record)
            os._exit(57)

        mission_journal_bound._atomic_json = exit_after_record
    # The tiny fixture has no application registry. Its own validation command
    # runs through the real milestone gate and checks the Git checkout.
    unbound.run_workspace_goal_watchdog = lambda _workspace: {"ok": True}
    unbound.run_unbound_turn(path, kernel_runner=kernel, command_runner=commands)


def observe(root, mode):
    workspace = root / "checkout"
    workspace.mkdir(parents=True)
    git(workspace, "init", "-qb", "mission")
    git(workspace, "config", "user.name", "Probe")
    git(workspace, "config", "user.email", "probe@example.invalid")
    git(workspace, "config", "commit.gpgSign", "false")
    source = workspace / "result.txt"
    (workspace / ".git/info/exclude").write_text("checks.log\n", encoding="utf-8")
    source.write_text("original\n", encoding="utf-8")
    git(workspace, "add", "result.txt")
    git(workspace, "commit", "-qm", "original")
    base = git(workspace, "rev-parse", "HEAD")
    source.write_text("approved\n", encoding="utf-8")
    state_path = root / "state.json"
    unbound.save_mission(state_path, unbound.UnboundMission(
        1, "fixture", "", "", str(workspace), str(workspace), "mission", "mission",
        goal="Publish a verified result", done_when="The result reads approved.",
        stage="execution", selection_checked=True, operator_supplied=True, base_head=base, last_milestone_head=base,
    ))

    def launch(crash, scenario=mode):
        return subprocess.run([sys.executable, __file__, str(state_path), scenario, str(int(crash))],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)

    first = launch(True)
    pending_state = unbound.load_mission(state_path)
    if first.returncode != 57:
        return {"setup_exit": first.returncode, "detail": first.stderr[-700:],
                "reasons": [row["milestone_gate"]["reasons"] for row in pending_state.recent_turns]}
    if mode == "conflict":
        git(workspace, "commit", "-qm", "operator commit with the same tree")
        source.write_text("operator draft\n", encoding="utf-8")
    if mode == "after_commit":
        pending = root / "turns/0001/pending-turn.json"
        if pending.exists():
            pending.rename(pending.with_name("accepted-milestone.json"))
    previous_head = git(workspace, "rev-parse", "HEAD")
    second = launch(False)
    state = unbound.load_mission(state_path)
    head = git(workspace, "rev-parse", "HEAD")
    log = state_path.with_name("events.jsonl")
    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    runs = state_path.with_name("kernel.log")
    observed = {
        "pending": [pending_state.status, pending_state.iteration, pending_state.milestone_count],
        "resume": second.returncode,
        "refused_unrelated_head": "HEAD moved to an unrelated commit" in second.stderr,
        "head_unchanged": head == previous_head,
        "checkpoint_matches_head": state.last_milestone_head == head,
        "commits": int(git(workspace, "rev-list", "--count", f"{base}..HEAD")),
        "committed": git(workspace, "show", "HEAD:result.txt"),
        "working": source.read_text(encoding="utf-8").strip(),
        "checkpoint": [state.status, state.iteration, state.milestone_count, state.session_id],
        "kernel_launches": len(runs.read_bytes().splitlines()),
        "validation_runs": len((workspace / "checks.log").read_bytes().splitlines()) if mode not in ORDINARY else 0,
        "events": [events.count(kind) for kind in ("mission.milestone", "turn.completed")],
    }
    if mode == "continue_after_event":
        followup = launch(False, "followup")
        saved = unbound.load_mission(state_path)
        observed["followup"] = {
            "exit": followup.returncode, "status": saved.status, "turn": saved.iteration,
            "milestones": saved.milestone_count, "checkpoint": saved.last_milestone_head == git(workspace, "rev-parse", "HEAD"),
            "sessions": runs.read_text(encoding="utf-8").splitlines(),
            "committed": git(workspace, "show", "HEAD:result.txt"),
        }
    return observed


def passed(mode, row):
    if mode in ORDINARY:
        expected = {
            "pending": ["active", 0, 0], "resume": 0, "refused_unrelated_head": False, "head_unchanged": True,
            "checkpoint_matches_head": True, "commits": 0, "committed": "original", "working": "approved",
            "checkpoint": ["blocked" if ORDINARY[mode] == "blocked" else "active", 1, 0, "approved-session"],
            "kernel_launches": 1, "validation_runs": 0, "events": [0, 1],
        }
        if mode == "continue_after_event":
            expected["followup"] = {"exit": 0, "status": "active", "turn": 2, "milestones": 1, "checkpoint": True,
                                    "sessions": ["fresh", "approved-session"], "committed": "approved"}
        return row == expected
    conflict = mode == "conflict"
    return row == {
        "pending": ["active", 0, 0],
        "resume": int(conflict),
        "refused_unrelated_head": conflict,
        "head_unchanged": mode != "before_commit",
        "checkpoint_matches_head": not conflict,
        "commits": 1,
        "committed": "approved",
        "working": "operator draft" if conflict else "approved",
        "checkpoint": ["active", 0, 0, ""] if conflict else ["complete", 1, 1, "approved-session"],
        "kernel_launches": 1,
        "validation_runs": 1,
        "events": [0, 0] if conflict else [1, 1],
    }


def test_recovered_work_can_advance_to_a_milestone(tmp_path):
    result = observe(tmp_path, "continue_after_event")
    assert passed("continue_after_event", result), result


if __name__ == "__main__":
    if len(sys.argv) > 1:
        worker(Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "1")
    else:
        with tempfile.TemporaryDirectory(prefix="bh-milestone-") as directory:
            observed = {mode: observe(Path(directory) / mode, mode)
                        for mode in ("before_commit", "after_commit", "after_journal", "conflict", *ORDINARY)}
        print(json.dumps({"passed": all(passed(mode, row) for mode, row in observed.items()), "observed": observed}))
