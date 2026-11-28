"""Observe shared tool admission, release and owner loss through independent HTTP servers."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

CAPABILITY = "capability.absorbed-budget-reporter"
TOOL = """import json, os, sys, time
from pathlib import Path
data = json.load(sys.stdin)
effects = Path(os.environ["BLACKHOLE_EFFECT_DIR"])
alive = (effects / "foreground.guard").open("a+b")
if os.name == "nt":
    import msvcrt
    msvcrt.locking(alive.fileno(), msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(alive, fcntl.LOCK_EX)
(effects / "started").write_text(data["word"], encoding="utf-8")
if data["hold"]:
    deadline = time.monotonic() + 30
    while not (effects / "release").is_file():
        if time.monotonic() >= deadline:
            raise RuntimeError("fixture release timed out")
        time.sleep(0.03)
print(json.dumps({"reverse": data["word"][::-1]}))
"""
SERVER = """import os, sys, threading
from blackhole_agent.capability_service import main
def crash():
    if sys.stdin.buffer.readline() == b"crash\\n":
        os._exit(73)
threading.Thread(target=crash, daemon=True).start()
raise SystemExit(main())
"""


def fixture(root):
    tool = root / "capabilities" / "absorbed" / "budget-reporter"
    tool.mkdir(parents=True)
    (tool / "tool.py").write_text(TOOL, encoding="utf-8")
    (tool / "absorption.json").write_text(json.dumps({
        "schema_version": 1, "slug": tool.name, "name": tool.name, "command": ["python", "tool.py"],
        "requires": ["word", "hold"], "provides": ["reverse"],
        "cases": [{"input": {"word": w, "hold": False}, "expect": {"reverse": w[::-1]}} for w in ("ab", "cd")],
    }), encoding="utf-8")
    (root / "capabilities" / "ledger.json").write_text(json.dumps({
        "schema_version": 1, "capabilities": {CAPABILITY: {"id": CAPABILITY, "last_proof_exit_code": 0}},
    }), encoding="utf-8")


@contextmanager
def server(root):
    from blackhole_agent import capability_service

    env = {key: value for key, value in os.environ.items() if not key.startswith("BLACKHOLE_")}
    scratch = root / "temp"
    scratch.mkdir(exist_ok=True)
    env.update({name: str(scratch) for name in ("TEMP", "TMP", "TMPDIR")})
    env.update(PYTHONPATH=str(Path(capability_service.__file__).resolve().parents[1]), PYTHONUTF8="1")
    with subprocess.Popen(
        [sys.executable, "-c", SERVER, "serve", "--root", str(root),
         "--port", "0", "--max-inflight", "1"],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True).start()
            port = json.loads(ready.get(timeout=20))["listening"]
            yield process, f"http://127.0.0.1:{port}"
        finally:
            if process.poll() is None:
                try:
                    crash(process)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()


def crash(process):
    process.stdin.write(b"crash\n")
    process.stdin.flush()
    return process.wait(timeout=10)


def request(url, payload=None, key=None):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    try:
        response = urlopen(Request(url, data=data, headers=headers), timeout=40)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response), response.headers.get("Retry-After")


def invoke(url, word, *, hold=False, key=None):
    return request(url + "/invoke", {"capability_id": CAPABILITY, "input": {"word": word, "hold": hold}}, key)


def occupancy(url):
    status, body, _ = request(url + "/health")
    return [status, body["inflight"], body["max_inflight"]]


def started(artifacts, word, future):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for marker in artifacts.glob("*/started"):
            if marker.read_text(encoding="utf-8") == word:
                return marker.parent
        if future.done():
            raise RuntimeError(f"holder exited before writing its marker: {future.result()}")
        time.sleep(0.03)
    raise TimeoutError(f"tool never started: {word}")


def main():
    observed = {}
    try:
        from blackhole_agent.file_guard import try_file_guard

        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root, independent = (Path(directory) / name for name in ("shared", "independent"))
            fixture(root)
            fixture(independent)
            owner, first = stack.enter_context(server(root))
            _, peer = stack.enter_context(server(root))
            _, other = stack.enter_context(server(independent))
            workers = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            artifacts = root / ".blackhole-agent" / "invocation-artifacts"
            for end in ("release", "crash"):
                row = observed[end] = {}
                work = workers.submit(invoke, first, end, hold=True)
                effects = started(artifacts, end, work)
                try:
                    row["owner"], row["peer"] = occupancy(first), occupancy(peer)
                    before = set(artifacts.iterdir())
                    status, body, retry = invoke(peer, "borrow", key=end)
                    row["refusal"] = [status, body.get("violation"), retry]
                    goal = {"initial_state": {"word": "solve", "hold": False}, "goal": ["reverse"]}
                    row["solve_status"] = request(peer + "/solve", goal)[0]
                    row["preview"] = request(peer + "/solve", {**goal, "dry_run": True})[1].get("plan")
                    row["new_invocation_dirs"] = len(set(artifacts.iterdir()) - before)
                    row["independent"] = invoke(other, "free")[1].get("output")
                    if end == "crash":
                        row["exit"] = crash(owner)
                    else:
                        (effects / "release").touch()
                        row["holder_output"] = work.result(timeout=15)[1].get("output")
                    deadline = time.monotonic() + 5
                    while True:
                        row["after"] = occupancy(peer)
                        witness = try_file_guard(effects / "foreground")
                        row["foreground_exited"] = witness is not None
                        if witness is not None:
                            witness.close()
                        if (row["foreground_exited"] and row["after"] == [200, 0, 1]) or time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
                    status, result, _ = invoke(peer, "borrow", key=end)
                    row["retry"] = [status, result.get("output")]
                finally:
                    (effects / "release").touch()  # Also clean up a failed implementation's orphan.
        holders_finished = observed["release"]["holder_output"] == {"reverse": "esaeler"} and observed["crash"]["exit"] == 73
        passed = holders_finished and all(
            row["owner"] == row["peer"] == [200, 1, 1]
            and row["refusal"] == [429, "admission_limited", "1"] and row["new_invocation_dirs"] == 0
            and row["solve_status"] == 429 and row["preview"] == [CAPABILITY]
            and row["independent"] == {"reverse": "eerf"} and row["after"] == [200, 0, 1]
            and row["foreground_exited"] and row["retry"] == [200, {"reverse": "worrob"}]
            for row in observed.values()
        )
    except Exception as error:
        observed["error"] = f"{type(error).__name__}: {error}"
        passed = False
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
