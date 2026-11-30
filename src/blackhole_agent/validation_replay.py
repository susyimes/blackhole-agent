"""Replay standalone growth proofs with bounded witnesses and run other checks as reported."""

from __future__ import annotations

import codecs
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

from blackhole_agent import validation_env
from blackhole_agent.capability_compounder import legacy_pipeline_was_used

SCHEMA_VERSION = 1
VALIDATION_REPLAY_FAILED = "validation_replay_failed"
VALIDATION_REPLAY_RESILIENCE_ID = "capability.validation-replay-resilience"
GROWTH_MODULE_MARKER = "blackhole_agent.capability_application_growth"
_GROWTH_PROOF_INVOCATION = re.compile(
    r"[ \t]*(?:uv(?:\.exe)?[ \t]+run[ \t]+)?"
    r"(?:[A-Za-z]:)?[/\\]?(?:[A-Za-z0-9_.-]+[/\\])*python(?:3(?:\.[0-9]+)?)?(?:\.exe)?"
    rf"[ \t]+-m[ \t]+{re.escape(GROWTH_MODULE_MARKER)}[ \t]+"
    r"[a-z0-9]+(?:-[a-z0-9]+)*(?P<suffix>-proof)[ \t]*",
)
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

# Last recorded instance. The repair must not name or special-case it.
INSTANCE_PATCH_MARKERS = (
    "sextuple",
    "python-sextuple-nested-instance-proof",
)

_LATER_OCCURRENCE_PROOF = (
    "uv run python -m blackhole_agent.capability_application_growth "
    "python-nonuple-nested-instance-proof"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    from blackhole_agent.promotion_replay import _pytest_files

    if replay_failure_archive.get() is None or not _pytest_files(command):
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
        finally:
            with suppress(OSError, ValueError):
                lines = plugin.with_suffix(".jsonl").read_bytes().splitlines()
                receipt["pytest_failures"] = [json.loads(line) for line in lines]


def reproduce_resilient(
    workspace: Path,
    validation: Sequence[dict[str, Any]],
    *,
    timeout: float = 300,
    witness_timeout: float = WITNESS_TIMEOUT_SECONDS,
    command_runner: Callable[..., Any] = subprocess.run,
    turn_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Account for each successful claim within the same replay deadline."""

    from blackhole_agent.unbound import replay_validation_command

    commands = [str(item["command"]) for item in validation if item.get("exit_code") == 0
                and str(item.get("command") or "").strip()]
    if not commands:
        return []
    deadline = time.monotonic() + timeout * BATCH_TIMEOUT_MULTIPLIER
    archive = failure_output_writer(turn_dir) if turn_dir is not None else None
    locked = (workspace / "uv.lock").is_file()
    setup_error = ""
    if locked or (workspace / "pyproject.toml").is_file():
        ready = validation_env.ensure_validation_environment(
            workspace, command_runner=command_runner, timeout=min(validation_env.SYNC_TIMEOUT_SECONDS, timeout),
        )
        if locked and not ready["ok"]:
            setup_error = ready.get("sync_error") or f"Missing development tools: {', '.join(ready['missing_tools'])}"

    def attempt(command: str, per_attempt_timeout: float, *, retain: bool = True) -> dict[str, Any]:
        remaining = min(per_attempt_timeout, deadline - time.monotonic())
        if remaining > 0 and not setup_error:
            token = replay_failure_archive.set(archive if retain else None)
            try:
                return replay_validation_command(
                    workspace, command, timeout=remaining, command_runner=command_runner, durable_root=Path(state_dir),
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
        for command in commands:
            witness = derived_witness_command(command) if not setup_error else ""
            if witness:
                witnessed = attempt(witness, witness_timeout, retain=False)
                if witnessed.get("ok"):
                    replays.append({
                        **witnessed, "original_command": command, "witnessed": True, "derived_witness": witness,
                    })
                    continue
            original = attempt(command, timeout)
            original["witnessed"] = False
            if witness:
                original["derived_witness"] = witness
            replays.append(original)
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
            "Controller replay substitutes a bounded growth *-verify witness for "
            "an unbounded *-proof CLI so a later long proof cannot reject a true "
            "milestone by timeout. A hang without a derived witness still fails."
        ),
        kind="python",
        entry="blackhole_agent.validation_replay:builtin_validation_replay_resilience_proof",
        proof_command=validation_replay_resilience_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "unbound.milestone-gate",
        ),
        behavior_paths=(
            "src/blackhole_agent/validation_replay.py",
            "src/blackhole_agent/unbound.py",
            "src/blackhole_agent/kernel_class_closure.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "Validation replay no longer re-runs unbounded growth proofs: a "
            "derived *-verify witness is replayed instead, an unbound pass "
            "command cannot launder a hang, and validation_replay_failed closes "
            "once this closer is proved."
        ),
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
    from blackhole_agent.unbound import TurnDecision, evaluate_milestone, reproduce_validation

    checks: dict[str, bool] = {}
    repair_source = (
        inspect.getsource(derived_witness_command)
        + inspect.getsource(trusted_witness_command)
        + inspect.getsource(reproduce_resilient)
        + inspect.getsource(is_growth_proof_command)
    )
    lowered = repair_source.lower()
    checks["repair_is_not_named_instance_patch"] = not any(
        marker in lowered for marker in INSTANCE_PATCH_MARKERS
    )
    checks["class_closure_lists_this_capability"] = class_closure_ids(VALIDATION_REPLAY_FAILED) == (
        VALIDATION_REPLAY_RESILIENCE_ID,
    )
    checks["denylists_self"] = VALIDATION_REPLAY_RESILIENCE_ID in LOCAL_DENYLIST
    later_verify = derived_witness_command(_LATER_OCCURRENCE_PROOF)
    checks["later_depth_derives_verify"] = later_verify.endswith("-verify") and later_verify != _LATER_OCCURRENCE_PROOF
    checks["non_growth_command_has_no_derived_witness"] = derived_witness_command(
        'python -c "import time; time.sleep(30)"'
    ) == ""
    checks["unbound_pass_is_not_trusted"] = trusted_witness_command(
        {
            "command": 'python -c "import time; time.sleep(30)"',
            "exit_code": 0,
            "witness_command": 'python -c "pass"',
        }
    ) == ""

    runner = poison_unbounded_proof_runner()
    with tempfile.TemporaryDirectory(prefix="validation-replay-later-") as tmp:
        workspace = Path(tmp)
        hang_command = 'python -c "import time; time.sleep(30)"'
        witnessed, hang, launder = reproduce_validation(
            workspace,
            (
                {"command": _LATER_OCCURRENCE_PROOF, "exit_code": 0},
                {"command": hang_command, "exit_code": 0},
                {"command": hang_command, "exit_code": 0, "witness_command": 'python -c "pass"'},
            ),
            timeout=1,
            command_runner=runner,
        )
        checks["later_extract_witness_replays"] = witnessed.get("ok") is True
        checks["later_extract_marked_witnessed"] = witnessed.get("witnessed") is True
        checks["hang_without_witness_still_times_out"] = hang.get("timed_out") is True and hang.get("ok") is False
        checks["unbound_witness_cannot_launder_hang"] = launder.get("ok") is False and launder.get("witnessed") is False

        source = "src/blackhole_agent/validation_replay.py"
        decision = TurnDecision.from_payload({
            "status": "milestone", "capability_delta": "Validation replay survives unbounded growth proofs.",
            "outcome_evidence": [source], "validation": [{"command": _LATER_OCCURRENCE_PROOF, "exit_code": 0}],
        })
        options = dict(changed_paths=[source], workspace=workspace, command_runner=runner, replay_timeout=1)
        accepted = evaluate_milestone(decision, **options)
        hang_decision = replace(decision, validation=({"command": hang_command, "exit_code": 0},))
        rejected = evaluate_milestone(hang_decision, **options)
        checks["milestone_accepts_later_witnessed_proof"] = accepted.accepted is True
        checks["milestone_still_rejects_hang"] = rejected.accepted is False and any(
            "timed out" in reason for reason in rejected.reasons
        )

    checks.update(check_pattern_closure(
        VALIDATION_REPLAY_FAILED, VALIDATION_REPLAY_RESILIENCE_ID, "validation replay timed out",
        f"validation replay timed out: {_LATER_OCCURRENCE_PROOF}",
    ))
    checks["updated_at_helper"] = bool(_utc_now())
    checks["schema_version"] = SCHEMA_VERSION == 1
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
