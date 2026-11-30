from pathlib import Path

from blackhole_agent.capability_compounder import default_ledger_path, load_ledger
from blackhole_agent.mcp_call_isolation import MCP_CALL_GOAL
from blackhole_agent.mcp_cancellation import (
    MCP_CANCELLATION_DONE_WHEN,
    MCP_CANCELLATION_GOAL,
    MCP_CANCELLATION_ID,
    builtin_mcp_cancellation_proof,
)
from blackhole_agent.mcp_elicitation import MCP_ELICITATION_GOAL
from blackhole_agent.mission_selection import (
    assess_mission_selection,
    capability_family,
    semantic_signature,
    semantic_similarity,
)


def test_builtin_proof_cancels_in_flight_tools_call() -> None:
    report = builtin_mcp_cancellation_proof()
    assert report["ok"] is True, report.get("checks")
    assert report["action"] == "mcp_cancellation"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
    assert report["passed_count"] >= 12
    assert report["mission_goal"] == MCP_CANCELLATION_GOAL
    assert report["done_when"] == MCP_CANCELLATION_DONE_WHEN
    ledger = load_ledger(default_ledger_path(Path(".")))
    capability = ledger.capabilities[MCP_CANCELLATION_ID]
    assert capability.last_proof_exit_code == 0
    assert "cancellation" in capability.tags
    assert "timeout" in capability.tags


def test_selection_gate_rejects_ledger_only_cancellation_family(tmp_path: Path) -> None:
    gate = assess_mission_selection(
        tmp_path,
        MCP_CANCELLATION_GOAL,
        MCP_CANCELLATION_DONE_WHEN,
        history=(),
    )
    assert gate.accepted is False
    assert gate.reasons == (
        "marginal_value_gate: ledger registration/self-proof alone is not an outcome acceptance contract",
    )
    assert gate.scalar_extension is False
    family = capability_family(MCP_CANCELLATION_GOAL)
    assert "timeout" in family
    assert "elicitation" not in family
    assert "sampling" not in family
    assert not family.startswith("kernel-runtime")
    signature = semantic_signature(MCP_CANCELLATION_GOAL)
    for other in (MCP_ELICITATION_GOAL, MCP_CALL_GOAL):
        assert semantic_similarity(signature, semantic_signature(other)) < 0.82
