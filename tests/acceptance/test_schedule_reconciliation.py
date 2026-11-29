# replay-input: tests/acceptance/test_schedule_outcome_recovery.py
"""Recover an uncertain schedule over HTTP after the tool owner actually exits."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from blackhole_agent import capability_service as service, invocation_schedules as schedules
from blackhole_agent.invocation_token_scopes import TokenScopeTable

SOURCE = Path(service.__file__).resolve().parents[1]
CRASH_FIXTURE = SOURCE.parent / "tests/acceptance/test_schedule_outcome_recovery.py"


def crash_owner(root, due):
    child = subprocess.run([sys.executable, str(CRASH_FIXTURE), str(root), "uncertain", str(due)],
                           env=dict(os.environ, PYTHONPATH=str(SOURCE)), capture_output=True, text=True, timeout=25)
    if child.returncode != 72:
        raise RuntimeError(f"owner exited {child.returncode}: {child.stderr[-500:]}")


def observe(root, evidence):
    fixture = runpy.run_path(str(CRASH_FIXTURE))
    fixture["install"](root)
    capability = fixture["CAPABILITY"]
    scopes = TokenScopeTable((("scoped", frozenset({capability})),))
    effects = root / ".blackhole-agent/invocation-artifacts"

    def request(server, path, body=None, bearer="operator"):
        return service._http_request("GET" if body is None else "POST", f"http://127.0.0.1:{server.server_port}{path}",
                                     body, timeout=5, headers={"Authorization": f"Bearer {bearer}"})

    with ExitStack() as stack:
        stack.enter_context(patch.object(schedules.SchedulePlane, "start", lambda self: None))
        peers = []
        for _ in range(2):
            server = stack.enter_context(service.build_server(root, token="operator", token_scopes=scopes,
                                                            schedule_enabled=True))
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03})
            thread.start()
            stack.callback(thread.join, 2)
            stack.callback(server.shutdown)
            peers.append(server)
        first, second = (server.schedule_plane for server in peers)
        status, created = request(peers[0], "/schedules", {
            "capability_id": capability, "input": {"label": "invoice"}, "every_seconds": 60,
        })
        if status != 201:
            raise RuntimeError(f"creation returned {status}: {created}")
        ident = created["schedule_id"]
        path = f"/schedules/{ident}"
        due = float(int(time.time()) + 1)
        crash_owner(root, due)
        paused = first.dispatch_due(now=due + 185) == 0
        _, interrupted = request(peers[1], path)
        body = {"interruption_id": interrupted.get("interruption_id") or "0" * 32}

        def acknowledge(server, bearer="operator"):
            return request(server, path + "/reconcile", body, bearer)

        with patch.object(schedules, "time", SimpleNamespace(time=lambda: due + 185)):
            denied, denial = acknowledge(peers[0], "scoped")
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(acknowledge, peers))
        statuses = sorted(status for status, _ in replies)
        evidence.update(paused=paused, interruption=interrupted["last_status"], scoped_http=denied,
                        operator_http=statuses, effects_after_ack=len(list(effects.glob("*/effect.txt"))))
        if not (paused and interrupted["last_status"] == "interrupted" and interrupted["run_count"] == 0
                and denied == 403 and denial.get("error") == "admin_required" and statuses == [200, 409]
                and evidence["effects_after_ack"] == 1):
            return False
        next_due = due + 240
        rearmed = dict(replies)[200]
        saved_due = datetime.fromisoformat(rearmed["next_fire_at"].replace("Z", "+00:00")).timestamp()
        early, dispatched = first.dispatch_due(now=next_due - 0.01), first.dispatch_due(now=next_due)
        wait = time.monotonic() + 10
        while first.get(ident)["run_count"] == 0 and time.monotonic() < wait:
            time.sleep(0.03)
        completed = first.get(ident)
        evidence.update(rearmed=rearmed["last_status"], deadline=saved_due - due, early=early, dispatched=dispatched,
                        runs=completed["run_count"], invoice=completed["last_output"],
                        effects_after_dispatch=len(list(effects.glob("*/effect.txt"))))
        if not (saved_due == next_due and rearmed["schedule_id"] == ident and rearmed["last_status"] == "reconciled"
                and rearmed["run_count"] == early == 0 and dispatched == completed["run_count"] == 1
                and completed["last_output"] == {"invoice": 42} and evidence["effects_after_dispatch"] == 2):
            return False
        first.stop()
        while first.health()["scheduler_role"] == "owner" and time.monotonic() < wait:
            time.sleep(0.03)
        crash_owner(root, next_due + 60)
        second.dispatch_due(now=next_due + 61)
        later = second.get(ident)
        stale, refused = acknowledge(peers[0])
        unchanged = second.get(ident) == later
        evidence.update(stale_http=stale, second_interruption_unchanged=unchanged)
        return (stale == 409 and refused["error"] == "schedule_interruption_changed" and unchanged
                and later["last_status"] == "interrupted" and later["interruption_id"] != body["interruption_id"]
                and all(later[key] == completed[key] for key in ("last_output", "last_invocation_id", "run_count"))
                and len(list(effects.glob("*/effect.txt"))) == 3)


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="blackhole-schedule-reconciliation-") as folder:
            passed = observe(Path(folder), observed)
    except Exception as exc:
        passed = False
        observed["error"] = f"{type(exc).__name__}: {exc}"
    print(json.dumps({"passed": passed, "observed": observed}))
