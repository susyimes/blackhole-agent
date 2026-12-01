"""Exercise real milestone validators at the batch deadline and across standby."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from blackhole_agent.unbound import TurnDecision, evaluate_milestone

VALIDATOR = """\
import sys
import time

name, index, code, delay = sys.argv[1:]
with open(name, "a", encoding="utf-8") as stream:
    print(index, file=stream)
time.sleep(float(delay))
sys.exit(int(code))
"""


def observe():
    python = Path(sys.executable)
    path = os.pathsep.join((str(python.parent), os.environ.get("PATH", "")))
    outcomes, passed, clock = {}, True, time.monotonic
    with tempfile.TemporaryDirectory(prefix="bh-validation-coverage-") as directory, patch(
        "blackhole_agent.unbound.run_workspace_goal_watchdog", return_value=None
    ), patch.dict(os.environ, PATH=path):
        root = Path(directory)
        (root / "check.py").write_text(VALIDATOR, encoding="utf-8")
        for name, codes, delay, timeout in (
            ("green", [0] * 7, 0, 10),
            ("deadline", [0] * 8, 2, 1),
            ("resume", [0, 0], 0, 10),
            ("resume_late_failure", [0] * 5 + [23, 0], 0, 10),
        ):
            commands = [f'"{python.name}" check.py {name} {i} {code} {delay}' for i, code in enumerate(codes)]
            source = "src/blackhole_agent/validation_replay.py"
            decision = TurnDecision.from_payload({
                "status": "milestone", "capability_delta": "Update runtime", "outcome_evidence": [source],
                "validation": [{"command": command, "exit_code": 0} for command in commands],
            })
            log = root / name
            # The first validator writes its marker before the suspend-inclusive clock jumps.
            with patch.object(time, "monotonic", lambda: clock() + (
                4800 if name.startswith("resume") and log.exists() else 0
            )):
                gate = evaluate_milestone(decision, changed_paths=[source], workspace=root, replay_timeout=timeout)
            receipts = gate.validation_replay
            positions = list(range(len(codes)))
            ran = [int(i) for i in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
            exits = [row["reproduced_exit_code"] for row in receipts]
            unstarted = [i for i, row in enumerate(receipts) if row.get("not_run")]
            outcomes[name] = dict(accepted=gate.accepted, ran=ran, exits=exits, unstarted=unstarted)
            passed &= [row["command"] for row in receipts] == commands
            if name == "deadline":
                timed_out = [i for i, row in enumerate(receipts) if row.get("timed_out")]
                outcomes[name]["timed_out"] = timed_out
                passed &= (not gate.accepted and 0 < len(timed_out) <= 5 and timed_out + unstarted == positions
                           and bool(ran) and set(ran).issubset(timed_out) and all(
                               f"validation replay failed: batch deadline expired before running {commands[i]}"
                               in gate.reasons for i in unstarted
                           ))
            else:
                passed &= gate.accepted == (not any(codes)) and ran == positions and exits == codes
    return {"passed": passed, "observed": outcomes}


def test_milestone_validation_coverage():
    outcome = observe()
    assert outcome["passed"], outcome


if __name__ == "__main__":
    print(json.dumps(observe()))
