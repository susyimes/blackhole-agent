"""Inspect the original validator output from a rejected Unbound turn."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from blackhole_agent.unbound import KernelTurnResult, UnboundMission, build_turn_prompt, load_mission, run_unbound_turn, save_mission


VALIDATOR = """\
import sys
from pathlib import Path

mode = int(sys.argv[1])
with Path('calls').open('a', encoding='ascii') as log:
    print(mode, file=log)
for name, stream in [('stdout', sys.stdout), ('stderr', sys.stderr)]:
    stream.buffer.write(f'first failure {mode} on {name}\\n'.encode() + b'\\xff' + b'x' * (8000 if mode == 23 else 600000))
raise SystemExit(mode)
"""


def observe(root):
    repo = root / "checkout"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.PIPE).decode().strip()

    git("init", "-qb", "mission")
    validator = repo / "src/validator.py"
    validator.parent.mkdir()
    validator.write_text("raise SystemExit(0)\n", encoding="utf-8")
    git("add", "src/validator.py")
    git("-c", "user.name=Probe", "-c", "user.email=probe@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--no-verify", "-qm", "Initial validator")
    head = git("rev-parse", "HEAD")
    state_path = root / "mission/state.json"
    save_mission(state_path, UnboundMission(
        schema_version=1, mission_id="failure-evidence", created_at="", updated_at="", repo_path=str(repo),
        workspace_path=str(repo), branch="mission", target_branch="mission", base_head=head,
        last_milestone_head=head, goal="Update the real validator", done_when="The validator succeeds.",
        stage="execution", selection_checked=True, operator_supplied=True,
    ))
    quote = subprocess.list2cmdline if os.name == "nt" else shlex.join
    modes = (23, 0, 7, 8, 9)
    commands = [quote([sys.executable, "src/validator.py", str(mode)]) for mode in modes]

    def tick(state, *_args, **_kwargs):
        validator.write_text(VALIDATOR, encoding="utf-8")
        return KernelTurnResult(state.kernel, json.dumps({
            "status": "milestone", "capability_delta": "Run the updated checks.",
            "outcome_evidence": ["Validator output"],
            "validation": [{"command": command, "exit_code": 0} for command in commands],
        }), "", (), "")

    run_unbound_turn(state_path, kernel_runner=tick)
    turn_path = state_path.parent / "turns/0001/turn.json"
    turn = json.loads(turn_path.read_bytes())
    rows = turn["milestone_gate"]["validation_replay"]
    streams = {}
    for mode, row in zip(modes, rows):
        for name, evidence in row.get("failure_output", {}).items():
            log = (turn_path.parent / evidence["path"]).read_bytes() if "path" in evidence else b""
            expected = f"first failure {mode} on {name}\n".encode() + b"\xff" + b"x" * (8000 if mode == 23 else 600000)
            streams[f"{mode}/{name}"] = {
                "stored": len(log), "total": evidence["total_bytes"],
                "exact_prefix": expected.startswith(log) and evidence["stored_bytes"] == len(log)
                and evidence["total_bytes"] == len(expected),
            }
    stored = sum(path.stat().st_size for path in turn_path.parent.glob("validation-output-*/*.log"))
    calls = (repo / "calls").read_text().splitlines() if (repo / "calls").exists() else []
    observed = {
        "rejected": turn["effective_status"] == "continue" and git("rev-parse", "HEAD") == head,
        "exit_codes": [row["reproduced_exit_code"] for row in rows], "calls": calls,
        "head_missing_from_tail": "first failure 23" not in rows[0]["stdout_tail"],
        "receipt_visible_on_resume": str(turn_path) in build_turn_prompt(load_mission(state_path), {}, state_path=state_path),
        "streams": streams, "stored_bytes": stored,
    }
    passed = (
        observed["rejected"] and observed["exit_codes"] == list(modes) and calls == list(map(str, modes))
        and observed["head_missing_from_tail"] and observed["receipt_visible_on_resume"]
        and set(streams) == {f"{mode}/{name}" for mode in (23, 7, 8, 9) for name in ("stdout", "stderr")}
        and all(item["exact_prefix"] for item in streams.values())
        and all(item["stored"] == item["total"] for key, item in streams.items() if key.startswith("23/"))
        and all(0 < streams[f"7/{name}"]["stored"] <= 256 * 1024 for name in ("stdout", "stderr"))
        and all(streams[f"9/{name}"]["stored"] == 0 for name in ("stdout", "stderr"))
        and stored == sum(item["stored"] for item in streams.values()) == 1024 * 1024
    )
    return {"passed": passed, "observed": observed}


def test_validation_failure_evidence(tmp_path):
    outcome = observe(tmp_path)
    assert outcome["passed"], outcome["observed"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-validation-evidence-") as directory:
        print(json.dumps(observe(Path(directory))))
