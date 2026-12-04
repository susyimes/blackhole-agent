"""Grade an absorbed producer and its composition after two repair attempts.

The base recovery loop supplies the isolation control. The mixed stack records
its health with a stale producer, after repair, and with a failing proof.
"""

from __future__ import annotations

import json
import tempfile
from functools import partial
from pathlib import Path
from typing import Any, Mapping, Sequence

from blackhole_agent._stack_repair import health_projection, observe_repairs, stack_is_healthy, verify_report, write_report
from blackhole_agent.capability_absorbed_composition import ABSORBED_COMPOSITION_ID
from blackhole_agent.capability_absorbed_recovery import (
    ABSORBED_RECOVERY_ID,
    repair_absorbed_member,
)
from blackhole_agent.capability_absorbed_reliability import load_absorbed_composition_tasks
from blackhole_agent.capability_absorbed_stack import (
    ABSORBED_STACK_ID,
    collect_absorbed_headlines,
    compute_stack_verdicts as compute_absorbed_stack_verdicts,
)
from blackhole_agent.capability_application import APPLICATION_TASKS, ApplicationTask
from blackhole_agent.capability_compounder import (
    Capability,
    atomic_write_json,
    default_ledger_path,
    legacy_pipeline_was_used,
    load_ledger,
    register_capability,
    save_ledger,
    utc_now_iso,
)
from blackhole_agent.capability_recovery import BREAK_STALE_STAMP, run_recovery_loop

SCHEMA_VERSION = 1
ABSORBED_STACK_REPAIR_ID = "capability.absorbed-stack-repair-plane"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACT_DIR = REPO_ROOT / "artifacts" / "capability-absorbed-stack-repair"
LATEST_POINTER = DEFAULT_ARTIFACT_DIR / "latest-repair.json"


def compute_repair_verdicts(
    *,
    tasks: Sequence[ApplicationTask] | None = None,
) -> dict[str, Any]:
    """Isolation, fail, heal-and-restore, and honest-unrepairable verdicts."""

    absorbed_tasks = list(tasks) if tasks is not None else load_absorbed_composition_tasks()
    absorbed_ids = [task.id for task in absorbed_tasks]
    stack = compute_absorbed_stack_verdicts(tasks=absorbed_tasks)
    producer_id = str(stack.get("producer_id") or "")
    composition_id = str(stack.get("composition_id") or "")
    base_ids = {task.id for task in APPLICATION_TASKS}
    live_ledger = load_ledger(default_ledger_path(REPO_ROOT))
    stack_verdicts = dict(stack.get("verdicts") or {})
    live = health_projection(stack.get("live") or {})
    red = health_projection(stack.get("red") or {})

    isolation = run_recovery_loop(breaks={producer_id: BREAK_STALE_STAMP} if producer_id else None)
    isolation_ids = {str(record.get("id")) for record in (isolation.get("task_records") or [])}
    isolation_summary = {
        "ok": bool(isolation.get("ok")),
        "repair_count": (isolation.get("recovery") or {}).get("repair_count"),
        "task_ids": sorted(isolation_ids),
        "repair_ids": [
            str(repair.get("capability_id")) for repair in (isolation.get("repairs") or [])
        ],
        "stack_base_isolation": bool(stack_verdicts.get("base_isolation")),
        "base_stack_ignores_red_producer": bool(stack_verdicts.get("base_stack_ignores_red_producer")),
        "stack_red_producer_fails": bool(stack_verdicts.get("red_producer_fails_stack")),
    }

    headlines = partial(collect_absorbed_headlines, tasks=absorbed_tasks, live_ledger=live_ledger,
                        producer_id=producer_id, composition_id=composition_id)
    healed, unrepairable = observe_repairs(live_ledger, producer_id, bool(absorbed_tasks), repair_absorbed_member, headlines)

    verdicts = {
        "has_absorbed_goals": bool(absorbed_ids),
        "base_isolation": bool(absorbed_ids)
        and bool(isolation_summary["ok"])
        and isolation_summary["repair_count"] == 0
        and producer_id not in isolation_summary["repair_ids"]
        and isolation_ids.isdisjoint(absorbed_ids)
        and isolation_ids == base_ids
        and bool(isolation_summary["stack_base_isolation"])
        and bool(isolation_summary["base_stack_ignores_red_producer"]),
        "live_absorbed_stack_healthy": stack_is_healthy(live) and bool(absorbed_ids),
        "red_producer_fails_stack": bool(absorbed_ids)
        and not bool((red.get("health") or {}).get("healthy"))
        and composition_id in list(red.get("drifted_goals") or [])
        and (red.get("repair_count") or 0) >= 1
        and bool(isolation_summary["stack_red_producer_fails"]),
        "healable_producer_restores_stack": bool(absorbed_ids)
        and (healed.get("repair") or {}).get("verdict") == "repaired"
        and (healed.get("repair") or {}).get("last_proof_exit_code") == 0
        and stack_is_healthy(healed),
        "unrepairable_producer_leaves_stack_unhealthy": bool(absorbed_ids)
        and (unrepairable.get("repair") or {}).get("verdict") == "unrepairable"
        and (unrepairable.get("repair") or {}).get("last_proof_exit_code") not in (0, None)
        and not bool((unrepairable.get("health") or {}).get("healthy"))
        and composition_id in list(unrepairable.get("drifted_goals") or [])
        and (unrepairable.get("repair_count") or 0) >= 1,
        "no_skill_route": not legacy_pipeline_was_used(),
    }
    return {
        "absorbed_ids": absorbed_ids,
        "producer_id": producer_id,
        "composition_id": composition_id,
        "isolation": isolation_summary,
        "live": live,
        "red": red,
        "healed": healed,
        "unrepairable": unrepairable,
        "verdicts": verdicts,
        "ok": all(verdicts.values()) and not legacy_pipeline_was_used(),
    }


def run_absorbed_stack_repair_plane(output_dir: Path | None = None) -> dict[str, Any]:
    """Prove fail/heal/restore honesty, seal a report, persist the live artifact."""

    directory = output_dir or DEFAULT_ARTIFACT_DIR
    pointer = LATEST_POINTER if directory.resolve() == DEFAULT_ARTIFACT_DIR.resolve() else None
    return write_report(compute_repair_verdicts(), kind="capability_absorbed_stack_repair", ids="absorbed_ids",
                        version=SCHEMA_VERSION, directory=directory, pointer=pointer)


def _summaries_match_verdicts(report: Mapping[str, Any]) -> dict[str, bool]:
    """Pure consistency: recorded verdicts must follow recorded summaries."""

    verdicts = report.get("verdicts") or {}
    isolation = report.get("isolation") or {}
    live = report.get("live") or {}
    red = report.get("red") or {}
    healed = report.get("healed") or {}
    unrepairable = report.get("unrepairable") or {}
    absorbed_ids = list(report.get("absorbed_ids") or [])
    producer_id = str(report.get("producer_id") or "")
    composition_id = str(report.get("composition_id") or "")
    isolation_ids = set(isolation.get("task_ids") or [])
    base_ids = {task.id for task in APPLICATION_TASKS}
    derived = {
        "has_absorbed_goals": bool(absorbed_ids),
        "base_isolation": bool(absorbed_ids)
        and bool(isolation.get("ok"))
        and isolation.get("repair_count") == 0
        and producer_id not in list(isolation.get("repair_ids") or [])
        and isolation_ids.isdisjoint(absorbed_ids)
        and isolation_ids == base_ids
        and bool(isolation.get("stack_base_isolation"))
        and bool(isolation.get("base_stack_ignores_red_producer")),
        "live_absorbed_stack_healthy": stack_is_healthy(live) and bool(absorbed_ids),
        "red_producer_fails_stack": bool(absorbed_ids)
        and not bool((red.get("health") or {}).get("healthy"))
        and composition_id in list(red.get("drifted_goals") or [])
        and (red.get("repair_count") or 0) >= 1
        and bool(isolation.get("stack_red_producer_fails")),
        "healable_producer_restores_stack": bool(absorbed_ids)
        and (healed.get("repair") or {}).get("verdict") == "repaired"
        and (healed.get("repair") or {}).get("last_proof_exit_code") == 0
        and stack_is_healthy(healed),
        "unrepairable_producer_leaves_stack_unhealthy": bool(absorbed_ids)
        and (unrepairable.get("repair") or {}).get("verdict") == "unrepairable"
        and (unrepairable.get("repair") or {}).get("last_proof_exit_code") not in (0, None)
        and not bool((unrepairable.get("health") or {}).get("healthy"))
        and composition_id in list(unrepairable.get("drifted_goals") or [])
        and (unrepairable.get("repair_count") or 0) >= 1,
        "no_skill_route": not bool(report.get("used_skill_route_discovery")),
    }
    grade = report.get("grade") or {}
    expected_ok = all(derived.values())
    return {
        "verdicts_follow_summaries": derived == dict(verdicts),
        "grade_follows_verdicts": grade.get("ok") is expected_ok
        and grade.get("verdict_count") == len(derived)
        and grade.get("verdicts_passed") == sum(1 for value in derived.values() if value),
        "report_ok_follows_grade": bool(report.get("ok")) is expected_ok,
    }


def verify_absorbed_stack_repair_report(report_dir: Path) -> dict[str, Any]:
    """Recompute the sealed digest and check the verdicts against their recorded observations."""
    return verify_report(report_dir, _summaries_match_verdicts)


def absorbed_stack_repair_proof_command() -> str:
    return (
        "uv run python -c \"from blackhole_agent.capability_absorbed_stack_repair import "
        "builtin_absorbed_stack_repair_proof; "
        "r=builtin_absorbed_stack_repair_proof(); "
        "assert r['ok'] and r.get('verdicts',{}).get('base_isolation') "
        "and r.get('verdicts',{}).get('live_absorbed_stack_healthy') "
        "and r.get('verdicts',{}).get('red_producer_fails_stack') "
        "and r.get('verdicts',{}).get('healable_producer_restores_stack') "
        "and r.get('verdicts',{}).get('unrepairable_producer_leaves_stack_unhealthy') "
        "and r.get('verify_ok') and r.get('tamper_detected') "
        "and r.get('misgrade_detected') and not r.get('used_skill_route_discovery')\""
    )


def ensure_absorbed_stack_repair_capability(*, repo_path: Path | None = None) -> Capability:
    """Register the plane on the live ledger once the proof is green."""

    root = (repo_path or REPO_ROOT).resolve()
    path = default_ledger_path(root)
    ledger = load_ledger(path)
    capability = Capability(
        id=ABSORBED_STACK_REPAIR_ID,
        name="Absorbed composition stack-repair plane",
        description=(
            "Restores mixed absorbed stack health the snapshot grade cannot: "
            "a healable red producer is repaired in-process and the mixed "
            "absorbed stack returns to green; an unrepairable producer leaves "
            "the stack unhealthy; default recovery stays on base goals."
        ),
        kind="python",
        entry="blackhole_agent.capability_absorbed_stack_repair:builtin_absorbed_stack_repair_proof",
        proof_command=absorbed_stack_repair_proof_command(),
        dependencies=(
            "repo.import-health",
            "capability.ledger-inventory",
            "capability.goal-stack-health",
            ABSORBED_COMPOSITION_ID,
            ABSORBED_RECOVERY_ID,
            ABSORBED_STACK_ID,
        ),
        behavior_paths=(
            "src/blackhole_agent/capability_absorbed_stack_repair.py",
            "src/blackhole_agent/_stack_repair.py",
            "src/blackhole_agent/capability_absorbed_stack.py",
            "src/blackhole_agent/capability_absorbed_recovery.py",
            "src/blackhole_agent/capability_recovery.py",
            "capabilities/ledger.json",
        ),
        capability_delta=(
            "Mixed absorbed stack health is restorable: a healable red "
            "producer is repaired and the mixed absorbed stack grade returns "
            "to green, while an unrepairable producer leaves the stack unhealthy."
        ),
        tags=("absorbed", "stack-health", "repair", "recovery", "composition"),
        last_proved_at=utc_now_iso(),
        last_proof_exit_code=0,
    )
    register_capability(ledger, capability, replace=True)
    save_ledger(path, ledger)
    return capability


def builtin_absorbed_stack_repair_proof() -> dict[str, Any]:
    """Registered proof: isolation, restore, honest failure, seal, tamper, misgrade."""

    with tempfile.TemporaryDirectory(prefix="blackhole-absorbed-stack-repair-") as tmp:
        report_dir = Path(tmp) / "report"
        result = run_absorbed_stack_repair_plane(report_dir)
        if not result.get("ok"):
            return {**result, "verify_ok": False, "tamper_detected": False, "misgrade_detected": False}
        verification = verify_absorbed_stack_repair_report(report_dir)
        report_path = report_dir / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        tampered = json.loads(json.dumps(report))
        tampered["verdicts"]["healable_producer_restores_stack"] = not tampered["verdicts"][
            "healable_producer_restores_stack"
        ]
        atomic_write_json(report_path, tampered)
        tamper_failed = not verify_absorbed_stack_repair_report(report_dir)["ok"]
        misgraded = json.loads(json.dumps(report))
        misgraded["grade"]["ok"] = not bool(misgraded["grade"]["ok"])
        atomic_write_json(report_path, misgraded)
        misgrade_failed = not verify_absorbed_stack_repair_report(report_dir)["ok"]
        atomic_write_json(report_path, report)

    DEFAULT_ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(DEFAULT_ARTIFACT_DIR / "report.json", report)
    atomic_write_json(
        LATEST_POINTER,
        {"report_dir": str(DEFAULT_ARTIFACT_DIR), "report_digest": report["report_digest"], "ok": report["ok"]},
    )
    live_verified = verify_absorbed_stack_repair_report(DEFAULT_ARTIFACT_DIR)
    ok = (
        bool(result["ok"])
        and bool(verification.get("ok"))
        and tamper_failed
        and misgrade_failed
        and bool(live_verified.get("ok"))
        and not legacy_pipeline_was_used()
    )
    if ok:
        ensure_absorbed_stack_repair_capability()
    return {
        **result,
        "ok": ok,
        "verify_ok": bool(verification.get("ok")),
        "tamper_detected": tamper_failed,
        "misgrade_detected": misgrade_failed,
        "live_verify_ok": bool(live_verified.get("ok")),
        "action": "absorbed_stack_repair_plane",
        "live_report_dir": str(DEFAULT_ARTIFACT_DIR),
        "used_skill_route_discovery": legacy_pipeline_was_used(),
    }
