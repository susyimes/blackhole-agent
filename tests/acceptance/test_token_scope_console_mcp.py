# replay-input: tests/acceptance/test_token_scopes.py
"""Exercise the console and MCP tool allowlist with scoped and operator bearers."""

from __future__ import annotations

import html
import json
import re
import runpy
import tempfile
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

PROBE_TEXT = "token-scope-console-8e2b3589"
EXPECTED_REVERSE = PROBE_TEXT[::-1]
REVERSE_ID = "capability.absorbed-text-reverser"
SHOUT_ID = "capability.absorbed-scope-shout"
SHOUT_INPUT = {"text": "blackhole unbound"}
SHOUT_OUTPUT = "BLACKHOLE UNBOUND!"
OPERATOR = "operator-token-8e2b3589"
SCOPED = "scoped-token-8e2b3589"


def _request(
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 45,
) -> tuple[int, object, dict[str, str]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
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
            try:
                return exc.code, exc.read().decode("utf-8"), captured
            except Exception:
                return exc.code, None, captured
    except (URLError, TimeoutError, OSError) as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}, {}


def _parse_allowlist(page: object) -> dict[str, object] | None:
    if not isinstance(page, str):
        return None
    match = re.search(r'<pre id="token-allowlist">(.*?)</pre>', page, re.DOTALL)
    if not match:
        return None
    try:
        payload = json.loads(html.unescape(match.group(1).strip()))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _mcp_call(
    url: str,
    *,
    token: str,
    session: str,
    request_id: int,
    name: str,
    arguments: dict,
) -> tuple[int, object]:
    status, body, _hdrs = _request(
        "POST",
        url,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        token=token,
        headers={"Mcp-Session-Id": session},
    )
    return status, body


def _mcp_session(url: str, token: str) -> tuple[bool, str, object]:
    status, body, headers = _request(
        "POST",
        url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "token-scope-console-mcp", "version": "1"},
            },
        },
        token=token,
    )
    session = str(headers.get("mcp-session-id") or "")
    result = body.get("result") if isinstance(body, dict) else None
    ok = status == 200 and bool(session) and isinstance(result, dict)
    return ok, session, body


def main() -> dict[str, object]:
    observed: dict[str, object] = {"family": "token-scope-console-mcp"}
    try:
        import blackhole_agent.capability_service as service
    except Exception as error:
        observed["error"] = type(error).__name__
        observed["detail"] = str(error)
        return {"passed": False, "observed": observed}
    src_root = Path(service.__file__).resolve().parents[1]
    fixtures = runpy.run_path(str(src_root.parent / "tests/acceptance/test_token_scopes.py"))
    write_workspace = fixtures["_write_workspace"]
    start_plane, stop_plane = fixtures["_start_plane"], fixtures["_stop_plane"]
    scope_flag = f"{SCOPED}={SHOUT_ID}"
    with tempfile.TemporaryDirectory(prefix="token-scope-console-mcp-") as directory:
        base = Path(directory)
        root = base / "repo"
        write_workspace(root)

        process, sink = start_plane(
            src_root,
            root,
            ["--token", OPERATOR, "--token-scope", scope_flag],
        )
        try:
            ready = sink.get("ready")
            observed["ready"] = ready
            if not isinstance(ready, dict) or not ready.get("listening"):
                err = stop_plane(process)
                observed["detail"] = "server never reported a listening port"
                observed["stderr"] = err[-2000:]
                return {"passed": False, "observed": observed}
            url = f"http://127.0.0.1:{ready['listening']}"
            mcp = f"{url}/mcp"

            health_status, health, _ = _request("GET", f"{url}/health")
            observed["health"] = health if isinstance(health, dict) else None
            health_ok = (
                health_status == 200
                and isinstance(health, dict)
                and health.get("token_scopes") is True
            )

            console_status, console_page, console_headers = _request(
                "GET", f"{url}/console", token=SCOPED
            )
            allowlist = _parse_allowlist(console_page)
            observed["console_status"] = console_status
            observed["console_content_type"] = console_headers.get("content-type", "")
            observed["console_allowlist"] = allowlist
            page_text = console_page if isinstance(console_page, str) else ""
            observed["console_has_shout"] = SHOUT_ID in page_text
            observed["console_has_reverser"] = REVERSE_ID in page_text
            console_ok = (
                console_status == 200
                and "text/html" in str(console_headers.get("content-type") or "")
                and isinstance(allowlist, dict)
                and allowlist.get("scoped") is True
                and allowlist.get("allow") == [SHOUT_ID]
                and SHOUT_ID in page_text
                and REVERSE_ID not in page_text
            )

            open_status, open_page, _ = _request("GET", f"{url}/console")
            open_allowlist = _parse_allowlist(open_page)
            observed["open_console_allowlist"] = open_allowlist
            open_ok = open_status == 200 and (
                open_allowlist is None or open_allowlist.get("scoped") is not True
            )

            mcp_ok, session, init_body = _mcp_session(mcp, SCOPED)
            observed["mcp_init"] = init_body if isinstance(init_body, dict) else None
            observed["mcp_session"] = session

            shout_status, shouted = _mcp_call(
                mcp,
                token=SCOPED,
                session=session,
                request_id=2,
                name="scope-shout",
                arguments=SHOUT_INPUT,
            )
            shout_result = shouted.get("result") if isinstance(shouted, dict) else None
            shout_structured = (
                shout_result.get("structuredContent") if isinstance(shout_result, dict) else None
            )
            observed["scoped_shout"] = shouted if isinstance(shouted, dict) else None
            shout_ok = (
                mcp_ok
                and shout_status == 200
                and isinstance(shout_structured, dict)
                and shout_structured.get("shout_output") == SHOUT_OUTPUT
                and shout_result.get("isError") is False
            )

            denied_status, denied = _mcp_call(
                mcp,
                token=SCOPED,
                session=session,
                request_id=3,
                name="text-reverser",
                arguments={"raw_text": PROBE_TEXT},
            )
            denied_error = denied.get("error") if isinstance(denied, dict) else None
            denied_result = denied.get("result") if isinstance(denied, dict) else None
            observed["denied_mcp"] = denied if isinstance(denied, dict) else None
            denied_blob = json.dumps(denied) if isinstance(denied, dict) else ""
            denied_ok = (
                denied_status == 200
                and isinstance(denied_error, dict)
                and denied_error.get("code") == -32602
                and "tool not allowed" in str(denied_error.get("message") or "").lower()
                and EXPECTED_REVERSE not in denied_blob
                and not (isinstance(denied_result, dict) and denied_result.get("isError") is True)
            )

            op_ok, op_session, _op_init = _mcp_session(mcp, OPERATOR)
            op_status, reversed_body = _mcp_call(
                mcp,
                token=OPERATOR,
                session=op_session,
                request_id=2,
                name="text-reverser",
                arguments={"raw_text": PROBE_TEXT},
            )
            op_result = reversed_body.get("result") if isinstance(reversed_body, dict) else None
            op_structured = (
                op_result.get("structuredContent") if isinstance(op_result, dict) else None
            )
            observed["operator_reverse"] = (
                reversed_body if isinstance(reversed_body, dict) else None
            )
            operator_ok = (
                op_ok
                and op_status == 200
                and isinstance(op_structured, dict)
                and op_structured.get("reversed_text") == EXPECTED_REVERSE
            )
        finally:
            observed["server_stderr"] = (stop_plane(process) or "")[-4000:]

        closed_root = base / "closed"
        write_workspace(closed_root)
        closed, closed_sink = start_plane(
            src_root,
            closed_root,
            ["--token", OPERATOR],
        )
        try:
            closed_ready = closed_sink.get("ready")
            observed["closed_ready"] = closed_ready
            if not isinstance(closed_ready, dict) or not closed_ready.get("listening"):
                err = stop_plane(closed)
                observed["closed_detail"] = "closed plane never reported a listening port"
                observed["closed_stderr"] = err[-2000:]
                return {"passed": False, "observed": observed}
            closed_url = f"http://127.0.0.1:{closed_ready['listening']}"
            closed_health_status, closed_health, _ = _request("GET", f"{closed_url}/health")
            closed_console_status, closed_console, _ = _request(
                "GET", f"{closed_url}/console", token=OPERATOR
            )
            closed_allowlist = _parse_allowlist(closed_console)
            observed["closed_allowlist"] = closed_allowlist
            closed_mcp_ok, closed_session, _ = _mcp_session(f"{closed_url}/mcp", OPERATOR)
            closed_rev_status, closed_reversed = _mcp_call(
                f"{closed_url}/mcp",
                token=OPERATOR,
                session=closed_session,
                request_id=2,
                name="text-reverser",
                arguments={"raw_text": PROBE_TEXT},
            )
            closed_result = (
                closed_reversed.get("result") if isinstance(closed_reversed, dict) else None
            )
            closed_structured = (
                closed_result.get("structuredContent") if isinstance(closed_result, dict) else None
            )
            closed_ok = (
                closed_health_status == 200
                and isinstance(closed_health, dict)
                and closed_health.get("token_scopes") is False
                and closed_console_status == 200
                and (closed_allowlist is None or closed_allowlist.get("scoped") is not True)
                and closed_mcp_ok
                and closed_rev_status == 200
                and isinstance(closed_structured, dict)
                and closed_structured.get("reversed_text") == EXPECTED_REVERSE
            )
        finally:
            observed["closed_stderr"] = (stop_plane(closed) or "")[-4000:]

        passed = all(
            (
                health_ok,
                console_ok,
                open_ok,
                shout_ok,
                denied_ok,
                operator_ok,
                closed_ok,
            )
        )
        observed["checks"] = {
            "health": health_ok,
            "scoped_console_allowlist": console_ok,
            "unauthenticated_console": open_ok,
            "scoped_mcp_shout": shout_ok,
            "scoped_mcp_denied_invalid_params": denied_ok,
            "operator_mcp_reverse": operator_ok,
            "fail_closed": closed_ok,
        }
        return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    print(json.dumps(main()))
