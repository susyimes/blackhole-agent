"""Connect, isolate and recover independent MCP plugin sessions."""

from __future__ import annotations

import sys
import threading
from concurrent.futures import Future, wait
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from blackhole_agent.capability_compounder import (
    Capability,
    default_ledger_path,
    legacy_pipeline_was_used,
    load_ledger,
    register_capability,
    save_ledger,
    utc_now_iso,
)
from blackhole_agent.kernel_leftover import leftover_marker_ids
from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
from blackhole_agent.mcp_client import (
    McpProtocolError,
    McpStdioSession,
    _extract_text,
    _mcp_proof_command,
    echo_server_command,
    is_mcp_transport_failure,
)

SCHEMA_VERSION = 1
MCP_HANDSHAKE_ID = "capability.mcp-handshake-isolation"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEAD_HANDSHAKE_TIMEOUT_SECONDS = 1.25
LIVE_HANDSHAKE_TIMEOUT_SECONDS = 20.0

MCP_HANDSHAKE_DONE_WHEN = (
    f"capability_exists:{MCP_HANDSHAKE_ID};"
    f"capability_proved:{MCP_HANDSHAKE_ID};"
    "no_skill_route"
)
MCP_HANDSHAKE_GOAL = (
    "Repair MCP client handshake isolation: a plugin whose initialize response "
    "never arrives still fails the whole MCP plane; isolate the dead handshake so "
    "live servers keep serving."
)


def hang_initialize_command() -> list[str]:
    """Plugin that never writes an initialize result."""

    return [sys.executable, "-c", "import time; time.sleep(3600)"]


def closed_initialize_command() -> list[str]:
    """Plugin whose process exits before an initialize result arrives."""

    return [sys.executable, "-c", "raise SystemExit(0)"]


class McpPluginSpec:
    """One named plugin on the MCP plane (stdio command or HTTP URL)."""

    def __init__(
        self,
        name: str,
        command: Sequence[str] = (),
        *,
        timeout_seconds: float = LIVE_HANDSHAKE_TIMEOUT_SECONDS,
        url: str = "",
        answer_sampling: bool = False,
        answer_elicitation: bool = False,
        access_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        authorize_on_401: bool = False,
        validate_structured: bool = True,
    ) -> None:
        self.name = str(name)
        self.command = [str(part) for part in command]
        self.timeout_seconds = float(timeout_seconds)
        self.url = str(url or "").strip()
        self.answer_sampling = bool(answer_sampling)
        self.answer_elicitation = bool(answer_elicitation)
        self.access_token = str(access_token or "")
        self.client_id = str(client_id or "")
        self.client_secret = str(client_secret or "")
        self.authorize_on_401 = bool(authorize_on_401)
        self.validate_structured = bool(validate_structured)


@dataclass
class _Recovery:
    completion: Future[dict[str, Any]] = field(default_factory=Future)
    session: Any = None


class McpPluginPlane:
    """Connected MCP plugins after handshake, with dead slots isolated."""

    def __init__(self) -> None:
        self.plane_failed = False
        self.fail_error = ""
        self.isolate_hung_calls = True
        self._sessions: dict[str, Any] = {}
        self._isolated: dict[str, str] = {}
        self._tools: dict[str, tuple[str, ...]] = {}
        self._specs: dict[str, McpPluginSpec] = {}
        self._recovering: dict[str, _Recovery] = {}
        self._lock = threading.RLock()
        self._closed = threading.Event()

    @property
    def live_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._sessions))

    @property
    def isolated_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._isolated))

    def serving(self) -> bool:
        with self._lock:
            return bool(self._sessions)

    def isolated_error(self, name: str) -> str:
        with self._lock:
            return self._isolated.get(name, "")

    def advertised_tools(self, name: str) -> tuple[str, ...]:
        with self._lock:
            return self._tools.get(name, ())

    def session_token(self, name: str) -> int:
        with self._lock:
            session = self._sessions.get(name)
            return id(session) if session is not None else 0

    def reconnect_plugin(
        self,
        name: str,
        *,
        spec: McpPluginSpec | None = None,
        max_attempts: int = 3,
        backoff_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Concurrent callers share the first caller's connection and retry budget."""

        def report(ok: bool, attempts: int = 0, error: str = "", *, already_live: bool = False) -> dict[str, Any]:
            return dict(ok=ok, already_live=already_live, attempts=attempts, name=str(name), error=error)

        with self._lock:
            if self._closed.is_set():
                return report(False, error="plugin plane is closed")
            resolved = spec or self._specs.get(name)
            if resolved is None:
                return report(False, error="unknown plugin")
            pending = self._recovering.get(name)
            if pending is None:
                self._specs[name] = resolved
                if name in self._sessions:
                    return report(True, already_live=True)
                self._recovering[name] = owner = _Recovery()
        if pending is not None:
            return pending.completion.result().copy()

        def finish(result: dict[str, Any]) -> dict[str, Any]:
            # Caller holds the plane lock. Publish the session and its outcome together.
            del self._recovering[name]
            owner.completion.set_result(result)
            return result.copy()

        try:
            limit = max(1, int(max_attempts))
            delay = max(0.0, float(backoff_seconds))
            attempts = 0
            error = "plugin plane is closed"
            while attempts < limit:
                with ExitStack() as cleanup:
                    with self._lock:
                        if self._closed.is_set():
                            break
                        session = owner.session = _new_session(resolved)
                        cleanup.callback(session.kill)
                        attempts += 1
                    try:
                        tools = _start_and_discover(session, required=self.isolate_hung_calls, owner_closed=self._closed)
                    except Exception as exc:
                        error = str(exc) or type(exc).__name__
                        with self._lock:
                            if not self._closed.is_set():
                                self._isolated[name] = error
                    else:
                        with self._lock:
                            if self._closed.is_set():
                                break
                            self._accept_live(name, session, tools)
                            cleanup.pop_all()
                            return finish(report(True, attempts))
                if attempts < limit and self._closed.wait(delay):
                    break
            with self._lock:
                return finish(report(False, attempts, "plugin plane is closed" if self._closed.is_set() else error))
        except BaseException as exc:
            with self._lock:
                del self._recovering[name]
                owner.completion.set_exception(exc)
            raise

    def call_tool(
        self,
        server: str,
        name: str,
        arguments: Mapping[str, Any],
        *,
        cancel_after: float | None = None,
        progress_token: str | int | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if cancel_after is not None:
            kwargs["cancel_after"] = cancel_after
        if progress_token is not None:
            kwargs["progress_token"] = progress_token
        try:
            return self._invoke(server, "call_tool", "tools/call", name, arguments, **kwargs)
        except TypeError as exc:
            feature = "attach a progressToken" if progress_token is not None else "cancel in-flight tools/call"
            raise McpProtocolError(f"plugin {server!r} cannot {feature}") from exc

    def _live_session(self, server: str) -> Any:
        with self._lock:
            session = self._sessions.get(server)
            if session is None:
                error = self._isolated.get(server) or "unknown plugin"
                raise McpProtocolError(f"plugin {server!r} is not serving: {error}")
            return session

    def _invoke(self, server: str, method: str, rpc: str, *args: Any, fallback: str = "",
                update_catalog: bool = False, **kwargs: Any) -> Any:
        session = self._live_session(server)
        operation = getattr(session, method, None)
        if operation is None and fallback:
            operation = getattr(session, fallback, None)
        if operation is None:
            raise McpProtocolError(f"plugin {server!r} does not speak {rpc}")
        try:
            payload = operation(*args, **kwargs)
        except McpProtocolError as exc:
            if self.isolate_hung_calls and is_mcp_transport_failure(exc):
                self._accept_isolated(server, str(exc), failed=session)
            raise
        if update_catalog:
            if not isinstance(payload, Mapping):
                raise McpProtocolError(f"malformed tools/list result: {payload!r}")
            tools = _advertised_tool_names(payload)
            with self._lock:
                if self._sessions.get(server) is session:
                    self._tools[server] = tools
            return dict(payload)
        return payload

    def list_resources(self, server: str) -> dict[str, Any]:
        return self._invoke(server, "list_resources", "resources/list")

    def list_resource_templates(self, server: str) -> dict[str, Any]:
        return self._invoke(server, "list_resource_templates", "resources/templates/list")

    def read_resource(self, server: str, uri: str) -> dict[str, Any]:
        return self._invoke(server, "read_resource", "resources/read", uri)

    def subscribe_resource(self, server: str, uri: str) -> dict[str, Any]:
        return self._invoke(server, "subscribe_resource", "resources/subscribe", uri)

    def unsubscribe_resource(self, server: str, uri: str) -> dict[str, Any]:
        return self._invoke(server, "unsubscribe_resource", "resources/unsubscribe", uri)

    def replace_roots(
        self,
        server: str,
        roots: Sequence[Mapping[str, str]],
    ) -> None:
        session = self._live_session(server)
        replace_fn = getattr(session, "replace_roots", None)
        if replace_fn is None:
            raise McpProtocolError(f"plugin {server!r} cannot replace workspace roots")
        replace_fn(roots)

    def notify_roots_list_changed(
        self,
        server: str,
        roots: Sequence[Mapping[str, str]] | None = None,
    ) -> None:
        session = self._live_session(server)
        notify_fn = getattr(session, "notify_roots_list_changed", None)
        if notify_fn is None:
            raise McpProtocolError(
                f"plugin {server!r} does not speak notifications/roots/list_changed"
            )
        notify_fn(roots)

    def refresh_tools(self, server: str) -> dict[str, Any]:
        """Re-list after notifications/tools/list_changed and replace the handshake snapshot."""
        return self._invoke(server, "refresh_tools", "tools/list", fallback="list_tools", update_catalog=True)

    def paginate_tools(self, server: str) -> dict[str, Any]:
        """Follow nextCursor and replace the handshake snapshot with the full catalog."""
        return self._invoke(server, "paginate_tools", "cursor-paginated tools/list", update_catalog=True)

    def list_prompts(self, server: str) -> dict[str, Any]:
        return self._invoke(server, "list_prompts", "prompts/list")

    def get_prompt(
        self, server: str, name: str, arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._invoke(server, "get_prompt", "prompts/get", name, arguments)

    def complete(
        self, server: str, ref: Mapping[str, Any], argument_name: str, argument_value: str = "",
    ) -> dict[str, Any]:
        return self._invoke(server, "complete", "completion/complete", ref, argument_name, argument_value)

    def set_log_level(self, server: str, level: str) -> dict[str, Any]:
        return self._invoke(server, "set_log_level", "logging/setLevel", level)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "plane_failed": self.plane_failed, "fail_error": self.fail_error, "serving": self.serving(),
                "live": list(self.live_names), "isolated": list(self.isolated_names),
                "isolated_errors": dict(self._isolated),
            }

    def close(self) -> None:
        """Stop live and connecting plugins and wake any recovery waiting to retry."""
        with self._lock:
            self._closed.set()
            sessions = set(self._sessions.values())
            sessions.update(owner.session for owner in self._recovering.values() if owner.session is not None)
            self._sessions.clear()
            self._tools.clear()
        for session in sessions:
            session.kill()

    def __enter__(self) -> "McpPluginPlane":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _accept_live(self, name: str, session: Any, tools: Sequence[str] = ()) -> None:
        self._sessions[name] = session
        self._tools[name] = tuple(str(item) for item in tools if str(item))
        self._isolated.pop(name, None)

    def _accept_isolated(self, name: str, error: str, *, failed: Any = None) -> None:
        with self._lock:
            if failed is not None and self._sessions.get(name) is not failed:
                return
            self._isolated[name] = str(error)
            session = self._sessions.pop(name, None)
            self._tools.pop(name, None)
        if session is not None:
            session.kill()


def connect_mcp_plane(
    plugins: Sequence[McpPluginSpec],
    *,
    isolate_dead: bool = True,
    isolate_hung_calls: bool = True,
) -> McpPluginPlane:
    """Connect plugins independently. A dead peer leaves its siblings serving.

    Disabling handshake isolation starts peers sequentially and closes the group
    on an initialization failure. Disabling call isolation retains a peer with an
    empty catalog after a discovery refusal and leaves hung calls on the plane.
    """

    specs = list(plugins)
    names = [spec.name for spec in specs]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate MCP plugin names: {names}")
    plane = McpPluginPlane()
    plane.isolate_hung_calls = bool(isolate_hung_calls)
    plane._specs.update((spec.name, spec) for spec in specs)
    if not isolate_dead:
        return _connect_fail_closed(plane, specs)
    return _connect_isolated(plane, specs)


def _advertised_tool_names(payload: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(item["name"]) for item in (payload.get("tools") or [])
        if isinstance(item, Mapping) and item.get("name")
    )


def _discover_tools(session: Any, *, required: bool) -> tuple[str, ...]:
    try:
        return _advertised_tool_names(session.list_tools())
    except McpProtocolError:
        if required:
            raise
        return ()


def _start_and_discover(session: Any, *, required: bool, owner_closed: threading.Event | None = None) -> tuple[str, ...]:
    if isinstance(session, McpStdioSession):
        session.start(owner_closed=owner_closed)
    else:
        session.start()
    return _discover_tools(session, required=required)


def _new_session(spec: McpPluginSpec) -> Any:
    if spec.url:
        from blackhole_agent.mcp_http_transport import McpHttpSession

        return McpHttpSession(
            spec.url,
            timeout_seconds=spec.timeout_seconds,
            access_token=spec.access_token,
            client_id=spec.client_id,
            client_secret=spec.client_secret,
            authorize_on_401=spec.authorize_on_401,
            validate_structured=spec.validate_structured,
        )
    return McpStdioSession(
        spec.command, timeout_seconds=spec.timeout_seconds, answer_sampling=spec.answer_sampling,
        answer_elicitation=spec.answer_elicitation, validate_structured=spec.validate_structured,
    )


def _connect_fail_closed(plane: McpPluginPlane, specs: Sequence[McpPluginSpec]) -> McpPluginPlane:
    try:
        with ExitStack() as cleanup:
            started = {}
            for spec in specs:
                session = _new_session(spec)
                cleanup.callback(session.kill)
                started[spec.name] = session.start()
            for name, session in started.items():
                plane._accept_live(name, session, _discover_tools(session, required=False))
            cleanup.pop_all()
    except Exception as exc:
        plane.plane_failed = True
        plane.fail_error = str(exc)
        for spec in specs:
            plane._accept_isolated(spec.name, f"plane failed closed: {exc}")
    return plane


def _connect_isolated(plane: McpPluginPlane, specs: Sequence[McpPluginSpec]) -> McpPluginPlane:
    def start(session: Any, result: Future) -> None:
        try:
            result.set_result(_start_and_discover(session, required=plane.isolate_hung_calls, owner_closed=plane._closed))
        except Exception as exc:
            result.set_exception(exc)

    jobs = []
    try:
        for spec in specs:
            session, result = _new_session(spec), Future()
            jobs.append((spec, session, result))
            threading.Thread(target=start, args=(session, result), daemon=True).start()
        # Both initialize and discovery get their transport timeout.
        budget = 2 * (max((spec.timeout_seconds for spec in specs), default=LIVE_HANDSHAKE_TIMEOUT_SECONDS) + 10)
        _, pending = wait([result for _, _, result in jobs], timeout=budget)
        for spec, session, result in jobs:
            if result in pending:
                error = "plugin startup worker did not finish"
                result.add_done_callback(lambda _, owned=session: owned.kill())
            else:
                try:
                    plane._accept_live(spec.name, session, result.result())
                    continue
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
            plane._accept_isolated(spec.name, error)
            session.kill()
    except BaseException:
        plane._closed.set()
        for _, session, _ in jobs:
            session.kill()
        raise
    return plane


def mcp_handshake_isolation_proof_command() -> str:
    return _mcp_proof_command("mcp_handshake_isolation")


def ensure_mcp_handshake_isolation_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the closer on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=MCP_HANDSHAKE_ID,
        name="MCP client handshake isolation",
        description=(
            "A multi-plugin MCP plane isolates a plugin whose initialize "
            "response never arrives so live servers keep serving tools instead "
            "of failing the whole plane."
        ),
        kind="python",
        entry="blackhole_agent.mcp_handshake_isolation:builtin_mcp_handshake_isolation_proof",
        proof_command=mcp_handshake_isolation_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
        ),
        behavior_paths=(
            "src/blackhole_agent/mcp_client.py",
            "src/blackhole_agent/mcp_handshake_isolation.py",
            "src/blackhole_agent/local_capability_kernel.py",
            "src/blackhole_agent/kernel_leftover.py",
            "src/blackhole_agent/kernel_genesis_diversify.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "A plugin whose initialize response never arrives is isolated on "
            "the MCP plane; live servers keep serving instead of the whole "
            "plane failing closed with them."
        ),
        tags=("mcp", "handshake", "isolation", "resilience", "client"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
        source_mission_id="20260830T014112Z-78a7bd2d",
        source_milestone=1,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def _echo_spec(name: str) -> McpPluginSpec:
    return McpPluginSpec(name, echo_server_command(), timeout_seconds=LIVE_HANDSHAKE_TIMEOUT_SECONDS)


def _hang_spec(name: str) -> McpPluginSpec:
    return McpPluginSpec(name, hang_initialize_command(), timeout_seconds=DEAD_HANDSHAKE_TIMEOUT_SECONDS)


def _closed_spec(name: str) -> McpPluginSpec:
    return McpPluginSpec(name, closed_initialize_command(), timeout_seconds=DEAD_HANDSHAKE_TIMEOUT_SECONDS)


def _echo_text(plane: McpPluginPlane, server: str, text: str) -> str:
    return _extract_text(plane.call_tool(server, "echo", {"text": text}))


def _echo_refused(plane: McpPluginPlane, server: str) -> bool:
    try:
        plane.call_tool(server, "echo", {"text": "nope"})
    except McpProtocolError:
        return True
    return False


def builtin_mcp_handshake_isolation_proof() -> dict[str, Any]:
    """Hermetic proof: a dead initialize is isolated; live servers keep serving."""

    checks: dict[str, bool] = {}
    checks["denylists_self"] = MCP_HANDSHAKE_ID in LOCAL_DENYLIST
    checks["leftover_marker"] = leftover_marker_ids(MCP_HANDSHAKE_GOAL) == (MCP_HANDSHAKE_ID,)
    checks["schema_version"] = SCHEMA_VERSION == 1

    from blackhole_agent.kernel_genesis_diversify import DIVERSITY_CATALOG

    checks["catalog_names_handshake"] = DIVERSITY_CATALOG[3]["id"] == MCP_HANDSHAKE_ID

    dead, live = _hang_spec("dead"), _echo_spec("live")
    orders = (("naive_hang_first_fails_plane", [dead, live]), ("naive_live_first_tears_down", [live, dead]))
    for label, specs in orders:
        with connect_mcp_plane(specs, isolate_dead=False) as plane:
            checks[label] = (plane.plane_failed and not plane.serving() and plane.live_names == ()
                             and plane.isolated_names == ("dead", "live"))

    with connect_mcp_plane([dead, live]) as plane:
        checks["isolated_call_on_dead_raises"] = _echo_refused(plane, "dead")
        checks["isolated_hang_keeps_live"] = (
            not plane.plane_failed and plane.serving() and plane.live_names == ("live",)
            and plane.isolated_names == ("dead",) and "echo" in plane.advertised_tools("live")
            and _echo_text(plane, "live", "keep-serving") == "keep-serving" and checks["isolated_call_on_dead_raises"]
        )
    with connect_mcp_plane([_closed_spec("dead"), live]) as plane:
        checks["isolated_closed_initialize_keeps_live"] = (
            not plane.plane_failed and plane.live_names == ("live",)
            and plane.isolated_names == ("dead",) and bool(plane.isolated_error("dead"))
            and _echo_text(plane, "live", "after-closed") == "after-closed"
        )

    with connect_mcp_plane([_echo_spec("alpha"), dead, _echo_spec("beta")]) as plane:
        alpha = _echo_text(plane, "alpha", "from-alpha")
        beta = _echo_text(plane, "beta", "from-beta")
        checks["isolated_mixed_two_live"] = (
            not plane.plane_failed and plane.live_names == ("alpha", "beta")
            and plane.isolated_names == ("dead",) and (alpha, beta) == ("from-alpha", "from-beta")
        )

    with connect_mcp_plane([_echo_spec("only")]) as plane:
        checks["isolated_all_live"] = (
            not plane.plane_failed and plane.live_names == ("only",) and plane.isolated_names == ()
            and _echo_text(plane, "only", "solo") == "solo"
        )

    with connect_mcp_plane([dead]) as plane:
        checks["isolated_all_dead_does_not_fail_plane"] = (
            not plane.plane_failed and not plane.serving() and plane.isolated_names == ("dead",)
        )

    checks["no_skill_route"] = not legacy_pipeline_was_used()

    ok = all(checks.values())
    if ok:
        ensure_mcp_handshake_isolation_capability()
    return {
        "ok": ok,
        "action": "mcp_handshake_isolation",
        "checks": checks,
        "passed_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "mission_goal": MCP_HANDSHAKE_GOAL,
        "done_when": MCP_HANDSHAKE_DONE_WHEN,
    }
