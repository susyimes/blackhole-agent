"""Shared selection, routing and trace checks for local tool proofs."""

import json
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from blackhole_agent.capability_compounder import atomic_write_json, legacy_pipeline_was_used
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.tool_routing import (
    DEFAULT_EXECUTABLE_TOOL_PROVIDERS, EXECUTABLE_TOOL_ROUTE, MCP_TOOL_PROVIDER, UNSUPPORTED_TOOL_ROUTE,
    ToolDescriptor, build_tool_routing_preflight, local_memory_tool_descriptor, route_tool_descriptor,
)


def marker_checks(name: str, capability_id: str, goal: str,
                  peers: Mapping[str, tuple[str, str]]) -> dict[str, bool]:
    markers = leftover_marker_ids(goal)
    checks = {"denylists_self": capability_id in LOCAL_DENYLIST, "leftover_marker": markers == (capability_id,)}
    for peer, (peer_id, peer_goal) in peers.items():
        peer_markers = leftover_marker_ids(peer_goal)
        checks[f"{peer}_goal_is_not_{name}"] = peer_markers == (peer_id,)
        checks[f"{name}_goal_is_not_{peer}"] = peer_id not in markers
        checks[f"{peer}_marker_stays_{peer}"] = capability_id not in peer_markers
    return checks


def distinct_goal(goal: str, peer: str) -> bool:
    from blackhole_agent.mission_selection import semantic_signature, semantic_similarity

    return semantic_similarity(semantic_signature(goal), semantic_signature(peer)) < 0.82


def routing_checks(name: str, descriptor: ToolDescriptor, provider: str) -> dict[str, bool]:
    remote = ToolDescriptor(name=f"remote_{name}", provider=MCP_TOOL_PROVIDER)
    required = ("local_memory", name)
    providers = (*DEFAULT_EXECUTABLE_TOOL_PROVIDERS, provider)
    mcp = route_tool_descriptor(remote)
    default = route_tool_descriptor(descriptor)
    opted = route_tool_descriptor(descriptor, executable_providers=providers)
    naive = build_tool_routing_preflight([local_memory_tool_descriptor(), remote], required_tool_names=required)
    live = build_tool_routing_preflight([local_memory_tool_descriptor(), descriptor], required_tool_names=required,
                                        executable_providers=providers)
    return {
        f"naive_mcp_{name}_is_unsupported": (mcp.route == UNSUPPORTED_TOOL_ROUTE
                                             and mcp.reasons == (f"unsupported_provider:{MCP_TOOL_PROVIDER}",)),
        f"default_{name}_provider_is_unsupported": (default.route == UNSUPPORTED_TOOL_ROUTE
                                                    and f"unsupported_provider:{provider}" in default.reasons),
        f"opted_in_{name}_is_executable": opted.executable is True and opted.route == EXECUTABLE_TOOL_ROUTE,
        f"naive_preflight_missing_{name}": naive["ok"] is False and naive["missing_required_tool_names"] == [name],
        "opted_in_preflight_ok": live["ok"] is True and name in live["executable_tool_names"]
                                 and not live["missing_required_tool_names"],
    }


def trace_checks(live: Path, verify: Callable[[Path], dict]) -> dict[str, bool]:
    original = verify(live)
    clone = live.with_name("tampered")
    shutil.copytree(live, clone)
    path = clone / "execution.json"
    trace = json.loads(path.read_bytes())
    trace["sentinel"] = "forged"
    atomic_write_json(path, trace)
    return {"sealed_trace_verifies": original["ok"] is True, "tampered_trace_fails": verify(clone)["ok"] is False}


def finish_proof(name: str, capability_id: str, goal: str, done_when: str, checks: dict[str, bool],
                 register: Callable[[], Any]) -> dict[str, Any]:
    from blackhole_agent.kernel_genesis_bind import _register_proved
    from blackhole_agent.kernel_genesis_diversify import DIVERSITY_CATALOG, _prepare_exhausted_catalog, bind_gate_passing_successor
    from blackhole_agent.mission_selection import assess_mission_selection

    with tempfile.TemporaryDirectory(prefix=f"{name}-bind-") as tmp:
        root = Path(tmp)
        _prepare_exhausted_catalog(root)
        for entry in DIVERSITY_CATALOG:
            if entry["id"] != capability_id:
                _register_proved(root, entry["id"])
        gate = assess_mission_selection(root, goal, done_when, history=[])
        successor, contract, source = bind_gate_passing_successor(root)
    checks[f"exhausted_catalog_rejects_ledger_only_{name}"] = (
        not gate.accepted and successor != goal and capability_id not in contract and source != f"genesis_bind_{name}"
    )
    checks["exhausted_catalog_stays_unbound_without_gate_passing_successor"] = (successor, contract, source) == ("", "", "")
    checks["no_skill_route"] = not legacy_pipeline_was_used()
    ok = all(checks.values())
    if ok:
        register()
    return {"ok": ok, "action": f"{name}_actuation", "checks": checks, "passed_count": sum(checks.values()),
            "check_count": len(checks), "used_skill_route_discovery": legacy_pipeline_was_used(),
            "mission_goal": goal, "done_when": done_when}
