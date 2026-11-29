"""Exercise the persisted circuit through HTTP, with overlapping real tool runs."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from blackhole_agent import capability_service

PRIMARY = "capability.absorbed-circuit-flaky"
SIBLING = "capability.absorbed-circuit-sibling"
TOOL = """import json, os, sys, time
from pathlib import Path
text = json.load(sys.stdin)["text"]
if text.startswith("hold-"):
    effects = Path(os.environ["BLACKHOLE_EFFECT_DIR"])
    (effects / text).touch()
    deadline = time.monotonic() + 30
    while not (effects / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not (effects / "release").exists():
        raise RuntimeError("fixture release timed out")
if text.endswith("fail"):
    sys.exit(1)
print(json.dumps({"echo": text}))
"""


def setup(root):
    caps = root / "capabilities"
    ledger = {}
    for ident in (PRIMARY, SIBLING):
        slug = ident.removeprefix("capability.absorbed-")
        tool = caps / "absorbed" / slug
        tool.mkdir(parents=True)
        (tool / "tool.py").write_text(TOOL, encoding="utf-8")
        (tool / "absorption.json").write_text(json.dumps({
            "schema_version": 1, "slug": slug, "name": slug, "command": ["python", "tool.py"],
            "requires": ["text"], "provides": ["echo"],
            "cases": [{"input": {"text": s}, "expect": {"echo": s}} for s in ("ok", "sibling")],
        }), encoding="utf-8")
        ledger[ident] = {"id": ident, "last_proof_exit_code": 0}
    (caps / "ledger.json").write_text(json.dumps({"schema_version": 1, "capabilities": ledger}), encoding="utf-8")


@contextmanager
def server(root):
    env = {key: value for key, value in os.environ.items() if not key.startswith("BLACKHOLE_")}
    env["PYTHONPATH"] = str(Path(capability_service.__file__).resolve().parents[1])
    with subprocess.Popen(
        [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--root", str(root),
         "--port", "0", "--max-inflight", "8"], cwd=root, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            yield f"http://127.0.0.1:{json.loads(ready.get(timeout=15))['listening']}"
        finally:
            process.kill()
            process.wait(timeout=5)


def request(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    try:
        response = urlopen(Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=35)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


def invoke(url, text, ident=PRIMARY):
    return request(url + "/invoke", {"capability_id": ident, "input": {"text": text}})


def circuit(url, close=False):
    status, result = request(url + "/circuits/" + PRIMARY, {"action": "close"} if close else None)
    return [status, result.get("open"), result.get("consecutive_failures")]


def start_held(pool, root, url, text):
    future = pool.submit(invoke, url, text)
    artifacts = root / ".blackhole-agent" / "invocation-artifacts"
    deadline = time.monotonic() + 10
    while not future.done() and time.monotonic() < deadline:
        marker = next(artifacts.glob(f"*/{text}"), None)
        if marker:
            return future, marker.with_name("release")
        time.sleep(0.02)
    raise RuntimeError(f"tool did not reach its barrier: {text}")


def release(held):
    future, marker = held
    marker.touch()
    return future.result(timeout=10)


def observe(root, observed):
    journal = root / ".blackhole-agent" / "invocation-history.jsonl"
    with server(root) as owner, server(root) as peer, ThreadPoolExecutor(max_workers=3) as pool:
        status, health = request(peer + "/health")
        observed["health"] = [status, health.get("failure_circuit"), health.get("failure_circuit_threshold")]
        observed["ordinary_reset"] = [invoke(peer, text)[0] for text in ("fail", "fail", "ok")]
        observed["cleared_streak"] = circuit(peer)
        held = []
        try:
            for text in ("hold-open-ok", "hold-reset-fail", "hold-reset-ok"):
                held.append(start_held(pool, root, owner, text))
            observed["trip"] = [invoke(peer, "fail")[0] for _ in range(3)]
            observed["late_open_success"] = release(held[0])[1].get("output")
            before = journal.stat().st_size
            status, blocked = invoke(peer, "blocked")
            observed["sticky"] = [status, blocked.get("error"), before == journal.stat().st_size, circuit(peer)]
            observed["sibling"] = invoke(peer, "sibling", SIBLING)[1].get("output")
            observed["close"] = circuit(peer, close=True)
            observed["fresh_failures"] = [invoke(peer, "fail")[0] for _ in range(2)]
            observed["late_failure"] = release(held[1])[0]
            observed["after_late_failure"] = circuit(peer)
            observed["late_reset_success"] = release(held[2])[1].get("output")
            observed["after_late_success"] = circuit(peer)
            observed["fresh_trip"] = [invoke(peer, "fail")[0], circuit(peer)]
        finally:
            for _, marker in held:
                marker.touch()
    with server(root) as restarted:
        observed["persisted"] = [circuit(restarted), invoke(restarted, "blocked")[0]]
        observed["restart_close"] = circuit(restarted, close=True)
        status, result = invoke(restarted, "recovered")
        observed["recovered"] = [status, result.get("output")]


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="failure-circuit-") as directory:
            root = Path(directory)
            setup(root)
            observe(root, observed)
    except Exception as exc:
        observed["error"] = f"{type(exc).__name__}: {exc}"
    opened, closed, two_failures = [200, True, 3], [200, False, 0], [200, False, 2]
    expected = {
        "health": [200, True, 3], "ordinary_reset": [502, 502, 200], "cleared_streak": closed,
        "trip": [502, 502, 502], "late_open_success": {"echo": "hold-open-ok"},
        "sticky": [409, "capability_circuit_open", True, opened], "sibling": {"echo": "sibling"},
        "close": closed, "fresh_failures": [502, 502], "late_failure": 502, "after_late_failure": two_failures,
        "late_reset_success": {"echo": "hold-reset-ok"}, "after_late_success": two_failures,
        "fresh_trip": [502, opened], "persisted": [opened, 409], "restart_close": closed,
        "recovered": [200, {"echo": "recovered"}],
    }
    print(json.dumps({"passed": observed == expected, "observed": observed}))


if __name__ == "__main__":
    main()
