# replay-input: tests/acceptance/test_mcp_http_sse_progress_cancel.py
"""Replay a catalog change published while a real service client's GET is disconnected."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager, suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from runpy import run_path

from blackhole_agent import __file__ as blackhole_file

SRC = Path(blackhole_file).resolve().parents[1]
wire = run_path(str(SRC.parent / "tests/acceptance/test_mcp_http_sse_progress_cancel.py"))
_request = wire["_request"]
_ledger_entry = wire["_ledger_entry"]
_TOOL = wire["_FAST_TOOL"]
PROBE_TEXT = "sse-resume-d5b94bce"
LATE_B_TEXT = "late-b-d5b94bce"


def _write_tool(root: Path, slug: str) -> None:
    tool_dir = root / "capabilities" / "absorbed" / slug
    tool_dir.mkdir(parents=True, exist_ok=True)
    (tool_dir / "tool.py").write_text(_TOOL, encoding="utf-8")
    (tool_dir / "absorption.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "slug": slug,
                "name": f"probe {slug}",
                "command": ["python", "tool.py"],
                "requires": ["raw_text"],
                "provides": ["reversed_text"],
                "cases": [
                    {"input": {"raw_text": "ab"}, "expect": {"reversed_text": "ba"}},
                    {"input": {"raw_text": "cd"}, "expect": {"reversed_text": "dc"}},
                ],
            }
        ),
        encoding="utf-8",
    )


def _write_ledger(root: Path, capabilities: dict, *, bump: float = 5) -> None:
    path = root / "capabilities" / "ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "updated_at": "", "capabilities": capabilities}),
        encoding="utf-8",
    )
    now = time.time()
    os.utime(path, (now + bump, now + bump))


def _build_fixture_root(base: Path) -> Path:
    root = base / "repo"
    _write_tool(root, "text-reverser")
    _write_ledger(
        root,
        {
            "capability.absorbed-text-reverser": _ledger_entry(
                "capability.absorbed-text-reverser", "probe text reverser"
            ),
        },
    )
    return root


def _add_late_tool(root: Path, slug: str, capability_id: str, name: str, *, bump: float) -> None:
    _write_tool(root, slug)
    ledger_path = root / "capabilities" / "ledger.json"
    payload = json.loads(ledger_path.read_text(encoding="utf-8"))
    capabilities = dict(payload.get("capabilities") or {})
    capabilities[capability_id] = _ledger_entry(capability_id, name)
    _write_ledger(root, capabilities, bump=bump)


def _parse_sse_block(raw: bytes) -> tuple[str, dict | None]:
    event_id = ""
    data_lines: list[str] = []
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    for line in text.splitlines():
        if line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if not data_lines:
        return event_id, None
    try:
        payload = json.loads("\n".join(data_lines))
    except json.JSONDecodeError:
        return event_id, None
    return event_id, payload if isinstance(payload, dict) else None


@contextmanager
def _open_sse(port, session, cursor=""):
    headers = {"Accept": "text/event-stream", "Mcp-Session-Id": session}
    if cursor:
        headers["Last-Event-ID"] = cursor
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
        connection.request("GET", "/mcp", headers=headers)
        with connection.getresponse() as response:
            yield response


def _read_list_change(response, observed, phase):
    ids, methods = [], []
    observed.update({f"{phase}_sse_status": response.status, f"{phase}_sse_ids": ids, f"{phase}_sse_methods": methods})
    if response.status != 200:
        return ""
    block = bytearray()
    deadline = time.monotonic() + 8
    with suppress(OSError, HTTPException):
        while time.monotonic() < deadline and (line := response.readline()):
            if line not in (b"\r\n", b"\n"):
                block.extend(line)
                continue
            event_id, payload = _parse_sse_block(block)
            block.clear()
            if payload is not None:
                ids.append(event_id)
                methods.append(payload.get("method"))
                if methods[-1] == "notifications/tools/list_changed":
                    return event_id
    return ""


@contextmanager
def _serving(root):
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, "-m", "blackhole_agent.capability_service", "serve", "--port", "0", "--root", str(root)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as process:
        try:
            sink = {}
            reader = threading.Thread(target=wire["_read_ready_line"], args=(process, sink), daemon=True)
            reader.start()
            reader.join(timeout=60)
            ready = sink.get("ready")
            if not isinstance(ready, dict) or not ready.get("listening"):
                detail = process.stderr.read()[-2000:] if process.poll() is not None else "startup timed out"
                raise RuntimeError(f"service never reported a listening port: {detail}")
            yield ready
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def _observe(root, ready, observed):
    port = int(ready["listening"])
    base = f"http://127.0.0.1:{port}"
    mcp = base + "/mcp"

    def rpc(ident, method, params, session=""):
        return _request("POST", mcp, {"jsonrpc": "2.0", "id": ident, "method": method, "params": params},
                        headers={"Mcp-Session-Id": session} if session else {})

    init = {"protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "mcp-sse-resume", "version": "1"}}
    status, handshake, headers = rpc(1, "initialize", init)
    session = headers.get("mcp-session-id", "")
    health_status, health, _ = _request("GET", base + "/health")
    missing, _, _ = _request("GET", mcp)
    observed.update(ready=ready, health=health, initialize_status=status, mcp_session=session,
                    missing_session_status=missing)
    checks = {
        "health_reports_sse_resume": health_status == 200 and health.get("mcp_sse_resume") is True,
        "initialize_ok": status == 200 and bool(session) and isinstance(handshake.get("result"), dict),
        "get_without_session_404": missing == 404,
    }
    with _open_sse(port, session) as first:
        _add_late_tool(root, "late-resume-a", "capability.absorbed-late-resume-a", "probe late resume a", bump=5)
        cursor = _read_list_change(first, observed, "first")
    observed["last_seen_id"] = cursor
    checks.update(first_sse_open=first.status == 200, first_list_changed_has_id=cursor.isdigit())

    # A second session witnesses publication while the original listener is offline.
    _, _, headers = rpc(2, "initialize", init)
    with _open_sse(port, headers.get("mcp-session-id", "")) as witness:
        _add_late_tool(root, "late-resume-b", "capability.absorbed-late-resume-b", "probe late resume b", bump=15)
        checks["published_while_offline"] = bool(_read_list_change(witness, observed, "witness"))
    if cursor:
        with _open_sse(port, session, cursor) as resumed:
            replayed = _read_list_change(resumed, observed, "resume")
        checks.update(resume_sse_open=resumed.status == 200,
                      replayed_list_changed=cursor.isdigit() and replayed.isdigit() and int(replayed) > int(cursor))
    else:
        checks.update(resume_sse_open=False, replayed_list_changed=False)

    list_status, listing, _ = rpc(3, "tools/list", {}, session)
    names = [tool["name"] for tool in listing.get("result", {}).get("tools", [])]
    call_params = {"name": "late-resume-b", "arguments": {"raw_text": LATE_B_TEXT}}
    call_status, call, _ = rpc(4, "tools/call", call_params, session)
    structured = call.get("result", {}).get("structuredContent")
    follow_status, follow, _ = _request("POST", base + "/invoke", {
        "capability_id": "capability.absorbed-text-reverser", "input": {"raw_text": PROBE_TEXT},
    })
    output = follow.get("output")
    checks.update(late_b_listed=list_status == 200 and "late-resume-b" in names,
                  late_b_call_ok=call_status == 200 and isinstance(structured, dict)
                  and structured.get("reversed_text") == LATE_B_TEXT[::-1],
                  follow_up_invoke_ok=follow_status == 200 and isinstance(output, dict)
                  and output.get("reversed_text") == PROBE_TEXT[::-1])
    observed.update(tools_after=names, late_b_call_status=call_status, late_b_call_output=structured,
                    follow_status=follow_status, follow_output=output, checks=checks)
    return all(checks.values())


def main():
    observed = {"family": "mcp-sse-resume", "implementation_src": str(SRC)}
    try:
        with tempfile.TemporaryDirectory(prefix="mcp-sse-resume-probe-") as directory:
            root = _build_fixture_root(Path(directory))
            with _serving(root) as ready:
                passed = _observe(root, ready, observed)
    except Exception as error:
        observed.update(error=type(error).__name__, detail=str(error))
        passed = False
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main()))
