from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.pattern_register import classify_unbound_turn
from blackhole_agent.validation_replay import (
    VALIDATION_REPLAY_FAILED,
    VALIDATION_REPLAY_RESILIENCE_ID,
    _LATER_OCCURRENCE_PROOF,
    builtin_validation_replay_resilience_proof,
)


def test_builtin_proof_closes_validation_replay_failed_class():
    report = builtin_validation_replay_resilience_proof()
    assert report["ok"] is True, report.get("failed")
    assert report["action"] == "validation_replay_resilience"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])


def test_classify_timeout_stays_validation_replay_failed():
    gate = {"requested": True, "accepted": False,
            "reasons": [f"validation replay timed out: {_LATER_OCCURRENCE_PROOF}"]}
    events = classify_unbound_turn({"iteration": 286, "milestone_gate": gate})
    assert events[0]["class_id"] == VALIDATION_REPLAY_FAILED


def test_leftover_binds_validation_replay_resilience():
    leftover = (
        "Repair validation replay timeout: a true capability proof is rejected "
        "because controller replay times out on a long command."
    )
    assert leftover_marker_ids(leftover) == (VALIDATION_REPLAY_RESILIENCE_ID,)
