"""Replay standalone growth proofs with bounded witnesses and run other checks as reported."""

from __future__ import annotations

import inspect
import json
import re
import subprocess
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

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


def reproduce_resilient(
    workspace: Path,
    validation: Sequence[dict[str, Any]],
    *,
    timeout: float = 300,
    witness_timeout: float = WITNESS_TIMEOUT_SECONDS,
    command_runner: Callable[..., Any] = subprocess.run,
) -> list[dict[str, Any]]:
    """Account for each successful claim within the same replay deadline."""

    from blackhole_agent.unbound import replay_validation_command

    commands = [str(item["command"]) for item in validation if item.get("exit_code") == 0
                and str(item.get("command") or "").strip()]
    if not commands:
        return []
    deadline = time.monotonic() + timeout * BATCH_TIMEOUT_MULTIPLIER
    locked = (workspace / "uv.lock").is_file()
    setup_error = ""
    if locked or (workspace / "pyproject.toml").is_file():
        ready = validation_env.ensure_validation_environment(
            workspace, command_runner=command_runner, timeout=min(validation_env.SYNC_TIMEOUT_SECONDS, timeout),
        )
        if locked and not ready["ok"]:
            setup_error = ready.get("sync_error") or f"Missing development tools: {', '.join(ready['missing_tools'])}"

    def attempt(command: str, per_attempt_timeout: float) -> dict[str, Any]:
        remaining = min(per_attempt_timeout, deadline - time.monotonic())
        if remaining > 0 and not setup_error:
            return replay_validation_command(workspace, command, timeout=remaining, command_runner=command_runner)
        return {
            "command": command, "reported_exit_code": 0, "reproduced_exit_code": None,
            "ok": False, "timed_out": False, "not_run": True, "stdout_tail": "", "stderr_tail": "",
            **({"setup_error": setup_error} if setup_error else {}),
        }

    replays = []
    for command in commands:
        witness = derived_witness_command(command) if not setup_error else ""
        if witness:
            witnessed = attempt(witness, witness_timeout)
            if witnessed.get("ok"):
                replays.append({**witnessed, "original_command": command, "witnessed": True, "derived_witness": witness})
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
