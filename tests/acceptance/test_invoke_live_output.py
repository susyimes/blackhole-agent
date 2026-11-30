"""Confirm an unkeyed HTTP invoke streams output before the tool returns."""

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty, Queue

PROBE_TEXT = "live-output-e15f8bec"
PROGRESS_MARK = "LIVE-PROGRESS-e15f8bec"
TOOL_PREFIX = "capability.absorbed-"


def fixture(root):
    read_input = "import json, sys, time\nstate = json.load(sys.stdin)\n"
    write_result = "print(json.dumps({'reversed_text': state['raw_text'][::-1]}), flush=True)\n"
    progress = f"print({PROGRESS_MARK!r}, file=sys.stderr, flush=True)\ntime.sleep(1.5)\n"
    entries = {}
    for slug, source in (("slow-reverser", progress), ("text-reverser", "")):
        tool = root / "capabilities" / "absorbed" / slug
        tool.mkdir(parents=True)
        (tool / "tool.py").write_text(read_input + source + write_result, encoding="utf-8")
        manifest = dict(schema_version=1, slug=slug, name=slug, command=["python", "tool.py"],
                        requires=["raw_text"], provides=["reversed_text"], cases=[
                            {"input": {"raw_text": letter}, "expect": {"reversed_text": letter}}
                            for letter in ("a", "b")])
        (tool / "absorption.json").write_text(json.dumps(manifest), encoding="utf-8")
        entries[TOOL_PREFIX + slug] = {"last_proof_exit_code": 0}
    (root / "capabilities" / "ledger.json").write_text(json.dumps({"capabilities": entries}), encoding="utf-8")


def invoke(connection, slug, accept):
    connection.request("POST", "/invoke", json.dumps({
        "capability_id": TOOL_PREFIX + slug, "input": {"raw_text": PROBE_TEXT},
    }), {"Accept": accept, "Content-Type": "application/json"})
    return connection.getresponse()


def inspect_stream(reply, started):
    observed = {"stream_status": reply.status, "stream_content_type": reply.headers.get("Content-Type"),
                "stream_event_names": [], "progress_at": None, "result_at": None, "stream_result": None}
    if observed["stream_content_type"] != "text/event-stream":
        return observed
    for line in iter(reply.readline, b""):
        if not line.startswith(b"event: "):
            continue
        event = line.decode().split()[1]
        payload = json.loads(reply.readline().removeprefix(b"data: "))
        elapsed = time.monotonic() - started
        observed["stream_event_names"].append(event)
        if event == "output" and PROGRESS_MARK in payload.get("text", ""):
            observed["progress_at"] = elapsed
        if event in {"result", "error"}:
            observed["result_at"] = elapsed
            observed["stream_result"] = payload if event == "result" else None
            break
    return observed


def observe_server(port):
    def fetch(path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", path)
            with connection.getresponse() as reply:
                return reply.status, reply.headers.get("Content-Type", ""), reply.read()
        finally:
            connection.close()

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        started = time.monotonic()
        with invoke(connection, "slow-reverser", "text/event-stream") as reply:
            observed = inspect_stream(reply, started)
        with invoke(connection, "text-reverser", "application/json") as reply:
            observed.update(json_status=reply.status, json_body=json.load(reply))
    finally:
        connection.close()
    health_status, _, raw_health = fetch("/health")
    health = json.loads(raw_health)
    console_status, console_type, console = fetch("/console")
    observed.update(health_status=health_status, health=health, console_status=console_status,
                    console_ctype=console_type)
    progress_at, result_at = observed["progress_at"], observed["result_at"]
    checks = dict(
        health_ok=health_status == 200 and health.get("ok") is True and health.get("live_invoke_stream") is True,
        live_ok=(observed["stream_status"] == 200 and progress_at is not None and result_at is not None
                 and result_at - progress_at >= 1.0
                 and (observed["stream_result"] or {}).get("output") == {"reversed_text": PROBE_TEXT[::-1]}),
        console_ok=(console_status == 200 and "text/html" in console_type
                    and b'Accept": "text/event-stream"' in console),
        json_ok=observed["json_status"] == 200 and observed["json_body"].get("output") == {
            "reversed_text": PROBE_TEXT[::-1],
        },
    )
    return {"passed": all(checks.values()), "observed": dict(observed, checks=checks)}


def main(root):
    fixture(root)
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--port", "0",
               "--root", str(root)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"}) as process:
        try:
            output = Queue()
            threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
            try:
                ready = json.loads(output.get(timeout=15))
            except Empty as exc:
                raise RuntimeError("server did not report a listening port") from exc
            return observe_server(int(ready["listening"]))
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            verdict = main(Path(folder))
    except Exception as exc:
        verdict = {"passed": False, "observed": {"error": f"{type(exc).__name__}: {exc}"}}
    print(json.dumps(verdict, sort_keys=True))
