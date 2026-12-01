"""Exercise bounded MCP plugin recovery with a stdio peer that fails its first starts."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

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
from blackhole_agent.mcp_client import _mcp_proof_command
from blackhole_agent.godot_actuation import GODOT_ACTUATION_GOAL, GODOT_ACTUATION_ID
from blackhole_agent.mcp_handshake_isolation import (
    DEAD_HANDSHAKE_TIMEOUT_SECONDS,
    MCP_HANDSHAKE_GOAL,
    MCP_HANDSHAKE_ID,
    McpPluginSpec,
    _closed_spec,
    _echo_refused,
    _echo_spec,
    _echo_text,
    connect_mcp_plane,
)

SCHEMA_VERSION = 1
MCP_RECONNECT_ID = "capability.mcp-plugin-reconnect"
REPO_ROOT = Path(__file__).resolve().parents[2]

MCP_RECONNECT_DONE_WHEN = (
    f"capability_exists:{MCP_RECONNECT_ID};"
    f"capability_proved:{MCP_RECONNECT_ID};"
    "no_skill_route"
)
MCP_RECONNECT_GOAL = (
    "Repair MCP plugin reconnect recovery after a closed initialize: a hosted "
    "plugin whose process exits before initialize completes stays absent for "
    "the rest of the session, so a required tool never returns even while "
    "sibling plugins keep serving. Reconnect the crashed plugin on a bounded "
    "backoff without restarting the live plane."
)


def flaky_initialize_command(state_path: Path, *, fail_count: int = 1) -> list[str]:
    """Plugin that exits on the first ``fail_count`` starts, then speaks echo MCP."""

    return [
        sys.executable,
        "-u",
        "-m",
        "blackhole_agent.mcp_plugin_reconnect",
        "flaky",
        str(state_path),
        str(int(fail_count)),
    ]


def mcp_plugin_reconnect_proof_command() -> str:
    return _mcp_proof_command("mcp_plugin_reconnect")


def ensure_mcp_plugin_reconnect_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the closer on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=MCP_RECONNECT_ID,
        name="MCP plugin reconnect after closed initialize",
        description=(
            "A multi-plugin MCP plane reconnects a plugin whose process exited "
            "before initialize completed, restoring the crashed tool on a "
            "bounded backoff without restarting sibling servers."
        ),
        kind="python",
        entry="blackhole_agent.mcp_plugin_reconnect:builtin_mcp_plugin_reconnect_proof",
        proof_command=mcp_plugin_reconnect_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
            "capability.mcp-handshake-isolation",
            "capability.godot-actuation",
        ),
        behavior_paths=(
            "src/blackhole_agent/mcp_handshake_isolation.py",
            "src/blackhole_agent/mcp_plugin_reconnect.py",
            "src/blackhole_agent/local_capability_kernel.py",
            "src/blackhole_agent/kernel_leftover.py",
            "src/blackhole_agent/kernel_genesis_diversify.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "A hosted plugin whose initialize connection closed is no longer "
            "absent for the rest of the session: Unbound reconnects it on a "
            "bounded backoff, restores the crashed tool beside live siblings, "
            "and leaves a permanently dead plugin isolated after the attempt "
            "budget without restarting the plane."
        ),
        tags=("mcp", "reconnect", "recovery", "handshake", "resilience"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
        source_mission_id="20260831T034021Z-9b8e8015",
        source_milestone=1,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def builtin_mcp_plugin_reconnect_proof() -> dict[str, Any]:
    """Hermetic proof: a closed initialize reconnects without restarting siblings."""

    from blackhole_agent.kernel_genesis_diversify import DIVERSITY_CATALOG
    from blackhole_agent.mcp_http_transport import _finish_transport_proof

    catalog = DIVERSITY_CATALOG
    checks: dict[str, bool] = {}
    checks["denylists_self"] = MCP_RECONNECT_ID in LOCAL_DENYLIST
    checks["leftover_marker"] = leftover_marker_ids(MCP_RECONNECT_GOAL) == (MCP_RECONNECT_ID,)
    checks["handshake_goal_is_not_reconnect"] = leftover_marker_ids(MCP_HANDSHAKE_GOAL) == (MCP_HANDSHAKE_ID,)
    checks["godot_goal_is_not_reconnect"] = leftover_marker_ids(GODOT_ACTUATION_GOAL) == (GODOT_ACTUATION_ID,)
    checks["schema_version"] = SCHEMA_VERSION == 1
    checks["catalog_names_reconnect"] = (
        len(catalog) > 12
        and catalog[12]["id"] == MCP_RECONNECT_ID
        and catalog[11]["id"] == GODOT_ACTUATION_ID
    )

    with connect_mcp_plane([_closed_spec("dead"), _echo_spec("live")]) as plane:
        checks["isolated_closed_stays_dead_without_reconnect"] = (
            not plane.plane_failed and plane.live_names == ("live",)
            and plane.isolated_names == ("dead",) and _echo_refused(plane, "dead")
        )
        checks["sibling_serves_without_reconnect"] = _echo_text(plane, "live", "still-here") == "still-here"

        token_before = plane.session_token("live")
        report = plane.reconnect_plugin("dead", max_attempts=2)
        checks["always_dead_reconnect_stays_isolated"] = (
            not report["ok"] and _echo_refused(plane, "dead")
            and plane.isolated_names == ("dead",) and plane.live_names == ("live",)
        )
        checks["bounded_attempts"] = report["attempts"] == 2
        checks["dead_reconnect_keeps_sibling_token"] = (
            token_before != 0 and token_before == plane.session_token("live")
            and _echo_text(plane, "live", "budget-ok") == "budget-ok"
        )

    with tempfile.TemporaryDirectory(prefix="mcp-reconnect-flaky-") as tmp:
        flaky = McpPluginSpec("flaky", flaky_initialize_command(Path(tmp) / "starts"),
                              timeout_seconds=DEAD_HANDSHAKE_TIMEOUT_SECONDS)
        with connect_mcp_plane([flaky, _echo_spec("live")]) as restored:
            token_before = restored.session_token("live")
            checks["flaky_starts_isolated"] = (
                restored.live_names == ("live",)
                and restored.isolated_names == ("flaky",)
            )
            report = restored.reconnect_plugin("flaky")
            sibling = _echo_text(restored, "live", "sibling")
            recovered = _echo_text(restored, "flaky", "restored")
            token_after = restored.session_token("live")
            live_noop = restored.reconnect_plugin("live")
            unknown = restored.reconnect_plugin("ghost")
            checks["flaky_reconnect_restores_plugin"] = (
                report.get("ok") is True
                and report.get("already_live") is False
                and int(report.get("attempts") or 0) >= 1
                and restored.live_names == ("flaky", "live")
                and restored.isolated_names == ()
            )
            checks["flaky_reconnect_serves_echo"] = recovered == "restored"
            checks["sibling_session_token_unchanged"] = (
                token_before != 0 and token_before == token_after and sibling == "sibling"
            )
            checks["already_live_reconnect_is_noop"] = (
                live_noop.get("ok") is True
                and live_noop.get("already_live") is True
                and int(live_noop.get("attempts") or 0) == 0
            )
            checks["unknown_plugin_reconnect_fails"] = (
                unknown.get("ok") is False and unknown.get("error") == "unknown plugin"
            )
    return _finish_transport_proof(
        checks, action="mcp_plugin_reconnect", catalog_label="reconnect", binding="genesis_bind_reconnect",
        capability_id=MCP_RECONNECT_ID, goal=MCP_RECONNECT_GOAL, done_when=MCP_RECONNECT_DONE_WHEN,
        register=ensure_mcp_plugin_reconnect_capability,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "flaky":
        raise SystemExit(f"unknown MCP reconnect stub mode: {args[:1]}")
    if len(args) < 3:
        raise SystemExit("flaky mode requires a state path and fail count")
    state = Path(args[1])
    fail_count = int(args[2])
    n = int(state.read_text(encoding="utf-8")) if state.is_file() else 0
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(str(n + 1), encoding="utf-8")
    if n < fail_count:
        return 0
    from blackhole_agent.mcp_echo_server import main as echo_main

    return echo_main()


if __name__ == "__main__":
    raise SystemExit(main())
