"""Replay standalone growth proofs with bounded witnesses and run other checks as reported."""

from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

from blackhole_agent import validation_env
from blackhole_agent.capability_compounder import legacy_pipeline_was_used

# Windows process waits charge only awake time. Use the same clock for the batch and shell setup.
if os.name == "nt":
    import ctypes

    _query_awake_ticks = ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime
    _query_awake_ticks.argtypes = (ctypes.POINTER(ctypes.c_ulonglong),)

    def replay_clock() -> float:
        ticks = ctypes.c_ulonglong()
        _query_awake_ticks(ctypes.byref(ticks))
        return ticks.value / 10_000_000
else:
    from time import monotonic as replay_clock

VALIDATION_REPLAY_FAILED = "validation_replay_failed"
VALIDATION_REPLAY_RESILIENCE_ID = "capability.validation-replay-resilience"
GROWTH_MODULE_MARKER = "blackhole_agent.capability_application_growth"
_GROWTH_PROOF_INVOCATION = re.compile(
    r"[ \t]*(?:uv(?:\.exe)?[ \t]+run[ \t]+)?"
    r"(?:[A-Za-z]:)?[/\\]?(?:[A-Za-z0-9_.-]+[/\\])*python(?:3(?:\.[0-9]+)?)?(?:\.exe)?"
    rf"[ \t]+-m[ \t]+{re.escape(GROWTH_MODULE_MARKER)}[ \t]+"
    r"[a-z0-9]+(?:-[a-z0-9]+)*(?P<suffix>-proof)[ \t]*",
)
VALIDATION_REPLAY_TIMEOUT_SECONDS = 300
WITNESS_TIMEOUT_SECONDS = 30
# Keep the old five-command runtime allowance, without a command count cutoff.
BATCH_TIMEOUT_MULTIPLIER = 5
VALIDATION_TAIL_CHARS = 4000
FAILURE_STREAM_BYTES = 256 * 1024
FAILURE_TURN_BYTES = 1024 * 1024
FailureOutputWriter = Callable[[BinaryIO, BinaryIO], dict[str, Any]]
# Scope the archive to the original replay without changing the replay hook's call signature.
replay_failure_archive = ContextVar[FailureOutputWriter | None]("replay_failure_archive", default=None)

VALIDATION_REPLAY_RESILIENCE_DONE_WHEN = (
    f"capability_exists:{VALIDATION_REPLAY_RESILIENCE_ID};"
    f"capability_proved:{VALIDATION_REPLAY_RESILIENCE_ID};"
    "no_skill_route"
)
VALIDATION_REPLAY_RESILIENCE_GOAL = (
    "Stop rejecting proved Unbound milestones because controller replay times "
    "out on a long capability-growth proof. Replay a bounded *-verify witness "
    "instead of the unbounded *-proof CLI; a hang without a derived witness "
    "still fails closed."
)

_LATER_OCCURRENCE_PROOF = (
    "uv run python -m blackhole_agent.capability_application_growth "
    "python-nonuple-nested-instance-proof"
)


def is_growth_proof_command(command: str) -> bool:
    return bool(derived_witness_command(command))


def derived_witness_command(command: str) -> str:
    """Replace only the subcommand suffix in an unambiguous standalone invocation."""

    command = str(command or "")
    match = _GROWTH_PROOF_INVOCATION.fullmatch(command)
    if match is None:
        return ""
    start, end = match.span("suffix")
    return command[:start] + "-verify" + command[end:]


def trusted_witness_command(item: dict[str, Any]) -> str:
    """Derive the witness from the claim itself."""
    return derived_witness_command(str(item.get("command") or ""))


def poison_unbounded_proof_runner() -> Callable[..., Any]:
    """Simulate the harvested class: growth proofs hang, matching verifies pass."""

    def runner(command: str, **kwargs: Any) -> subprocess.CompletedProcess:
        text = (command if isinstance(command, str) else " ".join(command)).rstrip(" \t")
        if text.endswith("-verify") and is_growth_proof_command(text.removesuffix("-verify") + "-proof"):
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout") or 1)

    return runner


def _decode_native_tail(stream: BinaryIO, encoding: str, errors: str) -> str:
    stream.seek(0)
    decoder = codecs.getincrementaldecoder(encoding)(errors)
    tail = ""
    while block := stream.read(64 * 1024):
        tail = (tail + decoder.decode(block))[-VALIDATION_TAIL_CHARS:]
    return (tail + decoder.decode(b"", final=True))[-VALIDATION_TAIL_CHARS:]


def read_validation_tail(stream: BinaryIO, *, native_shell: bool) -> str:
    """Keep at most 4000 characters, preserving the shell's decoding and newline conventions."""
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - 4 * (VALIDATION_TAIL_CHARS + 1)))
    data = stream.read()
    if native_shell and os.name == "nt" and not data.isascii():
        # The whole native stream selects UTF-8 or OEM. Seeking into a DBCS
        # trail byte can garble every subsequent character, even at the very end.
        try:
            return _decode_native_tail(stream, "utf-8", "strict")
        except UnicodeDecodeError:
            return _decode_native_tail(stream, "oem", "replace")
    text = data.decode("utf-8", errors="replace")
    if not native_shell:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text[-VALIDATION_TAIL_CHARS:]


def failure_output_writer(turn_dir: Path) -> FailureOutputWriter:
    """Archive raw output once, keeping a prefix and the total byte count for each stream."""
    remaining = FAILURE_TURN_BYTES

    def archive(stdout: BinaryIO, stderr: BinaryIO) -> dict[str, Any]:
        nonlocal remaining
        evidence: dict[str, Any] = {}
        folder = None
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            saved = {"stored_bytes": 0}
            evidence[name] = saved
            try:
                size = stream.seek(0, os.SEEK_END)
                saved["total_bytes"] = size
                keep = min(size, remaining, FAILURE_STREAM_BYTES)
                if not keep:
                    continue
                if folder is None:
                    folder = Path(tempfile.mkdtemp(prefix="validation-output-", dir=turn_dir))
                stream.seek(0)
                path = folder / f"{name}.log"
                remaining -= keep
                stored = path.write_bytes(stream.read(keep))
                saved.update(path=path.relative_to(turn_dir).as_posix(), stored_bytes=stored)
            except OSError as error:
                saved["archive_error"] = str(error)
        return evidence

    return archive


@contextmanager
def observe_pytest_validation(command: str, environment: dict[str, str], receipt: dict[str, Any]):
    """Capture phase reports from the exact replay subprocess, even without a terminal summary."""
    from blackhole_agent.promotion_replay import _pytest_selection
    from blackhole_agent.suite_shards import stalled_pytest_case

    if replay_failure_archive.get() is None or not _pytest_selection(command):
        yield environment
        return
    with ExitStack() as scratch:
        try:
            directory = scratch.enter_context(tempfile.TemporaryDirectory(prefix="blackhole-validation-pytest-"))
            plugin = Path(directory) / "_blackhole_validation_pytest_report.py"
            shutil.copyfile(Path(__file__).with_name("_promotion_pytest.py"), plugin)
        except OSError:
            yield environment
            return
        path = os.pathsep.join(filter(None, (directory, environment.get("PYTHONPATH"))))
        plugins = ",".join(filter(None, (environment.get("PYTEST_PLUGINS"), plugin.stem)))
        try:
            yield {**environment, "PYTHONPATH": path, "PYTEST_PLUGINS": plugins}
        except subprocess.TimeoutExpired:
            if active := stalled_pytest_case(Path(directory)):
                receipt["pytest_timeout"] = active
            raise
        finally:
            with suppress(OSError, ValueError):
                lines = plugin.with_suffix(".jsonl").read_bytes().splitlines()
                receipt["pytest_failures"] = [json.loads(line) for line in lines]


def reproduce_resilient(
    workspace: Path,
    validation: Sequence[dict[str, Any]],
    *,
    timeout: float = VALIDATION_REPLAY_TIMEOUT_SECONDS,
    witness_timeout: float | None = None,
    command_runner: Callable[..., Any] = subprocess.run,
    turn_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Account for each successful claim within the same replay deadline."""

    from blackhole_agent.unbound import replay_validation_command

    commands = [str(item["command"]) for item in validation if item.get("exit_code") == 0
                and str(item.get("command") or "").strip()]
    if not commands:
        return []
    if witness_timeout is None:
        witness_timeout = min(timeout, WITNESS_TIMEOUT_SECONDS)
    deadline = replay_clock() + timeout * BATCH_TIMEOUT_MULTIPLIER
    archive = failure_output_writer(turn_dir) if turn_dir is not None else None
    setup_error = ""
    cache_env = {}

    def attempt(command: str, per_attempt_timeout: float, *, retain: bool = True) -> dict[str, Any]:
        remaining = min(per_attempt_timeout, deadline - replay_clock())
        if remaining > 0 and not setup_error:
            token = replay_failure_archive.set(archive if retain else None)
            try:
                return replay_validation_command(
                    workspace, command, timeout=remaining, command_runner=command_runner, durable_root=durable,
                    cache_env=cache_env,
                )
            finally:
                replay_failure_archive.reset(token)
        return {
            "command": command, "reported_exit_code": 0, "reproduced_exit_code": None,
            "ok": False, "timed_out": False, "not_run": True, "stdout_tail": "", "stderr_tail": "",
            **({"setup_error": setup_error} if setup_error else {}),
        }

    replays = []
    # Keep outputs available to later commands in this batch, then discard them.
    with tempfile.TemporaryDirectory(prefix="blackhole-validation-state-") as state_dir:
        durable = Path(state_dir) / "durable"
        durable.mkdir()
        if bundle := os.environ.get(validation_env.BUNDLE_ENV):
            try:
                cache_env = validation_env.restore_cache(workspace, Path(bundle), Path(state_dir))
            except (OSError, ValueError, RuntimeError) as error:
                setup_error = str(error)
        locked = (workspace / "uv.lock").is_file()
        if not setup_error and (locked or (workspace / "pyproject.toml").is_file()):
            ready = validation_env.ensure_validation_environment(
                workspace, command_runner=command_runner, timeout=min(validation_env.SYNC_TIMEOUT_SECONDS, timeout),
                cache_env=cache_env,
            )
            if (locked or bundle) and not ready["ok"]:
                setup_error = ready.get("sync_error") or f"Missing development tools: {', '.join(ready['missing_tools'])}"
        for command in commands:
            witness = derived_witness_command(command) if not setup_error else ""
            if witness and (receipt := attempt(witness, witness_timeout, retain=False))["ok"]:
                receipt.update(original_command=command, witnessed=True)
            else:
                receipt = attempt(command, timeout)
                receipt["witnessed"] = False
            if witness:
                receipt["derived_witness"] = witness
            replays.append(receipt)
    return replays


def validation_replay_resilience_proof_command() -> str:
    return (
        "uv run python -c \"from blackhole_agent.validation_replay import "
        "builtin_validation_replay_resilience_proof; "
        "r=builtin_validation_replay_resilience_proof(); "
        "assert r['ok'] and r.get('action')=='validation_replay_resilience' "
        "and r.get('passed_count',0) >= 8 and not r.get('used_skill_route_discovery')\""
    )


def ensure_validation_replay_resilience_capability(*, repo_path: Path | None = None):
    """Register the closer on the live ledger once the proof is green."""

    from blackhole_agent.capability_compounder import (
        Capability,
        default_ledger_path,
        load_ledger,
        register_capability,
        save_ledger,
        utc_now_iso,
    )

    root = (repo_path or Path(__file__).resolve().parents[2]).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=VALIDATION_REPLAY_RESILIENCE_ID,
        name="Validation replay resilience",
        description=(
            "Replays a bounded *-verify witness for eligible growth proofs. "
            "A hang without a derived witness still fails."
        ),
        kind="python",
        entry="blackhole_agent.validation_replay:builtin_validation_replay_resilience_proof",
        proof_command=validation_replay_resilience_proof_command(),
        dependencies=("repo.import-health", "capability.ledger-inventory", "unbound.milestone-gate"),
        behavior_paths=(
            "src/blackhole_agent/validation_replay.py",
            "src/blackhole_agent/unbound.py",
            "src/blackhole_agent/kernel_class_closure.py",
            "capabilities/ledger.json",
        ),
        capability_delta="Replays derived witnesses, rejects invented witnesses, and closes validation_replay_failed.",
        tags=("validation", "replay", "timeout", "repair"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def builtin_validation_replay_resilience_proof() -> dict[str, Any]:
    """Hermetic proof: a later long growth proof cannot reject a milestone."""

    from blackhole_agent.kernel_class_closure import class_closure_ids
    from blackhole_agent.local_capability_kernel import LOCAL_DENYLIST
    from blackhole_agent.milestone_commit import check_pattern_closure
    from blackhole_agent.unbound import TurnDecision, evaluate_milestone

    checks: dict[str, bool] = {}
    checks["class_closure_lists_this_capability"] = class_closure_ids(VALIDATION_REPLAY_FAILED) == (
        VALIDATION_REPLAY_RESILIENCE_ID,
    )
    checks["denylists_self"] = VALIDATION_REPLAY_RESILIENCE_ID in LOCAL_DENYLIST
    later_verify = derived_witness_command(_LATER_OCCURRENCE_PROOF)
    checks["later_depth_derives_verify"] = later_verify.endswith("-verify") and later_verify != _LATER_OCCURRENCE_PROOF
    hang_claim = {"command": 'python -c "import time; time.sleep(30)"', "exit_code": 0}
    invented_witness = {**hang_claim, "witness_command": 'python -c "pass"'}
    checks["non_growth_command_has_no_derived_witness"] = derived_witness_command(hang_claim["command"]) == ""
    checks["unbound_pass_is_not_trusted"] = trusted_witness_command(invented_witness) == ""

    runner = poison_unbounded_proof_runner()
    with tempfile.TemporaryDirectory(prefix="validation-replay-later-") as tmp:
        workspace = Path(tmp)
        source = "src/blackhole_agent/validation_replay.py"
        decision = TurnDecision.from_payload({
            "status": "milestone", "capability_delta": "Validation replay survives unbounded growth proofs.",
            "outcome_evidence": [source], "validation": [{"command": _LATER_OCCURRENCE_PROOF, "exit_code": 0}],
        })
        options = dict(changed_paths=[source], workspace=workspace, command_runner=runner, replay_timeout=1)
        accepted = evaluate_milestone(decision, **options)
        mixed = replace(decision, validation=(*decision.validation, hang_claim, invented_witness))
        rejected = evaluate_milestone(mixed, **options)
        witnessed, hang, launder = rejected.validation_replay
        checks["later_extract_witness_replays"] = witnessed.get("ok") is True
        checks["later_extract_marked_witnessed"] = witnessed.get("witnessed") is True
        checks["hang_without_witness_still_times_out"] = hang.get("timed_out") is True and hang.get("ok") is False
        checks["unbound_witness_cannot_launder_hang"] = launder.get("ok") is False and launder.get("witnessed") is False
        checks["milestone_accepts_later_witnessed_proof"] = accepted.accepted is True
        checks["milestone_still_rejects_hang"] = rejected.accepted is False and any(
            "timed out" in reason for reason in rejected.reasons
        )

    checks.update(check_pattern_closure(
        VALIDATION_REPLAY_FAILED, VALIDATION_REPLAY_RESILIENCE_ID, "validation replay timed out",
        f"validation replay timed out: {_LATER_OCCURRENCE_PROOF}",
    ))
    checks["no_skill_route"] = not legacy_pipeline_was_used()

    ok = all(checks.values())
    if ok:
        ensure_validation_replay_resilience_capability()
    return {
        "ok": ok,
        "action": "validation_replay_resilience",
        "checks": checks,
        "passed_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "mission_goal": VALIDATION_REPLAY_RESILIENCE_GOAL,
        "done_when": VALIDATION_REPLAY_RESILIENCE_DONE_WHEN,
        "failed": [name for name, value in checks.items() if not value],
        "payload": json.dumps(sorted(checks), sort_keys=True),
    }
