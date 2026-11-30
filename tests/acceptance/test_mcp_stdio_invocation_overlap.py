"""Replay concurrent invocations through a live stdio plugin process."""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def peer():
    pending = {}

    def send(**message):
        print(json.dumps(dict(jsonrpc="2.0", **message)), flush=True)

    def reply(name):
        send(id=pending.pop(name), result={"content": [{"type": "text", "text": name}]})

    for line in sys.stdin:
        message = json.loads(line)
        method, params = message["method"], message.get("params", {})
        if method == "initialize":
            send(id=message["id"], result={"serverInfo": {"name": "overlap", "version": "1"}})
        elif method == "tools/list":
            send(id=message["id"], result={"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]})
        elif method == "tools/call":
            name = params["arguments"]["text"]
            pending[name] = message["id"]
            send(method="notifications/parked", params={"text": name})
            if {"eof-a", "eof-b"} <= pending.keys():
                return
            if name in {"second", "echo"}:
                reply(name)
        elif method == "notifications/release":
            for name in params["names"]:
                reply(name)


def observe():
    from blackhole_agent.mcp_plugin_invoke import McpPluginPlane

    plane = McpPluginPlane([[sys.executable, "-u", str(Path(__file__).resolve()), "--peer"]]).start()
    session = plane.sessions[0]
    cancel = threading.Event()

    def invoke(name, timeout=3, cancel_event=None):
        try:
            return plane.invoke("capability.mcp-plugin-echo", {"text": name}, timeout=timeout,
                                cancel_event=cancel_event)["output"]["text"]
        except Exception as error:
            return f"{type(error).__name__}: {error}"

    def parked(name):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if any(row.get("params", {}).get("text") == name for row in session.server_notifications):
                return True
            time.sleep(0.01)
        return False

    with ThreadPoolExecutor(max_workers=3) as callers:
        try:
            first = callers.submit(invoke, "first", 8)
            first_pending = parked("first")
            short = callers.submit(invoke, "short", 1, cancel)
            short_pending = parked("short")
            second = callers.submit(invoke, "second").result(timeout=4)
            try:
                short_result = short.result(timeout=2)
            except TimeoutError:
                short_result = "waiter exceeded its invocation budget"
            first_still_waiting = not first.done()
            cancel.set()
            session.notify("notifications/release", {"names": ["short", "first"]})
            first_result = first.result(timeout=4)
            reused = invoke("echo")
            eof_a = callers.submit(invoke, "eof-a")
            eof_b = callers.submit(invoke, "eof-b")
            eof = [call.result(timeout=4) for call in (eof_a, eof_b)]
        finally:
            cancel.set()
            plane.close()

    observed = dict(first_still_waiting=first_still_waiting, first=first_result, second=second,
                    short=short_result, reused=reused, eof=eof)
    passed = (first_pending and short_pending and first_still_waiting and first_result == "first" and second == "second"
              and short_result.startswith("McpProtocolError: timeout") and reused == "echo"
              and all(error.startswith("McpProtocolError: MCP server closed stdout") for error in eof))
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    if sys.argv[1:] == ["--peer"]:
        peer()
    else:
        try:
            print(json.dumps(observe()))
        except Exception as error:
            print(json.dumps({"passed": False, "observed": {"error": f"{type(error).__name__}: {error}"}}))
