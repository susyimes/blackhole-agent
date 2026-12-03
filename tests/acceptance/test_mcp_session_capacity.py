# replay-input: tests/acceptance/test_invocation_admission.py
"""Competing initializations must preserve a running tool and a separate open event stream."""

import json
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from blackhole_agent import capability_service as service

admission = run_path(str(Path(service.__file__).resolve().parents[2] / "tests/acceptance/test_invocation_admission.py"))
INIT = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "capacity-probe", "version": "1"}}


def stream_progress(events, word):
    progress = []
    for line in events:
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        params = event.get("params", {})
        if event.get("method") == "notifications/progress" and params.get("progressToken") == word:
            progress.append(params["progress"])
            if params["progress"] == 1:
                break
    return progress


def observe(root, port, observed):
    def rpc(method, params, token="", ident=1):
        with closing(HTTPConnection("127.0.0.1", port, timeout=12)) as connection:
            message = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
            if token:
                headers["Mcp-Session-Id"] = token
            connection.request("POST", "/mcp", json.dumps(message), headers)
            with connection.getresponse() as response:
                return response.status, json.load(response), response.headers

    def initialize():
        status, body, headers = rpc("initialize", INIT)
        return status, headers.get("Mcp-Session-Id", ""), headers.get("Retry-After"), body.get("error")

    def await_slot():
        # A client can finish reading just before the previous POST releases its session.
        deadline = time.monotonic() + 3
        while True:
            code, token, _, _ = initialize()
            if code != 503 or time.monotonic() >= deadline:
                return code, token
            time.sleep(0.02)

    def call(token, word, ident):
        params = {"name": "hold-slot", "arguments": {"word": word}, "_meta": {"progressToken": word}}
        status, reply, _ = rpc("tools/call", params, token, ident)
        return status, reply.get("result", {}).get("structuredContent"), reply.get("error")

    _, worker = await_slot()
    with ThreadPoolExecutor(max_workers=4) as clients:
        pending = clients.submit(call, worker, "hold", 2)
        deadline = time.monotonic() + 8
        while not (markers := admission["markers"](root, "hold")):
            if pending.done() or time.monotonic() >= deadline:
                raise RuntimeError("tool never reached its release point")
            time.sleep(0.02)
        try:
            _, idle = await_slot()
            _, watcher = await_slot()
            observed["idle_status"] = rpc("ping", {}, idle)[0]
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as stream:
                stream.request("GET", "/mcp", headers={"Accept": "text/event-stream", "Mcp-Session-Id": watcher})
                with stream.getresponse() as events:
                    observed["stream_status"] = events.status
                    # Completing a short POST on the watcher must leave its GET protected.
                    observed["watcher_ping"] = rpc("ping", {}, watcher, 2)[0]
                    contenders = [clients.submit(initialize) for _ in range(3)]
                    replies = [attempt.result() for attempt in contenders]
                    observed["pressure"] = [[code, bool(token), retry, error] for code, token, retry, error in replies]
                    markers[0].with_name("release").touch()
                    observed["original_call"] = pending.result(timeout=10)
                    code, newcomer = await_slot()
                    observed["retry"] = [code, call(newcomer, "retry", 2)[1]]
                    observed["released_session_status"] = rpc("ping", {}, worker, 3)[0]
                    observed["watched_call"] = call(watcher, "watch", 3)[:2]
                    observed["stream_progress"] = []
                    if events.status == 200 and observed["watched_call"][0] == 200:
                        observed["stream_progress"] = stream_progress(events, "watch")
        finally:
            markers[0].with_name("release").touch()
    observed["original_executions"] = len(admission["markers"](root, "hold"))
    return (
        observed["idle_status"] == observed["released_session_status"] == 404
        and observed["stream_status"] == observed["watcher_ping"] == 200
        and all(code == 503 and not issued and retry and retry.isdecimal() and int(retry) > 0
                and error == "mcp_session_capacity" for code, issued, retry, error in observed["pressure"])
        and observed["original_call"] == (200, {"reverse": "dloh"}, None) and observed["original_executions"] == 1
        and observed["retry"] == [200, {"reverse": "yrter"}]
        and observed["watched_call"] == (200, {"reverse": "hctaw"}) and observed["stream_progress"] == [0, 1]
    )


def main():
    observed = {}
    try:
        with tempfile.TemporaryDirectory() as directory, patch.object(service, "MAX_MCP_HTTP_SESSIONS", 2):
            root = Path(directory)
            admission["fixture"](root)
            with service.build_server(root, token="") as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    passed = observe(root, server.server_port, observed)
                finally:
                    server.shutdown()
                    thread.join()
    except Exception as error:
        observed["error"] = f"{type(error).__name__}: {error}"
        passed = False
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main()))
