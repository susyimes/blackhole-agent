# replay-input: tests/acceptance/test_schedule_outcome_recovery.py
"""A replacement scheduler settles validated results left behind during a SQLite fault."""

import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from blackhole_agent import capability_service as service
from blackhole_agent.invocation_admission import ADMISSION
from blackhole_agent.invocation_schedules import SchedulePlane

SOURCE = Path(service.__file__).resolve().parents[1]
FIXTURE = runpy.run_path(str(SOURCE.parent / "tests/acceptance/test_schedule_outcome_recovery.py"))


def fire(plane, now):
    started = plane.dispatch_due(now=now)
    limit = time.monotonic() + 10
    while ADMISSION.snapshot(plane.root)["inflight"]:
        if time.monotonic() >= limit:
            raise TimeoutError("scheduled tools did not return")
        time.sleep(0.02)
    return started


def block_results(database, *, allow_sibling=False):
    condition = " AND json_extract(OLD.input_json, '$.label') != 'sibling'" if allow_sibling else ""
    database.execute("DROP TRIGGER IF EXISTS unavailable")
    database.execute("CREATE TRIGGER unavailable BEFORE UPDATE ON schedules "
                     f"WHEN NEW.last_status = 'completed'{condition} "
                     "BEGIN SELECT RAISE(ABORT, 'result writes temporarily unavailable'); END")


def crash(root, due):
    def invoke(*args, **kwargs):
        if args[2]["label"] == "uncertain":
            with patch.object(service, "record_invocation", side_effect=lambda *a, **kw: os._exit(74)):
                return service.invoke_capability(*args, **kwargs)
        return service.invoke_capability(*args, **kwargs)

    plane = SchedulePlane(root, enabled=True, durable_invoke=invoke)
    while fire(plane, due):
        pass
    with closing(sqlite3.connect(plane.db_path)) as database:
        block_results(database, allow_sibling=True)
    plane.dispatch_due(now=due + 1)


def observe(root, evidence):
    FIXTURE["install"](root)
    plane = SchedulePlane(root, enabled=True, durable_invoke=service.invoke_capability)
    effects = root / ".blackhole-agent/invocation-artifacts"

    def markers():
        return {p.parent.name: p.read_text() for p in effects.glob("*/effect.txt")}

    try:
        ids = {label: plane.create(FIXTURE["CAPABILITY"], {"label": label}, 60)["schedule_id"]
               for label in ("recover", "cancel", "sibling", "uncertain")}
        ident = ids["recover"]
        due = time.time() + 1
        with closing(sqlite3.connect(plane.db_path)) as database:
            database.execute("UPDATE schedules SET next_fire_at = ? WHERE schedule_id = ?", (due + 1, ids["uncertain"]))
            block_results(database)
            database.commit()
            child = subprocess.run([sys.executable, __file__, str(root), str(due)], capture_output=True, timeout=30,
                                   env=dict(os.environ, PYTHONPATH=str(SOURCE)))
            if child.returncode != 74:
                raise RuntimeError(f"scheduler exit {child.returncode}: {child.stderr[-500:]!r}")
            before = plane.get(ident)
            evidence["blocked"] = {row["input"]["label"]: row["last_status"] for row in plane.list_schedules()}
            seen = markers()
            deleted = plane.delete(ids["cancel"])
            evidence["takeover_starts"] = fire(plane, due + 2)
            evidence["waiting"] = plane.get(ident)["last_status"]
            database.execute("DROP TRIGGER unavailable")
        evidence["early_starts"] = fire(plane, due + 59)
        recovered = plane.get(ident)
        evidence["next_starts"] = fire(plane, due + 60) + fire(plane, due + 60)
        evidence.update(
            first_effects=sorted(seen.values()), final_effects=sorted(markers().values()),
            recovered=[recovered["last_status"], recovered["run_count"], recovered["last_output"]],
            original_id=seen.get(recovered["last_invocation_id"]) == "recover",
            deadline_preserved=recovered["next_fire_at"] == before["next_fire_at"],
            final_runs=plane.get(ident)["run_count"],
            uncertain=plane.get(ids["uncertain"])["last_status"],
            cancelled=deleted["cancelled"] and ids["cancel"] not in {row["schedule_id"] for row in plane.list_schedules()},
        )
        return evidence == dict(
            blocked=dict(recover="running", cancel="running", sibling="completed", uncertain="running"),
            first_effects=sorted(ids), final_effects=["cancel", "recover", "recover", "sibling", "sibling", "uncertain"],
            recovered=["completed", 1, {"invoice": 42}], original_id=True, deadline_preserved=True,
            takeover_starts=0, waiting="running", early_starts=0, next_starts=2, final_runs=2, cancelled=True,
            uncertain="interrupted",
        )
    finally:
        plane.stop()


if __name__ == "__main__":
    if len(sys.argv) == 3:
        crash(Path(sys.argv[1]), float(sys.argv[2]))
    else:
        observed = {}
        try:
            with tempfile.TemporaryDirectory(prefix="schedule-storage-") as directory:
                passed = observe(Path(directory), observed)
        except Exception as error:
            passed = False
            observed["error"] = f"{type(error).__name__}: {error}"
        print(json.dumps({"passed": passed, "observed": observed}))
