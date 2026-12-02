# replay-input: tests/loop_login_fixtures.py
"""Acceptance probe: compaction leaves a durable merged rollup.

A durable login-scrub audit trail whose long-gone tombstones are compacted
keeps a durable rollup entry naming how many tombstones were compacted and
the prune-time span they covered, so an operator reconciling the compacted
trail can tell a compacted tombstone from a record that was never written.
Later compactions merge into the same single rollup line so the trail stays
small, and a surviving repo with a live owner pid keeps its registration,
launcher, task XML, and state bytes untouched. Prints JSON with boolean
passed and nonempty observed. Exits 0 for both met and unmet outcomes so
the controller can replay the same probe on baseline and candidate source
trees.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from functools import partial
from pathlib import Path
from runpy import run_path

observed: dict[str, object] = {"family": "loop-login-rollup"}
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
    from blackhole_agent.loop_login_rollup import (
        LOGIN_AUDIT_ROLLUP_EVENT,
        is_login_audit_rollup,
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
    from blackhole_agent.unbound import (
        continuous_loop_state_path,
        pid_is_running,
        save_continuous_loop_state,
    )

    fixture_path = Path(unbound.__file__).resolve().parents[2] / "tests/loop_login_fixtures.py"
    fixtures = run_path(str(fixture_path))
    seed = partial(fixtures["seed_orphaned_loop"], loop_id="acceptance-login-rollup",
                   current_mission_id="unfinished-mission", last_error="retained diagnostic")
    tombstone = fixtures["tombstone"]
except Exception as error:  # pragma: no cover - baseline missing login rollup
    observed["error"] = type(error).__name__
    observed["detail"] = str(error)
    print(json.dumps({"passed": False, "observed": observed}, sort_keys=True))
    raise SystemExit(0)


try:
    dead_pid = fixtures["fresh_dead_pid"](1_000_281)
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

    rollup_ok = False
    merge_ok = False
    live_ok = False

    with tempfile.TemporaryDirectory(prefix="accept-login-rollup-", ignore_cleanup_errors=True) as tmp:
        pair = fixtures["ScheduledLoginPair"](Path(tmp), seed, dead_pid)
        orphan, surviving = pair.orphan, pair.survivor
        scheduler, state_path = pair.scheduler, pair.state_path
        surviving_launcher = login_startup_launcher_path(surviving)
        surviving_xml = login_startup_task_xml_path(surviving)
        surviving_registration = load_login_startup_registration(surviving)
        orphan_audit_root = login_startup_registration_path(orphan).parent
        surviving_audit_root = login_startup_registration_path(surviving).parent

        audit_path = login_audit_log_path(orphan_audit_root)
        audit_path.write_text(
            json.dumps(tombstone("ancient-a", repo_path=str(orphan), pruned_days=DEFAULT_COMPACT_RETENTION_DAYS + 40), sort_keys=True)
            + "\n"
            + json.dumps(tombstone("ancient-b", repo_path=str(orphan), pruned_days=DEFAULT_COMPACT_RETENTION_DAYS + 10), sort_keys=True)
            + "\n"
            + json.dumps(tombstone("recent-task", repo_path=str(orphan), pruned_days=90), sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        login_startup_registration_path(orphan).unlink()

        before = state_path.read_bytes()
        starts_at_sweep = len(starts)
        swept = sweep_login_tasks_missing_registration(scheduler=scheduler)
        trail = read_login_scrub_audit(orphan_audit_root)
        entries = trail.get("entries") or []
        names = [str(entry.get("task_name") or "") for entry in entries]
        rollups = [entry for entry in entries if is_login_audit_rollup(entry)]
        rollup = rollups[0] if rollups else {}

        with audit_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    tombstone("ancient-c", repo_path=str(orphan), pruned_days=DEFAULT_COMPACT_RETENTION_DAYS + 5),
                    sort_keys=True,
                )
                + "\n"
            )
        second = compact_login_audit_tombstones(orphan_audit_root)
        merged_trail = read_login_scrub_audit(orphan_audit_root)
        merged_entries = merged_trail.get("entries") or []
        merged_rollups = [entry for entry in merged_entries if is_login_audit_rollup(entry)]
        merged = merged_rollups[0] if merged_rollups else {}
        result = dispatch_login_startup(surviving, controller_starter=starter)

        rollup_ok = (
            swept.get("action") == "sweep"
            and swept.get("swept") == [LOGIN_TASK_NAME]
            and swept.get("audit_recorded") == 1
            and audit_path.is_file()
            and trail.get("tombstone_count") == 1
            and len(rollups) == 1
            and rollup.get("event") == LOGIN_AUDIT_ROLLUP_EVENT
            and rollup.get("compacted_count") == 2
            and rollup.get("compaction_runs") == 1
            and bool(rollup.get("oldest_pruned_at"))
            and rollup.get("oldest_pruned_at") < str(rollup.get("newest_pruned_at") or "")
            and bool(rollup.get("last_compacted_at"))
            and "ancient-a" not in names
            and "ancient-b" not in names
            and "recent-task" in names
            and LOGIN_TASK_NAME in names
            and len(starts) == starts_at_sweep
        )
        merge_ok = (
            second.get("compacted") is True
            and second.get("compacted_count") == 1
            and len(merged_rollups) == 1
            and merged.get("compacted_count") == 3
            and merged.get("compaction_runs") == 2
            and merged.get("oldest_pruned_at") == rollup.get("oldest_pruned_at")
            and merged.get("newest_pruned_at") > str(rollup.get("newest_pruned_at") or "")
            and merged_trail.get("tombstone_count") == 1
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
            "compaction_leaves_durable_rollup": rollup_ok,
            "later_compactions_merge_one_rollup_line": merge_ok,
            "live_owner_not_disturbed": live_ok,
            "controller_starts": len(starts),
            "sentinel": "BH-LOOP-LOGIN-ROLLUP-OK" if rollup_ok and merge_ok and live_ok else "",
            "error": "",
        }
    )
    passed = bool(rollup_ok and merge_ok and live_ok)
except Exception as error:  # pragma: no cover - fixture or helper failure
    observed["error"] = type(error).__name__
    observed["detail"] = str(error)
    passed = False

print(json.dumps({"passed": passed, "observed": observed}, sort_keys=True))
sys.exit(0)
