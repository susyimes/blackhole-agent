from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from blackhole_agent.capability_compounder import default_ledger_path, load_ledger
from blackhole_agent.mcp_client import _extract_text
from blackhole_agent.mcp_handshake_isolation import LIVE_HANDSHAKE_TIMEOUT_SECONDS
from blackhole_agent.mcp_http_auth import (
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    MCP_HTTP_AUTH_DONE_WHEN,
    MCP_HTTP_AUTH_GOAL,
    MCP_HTTP_AUTH_ID,
    UNLOCK_TOKEN,
    builtin_mcp_http_auth_proof,
    start_protected_mcp_server,
)
from blackhole_agent.mcp_http_transport import McpHttpSession
from blackhole_agent.mission_selection import assess_mission_selection


def test_skip_token_stays_401_and_bearer_unlocks_echo() -> None:
    with start_protected_mcp_server() as hosted:
        with closing(HTTPConnection(*hosted.server.server_address, timeout=LIVE_HANDSHAKE_TIMEOUT_SECONDS)) as conn:
            conn.request("POST", "/mcp", body=b'{"jsonrpc":"2.0","method":"initialize","id":1}')
            challenge = conn.getresponse()
            assert challenge.status == 401 and "resource_metadata=" in challenge.headers["WWW-Authenticate"]
            challenge.read()
            assert conn.sock is not None
            conn.request("GET", "/.well-known/oauth-protected-resource")
            with conn.getresponse() as metadata:
                assert metadata.status == 200

        live = McpHttpSession(
            hosted.mcp_url,
            timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS,
            client_id=DEFAULT_CLIENT_ID,
            client_secret=DEFAULT_CLIENT_SECRET,
            authorize_on_401=True,
            listen_event_stream=False,
        )
        try:
            live.start()
            echoed = _extract_text(live.call_tool("echo", {"text": "auth-ok"}))
            assert live.server_info["name"] == "blackhole-protected-mcp"
            assert echoed == f"auth-ok|{UNLOCK_TOKEN}"
            assert live.access_token
        finally:
            live.kill()


def test_builtin_proof_seals_http_auth() -> None:
    report = builtin_mcp_http_auth_proof()
    assert report["ok"] is True, report.get("checks")
    assert report["action"] == "mcp_http_auth"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
    assert report["passed_count"] >= 12
    assert report["mission_goal"] == MCP_HTTP_AUTH_GOAL
    assert report["done_when"] == MCP_HTTP_AUTH_DONE_WHEN
    ledger = load_ledger(default_ledger_path(Path(".")))
    capability = ledger.capabilities[MCP_HTTP_AUTH_ID]
    assert capability.last_proof_exit_code == 0
    assert "oauth" in capability.tags
    assert "bearer" in capability.tags


def test_selection_gate_rejects_ledger_only_http_auth_family(tmp_path: Path) -> None:
    gate = assess_mission_selection(
        tmp_path,
        MCP_HTTP_AUTH_GOAL,
        MCP_HTTP_AUTH_DONE_WHEN,
        history=(),
    )
    assert gate.accepted is False
    assert gate.reasons == (
        "marginal_value_gate: ledger registration/self-proof alone is not an outcome acceptance contract",
    )
    assert gate.scalar_extension is False
