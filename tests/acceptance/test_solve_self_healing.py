"""Exercise supervised recovery across competing routes through the live goal APIs."""

import json
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

from blackhole_agent.capability_service import build_server, record_resource_quarantine

PREFIX = "capability.absorbed-"
DIRECT, BRIDGE, FINISH = "a-direct", "b-bridge", "c-finish"
TOOL = """import json, os, sys, time
from pathlib import Path

name, source, target, mode = sys.argv[1:]
state = json.load(sys.stdin)
effect = os.environ.get('BLACKHOLE_EFFECT_DIR')
if effect:
    Path(effect, 'called').write_text(name, encoding='utf-8')
if mode == 'broken':
    sys.exit(3)
if mode == 'hold' and state.get('hold'):
    deadline = time.monotonic() + 10
    while not Path('release').exists():
        if time.monotonic() >= deadline:
            sys.exit('probe did not release prefix')
        time.sleep(.02)
value = state[source]
print(json.dumps({target: value[::-1] if mode == 'reverse' else value}))
"""


def install(root, *, broken_direct):
    tools = [
        ("hold", "raw", "buffered", "hold"),
        (DIRECT, "buffered", "result", "broken" if broken_direct else "reverse"),
        (BRIDGE, "buffered", "intermediate", "copy"),
        (FINISH, "intermediate", "result", "reverse"),
        ("manual", "manual_entry", "result", "copy"),
        ("plain", "raw", "plain", "reverse"),
        ("permanent", "raw", "impossible", "broken"),
    ]
    ledger = {}
    for name, source, target, mode in tools:
        folder = root / "capabilities" / "absorbed" / name
        folder.mkdir(parents=True)
        (folder / "tool.py").write_text(TOOL, encoding="utf-8")
        required = [source, "hold"] if mode == "hold" else [source]
        cases = [
            {"input": {source: raw, **({"hold": False} if mode == "hold" else {})},
             "expect": {target: raw[::-1] if mode in {"reverse", "broken"} else raw}}
            for raw in ("ab", "cd")
        ]
        (folder / "absorption.json").write_text(json.dumps({
            "schema_version": 1, "slug": name, "name": name,
            "command": [sys.executable, "tool.py", name, source, target, mode],
            "requires": required, "provides": [target], "cases": cases,
        }), encoding="utf-8")
        ledger[PREFIX + name] = {"id": PREFIX + name, "last_proof_exit_code": 0}
    (root / "capabilities/ledger.json").write_text(json.dumps({"capabilities": ledger}), encoding="utf-8")


def quarantine(root, *names):
    for name in names:
        record_resource_quarantine(root, PREFIX + name, {
            "resource": "memory", "reason": "probe resource violation", "limit_bytes": 1,
        })


def quarantined(root, name):
    entries = json.loads((root / "capabilities/ledger.json").read_bytes())["capabilities"]
    return bool(entries[PREFIX + name].get("resource_quarantine"))


@contextmanager
def running(root):
    with build_server(root, token="probe") as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        worker.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            worker.join()


def request(address, path, payload=None):
    connection = HTTPConnection(*address, timeout=20)
    try:
        headers = {"Authorization": "Bearer probe", "Content-Type": "application/json"}
        connection.request("GET" if payload is None else "POST", path,
                           None if payload is None else json.dumps(payload), headers)
        response = connection.getresponse()
        return response.status, json.load(response)
    finally:
        connection.close()


def wait_for(probe):
    deadline = time.monotonic() + 12
    while not (result := probe()) and time.monotonic() < deadline:
        time.sleep(.03)
    return result


def finish_session(address, body):
    session = body.get("session", {})
    if "session_id" not in session:
        return session

    def terminal():
        _, current = request(address, "/sessions/" + session["session_id"])
        record = current.get("session", {})
        return record if record.get("status") not in {"queued", "running"} else None

    return wait_for(terminal) or session


def observe(root, endpoint, *, during_execution, broken_direct):
    install(root, broken_direct=broken_direct)
    quarantine(root, BRIDGE)
    state = {"raw": "unbound", "hold": True} if during_execution else {"buffered": "unbound"}
    if not during_execution:
        quarantine(root, DIRECT)
    with running(root) as address, ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(request, address, endpoint, {"initial_state": state, "goal": ["result"]})
        if during_execution:
            release = root / "capabilities/absorbed/hold/release"
            try:
                if not wait_for(lambda: any(root.glob(".blackhole-agent/invocation-artifacts/*/called"))):
                    raise TimeoutError("prefix did not start")
                quarantine(root, DIRECT)
            finally:
                release.touch()
        status, body = future.result()
        if endpoint == "/sessions":
            body = finish_session(address, body)
    calls = sorted(path.read_text(encoding="utf-8") for path in
                   root.glob(".blackhole-agent/invocation-artifacts/*/called"))
    route = (["hold"] if during_execution else []) + ([BRIDGE, FINISH] if broken_direct else [DIRECT])
    expected = [(DIRECT, False, 2), (BRIDGE, True, 2)] if broken_direct else [(DIRECT, True, 2)]
    healing = [(step["capability_id"].removeprefix(PREFIX), step["reinstated"], step["case_count"])
               for step in body.get("healing") or []]
    plan = [name.removeprefix(PREFIX) for name in body.get("plan") or []]
    solved = status < 300 and (body.get("solved") is True or body.get("status") == "solved")
    remaining = {name: quarantined(root, name) for name in (DIRECT, BRIDGE)}
    observed = {"status": status, "session_status": body.get("status"), "solved": solved,
                "pending": body.get("pending_keys"), "outcome": body.get("outcome"), "plan": plan,
                "healing": healing, "calls": calls, "quarantine": remaining}
    passed = (solved and body.get("outcome") == {"result": "dnuobnu"} and not body.get("pending_keys")
              and plan == route and calls == sorted(route) and healing == expected
              and remaining == {DIRECT: broken_direct, BRIDGE: not broken_direct})
    return passed, observed


def observe_unhealable_and_healthy(root):
    install(root, broken_direct=True)
    quarantine(root, "permanent")
    with running(root) as address:
        base = {"initial_state": {"raw": "blackhole"}}
        failed, failure = request(address, "/solve", {**base, "goal": ["impossible"]})
        ok, healthy = request(address, "/solve", {**base, "goal": ["plain"]})
    healing = failure.get("healing") or []
    passed = (failed == ok == 200 and failure.get("solved") is False and PREFIX + "permanent" in failure["reason"]
              and len(healing) == 1 and healing[0]["reinstated"] is False and quarantined(root, "permanent")
              and healthy.get("outcome") == {"plain": "elohkcalb"} and healthy.get("healing") == [])
    return passed, {"refusal": failure, "healthy": healthy}


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="blackhole-reproof-") as directory:
            root = Path(directory)
            for endpoint in ("/solve", "/sessions"):
                for name, during, broken in (("single", False, False), ("mid-single", True, False),
                                             ("alternate", False, True), ("mid-alternate", True, True)):
                    label = endpoint[1:] + "-" + name
                    passed, details = observe(root / label, endpoint, during_execution=during, broken_direct=broken)
                    observed[label] = {"passed": passed, **details}
            passed, details = observe_unhealable_and_healthy(root / "controls")
            observed["controls"] = {"passed": passed, **details}
    except Exception as exc:
        return {"passed": False, "observed": {**observed, "error": repr(exc)}}
    return {"passed": all(row["passed"] for row in observed.values()), "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
