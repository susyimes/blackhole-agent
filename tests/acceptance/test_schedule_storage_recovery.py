# replay-input: tests/acceptance/test_schedule_outcome_recovery.py
"""A live schedule owner settles a blocked SQLite write without replaying the tool."""

import json
import runpy
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from blackhole_agent import capability_service as service
from blackhole_agent.invocation_admission import ADMISSION
from blackhole_agent.invocation_schedules import SchedulePlane


def observe(root, evidence):
    fixture = Path(service.__file__).parents[2] / "tests/acceptance/test_schedule_outcome_recovery.py"
    tool = runpy.run_path(str(fixture))
    tool["install"](root)
    plane = SchedulePlane(root, enabled=True, durable_invoke=service.invoke_capability)
    effects = root / ".blackhole-agent/invocation-artifacts"

    def markers():
        return {p.parent.name: p.read_text() for p in effects.glob("*/effect.txt")}

    def fire(now):
        started = plane.dispatch_due(now=now)
        limit = time.monotonic() + 10
        while ADMISSION.snapshot(root)["inflight"] and time.monotonic() < limit:
            time.sleep(0.02)
        return started

    try:
        ids = {label: plane.create(tool["CAPABILITY"], {"label": label}, 60)["schedule_id"]
               for label in ("recover", "cancel", "sibling")}
        ident = ids["recover"]
        due = time.time() + 1
        with closing(sqlite3.connect(plane.db_path)) as database:
            database.execute(
                "CREATE TRIGGER unavailable BEFORE UPDATE ON schedules "
                "WHEN NEW.last_status = 'completed' AND json_extract(OLD.input_json, '$.label') != 'sibling' "
                "BEGIN SELECT RAISE(ABORT, 'result writes temporarily unavailable'); END"
            )
            for _ in ids:
                fire(due)
            before = plane.get(ident)
            evidence["blocked"] = {row["input"]["label"]: row["last_status"] for row in plane.list_schedules()}
            seen = markers()
            deleted = plane.delete(ids["cancel"])
            database.execute("DROP TRIGGER unavailable")
        evidence["early_starts"] = fire(due + 59)
        recovered = plane.get(ident)
        evidence["next_starts"] = fire(due + 60) + fire(due + 60)
        evidence.update(
            first_effects=sorted(seen.values()), final_effects=sorted(markers().values()),
            recovered=[recovered["last_status"], recovered["run_count"], recovered["last_output"]],
            original_id=seen.get(recovered["last_invocation_id"]) == "recover",
            deadline_preserved=recovered["next_fire_at"] == before["next_fire_at"],
            final_runs=plane.get(ident)["run_count"],
            cancelled=deleted["cancelled"] and {row["schedule_id"] for row in plane.list_schedules()}
            == {ids["recover"], ids["sibling"]},
        )
        return evidence == dict(
            blocked=dict(recover="running", cancel="running", sibling="completed"),
            first_effects=sorted(ids), final_effects=["cancel", "recover", "recover", "sibling", "sibling"],
            recovered=["completed", 1, {"invoice": 42}], original_id=True, deadline_preserved=True,
            early_starts=0, next_starts=2, final_runs=2, cancelled=True,
        )
    finally:
        plane.stop()


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="schedule-storage-") as directory:
            passed = observe(Path(directory), observed)
    except Exception as error:
        passed = False
        observed["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps({"passed": passed, "observed": observed}))
