# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Recover rejected pytest failures and stalls after Git GC."""

import json
import os
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import suite_shards
from blackhole_agent.unbound import TurnDecision, evaluate_milestone


def observe(root, mode):
    transient, stalled = mode == "transient", mode == "stalled"
    root.mkdir(exist_ok=True)
    helpers = Path(suite_shards.__file__).resolve().parents[2] / "tests/acceptance"
    fixture = runpy.run_path(str(helpers / "test_promotion_locked_dependencies.py"))["PromotionFixture"](
        root, BH_TEST_SKIP_BASELINE="",
    )
    source = fixture.repo / "src/pricing.py"
    source.parent.mkdir()
    source.write_text("RATE = 125\n", encoding="ascii")
    (fixture.repo / "tests/acceptance").mkdir(parents=True)
    marker = root / "unavailable"
    setup = """
from pathlib import Path
import pytest

@pytest.fixture(autouse=True)
def invoice():
    marker = Path(%r)
    if marker.exists():
        marker.unlink()
        raise RuntimeError('invoice store temporarily busy')
""" % str(marker)
    test = "from src.pricing import RATE\n\ndef test_invoice():\n    assert RATE in %r\n" % ((125, 999) if transient else (125,),)
    if stalled:
        test += (
            "\nimport os, pytest\nfrom threading import Event\n\n@pytest.fixture(autouse=True)\ndef invoice():\n"
            "    if RATE == 999:\n        Event().wait()\n"
            "    if os.getenv('BH_TEST_SKIP_BASELINE'):\n        pytest.skip('baseline tariff unavailable')\n"
        )
    (fixture.repo / "tests/test_invoice.py").write_text((setup if transient else "") + test, encoding="utf-8")
    if transient:
        (fixture.repo / "pytest.ini").write_text("[pytest]\naddopts = -rN\n", encoding="ascii")
    (fixture.repo / "tests/acceptance/quote.py").write_text(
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
        if transient:
            marker.touch()
        gate = evaluate_milestone(decision, changed_paths=["src/pricing.py"], workspace=fixture.repo, autonomous=True,
                                  baseline_ref=baseline, candidate_tree=candidate, turn_dir=root,
                                  replay_timeout=5 if stalled else 15)
    acceptance, original = gate.validation_replay
    fixture.receipt.write_text(json.dumps({"milestone_gate": gate.to_dict()}), encoding="ascii")

    old_branch = fixture.git("symbolic-ref", "--short", "HEAD")
    fixture.git("checkout", "--orphan", "replacement")
    source.write_text("RATE = 300\n", encoding="ascii")
    fixture.commit("replace the original history")
    fixture.git("branch", "-D", old_branch)
    fixture.git("reflog", "expire", "--expire=now", "--all")
    fixture.git("gc", "--prune=now")
    before = fixture.dirty(source)
    def diagnose(**env):
        replay = fixture.run(sys.executable, "-m", "blackhole_agent.suite_shards", "--replay-promotion",
                             str(fixture.receipt), "--shard-timeout", "5" if stalled else "15", **env)
        return replay.returncode, json.loads(replay.stdout)

    exit_code, report = diagnose()
    old, new = (report.get(name, {}) for name in ("target", "candidate"))
    cases = [(row["phase"], row["outcome"], row["candidate"].get("nodeid")) for row in report["cases"]]
    observed = dict(original_exit=original["reproduced_exit_code"], replay_exit=exit_code,
                    baseline_exit=old.get("exit_code"), candidate_exit=new.get("exit_code"), cases=cases,
                    checkout_preserved=fixture.state() == before, replay_error=new.get("error") or report.get("error"),
                    retention_error=acceptance.get("retention_error"))
    node = "tests/test_invoice.py::test_invoice"
    checkout_preserved = observed["checkout_preserved"]
    snapshots_match = (old.get("commit"), new.get("tree")) == (baseline, candidate)
    if stalled:
        expected = {"nodeid": node, "phase": "setup"}
        case = next(iter(report["cases"]), {})
        observed.update(timed_out=original["timed_out"], initial_timeout=original.get("pytest_timeout"),
                        replay_timeout=new.get("active"), baseline_status=case.get("target", {}).get("status"),
                        retained_snapshots=len(acceptance.get("retained_refs", {})))
        skip_code, skipped = diagnose(BH_TEST_SKIP_BASELINE="1") if observed["retained_snapshots"] else (None, {})
        skipped_case = next(iter(skipped.get("cases", [])), {})
        observed["skipped_baseline"] = [skip_code, skipped_case.get("target", {}).get("status"),
                                       skipped_case.get("outcome"), skipped_case.get("candidate", {}).get("status")]
        passed = (not gate.accepted and acceptance["ok"] and observed["timed_out"]
                  and observed["initial_timeout"] == observed["replay_timeout"] == expected
                  and cases == [("setup", "introduced_timeout", node)] and observed["baseline_status"] == "passed"
                  and exit_code == observed["baseline_exit"] == 0 and observed["retained_snapshots"] == 2
                  and snapshots_match
                  and observed["skipped_baseline"] == [1, "skipped", "inconclusive", "timed_out"]
                  and checkout_preserved and fixture.state() == before)
        return {"passed": passed, "observed": observed}
    phase, outcome, candidate_exit = ("setup", "not_reproduced", 0) if transient else ("call", "introduced", 1)
    passed = (not gate.accepted and acceptance["ok"] and original["reproduced_exit_code"] == 1
              and exit_code == 0 and (old.get("exit_code"), new.get("exit_code")) == (0, candidate_exit)
              and cases == [(phase, outcome, node)] and checkout_preserved and snapshots_match)
    if transient:
        expected = {"nodeid": node, "phase": "setup", "message": "RuntimeError: invoice store temporarily busy"}
        observed.update(initial_failure=next(iter(report["cases"]), {}).get("original"),
                        summary_absent="short test summary info" not in original["stdout_tail"])
        passed = passed and observed["initial_failure"] == expected and observed["summary_absent"]
    return {"passed": passed, "observed": observed}


def test_rejected_pytest_evidence(tmp_path):
    for mode in ("persistent", "transient", "stalled"):
        result = observe(tmp_path / mode, mode)
        assert result["passed"], result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-rejected-git-") as directory:
        print(json.dumps(observe(Path(directory), "stalled")))
