"""Shared scheduler and on-disk mission fixtures for login recovery tests."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from unittest.mock import Mock

from blackhole_agent import unbound
from blackhole_agent.loop_login_audit import login_audit_log_path
from blackhole_agent.loop_login_prune import DEFAULT_PRUNE_RETENTION_DAYS
from blackhole_agent.loop_login_rollup import LOGIN_AUDIT_ROLLUP_EVENT
from blackhole_agent.loop_login_task import (
    dispatch_login_startup,
    load_login_startup_registration,
    login_startup_launcher_path,
    login_startup_registration_path,
    login_startup_task_xml_path,
    register_loop_restore_at_login,
)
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


class ScheduledLoginPair:
    """A registered orphan to sweep alongside a controller that still owns its loop."""

    def __init__(self, root: Path, seed: Callable[..., Path], dead_pid: int):
        self.orphan, self.survivor = root / "orphan-repo", root / "surviving-repo"
        self.orphan.mkdir()
        self.survivor.mkdir()
        seed(self.orphan, pid=dead_pid)
        self.state_path = seed(self.survivor, pid=os.getpid(), status="running_mission")
        unbound.continuous_loop_lock_path(self.survivor).write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.scheduler = RecordingScheduler()
        for repo in (self.orphan, self.survivor):
            register_loop_restore_at_login(repo, scheduler=self.scheduler)
        self.orphan_registration = login_startup_registration_path(self.orphan)
        self.original_state = self.state_path.read_bytes()

    def assert_live_owner_kept(self) -> None:
        starter = Mock()
        result = dispatch_login_startup(self.survivor, controller_starter=starter)
        assert result["started"] is False and result["restore_reason"] == "live_owner"
        starter.assert_not_called()
        assert login_startup_launcher_path(self.survivor).is_file()
        assert login_startup_task_xml_path(self.survivor).is_file()
        assert load_login_startup_registration(self.survivor) is not None
        assert not login_audit_log_path(login_startup_registration_path(self.survivor).parent).exists()
        assert self.state_path.read_bytes() == self.original_state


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
