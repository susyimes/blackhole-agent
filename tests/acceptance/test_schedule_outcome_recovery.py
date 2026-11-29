"""Recover a real invocation when the scheduler owner exits at the invocation return boundary."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from blackhole_agent import capability_service as service
from blackhole_agent.invocation_schedules import SchedulePlane

CAPABILITY = "capability.absorbed-schedule-effect"
TOOL = """import json, os, sys
from pathlib import Path
label = json.load(sys.stdin)['label']
Path(os.environ['BLACKHOLE_EFFECT_DIR'], 'effect.txt').write_text(label)
print(json.dumps({'invoice': 42}))
"""


def install(root):
    tool = root / "capabilities" / "absorbed" / "schedule-effect"
    tool.mkdir(parents=True)
    (tool / "tool.py").write_text(TOOL, encoding="utf-8")
    (tool / "absorption.json").write_text(json.dumps({
        "schema_version": 1, "slug": tool.name, "name": tool.name, "command": ["python", "tool.py"],
        "requires": ["label"], "provides": ["invoice"],
        "cases": [{"input": {"label": label}, "expect": {"invoice": 42}} for label in ("a", "b")],
    }), encoding="utf-8")
    (root / "capabilities" / "ledger.json").write_text(json.dumps({
        "schema_version": 1, "capabilities": {CAPABILITY: {"id": CAPABILITY, "last_proof_exit_code": 0}},
    }), encoding="utf-8")


def crash_owner(root, boundary, due):
    invoke_capability = service.invoke_capability
    record_invocation = service.record_invocation

    def invoke(*args, **kwargs):
        reply = invoke_capability(*args, **kwargs)
        print(json.dumps(reply), flush=True)
        os._exit(71)

    def exit_after_effect(*args, **kwargs):
        record_invocation(*args, **kwargs)
        os._exit(72)

    service.invoke_capability = invoke
    if boundary == "uncertain":
        service.record_invocation = exit_after_effect
    SchedulePlane.start = lambda self: None
    with service.build_server(root, port=0, schedule_enabled=True) as server:
        server.schedule_plane.dispatch_due(now=due)


def observe(root, boundary, evidence):
    install(root)
    successor = SchedulePlane(root, enabled=True, invoke=service.invoke_capability)
    ident = successor.create(CAPABILITY, {"label": boundary}, 60)["schedule_id"]
    due = time.time() + 1
    effects = root / ".blackhole-agent" / "invocation-artifacts"
    source = str(Path(service.__file__).resolve().parents[1])
    child = subprocess.run([sys.executable, __file__, str(root), boundary, str(due)], timeout=25,
                           env=dict(os.environ, PYTHONPATH=source), capture_output=True, text=True)
    if child.returncode != (71 if boundary == "recorded" else 72):
        raise RuntimeError(f"owner exited {child.returncode}: {child.stderr[-600:]}")
    original_id = json.loads(child.stdout)["invocation_id"] if boundary == "recorded" else None
    before = successor.get(ident)
    try:
        early = successor.dispatch_due(now=due + 1)
        recovered = successor.get(ident)
        markers = list(effects.glob("*/effect.txt"))
        evidence.update(status=recovered["last_status"], runs=recovered["run_count"], early_starts=early,
                        output=recovered["last_output"], error=recovered["last_error"], markers=len(markers),
                        original_id=original_id is not None and recovered["last_invocation_id"] == original_id,
                        deadline_preserved=recovered["next_fire_at"] == before["next_fire_at"])
        later = successor.dispatch_due(now=due + 60)
        deadline = time.monotonic() + 10
        while later and successor.get(ident)["run_count"] <= recovered["run_count"] and time.monotonic() < deadline:
            time.sleep(0.05)
        latest = successor.get(ident)
        final_markers = list(effects.glob("*/effect.txt"))
        evidence.update(later_starts=later, final_runs=latest["run_count"], final_markers=len(final_markers))
        if not (early == 0 and len(markers) == 1 and markers[0].read_text() == boundary
                and evidence["deadline_preserved"]):
            return False
        if boundary == "uncertain":
            return (recovered["last_status"] == "interrupted" and recovered["run_count"] == later == 0
                    and "schedule_outcome_unknown" in recovered["last_error"] and len(final_markers) == 1)
        return (recovered["last_status"] == "completed" and recovered["run_count"] == 1
                and recovered["last_output"] == {"invoice": 42} and evidence["original_id"]
                and later == 1 and latest["run_count"] == len(final_markers) == 2
                and markers[0].parent.name == original_id != latest["last_invocation_id"])
    finally:
        successor.stop()


if __name__ == "__main__":
    if len(sys.argv) == 4:
        crash_owner(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))
    else:
        observed = {}
        try:
            with tempfile.TemporaryDirectory(prefix="blackhole-schedule-outcome-") as directory:
                passed = all([observe(Path(directory) / boundary, boundary, observed.setdefault(boundary, {}))
                              for boundary in ("recorded", "uncertain")])
        except Exception as error:
            passed = False
            observed["error"] = f"{type(error).__name__}: {error}"
        print(json.dumps({"passed": passed, "observed": observed}))
