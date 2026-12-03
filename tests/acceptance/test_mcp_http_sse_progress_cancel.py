"""Observe progress and explicitly cancel a running tool on a separate HTTP service."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

_SLOW_TOOL = r"""
import json, os, sys, time
from pathlib import Path
state = json.load(sys.stdin)
path = Path(state["heartbeat_path"])
if effect := os.environ.get("BLACKHOLE_EFFECT_DIR"):
    path = Path(effect) / path.name
deadline = time.monotonic() + 25
n = 0
with path.open("wb", buffering=0) as heartbeat:
    while time.monotonic() < deadline:
        heartbeat.write(b".")
        n += 1
        time.sleep(0.05)
print(json.dumps({"beats": n}))
"""

_FAST_TOOL = (
    "import json, sys\n"
    "state = json.load(sys.stdin)\n"
    "print(json.dumps({'reversed_text': state['raw_text'][::-1]}))\n"
)

PROBE_TEXT = "sse-progress-a93abae1"
EXPECTED = PROBE_TEXT[::-1]
CALL_ID = 42
PROGRESS_TOKEN = "sse-progress-a93abae1"


def _ledger_entry(capability_id: str, name: str) -> dict:
    return {
        "id": capability_id,
        "name": name,
        "kind": "python",
        "entry": "blackhole_agent.capability_absorption:demo_absorbed_steps",
        "proof_command": "uv run python -c \"pass\"",
        "dependencies": [],
        "behavior_paths": [],
        "capability_delta": "",
        "tags": [],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "last_proved_at": "2026-01-01T00:00:00Z",
        "last_proof_exit_code": 0,
    }


def _write_tool(root: Path, slug: str, source: str, requires: list[str], provides: list[str]) -> None:
    tool_dir = root / "capabilities" / "absorbed" / slug
    tool_dir.mkdir(parents=True)
    (tool_dir / "tool.py").write_text(source, encoding="utf-8")
    (tool_dir / "absorption.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "slug": slug,
                "name": f"probe {slug}",
                "command": ["python", "tool.py"],
                "requires": requires,
                "provides": provides,
                "cases": [
                    {
                        "input": {key: "x" for key in requires},
                        "expect": {key: 1 if key == "beats" else "x" for key in provides},
                    }
                    for _ in ("a", "b")
                ],
            }
        ),
        encoding="utf-8",
    )


def _build_fixture_root(base: Path) -> Path:
    root = base / "repo"
    _write_tool(root, "heartbeat-hold", _SLOW_TOOL, ["heartbeat_path"], ["beats"])
    _write_tool(root, "text-reverser", _FAST_TOOL, ["raw_text"], ["reversed_text"])
    capabilities = {
        "capability.absorbed-heartbeat-hold": _ledger_entry(
            "capability.absorbed-heartbeat-hold", "probe heartbeat hold"
        ),
        "capability.absorbed-text-reverser": _ledger_entry(
            "capability.absorbed-text-reverser", "probe text reverser"
        ),
    }
    (root / "capabilities" / "ledger.json").write_text(
        json.dumps({"schema_version": 1, "updated_at": "", "capabilities": capabilities}),
        encoding="utf-8",
    )
    return root


def _read_ready_line(process: subprocess.Popen, sink: dict) -> None:
    line = process.stdout.readline()
    try:
        sink["ready"] = json.loads(line)
    except Exception:
        sink["ready"] = None


def _request(
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 45,
) -> tuple[int, object, dict[str, str]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as response:
            captured = {key.lower(): value for key, value in response.headers.items()}
            raw = response.read().decode("utf-8")
            try:
                parsed: object = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = raw
            return response.status, parsed, captured
    except HTTPError as exc:
        captured = {key.lower(): value for key, value in (exc.headers.items() if exc.headers else [])}
        try:
            return exc.code, json.loads(exc.read().decode("utf-8")), captured
        except Exception:
            return exc.code, None, captured
    except (URLError, TimeoutError, OSError) as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}, {}


def _read_http_headers(sock: socket.socket) -> tuple[int, bytes]:
    buf = b""
    sock.settimeout(10)
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    header, rest = buf.split(b"\r\n\r\n", 1) if b"\r\n\r\n" in buf else (buf, b"")
    status_line = header.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    parts = status_line.split(" ", 2)
    status = int(parts[1]) if len(parts) >= 2 else 0
    return status, rest


@contextmanager
def _serving(root: Path):
    from blackhole_agent import capability_service

    env = {**os.environ, "PYTHONPATH": str(Path(capability_service.__file__).resolve().parents[1]),
           "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--port", "0", "--root", str(root)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as process:
        try:
            sink = {}
            reader = threading.Thread(target=_read_ready_line, args=(process, sink), daemon=True)
            reader.start()
            reader.join(timeout=30)
            ready = sink.get("ready")
            if not isinstance(ready, dict) or not ready.get("listening"):
                raise RuntimeError("service did not report its listening port")
            yield ready
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def _progress_event(events):
    for line in events:
        if line.startswith(b"data:"):
            message = json.loads(line[5:])
            if (message.get("method") == "notifications/progress"
                    and message.get("params", {}).get("progressToken") == PROGRESS_TOKEN):
                return message
    return None


def _observe(root, ready, observed):
    port = int(ready["listening"])
    base = f"http://127.0.0.1:{port}"
    mcp = base + "/mcp"
    status, reply, headers = _request("POST", mcp, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "mcp-sse-probe", "version": "1"},
        },
    })
    token = headers.get("mcp-session-id", "")
    observed.update(initialize_status=status, mcp_session=token, missing_session_status=_request("GET", mcp)[0])
    initialized = status == 200 and bool(token) and isinstance(reply.get("result"), dict)
    session_headers = {"Mcp-Session-Id": token}

    # Older servers let the tool write into its directory. Sandboxed tools write into their invocation artifacts.
    legacy_path = root / "capabilities/absorbed/heartbeat-hold/heartbeat.txt"

    def beats():
        artifacts = root.glob(".blackhole-agent/invocation-artifacts/*/heartbeat.txt")
        return max((p.stat().st_size for p in (legacy_path, *artifacts) if p.is_file()), default=0)

    def post(message):
        return _request("POST", mcp, message, headers=session_headers)

    with closing(HTTPConnection("127.0.0.1", port, timeout=12)) as stream, ThreadPoolExecutor(max_workers=1) as worker:
        stream.request("GET", "/mcp", headers={**session_headers, "Accept": "text/event-stream"})
        with stream.getresponse() as events:
            observed["sse_status"] = events.status
            call = worker.submit(post, {"jsonrpc": "2.0", "id": CALL_ID, "method": "tools/call", "params": {
                "name": "heartbeat-hold", "arguments": {"heartbeat_path": str(legacy_path)},
                "_meta": {"progressToken": PROGRESS_TOKEN},
            }})
            try:
                event = _progress_event(events) if events.status == 200 else None
                observed["progress_events"] = [event] if event else []
                deadline = time.monotonic() + 10
                while not (first := beats()) and not call.done() and time.monotonic() < deadline:
                    time.sleep(0.05)
                observed["first_beat"] = first
            finally:
                observed["cancel_status"], _, _ = post({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                       "params": {"requestId": CALL_ID}})
            observed["call_status"], body, _ = call.result(timeout=12)
            observed["call_body"] = body

    observed["sample_a"] = beats()
    time.sleep(0.6)
    observed["sample_b"] = beats()
    code, reply, _ = _request("POST", base + "/invoke", {
        "capability_id": "capability.absorbed-text-reverser", "input": {"raw_text": PROBE_TEXT},
    })
    observed.update(follow_status=code, follow_output=reply.get("output"))
    checks = {
        "initialize": initialized,
        "get_without_session_404": observed["missing_session_status"] == 404,
        "sse_stream_open": observed["sse_status"] == 200,
        "progress_on_get_stream": bool(observed["progress_events"]),
        "tool_started": observed["first_beat"] > 0,
        "cancelled_rpc_32800": (observed["cancel_status"] == 202 and observed["call_status"] == 200
                                and body.get("error", {}).get("code") == -32800),
        "heartbeats_stopped_after_cancel": observed["sample_a"] == observed["sample_b"] >= observed["first_beat"] > 0,
        "follow_up_invoke_ok": code == 200 and observed["follow_output"] == {"reversed_text": EXPECTED},
    }
    observed["checks"] = checks
    return all(checks.values())


def main():
    observed = {"family": "mcp-http-sse-progress-cancel"}
    try:
        with tempfile.TemporaryDirectory(prefix="mcp-http-sse-probe-") as directory:
            root = _build_fixture_root(Path(directory))
            with _serving(root) as ready:
                passed = _observe(root, ready, observed)
    except Exception as error:
        observed["error"] = f"{type(error).__name__}: {error}"
        passed = False
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main()))
