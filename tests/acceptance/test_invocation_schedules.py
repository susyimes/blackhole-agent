# replay-input: capabilities/absorbed/text-reverser
# replay-input: tests/acceptance/test_schedule_ownership.py
"""Lose a schedule creation response and retry through live service replicas."""

import json
import runpy
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from blackhole_agent import capability_service as service

KEY = {"Idempotency-Key": "daily-report"}
TOOL = "capability.absorbed-text-reverser"
PAYLOAD = {"capability_id": TOOL, "input": {"raw_text": "night train"}, "every_seconds": 86400}
EXPECTED = {"reversed_text": "niart thgin"}


fixture = Path(service.__file__).resolve().parents[2] / "tests/acceptance/test_schedule_ownership.py"
server = runpy.run_path(str(fixture))["live_service"]


def call(port, method="GET", suffix="", payload=None, headers=None):
    return service._http_request_ex(method, f"http://127.0.0.1:{port}/schedules{suffix}",
                                    payload, headers=headers, timeout=10)


def completed(port):
    deadline = time.monotonic() + 10
    while True:
        code, body, _ = call(port)
        rows = body["schedules"] if code == 200 else []
        if (rows and all(row["run_count"] for row in rows)) or time.monotonic() >= deadline:
            return rows
        time.sleep(0.05)


def retry(port, payload=PAYLOAD, headers=KEY):
    status, body, response_headers = call(port, "POST", payload=payload, headers=headers)
    return [status, body.get("schedule_id"), response_headers.get("idempotency-replayed")]


def observe(root, evidence):
    tool = Path("capabilities/absorbed/text-reverser")
    shutil.copytree(fixture.parents[2] / tool, root / tool)
    (root / "capabilities/ledger.json").write_text(json.dumps({
        "schema_version": 1, "capabilities": {TOOL: {"id": TOOL, "last_proof_exit_code": 0}},
    }), encoding="utf-8")
    with server(root, "--schedule") as primary, server(root, "--schedule") as replica:
        original, peer = primary["port"], replica["port"]
        with closing(HTTPConnection("127.0.0.1", original, timeout=10)) as disconnected:
            disconnected.request("POST", "/schedules", json.dumps(PAYLOAD), KEY)
        first = completed(peer)
        if len(first) != 1 or first[0]["last_output"] != EXPECTED:
            evidence["initial_jobs"] = first
            return False
        ident = first[0]["schedule_id"]
        evidence["original_id"] = ident
        with ThreadPoolExecutor(2) as clients:
            evidence["replica_retries"] = list(clients.map(retry, (original, peer)))
        rows = completed(peer)
        evidence["jobs_after_retries"] = [
            [r["schedule_id"], r["run_count"], r["last_invocation_id"], r["last_output"]] for r in rows
        ]
    with server(root, "--schedule") as second:
        restarted = second["port"]
        evidence["restart_retry"] = retry(restarted)
        evidence["conflict"] = retry(restarted, {**PAYLOAD, "every_seconds": 43200})[0]
        evidence["delete"] = call(restarted, "DELETE", "/" + ident)[0]
        evidence["cancelled_retry"] = retry(restarted)
        evidence["remaining_jobs"] = call(restarted)[1]["count"]
        if evidence["remaining_jobs"]:
            completed(restarted)
    expected_retry = [200, ident, "true"]
    return (evidence["replica_retries"] == [expected_retry, expected_retry]
            and evidence["jobs_after_retries"] == [[ident, 1, first[0]["last_invocation_id"], EXPECTED]]
            and bool(first[0]["last_invocation_id"]) and evidence["restart_retry"] == expected_retry
            and evidence["conflict"] == 409 and evidence["delete"] == 200
            and evidence["cancelled_retry"][:2] == [410, ident] and evidence["remaining_jobs"] == 0)


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="schedule-create-") as directory:
            passed = observe(Path(directory), observed)
    except Exception as error:
        passed = False
        observed["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps({"passed": passed, "observed": observed}))
