"""Run three daily timers behind one real foreground tool and replace the scheduler."""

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
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

CAPABILITY = "capability.absorbed-timer-witness"
TOOL = """import json, os, sys, time
from pathlib import Path
label = json.load(sys.stdin)["label"]
folder = Path(os.environ["BLACKHOLE_EFFECT_DIR"])
(folder / f"{time.monotonic_ns()}-{label}.started").touch()
if label == "foreground":
    limit = time.monotonic() + 45
    while not (folder / "release").exists():
        if time.monotonic() >= limit:
            raise TimeoutError("foreground tool was never released")
        time.sleep(0.03)
print(json.dumps({"ran": label}))
"""


def install_tool(root):
    tool = root / "capabilities" / "absorbed" / "timer-witness"
    tool.mkdir(parents=True)
    (tool / "tool.py").write_text(TOOL, encoding="utf-8")
    (tool / "absorption.json").write_text(json.dumps({
        "schema_version": 1, "slug": tool.name, "name": tool.name, "command": ["python", "tool.py"],
        "requires": ["label"], "provides": ["ran"],
        "cases": [{"input": {"label": word}, "expect": {"ran": word}} for word in ("a", "b")],
    }), encoding="utf-8")
    (root / "capabilities" / "ledger.json").write_text(json.dumps({
        "schema_version": 1, "capabilities": {CAPABILITY: {"id": CAPABILITY, "last_proof_exit_code": 0}},
    }), encoding="utf-8")


@contextmanager
def server(root, *flags):
    import blackhole_agent

    env = {key: value for key, value in os.environ.items() if not key.startswith("BLACKHOLE_")}
    env.update(PYTHONPATH=str(Path(blackhole_agent.__file__).resolve().parents[1]), PYTHONUTF8="1")
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--root", str(root),
               "--port", "0", "--max-inflight", "1", *flags]
    with subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            lines = queue.Queue()
            threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
            port = json.loads(lines.get(timeout=15))["listening"]
            yield f"http://127.0.0.1:{port}"
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def call(url, method="GET", payload=None, expected=200):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=50) as response:
        if response.status != expected:
            raise RuntimeError(f"{method} {url} returned {response.status}")
        return json.load(response)


def until(read, ready, timeout=12):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if ready(value) or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def records(url):
    return {r["input"]["label"]: r for r in call(url + "/schedules")["schedules"]}


def snapshot(rows, created):
    return {label: [r["last_status"], r["run_count"], r["next_fire_at"] == created[label]["next_fire_at"]]
            for label, r in rows.items()}


def observe(root, evidence):
    install_tool(root)
    artifacts = root / ".blackhole-agent" / "invocation-artifacts"
    body = {"capability_id": CAPABILITY, "input": {"label": "foreground"}}
    with server(root) as foreground, ThreadPoolExecutor(1) as client:
        running = client.submit(call, foreground + "/invoke", "POST", body)
        marker = until(lambda: next(artifacts.glob("*/*-foreground.started"), None), lambda path: path or running.done())
        if marker is None:
            raise RuntimeError(f"foreground tool produced no effect: {running.result(timeout=5)}")
        release = marker.parent / "release"
        try:
            with server(root, "--schedule") as owner:
                created = {}
                for label in ("first", "cancel", "last"):
                    timer = {"capability_id": CAPABILITY, "input": {"label": label}, "every_seconds": 86400}
                    created[label] = call(owner + "/schedules", "POST", timer, expected=201)
                time.sleep(0.7)  # Allow several scheduler polls while capacity is occupied.
                evidence["before_exit"] = snapshot(records(owner), created)
                call(owner + "/schedules/" + created["cancel"]["schedule_id"], "DELETE")
            with server(root, "--schedule") as successor:
                health = until(lambda: call(successor + "/health"), lambda h: h.get("scheduler_role") == "owner")
                evidence["occupied"] = [health["scheduler_role"], health["inflight"], health["max_inflight"]]
                evidence["after_restart"] = snapshot(records(successor), created)
                released_at = time.time()
                release.touch()
                evidence["foreground"] = running.result(timeout=10)["output"]
                rows = until(lambda: records(successor), lambda items: all(r["run_count"] for r in items.values()))
                evidence["results"] = {label: [r["run_count"], r["last_status"], r["last_output"]]
                                       for label, r in rows.items()}
                deadlines = [datetime.fromisoformat(r["next_fire_at"].replace("Z", "+00:00")).timestamp()
                             for r in rows.values()]
                evidence["daily_cadence_restored"] = all(released_at + 86400 <= due <= time.time() + 86400
                                                         for due in deadlines)
        finally:
            release.touch()
    marks = sorted(artifacts.glob("*/*.started"), key=lambda p: int(p.stem.partition("-")[0]))
    evidence["tool_starts"] = [p.stem.partition("-")[2] for p in marks]
    pending = ["pending", 0, True]
    return (evidence["before_exit"] == dict.fromkeys(("first", "cancel", "last"), pending)
            and evidence["occupied"] == ["owner", 1, 1]
            and evidence["after_restart"] == dict.fromkeys(("first", "last"), pending)
            and evidence["foreground"] == {"ran": "foreground"}
            and evidence["results"] == {label: [1, "completed", {"ran": label}] for label in ("first", "last")}
            and evidence["daily_cadence_restored"]
            and evidence["tool_starts"] == ["foreground", "first", "last"])


if __name__ == "__main__":
    observed = {}
    try:
        with tempfile.TemporaryDirectory(prefix="blackhole-timer-") as directory:
            passed = observe(Path(directory), observed)
    except Exception as error:
        passed = False
        observed["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps({"passed": passed, "observed": observed}))
