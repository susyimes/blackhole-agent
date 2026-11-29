"""Replay the archived misclassification of a behavior verdict as a shell exit."""

import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent.pattern_register import classify_unbound_turn
from blackhole_agent.unbound import TurnDecision, evaluate_milestone

HARVESTED_ERROR = "the same probe must show baseline passed=false and candidate passed=true"


def check_gate(workspace: Path, exit_code: int):
    def runner(command, **_):
        return subprocess.CompletedProcess(command, exit_code, stdout="[]\n", stderr="")

    decision = TurnDecision.from_payload({
        "status": "milestone",
        "capability_delta": "separate behavior acceptance from command replay",
        "outcome_evidence": ["gate reasons"],
        "validation": [{"command": "python -c \"print('ok')\"", "exit_code": 0}],
        "acceptance_probe": "tests/acceptance/test_behavior_acceptance_replay_split.py",
    })
    with patch("blackhole_agent.unbound.replay_behavior_acceptance",
               return_value={"ok": False, "error": HARVESTED_ERROR}):
        return evaluate_milestone(
            decision, workspace=workspace, changed_paths=["src/seed.py"],
            autonomous=True, baseline_ref="HEAD", command_runner=runner,
        )


def main():
    with tempfile.TemporaryDirectory(prefix="bh-replay-split-") as directory:
        workspace = Path(directory)
        source = workspace / "src/seed.py"
        source.parent.mkdir()
        source.write_text("VALUE = 1\n", encoding="utf-8")
        passing, failing = check_gate(workspace, 0), check_gate(workspace, 1)

    acceptance_failure = f"behavior acceptance failed: {HARVESTED_ERROR}" in passing.reasons
    synthetic = [reason for reason in passing.reasons if reason.startswith("validation replay failed:")]
    real_replay = any(reason.startswith("validation replay failed:") and "exit 1" in reason
                      and "controller:behavior-acceptance" not in reason for reason in failing.reasons)
    events = classify_unbound_turn({"iteration": 1, "milestone_gate": passing.to_dict()})
    class_id = events[0]["class_id"] if events else ""
    observed = {
        "acceptance_failure": acceptance_failure, "synthetic_replay_reasons": synthetic,
        "acceptance_only_class": class_id, "passing_command_reasons": passing.reasons,
        "failing_command_reasons": failing.reasons, "passing_command_accepted": passing.accepted,
        "failing_command_accepted": failing.accepted,
    }
    passed = (acceptance_failure and not synthetic and real_replay and class_id == "milestone_rejected"
              and not (passing.accepted or failing.accepted))
    print(json.dumps(dict(passed=passed, observed=observed)))


if __name__ == "__main__":
    main()
