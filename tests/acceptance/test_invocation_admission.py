"""A live HTTP server must refuse a second tool while its only slot is occupied."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TOOL = """import json, os, sys, time
from pathlib import Path
word = json.load(sys.stdin)["word"]
directory = Path(os.environ.get("BLACKHOLE_EFFECT_DIR", "."))
(directory / "admission-marker").write_text(word, encoding="utf-8")
if word == "hold":
    deadline = time.monotonic() + 20
    while not (directory / "release").is_file():
        if time.monotonic() >= deadline:
            raise RuntimeError("release timed out")
        time.sleep(0.05)
print(json.dumps({"reverse": word[::-1]}))
"""


def fixture(root):
    entries = {}
    for slug in ("hold-slot", "ran-flag", "text-reverser"):
        directory = root / "capabilities" / "absorbed" / slug
        directory.mkdir(parents=True)
        (directory / "tool.py").write_text(TOOL, encoding="utf-8")
        (directory / "absorption.json").write_text(json.dumps({
            "schema_version": 1, "slug": slug, "name": slug, "command": ["python", "tool.py"],
            "requires": ["word"], "provides": ["reverse"],
            "cases": [{"input": {"word": w}, "expect": {"reverse": w[::-1]}} for w in ("ab", "cd")],
        }), encoding="utf-8")
        ident = "capability.absorbed-" + slug
        entries[ident] = {"id": ident, "last_proof_exit_code": 0}
    (root / "capabilities" / "ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


def markers(root, word):
    # Older service versions ran fixtures in a writable tool directory.
    paths = [*root.glob(".blackhole-agent/invocation-artifacts/*/admission-marker"),
             *root.glob("capabilities/absorbed/*/admission-marker")]
    return [p for p in paths if p.read_text(encoding="utf-8") == word]


def main():
    from blackhole_agent import capability_service as service

    observed = {}
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        fixture(root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("BLACKHOLE_")}
        env.update(PYTHONPATH=str(Path(service.__file__).resolve().parents[1]), BLACKHOLE_MAX_INFLIGHT="1")
        with subprocess.Popen(
            [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--port", "0", "--root", str(root)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as server, ThreadPoolExecutor(max_workers=1) as workers:
            try:
                ready = queue.Queue()
                threading.Thread(target=lambda: ready.put(server.stdout.readline()), daemon=True).start()
                info = json.loads(ready.get(timeout=20))
                observed["ready_cap"] = info.get("max_inflight")
                base = f"http://127.0.0.1:{info['listening']}"

                def invoke(slug, word):
                    return service._http_request_ex("POST", base + "/invoke", {
                        "capability_id": "capability.absorbed-" + slug, "input": {"word": word},
                    })

                holder = workers.submit(invoke, "hold-slot", "hold")
                deadline = time.monotonic() + 12
                while not (holds := markers(root, "hold")):
                    if holder.done() or time.monotonic() >= deadline:
                        raise RuntimeError("holder did not start")
                    time.sleep(0.05)
                try:
                    status, health, _ = service._http_request_ex("GET", base + "/health")
                    observed["health"] = [status, health.get("inflight"), health.get("max_inflight")]
                    code, body, headers = invoke("ran-flag", "early")
                    observed["second"] = [code, body.get("violation"), headers.get("retry-after")]
                    observed["ran"] = bool(markers(root, "early"))
                finally:
                    (holds[0].parent / "release").touch()
                observed["holder"] = holder.result(timeout=15)[1].get("output")
                code, follow, _ = invoke("text-reverser", "admission")
                observed["follow"] = [code, follow.get("output")]
            finally:
                if server.poll() is None:
                    server.kill()
                server.wait(timeout=10)
    passed = (observed["ready_cap"] == 1 and observed["health"] == [200, 1, 1]
              and observed["second"] == [429, "admission_limited", "1"] and not observed["ran"]
              and observed["holder"] == {"reverse": "dloh"} and observed["follow"] == [200, {"reverse": "noissimda"}])
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except Exception as exc:
        print(json.dumps({"passed": False, "observed": {"error": f"{type(exc).__name__}: {exc}"}}))
