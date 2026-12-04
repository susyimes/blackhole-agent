"""Shared observations and on-disk report format for mixed stack repairs."""

import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from blackhole_agent.capability_compounder import CapabilityLedger, atomic_write_json, legacy_pipeline_was_used, utc_now_iso
from blackhole_agent.capability_recovery import BREAK_FAILING_PROOF, BREAK_STALE_STAMP, apply_synthetic_break
from blackhole_agent.capability_repair import _clone_ledger
from blackhole_agent.durable_state import durable_read_path


def health_projection(bundle: Mapping[str, Any]) -> dict:
    headlines = bundle.get("headlines") or {}
    health = bundle.get("health") or {}
    application = headlines.get("application") or {}
    return {
        "health": {
            "healthy": health.get("healthy"),
            "green_count": health.get("green_count"),
            "plane_count": health.get("plane_count"),
            "planes_green": dict(health.get("planes_green") or {}),
        },
        "drifted_goals": list((headlines.get("watchdog") or {}).get("drifted_goals") or []),
        "repair_count": (headlines.get("recovery") or {}).get("repair_count"),
        "application_ok": application.get("ok"),
        "unsolvable_count": application.get("unsolvable_count"),
    }


def stack_is_healthy(record: Mapping[str, Any]) -> bool:
    health = record.get("health") or {}
    return (
        bool(health.get("healthy")) and health.get("green_count") == health.get("plane_count") == 4
        and not list(record.get("drifted_goals") or [])
        and record.get("repair_count") == 0 and record.get("unsolvable_count") == 0
    )


def observe_repairs(
    ledger: CapabilityLedger, member: str, has_tasks: bool,
    repair: Callable[[CapabilityLedger, str], tuple[CapabilityLedger, dict]], headlines: Callable[[CapabilityLedger], dict],
) -> tuple[dict, dict]:
    def observe(fault: str) -> dict:
        if member and has_tasks:
            broken = apply_synthetic_break(_clone_ledger(ledger), member, fault)
            restored, detail = repair(broken, member)
            health = health_projection(headlines(restored))
        else:
            detail = {}
            health = dict.fromkeys(("health", "drifted_goals", "repair_count", "application_ok", "unsolvable_count"))
        return {
            "repair": {
                "capability_id": member,
                "ok": bool(detail.get("ok")),
                "verdict": str(detail.get("verdict") or ""),
                "repair_actions": list(detail.get("repair_actions") or []),
                "honest": bool(detail.get("honest")),
                "last_proof_exit_code": detail.get("last_proof_exit_code"),
            },
            **health,
        }

    return observe(BREAK_STALE_STAMP), observe(BREAK_FAILING_PROOF)


def _report_digest(report: dict) -> str:
    excluded = {"generated_at", "run_at", "report_dir", "report_digest"}
    body = {key: value for key, value in report.items() if key not in excluded}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def write_report(observations: dict, *, kind: str, ids: str, version: int, directory: Path, pointer: Path | None) -> dict:
    verdicts = observations["verdicts"]
    report = {
        **observations,
        "kind": kind,
        "schema_version": version,
        "generated_at": utc_now_iso(),
        "grade": {
            "ok": observations["ok"],
            "verdict_count": len(verdicts),
            "verdicts_passed": sum(1 for value in verdicts.values() if value),
        },
        "used_skill_route_discovery": legacy_pipeline_was_used(),
        "ok": bool(observations["ok"]) and not legacy_pipeline_was_used(),
    }
    report["report_digest"] = _report_digest(report)
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write_json(directory / "report.json", report)
    location = {"ok": report["ok"], "report_dir": str(directory), "report_digest": report["report_digest"]}
    if pointer is not None:
        atomic_write_json(pointer, location)
    summary = (ids, "verdicts", "healed", "unrepairable", "used_skill_route_discovery")
    return {**location, **{key: report[key] for key in summary}}


def verify_report(directory: Path, check_summaries: Callable[[dict], dict]) -> dict:
    path = durable_read_path(directory / "report.json")
    if not path.is_file():
        return {"ok": False, "error": f"missing report.json in {directory}"}
    report = json.loads(path.read_text(encoding="utf-8"))
    checks = {
        "digest_match": _report_digest(report) == report.get("report_digest"),
        "no_skill_route": not bool(report.get("used_skill_route_discovery")) and not legacy_pipeline_was_used(),
        **check_summaries(report),
    }
    return {"ok": all(checks.values()), "checks": checks, "report_digest": report.get("report_digest")}
