import json
from functools import partial
from pathlib import Path

from typer.testing import CliRunner

from blackhole_agent import unbound
from blackhole_agent.loop_login_audit import (
    login_audit_log_path,
    read_login_scrub_audit,
)
from blackhole_agent.loop_login_compact import (
    LOOP_LOGIN_COMPACT_GOAL,
    LOOP_LOGIN_COMPACT_ID,
)
from blackhole_agent.loop_login_prune import (
    DEFAULT_PRUNE_RETENTION_DAYS,
    prune_login_scrub_audit,
)
from blackhole_agent.loop_login_tombstone import (
    LOGIN_AUDIT_TOMBSTONE_EVENT,
    LOOP_LOGIN_TOMBSTONE_DONE_WHEN,
    LOOP_LOGIN_TOMBSTONE_GOAL,
    LOOP_LOGIN_TOMBSTONE_ID,
    builtin_loop_login_tombstone_proof,
    is_login_audit_tombstone,
    login_audit_tombstone_for,
)
from blackhole_agent.loop_login_task import (
    LOGIN_TASK_NAME,
)
from blackhole_agent.loop_login_sweep import sweep_login_tasks_missing_registration
from blackhole_agent.mission_selection import assess_mission_selection
from tests.loop_login_fixtures import ScheduledLoginPair, aged_iso, seed_orphaned_loop


seed_orphaned = partial(seed_orphaned_loop, loop_id="login-tombstone-test")


def fresh_dead_pid(start: int = 1_000_233) -> int:
    pid = start
    while unbound.pid_is_running(pid):
        pid += 2
    return pid


def test_builtin_proof_leaves_tombstones_without_disturbing_live_owner():
    report = builtin_loop_login_tombstone_proof()
    assert report["ok"] is True
    assert report["action"] == "loop_login_tombstone"
    assert report["used_skill_route_discovery"] is False
    assert report["passed_count"] == report["check_count"]
    assert report["checks"]["pruned_record_leaves_durable_tombstone"]
    assert report["checks"]["tombstone_names_what_aged_out"]
    assert report["checks"]["tombstone_is_never_pruned"]
    assert report["checks"]["standalone_prune_writes_tombstone"]
    assert report["checks"]["live_owner_not_disturbed"]
    assert report["checks"]["catalog_names_login_compact"]


def test_selection_accepts_login_tombstone_and_next_family(tmp_path: Path):
    gate = assess_mission_selection(
        tmp_path,
        LOOP_LOGIN_TOMBSTONE_GOAL,
        LOOP_LOGIN_TOMBSTONE_DONE_WHEN,
        history=[],
    )
    assert gate.accepted is True
    assert LOOP_LOGIN_TOMBSTONE_ID not in gate.capability_family
    nxt = assess_mission_selection(
        tmp_path,
        LOOP_LOGIN_COMPACT_GOAL,
        "A durable login-scrub audit trail's tombstones are compacted.",
        history=[],
    )
    assert nxt.accepted is True
    assert LOOP_LOGIN_COMPACT_ID not in nxt.capability_family


def test_tombstone_names_what_aged_out(tmp_path: Path):
    scrubbed_at = aged_iso(DEFAULT_PRUNE_RETENTION_DAYS + 30)
    stale = {
        "event": "login_task_artifacts_scrubbed",
        "task_name": "aged-task",
        "repo_path": str(tmp_path / "repo"),
        "reason": "registration_gone",
        "scrubbed_paths": ["a", "b"],
        "scrubbed_at": scrubbed_at,
    }
    path = login_audit_log_path(tmp_path)
    path.write_text(json.dumps(stale, sort_keys=True) + "\n", encoding="utf-8")

    report = prune_login_scrub_audit(tmp_path)
    assert report["pruned"] is True
    assert report["pruned_count"] == 1
    assert report["tombstones_written"] == 1

    trail = read_login_scrub_audit(tmp_path)
    assert trail["entry_count"] == 1
    assert trail["tombstone_count"] == 1
    tombstone = trail["entries"][0]
    assert tombstone["event"] == LOGIN_AUDIT_TOMBSTONE_EVENT
    assert tombstone["tombstone"] is True
    assert tombstone["task_name"] == "aged-task"
    assert tombstone["repo_path"] == str(tmp_path / "repo")
    assert tombstone["reason"] == "registration_gone"
    assert tombstone["aged_out_scrubbed_at"] == scrubbed_at
    assert tombstone["retention_days"] == DEFAULT_PRUNE_RETENTION_DAYS
    assert tombstone["pruned_at"]


def test_tombstone_is_never_pruned_again(tmp_path: Path):
    tombstone = login_audit_tombstone_for(
        {
            "task_name": "old-task",
            "repo_path": str(tmp_path / "repo"),
            "scrubbed_at": aged_iso(DEFAULT_PRUNE_RETENTION_DAYS + 365),
        },
        pruned_at=aged_iso(200),
        retention_days=DEFAULT_PRUNE_RETENTION_DAYS,
    )
    path = login_audit_log_path(tmp_path)
    path.write_text(json.dumps(tombstone, sort_keys=True) + "\n", encoding="utf-8")

    before = path.read_bytes()
    report = prune_login_scrub_audit(tmp_path)
    assert report["pruned"] is False
    assert report["reason"] == "nothing_stale"
    assert report["pruned_count"] == 0
    assert report["tombstone_count"] == 1
    assert path.read_bytes() == before
    trail = read_login_scrub_audit(tmp_path)
    assert trail["tombstone_count"] == 1
    assert trail["entries"][0]["task_name"] == "old-task"


def test_sweep_prune_leaves_tombstone_and_keeps_live_owner(tmp_path: Path):
    pair = ScheduledLoginPair(tmp_path, seed_orphaned, fresh_dead_pid())
    orphan_audit_root = pair.orphan_registration.parent
    stale = {
        "event": "login_task_artifacts_scrubbed",
        "task_name": "stale-task",
        "repo_path": str(pair.orphan),
        "scrubbed_at": aged_iso(DEFAULT_PRUNE_RETENTION_DAYS + 90),
    }
    login_audit_log_path(orphan_audit_root).write_text(
        json.dumps(stale, sort_keys=True) + "\n", encoding="utf-8"
    )
    pair.orphan_registration.unlink()

    swept = sweep_login_tasks_missing_registration(scheduler=pair.scheduler)
    assert swept["swept"] == [LOGIN_TASK_NAME]
    assert swept["audit_recorded"] == 1
    trail = read_login_scrub_audit(orphan_audit_root)
    assert trail["entry_count"] == 2
    assert trail["tombstone_count"] == 1
    tombstones = [entry for entry in trail["entries"] if is_login_audit_tombstone(entry)]
    assert tombstones[0]["task_name"] == "stale-task"
    assert tombstones[0]["repo_path"] == str(pair.orphan)
    scrub_entries = [entry for entry in trail["entries"] if not is_login_audit_tombstone(entry)]
    assert scrub_entries[0]["task_name"] == LOGIN_TASK_NAME

    pair.assert_live_owner_kept()


def test_cli_login_prune_reports_tombstones(tmp_path: Path):
    stale = {
        "event": "login_task_artifacts_scrubbed",
        "task_name": "stale-task",
        "scrubbed_at": aged_iso(DEFAULT_PRUNE_RETENTION_DAYS + 5),
    }
    login_audit_log_path(tmp_path).write_text(
        json.dumps(stale, sort_keys=True) + "\n", encoding="utf-8"
    )
    result = CliRunner().invoke(
        unbound.app,
        ["loop-login-prune", "--repo-path", str(tmp_path), "--output-dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["pruned"] is True
    assert payload["pruned_count"] == 1
    assert payload["tombstones_written"] == 1
    trail = read_login_scrub_audit(tmp_path)
    assert trail["tombstone_count"] == 1
    assert trail["entries"][0]["task_name"] == "stale-task"
    assert trail["entries"][0]["event"] == LOGIN_AUDIT_TOMBSTONE_EVENT
