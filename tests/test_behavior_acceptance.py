import sys

import pytest

from blackhole_agent.behavior_acceptance import replay_behavior_acceptance
from blackhole_agent.unbound import TurnDecision, evaluate_milestone
from tests.test_unbound import git, init_repository

VALUE_PROBE = """import json
from seed import VALUE
print(json.dumps({"passed": VALUE == 2, "observed": {"value": VALUE}}))
"""


def fixture(tmp_path, *, value=2, probe=VALUE_PROBE):
    init_repository(tmp_path)
    tests = tmp_path / "tests" / "acceptance"
    tests.mkdir(parents=True)
    (tests / "probe.py").write_text(probe, encoding="utf-8")
    (tmp_path / "src" / "seed.py").write_text(f"VALUE = {value}\n")
    return git(tmp_path, "rev-parse", "HEAD")


def test_same_probe_replayed_on_immutable_baseline_and_candidate(tmp_path):
    baseline = fixture(tmp_path)
    result = replay_behavior_acceptance(tmp_path, baseline, "tests/acceptance/probe.py")
    assert result["ok"], result
    assert result["baseline"]["outcome"]["passed"] is False
    assert result["candidate"]["outcome"]["passed"] is True
    assert len(result["probe_sha256"]) == 64
    assert (tmp_path / "src" / "seed.py").read_text() == "VALUE = 2\n"


def test_snapshot_preserves_binary_edits_and_keeps_probe_writes_private(tmp_path):
    fixture(tmp_path, probe=(
        "# replay-input: samples\n"
        "import json, seed\nfrom pathlib import Path\n"
        "folder = Path(seed.__file__).resolve().parents[1] / 'samples'\n"
        "values = {f.name: f.read_bytes().hex() for f in folder.iterdir()}\n"
        "(folder / 'keep.bin').write_bytes(b'probe wrote here')\n"
        "print(json.dumps({'passed': 'new.bin' in values, 'observed': values}))\n"
    ))
    samples = tmp_path / "samples"
    samples.mkdir()
    (tmp_path / ".gitignore").write_text("ignored.bin\n")
    (samples / "keep.bin").write_bytes(b"\x00\xff\n")
    (samples / "old.bin").write_bytes(b"old")
    git(tmp_path, "add", "samples", ".gitignore")
    git(tmp_path, "commit", "-qm", "binary samples")
    (samples / "old.bin").unlink()
    (samples / "keep.bin").write_bytes(b"\xfe\n\x00")
    (samples / "new.bin").write_bytes(b"new")
    (samples / "ignored.bin").write_bytes(b"local")

    result = replay_behavior_acceptance(tmp_path, "HEAD", "tests/acceptance/probe.py")
    assert result["ok"], result
    assert result["baseline"]["outcome"]["observed"] == {"keep.bin": "00ff0a", "old.bin": "6f6c64"}
    assert result["candidate"]["outcome"]["observed"] == {"keep.bin": "fe0a00", "new.bin": "6e6577"}
    assert (samples / "keep.bin").read_bytes() == b"\xfe\n\x00"


@pytest.mark.parametrize("path", ["../data", "/data", ".git/config", "C:/data"])
def test_invalid_input_stops_before_either_process(tmp_path, path):
    baseline = fixture(tmp_path, probe=f"# replay-input: {path}\nraise AssertionError('should never run')\n")
    result = replay_behavior_acceptance(tmp_path, baseline, "tests/acceptance/probe.py")
    assert not result["ok"] and "unsupported replay input path" in result["error"]
    assert "baseline" not in result and "candidate" not in result


@pytest.mark.parametrize("value", [1, 3])
def test_no_improvement_or_wrong_outcome_cannot_pass(tmp_path, value):
    baseline = fixture(tmp_path, value=value)
    assert not replay_behavior_acceptance(tmp_path, baseline, "tests/acceptance/probe.py")["ok"]


@pytest.mark.parametrize(
    "probe",
    [
        "raise RuntimeError('broken test')",
        "print('{}')",
        "print('not-json')",
        "import json; print(json.dumps({'passed':True,'observed':'a ledger flag'}))",
    ],
)
def test_crash_or_always_green_self_assertion_is_not_evidence(tmp_path, probe):
    baseline = fixture(tmp_path, probe=probe)
    result = replay_behavior_acceptance(tmp_path, baseline, "tests/acceptance/probe.py")
    assert not result["ok"] and result.get("error")


def test_timeout_and_outside_probe_are_rejected(tmp_path):
    baseline = fixture(tmp_path, probe="import time; time.sleep(10)")
    assert not replay_behavior_acceptance(tmp_path, baseline, "../probe.py")["ok"]
    assert not replay_behavior_acceptance(tmp_path, baseline, "tests/acceptance/probe.py", timeout=1)["ok"]


@pytest.fixture
def milestone_gate(tmp_path, monkeypatch):
    baseline = fixture(tmp_path)
    monkeypatch.setattr("blackhole_agent.unbound.run_workspace_goal_watchdog", lambda *a: None)

    def evaluate(*, probe="tests/acceptance/probe.py", status="complete", command_exit=0):
        decision = TurnDecision.from_payload({
            "status": status, "done_when_met": True, "acceptance_probe": probe,
            "capability_delta": "VALUE behavior repaired", "outcome_evidence": ["before/after observed values"],
            "validation": [{"command": f'"{sys.executable}" -c "raise SystemExit({command_exit})"', "exit_code": 0}],
        })
        return evaluate_milestone(decision, workspace=tmp_path, changed_paths=["src/seed.py"], autonomous=True,
                                  baseline_ref=baseline, mission_done_when="The seed API returns 2 for the caller.")

    return evaluate


def test_autonomous_milestone_retains_acceptance_receipt(milestone_gate):
    gate = milestone_gate()
    assert gate.accepted, gate.reasons
    assert any(r["command"] == "controller:behavior-acceptance" and r["ok"] for r in gate.validation_replay)
    assert not milestone_gate(probe="").accepted


def test_failed_behavior_acceptance_is_not_a_command_replay(tmp_path, milestone_gate):
    """A real candidate crash and a failed validation receive separate gate reasons."""
    from blackhole_agent.pattern_register import classify_unbound_turn

    (tmp_path / "src" / "seed.py").write_text("raise RuntimeError('seed failed')\n", encoding="utf-8")
    passing = milestone_gate(status="milestone")
    failing = milestone_gate(status="milestone", command_exit=1)
    assert passing.accepted is False
    assert any("candidate probe crashed" in reason for reason in passing.reasons)
    assert not any("validation replay failed" in reason for reason in passing.reasons)
    assert any("validation replay failed" in reason and "exit 1" in reason for reason in failing.reasons)
    events = classify_unbound_turn({"iteration": 2, "milestone_gate": passing.to_dict()})
    assert events[0]["class_id"] == "milestone_rejected"
