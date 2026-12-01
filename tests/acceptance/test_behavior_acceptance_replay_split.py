# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Keep a rejected behavior probe separate from validation command failures."""

import json
import sys
import tempfile
from pathlib import Path
from runpy import run_path

from blackhole_agent import unbound
from blackhole_agent.pattern_register import classify_unbound_turn


def evaluate_seed_gate(repo, baseline, probe, *, exit_code=0, status="milestone"):
    decision = unbound.TurnDecision.from_payload(dict(
        status=status, done_when_met=True, acceptance_probe=probe, capability_delta="seed behavior",
        outcome_evidence=["seed value"],
        validation=[{"command": f'"{sys.executable}" -c "raise SystemExit({exit_code})"', "exit_code": 0}],
    ))
    return unbound.evaluate_milestone(decision, workspace=repo, changed_paths=["src/seed.py"],
                                      autonomous=True, baseline_ref=baseline, mission_done_when="The API returns 2.")


def observe(root, *, crash=False):
    helper = Path(unbound.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    source = fixture.write("src/seed.py", "VALUE = 1\n")
    probe = "tests/acceptance/probe.py"
    fixture.write(probe, "import json\nfrom seed import VALUE\nprint(json.dumps(dict(passed=VALUE == 2, observed=VALUE)))\n")
    baseline = fixture.commit("seed release")
    source.write_text("raise RuntimeError('seed failed')\n" if crash else "VALUE = 3\n", encoding="utf-8")

    passing = evaluate_seed_gate(fixture.repo, baseline, probe)
    failing = evaluate_seed_gate(fixture.repo, baseline, probe, exit_code=1)
    category = classify_unbound_turn({"iteration": 1, "milestone_gate": passing.to_dict()})[0]["class_id"]
    failures = [reason for reason in failing.reasons if reason.startswith("validation replay failed:")]
    expected = "candidate probe crashed" if crash else "the same probe must show baseline passed=false and candidate passed=true"
    passed = (any(expected in reason for reason in passing.reasons) and category == "milestone_rejected"
              and len(failures) == 1 and "exit 1" in failures[0] and "controller:behavior-acceptance" not in failures[0]
              and not any(reason.startswith("validation replay failed:") for reason in passing.reasons)
              and not (passing.accepted or failing.accepted))
    return {"passed": passed, "observed": {"passing": passing.reasons, "failing": failing.reasons, "class": category}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-replay-split-") as directory:
        print(json.dumps(observe(Path(directory))))
