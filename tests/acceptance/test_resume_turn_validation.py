# replay-input: capabilities/ledger.json
# replay-input: tests/fixtures/proposal_replay/benign_agent_harness.json
"""Kill the tick between two validation commands and retry it in a new process."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent import unbound

PROBE = "tests/acceptance/test_total.py"
GOAL = "Repair the sum returned to calculator callers."
DONE = "The calculator returns six for two and four."
CASES = ("unchanged", "failing", "edited", "branch", "contract")


def tick(root, interrupt):
    def provider(state, prompt, turn_dir, **kwargs):
        calls = root / "calls"
        with calls.open("a", encoding="utf-8") as stream:
            stream.write("call\n")
        decision = {"status": "continue", "summary": "A fresh review is required.",
                    "mission_goal": state.goal or GOAL, "done_when": state.done_when or DONE}
        if calls.read_text().splitlines() == ["call"]:
            (root / "repo/src/calculator.py").write_text("def total(a, b): return a + b\n")
            decision = {
                "status": "complete", "mission_goal": GOAL, "done_when": DONE, "done_when_met": True,
                "capability_delta": "Return the sum of the supplied numbers.", "outcome_evidence": ["2 + 4 = 6"],
                "acceptance_probe": PROBE,
                "validation": [{"command": f"python verify.py {name}", "exit_code": 0} for name in ("first", "second")],
            }
        return unbound.KernelTurnResult(state.kernel, json.dumps(decision), "calculator-session", (), "")

    if interrupt:
        replay = unbound.replay_validation_command

        def exit_after_check(*args, **kwargs):
            result = replay(*args, **kwargs)
            os._exit(57 if result["ok"] else 58)

        unbound.replay_validation_command = exit_after_check
    unbound.run_unbound_turn(root / "state.json", kernel_runner=provider)


def observe(root, mode):
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    proof = repo / PROBE
    proof.parent.mkdir(parents=True)
    proof.write_text("import json\nfrom calculator import total\nv = total(2, 4)\n"
                     "print(json.dumps({'passed': v == 6, 'observed': {'total': v}}))\n")
    source = repo / "src/calculator.py"
    source.write_text("def total(a, b): return a - b\n")
    (repo / ".gitignore").write_text(".blackhole-agent/\n__pycache__/\n")
    (repo / "verify.py").write_text(
        "from pathlib import Path\nimport sys\nfrom src.calculator import total\n"
        "with Path('../checks').open('a') as f: print(sys.argv[1], file=f)\n"
        "assert total(2, 4) == 6 and not Path('../fail').exists()\n")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE, text=True).strip()

    git("init", "-qb", "mission")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgSign", "false")
    git("add", ".")
    git("commit", "-qm", "Original calculator")
    base = git("rev-parse", "HEAD")
    state_path = root / "state.json"
    bound = mode in ("branch", "contract")
    unbound.save_mission(state_path, unbound.UnboundMission(
        1, "calculator", "", "", str(repo), str(repo), "mission", "mission", kernel="codex",
        stage="execution" if bound else "genesis", selection_checked=bound, goal=GOAL if bound else "",
        done_when=DONE if bound else "", base_head=base, last_milestone_head=base))

    def launch(action):
        return subprocess.run([sys.executable, __file__, action, str(root)], capture_output=True, timeout=35)

    first = launch("interrupt")
    interrupted = unbound.load_mission(state_path)
    interrupted.last_error = f"Worker exited with code {first.returncode}"
    if mode == "contract":
        interrupted.done_when = "The calculator returns eleven for five and six."
    unbound.save_mission(state_path, interrupted)
    if mode == "failing":
        (root / "fail").touch()
    elif mode == "edited":
        source.write_text("def total(a, b): return 100\n")
    elif mode == "branch":
        git("switch", "-qc", "operator")
    second = launch("resume")
    state = unbound.load_mission(state_path)
    events_path = root / "events.jsonl"
    events = [json.loads(line)["event"] for line in events_path.read_bytes().splitlines()] if events_path.exists() else []
    calls, checks = root / "calls", root / "checks"
    gate = state.recent_turns[-1]["milestone_gate"] if state.recent_turns else {}
    return {
        "exits": [first.returncode, second.returncode], "calls": len(calls.read_bytes().splitlines()) if calls.exists() else 0,
        "checks": checks.read_text().splitlines() if checks.exists() else [], "state": [state.status, state.iteration],
        "commits": int(git("rev-list", "--count", f"{base}..HEAD")), "milestones": events.count("mission.milestone"),
        "turns": events.count("turn.completed"), "source": source.read_text().strip(),
        "committed": git("show", "HEAD:src/calculator.py"), "session": state.session_id,
        "replay": [row.get("ok") for row in gate.get("validation_replay", [])], "reasons": gate.get("reasons", []),
    }


def met(mode, row):
    accepted = mode == "unchanged"
    reviewed = mode in ("edited", "branch", "contract")
    original, fixed = ("def total(a, b): return " + expr for expr in ("a - b", "a + b"))
    reasons = row["reasons"]
    if (mode == "failing") != any("validation replay failed:" in reason for reason in reasons):
        return False
    expected = {
        "exits": [57, 0], "calls": 2 if reviewed else 1, "checks": ["first"] if reviewed else ["first", "first", "second"],
        "state": ["complete" if accepted else "active", 1], "commits": int(accepted), "milestones": int(accepted),
        "turns": 1, "source": "def total(a, b): return 100" if mode == "edited" else fixed,
        "committed": fixed if accepted else original, "session": "calculator-session",
        "replay": [] if reviewed else [True, accepted, accepted],
    }
    return all(row[key] == value for key, value in expected.items())


def test_resume_turn_validation(tmp_path):
    for mode in CASES:
        row = observe(tmp_path / mode, mode)
        assert met(mode, row), (mode, row)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        tick(Path(sys.argv[2]), sys.argv[1] == "interrupt")
    else:
        with tempfile.TemporaryDirectory(prefix="bh-validation-retry-") as directory:
            observed = {mode: observe(Path(directory) / mode, mode) for mode in CASES}
        print(json.dumps({"passed": all(met(mode, row) for mode, row in observed.items()), "observed": observed}))
