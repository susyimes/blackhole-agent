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
def test_selected_tariff():
    assert catalog.steps == ['weekday - late']
    assert catalog.rate == 7
""",
    }
    for name, source in files.items():
        prefix = "import catalog, pytest\n" if name.endswith(".py") else ""
        (fixture.repo / name).write_text(prefix + source, encoding="ascii")
    catalog = fixture.repo / "catalog.py"
    catalog.write_text("steps = []\nrate = 7\n", encoding="ascii")
    baseline = fixture.commit("Publish tariff 7")
    catalog.write_text("steps = []\nrate = 9\n", encoding="ascii")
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

    def diagnose(row):
        fixture.receipt.write_text(json.dumps({"milestone_gate": {
            "accepted": False, "requested": True, "validation_replay": [snapshot, row],
        }}), encoding="ascii")
        return fixture.diagnose()

    exit_code, report = diagnose(check)
    legacy_code, legacy = diagnose({**check, "pytest_failures": []})
    refused, denial = diagnose({**check, "command": command + " -p no:terminal"})
    observed = {
        "original_exit": check["reproduced_exit_code"],
        "original_nodes": [row["nodeid"] for row in check.get("pytest_failures", ())],
        "retained_tree": tree in snapshot.get("retained_refs", {}).values(),
        "replay_exit": exit_code,
        "snapshot_exits": [report.get(role, {}).get("exit_code") for role in ("target", "candidate")],
        "attribution": [[row["reported"], row["phase"], row["outcome"]] for row in report["cases"]],
        "quiet_receipt_attributed": legacy_code == 0 and [row["outcome"] for row in legacy["cases"]] == ["introduced"],
        "unsupported_option_refused": refused == 1 and "no failed standalone" in denial.get("error", ""),
        "checkout_preserved": fixture.state() == dirty,
    }
    victim = tariff + "::test_selected_tariff"
    return {"observed": {**observed, "error": report.get("error")}, "passed": observed == {
        "original_exit": 1, "original_nodes": [victim], "retained_tree": True, "replay_exit": 0,
        "snapshot_exits": [0, 1], "attribution": [[victim, "call", "introduced"]],
        "quiet_receipt_attributed": True, "unsupported_option_refused": True, "checkout_preserved": True,
    }}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-selective-pytest-") as directory:
        print(json.dumps(observe(Path(directory))))
