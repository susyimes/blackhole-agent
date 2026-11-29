# replay-input: capabilities/absorbed/text-reverser
"""Exercise interval execution, restart, deletion, direct invocation and opt-in over HTTP."""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

REVERSE_ID = "capability.absorbed-text-reverser"
PAYLOAD = {"capability_id": REVERSE_ID, "input": {"raw_text": "schedule-cadence-af3a83c6"}}
EXPECTED = {"reversed_text": PAYLOAD["input"]["raw_text"][::-1]}


@contextmanager
def server(root, source, *flags):
    env = dict(os.environ, PYTHONPATH=str(source), PYTHONUTF8="1")
    env.pop("BLACKHOLE_SCHEDULE", None)
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--port", "0",
               "--root", str(root), *flags]
    with subprocess.Popen(command, stdout=subprocess.PIPE, env=env) as process:
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            yield f"http://127.0.0.1:{json.loads(ready.get(timeout=20))['listening']}"
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def request(method, url, payload=None):
    from blackhole_agent.capability_service import _http_request

    return _http_request(method, url, payload, timeout=20)


def wait_completed(url, minimum_runs):
    deadline = time.monotonic() + 15
    while True:
        status, body = request("GET", url)
        if (status == 200 and body.get("last_status") == "completed" and body["run_count"] >= minimum_runs
                or time.monotonic() >= deadline):
            return status, body
        time.sleep(0.15)


def observe(root, observed):
    import blackhole_agent.capability_service as service

    source = Path(service.__file__).resolve().parents[1]
    tool = Path("capabilities/absorbed/text-reverser")
    shutil.copytree(source.parent / tool, root / tool)
    (root / "capabilities" / "ledger.json").write_text(json.dumps({
        "schema_version": 1, "capabilities": {REVERSE_ID: {"id": REVERSE_ID, "last_proof_exit_code": 0}},
    }), encoding="utf-8")
    checks = observed["checks"] = {}
    with server(root, source, "--schedule") as url:
        status, health = request("GET", url + "/health")
        checks["health"] = status == 200 and health.get("schedules") is True
        status, created = request("POST", url + "/schedules", {**PAYLOAD, "every_seconds": 8})
        observed["created"] = created
        checks["post"] = status == 201 and created.get("ok") is True and bool(created.get("schedule_id"))
        if not checks["post"]:
            return False
        ident = created["schedule_id"]
        path = f"/schedules/{ident}"
        status, completed = wait_completed(url + path, 1)
        observed["completed"] = completed
        first_runs = completed.get("run_count", 0)
        checks["completed"] = status == 200 and first_runs >= 1 and completed.get("last_output") == EXPECTED
        status, reply = request("POST", url + "/invoke", PAYLOAD)
        checks["invoke"] = status == 200 and reply.get("output") == EXPECTED

    with server(root, source, "--schedule") as url:
        status, saved = request("GET", url + path)
        still_there = status == 200 and saved.get("schedule_id") == ident and saved.get("last_output") == EXPECTED
        status, later = wait_completed(url + path, first_runs + 1)
        observed["later"] = later
        checks["restart"] = (still_there and status == 200 and later.get("run_count", 0) > first_runs
                             and later.get("last_output") == EXPECTED)
        status, deleted = request("DELETE", url + path)
        gone_status, gone = request("GET", url + path)
        checks["cancel"] = (status == 200 and deleted.get("cancelled") is True and gone_status == 404
                            and gone.get("error") == "schedule_unknown")

    with server(root, source) as url:
        health_status, health = request("GET", url + "/health")
        status, closed = request("POST", url + "/schedules", {**PAYLOAD, "every_seconds": 1})
        checks["closed"] = (health_status == 200 and health.get("schedules") is False and status == 400
                            and closed.get("error") == "schedules_disabled")
    return all(checks.values())


if __name__ == "__main__":
    observed = {"family": "invocation-schedules"}
    try:
        with tempfile.TemporaryDirectory(prefix="invocation-schedules-probe-") as temporary:
            passed = observe(Path(temporary), observed)
    except Exception as error:
        passed = False
        observed["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps({"passed": passed, "observed": observed}))
