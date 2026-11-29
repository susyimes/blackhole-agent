"""Exercise the milestone gate with real validators and a finite batch budget."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent.unbound import TurnDecision, evaluate_milestone

VALIDATOR = """\
import sys
import time
from pathlib import Path

name, index, code, delay = sys.argv[1:]
with Path(name).open("a", encoding="utf-8") as stream:
    print(index, file=stream)
time.sleep(float(delay))
sys.exit(int(code))
"""


def observe():
    python = Path(sys.executable)
    path = os.pathsep.join((str(python.parent), os.environ.get("PATH", "")))
    outcomes = {}
    with tempfile.TemporaryDirectory(prefix="bh-validation-coverage-") as directory, patch(
        "blackhole_agent.validation_env.ensure_validation_environment"
    ), patch("blackhole_agent.unbound.run_workspace_goal_watchdog", return_value=None), patch.dict(
        os.environ, PATH=path
    ):
        root = Path(directory)
        (root / "check.py").write_text(VALIDATOR, encoding="utf-8")
        for name, codes, delay, timeout in (
            ("green", [0] * 7, 0, 10),
            ("late_failure", [0] * 5 + [23, 0], 0, 10),
            ("deadline", [0] * 8, 2, 1),
        ):
            commands = [f'"{python.name}" check.py {name} {i} {code} {delay}' for i, code in enumerate(codes)]
            source = "src/blackhole_agent/validation_replay.py"
            decision = TurnDecision.from_payload({
                "status": "milestone", "capability_delta": "Update runtime", "outcome_evidence": [source],
                "validation": [{"command": command, "exit_code": 0} for command in commands],
            })
            gate = evaluate_milestone(decision, changed_paths=[source], workspace=root, replay_timeout=timeout)
            log = root / name
            ran = [int(i) for i in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
            receipts = gate.validation_replay
            outcomes[name] = {
                "accepted": gate.accepted, "ran": ran, "exits": [row["reproduced_exit_code"] for row in receipts],
                "ordered_receipts": [row["command"] for row in receipts] == commands,
                "timed_out": [i for i, row in enumerate(receipts) if row.get("timed_out")],
                "unstarted": [i for i, row in enumerate(receipts) if row.get("not_run")],
                "reported_unstarted": [i for i, command in enumerate(commands) if any(
                    "batch deadline" in reason and reason.endswith(command) for reason in gate.reasons
                )],
            }
    green, failure, deadline = (outcomes[key] for key in ("green", "late_failure", "deadline"))
    passed = (
        all(result["ordered_receipts"] for result in outcomes.values())
        and green["accepted"] and green["ran"] == list(range(7)) and green["exits"] == [0] * 7
        and not failure["accepted"] and failure["ran"] == green["ran"] and failure["exits"] == [0] * 5 + [23, 0]
        and not deadline["accepted"] and 0 < len(deadline["timed_out"]) <= 5
        and deadline["timed_out"] + deadline["unstarted"] == list(range(8))
        and bool(deadline["ran"]) and set(deadline["ran"]).issubset(deadline["timed_out"])
        and deadline["unstarted"] == deadline["reported_unstarted"]
    )
    return {"passed": passed, "observed": outcomes}


def test_milestone_validation_coverage():
    outcome = observe()
    assert outcome["passed"], outcome["observed"]


if __name__ == "__main__":
    print(json.dumps(observe()))
