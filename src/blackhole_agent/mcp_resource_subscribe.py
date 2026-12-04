"""Stdio reference peer and live proof for watching a resource that gates a tool call."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping

from blackhole_agent.capability_compounder import (
    Capability,
    default_ledger_path,
    load_ledger,
    register_capability,
    save_ledger,
    utc_now_iso,
)
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.mcp_cancellation import MCP_CANCELLATION_GOAL, MCP_CANCELLATION_ID
from blackhole_agent.mcp_client import (
    McpProtocolError,
    McpStdioSession,
    _extract_text,
    _mcp_proof_command,
    echo_server_command,
    extract_resource_text,
    extract_resource_updated,
)
from blackhole_agent.mcp_handshake_isolation import (
    LIVE_HANDSHAKE_TIMEOUT_SECONDS,
    McpPluginSpec,
    connect_mcp_plane,
)
from blackhole_agent.mcp_resources import GATED_TOOL_NAME, MCP_RESOURCES_GOAL, MCP_RESOURCES_ID, _echo_text, _write

SCHEMA_VERSION = 1
MCP_SUBSCRIBE_ID = "capability.mcp-resource-subscribe"
REPO_ROOT = Path(__file__).resolve().parents[2]
WATCH_URI = "resource://blackhole/watch/unlock"
UNLOCK_TOKEN = "BH-WATCH-OK"
LOCKED_TOKEN = "locked"
UNSUBSCRIBED_ERROR = "resource subscription missing"

MCP_SUBSCRIBE_DONE_WHEN = (
    f"capability_exists:{MCP_SUBSCRIBE_ID};"
    f"capability_proved:{MCP_SUBSCRIBE_ID};"
    "no_skill_route"
)
MCP_SUBSCRIBE_GOAL = (
    "Repair MCP resource subscription watch plane: a hosted plugin that "
    "unlocks a resource only after resources/subscribe and "
    "notifications/resources/updated never receives a subscription, so an "
    "update-gated tool cannot see the changed URI and returns an error. "
    "Sessions that skip subscribe stay stale."
)

_ECHO_TOOL = {
    "name": GATED_TOOL_NAME,
    "description": "Return the supplied text plus the unlock token after the watch fires.",
    "inputSchema": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
    "annotations": {"readOnlyHint": True},
}

_WATCH_RESOURCE = {
    "uri": WATCH_URI,
    "name": "watch-unlock",
    "description": "Unlock token that changes only after a resource subscription.",
    "mimeType": "text/plain",
}


def gated_command() -> list[str]:
    """Plugin whose echo tool stays stale until resources/subscribe updates it."""

    return [sys.executable, "-u", "-m", "blackhole_agent.mcp_resource_subscribe", "gated"]


def mcp_subscribe_proof_command() -> str:
    return _mcp_proof_command("mcp_resource_subscribe")


def ensure_mcp_resource_subscribe_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the closer on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=MCP_SUBSCRIBE_ID,
        name="MCP resource subscription watch plane",
        description=(
            "An MCP stdio session subscribes to a resource URI so "
            "notifications/resources/updated can unlock an update-gated tool. "
            "Skip-subscribe sessions stay on the stale snapshot even when "
            "resources/read already works."
        ),
        kind="python",
        entry="blackhole_agent.mcp_resource_subscribe:builtin_mcp_resource_subscribe_proof",
        proof_command=mcp_subscribe_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
            "capability.mcp-resources",
            "capability.mcp-cancellation",
        ),
        behavior_paths=(
            "src/blackhole_agent/mcp_client.py",
            "src/blackhole_agent/mcp_resource_subscribe.py",
            "src/blackhole_agent/mcp_handshake_isolation.py",
            "src/blackhole_agent/local_capability_kernel.py",
            "src/blackhole_agent/kernel_leftover.py",
            "src/blackhole_agent/kernel_genesis_diversify.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "A hosted plugin that unlocks only after resources/subscribe and "
            "notifications/resources/updated is first-class: Unbound subscribes, "
            "consumes the update, and the update-gated tool returns the sealed "
            "payload, while skip-subscribe sessions stay stale and siblings keep "
            "serving."
        ),
        tags=("mcp", "resources", "subscribe", "watch", "jsonrpc"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
        source_mission_id="20260831T084342Z-2b73817f",
        source_milestone=1,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def _subscription_missing(result: Mapping[str, Any]) -> bool:
    return result.get("isError") is True and UNSUBSCRIBED_ERROR in _extract_text(result)


def builtin_mcp_resource_subscribe_proof() -> dict[str, Any]:
    """Hermetic proof: resources/subscribe plus updated unlocks a gated plugin."""

    from blackhole_agent.kernel_genesis_diversify import DIVERSITY_CATALOG
    from blackhole_agent.mcp_http_transport import _finish_transport_proof

    catalog = DIVERSITY_CATALOG
    resource_ids = leftover_marker_ids(MCP_RESOURCES_GOAL)
    cancellation_ids = leftover_marker_ids(MCP_CANCELLATION_GOAL)
    subscribe_ids = leftover_marker_ids(MCP_SUBSCRIBE_GOAL)
    checks = {
        "denylists_self": MCP_SUBSCRIBE_ID in LOCAL_DENYLIST,
        "leftover_marker": subscribe_ids == (MCP_SUBSCRIBE_ID,),
        "resources_goal_is_not_subscribe": resource_ids == (MCP_RESOURCES_ID,),
        "cancellation_goal_is_not_subscribe": cancellation_ids == (MCP_CANCELLATION_ID,),
        "resources_marker_stays_resources": MCP_SUBSCRIBE_ID not in resource_ids,
        "cancellation_marker_stays_cancellation": MCP_SUBSCRIBE_ID not in cancellation_ids,
        "subscribe_goal_is_not_resources": MCP_RESOURCES_ID not in subscribe_ids,
        "schema_version": SCHEMA_VERSION == 1,
        "catalog_names_subscribe": (len(catalog) > 21 and catalog[21]["id"] == MCP_SUBSCRIBE_ID
                                    and catalog[20]["id"] == MCP_CANCELLATION_ID),
    }
    with McpStdioSession(gated_command(), timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS) as session:
        resources = session.list_resources()["resources"]
        checks["gated_lists_watch_uri"] = any(isinstance(item, Mapping) and item.get("uri") == WATCH_URI
                                              for item in resources)
        checks["naive_read_stays_locked"] = extract_resource_text(session.read_resource(WATCH_URI)) == LOCKED_TOKEN
        unread = session.call_tool(GATED_TOOL_NAME, {"text": "nope"})
        checks["naive_skip_subscribe_is_error"] = _subscription_missing(unread)
        checks["naive_did_not_subscribe"] = session.subscribed_uris == []
        checks["naive_got_no_updated_notification"] = WATCH_URI not in extract_resource_updated(session.server_notifications)
        try:
            session.subscribe_resource("resource://blackhole/watch/missing")
        except McpProtocolError as exc:
            checks["unknown_subscribe_fail_closed"] = "unknown resource" in str(exc).lower()
        else:
            checks["unknown_subscribe_fail_closed"] = False

        advertised = session.server_capabilities.get("resources")
        checks["gated_advertises_subscribe"] = isinstance(advertised, Mapping) and advertised.get("subscribe") is True
        session.subscribe_resource(WATCH_URI)
        checks["subscribe_records_uri"] = WATCH_URI in session.subscribed_uris
        checks["updated_notification_was_received"] = WATCH_URI in extract_resource_updated(session.server_notifications)
        checks["subscribed_read_is_unlocked"] = extract_resource_text(session.read_resource(WATCH_URI)) == UNLOCK_TOKEN
        served = session.call_tool(GATED_TOOL_NAME, {"text": "gate-me"})
        checks["update_gated_call_succeeds"] = _extract_text(served) == f"gate-me|{UNLOCK_TOKEN}"
        session.unsubscribe_resource(WATCH_URI)
        relocked = session.call_tool(GATED_TOOL_NAME, {"text": "after-unsub"})
        checks["unsubscribe_re_locks_tool"] = WATCH_URI not in session.subscribed_uris and _subscription_missing(relocked)

    plugins = [McpPluginSpec("gated", gated_command()), McpPluginSpec("live", echo_server_command())]
    with connect_mcp_plane(plugins) as plane:
        plane.list_resources("gated")
        plane.read_resource("gated", WATCH_URI)
        unread = plane.call_tool("gated", GATED_TOOL_NAME, {"text": "nope"})
        sibling = _echo_text(plane, "live", "still-here")
        checks["skip_subscribe_stays_on_plane"] = (
            _subscription_missing(unread) and sibling == "still-here"
            and not plane.plane_failed and plane.live_names == ("gated", "live")
        )
        plane.subscribe_resource("gated", WATCH_URI)
        gated = _echo_text(plane, "gated", "from-gated")
        sibling = _echo_text(plane, "live", "from-echo")
        checks["sibling_echo_still_serves"] = (not plane.plane_failed and plane.live_names == ("gated", "live")
                                              and gated == f"from-gated|{UNLOCK_TOKEN}" and sibling == "from-echo")

    return _finish_transport_proof(
        checks, action="mcp_resource_subscribe", catalog_label="subscribe", binding="genesis_bind_resource_subscribe",
        capability_id=MCP_SUBSCRIBE_ID, goal=MCP_SUBSCRIBE_GOAL, done_when=MCP_SUBSCRIBE_DONE_WHEN,
        register=ensure_mcp_resource_subscribe_capability,
    )


def run_stub_server() -> int:
    """Serve one resource whose subscription unlocks the echo tool."""
    subscribed = False
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        method = message.get("method")
        if method == "notifications/initialized":
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        result: dict[str, Any] = {}
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}, "resources": {"subscribe": True}},
                "serverInfo": {"name": "blackhole-resource-subscribe-gated", "version": "0"},
            }
        elif method == "tools/list":
            result = {"tools": [_ECHO_TOOL]}
        elif method == "resources/list":
            result = {"resources": [_WATCH_RESOURCE]}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method in ("resources/read", "resources/subscribe", "resources/unsubscribe"):
            uri = str(params.get("uri") or "")
            if uri != WATCH_URI:
                _write({**reply, "error": {"code": -32002, "message": f"unknown resource: {uri}"}})
                continue
            if method == "resources/read":
                text = UNLOCK_TOKEN if subscribed else LOCKED_TOKEN
                result = {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]}
            else:
                subscribed = method == "resources/subscribe"
                if subscribed:
                    _write({"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": uri}})
        elif method == "tools/call":
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            text = f"{arguments.get('text') or ''}|{UNLOCK_TOKEN}" if subscribed else UNSUBSCRIBED_ERROR
            result = {"content": [{"type": "text", "text": text}], "isError": not subscribed}
        elif method != "ping":
            if message["id"] is not None:
                _write({**reply, "error": {"code": -32601, "message": f"method not found: {method}"}})
            continue
        _write({**reply, "result": result})
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "gated":
        raise SystemExit(f"unknown MCP resource-subscribe stub mode: {args[:1]}")
    return run_stub_server()


if __name__ == "__main__":
    raise SystemExit(main())
