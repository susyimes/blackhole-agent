# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""The rejected checkout's original regression can be replayed after Git GC."""

import json
import os
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import suite_shards
from blackhole_agent.unbound import TurnDecision, evaluate_milestone


def observe(root):
    helpers = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance"
    fixture = runpy.run_path(str(helpers / "test_promotion_locked_dependencies.py"))["PromotionFixture"](root)
    source = fixture.repo / "src/pricing.py"
    source.parent.mkdir()
    source.write_text("RATE = 125\n", encoding="ascii")
    tests = fixture.repo / "tests"
    (tests / "acceptance").mkdir(parents=True)
    (tests / "test_invoice.py").write_text(
        "from src.pricing import RATE\n\ndef test_invoice():\n    assert RATE == 125\n", encoding="ascii",
    )
    (tests / "acceptance/quote.py").write_text(
        "import json\nfrom pricing import RATE\nprint(json.dumps({'passed': RATE == 999, 'observed': RATE}))\n",
        encoding="ascii",
    )
    baseline = fixture.commit("publish the original rate")
    source.write_text("RATE = 999\n", encoding="ascii")
    fixture.git("add", "src/pricing.py")
    candidate = fixture.git("write-tree")
    decision = TurnDecision.from_payload({
        "status": "milestone", "acceptance_probe": "tests/acceptance/quote.py",
        "capability_delta": "Update the quoted tariff.", "outcome_evidence": ["A customer receives the new quote."],
        "validation": [{"command": "python -m pytest -q tests/test_invoice.py", "exit_code": 0}],
    })
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
    with patch.dict(os.environ, {**fixture.env, "PATH": path}):
        gate = evaluate_milestone(decision, changed_paths=["src/pricing.py"], workspace=fixture.repo, autonomous=True,
                                  baseline_ref=baseline, candidate_tree=candidate, turn_dir=root, replay_timeout=15)
    acceptance, original = gate.validation_replay
    fixture.receipt.write_text(json.dumps({"milestone_gate": gate.to_dict()}), encoding="ascii")

    old_branch = fixture.git("symbolic-ref", "--short", "HEAD")
    fixture.git("checkout", "--orphan", "replacement")
    source.write_text("RATE = 300\n", encoding="ascii")
    fixture.commit("replace the original history")
    fixture.git("branch", "-D", old_branch)
    fixture.git("reflog", "expire", "--expire=now", "--all")
    fixture.git("gc", "--prune=now")
    source.write_text("# staged operator edit\n", encoding="ascii")
    fixture.git("add", "src/pricing.py")
    source.write_text("# unstaged operator edit\n", encoding="ascii")
    before = fixture.state()
    run = fixture.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion",
                      str(fixture.receipt), "--shard-timeout", "15")
    report = json.loads(run.stdout)
    old, new = (report.get(name, {}) for name in ("target", "candidate"))
    cases = [(row["phase"], row["outcome"], row["candidate"].get("nodeid")) for row in report["cases"]]
    observed = dict(original_exit=original["reproduced_exit_code"], replay_exit=run.returncode,
                    baseline_exit=old.get("exit_code"), candidate_exit=new.get("exit_code"), cases=cases,
                    checkout_preserved=fixture.state() == before, replay_error=new.get("error") or report.get("error"),
                    retention_error=acceptance.get("retention_error"))
    passed = (not gate.accepted and acceptance["ok"] and original["reproduced_exit_code"] == 1
              and run.returncode == 0 and (old.get("exit_code"), new.get("exit_code")) == (0, 1)
              and (old.get("commit"), new.get("tree")) == (baseline, candidate)
              and cases == [("call", "introduced", "tests/test_invoice.py::test_invoice")]
              and observed["checkout_preserved"])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-rejected-git-") as directory:
        print(json.dumps(observe(Path(directory))))
