"""Shared scheduler and on-disk mission fixtures for login recovery tests."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from blackhole_agent import unbound
from blackhole_agent.loop_login_prune import DEFAULT_PRUNE_RETENTION_DAYS
from blackhole_agent.loop_login_rollup import LOGIN_AUDIT_ROLLUP_EVENT
from blackhole_agent.loop_login_tombstone import LOGIN_AUDIT_TOMBSTONE_EVENT


class RecordingScheduler:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}

    @staticmethod
    def _key(payload: dict) -> str:
        return f"{payload.get('name') or ''}|{payload.get('repo_path') or ''}"

    def __call__(self, payload: dict) -> dict:
        action = payload.get("action")
        if action == "list":
            return {
                "backend": "test",
                "listed": True,
                "tasks": [dict(task) for task in self.tasks.values()],
            }
        key = self._key(payload)
        if action == "unschedule":
            self.tasks.pop(key, None)
            return {"backend": "test", "unscheduled": True}
        self.tasks[key] = dict(payload)
        return {"backend": "test", "applied": True}


def seed_orphaned_loop(repo: Path, *, loop_id: str, pid: int, status: str = "orphaned", **fields) -> Path:
    path = unbound.continuous_loop_state_path(repo)
    unbound.save_continuous_loop_state(
        path,
        {
            "loop_id": loop_id,
            "status": status,
            "pid": pid,
            "orphaned_from_status": "running_mission" if status == "orphaned" else "",
            "current_mission_id": "unfinished",
            "current_state_path": str(repo / "mission.json"),
            "last_error": "preserve diagnostic",
            "stop_reason": "controller_process_missing" if status == "orphaned" else "operator_stop",
            **fields,
        },
    )
    (repo / "mission.json").write_text('{"status":"active"}\n', encoding="utf-8")
    return path


def aged_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")


def fresh_dead_pid(start: int) -> int:
    while unbound.pid_is_running(start):
        start += 2
    return start


def tombstone(task_name: str, *, pruned_days: int, **fields) -> dict:
    return {
        "schema_version": 1, "event": LOGIN_AUDIT_TOMBSTONE_EVENT, "tombstone": True,
        "task_name": task_name, "reason": "registration_gone",
        "aged_out_scrubbed_at": aged_iso(pruned_days + DEFAULT_PRUNE_RETENTION_DAYS),
        "pruned_at": aged_iso(pruned_days), "retention_days": DEFAULT_PRUNE_RETENTION_DAYS, **fields,
    }


def rollup(**overrides) -> dict:
    return {
        "schema_version": 1, "event": LOGIN_AUDIT_ROLLUP_EVENT, "rollup": True,
        "compacted_count": 2, "compaction_runs": 2,
        "oldest_pruned_at": aged_iso(400), "newest_pruned_at": aged_iso(380),
        "last_compacted_at": aged_iso(15), **overrides,
    }
