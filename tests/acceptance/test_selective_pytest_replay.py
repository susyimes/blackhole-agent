# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Attribute a rejected pytest run using its original test selection."""

import json
import os
import sys
import tempfile
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import promotion_replay, validation_replay


def observe(root):
    helper = Path(promotion_replay.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = run_path(str(helper))["PromotionFixture"](root)
    seed, tariff = "invoice cases/test_z_seed.py", "invoice cases/test_a_tariff.py"
    (fixture.repo / seed).parent.mkdir()
    files = {
        "pytest.ini": "[pytest]\nmarkers = smoke: invoice smoke test\naddopts = -rN\n",
        seed: """
@pytest.mark.smoke
@pytest.mark.parametrize('day', ['weekday - late', 'weekend'])
def test_selected_seed(day):
    catalog.steps.append(day)
""",
        tariff: """
@pytest.mark.smoke
def test_outside_keyword():
    catalog.steps.append('excluded keyword')

def test_selected_outside_marker():
    catalog.steps.append('excluded marker')

@pytest.mark.smoke
@pytest.mark.parametrize('batch', ['evening shift', *range(40)])
def test_selected_apply_rate(batch):
    if batch == 'evening shift':
        catalog.active = True

@pytest.mark.smoke
def test_selected_tariff():
    assert not catalog.active or catalog.rate == 7

@pytest.mark.smoke
def test_selected_seed_context():
    assert catalog.steps == ['weekday - late']
""",
    }
    for name, source in files.items():
        prefix = "import catalog, pytest\n" if name.endswith(".py") else ""
        (fixture.repo / name).write_text(prefix + source, encoding="ascii")
    state = "steps = []\nactive = False\nrate = "
    catalog = fixture.repo / "catalog.py"
    catalog.write_text(state + "7\n", encoding="ascii")
    baseline = fixture.commit("Publish tariff 7")
    catalog.write_text(state + "9\n", encoding="ascii")
    fixture.git("add", "catalog.py")
    tree = fixture.git("write-tree")
    command = (
        f'python -m pytest "{seed}::test_selected_seed[weekday - late]" "{tariff}" '
        '-q --tb=short -k "selected and not extra" -m smoke'
    )
    path = os.pathsep.join((str(Path(sys.executable).parent), fixture.env["PATH"]))
    with patch.dict(os.environ, {**fixture.env, "PATH": path}):
        check, = validation_replay.reproduce_resilient(fixture.repo, [{"command": command, "exit_code": 0}],
                                                      timeout=20, turn_dir=root)
    snapshot = {"command": "controller:behavior-acceptance", "baseline_commit": baseline, "candidate_tree": tree}
    promotion_replay.retain_rejected_pytest_snapshot(fixture.repo, snapshot, [check])
    dirty = fixture.dirty(catalog)

    def diagnose(row, *options, **kwargs):
        gate = dict(accepted=False, requested=True, validation_replay=[snapshot, row])
        fixture.receipt.write_text(json.dumps({"milestone_gate": gate}), encoding="ascii")
        return fixture.diagnose(*options, **kwargs)

    exit_code, report = diagnose(check)
    victim = tariff + "::test_selected_tariff"
    predecessor = tariff + "::test_selected_apply_rate[evening shift]"
    order_exit, order = diagnose(check, "--isolate-pytest-order", victim, timeout=35)
    isolation = order.get("test_order_isolation", {})
    trials = {tuple(row["nodes"]): row for row in isolation.get("trials", ())}
    refused, denial = diagnose({**check, "command": command + " -p no:terminal"})
    failed = [row["nodeid"] for row in check.get("pytest_failures", ())]
    exits = [report.get(side, {}).get("exit_code") for side in ("target", "candidate")]
    attribution = [(row["reported"], row["phase"], row["outcome"]) for row in report["cases"]]
    witness = isolation.get("nodes")
    alone = trials.get((victim,), {}).get("status")
    failure = isolation.get("failure")
    preserved = fixture.state() == dirty
    passed = (check["reproduced_exit_code"] == 1 and failed == [victim] and exits == [0, 1] and exit_code == 0
              and tree in snapshot.get("retained_refs", {}).values() and attribution == [(victim, "call", "introduced")]
              and refused == 1 and "no failed standalone" in denial.get("error", "") and preserved
              and order_exit == 0 and isolation.get("status") == "order_dependent" and witness == [predecessor, victim]
              and alone == "passed" and bool(failure) and failure == trials.get((predecessor, victim), {}).get("failure"))
    return {"passed": passed, "observed": {"recorded_failures": failed, "snapshot_exits": exits,
            "attribution": attribution, "witness": witness, "victim_alone": alone, "failure": failure,
            "checkout_preserved": preserved, "isolation_exit": order_exit, "error": report.get("error")}}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-selective-pytest-") as directory:
        print(json.dumps(observe(Path(directory))))
