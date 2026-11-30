from pathlib import Path

from blackhole_agent.kernel_class_closure import CLASS_CLOSURE_REQUIREMENTS, class_is_closed
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.pattern_register import classify_unbound_turn
from blackhole_agent.validation_replay import (
    VALIDATION_REPLAY_FAILED,
    VALIDATION_REPLAY_RESILIENCE_ID,
    _LATER_OCCURRENCE_PROOF,
    builtin_validation_replay_resilience_proof,
    derived_witness_command,
    is_growth_proof_command,
    trusted_witness_command,
)


def test_builtin_proof_closes_validation_replay_failed_class():
    report = builtin_validation_replay_resilience_proof()
    assert report["ok"] is True, report.get("failed")
    assert report["action"] == "validation_replay_resilience"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
    assert VALIDATION_REPLAY_FAILED in CLASS_CLOSURE_REQUIREMENTS
    assert VALIDATION_REPLAY_RESILIENCE_ID in LOCAL_DENYLIST
    assert class_is_closed("unknown-class", Path(".")) is False


def test_growth_proof_rewrites_to_verify_without_naming_one_depth():
    later = derived_witness_command(_LATER_OCCURRENCE_PROOF)
    assert is_growth_proof_command(_LATER_OCCURRENCE_PROOF)
    assert later.endswith("python-nonuple-nested-instance-verify")
    assert not is_growth_proof_command(later)
    assert derived_witness_command('python -c "pass"') == ""
    assert trusted_witness_command(
        {"command": _LATER_OCCURRENCE_PROOF, "exit_code": 0, "witness_command": 'python -c "pass"'}
    ) == later


def test_classify_timeout_stays_validation_replay_failed():
    events = classify_unbound_turn(
        {
            "iteration": 286,
            "milestone_gate": {
                "requested": True,
                "accepted": False,
                "reasons": [
                    "validation replay timed out: uv run python -m "
                    "blackhole_agent.capability_application_growth "
                    "python-nonuple-nested-instance-proof"
                ],
            },
        }
    )
    assert events[0]["class_id"] == VALIDATION_REPLAY_FAILED


def test_leftover_binds_validation_replay_resilience():
    leftover = (
        "Repair validation replay timeout: a true capability proof is rejected "
        "because controller replay times out on a long command."
    )
    assert leftover_marker_ids(leftover) == (VALIDATION_REPLAY_RESILIENCE_ID,)
