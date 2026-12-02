# replay-input: tests/loop_login_fixtures.py
"""Acceptance probe: long-gone login-audit tombstones are compacted.

A durable login-scrub audit trail that holds a tombstone whose named
record is long gone — the tombstone's prune time is older than the compact
retention window — has that tombstone compacted so the trail stays small,
while recent tombstones stay so the trail remains reconcilable. Compaction
runs automatically on every recorded scrub, is idempotent, and a surviving
repo with a live owner pid keeps its registration, launcher, task XML, and
state bytes untouched. Prints JSON with boolean passed and nonempty
observed. Exits 0 for both met and unmet outcomes so the controller can
replay the same probe on baseline and candidate source trees.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from functools import partial
from pathlib import Path
from runpy import run_path

observed: dict[str, object] = {"family": "loop-login-compact"}
passed = False

try:
    from blackhole_agent import unbound
    from blackhole_agent.loop_login_audit import (
        login_audit_log_path,
        read_login_scrub_audit,
    )
    from blackhole_agent.loop_login_compact import (
        DEFAULT_COMPACT_RETENTION_DAYS,
        compact_login_audit_tombstones,
    )
    from blackhole_agent.loop_login_sweep import sweep_login_tasks_missing_registration
    from blackhole_agent.loop_login_task import (
        LOGIN_TASK_NAME,
        dispatch_login_startup,
        load_login_startup_registration,
        login_startup_launcher_path,
        login_startup_registration_path,
        login_startup_task_xml_path,
    )
    from blackhole_agent.loop_login_tombstone import (
        is_login_audit_tombstone,
    )
    from blackhole_agent.unbound import (
        continuous_loop_state_path,
        pid_is_running,
        save_continuous_loop_state,
    )

    fixture_path = Path(unbound.__file__).resolve().parents[2] / "tests/loop_login_fixtures.py"
    fixtures = run_path(str(fixture_path))
    seed = partial(fixtures["seed_orphaned_loop"], loop_id="acceptance-login-compact",
                   current_mission_id="unfinished-mission", last_error="retained diagnostic")
    tombstone = fixtures["tombstone"]
except Exception as error:  # pragma: no cover - baseline missing login compact
    observed["error"] = type(error).__name__
    observed["detail"] = str(error)
    print(json.dumps({"passed": False, "observed": observed}, sort_keys=True))
    raise SystemExit(0)


try:
    dead_pid = fixtures["fresh_dead_pid"](1_000_261)
    live_pid = os.getpid()
    starts: list[int] = []

    def starter(repo: Path, output_dir=None, payload=None):
        pid = os.getpid()
        starts.append(pid)
        save_continuous_loop_state(
            continuous_loop_state_path(repo),
            {**(payload or {}), "status": "running_mission", "pid": pid, "stop_reason": ""},
        )
        return {"started": True, "pid": pid}

    compact_ok = False
    compact_durable = False
    live_ok = False

    with tempfile.TemporaryDirectory(prefix="accept-login-compact-", ignore_cleanup_errors=True) as tmp:
        pair = fixtures["ScheduledLoginPair"](Path(tmp), seed, dead_pid)
        orphan, surviving = pair.orphan, pair.survivor
        scheduler, state_path = pair.scheduler, pair.state_path
        surviving_launcher = login_startup_launcher_path(surviving)
        surviving_xml = login_startup_task_xml_path(surviving)
        surviving_registration = load_login_startup_registration(surviving)
        orphan_audit_root = login_startup_registration_path(orphan).parent
        surviving_audit_root = login_startup_registration_path(surviving).parent

        ancient = tombstone(
            "ancient-task", repo_path=str(orphan), pruned_days=DEFAULT_COMPACT_RETENTION_DAYS + 30
        )
        recent = tombstone("recent-task", repo_path=str(orphan), pruned_days=100)
        audit_path = login_audit_log_path(orphan_audit_root)
        audit_path.write_text(
            json.dumps(ancient, sort_keys=True) + "\n" + json.dumps(recent, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        login_startup_registration_path(orphan).unlink()

        before = state_path.read_bytes()
        starts_at_sweep = len(starts)
        swept = sweep_login_tasks_missing_registration(scheduler=scheduler)
        trail = read_login_scrub_audit(orphan_audit_root)
        entries = trail.get("entries") or []
        names = [str(entry.get("task_name") or "") for entry in entries]
        tombstones = [entry for entry in entries if is_login_audit_tombstone(entry)]

        raw_before = audit_path.read_bytes()
        again = compact_login_audit_tombstones(orphan_audit_root)
        result = dispatch_login_startup(surviving, controller_starter=starter)

        compact_ok = (
            swept.get("action") == "sweep"
            and swept.get("swept") == [LOGIN_TASK_NAME]
            and swept.get("audit_recorded") == 1
            and audit_path.is_file()
            and trail.get("tombstone_count") == 1
            and len(tombstones) == 1
            and tombstones[0].get("task_name") == "recent-task"
            and "ancient-task" not in names
            and LOGIN_TASK_NAME in names
            and trail.get("entry_count") == 3
            and len(starts) == starts_at_sweep
        )
        compact_durable = (
            again.get("compacted") is False
            and again.get("compacted_count") == 0
            and again.get("reason") == "nothing_compactable"
            and audit_path.read_bytes() == raw_before
            and read_login_scrub_audit(orphan_audit_root).get("tombstone_count") == 1
        )
        live_ok = (
            LOGIN_TASK_NAME in (swept.get("kept") or [])
            and surviving_registration is not None
            and load_login_startup_registration(surviving) == surviving_registration
            and surviving_launcher.is_file()
            and surviving_xml.is_file()
            and not login_audit_log_path(surviving_audit_root).exists()
            and result.get("started") is False
            and result.get("restore_reason") == "live_owner"
            and result.get("scheduled") is True
            and state_path.read_bytes() == before
            and pid_is_running(live_pid)
        )

    observed.update(
        {
            "dead_pid": dead_pid,
            "live_pid": live_pid,
            "long_gone_tombstone_compacted_on_sweep": compact_ok,
            "compact_is_idempotent": compact_durable,
            "live_owner_not_disturbed": live_ok,
            "controller_starts": len(starts),
            "sentinel": "BH-LOOP-LOGIN-COMPACT-OK" if compact_ok and compact_durable and live_ok else "",
            "error": "",
        }
    )
    passed = bool(compact_ok and compact_durable and live_ok)
except Exception as error:  # pragma: no cover - fixture or helper failure
    observed["error"] = type(error).__name__
    observed["detail"] = str(error)
    passed = False

print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))
sys.exit(0)
