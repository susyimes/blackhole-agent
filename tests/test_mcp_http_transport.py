from pathlib import Path

from blackhole_agent.capability_compounder import default_ledger_path, load_ledger
from blackhole_agent.mcp_http_transport import (
    MCP_HTTP_DONE_WHEN,
    MCP_HTTP_GOAL,
    MCP_HTTP_ID,
    builtin_mcp_http_transport_proof,
)


def test_builtin_proof_serves_streamable_http() -> None:
    report = builtin_mcp_http_transport_proof()
    assert report["ok"] is True, report.get("checks")
    assert report["action"] == "mcp_http_transport"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
    assert report["passed_count"] >= 12
    assert report["mission_goal"] == MCP_HTTP_GOAL
    assert report["done_when"] == MCP_HTTP_DONE_WHEN
    ledger = load_ledger(default_ledger_path(Path(".")))
    capability = ledger.capabilities[MCP_HTTP_ID]
    assert capability.last_proof_exit_code == 0
    assert "http" in capability.tags
    assert "transport" in capability.tags
