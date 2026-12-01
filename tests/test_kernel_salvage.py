import json

from blackhole_agent.kernel_health import LOCAL_KERNEL
from blackhole_agent.kernel_salvage import (
    ABNORMAL_PROCESS_EXIT,
    AUTH_TEMPORARILY_UNAVAILABLE,
    BACKGROUND_TASK_WAIT,
    DOOM_LOOP_REPETITION,
    HARVESTED_GROK_402,
    INFERENCE_IDLE_TIMEOUT,
    OUTPUT_TRUNCATED,
    SESSIONLESS_PROCESS_ABORT,
    SESSION_ACTOR_DEAD,
    TOKEN_GENERATION_FAILED,
    builtin_kernel_decision_salvage_proof,
    classify_kernel_failure,
    classify_run_artifact,
    salvage_kernel_failure,
    select_failover_kernel,
)


def test_harvested_402_is_quota_and_failsover_to_local_without_peer():
    failure = classify_run_artifact(HARVESTED_GROK_402, error="Grok CLI failed with exit code 1")
    assert failure.class_id == "quota_exhausted"
    assert failure.retryable is False

    salvaged = salvage_kernel_failure(
        error="Grok CLI failed with exit code 1",
        current_kernel="grok",
        artifact=HARVESTED_GROK_402,
        installed_kernels=set(),
    )
    assert salvaged.decision["status"] == "continue"
    assert salvaged.failover_kernel == LOCAL_KERNEL

    blocked = salvage_kernel_failure(
        error="Grok CLI failed with exit code 1",
        current_kernel="grok",
        artifact=HARVESTED_GROK_402,
        installed_kernels=set(),
        allow_failover=False,
    )
    assert blocked.decision["status"] == "blocked"
    assert blocked.failover_kernel == ""


def test_quota_failsover_to_installed_peer_and_salvages_embedded_decision():
    salvaged = salvage_kernel_failure(
        error="Grok CLI failed with exit code 1",
        current_kernel="grok",
        artifact=HARVESTED_GROK_402,
        installed_kernels={"codex", "kimi"},
    )
    assert salvaged.failover_kernel == "codex"
    assert salvaged.decision["status"] == "continue"
    assert select_failover_kernel("grok", {"kimi"}) == "kimi"

    embedded = salvage_kernel_failure(
        error="exit 1",
        current_kernel="grok",
        last_message=json.dumps({"status": "continue", "summary": "partial"}),
        installed_kernels=set(),
    )
    assert embedded.source == "message"
    assert embedded.decision["summary"] == "partial"


def test_occupied_session_releases_once_then_the_same_kernel_continues():
    occupied = "f187f002-4163-45d5-bb0b-affc94cd98b0"
    other = "a10d7289-5951-4c1f-875b-82c5973b88c7"
    stderr = f"Error: Error: Session ID {occupied} is already in use.\n"
    artifact = {
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": "",
        "stderr_tail": stderr,
        "last_message": "",
    }
    failure = classify_run_artifact(
        artifact,
        error="Grok CLI failed with exit code 1; result details were written to latest-grok-run.json.",
    )
    assert failure.class_id == "session_already_in_use"
    assert failure.retryable is False
    other_failure = classify_run_artifact(
        {**artifact, "stderr_tail": f"Error: Error: Session ID {other} is already in use.\n"},
        error="Grok CLI failed with exit code 1",
    )
    assert other_failure.class_id == "session_already_in_use"

    salvaged = salvage_kernel_failure(
        error="Grok CLI failed with exit code 1",
        current_kernel="grok",
        artifact=artifact,
        installed_kernels={"grok", "cursor"},
    )
    assert salvaged.failover_kernel == ""
    assert salvaged.decision["status"] == "continue"
    assert "fresh session" in salvaged.decision["next_step"].lower()
    assert "grok" in salvaged.decision["next_step"].lower()


def test_missing_remote_session_is_not_a_retryable_cli_error():
    missing = "5e8a33de-5b06-42a7-b238-d3106f402fb2"
    artifact = {
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": "",
        "stderr_tail": (
            "WARN auto worktree gc failed error=neither $GROK_HOME nor $HOME is set\n"
            f'Session "{missing}" not found locally, restoring conversation from remote...\n'
            "Error: Failed to restore session from remote: fetching session record: "
            "session get failed: 404 Not Found\n"
        ),
        "last_message": "",
        "command": ["grok", "--resume", missing],
    }
    failure = classify_run_artifact(
        artifact,
        error="Grok CLI failed with exit code 1; result details were written to latest-grok-run.json.",
    )
    assert failure.class_id == "session_not_found"
    assert failure.retryable is False
    salvaged = salvage_kernel_failure(
        error="Grok CLI failed with exit code 1",
        current_kernel="grok",
        artifact=artifact,
        installed_kernels={"grok", "cursor"},
    )
    assert salvaged.failover_kernel == ""
    assert salvaged.decision["status"] == "continue"
    assert "fresh session" in salvaged.decision["next_step"].lower()
    bare = classify_kernel_failure(
        returncode=1,
        stderr_tail="404 Not Found",
        error="Grok CLI failed with exit code 1",
    )
    assert bare.class_id == "cli_error"
    assert bare.retryable is True
    quoted = classify_kernel_failure(
        returncode=0,
        last_message="Failed to restore session from remote: session get failed: 404 Not Found",
    )
    assert quoted.class_id != "session_not_found"


def test_second_occupied_session_collision_failsover_instead_of_looping():
    import tempfile
    from pathlib import Path

    from blackhole_agent.kernel_salvage import execute_kernel_turn_with_salvage
    from blackhole_agent.unbound import KernelTurnResult

    stderr = "Error: Error: Session ID occupied-id is already in use.\n"
    calls: list[str] = []

    class _State:
        kernel = "grok"
        session_id = "occupied-id"
        session_started = False
        model = "grok-4.6"
        repo_path = ""

    def runner(state, prompt, turn_dir, **kwargs):
        del prompt, kwargs
        calls.append(state.kernel)
        kernel_dir = Path(turn_dir) / "kernel"
        kernel_dir.mkdir(parents=True, exist_ok=True)
        (kernel_dir / f"latest-{state.kernel}-run.json").write_text(
            json.dumps(
                {
                    "returncode": 1,
                    "stderr_tail": stderr,
                    "stdout_tail": "",
                    "last_message": "",
                    "timed_out": False,
                }
            ),
            encoding="utf-8",
        )
        if state.kernel == "kimi":
            return KernelTurnResult(
                kernel="kimi",
                last_message=json.dumps({"status": "continue", "summary": "peer"}),
                session_id="peer",
                command=("kimi",),
                result_path="",
            )
        raise RuntimeError("Grok CLI failed with exit code 1")

    state = _State()
    with tempfile.TemporaryDirectory(prefix="occupied-session-loop-") as tmp:
        _result, decision, meta = execute_kernel_turn_with_salvage(
            state,
            "prompt",
            Path(tmp) / "turn",
            kernel_runner=runner,
            installed_kernels={"grok", "kimi"},
            probe_peers=False,
            persist_health=False,
        )
    assert calls == ["grok", "grok", "kimi"]
    assert state.kernel == "kimi"
    assert decision.status == "continue"
    assert meta.get("source") == "failover"


def _classify_exit(returncode, *, error="", **receipt):
    """Classify an adapter receipt with empty streams and an absent session by default."""
    return classify_run_artifact({"returncode": returncode, **receipt}, error=error)


def _assert_provider_refusal(provider, peer, diagnosis, *, error=None, **streams):
    error = error or f"{provider.title()} CLI failed with exit code 1"
    receipt = {"returncode": 1, **streams}
    failure = classify_run_artifact(receipt, error=error)
    assert (failure.class_id, failure.retryable) == (diagnosis, False)
    salvaged = salvage_kernel_failure(
        error=error, current_kernel=provider, artifact=receipt, installed_kernels={provider, peer},
    )
    assert (salvaged.class_id, salvaged.failover_kernel, salvaged.decision["status"]) == (diagnosis, peer, "continue")
    assert peer in salvaged.decision["next_step"].lower()


def test_pre_session_tls_abort_is_not_a_retryable_cli_error():
    stderr = (
        "Error: [aborted] Client network socket disconnected before secure "
        "TLS connection was established\n\nmissing terminal result"
    )
    _assert_provider_refusal("cursor", "grok", "pre_session_transport_abort", stderr_tail=stderr,
                             error="Cursor CLI failed (exit 1): " + stderr, decision_final=False)
    established = _classify_exit(1, stderr_tail=stderr, session_id="already-open")
    assert established.class_id != "pre_session_transport_abort"


def test_spending_limit_403_is_quota_and_bare_forbidden_is_not():
    _assert_provider_refusal(
        "grok", "codex", "quota_exhausted",
        stdout_tail='{"type":"error","message":"API error (status 403 Forbidden): '
                    'personal-team-blocked:spending-limit: You have run out of credits"}',
        stderr_tail=("status=403 Forbidden error_message=personal-team-blocked:spending-limit: "
                     "You have run out of credits"),
    )
    _assert_provider_refusal(
        "kimi", "codex", "quota_exhausted",
        stderr_tail="provider.auth_error: 403 You've reached your usage limit for this billing cycle.",
    )
    bare = _classify_exit(1, stderr_tail="HTTP 403 Forbidden", error="request failed")
    assert (bare.class_id, bare.retryable) == ("cli_error", True)


def test_rejected_model_failsover_and_unknown_model_warning_does_not():
    cursor = "Cannot use this model: grok-4.7-xhigh. Available models: \n\nmissing terminal result"
    _assert_provider_refusal("cursor", "grok", "model_unavailable", stderr_tail=cursor, decision_final=False,
                             error="Cursor CLI failed (exit 1): " + cursor)
    _assert_provider_refusal(
        "kimi", "codex", "model_unavailable",
        stderr_tail='error: failed to run prompt: Model "grok-4.6" is not configured in config.toml.',
    )
    warning = "Unknown model grok-4.6 is used. This will use fallback model metadata."
    account = "The 'grok-4.6' model is not supported when using Codex with a ChatGPT account."
    plain = _classify_exit(1, stderr_tail=warning, error="Codex CLI failed with exit code 1")
    assert (plain.class_id, plain.retryable) == ("cli_error", True)
    for stderr in (warning, ""):
        _assert_provider_refusal("codex", "grok", "model_unavailable", stdout_tail=account, stderr_tail=stderr)


def test_token_fetch_failure_is_auth_and_a_socket_reset_is_not():
    session = "session_fb6168fb-ca57-4fa5-851f-16f00d85139b"
    tls = "Client network socket disconnected before secure TLS connection was established"
    oauth = 'provider.connection_error: OAuth provider "managed:kimi-code" failed to fetch an access token: '
    _assert_provider_refusal(
        "kimi", "codex", "auth_failed", session_id=session,
        stderr_tail=(f"error: failed to run prompt: {oauth}OAuth request to https://auth.kimi.com/api/oauth/token "
                     f"failed: fetch failed: {tls}\n"),
    )
    _assert_provider_refusal("kimi", "codex", "auth_failed", stderr_tail=oauth + "getaddrinfo ENOTFOUND auth.kimi.com")
    reset = _classify_exit(1, stderr_tail="fetch failed: read ECONNRESET", session_id=session,
                           error="Kimi CLI failed with exit code 1")
    established = _classify_exit(1, stderr_tail=tls, session_id="already-open",
                                 error="Cursor CLI failed with exit code 1")
    for normal_error in (reset, established):
        assert (normal_error.class_id, normal_error.retryable) == ("cli_error", True)


def test_provider_overload_is_not_quota_or_a_bare_429():
    session = "session_101821fc-f52d-4822-ba75-9729754be536"
    message = "429 The engine is currently overloaded, please try again later"
    stderr = "provider.rate_limit: " + message
    _assert_provider_refusal(
        "kimi", "grok", "provider_overloaded", session_id=session,
        stderr_tail="error: failed to run prompt: " + stderr + "\n",
        stdout_tail=json.dumps({"error_name": "APIProviderRateLimitError", "error_message": message}, separators=(",", ":")),
    )
    _assert_provider_refusal("kimi", "grok", "provider_overloaded", session_id=session, stderr_tail=stderr)
    bare = classify_kernel_failure(returncode=1, stderr_tail="warning: status_code=429 left in an unrelated log line",
                                   error="Kimi CLI failed with exit code 1")
    assert (bare.class_id, bare.retryable) == ("cli_error", True)
    zero_exit = classify_kernel_failure(
        returncode=0, stderr_tail="provider.rate_limit: 429 The engine is currently overloaded", last_message="finished",
    )
    assert zero_exit.class_id != "provider_overloaded"


def test_codex_responses_404_is_not_a_retryable_cli_error():
    endpoint = "chatgpt.com/backend-api/codex/responses"
    missing = f"unexpected status 404 Not Found: Unknown error, url: https://{endpoint}"
    session = "01a067d1-2173-7fb2-9cae-f3b9b80e0910"
    _assert_provider_refusal(
        "codex", "grok", "responses_endpoint_missing", session_id=session,
        stdout_tail=json.dumps({"type": "turn.failed", "error": {"message": missing}}),
        stderr_tail=f"failed to connect to websocket: HTTP error: 404 Not Found, url: wss://{endpoint}",
    )
    _assert_provider_refusal("codex", "grok", "responses_endpoint_missing", session_id=session, stdout_tail=missing)

    bare = _classify_exit(1, error="Codex CLI failed with exit code 1",
                          stderr_tail="warning: upstream returned 404 Not Found for an unrelated asset")
    assert (bare.class_id, bare.retryable) == ("cli_error", True)

    session_404 = classify_kernel_failure(
        returncode=1,
        stderr_tail="Failed to restore session from remote\nsession get failed: 404 Not Found",
        error="Grok CLI failed with exit code 1",
    )
    assert session_404.class_id == "session_not_found"

    zero_exit = classify_kernel_failure(
        returncode=0,
        stderr_tail=missing,
        last_message="finished",
    )
    assert zero_exit.class_id != "responses_endpoint_missing"


def test_kimi_connection_error_after_step_retries_is_not_retryable():
    stderr = "failed to run prompt: provider.connection_error: Connection error."
    retry = {"type": "turn.step.retrying", "error_name": "APIConnectionError", "error_message": "Connection error."}
    session = "session_5128790f-82f6-4329-a51a-6e93af6c126c"
    attempts = [dict(retry, role="meta", failed_attempt=n, next_attempt=n + 1, max_attempts=3) for n in (1, 2)]
    _assert_provider_refusal(
        "kimi", "grok", "provider_connection_failed", session_id=session,
        stderr_tail=f"error: {stderr}\nSee log: C:/Users/svmes/.kimi-code/logs/kimi-code.log\n",
        stdout_tail="\n".join(map(json.dumps, attempts)),
    )
    _assert_provider_refusal("kimi", "grok", "provider_connection_failed", session_id=session,
                             stderr_tail=stderr, stdout_tail=json.dumps(retry))

    bare = _classify_exit(1, error="Kimi CLI failed with exit code 1",
                          stderr_tail="warning: Connection error. left in an unrelated log line")
    assert (bare.class_id, bare.retryable) == ("cli_error", True)

    token_fetch = classify_kernel_failure(
        returncode=1,
        stderr_tail=(
            "error: failed to run prompt: provider.connection_error: "
            'OAuth provider "managed:kimi-code" failed to fetch an access token: '
            "fetch failed: read ECONNRESET"
        ),
        error="Kimi CLI failed with exit code 1",
    )
    assert (token_fetch.class_id, token_fetch.retryable) == ("auth_failed", False)

    zero_exit = classify_kernel_failure(
        returncode=0,
        stderr_tail="provider.connection_error: Connection error.",
        stdout_tail='{"type":"turn.step.retrying","error_name":"APIConnectionError"}',
        last_message="finished",
    )
    assert zero_exit.class_id != "provider_connection_failed"


def test_grok_signed_out_is_not_retryable():
    warning = 'WARN Failed to fetch models: Auth("No auth credentials for cli-chat-proxy")'
    signed_out = "Not signed in. Run `grok login` to authenticate"
    instruction = f"{signed_out} (or `grok login --device-code` if no browser is available)."
    _assert_provider_refusal(
        "grok", "codex", "auth_failed", session_id="",
        stderr_tail=f"WARN config: ignored unrecognized or invalid entry path=privacy\n{warning}\nError: {instruction}\n",
        stdout_tail=json.dumps({"type": "error", "message": instruction}) + "\n",
    )
    _assert_provider_refusal("grok", "codex", "auth_failed", stderr_tail=f"Error: {signed_out}.",
                             stdout_tail='{"type":"error","message":"Not signed in. Run `grok login`."}')

    bare = _classify_exit(1, stderr_tail=warning, error="Grok CLI failed with exit code 1")
    assert (bare.class_id, bare.retryable) == ("cli_error", True)

    zero_exit = classify_kernel_failure(
        returncode=0,
        stderr_tail="Error: Not signed in. Run `grok login` to authenticate.",
        last_message="finished",
    )
    assert zero_exit.class_id != "auth_failed"


def test_cursor_login_refusal_belongs_to_the_failing_attempt():
    notice = "Error: Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY environment variable."
    receipt = {"returncode": 1, "provider_preflight": {"provider": "cursor"}, "stderr_tail": notice}
    assert classify_run_artifact(receipt).class_id == "auth_failed"
    for variation in (
        {"returncode": 0}, {"timed_out": True}, {"provider_preflight": {"provider": "kimi"}},
        {"stderr_tail": "", "stdout_tail": notice}, {"stderr_tail": "tool example: " + notice},
        {"stderr_tail": "Error: Authentication required."},
    ):
        assert classify_run_artifact({**receipt, **variation}).class_id != "auth_failed"


def test_codex_limit_uses_the_host_clock_at_refusal():
    from datetime import datetime, timezone

    local = datetime(2026, 6, 19, 11, 59, 40)
    for clock, expected in (
        ("12:00 PM", datetime(2026, 6, 19, 12)),
        ("12:00 AM", datetime(2026, 6, 20)),
        ("11:59 AM", datetime(2026, 6, 19, 12)),
        ("13:20 PM", None),
        ("05:99 AM", None),
        ("a later date", None),
    ):
        notice = f"You've hit your usage limit. Please try again at {clock}."
        refusal = classify_kernel_failure(
            kernel="codex", returncode=1, stdout_tail='{"type":"error","message":"Reconnecting"}',
            stderr_tail="WARN previous tool timed out\nERROR: " + notice, now=local.astimezone(timezone.utc),
        )
        assert refusal.class_id == "quota_exhausted" and refusal.evidence == notice
        assert refusal.retry_at == (int(expected.timestamp()) if expected else None)


def test_only_the_current_codex_diagnostic_sets_an_explicit_retry_time():
    notice = "You've hit your usage limit. Please try again at 5:12 AM."
    terminal = json.dumps({"type": "turn.failed", "error": {"message": notice}})
    receipt = {"returncode": 1, "provider_preflight": {"provider": "codex"}, "stdout_tail": terminal}
    assert classify_run_artifact(receipt).retry_at is not None
    for variation in (
        {"returncode": 0}, {"timed_out": True}, {"provider_preflight": {"provider": "kimi"}},
        {"stdout_tail": json.dumps({"type": "item.completed", "item": {"text": notice}})},
        {"stdout_tail": terminal + '\n{"type":"turn.started"}'},
        {"stdout_tail": json.dumps({"type": "error", "message": notice}), "stderr_tail": "ERROR: invalid input"},
        {"stdout_tail": "", "stderr_tail": "tool example: ERROR: " + notice},
        {"stdout_tail": "", "last_message": notice},
    ):
        assert classify_run_artifact({**receipt, **variation}).retry_at is None


def test_busy_or_refused_return_keeps_an_existing_lower_priority_peer_session(tmp_path):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from blackhole_agent.kernel_health import (
        KernelHealth, kernel_dispatch_admission, load_kernel_health, save_kernel_health, trip_kernel,
    )
    from blackhole_agent.kernel_salvage import execute_kernel_turn_with_salvage
    from blackhole_agent.unbound import KernelTurnResult

    start = datetime(2026, 11, 29, tzinfo=timezone.utc)
    health = KernelHealth()
    trip_kernel(health, "cursor", "auth_failed", now=start)
    save_kernel_health(tmp_path, health, now=start)
    state = SimpleNamespace(kernel="cursor", model="selected", return_kernel="", return_model=None,
                            repo_path=str(tmp_path), session_id="original", session_started=True)
    calls = []

    def serve(active, prompt, directory, **kwargs):
        calls.append((active.kernel, active.model, active.session_id))
        if active.kernel == "cursor":
            raise RuntimeError("401 Unauthorized")
        return KernelTurnResult(active.kernel, '{"status":"continue"}', "peer-session", (), "")

    def tick(minute, installed):
        result, _, _ = execute_kernel_turn_with_salvage(
            state, "task", tmp_path / f"turn-{minute}", kernel_runner=serve, installed_kernels=installed,
            now=start + timedelta(minutes=minute), probe_peers=False,
        )
        state.session_id, state.session_started = result.session_id, True

    tick(2, {"cursor", "kimi"})
    peers = {"cursor", "kimi", "codex"}
    with kernel_dispatch_admission(tmp_path, load_kernel_health(tmp_path), now=start + timedelta(hours=1)) as admit:
        assert admit("cursor")
        tick(61, peers)
    tick(62, peers)
    assert calls == [("kimi", None, ""), ("kimi", None, "peer-session"),
                     ("cursor", "selected", ""), ("kimi", None, "peer-session")]


def _assert_diagnosis(receipt, class_id, retryable, *, error=""):
    failure = classify_run_artifact(receipt, error=error)
    assert (failure.class_id, failure.retryable) == (class_id, retryable)


def test_grok_response_stream_is_not_retryable():
    from tests.acceptance import test_grok_response_stream_failed as stream
    from tests.acceptance.test_grok_stream_hidden_by_mcp_timeout import MCP_TIMEOUT_LINE

    error = "Grok CLI failed with exit code 1"
    _assert_diagnosis(stream.HARVESTED_DECODE, "response_stream_failed", False, error=error)
    for stderr in (stream.SEND_STDERR, MCP_TIMEOUT_LINE + "\n" + stream.SEND_STDERR):
        _assert_diagnosis({"returncode": 1, "stderr_tail": stderr}, "response_stream_failed", False, error=error)

    decode = 'ERROR error=Internal error: "reqwest error stream: error decoding response body"'
    _assert_provider_refusal("grok", "codex", "response_stream_failed", stderr_tail=decode)
    assert _classify_exit(0, stderr_tail=decode, last_message="finished").class_id != "response_stream_failed"
    for stderr in (
        'ERROR name="BatchSpanProcessor.ExportError" error="Operation failed: HTTP export failed: network error"',
        "WARN Settings fetch network error: error sending request for url "
        "(https://cli-chat-proxy.grok.com/v1/settings) attempt=2\nERROR Settings fetch failed after 3 attempts",
    ):
        _assert_diagnosis({"returncode": 1, "stderr_tail": stderr}, "cli_error", True, error=error)
    _assert_diagnosis({"returncode": 1, "stderr_tail": MCP_TIMEOUT_LINE}, "timeout", True, error=error)


def test_nested_evidence_cannot_decide_completion():
    from blackhole_agent.unbound import TurnDecision, extract_json_decision

    nested = {"status": "complete", "done_when_met": True}
    submitted = {"status": "finished", "outcome_evidence": [nested]}
    response = 'earlier {"status":"continue"}\n' + json.dumps({"status": "delivered", "reply": submitted})
    assert extract_json_decision(response) == submitted
    for value in (False, "false", "true", 1, [True], None):
        assert TurnDecision.from_payload({**submitted, "done_when_met": value}).done_when_met is False


def _assert_plain_timeout(stderr, error, *, returncode=124, timed_out=True):
    result = _classify_exit(returncode, timed_out=timed_out, stderr_tail=stderr, error=error)
    assert result.class_id == "timeout"
    assert result.retryable is True


def test_grok_inference_idle_timeout_is_not_a_tool_timeout():
    from tests.acceptance import test_grok_inference_idle_resume as incident

    _assert_diagnosis(incident.HARVESTED_IDLE, INFERENCE_IDLE_TIMEOUT, False, error=incident.GROK_ERROR)
    _assert_diagnosis(incident.BARE_TIMEOUT, "timeout", True, error=incident.GROK_ERROR)
    message = 'ERROR error=Internal error: "inference idle timeout after 3600s with no chunks"'
    assert _classify_exit(0, stderr_tail=message, last_message="finished").class_id != INFERENCE_IDLE_TIMEOUT


def test_grok_doom_loop_is_not_a_tool_timeout():
    from tests.acceptance import test_grok_doom_loop_resume as incident

    _assert_diagnosis(incident.HARVESTED_DOOM, DOOM_LOOP_REPETITION, False, error=incident.GROK_ERROR)
    _assert_plain_timeout("WARN grep timed out timeout_secs=20\n", incident.GROK_ERROR)
    warning = "WARN doom-loop recovery: resample budget spent reason=doom loop detected: tail_repetition:64@thinking"
    assert _classify_exit(0, stderr_tail=warning, last_message="finished").class_id != DOOM_LOOP_REPETITION


def test_kimi_background_task_wait_is_not_a_tool_timeout():
    from tests.acceptance import test_background_task_wait_resume as incident

    _assert_diagnosis(incident.HARVESTED_WAIT, BACKGROUND_TASK_WAIT, False, error=incident.KIMI_ERROR)
    _assert_plain_timeout("WARN grep timed out timeout_secs=20\n", incident.KIMI_ERROR)
    assert classify_run_artifact(incident.ZERO_EXIT).class_id != BACKGROUND_TASK_WAIT


def test_windows_all_ones_exit_with_a_session_is_not_a_cli_error():
    from tests.acceptance import test_abnormal_process_exit_resume as incident

    _assert_diagnosis(incident.HARVESTED_DEATH, ABNORMAL_PROCESS_EXIT, False, error=incident.GROK_ERROR)
    signed = {"returncode": -1, "session_id": incident.SESSION, "command": ["grok.EXE", "--prompt", "task.md"]}
    _assert_diagnosis(signed, ABNORMAL_PROCESS_EXIT, False, error=incident.GROK_ERROR)
    _assert_diagnosis(incident.EXIT_ONE, "cli_error", True, error="Grok CLI failed with exit code 1")
    _assert_diagnosis(incident.TIMEOUT_EXIT, "timeout", True, error="Grok CLI timed out after 7200 seconds")
    assert classify_run_artifact(incident.ZERO_EXIT).class_id != ABNORMAL_PROCESS_EXIT
    _assert_diagnosis(incident.NO_SESSION, "cli_error", True, error="Kimi CLI failed with exit code 4294967295")


def test_kimi_tool_result_all_ones_exit_is_not_a_cli_retry():
    from tests.acceptance import test_sessionless_process_abort as incident

    _assert_diagnosis(incident.HARVESTED_DEATH, SESSIONLESS_PROCESS_ABORT, False, error=incident.KIMI_ERROR)
    _assert_diagnosis(incident.MENTION_ONLY, "cli_error", True, error=incident.KIMI_ERROR)
    spaced = {**incident.EXIT_ONE, "returncode": -1, "stdout_tail": '{"role": "tool", "content": "partial"}'}
    _assert_diagnosis(spaced, SESSIONLESS_PROCESS_ABORT, False, error=incident.KIMI_ERROR)
    tool = '{"role":"tool","content":"partial"}'
    _assert_diagnosis({**incident.RESUMED_GROK, "stdout_tail": tool}, ABNORMAL_PROCESS_EXIT, False,
                      error="Grok CLI failed with exit code 4294967295")
    _assert_diagnosis({**incident.EXIT_ONE, "stdout_tail": tool}, "cli_error", True,
                      error="Kimi CLI failed with exit code 1")


def test_grok_dead_session_actor_is_not_a_file_lock_timeout():
    from tests.acceptance import test_grok_dead_session_actor as incident

    _assert_diagnosis(incident.HARVESTED_DEAD, SESSION_ACTOR_DEAD, False, error=incident.GROK_ERROR)
    _assert_diagnosis(incident.FILE_LOCK_TIMEOUT, "timeout", True, error=incident.GROK_ERROR)
    warning = f"WARN Resident session actor exited unexpectedly; reaping as DeadFailed session_id={incident.SESSION}"
    assert _classify_exit(0, stderr_tail=warning, last_message="finished").class_id != SESSION_ACTOR_DEAD


def test_grok_token_generation_500_is_not_a_tool_timeout():
    from tests.acceptance import test_grok_token_generation_resume as incident

    _assert_diagnosis(incident.HARVESTED_GENERATION, TOKEN_GENERATION_FAILED, False, error=incident.GROK_ERROR)
    _assert_plain_timeout("WARN grep timed out timeout_secs=20", "Grok CLI timed out after 600 seconds")


def test_grok_max_tokens_truncation_hidden_by_grep_timeout():
    harvested = _classify_exit(
        1,
        stderr_tail=(
            "WARN grep timed out timeout_secs=20\n"
            "ERROR error=Internal error: {\n"
            '  "message": "response truncated by max_tokens",\n'
            '  "error_kind": "max_tokens_truncation"\n'
            "}\n"
            "WARN Final signal sync timed out during exit\n"
        ),
        stdout_tail=(
            '{"type":"error","message":"response truncated by max_tokens",'
            '"error_kind":"max_tokens_truncation","num_turns":25}'
        ),
        command=["grok.EXE", "--session-id", "7878ab71-f28d-4a71-a2d6-bc40e293145e"],
        error="Grok CLI failed with exit code 1",
    )
    assert harvested.class_id == OUTPUT_TRUNCATED
    assert harvested.retryable is False

    _assert_plain_timeout(
        "WARN grep timed out timeout_secs=20\n", "Grok CLI failed with exit code 1", returncode=1, timed_out=False,
    )

    one_phrase = _classify_exit(
        1,
        stderr_tail=(
            "WARN grep timed out timeout_secs=20\n"
            "notes mention max_tokens_truncation only\n"
        ),
        error="Grok CLI failed with exit code 1",
    )
    assert one_phrase.class_id == "timeout"

    clean = _classify_exit(
        1,
        stderr_tail='ERROR error=Internal error: "response truncated by max_tokens"',
        error="Grok CLI failed with exit code 1",
    )
    assert clean.class_id == OUTPUT_TRUNCATED

    zero_exit = _classify_exit(
        0,
        stderr_tail=(
            "response truncated by max_tokens error_kind max_tokens_truncation"
        ),
        last_message="finished",
    )
    assert zero_exit.class_id != OUTPUT_TRUNCATED


def test_grok_auth_wake_blip_resumes_session_without_tripping_auth():
    harvested = _classify_exit(
        124, timed_out=True,
        stderr_tail=(
            "WARN headless: background wait timed out, exiting\n"
            "Authentication is temporarily unavailable (often a network blip right after wake). "
            "Your session is still signed in and will recover automatically. "
            "no need to run /login."
        ),
        stdout_tail="Unauthorized (401) from https://cli-chat-proxy.grok.com/v1/responses",
        command=["grok.EXE", "--session-id", "2460a176-d5fb-457c-bd14-1bc6fd28b28e"],
        error="Grok CLI timed out after 600 seconds",
    )
    assert harvested.class_id == AUTH_TEMPORARILY_UNAVAILABLE
    assert harvested.retryable is False

    _assert_plain_timeout(
        "WARN headless: background wait timed out, exiting", "Grok CLI timed out after 600 seconds",
    )

    bare_401 = _classify_exit(
        1,
        stderr_tail="ERROR Unauthorized (401) Invalid or expired credentials",
        error="Grok CLI failed with exit code 1",
    )
    assert bare_401.class_id == "auth_failed"

    zero_exit = _classify_exit(
        0,
        stderr_tail=(
            "Authentication is temporarily unavailable. "
            "Your session is still signed in. no need to run /login."
        ),
        last_message="finished",
    )
    assert zero_exit.class_id != AUTH_TEMPORARILY_UNAVAILABLE


def test_builtin_proof_replays_harvested_failure():
    report = builtin_kernel_decision_salvage_proof()
    assert report["ok"] is True
    assert report["action"] == "kernel_decision_salvage"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == len(report["checks"])
